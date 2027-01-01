"""Bidirectional state machine for Tuya/Moes ↔ Sonoff TRVZB."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from time import monotonic
from typing import Any, TypeGuard

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import Event, HomeAssistant, State, callback
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.storage import Store

from .const import (
    ATTR_TEMPERATURE,
    CONF_FROST_TEMP,
    CONF_MIRROR_FROST_TO_MOES,
    CONF_THERMOSTAT,
    CONF_VALVES,
    CONF_ZONE_NAME,
    DEFAULT_FROST_TEMP,
    DEFAULT_MIRROR_FROST_TO_MOES,
    DOMAIN,
    EXPECTED_TIMEOUT,
    MAX_INTERMEDIATE_TARGETS,
    MODE_HEAT,
    MODE_OFF,
    SONOFF_HEAT_CONFIRM_TIMEOUT,
    SONOFF_RESTORE_WAIT_TIMEOUT,
    TARGET_TOLERANCE,
)

_LOGGER = logging.getLogger(__name__)


@dataclass
class _ExpectedValue:
    value: Any
    expires: float


@dataclass
class _TargetBatch:
    """Unconfirmed writes to one device, with individual expiry times."""

    value: float
    expires: float
    earlier: dict[float, float]


class ClimateBridgeController:
    """Synchronize one Moes/Tuya thermostat with one or more Sonoff TRVZB valves."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        cfg = {**entry.data, **entry.options}

        self.zone_name: str = cfg.get(CONF_ZONE_NAME, entry.title)
        self.thermostat: str = cfg[CONF_THERMOSTAT]
        self.valves: list[str] = list(cfg[CONF_VALVES])

        # Fallback only. The real frost value is learned dynamically from each
        # Sonoff whenever that valve is OFF.
        self.frost_temp_fallback: float = float(
            cfg.get(CONF_FROST_TEMP, DEFAULT_FROST_TEMP)
        )
        self.mirror_frost_to_moes: bool = bool(
            cfg.get(
                CONF_MIRROR_FROST_TO_MOES,
                DEFAULT_MIRROR_FROST_TO_MOES,
            )
        )

        self._working_target: float | None = None
        self._desired_mode: str | None = None

        # Latest OFF target per valve, plus values known during this session.
        # An older display confirmation can arrive after a frost setting changes.
        self._frost_targets: dict[str, float] = {}
        self._known_frost_values: set[float] = {self.frost_temp_fallback}

        self._expected_mode: dict[str, _ExpectedValue] = {}
        self._expected_target: dict[str, _TargetBatch] = {}
        self._target_rechecks: dict[str, asyncio.Task] = {}
        self._bridge_starting: dict[str, int] = {}
        self._start_generation: dict[str, int] = {
            entity_id: 0 for entity_id in self.valves
        }
        self._manual_start_tasks: dict[str, asyncio.Task] = {}
        self._start_tasks: dict[str, asyncio.Task] = {}
        self._unsub = None

        self._store: Store[dict[str, Any]] = Store(
            hass, 1, f"{DOMAIN}.{entry.entry_id}"
        )

    async def async_start(self) -> None:
        """Start listeners and restore bridge memory."""
        stored = await self._store.async_load() or {}

        # Keep every previously learned frost value during migration/cleanup.
        # This lets us invalidate an old contaminated working_target even if the
        # user has since changed Sonoff frost protection from e.g. 7°C to 10°C.
        stored_frost = stored.get("frost_targets")
        if isinstance(stored_frost, dict):
            for entity_id, value in stored_frost.items():
                if entity_id in self.valves and isinstance(value, (int, float)):
                    frost = float(value)
                    self._frost_targets[entity_id] = frost
                    self._known_frost_values.add(frost)

        stored_target = stored.get("working_target")
        if isinstance(stored_target, (int, float)):
            candidate = float(stored_target)
            if not self._valid_working_target(candidate):
                _LOGGER.info(
                    "[%s] Clearing contaminated stored working_target=%s because "
                    "it matches a learned/fallback frost target.",
                    self.zone_name,
                    candidate,
                )
                self._working_target = None
            else:
                self._working_target = candidate

        # Learn current frost targets from live Sonoff OFF states.
        for valve in self.valves:
            state = self.hass.states.get(valve)
            if state is not None and state.state == MODE_OFF:
                target = self._target(state)
                if target is not None:
                    frost = float(target)
                    self._frost_targets[valve] = frost
                    self._known_frost_values.add(frost)

        # Re-check after live states were learned. This is the important cleanup
        # path for older versions that persisted 7°C/10°C as working_target.
        if (
            self._working_target is not None
            and not self._valid_working_target(self._working_target)
        ):
            _LOGGER.info(
                "[%s] Clearing contaminated working_target=%s after learning "
                "current Sonoff frost target(s)=%s.",
                self.zone_name,
                self._working_target,
                sorted(self._known_frost_values),
            )
            self._working_target = None

        moes = self.hass.states.get(self.thermostat)
        if moes is not None:
            target = self._target(moes)

            # When Moes is OFF and frost mirroring is enabled, its visible target
            # is not a working target. When Moes is HEAT, accept the target only
            # if it is not one of the known frost values.
            if target is not None:
                if self.mirror_frost_to_moes and moes.state == MODE_OFF:
                    if self._working_target is None:
                        _LOGGER.info(
                            "[%s] Moes is OFF with frost mirroring enabled and "
                            "there is no valid stored working_target yet. Waiting "
                            "for a real user target or a valid HEAT target.",
                            self.zone_name,
                        )
                elif self._valid_working_target(target):
                    self._working_target = float(target)
                else:
                    _LOGGER.info(
                        "[%s] Ignoring Moes target=%s at startup because it "
                        "matches a known frost target.",
                        self.zone_name,
                        target,
                    )

            if moes.state in (MODE_OFF, MODE_HEAT):
                self._desired_mode = moes.state

        entities = [self.thermostat, *self.valves]
        self._unsub = async_track_state_change_event(
            self.hass, entities, self._state_changed
        )

        # Persist the cleaned value immediately so the old contaminated target
        # does not return after the next Home Assistant restart.
        await self._save_state()

        _LOGGER.info(
            "[%s] Bridge started: thermostat=%s valves=%s working_target=%s "
            "mirror_frost_to_moes=%s frost_targets=%s. No startup command is sent; "
            "synchronization begins with the next real change.",
            self.zone_name,
            self.thermostat,
            self.valves,
            self._working_target,
            self.mirror_frost_to_moes,
            self._frost_targets,
        )

    async def async_stop(self) -> None:
        """Stop listeners and background tasks."""
        if self._unsub is not None:
            self._unsub()
            self._unsub = None

        for task in [
            *self._manual_start_tasks.values(),
            *self._start_tasks.values(),
            *self._target_rechecks.values(),
        ]:
            task.cancel()
        self._target_rechecks.clear()
        self._expected_target.clear()
        self._manual_start_tasks.clear()
        self._start_tasks.clear()
        self._bridge_starting.clear()

    @callback
    def _state_changed(self, event: Event) -> None:
        """Route a state change without blocking Home Assistant's event loop."""
        old_state: State | None = event.data.get("old_state")
        new_state: State | None = event.data.get("new_state")
        if new_state is None:
            return

        if new_state.entity_id == self.thermostat:
            self.hass.async_create_task(self._handle_moes(old_state, new_state))
        elif new_state.entity_id in self.valves:
            self.hass.async_create_task(
                self._handle_sonoff(old_state, new_state)
            )

    async def _handle_moes(self, old: State | None, new: State) -> None:
        """Handle a Moes/Tuya change."""
        old_mode = old.state if old is not None else None
        new_mode = new.state
        old_target = self._target(old)
        new_target = self._target(new)

        mode_changed = old_mode != new_mode
        target_changed = self._different(old_target, new_target)

        internal_mode = False
        internal_target = False
        if mode_changed:
            internal_mode = self._consume_expected(
                self._expected_mode, new.entity_id, new_mode
            )
        if mode_changed or target_changed:
            internal_target = self._target_report(old, new, new_target, target_changed)

        manual_mode = mode_changed and not internal_mode
        # Display confirmations can arrive long after EXPECTED_TIMEOUT, even
        # before the thermostat reports OFF. Filter the target independently
        # of the mode so a real OFF/HEAT change still takes effect.
        manual_target = (
            target_changed
            and not internal_target
            and self._valid_working_target(new_target)
        )

        if not manual_mode and not manual_target:
            return

        _LOGGER.warning(
            "[%s] Moes change: %s/%s -> %s/%s "
            "(manual_mode=%s manual_target=%s)",
            self.zone_name,
            old_mode,
            old_target,
            new_mode,
            new_target,
            manual_mode,
            manual_target,
        )

        if new_mode == MODE_OFF:
            if manual_target:
                self._working_target = new_target
            self._desired_mode = MODE_OFF
            await self._save_state()

            # A user may change Moes target while OFF. Keep that new value as the
            # next working_target, keep Sonoff OFF, then restore the learned frost
            # value visually on Moes (if enabled).
            await self._set_all_sonoff_off()
            if self.mirror_frost_to_moes:
                await self._set_moes_off_and_mirror_frost()
            return

        if new_mode == MODE_HEAT:
            self._desired_mode = MODE_HEAT

            # Also cover reconnects and HEAT reports still showing frost.
            target = self._working_target
            if manual_target or (
                not internal_target
                and not (self.mirror_frost_to_moes and old_mode == MODE_OFF)
                and self._valid_working_target(new_target)
            ):
                target = new_target
            if not self._valid_working_target(target):
                _LOGGER.error(
                    "[%s] Moes HEAT has no usable working_target",
                    self.zone_name,
                )
                return

            self._working_target = target
            await self._save_state()

            # Restore Moes display first if it was showing frost.
            if self._different(new_target, target):
                await self._set_moes_target(target)
            await self._set_all_sonoff_heat(target)
            return

        _LOGGER.warning(
            "[%s] Moes mode %s is not handled yet (only off/heat)",
            self.zone_name,
            new_mode,
        )

    async def _handle_sonoff(
        self, old: State | None, new: State
    ) -> None:
        """Handle a Sonoff TRVZB change."""
        entity_id = new.entity_id
        was_intermediate = entity_id in self._target_rechecks
        old_mode = old.state if old is not None else None
        new_mode = new.state
        old_target = self._target(old)
        new_target = self._target(new)

        mode_changed = old_mode != new_mode
        target_changed = self._different(old_target, new_target)

        internal_mode = False
        internal_target = False
        if mode_changed:
            internal_mode = self._consume_expected(
                self._expected_mode, entity_id, new_mode
            )
        if mode_changed or target_changed:
            internal_target = self._target_report(old, new, new_target, target_changed)

        # A valve may report HEAT/23 -> OFF/23 -> OFF/7. Do not learn
        # the unchanged heating value as frost while waiting for the update.
        if new_mode == MODE_OFF and new_target is not None:
            if (
                (target_changed or old_mode not in (MODE_HEAT, MODE_OFF))
                and self._different(self._frost_targets.get(entity_id), new_target)
            ):
                self._frost_targets[entity_id] = new_target
                self._known_frost_values.add(new_target)
                await self._save_state()

            # Visual sync is allowed even for bridge-generated OFF transitions:
            # once the real frost value appears, mirror it to Moes.
            if self.mirror_frost_to_moes and self._desired_mode == MODE_OFF:
                await self._mirror_current_frost_to_moes(
                    preferred_entity=entity_id
                )

        # During bridge-controlled OFF->HEAT we deliberately ignore the TRV's
        # restored old target and transient HEAT/frost. The bridge writes its own
        # working_target only after HEAT is confirmed.
        if entity_id in self._bridge_starting:
            if (
                new_mode == MODE_OFF and mode_changed and not internal_mode
            ) or (
                new_mode == MODE_HEAT
                and target_changed and not internal_target
                and self._valid_working_target(new_target)
                and getattr(getattr(new, "context", None), "user_id", None)
            ):
                self._cancel_bridge_start(entity_id)
            else:
                return

        manual_mode = mode_changed and not internal_mode
        manual_target = target_changed and not internal_target
        if not manual_mode and not manual_target:
            return

        _LOGGER.warning(
            "[%s] Sonoff %s change: %s/%s -> %s/%s "
            "(manual_mode=%s manual_target=%s frost=%s)",
            self.zone_name,
            entity_id,
            old_mode,
            old_target,
            new_mode,
            new_target,
            manual_mode,
            manual_target,
            self._frost_targets.get(entity_id),
        )

        # OFF is authoritative immediately.
        # Preserve last HEAT target if available, but NEVER accept an OFF target
        # as working_target.
        if new_mode == MODE_OFF:
            if manual_mode and old_mode == MODE_HEAT and not was_intermediate:
                if self._valid_working_target(old_target):
                    self._working_target = old_target

            if manual_mode:
                self._desired_mode = MODE_OFF
                await self._save_state()

                # Important ordering:
                # 1. Moes OFF
                # 2. wait until Moes really reports OFF
                # 3. mirror the learned Sonoff frost target to Moes
                # 4. turn peer Sonoff valves OFF
                await self._set_moes_off_and_mirror_frost(
                    preferred_entity=entity_id
                )
                await self._set_peer_sonoff_off(entity_id)

            elif self.mirror_frost_to_moes and self._desired_mode == MODE_OFF:
                # OFF target changed while already OFF, e.g. 7 -> 10.
                # Mirror the new frost value visually to Moes.
                await self._set_moes_off_and_mirror_frost(
                    preferred_entity=entity_id
                )

            # Any target seen while OFF is frost only. Never propagate it as
            # working_target.
            return

        if new_mode != MODE_HEAT:
            return

        # Manual OFF->HEAT may report HEAT/<frost> for several seconds.
        # Wait for the real restored/new working target before propagating.
        if not self._valid_working_target(new_target):
            if manual_mode:
                self._schedule_manual_sonoff_start(entity_id)
            return

        self._cancel_manual_start(entity_id)
        await self._propagate_sonoff_heat(entity_id, new_target)

    async def _propagate_sonoff_heat(
        self, source: str, target: float
    ) -> None:
        """Make a real Sonoff HEAT/target change authoritative for the zone."""
        self._working_target = target
        self._desired_mode = MODE_HEAT
        await self._save_state()

        # Moes is safe to receive target while OFF, so restore/set target first.
        await self._set_moes_target(target)
        await self._set_moes_mode(MODE_HEAT)

        for valve in self.valves:
            if valve != source:
                await self._ensure_sonoff_heat_target(valve, target)

    def _schedule_manual_sonoff_start(self, entity_id: str) -> None:
        """Wait for a manual Sonoff start to expose a non-frost target."""
        self._cancel_manual_start(entity_id)
        self._manual_start_tasks[entity_id] = self.hass.async_create_task(
            self._wait_manual_sonoff_target(entity_id)
        )

    async def _wait_manual_sonoff_target(self, entity_id: str) -> None:
        """Wait for the real target after manual OFF->HEAT."""
        try:
            deadline = monotonic() + SONOFF_RESTORE_WAIT_TIMEOUT
            while monotonic() < deadline:
                state = self.hass.states.get(entity_id)
                if state is None or state.state != MODE_HEAT:
                    return
                target = self._target(state)
                if self._valid_working_target(target):
                    await self._propagate_sonoff_heat(
                        entity_id, float(target)
                    )
                    return
                await asyncio.sleep(0.15)

            _LOGGER.warning(
                "[%s] Sonoff %s entered HEAT but no valid target appeared "
                "within %.1fs; nothing was propagated to Moes.",
                self.zone_name,
                entity_id,
                SONOFF_RESTORE_WAIT_TIMEOUT,
            )
        finally:
            self._manual_start_tasks.pop(entity_id, None)

    async def _set_all_sonoff_off(self) -> None:
        for valve in self.valves:
            await self._ensure_sonoff_off(valve)

    async def _set_peer_sonoff_off(self, source: str) -> None:
        for valve in self.valves:
            if valve != source:
                await self._ensure_sonoff_off(valve)

    async def _set_all_sonoff_heat(self, target: float) -> None:
        for valve in self.valves:
            await self._ensure_sonoff_heat_target(valve, target)

    async def _ensure_sonoff_off(self, entity_id: str) -> None:
        """Turn Sonoff OFF. Never send a temperature with this operation."""
        self._cancel_bridge_start(entity_id)
        state = self.hass.states.get(entity_id)
        if state is None or state.state == MODE_OFF:
            return

        self._expect(self._expected_mode, entity_id, MODE_OFF)
        await self._call_climate(
            "set_hvac_mode",
            entity_id,
            {"hvac_mode": MODE_OFF},
        )

    async def _ensure_sonoff_heat_target(
        self, entity_id: str, target: float
    ) -> None:
        """Safely make a Sonoff HEAT and then set its working target."""
        if not self._valid_working_target(target):
            return
        state = self.hass.states.get(entity_id)
        if state is None:
            _LOGGER.error(
                "[%s] Sonoff entity missing: %s",
                self.zone_name,
                entity_id,
            )
            return

        if state.state == MODE_HEAT:
            await self._set_sonoff_target_if_heat(entity_id, target)
            return

        if state.state != MODE_OFF:
            _LOGGER.warning(
                "[%s] Sonoff %s mode %s not handled yet",
                self.zone_name,
                entity_id,
                state.state,
            )
            return

        # Critical safety rule:
        # OFF -> set_hvac_mode(heat) -> confirmed HEAT -> target.
        self._start_generation[entity_id] += 1
        generation = self._start_generation[entity_id]
        self._bridge_starting[entity_id] = generation

        old_task = self._start_tasks.pop(entity_id, None)
        if old_task is not None:
            old_task.cancel()

        self._expect(self._expected_mode, entity_id, MODE_HEAT)
        await self._call_climate(
            "set_hvac_mode",
            entity_id,
            {"hvac_mode": MODE_HEAT},
        )

        self._start_tasks[entity_id] = self.hass.async_create_task(
            self._finish_bridge_sonoff_start(
                entity_id, target, generation
            )
        )

    async def _finish_bridge_sonoff_start(
        self,
        entity_id: str,
        target: float,
        generation: int,
    ) -> None:
        """Wait for HEAT confirmation/restore, then write desired target."""
        try:
            deadline = monotonic() + SONOFF_HEAT_CONFIRM_TIMEOUT
            while monotonic() < deadline:
                if self._start_generation.get(entity_id) != generation:
                    return
                state = self.hass.states.get(entity_id)
                if state is not None and state.state == MODE_HEAT:
                    break
                await asyncio.sleep(0.10)
            else:
                _LOGGER.error(
                    "[%s] Sonoff %s did not confirm HEAT within %.1fs",
                    self.zone_name,
                    entity_id,
                    SONOFF_HEAT_CONFIRM_TIMEOUT,
                )
                return

            # Wait for Sonoff's remembered working target to replace its
            # temporary HEAT/frost value. This prevents the device from
            # overwriting our desired target a few seconds later.
            restore_deadline = (
                monotonic() + SONOFF_RESTORE_WAIT_TIMEOUT
            )
            while monotonic() < restore_deadline:
                if self._start_generation.get(entity_id) != generation:
                    return
                state = self.hass.states.get(entity_id)
                if state is None or state.state != MODE_HEAT:
                    return
                if self._valid_working_target(self._target(state)):
                    break
                await asyncio.sleep(0.15)

            if self._start_generation.get(entity_id) != generation:
                return
            # Another dial event may have sent a newer target while this
            # task was waiting for the valve's remembered temperature.
            if self._desired_mode != MODE_HEAT or self._different(
                self._working_target, target
            ):
                return

            state = self.hass.states.get(entity_id)
            if state is None or state.state != MODE_HEAT:
                return

            await self._set_sonoff_target_if_heat(
                entity_id, target
            )
        finally:
            if self._bridge_starting.get(entity_id) == generation:
                self._bridge_starting.pop(entity_id, None)
                self._start_tasks.pop(entity_id, None)

    async def _set_sonoff_target_if_heat(
        self, entity_id: str, target: float
    ) -> None:
        """Set Sonoff target only if current mode is confirmed HEAT."""
        # Another valve may have reported a new frost value during start.
        if not self._valid_working_target(target):
            return
        state = self.hass.states.get(entity_id)
        if state is None or state.state != MODE_HEAT:
            _LOGGER.warning(
                "[%s] SAFETY: blocked set_temperature(%s) to %s "
                "because state=%s",
                self.zone_name,
                target,
                entity_id,
                None if state is None else state.state,
            )
            return

        await self._send_target(state, target)

    async def _set_moes_off(self) -> None:
        await self._set_moes_mode(MODE_OFF)

    async def _set_moes_off_and_mirror_frost(
        self,
        preferred_entity: str | None = None,
    ) -> None:
        """Turn Moes OFF and force the learned Sonoff frost value visually."""
        frost = self._display_frost_target(preferred_entity)

        moes_before = self.hass.states.get(self.thermostat)
        if moes_before is None:
            return

        current_target = self._target(moes_before)
        if (
            self.thermostat not in self._target_rechecks
            and moes_before.state == MODE_HEAT
            and self._valid_working_target(current_target)
        ):
            self._working_target = current_target
            await self._save_state()

        if self.mirror_frost_to_moes and frost is not None:
            if moes_before.state != MODE_OFF:
                _LOGGER.warning(
                    "[%s] OFF visual sync: preloading Moes frost target %s°C "
                    "before HVAC OFF",
                    self.zone_name,
                    frost,
                )
                await self._set_moes_target(frost)

        await self._set_moes_mode(MODE_OFF)

        deadline = monotonic() + 5.0
        while monotonic() < deadline:
            state = self.hass.states.get(self.thermostat)
            if state is not None and state.state == MODE_OFF:
                break
            await asyncio.sleep(0.10)

        if not self.mirror_frost_to_moes or frost is None:
            return
        if self._desired_mode != MODE_OFF:
            return

        # Check the result of the third write too, without an extra retry.
        for attempt in range(1, 5):
            state = self.hass.states.get(self.thermostat)
            shown = self._target(state)
            if state is not None and state.state == MODE_OFF and not self._different(
                shown, frost
            ):
                _LOGGER.debug(
                    "[%s] OFF visual sync OK: Moes OFF / %s°C",
                    self.zone_name,
                    shown,
                )
                return

            if attempt == 4:
                break
            _LOGGER.warning(
                "[%s] OFF visual sync retry %s/3: Moes state=%s target=%s, "
                "forcing frost=%s°C",
                self.zone_name,
                attempt,
                None if state is None else state.state,
                shown,
                frost,
            )
            await self._set_moes_target(frost)
            await asyncio.sleep(0.60)

        _LOGGER.error(
            "[%s] OFF visual sync FAILED after retries: Moes state=%s "
            "target=%s expected_frost=%s",
            self.zone_name,
            None if state is None else state.state,
            self._target(state),
            frost,
        )

    def _valid_working_target(self, value: float | None) -> TypeGuard[float]:
        """Use the same zone-wide frost check for both directions."""
        return value is not None and not any(
            abs(value - frost) <= TARGET_TOLERANCE
            for frost in self._known_frost_values
        )

    async def _set_moes_mode(self, mode: str) -> None:
        state = self.hass.states.get(self.thermostat)
        if state is None or state.state == mode:
            return
        self._expect(self._expected_mode, self.thermostat, mode)
        await self._call_climate(
            "set_hvac_mode",
            self.thermostat,
            {"hvac_mode": mode},
        )

    async def _set_moes_target(self, target: float) -> None:
        state = self.hass.states.get(self.thermostat)
        if state is None:
            return
        await self._send_target(state, target)

    async def _send_target(self, state: State, target: float) -> None:
        """Track the sent sequence before calling HA, which can echo immediately."""
        entity_id = state.entity_id
        now = monotonic()
        pending = self._expected_target.get(entity_id)
        if pending and pending.expires <= now:
            pending = None
        # A dial can return to the displayed value while a different write
        # is still in flight. Send the final value in that case as well.
        if not self._different(self._target(state), target) and (
            pending is None or not self._different(pending.value, target)
        ):
            return

        self._cancel_target_recheck(entity_id)
        earlier = {}
        if (
            pending and state.state == MODE_HEAT
            and self._valid_working_target(target)
            and self._valid_working_target(pending.value)
        ):
            earlier = {
                v: expiry for v, expiry in pending.earlier.items()
                if expiry > now and self._different(v, target)
            }
            if self._different(pending.value, target):
                earlier[pending.value] = pending.expires
            if len(earlier) > MAX_INTERMEDIATE_TARGETS:
                del earlier[min(earlier, key=earlier.__getitem__)]
        batch = _TargetBatch(target, now + EXPECTED_TIMEOUT, earlier)
        self._expected_target[entity_id] = batch
        ok = await self._call_climate(
            "set_temperature", entity_id, {"temperature": target}
        )
        if not ok and self._expected_target.get(entity_id) is batch:
            self._expected_target.pop(entity_id)
            self._cancel_target_recheck(entity_id)

    def _cancel_target_recheck(self, entity_id: str) -> None:
        task = self._target_rechecks.pop(entity_id, None)
        if task is not None:
            task.cancel()

    def _target_report(
        self, old: State | None, new: State, value: float | None, changed: bool
    ) -> bool:
        """Classify a target report separately from any simultaneous mode change."""
        entity_id = new.entity_id
        self._cancel_target_recheck(entity_id)
        batch = self._expected_target.get(entity_id)
        if batch is None:
            return False
        now = monotonic()
        if now >= batch.expires or value is None:
            self._expected_target.pop(entity_id)
            return False
        user_id = getattr(getattr(new, "context", None), "user_id", None)
        if changed and not self._different(batch.value, value):
            # Close the entire batch so a subsequent dial turn back to an
            # earlier setting is accepted immediately.
            self._expected_target.pop(entity_id)
            return not user_id or not self._different(self._working_target, value)
        if old is None or old.state != MODE_HEAT or new.state != MODE_HEAT:
            self._expected_target.pop(entity_id)
            return False
        if user_id or not any(
            expiry > now and not self._different(v, value)
            for v, expiry in batch.earlier.items()
        ):
            batch.earlier.clear()
            return False

        # A superseded echo must not replace the target or consume the
        # final acknowledgement. A physical adjustment may look identical.
        # If it persists when the batch expires, honour the device.
        self._target_rechecks[entity_id] = self.hass.async_create_task(
            self._recheck_target(old, new, batch)
        )
        return True

    async def _recheck_target(
        self, old: State, report: State, batch: _TargetBatch
    ) -> None:
        entity_id = report.entity_id
        await asyncio.sleep(max(0.0, batch.expires - monotonic()))
        if self._expected_target.get(entity_id) is not batch:
            return
        self._target_rechecks.pop(entity_id, None)
        self._expected_target.pop(entity_id)
        current = self.hass.states.get(entity_id)
        if (
            current is None or current.state != MODE_HEAT
            or self._desired_mode != MODE_HEAT
            or self._different(self._target(current), self._target(report))
            or self._different(self._working_target, batch.value)
        ):
            return
        if entity_id == self.thermostat:
            await self._handle_moes(old, current)
        else:
            await self._handle_sonoff(old, current)

    async def _mirror_current_frost_to_moes(
        self, preferred_entity: str | None = None
    ) -> None:
        """Mirror the learned Sonoff frost target to Moes while zone is OFF."""
        if not self.mirror_frost_to_moes:
            return
        if self._desired_mode != MODE_OFF:
            return
        await self._set_moes_off_and_mirror_frost(
            preferred_entity=preferred_entity
        )

    def _display_frost_target(
        self, preferred_entity: str | None = None
    ) -> float | None:
        """Choose deterministic frost value for Moes visual display."""
        # Use learned values only. A raw OFF report can still show the last
        # heating target until the valve sends its separate temperature update.
        for valve in self.valves:
            if valve in self._frost_targets:
                return self._frost_targets[valve]

        # If the first valve is unavailable, use the event source/any learned value.
        if preferred_entity is not None:
            value = self._frost_targets.get(preferred_entity)
            if value is not None:
                return value

        for valve in self.valves:
            value = self._frost_targets.get(valve)
            if value is not None:
                return value

        return self.frost_temp_fallback

    async def _call_climate(
        self,
        service: str,
        entity_id: str,
        extra: dict[str, Any],
    ) -> bool:
        data = {"entity_id": entity_id, **extra}
        _LOGGER.warning(
            "[%s] climate.%s -> %s data=%s",
            self.zone_name,
            service,
            entity_id,
            extra,
        )
        try:
            await self.hass.services.async_call(
                "climate", service, data, blocking=True
            )
            return True
        except Exception:
            _LOGGER.exception(
                "[%s] climate.%s failed for %s",
                self.zone_name,
                service,
                entity_id,
            )
            return False

    def _cancel_bridge_start(self, entity_id: str) -> None:
        self._start_generation[entity_id] = (
            self._start_generation.get(entity_id, 0) + 1
        )
        self._bridge_starting.pop(entity_id, None)
        task = self._start_tasks.pop(entity_id, None)
        if task is not None:
            task.cancel()

    def _cancel_manual_start(self, entity_id: str) -> None:
        task = self._manual_start_tasks.pop(entity_id, None)
        if task is not None:
            task.cancel()

    @staticmethod
    def _target(state: State | None) -> float | None:
        if state is None:
            return None
        value = state.attributes.get(ATTR_TEMPERATURE)
        if isinstance(value, (int, float)):
            return float(value)
        return None

    @staticmethod
    def _different(
        a: float | None, b: float | None
    ) -> bool:
        if a is None and b is None:
            return False
        if a is None or b is None:
            return True
        return (
            abs(float(a) - float(b)) > TARGET_TOLERANCE
        )

    def _expect(
        self,
        bucket: dict[str, _ExpectedValue],
        entity_id: str,
        value: Any,
    ) -> None:
        bucket[entity_id] = _ExpectedValue(
            value=value,
            expires=monotonic() + EXPECTED_TIMEOUT,
        )

    def _consume_expected(
        self,
        bucket: dict[str, _ExpectedValue],
        entity_id: str,
        value: Any,
    ) -> bool:
        expected = bucket.get(entity_id)
        if expected is None:
            return False
        if monotonic() > expected.expires:
            bucket.pop(entity_id, None)
            return False

        if expected.value == value:
            bucket.pop(entity_id, None)
            return True
        return False

    async def _save_state(self) -> None:
        # A newly learned OFF target can invalidate an earlier candidate.
        if not self._valid_working_target(self._working_target):
            self._working_target = None
        await self._store.async_save(
            {
                "working_target": self._working_target,
                "desired_mode": self._desired_mode,
                "frost_targets": dict(self._frost_targets),
            }
        )
