# PicoScope configuration notes

The `scopes` array in `laser_config.json` describes instrument identity and per-shelf channel roles. The GUI polls PicoSDK discovery in a background thread every three seconds and displays SDK availability per shelf. It does not use COM ports for PicoScope detection.

Set the physical scope serial number to associate a detected device with a configured scope. For example:

```json
{
  "scope_id": "PICO_2CH_TEST",
  "model": "PicoScope 3205D",
  "interface": "PicoSDK USB",
  "sdk_driver": "ps3000a",
  "serial_number": "YOUR_SCOPE_SERIAL",
  "channels_by_shelf": {
    "3": { "trigger_channel": "A", "waveform_channel": "B" }
  }
}
```

If only one scope is configured for a driver and exactly one matching scope is detected, it is associated automatically. If multiple scopes use the same driver, add each `serial_number` so the GUI can map each physical unit correctly. `sdk_driver` defaults to `ps3000a` and should match the scope model's PicoSDK API family.

The SDK enumeration reports unopened compatible scopes. A scope already opened by another program may not appear; close PicoScope LiveView or other applications if the GUI reports no available unit. This monitor discovers connectivity only; waveform acquisition and channel setup remain separate work.

Current draft topology:

- `PICO_4CH`: planned 4-channel unit; Shelves 2 and 3 use C as trigger and D for waveform on Shelf 2, and A/B on Shelf 3.
- `PICO_2CH_TEST`: test unit identified from `Tools/picoscope_liveview.py` as a PicoScope 3205D; Shelf 1 uses A as trigger and B for waveform.

The live-view script uses `ps3000aOpenUnit` for waveform acquisition. This monitor uses `ps3000aEnumerateUnits` for nonintrusive discovery and serial-number matching. COM12 is not used for either operation.

The channel map uses this shape:

```json
{
  "scope_id": "PICO_2CH_TEST",
  "model": "PicoScope 3205D",
  "interface": "PicoSDK USB",
  "sdk_driver": "ps3000a",
  "serial_number": "",
  "channels_by_shelf": {
    "3": { "trigger_channel": "A", "waveform_channel": "B" }
  }
}
```

## Logging and telemetry storage

The top-level `storage` config supports `log_directory`, `data_directory`, and `log_level`. Relative directories are resolved from the folder containing `laser_config.json`. The current example uses `logs`, `data`, and `DEBUG`. Application diagnostics append to `logs/lifetest.log`; Arduino status and LabMax power readings append as JSON Lines to `data/telemetry-YYYY-MM-DD.jsonl`. Raw scope waveforms are not persisted yet because scope acquisition is not integrated into the GUI.

## Shelf pages and Zaber positioning

Shelf pages open maximized by default. Change `SHELF_PAGE_MODE` in `gui/lifetest_gui.py` to `"windowed"` or `"fullscreen"` to change that behavior. Each shelf page shows all eight positions, live Arduino and LabMax readings, configured laser details, a laser detail subpage, and a **Move rail to this laser** button.

The top-level `zaber` config selects `mode`: `simulated` is the default and never opens a COM port; `real` uses each laser's `zaber_com_port`, `zaber_device_number`, and `zaber_axis_number`. Target `location` accepts a number or a value such as `350 mm`. Real moves run on a worker thread and are refused when the stage axis is not homed. The shelf screen polls live rail position in real mode and shows the simulated position in simulation mode. Home is available in both modes. End requires a verified coordinate in `zaber.end_position_mm_by_shelf`, for example `"1": 1200.0`; it remains disabled while the target is unset. Motion requests and results are logged and recorded in the telemetry JSONL stream.
