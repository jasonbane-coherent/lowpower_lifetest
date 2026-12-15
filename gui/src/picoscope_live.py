"""Threaded PicoScope rapid-block acquisition and optional AWG control."""

from __future__ import annotations

import ctypes
import csv
import importlib
import logging
import math
import os
import re
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

try:
    import numpy as np
except ImportError:  # GUI and scope discovery remain usable without the live-capture extra.
    np = None

from .picoscope_monitor import ACTIVE_SCOPE_IDS, ACTIVE_SCOPE_LOCK, SDK_LIB

LOGGER = logging.getLogger("lifetest.picoscope.live")
DISPLAY_POINTS = 1400
DEFAULT_CAPTURE = {
    "average_count": 50,
    "update_interval_s": 1.0,
    "horizontal_window_ms": 1.0,
    "signal_min_v": 0.0,
    "signal_max_v": 0.12,
    "external_trigger_threshold_mv": 80.0,
    "external_trigger_edge": "rising",
    "trigger_timeout_ms": 0,
    "pre_trigger_percent": 2.0,
}
DEFAULT_SIGNAL_GENERATOR = {
    "waveform_csv": "data/SigGen_20261209.csv",
    "frequency_hz": 1500.0,
    "peak_to_peak_uv": 120_000,
    "offset_uv": 60_000,
    "trigger_source": "EXT_IN",
    "trigger_edge": "rising",
    "trigger_threshold_mv": 1000.0,
    "shots": 2,
}


@dataclass
class LiveCaptureSnapshot:
    scope_id: str
    online: bool = False
    state: str = "idle"
    message: str = "Open a laser detail page to start live capture"
    owner: str = ""
    shelf: int | None = None
    waveform_channel: str = ""
    trigger_channel: str = ""
    average_count: int = 0
    sample_count: int = 0
    sample_interval_ns: float | None = None
    update_time: float | None = None
    fall_time_ns: float | None = None
    minimum_mv: float | None = None
    maximum_mv: float | None = None
    waveform_time_ms: list[float] = field(default_factory=list)
    waveform_mv: list[float] = field(default_factory=list)
    fall_points: list[dict[str, float | str]] = field(default_factory=list)
    trigger_values_v: list[float] = field(default_factory=list)
    signal_generator_active: bool = False
    signal_generator_message: str = "Output off"

    def public(self) -> dict[str, Any]:
        return asdict(self)


class PicoScopeLiveMonitor:
    """Own one SDK session per configured scope; all SDK calls stay off the UI thread."""

    def __init__(
        self,
        scopes: list[dict],
        capture_settings: dict | None = None,
        signal_generator_settings: dict | None = None,
        config_directory: Path | None = None,
        on_capture: Callable[[dict, dict], None] | None = None,
    ) -> None:
        self.capture_settings = {**DEFAULT_CAPTURE, **(capture_settings or {})}
        self.signal_generator_settings = {
            **DEFAULT_SIGNAL_GENERATOR, **(signal_generator_settings or {})
        }
        self.config_directory = (config_directory or Path.cwd()).resolve()
        self.on_capture = on_capture
        self._lock = threading.RLock()
        configs = {
            str(item.get("scope_id", "PICO")).strip() or "PICO": item
            for item in scopes if isinstance(item, dict)
        }
        driver_counts: dict[str, int] = {}
        for item in configs.values():
            driver = str(item.get("sdk_driver", "ps3000a")).strip().lower()
            driver_counts[driver] = driver_counts.get(driver, 0) + 1
        self._workers = {
            scope_id: _ScopeWorker(
                self, scope_id, item,
                require_serial=driver_counts.get(
                    str(item.get("sdk_driver", "ps3000a")).strip().lower(), 0
                ) > 1,
            )
            for scope_id, item in configs.items()
        }
        self._lifecycle_lock = threading.RLock()
        self._shutdown_requested = False

    def start(self) -> None:
        with self._lifecycle_lock:
            if self._shutdown_requested:
                return
            for worker in self._workers.values():
                if not worker._lifetest_started:
                    worker.start()
                    worker._lifetest_started = True

    def stop(self) -> None:
        with self._lifecycle_lock:
            self._shutdown_requested = True
            for worker in self._workers.values():
                worker.request_shutdown()

    def wait_stopped(self) -> None:
        with self._lifecycle_lock:
            workers = [
                worker for worker in self._workers.values()
                if worker._lifetest_started
            ]
        for worker in workers:
            worker.finished_event.wait()

    def snapshots(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            return {key: value.public() for key, value in self._snapshots.items()}

    def signal_generator_settings_for(self, scope_id: str) -> dict[str, Any]:
        worker = self._workers.get(scope_id)
        if not worker:
            return {}
        settings = dict(self.signal_generator_settings)
        if settings.get("trigger_edge") is None:
            settings["trigger_edge"] = self.capture_settings.get(
                "external_trigger_edge", "rising"
            )
        if settings.get("trigger_threshold_mv") is None:
            settings["trigger_threshold_mv"] = self.capture_settings.get(
                "external_trigger_threshold_mv", 80.0
            )
        return settings

    @property
    def _snapshots(self) -> dict[str, LiveCaptureSnapshot]:
        return {key: worker.snapshot for key, worker in self._workers.items()}

    def start_live(
        self, scope_id: str, owner: str, shelf: int, channel: str,
        laser_serial: str, trigger_channel: str = "EXT",
        trigger_edge: str | None = None,
        trigger_threshold_mv: float | None = None,
    ) -> tuple[bool, str]:
        worker = self._workers.get(scope_id)
        if not worker:
            return False, f"Scope {scope_id} is not configured"
        return worker.request_live(
            owner, shelf, channel, laser_serial, trigger_channel,
            trigger_edge, trigger_threshold_mv,
        )

    def stop_live(self, scope_id: str, owner: str) -> None:
        worker = self._workers.get(scope_id)
        if worker:
            worker.stop_live(owner)

    def start_signal_generator(self, scope_id: str, owner: str) -> tuple[bool, str]:
        worker = self._workers.get(scope_id)
        if not worker:
            return False, f"Scope {scope_id} is not configured"
        return worker.set_signal_generator(owner, True)

    def stop_signal_generator(self, scope_id: str, owner: str) -> None:
        worker = self._workers.get(scope_id)
        if worker:
            worker.set_signal_generator(owner, False)

    def _publish_capture(self, request: dict, result: dict) -> None:
        if self.on_capture:
            try:
                self.on_capture(request, result)
            except Exception:
                LOGGER.exception("PicoScope capture callback failed")


class _ScopeWorker(threading.Thread):
    def __init__(self, owner: PicoScopeLiveMonitor, scope_id: str,
                 config: dict, require_serial: bool) -> None:
        super().__init__(name=f"PicoScopeLive-{scope_id}", daemon=True)
        self.owner = owner
        self.scope_id = scope_id
        self.config = dict(config)
        self.require_serial = require_serial
        self.stop_event = threading.Event()
        self.wake_event = threading.Event()
        self.capture_cancel = threading.Event()
        self._state_lock = threading.RLock()
        self.finished_event = threading.Event()
        self._lifetest_started = False
        self._request: dict | None = None
        self._signal_generator_requested = False
        self._signal_owner = ""
        self._driver = None
        self._handle = None
        self._signal_active = False
        self.snapshot = LiveCaptureSnapshot(scope_id=scope_id)

    def request_live(self, owner: str, shelf: int, channel: str,
                     laser_serial: str, trigger_channel: str,
                     trigger_edge: str | None,
                     trigger_threshold_mv: float | None) -> tuple[bool, str]:
        channel = str(channel).strip().upper()
        if channel not in {"A", "B", "C", "D"}:
            return False, f"Invalid waveform channel {channel!r}"
        trigger_channel = str(trigger_channel or "EXT").strip().upper()
        if trigger_channel not in {"A", "B", "C", "D", "EXT"}:
            return False, f"Invalid trigger channel {trigger_channel!r}"
        edge_value = str(trigger_edge or "").strip().lower() or None
        if edge_value not in {None, "rising", "falling"}:
            return False, f"Invalid trigger edge {trigger_edge!r}"
        threshold_value = None if trigger_threshold_mv is None else float(trigger_threshold_mv)
        with self._state_lock:
            if self._request and self._request["owner"] != owner:
                return False, f"Scope is already streaming for {self._request['owner']}"
            self._request = {
                "owner": owner, "shelf": shelf, "channel": channel,
                "trigger_channel": trigger_channel,
                "trigger_edge": edge_value,
                "trigger_threshold_mv": threshold_value,
                "laser_serial": laser_serial,
            }
            self.capture_cancel.clear()
            self.snapshot.owner = owner
            self.snapshot.shelf = shelf
            self.snapshot.waveform_channel = channel
            self.snapshot.trigger_channel = trigger_channel
            self.snapshot.state = "connecting"
            self.snapshot.message = "Opening PicoScope SDK session"
        self.wake_event.set()
        return True, "Live capture requested"

    def stop_live(self, owner: str) -> None:
        with self._state_lock:
            if self._request and self._request["owner"] == owner:
                self._request = None
                self._signal_generator_requested = False
                self._signal_owner = ""
                self.capture_cancel.set()
                self.snapshot.state = "stopping"
                self.snapshot.message = "Stopping live capture"
        self.wake_event.set()

    def set_signal_generator(self, owner: str, enabled: bool) -> tuple[bool, str]:
        with self._state_lock:
            if enabled and (not self._request or self._request["owner"] != owner):
                return False, "Open live scope capture before starting the test signal"
            if not enabled and self._signal_owner not in {"", owner}:
                return False, "Signal generator is owned by another laser page"
            self._signal_owner = owner if enabled else ""
            self._signal_generator_requested = enabled
            settings = self.owner.signal_generator_settings
            if enabled:
                self.snapshot.signal_generator_message = (
                    f"Starting {float(settings['frequency_hz']):g} Hz test signal · "
                    f"{int(settings['offset_uv']) / 1000:g} mV offset · "
                    f"{int(settings['peak_to_peak_uv']) / 1000:g} mV p-p"
                )
            else:
                self.snapshot.signal_generator_message = "Stopping output · setting 0 V"
                self.snapshot.signal_generator_active = False
        self.wake_event.set()
        return True, "Signal generator command queued"

    def request_shutdown(self) -> None:
        with self._state_lock:
            self._request = None
            self._signal_generator_requested = False
            self._signal_owner = ""
        self.stop_event.set()
        self.capture_cancel.set()
        self.wake_event.set()

    def _request_copy(self) -> dict | None:
        with self._state_lock:
            return dict(self._request) if self._request else None

    def _signal_requested(self) -> bool:
        with self._state_lock:
            return self._signal_generator_requested

    def run(self) -> None:
        try:
            self._run_loop()
        finally:
            try:
                self._close_scope()
            finally:
                self.finished_event.set()

    def _run_loop(self) -> None:
        while not self.stop_event.is_set():
            request = self._request_copy()
            signal_requested = self._signal_requested()
            if not request and not signal_requested:
                if self._handle is not None:
                    self._close_scope()
                    self._set_snapshot(online=False, state="idle", message="Capture stopped")
                self.wake_event.wait(0.2)
                self.wake_event.clear()
                continue
            try:
                if self._handle is None:
                    self._open_scope()
                if self.stop_event.is_set():
                    break
                if signal_requested and not self._signal_active:
                    self._start_signal_generator()
                elif not signal_requested and self._signal_active:
                    self._stop_signal_generator()
                request = self._request_copy()
                if request:
                    self._set_snapshot(online=True, state="capturing", message="Capturing averaged waveforms")
                    started = time.monotonic()
                    result = self._capture_average(request)
                    if result is not None:
                        result.update({
                            "scope_id": self.scope_id,
                            "shelf": request["shelf"],
                            "laser_serial": request["laser_serial"],
                            "waveform_channel": request["channel"],
                            "timestamp": time.time(),
                        })
                        self._set_snapshot(
                            online=True, state="live",
                            message=f"{result['average_count']}-wave average updated",
                            average_count=result["average_count"],
                            sample_count=result["sample_count"],
                            sample_interval_ns=result["sample_interval_ns"],
                            update_time=result["timestamp"],
                            fall_time_ns=result["fall_time_ns"],
                            minimum_mv=result["minimum_mv"],
                            maximum_mv=result["maximum_mv"],
                            waveform_time_ms=result["waveform_time_ms"],
                            waveform_mv=result["waveform_mv"],
                            fall_points=result["fall_points"],
                            trigger_values_v=result["trigger_channel_values_v"] or [],
                            signal_generator_active=self._signal_active,
                            signal_generator_message="Output active" if self._signal_active else "Output off",
                        )
                        self.owner._publish_capture(request, result)
                    delay = max(
                        0.0,
                        float(self.owner.capture_settings["update_interval_s"])
                        - (time.monotonic() - started),
                    )
                    if delay:
                        self.capture_cancel.wait(delay)
                else:
                    self.wake_event.wait(0.1)
                    self.wake_event.clear()
            except _CaptureCancelled:
                continue
            except Exception as exc:
                LOGGER.warning("PicoScope %s live acquisition failed: %s", self.scope_id, exc)
                self._set_snapshot(
                    online=False, state="error", message=str(exc),
                    signal_generator_active=self._signal_active,
                )
                if "serial_number in laser_config.json" in str(exc):
                    with self._state_lock:
                        self._request = None
                        self._signal_generator_requested = False
                        self._signal_owner = ""
                self._close_scope()
                self.wake_event.wait(2.0)
                self.wake_event.clear()
        self._close_scope()
        self._set_snapshot(online=False, state="stopped", message="PicoScope worker stopped")

    def _set_snapshot(self, **values) -> None:
        with self.owner._lock:
            for key, value in values.items():
                setattr(self.snapshot, key, value)

    def _open_scope(self) -> None:
        serial = str(self.config.get("serial_number", self.config.get("scope_serial_number", ""))).strip()
        if self.require_serial and not serial:
            raise RuntimeError("Set this scope's serial_number in laser_config.json before live capture")
        sdk_path = str(SDK_LIB)
        current_path = os.environ.get("PATH", "")
        if sdk_path not in current_path.split(os.pathsep):
            os.environ["PATH"] = sdk_path + os.pathsep + current_path
        driver_name = str(self.config.get("sdk_driver", "ps3000a")).strip().lower()
        if not re.fullmatch(r"ps[0-9]{4}[a-z]?", driver_name):
            raise RuntimeError(f"Unsupported PicoSDK driver {driver_name!r}")
        module = importlib.import_module(f"picosdk.{driver_name}")
        driver = getattr(module, driver_name)
        handle = ctypes.c_int16()
        with ACTIVE_SCOPE_LOCK:
            ACTIVE_SCOPE_IDS.add(self.scope_id)
        status = driver.ps3000aOpenUnit(
            ctypes.byref(handle), serial.encode("ascii") if serial else None,
        )
        if status != 0:
            with ACTIVE_SCOPE_LOCK:
                ACTIVE_SCOPE_IDS.discard(self.scope_id)
            raise RuntimeError(f"PicoScope open failed (status 0x{status:08x})")
        self._driver = driver
        self._handle = handle
        self._set_snapshot(online=True, state="configuring", message="PicoScope connected")

    def _configure_channel_and_trigger(
        self, request: dict,
    ) -> tuple[int, int, float, int | None, int | None, float]:
        ps = self._driver
        channels = ps.PS3000A_CHANNEL
        channel_name = request["channel"]
        trigger_name = request.get("trigger_channel", "EXT")
        channel = channels[f"PS3000A_CHANNEL_{channel_name}"]
        trigger_channel = (
            channels[f"PS3000A_CHANNEL_{trigger_name}"]
            if trigger_name != "EXT" else None
        )
        available_count = int(self.config.get("channel_count", 0) or 0)
        if not available_count:
            model = f"{self.scope_id} {self.config.get('model', '')}".upper()
            available_count = 4 if "4CH" in model or "340" in model or "4-CHANNEL" in model else 2
        if channel >= available_count:
            raise RuntimeError(f"Waveform channel {channel_name} is unavailable on this scope")
        if trigger_channel is not None and trigger_channel >= available_count:
            raise RuntimeError(f"Trigger channel {trigger_name} is unavailable on this scope")

        range_id = ps.PS3000A_RANGE["PS3000A_100MV"]
        same_analog_channel = trigger_channel == channel
        trigger_range_id = (
            range_id if same_analog_channel else
            ps.PS3000A_RANGE["PS3000A_5V"] if trigger_channel is not None else None
        )
        coupling = ps.PS3000A_COUPLING["PS3000A_DC"]
        minimum_offset, maximum_offset = ctypes.c_float(), ctypes.c_float()
        status = ps.ps3000aGetAnalogueOffset(
            self._handle, range_id, coupling,
            ctypes.byref(maximum_offset), ctypes.byref(minimum_offset),
        )
        if status != 0:
            raise RuntimeError(f"Could not query input offset range (status 0x{status:08x})")
        signal_min = float(self.owner.capture_settings["signal_min_v"])
        signal_max = float(self.owner.capture_settings["signal_max_v"])
        if signal_max <= signal_min:
            raise RuntimeError("scope_live_view signal_max_v must exceed signal_min_v")
        # Add a negative midpoint offset to center 0–120 mV inside the ±100 mV range.
        requested_offset = -(signal_max + signal_min) / 2.0
        offset = min(max(requested_offset, minimum_offset.value), maximum_offset.value)
        if abs(offset - requested_offset) > 1e-6:
            range_id = ps.PS3000A_RANGE["PS3000A_200MV"]
            offset = 0.0

        for index in range(available_count):
            enabled = index == channel or index == trigger_channel
            channel_range = (
                range_id if index == channel else
                trigger_range_id if index == trigger_channel else
                ps.PS3000A_RANGE["PS3000A_200MV"]
            )
            channel_offset = offset if index == channel else 0.0
            status = ps.ps3000aSetChannel(
                self._handle, index, int(enabled), coupling, channel_range, channel_offset,
            )
            if status != 0:
                raise RuntimeError(f"Could not configure channel {chr(65 + index)} (status 0x{status:08x})")

        threshold_mv = float(
            request.get("trigger_threshold_mv")
            if request.get("trigger_threshold_mv") is not None else
            self.owner.capture_settings["external_trigger_threshold_mv"]
        )
        if same_analog_channel:
            # The ADC values are offset by the channel's analogOffset. Convert the
            # requested input voltage back into ADC coordinates before configuring
            # the trigger. Otherwise an 80 mV trigger with a -60 mV channel offset
            # is interpreted as roughly 140 mV and can never be reached.
            waveform_full_scale_mv = (
                100.0 if range_id == ps.PS3000A_RANGE["PS3000A_100MV"] else 200.0
            )
            threshold_counts = int(round(
                (threshold_mv / 1000.0 + offset)
                / (waveform_full_scale_mv / 1000.0) * 32767.0
            ))
        else:
            threshold_counts = int(round(threshold_mv / 5000.0 * 32767.0))
        threshold_counts = max(-32767, min(32767, threshold_counts))
        edge = str(
            request.get("trigger_edge") or
            self.owner.capture_settings["external_trigger_edge"]
        ).strip().lower()
        direction_name = "PS3000A_FALLING" if edge == "falling" else "PS3000A_RISING"
        status = ps.ps3000aSetSimpleTrigger(
            self._handle, 1,
            channels["PS3000A_EXTERNAL"] if trigger_channel is None else trigger_channel,
            threshold_counts,
            ps.PS3000A_THRESHOLD_DIRECTION[direction_name], 0,
            int(self.owner.capture_settings["trigger_timeout_ms"]),
        )
        if status != 0:
            raise RuntimeError(f"Could not configure external trigger (status 0x{status:08x})")
        return channel, range_id, offset, trigger_channel, trigger_range_id, 0.0

    def _capture_average(self, request: dict) -> dict | None:
        if np is None:
            raise RuntimeError("Install numpy to enable 50-wave PicoScope averaging")
        ps = self._driver
        (
            channel, range_id, offset, trigger_channel,
            trigger_range_id, trigger_offset,
        ) = self._configure_channel_and_trigger(request)
        capture_count = int(self.owner.capture_settings["average_count"])
        if capture_count < 1:
            raise RuntimeError("scope_live_view average_count must be at least 1")
        segment_capacity = ctypes.c_int32()
        status = ps.ps3000aMemorySegments(
            self._handle, capture_count, ctypes.byref(segment_capacity),
        )
        if status != 0:
            raise RuntimeError(f"Could not allocate rapid-block segments (status 0x{status:08x})")
        target_ns = float(self.owner.capture_settings["horizontal_window_ms"]) * 1_000_000.0
        selected = None
        for timebase in range(0, 1000):
            interval_ns, maximum_samples = ctypes.c_float(), ctypes.c_int32()
            status = ps.ps3000aGetTimebase2(
                self._handle, timebase, 1, ctypes.byref(interval_ns), 0,
                ctypes.byref(maximum_samples), 0,
            )
            if status != 0 or interval_ns.value <= 0:
                continue
            required = max(1, math.ceil(target_ns / interval_ns.value))
            capacity = min(int(segment_capacity.value), int(maximum_samples.value))
            if required <= capacity:
                selected = (timebase, interval_ns.value, required)
                break
        if selected is None:
            raise RuntimeError("Scope memory cannot fit the requested 1 ms capture at a supported timebase")
        timebase, interval_ns, sample_count = selected
        status = ps.ps3000aSetNoOfCaptures(self._handle, capture_count)
        if status != 0:
            raise RuntimeError(f"Could not set rapid-block average count (status 0x{status:08x})")

        capture_channels = [channel]
        if trigger_channel is not None and trigger_channel != channel:
            capture_channels.append(trigger_channel)
        buffers: dict[int, list] = {capture_channel: [] for capture_channel in capture_channels}
        ratio_none = ps.PS3000A_RATIO_MODE["PS3000A_RATIO_MODE_NONE"]
        for segment in range(capture_count):
            for capture_channel in capture_channels:
                buffer = (ctypes.c_int16 * sample_count)()
                status = ps.ps3000aSetDataBuffer(
                    self._handle, capture_channel, buffer, sample_count, segment, ratio_none,
                )
                if status != 0:
                    raise RuntimeError(
                        f"Could not register channel {chr(65 + capture_channel)} "
                        f"buffer {segment + 1} (status 0x{status:08x})"
                    )
                buffers[capture_channel].append(buffer)

        pre_percent = min(max(float(self.owner.capture_settings["pre_trigger_percent"]), 0.0), 99.0)
        pre_samples = int(sample_count * pre_percent / 100.0)
        post_samples = sample_count - pre_samples
        status = ps.ps3000aRunBlock(
            self._handle, pre_samples, post_samples, timebase, 0, None, 0, None, None,
        )
        if status != 0:
            raise RuntimeError(f"PicoScope block capture failed (status 0x{status:08x})")
        ready = ctypes.c_int16()
        while not ready.value:
            if self.stop_event.is_set() or self.capture_cancel.is_set():
                ps.ps3000aStop(self._handle)
                raise _CaptureCancelled()
            status = ps.ps3000aIsReady(self._handle, ctypes.byref(ready))
            if status != 0:
                raise RuntimeError(f"PicoScope ready check failed (status 0x{status:08x})")
            if not ready.value:
                time.sleep(0.005)

        actual_samples = ctypes.c_uint32(sample_count)
        overflow = (ctypes.c_int16 * capture_count)()
        status = ps.ps3000aGetValuesBulk(
            self._handle, ctypes.byref(actual_samples), 0, capture_count - 1,
            1, ratio_none, overflow,
        )
        if status != 0:
            raise RuntimeError(f"PicoScope bulk read failed (status 0x{status:08x})")
        sample_count = min(sample_count, int(actual_samples.value))
        if sample_count < 2:
            raise RuntimeError("PicoScope returned fewer than two waveform samples")

        maximum_adc = ctypes.c_int16()
        status = ps.ps3000aMaximumValue(self._handle, ctypes.byref(maximum_adc))
        if status != 0 or maximum_adc.value <= 0:
            raise RuntimeError(f"Could not read PicoScope ADC scale (status 0x{status:08x})")
        averaged_channels = {}
        for capture_channel, channel_buffers in buffers.items():
            accumulator = np.zeros(sample_count, dtype=np.int64)
            for buffer in channel_buffers:
                accumulator += np.ctypeslib.as_array(buffer)[:sample_count]
            averaged_channels[capture_channel] = accumulator / float(capture_count)
        averaged_adc = averaged_channels[channel]
        full_scale_v = 0.1 if range_id == ps.PS3000A_RANGE["PS3000A_100MV"] else 0.2
        # The API adds analogOffset before digitizing; remove that offset from the reported input voltage.
        waveform_v = averaged_adc * (full_scale_v / maximum_adc.value) - offset
        trigger_waveform_v = None
        if trigger_channel is not None:
            trigger_waveform_v = (
                averaged_channels[trigger_channel] * (5.0 / maximum_adc.value)
                - trigger_offset
            )
        low_v = float(np.min(waveform_v))
        high_v = float(np.max(waveform_v))
        fall_time_ns, fall_sample_points = self._fall_measurement(waveform_v, interval_ns)
        stride = max(1, math.ceil(sample_count / DISPLAY_POINTS))
        indices = np.arange(0, sample_count, stride, dtype=np.int64)
        if indices[-1] != sample_count - 1:
            indices = np.append(indices, sample_count - 1)
        return {
            "average_count": capture_count,
            "sample_count": sample_count,
            "sample_interval_ns": float(interval_ns),
            "fall_time_ns": fall_time_ns,
            "fall_points": [
                {
                    "time_ms": (point[0] - pre_samples * interval_ns) / 1_000_000.0,
                    "voltage_mv": point[1] * 1000.0,
                    "label": point[2],
                }
                for point in fall_sample_points
            ],
            "minimum_mv": low_v * 1000.0,
            "maximum_mv": high_v * 1000.0,
            "waveform_time_ms": (
                (indices - pre_samples) * interval_ns / 1_000_000.0
            ).tolist(),
            "waveform_mv": (waveform_v[indices] * 1000.0).tolist(),
            "trigger_channel": request.get("trigger_channel", "EXT"),
            "trigger_channel_values_v": (
                None if trigger_waveform_v is None
                else trigger_waveform_v[indices].tolist()
            ),
            "waveform_channel": request["channel"],
            "signal_generator_active": self._signal_active,
        }

    @staticmethod
    def _fall_measurement(
        values: np.ndarray, interval_ns: float,
    ) -> tuple[float | None, list[tuple[float, float, str]]]:
        if values.size < 3:
            return None, []
        low, high = float(np.min(values)), float(np.max(values))
        amplitude = high - low
        if not math.isfinite(amplitude) or amplitude <= 0:
            return None, []
        level_80 = low + 0.8 * amplitude
        level_20 = low + 0.2 * amplitude
        peak_index = int(np.argmax(values))
        falling_80 = np.flatnonzero((values[:-1] >= level_80) & (values[1:] < level_80))
        falling_80 = falling_80[falling_80 >= peak_index]
        for start in falling_80:
            following = np.arange(start + 1, values.size - 1)
            falling_20 = following[
                (values[following] >= level_20) & (values[following + 1] < level_20)
            ]
            if not falling_20.size:
                continue
            end = int(falling_20[0])

            def crossing(index: int, level: float) -> float:
                before, after = float(values[index]), float(values[index + 1])
                fraction = 0.0 if before == after else (before - level) / (before - after)
                return (index + min(max(fraction, 0.0), 1.0)) * interval_ns

            start_time = crossing(int(start), level_80)
            end_time = crossing(end, level_20)
            return max(0.0, end_time - start_time), [
                (start_time, level_80, "80%"), (end_time, level_20, "20%"),
            ]
        return None, []

    def _start_signal_generator(self) -> None:
        settings = self.owner.signal_generator_settings
        waveform_path = Path(os.path.expandvars(os.path.expanduser(str(settings["waveform_csv"]))))
        if not waveform_path.is_absolute():
            waveform_path = (self.owner.config_directory / waveform_path).resolve()
        normalized = []
        with waveform_path.open("r", encoding="utf-8-sig", newline="") as stream:
            for row in csv.reader(stream):
                if not row or row[0].lstrip().startswith("#"):
                    continue
                try:
                    normalized.append(float(row[0]))
                except ValueError:
                    continue
        if not normalized:
            raise RuntimeError(f"No arbitrary waveform samples found in {waveform_path}")
        peak = max(abs(value) for value in normalized) or 1.0
        waveform = (ctypes.c_int16 * len(normalized))(*[
            max(-32767, min(32767, round(value / peak * 32767)))
            for value in normalized
        ])
        ps = self._driver
        phase = ctypes.c_uint32()
        frequency = float(settings["frequency_hz"])
        trigger_source_name = str(settings.get("trigger_source", "EXT_IN")).strip().upper()
        if trigger_source_name != "EXT_IN":
            raise RuntimeError("The test signal generator trigger source must be EXT_IN")
        request = self._request_copy() or {}
        trigger_edge = str(
            request.get("trigger_edge")
            or settings.get("trigger_edge")
            or self.owner.capture_settings.get("external_trigger_edge", "rising")
        ).strip().lower()
        if trigger_edge not in {"rising", "falling"}:
            raise RuntimeError("Signal generator trigger_edge must be rising or falling")
        shots = max(1, int(settings.get("shots", 1)))
        trigger_threshold_mv = float(
            request.get("trigger_threshold_mv")
            if request.get("trigger_threshold_mv") is not None
            else settings.get("trigger_threshold_mv")
            if settings.get("trigger_threshold_mv") is not None
            else self.owner.capture_settings.get("external_trigger_threshold_mv", 80.0)
        )
        trigger_threshold_counts = int(round(trigger_threshold_mv / 5000.0 * 32767.0))
        status = ps.ps3000aSigGenFrequencyToPhase(
            self._handle, ctypes.c_double(frequency), 0, len(normalized), ctypes.byref(phase),
        )
        if status != 0:
            raise RuntimeError(f"Could not calculate AWG phase (status 0x{status:08x})")
        status = ps.ps3000aSetSigGenArbitrary(
            self._handle, int(settings["offset_uv"]), int(settings["peak_to_peak_uv"]),
            phase.value, phase.value, 0, 0, waveform, len(normalized),
            0, 0, 0, shots, 0,
            0 if trigger_edge == "rising" else 1,
            3,  # PS3000A_SIGGEN_EXT_IN
            trigger_threshold_counts,
        )
        if status != 0:
            raise RuntimeError(f"Could not arm AWG for EXT trigger (status 0x{status:08x})")
        self._signal_active = True
        self._set_snapshot(
            signal_generator_active=True,
            signal_generator_message=(
                f"Armed on EXT {trigger_edge} · {shots} shot(s) per trigger · "
                f"{frequency:g} Hz · {int(settings['offset_uv']) / 1000:g} mV offset · "
                f"{int(settings['peak_to_peak_uv']) / 1000:g} mV p-p"
            ),
        )

    def _stop_signal_generator(self) -> None:
        if self._driver is None or self._handle is None:
            self._signal_active = False
            return
        ps = self._driver
        # Configure the built-in DC waveform at 0 V to stop arbitrary output safely.
        status = ps.ps3000aSetSigGenBuiltIn(
            self._handle, 0, 0, 8, 0.0, 0.0, 0.0, 0.0,
            0, 0, 0, 0, 0, 0, 0,
        )
        if status != 0:
            LOGGER.warning("Could not set PicoScope signal generator to 0 V (status 0x%08x)", status)
        self._signal_active = False
        self._set_snapshot(signal_generator_active=False, signal_generator_message="Output off (0 V)")

    def _close_scope(self) -> None:
        try:
            if self._signal_active:
                self._stop_signal_generator()
        except Exception:
            LOGGER.exception("Could not stop signal generator for PicoScope %s", self.scope_id)
        try:
            if self._driver is not None and self._handle is not None:
                try:
                    self._driver.ps3000aStop(self._handle)
                except Exception:
                    pass
                try:
                    self._driver.ps3000aCloseUnit(self._handle)
                except Exception:
                    LOGGER.exception("Could not close PicoScope %s", self.scope_id)
        finally:
            self._driver = None
            self._handle = None
            self._signal_active = False
            self._set_snapshot(
                online=False, signal_generator_active=False,
                signal_generator_message="Output off / scope closed",
            )
            with ACTIVE_SCOPE_LOCK:
                ACTIVE_SCOPE_IDS.discard(self.scope_id)


class _CaptureCancelled(Exception):
    pass
