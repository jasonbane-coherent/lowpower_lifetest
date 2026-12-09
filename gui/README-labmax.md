# LabMax shelf configuration

The GUI accepts a top-level `labmaxes` array with one RS-232 meter assignment per shelf:

```json
"labmaxes": [
  { "shelf": 1, "com_port": "COM10" },
  { "shelf": 2, "com_port": "" },
  { "shelf": 3, "com_port": "" }
]
```

Each configured meter uses 19200 baud, 8 data bits, no parity, one stop bit. The monitor identifies the LabMax, configures continuous `LAST` readings, starts acquisition, and polls `FETCH:NREcords?` / `FETCH:NEXT?` on a worker thread. The configured baud is currently fixed at 19200 to match the existing tested script.

The GUI can also read legacy `power_max_com_channel` values on laser records. If the same COM port is assigned to multiple shelves, it reports a port conflict and does not open that port. A single RS-232 device should only be assigned to one shelf monitor.

The worker reports the latest parsed power value, last sample age, connection state, error, sample count, and cumulative serial bytes. It never waits for the LabMax in the GUI thread.
