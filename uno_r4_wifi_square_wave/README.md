# UNO R4 WiFi square-wave control

This starter sketch drives a square wave on Arduino UNO R4 WiFi digital pin 9 and accepts Wi-Fi commands over a small HTTP server.

## Setup

1. Open `uno_r4_wifi_square_wave.ino` in Arduino IDE.
2. Select **Arduino UNO R4 WiFi**.
3. Replace `YOUR_WIFI_SSID` and `YOUR_WIFI_PASSWORD`.
4. Upload the sketch and open Serial Monitor at `115200` baud.
5. Note the IP address printed by the board.

## Commands

From a computer on the same network:

```text
http://BOARD_IP/status
http://BOARD_IP/set?frequency=1000&duty=50
http://BOARD_IP/set?frequency=250&duty=25
http://BOARD_IP/stop
http://BOARD_IP/start
```

Frequency is limited to 1–10,000 Hz and duty cycle to 0–100 percent. The output is on **D9** and is 0–5 V relative to board ground. Connect the receiving instrument ground to the UNO ground.

## Important first-pass limitation

The waveform is scheduled in the main loop with `micros()`. Wi-Fi request handling can introduce timing jitter, especially at the upper end of the range. This is a bring-up/control prototype. For a production test fixture or precise high-frequency output, the next step should be moving generation to a hardware GPT/PWM timer while leaving Wi-Fi as the control plane.
