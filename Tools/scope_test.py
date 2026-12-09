"""Verify and capture from a PicoScope 3205D using the PicoSDK."""

from ctypes import byref, c_float, c_int16, c_int32, create_string_buffer
import csv
import os
from datetime import datetime, timezone
from pathlib import Path
import time

SDK_LIB = Path(os.environ.get("PICOSCOPE_SDK_LIB", r"C:\Program Files\Pico Technology\SDK\lib"))
OUTPUT = Path(os.environ.get("PICOSCOPE_TEST_OUTPUT", str(Path(os.environ.get("TEMP", ".")) / "picoscope_chA_test.csv")))
SAMPLES = 10_000
TIMEBASE = 14
PRE_TRIGGER = 500
POST_TRIGGER = SAMPLES - PRE_TRIGGER
VOLTAGE_RANGE_INDEX = 8
TRIGGER_LEVEL_V = 0.5


def main() -> None:
    os.environ["PATH"] = str(SDK_LIB) + os.pathsep + os.environ.get("PATH", "")
    from picosdk.ps3000a import ps3000a

    handle = c_int16()
    try:
        count, serials, serial_length = c_int16(), create_string_buffer(256), c_int16(256)
        status = ps3000a.ps3000aEnumerateUnits(byref(count), serials, byref(serial_length))
        if status != 0 or count.value == 0:
            raise RuntimeError(f"No PicoScope found (status 0x{status:08x})")
        print(f"Found {count.value} PicoScope unit(s): {serials.value.decode(errors='replace')}")

        status = ps3000a.ps3000aOpenUnit(byref(handle), None)
        if status != 0:
            raise RuntimeError(f"Could not open PicoScope (status 0x{status:08x})")

        info = {}
        for info_id, name in ((0, "driver"), (3, "model"), (4, "serial"), (5, "calibration")):
            buffer, length = create_string_buffer(128), c_int16()
            ps3000a.ps3000aGetUnitInfo(handle, buffer, 128, byref(length), info_id)
            info[name] = buffer.value.decode(errors="replace")
        print(f"Connected: {info['model']} serial {info['serial']}")

        interval_ns, max_samples = c_float(), c_int32()
        status = ps3000a.ps3000aGetTimebase2(handle, TIMEBASE, SAMPLES, byref(interval_ns), 0, byref(max_samples), 0)
        if status != 0:
            raise RuntimeError(f"Timebase setup failed (status 0x{status:08x})")
        status = ps3000a.ps3000aSetChannel(handle, 0, 1, 1, VOLTAGE_RANGE_INDEX, 0.0)
        if status != 0:
            raise RuntimeError(f"Channel setup failed (status 0x{status:08x})")
        status = ps3000a.ps3000aSetSimpleTrigger(handle, 1, 0, int(TRIGGER_LEVEL_V / 10.0 * 32767), 2, 0, 1000)
        if status != 0:
            raise RuntimeError(f"Trigger setup failed (status 0x{status:08x})")

        buffer = (c_int16 * SAMPLES)()
        ps3000a.ps3000aSetDataBuffer(handle, 0, buffer, SAMPLES, 0, 0)
        status = ps3000a.ps3000aRunBlock(handle, PRE_TRIGGER, POST_TRIGGER, TIMEBASE, 0, None, 0, None, None)
        if status != 0:
            raise RuntimeError(f"Capture start failed (status 0x{status:08x})")
        ready = c_int16()
        while not ready.value:
            ps3000a.ps3000aIsReady(handle, byref(ready))
            time.sleep(0.005)

        actual_samples = c_int32(SAMPLES)
        status = ps3000a.ps3000aGetValues(handle, 0, byref(actual_samples), 1, 0, 0, None)
        if status != 0:
            raise RuntimeError(f"Waveform read failed (status 0x{status:08x})")

        OUTPUT.parent.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now(timezone.utc).isoformat()
        with OUTPUT.open("w", newline="", encoding="utf-8") as file:
            writer = csv.writer(file)
            writer.writerow(["# model", info["model"]])
            writer.writerow(["# serial", info["serial"]])
            writer.writerow(["# acquisition_timestamp_utc", timestamp])
            writer.writerow(["# sample_interval_ns", interval_ns.value])
            writer.writerow(["sample", "time_s", "voltage_V"])
            for index, raw_value in enumerate(buffer[:actual_samples.value]):
                time_s = (index - PRE_TRIGGER) * interval_ns.value / 1e9
                writer.writerow([index + 1, time_s, raw_value * 10.0 / 32767.0])
        print(f"Capture succeeded: {actual_samples.value} samples at {interval_ns.value:g} ns/sample")
        print(f"Saved: {OUTPUT}")
    finally:
        if handle.value:
            ps3000a.ps3000aCloseUnit(handle)
            print("PicoScope closed cleanly")


if __name__ == "__main__":
    main()
