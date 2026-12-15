# PicoScope configuration notes

The `scopes` array in `laser_config.json` describes instrument identity and per-shelf waveform channels. PicoSDK discovery and live capture run in background threads. The GUI does not use COM ports for PicoScope detection.

Set the physical scope serial number to associate a detected device with a configured scope. For example:

```json
{
  "scope_id": "PICO_2CH_TEST",
  "model": "PicoScope 3205D",
  "interface": "PicoSDK USB",
  "sdk_driver": "ps3000a",
  "serial_number": "YOUR_SCOPE_SERIAL",
  "channels_by_shelf": {
    "3": { "trigger_channel": "EXT", "waveform_channel": "B" }
  }
}
```

If only one scope is configured for a driver and exactly one matching scope is detected, it is associated automatically. If multiple scopes use the same driver, add each `serial_number` so the GUI can map each physical unit correctly. `sdk_driver` defaults to `ps3000a` and should match the scope model's PicoSDK API family.

The SDK enumeration reports unopened compatible scopes. A scope already opened by another program may not appear; close PicoScope LiveView or other applications if the GUI reports no available unit. Live capture opens the scope by its configured serial number. When multiple scopes use the same SDK driver, set a serial number for each one before opening live view.

Current draft topology:

- `PICO_4CH`: planned 4-channel unit; Shelves 2 and 3 use the EXT trigger input and waveform channels D and B.
- `PICO_2CH_TEST`: test unit identified from `Tools/picoscope_liveview.py` as a PicoScope 3205D; Shelf 1 uses EXT and waveform channel B.

The discovery monitor uses `ps3000aEnumerateUnits` for device availability; the live worker uses `ps3000aOpenUnit` for acquisition. COM12 is not used for either operation.

The channel map uses this shape. `trigger_channel` is `EXT` for the dedicated external trigger input, and `waveform_channel` is the analog input sampled for the pulse:

```json
{
  "scope_id": "PICO_2CH_TEST",
  "model": "PicoScope 3205D",
  "interface": "PicoSDK USB",
  "sdk_driver": "ps3000a",
  "serial_number": "",
  "channels_by_shelf": {
    "3": { "trigger_channel": "EXT", "waveform_channel": "B" }
  }
}
```

## Live waveform capture and signal generator

The top-level `scope_live_view` settings request 50 triggered waveforms per average, a one-second update target, and a 1 ms capture window. If `external_trigger_edge` or `external_trigger_threshold_mv` is omitted, the defaults are `rising` and 80 mV. The worker asks the SDK for the fastest timebase whose available memory can hold the complete window. It captures the configured waveform channel and, when `trigger_channel` is an analog channel (A–D), also captures that trigger channel. The live chart shows the trigger in its own voltage lane and the waveform in millivolts on a shared time axis. The dedicated EXT input can trigger the scope, but is not digitized as a trace; shelves configured with `trigger_channel: "EXT"` therefore show only the waveform. The waveform time axis is offset by the configured pre-trigger sample count, placing the trigger at 0 ms. The plot shows ten horizontal time divisions and highlights the trigger line. When the pulse repetition rate is lower than the requested update rate, updates naturally take longer while collecting 50 real triggers.

For a 0–120 mV signal, the worker uses the ±100 mV input range with a −60 mV analog offset to center the waveform in the ADC range. If a model does not accept that offset, it falls back to ±200 mV. The PicoScope 3205D supports up to 1 GS/s with one analog input active; actual sample count and timebase are selected by the SDK. See Pico Technology's [3000 Series specifications](https://www.picotech.com/oscilloscope/3000/picoscope-3000-oscilloscope-specifications) and [3000 Series A API guide](https://www.picotech.com/download/manuals/picoscope-3000-series-a-api-programmers-guide.pdf) for model-specific limits and EXT trigger scaling.

Opening a laser Details page starts live capture for that shelf. The generator is armed only when **Start test signal** is clicked. It waits for the PicoScope's configured EXT input edge and threshold, then emits one arbitrary-waveform cycle per trigger. Defaults match `Tools/siggen_test.py`: `data/SigGen_20261209.csv`, 1.5 kHz, 120 mV peak-to-peak, and 60 mV offset, producing a nominal 0–120 mV signal. **Stop signal** returns the output to 0 V while the scope remains open. Closing the page stops acquisition and returns the generator output to 0 V. The PicoScope output connector is the generator output; connect it to the intended scope/fixture path before arming it.

Previously saved fall-time values are plotted from the laser's historical CSV files. New live fall-time readings remain visible on the page but are not added to the historical graph, per-laser measurement CSV files, or JSONL telemetry. Power history continues to load from existing data files.

## Logging and telemetry storage

The top-level `storage` config supports `log_directory`, `data_directory`, and `log_level`. Relative directories are resolved from the folder containing `laser_config.json`. The current example uses `logs`, `data`, and `DEBUG`. Application diagnostics append to `logs/lifetest.log`; Arduino status, LabMax power readings, and averaged scope results append as JSON Lines to `data/telemetry-YYYY-MM-DD.jsonl`.

## Shelf pages and Zaber positioning

Shelf pages open maximized by default. Change `SHELF_PAGE_MODE` in `gui/lifetest_gui.py` to `"windowed"` or `"fullscreen"` to change that behavior. Each shelf page shows all eight positions, live Arduino and LabMax readings, configured laser details, a laser detail subpage, and a **Move rail to this laser** button.

The top-level `zaber` config selects `mode`: `simulated` is the default and never opens a COM port; `real` uses each laser's `zaber_com_port`, `zaber_device_number`, and `zaber_axis_number`. Target `location` accepts a number or a value such as `350 mm`. Real moves run on a worker thread and are refused when the stage axis is not homed. The shelf screen polls live rail position in real mode and shows the simulated position in simulation mode. Home is available in both modes. End requires a verified coordinate in `zaber.end_position_mm_by_shelf`, for example `"1": 1200.0`; it remains disabled while the target is unset. Motion requests and results are logged and recorded in the telemetry JSONL stream.
