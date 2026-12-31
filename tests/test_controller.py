"""Exercise the release controller with a simulated HA bus, clock and store."""

import asyncio
import copy
import importlib
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import patch


MOES = "climate.thermostat"
VALVE = "climate.valve"
OTHER = "climate.other_valve"
COMPONENT = Path(__file__).resolve().parents[1] / "custom_components" / "tuya_sonoff_climate_bridge"


class Store:
    def __class_getitem__(cls, key):
        return cls

    def __init__(self, hass, version, key):
        self.hass = hass

    async def async_load(self):
        return copy.deepcopy(self.hass.saved)

    async def async_save(self, data):
        self.hass.saved = copy.deepcopy(data)
        self.hass.writes.append(copy.deepcopy(data))


def module(name, **attrs):
    result = ModuleType(name)
    vars(result).update(attrs)
    return result


def subscribe(hass, entities, callback):
    hass.listener = callback
    hass.tracked = entities
    return lambda: setattr(hass, "listener", None)


def load_controller():
    # Stub only the HA imports. Load controller.py and const.py unchanged.
    stubs = {
        "test_bridge": module("test_bridge", __path__=[str(COMPONENT)]),
        "homeassistant": module("homeassistant"),
        "homeassistant.config_entries": module("config_entries", ConfigEntry=object),
        "homeassistant.core": module(
            "core", Event=object, HomeAssistant=object, State=object, callback=lambda f: f
        ),
        "homeassistant.helpers": module("helpers"),
        "homeassistant.helpers.event": module(
            "event", async_track_state_change_event=subscribe
        ),
        "homeassistant.helpers.storage": module("storage", Store=Store),
    }
    with patch.dict(sys.modules, stubs):
        return importlib.import_module("test_bridge.controller")


controller = load_controller()


def state(entity, mode, target):
    attrs = {} if target is None else {"temperature": target}
    return SimpleNamespace(entity_id=entity, state=mode, attributes=attrs)


class BridgeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.clock = 0.0
        self.commands = []
        self.pending = []
        self.patch(controller, "monotonic", lambda: self.clock)
        self.patch(controller, "asyncio", SimpleNamespace(sleep=self.sleep))
        self.patch(controller._LOGGER, "disabled", True)
        self.hass = SimpleNamespace(
            states={}, saved={}, writes=[], services=SimpleNamespace(async_call=self.service),
            async_create_task=self.create_task,
        )

    def patch(self, obj, key, value):
        patcher = patch.object(obj, key, value)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def sleep(self, seconds):
        self.clock += seconds
        await asyncio.sleep(0)

    def create_task(self, coro):
        task = asyncio.create_task(coro)
        self.pending.append(task)
        return task

    async def service(self, domain, name, data, blocking):
        self.assertEqual(domain, "climate")
        self.assertTrue(blocking)
        target = data["entity_id"]
        value = data.get("hvac_mode", data.get("temperature"))
        self.commands.append((target, name, value))
        if target != MOES and name == "set_temperature":
            # Remember any unsafe call even if the integration catches an exception.
            self.valve_modes.append(self.hass.states[target].state)

    async def asyncTearDown(self):
        if hasattr(self, "bridge"):
            await self.bridge.async_stop()
            await self.drain()
            self.assertTrue(all(mode == "heat" for mode in self.valve_modes))

    async def drain(self):
        while self.pending:
            task = self.pending.pop(0)
            try:
                await task
            except asyncio.CancelledError:
                pass

    async def start(self, moes=("heat", 23), valve=("heat", 23), working=23,
                    frost=7, mirror=True, other=None, fallback=7):
        self.valve_modes = []
        self.hass.states = {MOES: state(MOES, *moes), VALVE: state(VALVE, *valve)}
        valves = [VALVE]
        if other:
            valves.append(OTHER)
            self.hass.states[OTHER] = state(OTHER, *other)
        self.hass.saved = {"working_target": working, "frost_targets": {VALVE: frost}}
        self.entry = SimpleNamespace(
            data={"thermostat": MOES, "valves": valves, "frost_temperature": fallback},
            options={"mirror_frost_to_moes": mirror}, title="Test", entry_id="test",
        )
        await self.setup_entry()
        self.assertEqual(self.commands, [])

    async def setup_entry(self):
        self.bridge = controller.ClimateBridgeController(self.hass, self.entry)
        await self.bridge.async_start()
        self.assertEqual(self.hass.tracked, [MOES, *self.entry.data["valves"]])

    async def emit(self, entity, mode, target):
        old = self.hass.states[entity]
        new = state(entity, mode, target)
        self.hass.states[entity] = new
        handler = self.bridge._handle_moes if entity == MOES else self.bridge._handle_sonoff
        await handler(old, new)

    def assert_working(self, value):
        self.assertEqual(self.bridge._working_target, value)
        self.assertEqual(self.hass.saved["working_target"], value)

    async def test_delayed_off_confirmation_then_moes_heat(self):
        await self.start(("unavailable", None), ("unavailable", None), working=23.5)
        await self.emit(MOES, "heat", 23)
        self.clock = 2
        await self.emit(VALVE, "off", 7)
        self.assertIn((MOES, "set_temperature", 7), self.commands)
        self.clock = 82
        await self.emit(MOES, "off", 7)
        self.assert_working(23)
        self.commands.clear()
        self.clock = 3600
        await self.emit(MOES, "heat", 7)
        await self.emit(VALVE, "heat", 7)
        await self.emit(VALVE, "heat", 23.5)
        await self.drain()
        self.assertEqual(self.commands, [
            (MOES, "set_temperature", 23),
            (VALVE, "set_hvac_mode", "heat"),
            (VALVE, "set_temperature", 23),
        ])
        self.assertNotIn(7, [s["working_target"] for s in self.hass.writes])

    async def test_late_frost_before_off_does_not_restart_valve(self):
        await self.start()
        await self.emit(VALVE, "off", 7)
        self.clock += 90
        self.commands.clear()
        await self.emit(MOES, "heat", 7)
        self.assertEqual(self.commands, [])
        self.assert_working(23)

    async def test_reconnect_with_frost_uses_saved_target(self):
        await self.start(("unavailable", None), ("heat", 22), frost=10)
        await self.emit(MOES, "heat", 10)
        self.assert_working(23)
        self.assertEqual(self.commands, [
            (MOES, "set_temperature", 23), (VALVE, "set_temperature", 23)
        ])

    async def test_no_valid_target_sends_no_frost_or_guessed_heat(self):
        await self.start(("off", 10), ("off", 10), working=10, frost=10)
        self.assert_working(None)
        await self.emit(MOES, "heat", 10)
        self.assertEqual(self.commands, [])
        await self.emit(MOES, "heat", 21.5)
        await self.emit(VALVE, "heat", 18)
        await self.drain()
        self.assert_working(21.5)
        self.assertIn((VALVE, "set_temperature", 21.5), self.commands)

    async def test_off_keeps_target_if_valve_first_reports_old_heat_value(self):
        await self.start()
        await self.emit(VALVE, "off", 23)
        self.assertEqual(self.hass.saved["frost_targets"][VALVE], 7)
        await self.emit(MOES, "off", 23)
        await self.emit(VALVE, "off", 7)
        self.clock += 100
        await self.emit(MOES, "off", 7)
        self.assert_working(23)

    async def test_moes_target_in_off_is_restored_after_restart(self):
        await self.start(("off", 7), ("off", 7))
        await self.emit(MOES, "off", 21.5)
        self.assert_working(21.5)
        self.assertFalse(any(c[0] == VALVE for c in self.commands))
        self.clock += 100
        await self.emit(MOES, "off", 7)
        await self.bridge.async_stop()
        self.commands.clear()
        await self.setup_entry()
        self.assert_working(21.5)
        self.assertEqual(self.commands, [])
        await self.emit(MOES, "heat", 7)
        await self.emit(VALVE, "heat", 19)
        await self.drain()
        self.assertIn((VALVE, "set_temperature", 21.5), self.commands)

    async def test_dynamic_frost_and_late_off_without_mirroring(self):
        await self.start(("off", 23), ("off", 7), mirror=False)
        await self.emit(VALVE, "off", 9.5)
        await self.emit(MOES, "off", 9.5)
        self.assertEqual(self.hass.saved["frost_targets"], {VALVE: 9.5})
        self.assertEqual(self.commands, [])
        self.assert_working(23)

    async def test_off_frost_on_other_valve_is_not_a_zone_target(self):
        await self.start(other=("off", 10))
        await self.emit(MOES, "heat", 10)
        await self.emit(VALVE, "heat", 10)
        self.assert_working(23)
        self.assertFalse(any(c[1:] == ("set_temperature", 10) for c in self.commands))

    async def test_moes_to_two_valves_with_confirmations(self):
        await self.start(other=("heat", 23))
        old = self.hass.states[MOES]
        new = self.hass.states[MOES] = state(MOES, "heat", 22.5)
        self.hass.listener(SimpleNamespace(data={"old_state": old, "new_state": new}))
        await self.drain()
        await self.emit(VALVE, "heat", 22.5)
        await self.emit(OTHER, "heat", 22.5)
        self.assertEqual(self.commands, [
            (VALVE, "set_temperature", 22.5), (OTHER, "set_temperature", 22.5)
        ])
        self.assert_working(22.5)

    async def test_sonoff_to_moes_and_peer_no_loop(self):
        await self.start(other=("heat", 23))
        await self.emit(VALVE, "heat", 21)
        await self.emit(MOES, "heat", 21)
        await self.emit(OTHER, "heat", 21)
        self.assertEqual(self.commands, [
            (MOES, "set_temperature", 21), (OTHER, "set_temperature", 21)
        ])
        self.assert_working(21)

    async def test_sonoff_manual_on_waits_for_restored_target(self):
        await self.start(("off", 7), ("off", 7))
        await self.emit(VALVE, "heat", 7)
        self.assertEqual(self.commands, [])
        await self.emit(VALVE, "heat", 22)
        await self.drain()
        self.assertEqual(self.commands, [
            (MOES, "set_temperature", 22), (MOES, "set_hvac_mode", "heat")
        ])
        self.assert_working(22)

    async def test_moes_off_stops_all_valves(self):
        await self.start(other=("heat", 23))
        await self.emit(MOES, "off", 23)
        # No simulated thermostat confirmation here, so all three existing
        # visual retries are expected, but no additional valve commands.
        self.assertEqual(self.commands, [
            (VALVE, "set_hvac_mode", "off"), (OTHER, "set_hvac_mode", "off"),
        ] + [(MOES, "set_temperature", 7)] * 3)
        self.assert_working(23)

    async def test_sonoff_off_stops_moes_and_peer(self):
        await self.start(other=("heat", 23))
        await self.emit(VALVE, "off", 7)
        self.assertIn((MOES, "set_hvac_mode", "off"), self.commands)
        self.assertIn((OTHER, "set_hvac_mode", "off"), self.commands)
        self.assert_working(23)

    async def test_sonoff_no_heat_confirmation_no_temperature_write(self):
        await self.start(("off", 7), ("off", 7))
        await self.emit(MOES, "heat", 7)
        await self.drain()
        self.assertEqual(self.commands, [
            (MOES, "set_temperature", 23), (VALVE, "set_hvac_mode", "heat")
        ])

    async def test_real_low_temperature_not_in_frost_values(self):
        await self.start()
        await self.emit(MOES, "heat", 13.5)
        await self.emit(VALVE, "heat", 13.5)
        self.assert_working(13.5)
        self.assertEqual(self.commands, [(VALVE, "set_temperature", 13.5)])

    async def test_late_previous_frost_after_change(self):
        await self.start(("off", 9), ("off", 9), frost=9)
        await self.emit(VALVE, "off", 10)
        await self.emit(MOES, "off", 10)
        self.clock += 120
        self.commands.clear()
        await self.emit(MOES, "off", 9)
        self.assert_working(23)
        self.assertEqual(self.commands, [])
        self.assertEqual(self.hass.saved["frost_targets"], {VALVE: 10})

    async def test_frost_tolerance_and_configured_fallback(self):
        await self.start(frost=10, fallback=6)
        await self.emit(MOES, "heat", 9.98)
        await self.emit(VALVE, "heat", 6.01)
        self.assert_working(23)
        self.assertEqual(self.commands, [])

    async def test_old_frost_from_store_and_live_frost_at_restart(self):
        await self.start(("heat", 9), ("off", 10), working=9, frost=9)
        self.assert_working(None)
        await self.emit(MOES, "heat", 10)
        self.assertEqual(self.commands, [])
        self.assert_working(None)

    async def test_heating_with_mirroring_disabled(self):
        await self.start(("off", 22), ("off", 7), mirror=False)
        await self.emit(MOES, "heat", 22)
        await self.emit(VALVE, "heat", 20)
        await self.drain()
        self.assertEqual(self.commands, [
            (VALVE, "set_hvac_mode", "heat"), (VALVE, "set_temperature", 22)
        ])
        self.assert_working(22)
        await self.emit(VALVE, "heat", 22)
        await self.emit(VALVE, "heat", 20.5)
        self.assertEqual(self.commands[-1], (MOES, "set_temperature", 20.5))
        self.assert_working(20.5)

    async def test_moes_reports_new_target_and_heat_together(self):
        await self.start(("off", 7), ("off", 7))
        await self.emit(MOES, "heat", 24)
        await self.emit(VALVE, "heat", 18)
        await self.drain()
        self.assert_working(24)
        self.assertEqual(self.commands, [
            (VALVE, "set_hvac_mode", "heat"), (VALVE, "set_temperature", 24)
        ])

    async def test_new_frost_during_pending_start_cannot_reach_valve(self):
        await self.start(("off", 7), ("off", 7), working=10, other=("off", 7))
        await self.emit(MOES, "heat", 7)
        await self.emit(OTHER, "off", 10)
        self.assert_working(None)
        await self.emit(VALVE, "heat", 18)
        await self.emit(OTHER, "heat", 20)
        await self.drain()
        self.assertFalse(any(c[0] != MOES and c[1] == "set_temperature" for c in self.commands))

    async def test_sonoff_only_reports_heat_frost_and_times_out(self):
        await self.start(("off", 7), ("off", 7))
        await self.emit(VALVE, "heat", 7)
        await self.drain()
        self.assert_working(23)
        self.assertEqual(self.commands, [])
        await self.emit(VALVE, "heat", 22)
        self.assert_working(22)
        self.assertEqual(self.commands, [
            (MOES, "set_temperature", 22), (MOES, "set_hvac_mode", "heat")
        ])


if __name__ == "__main__":
    unittest.main()
