# Moes Thermostat – Sonoff Valve Synchronization

Home Assistant custom integration for safe bidirectional synchronization between a Moes/Tuya thermostat and one or more Sonoff TRVZB radiator valves.

## v0.2.8 — delayed replies during rapid temperature changes

When you turn the dial through 14.5 °C to 24 °C, the other device can report 14.5 °C several seconds later. While the final confirmation is pending, the bridge recognizes that intermediate value and keeps the selected 24 °C. This works in both directions and separately for each valve.

- A new setting during valve startup takes priority over the earlier restore request.
- The bridge tracks up to 128 recent intermediate values per device in memory. Each expires 20 seconds after it was sent. Confirming the final target clears the sequence immediately, so you can turn the dial back to a previous setting.
- A new temperature identified by Home Assistant as a user change, or a temperature outside the pending sequence, takes effect immediately. A physical adjustment to the exact same intermediate value can be indistinguishable from a delayed reply. If no final confirmation arrives and that setting persists, the bridge checks it again at the end of the 20-second window and applies it if still relevant.
- The last frost display retry now checks for success before logging a failure. The number of retries is unchanged.

Existing zones, entity IDs and stored data use the same format as v0.2.7. The update does not infer a temperature lost before installation.

## v0.2.7 — keep frost protection separate from heating

A late OFF confirmation from the thermostat could replace a valid heating setting with the displayed frost temperature. The bridge now checks the temperature separately from the mode, even after the 20-second command tracking window expires. A zone last set to 23 °C can display 7 °C while OFF and resume at 23 °C.

- Both directions check the configured frost fallback and the frost values learned for the zone. Earlier values remain protected during the current session to handle delayed reports. The tolerance is 0.05 °C.
- On a split valve report such as `heat/23 → off/23 → off/7`, the unchanged 23 °C is ignored for frost learning. The actual change to 7 °C supplies the frost value.
- A known frost temperature is reserved for protection. Other low settings are allowed. If an earlier version already lost the heating setting, select a valid target on Moes or on a Sonoff in HEAT.
- Existing zones, storage format, confirmation timeouts and retry limits are unchanged. Startup sends no commands.

Run `python -B -m unittest discover -s tests -v` from the repository root to test the controller with simulated Home Assistant states, services, time and storage.

## v0.2.6 — logging correction

- The successful `OFF visual sync OK` confirmation is now logged at DEBUG instead of WARNING.
- Retry warnings, safety warnings and final failure errors retain their existing levels.
- Synchronization commands, timing, persistent state and configuration are unchanged from 0.2.5.
- Update the existing integration files and restart Home Assistant; keep the existing configured zones.

Previous release notes and behavior follow below.

## v0.2.3

This version adds dynamic frost-target handling and optional visual OFF synchronization.

### New behavior

- A Sonoff temperature update while the valve is `off` supplies its frost setting. See the split-report handling in v0.2.7 above.
- The frost target is learned dynamically per Sonoff valve and is never accepted as `working_target`.
- Optional **Mirror Sonoff frost target on Moes while OFF** setting.
- When visual mirroring is enabled:
  - both devices can show the same frost value while OFF;
  - the real heating target is stored separately;
  - the real target is restored automatically when heating starts.
- `working_target` and learned frost targets are persisted across Home Assistant restarts.
- A valid Moes target selected while OFF becomes the next heating target. With visual mirroring enabled, the display then returns to the frost value while remaining OFF.

## Core safety rule

The bridge **never calls `climate.set_temperature` on a Sonoff valve while that valve is `off`**.

Safe Sonoff start sequence:

```text
OFF
→ set_hvac_mode("heat")
→ wait for confirmed HEAT
→ ignore temporary HEAT/frost target
→ wait for restored working target
→ set desired working target
```

## Bidirectional behavior

### Moes → Sonoff

- Moes OFF → Sonoff OFF.
- Moes HEAT → safely start Sonoff, then apply working target.
- Moes target change in HEAT → Sonoff target change.
- Moes target change in OFF → save as next `working_target`; Sonoff stays OFF.

### Sonoff → Moes

- Sonoff HEAT target change → Moes receives the new working target.
- Sonoff OFF → Moes OFF.
- Sonoff OFF target change (for example frost 7°C → 10°C) → learned as frost only; never propagated as working target.
- Sonoff OFF → HEAT → wait until a non-frost target appears before propagating it.

## Configuration

Each bridge entry has:

- Zone name
- One Moes/Tuya climate entity
- One or more Sonoff TRVZB climate entities
- **Mirror Sonoff frost target on Moes while OFF** (optional)
- Fallback frost temperature (used for display until the real OFF value is learned and always excluded from heating targets)

For multi-valve zones, the first selected Sonoff valve is used as the preferred visual frost source.

## HACS

1. Add this repository to HACS as a custom **Integration** repository.
2. Install or update to release `v0.2.8`. See [Romanian update instructions](INSTALL_RO.md).
3. Restart Home Assistant.
4. Open **Settings → Devices & services → Tuya ↔ Sonoff Climate Bridge**.
5. Keep existing entries. On first installation, configure one entry per zone.


### v0.2.2 fix

Fixed OFF visual synchronization ordering:

```text
Sonoff -> OFF
Moes -> OFF
wait until Moes reports OFF
Moes target -> learned Sonoff frost target (7°C / 10°C / etc.)
```

This fixes the case where Moes successfully turned OFF but kept the previous
working target on screen instead of showing the Sonoff frost value.


## Project assets

- `custom_components/tuya_sonoff_climate_bridge/brand/icon.png`
- `custom_components/tuya_sonoff_climate_bridge/brand/icon@2x.png`


## v0.2.3

- Visual frost mirroring is now **enabled by default**.
- Fixes upgraded config entries that did not contain the new mirror option.
- Robust Moes OFF visual sequence:
  1. preserve `working_target`;
  2. preload learned Sonoff frost target on Moes;
  3. set Moes HVAC mode to OFF;
  4. wait for confirmed OFF;
  5. verify displayed target;
  6. retry up to three times if needed.
- Adds explicit log messages for OFF visual synchronization.
- Adds repository branding:
  - `brand/icon.png` (256×256)
  - `brand/icon@2x.png` (512×512)


## v0.2.4

Brand asset path fixed for Home Assistant 2026.3+.

Correct structure:

```text
custom_components/
└── tuya_sonoff_climate_bridge/
    └── brand/
        ├── icon.png
        └── icon@2x.png
```

The previous repository-root `brand/` folder was not the location used by Home Assistant for local custom-integration branding.


## v0.2.5

Startup/persistent-state cleanup:

- `Bridge started` is now logged at INFO instead of WARNING.
- A persisted `working_target` that matches a learned Sonoff frost target is invalidated automatically.
- Old contaminated values such as 7°C or 10°C are cleared from persistent storage when they match known frost targets.
- Historical learned frost targets are also considered during cleanup, so changing Sonoff frost protection later does not preserve an old contaminated working target.
- No replacement working temperature is guessed.
- If no valid working target exists, the bridge waits until a real Moes target or a valid Sonoff HEAT target is received.
