# LowPower Laser Controller

This directory contains an independent GUI-oriented firmware copy based on `CSeries_Laser_Controller.ino`. The source now has compile-time implementations for Arduino UNO R3 (AVR) and UNO R4 WiFi (Renesas), leaving the original CSeries sketch untouched.

- `LowPower_Laser_Controller.ino` — CSeries-derived controller with newline-delimited JSON USB serial status and command handling.
- `GUI Serial Protocol.md` — protocol version 1 message and command contract.
- `Pseudo Code Outline.md` — copied functional outline from the CSeries baseline; update this as GUI-protocol behavior is revised.

## Initial GUI protocol

115200 baud. JSON objects are sent one per line. The controller publishes a startup `HELLO`, periodic `STATUS`, and responds to `HELLO`, `GET_STATUS`, `STOP`, and `SET_MEASUREMENT` commands with explicit acknowledgments. Setpoint writes are intentionally rejected in version 1. The physical Enable Switch and all existing firmware interlocks remain required to operate.

For UNO R4 WiFi, the D9 modulation output uses the board core's timer-backed PWM API. Verify requested PRF and pulse width on an oscilloscope for each profile before connecting a powered laser. The R4 EEPROM is emulated storage; validate its retention and endurance behavior with the intended checkpoint schedule.

Both UNO R3 and UNO R4 WiFi builds have been compile-checked with the installed Arduino cores. Hardware timing, sensor capture accuracy, watchdog reset behavior, and measurement behavior still require bench verification without a powered laser.
