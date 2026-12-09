"""PicoScope 3205D live waveform acquisition."""

from __future__ import annotations

import csv
import os
import threading
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

SDK_LIB = Path(os.environ.get("PICOSCOPE_SDK_LIB", r"C:\\Program Files\\Pico Technology\\SDK\\lib"))

# Easy-to-adjust acquisition settings
ACQUISITION_RATE_S = 0.1       # Seconds between live acquisitions
HORIZONTAL_WINDOW_S = 0.00150    # Total waveform window, in seconds
SAMPLES_PER_CAPTURE = 10000
DISPLAY_POINTS = 1200
PRE_TRIGGER_PERCENT = 2
TRIGGER_LEVEL_V = 0.5
EXTERNAL_TRIGGER_SOURCE = 4  # PS3000A_EXTERNAL
EXTERNAL_TRIGGER_LEVEL_MV = 500
AUTO_TRIGGER_MS = 100
VOLTAGE_RANGE_INDEX = 8         # Approximately +/-10 V
FALL_TIME_HIGH_PERCENT = 80
FALL_TIME_LOW_PERCENT = 20

@dataclass
class ScopeWaveform:
    time_s: list[float]
    voltage_v: list[float]
    fall_time_s: float | None
    average_voltage_v: list[float] | None = None

def _load_driver():
    sdk = str(SDK_LIB)
    if sdk not in os.environ.get("PATH", "").split(os.pathsep):
        os.environ["PATH"] = sdk + os.pathsep + os.environ.get("PATH", "")
    from picosdk.ps3000a import ps3000a
    return ps3000a

class PicoScopeLiveView:
    def __init__(self, on_waveform: Callable[[ScopeWaveform], None], on_error: Callable[[str], None]):
        self.on_waveform, self.on_error = on_waveform, on_error
        self._driver = self._handle = self._thread = None
        self._stop = threading.Event()
        self.average_window = deque(maxlen=1000)
        self.average_count = 10

    @property
    def connected(self) -> bool:
        return self._handle is not None

    def connect(self, trigger_level_v: float = TRIGGER_LEVEL_V) -> str:
        from ctypes import byref, c_int16
        self._driver = _load_driver()
        self._handle = c_int16()
        status = self._driver.ps3000aOpenUnit(byref(self._handle), None)
        if status != 0:
            self._handle = None
            raise RuntimeError(f"PicoScope open failed (status 0x{status:08x})")
        model_buffer = __import__("ctypes").create_string_buffer(64)
        model_length = c_int16()
        self._driver.ps3000aGetUnitInfo(self._handle, model_buffer, 64, byref(model_length), 3)
        if "3205" not in model_buffer.value.decode(errors="replace"):
            self.disconnect()
            raise RuntimeError(f"Expected PicoScope 3205D, found {model_buffer.value.decode(errors='replace')}")
        self.trigger_level_v = trigger_level_v
        self._stop.clear()
        self._thread = threading.Thread(target=self._acquisition_loop, daemon=True)
        self._thread.start()
        return "PicoScope 3205D connected"

    def disconnect(self) -> None:
        self._stop.set()
        if self._thread and self._thread.is_alive() and self._thread is not threading.current_thread(): self._thread.join(timeout=2)
        if self._handle is not None and self._driver is not None: self._driver.ps3000aCloseUnit(self._handle)
        self._handle = self._thread = None

    def _acquisition_loop(self) -> None:
        while not self._stop.is_set():
            try:
                waveform = self._capture_once()
                self.average_window.append(waveform)
                count = max(1, min(int(self.average_count), len(self.average_window)))
                recent = list(self.average_window)[-count:]
                waveform.average_voltage_v = [
                    sum(item.voltage_v[index] for item in recent) / len(recent)
                    for index in range(len(waveform.voltage_v))
                ]
                self.on_waveform(waveform)
                self._stop.wait(ACQUISITION_RATE_S)
            except Exception as error:
                if not self._stop.is_set(): self.on_error(str(error))
                self.disconnect(); return

    def _capture_once(self) -> ScopeWaveform:
        from ctypes import byref, c_float, c_int16, c_int32
        ps, handle = self._driver, self._handle
        samples = SAMPLES_PER_CAPTURE
        pre_trigger = int(samples * PRE_TRIGGER_PERCENT / 100)
        post_trigger = samples - pre_trigger
        # ps3000aGetTimebase2 returns the interval as a 32-bit float in ns.
        # Ask the device for each candidate so the requested window is based
        # on the actual 3205D timebase behavior.
        timebase = 3
        interval_ns, max_samples = c_float(), c_int32()
        while True:
            status = ps.ps3000aGetTimebase2(handle, timebase, samples, byref(interval_ns), 0, byref(max_samples), 0)
            if status != 0: raise RuntimeError(f"PicoScope timebase failed (status 0x{status:08x})")
            if interval_ns.value * samples >= HORIZONTAL_WINDOW_S * 1e9 or timebase >= 1000:
                break
            timebase += 1
        ps.ps3000aSetChannel(handle, 0, 1, 1, VOLTAGE_RANGE_INDEX, 0.0)
        status = ps.ps3000aSetSimpleTrigger(handle, 1, EXTERNAL_TRIGGER_SOURCE, EXTERNAL_TRIGGER_LEVEL_MV, 2, 0, AUTO_TRIGGER_MS)
        if status != 0: raise RuntimeError(f"PicoScope trigger failed (status 0x{status:08x})")
        buffer = (c_int16 * samples)()
        status = ps.ps3000aSetDataBuffer(handle, 0, buffer, samples, 0, 0)
        if status != 0: raise RuntimeError(f"PicoScope buffer failed (status 0x{status:08x})")
        status = ps.ps3000aRunBlock(handle, pre_trigger, post_trigger, timebase, 0, None, 0, None, None)
        if status != 0: raise RuntimeError(f"PicoScope capture failed (status 0x{status:08x})")
        ready = c_int16()
        while not ready.value and not self._stop.is_set():
            ps.ps3000aIsReady(handle, byref(ready)); time.sleep(0.005)
        if self._stop.is_set(): raise RuntimeError("Acquisition stopped")
        count = c_int32(samples)
        status = ps.ps3000aGetValues(handle, 0, byref(count), 1, 0, 0, None)
        if status != 0: raise RuntimeError(f"PicoScope read failed (status 0x{status:08x})")
        dt, scale = interval_ns.value / 1e9, 10.0 / 32767.0
        voltage = [value * scale for value in buffer[:count.value]]
        times = [(i - pre_trigger) * dt for i in range(count.value)]
        stride = max(1, len(voltage) // DISPLAY_POINTS)
        return ScopeWaveform(times[::stride], voltage[::stride], self._fall_time(times, voltage))

    @staticmethod
    def _timebase_for_window(samples: int) -> int:
        target_interval_ns = HORIZONTAL_WINDOW_S * 1e9 / samples
        if target_interval_ns <= 4:
            return max(1, int(target_interval_ns / 2))
        timebase, interval_ns = 3, 8
        while interval_ns < target_interval_ns and timebase < 1000:
            timebase += 1
            interval_ns *= 2
        return timebase

    @staticmethod
    def _fall_time(times, values):
        if len(values) < 2: return None
        low, high = min(values), max(values)
        high80 = low + FALL_TIME_HIGH_PERCENT / 100 * (high - low)
        low20 = low + FALL_TIME_LOW_PERCENT / 100 * (high - low)
        start = next((i for i, v in enumerate(values) if v >= high80), None)
        end = next((i for i in range((start or 0) + 1, len(values)) if values[i] <= low20), None)
        return None if start is None or end is None else times[end] - times[start]

    @staticmethod
    def save_csv(path: Path, waveform: ScopeWaveform, average_count: int = 10):
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", newline="", encoding="utf-8") as handle:
            writer = csv.writer(handle); writer.writerow(["# average_waveforms", average_count]); writer.writerow(["sample", "time_s", "voltage_v"])
            writer.writerows((i + 1, t, v) for i, (t, v) in enumerate(zip(waveform.time_s, waveform.voltage_v)))

