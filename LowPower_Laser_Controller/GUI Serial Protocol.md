# LowPower Laser Controller: GUI Serial Protocol

Protocol version 1 uses USB serial at 115200 baud with one JSON object per line. The Arduino never waits for a PC connection; local control and safety continue headlessly. The serial stream is machine-readable only.

## Startup and status

On boot, the controller sends:

```json
{"type":"HELLO","protocol":1,"firmware":"LowPower_Laser_Controller"}
```

It sends a `STATUS` JSON object once per second. It also sends one after `HELLO` or `GET_STATUS`. Status currently contains protocol version, elapsed time, controller state, configured life-test mode and phase, direct and filtered temperature, temperature validity, active setpoint (or `null`), physical enable and measurement-switch states, laser status inputs, commanded outputs, applied profile/PRF/duty, fan command, warning/fault, persistent operating counters, and EEPROM health.

Example (values are illustrative):

```json
{"type":"STATUS",
"protocol":1,"elapsed_s":12,"state":"WAITING_FOR_OFF_TO_ON","lt_mode":"STEADY_STATE","phase":"HEATING","temperature_c":null,"temperature_filtered_c":null,"temperature_valid":false,"setpoint_c":null,"enable_switch":false,"measurement_switch":false,"laser_ok":false,"temperature_ok":false,"voltage_ok":false,"control_enable":false,"modulation_on":false,"profile":"NONE","prf_hz":null,"duty_percent":null,"fan_on":true,"fan_request_percent":100.00,"warning":false,"fault":"NONE","cycle_count":0,"steady_seconds":0,"heat_seconds":0,"cool_seconds":0,"measurement_seconds":0,"eeprom_ok":true}
```

## Host commands

Send one newline-terminated JSON object:

| Command | Meaning | Response/constraints |
|---|---|---|
| `{"cmd":"HELLO"}` | Identify protocol and obtain current status | `ACK`, then `STATUS` |
| `{"cmd":"GET_STATUS"}` | Request current status | `ACK`, then `STATUS` |
| `{"cmd":"STOP"}` | Immediately request modulation and Control Enable OFF and cancel the active run | Always accepted; the next run requires physical Enable OFF followed by ON |
| `{"cmd":"SET_MEASUREMENT","value":true}` | Request Measurement Mode | Accepted only during a valid physically enabled run; firmware status/fault checks remain authoritative |
| `{"cmd":"SET_MEASUREMENT","value":false}` | Leave GUI-requested Measurement Mode | Returns to the configured life-test behavior if the physical Enable switch and safety checks still permit operation |
| `{"cmd":"SET_SETPOINT",...}` | Reserved for a later version | Rejected in v1; settings remain firmware-configured |

Responses use `{"type":"ACK","cmd":"...","ok":true}` or `{"type":"ERROR","cmd":"...","ok":false,"reason":"..."}`. Controller state changes and safety events are reported as `EVENT` objects or reflected in the next status packet.

## Safety and implementation notes

- A GUI command cannot bypass the physical Enable Switch, required feedback inputs, temperature validation, or latched faults.
- The GUI cannot start a laser in protocol v1. The physical Enable Switch OFF-to-ON transition is still required to arm a run.
- `STOP` sets outputs OFF immediately and clears the run request. A new physical OFF-to-ON transition is required before another run.
- GUI-requested Measurement Mode is cleared when the physical Enable Switch is OFF.
- PID settings and setpoints are not writable by serial in protocol v1. The GUI request is rejected explicitly.
- Do not send human-readable diagnostics on this serial connection. Firmware development messages must use the documented JSON format or go to a separate debug interface.
- The Arduino retains its local control behavior if USB disconnects; USB loss alone does not stop an otherwise valid non-measurement run. Application-side measurement communication-loss policy must issue `STOP` while that laser's measurement is active.
- This protocol copy is a first integration baseline and requires bench verification before hardware use.
- The LowPower sketch supports UNO R3 and UNO R4 WiFi through separate compile-time hardware backends. The R4 D9 PWM waveform must be checked on an oscilloscope for actual PRF and pulse width before powered-laser use.
- UNO R4 EEPROM uses emulated storage; validate retention and wear behavior under the configured checkpoint schedule.
