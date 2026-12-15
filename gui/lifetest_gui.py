"""Compact rack overview draft for the Trident laser lifetest system."""

from __future__ import annotations

import argparse
import json
import sys
import ctypes
import csv
import math
import queue
from collections import deque
from ctypes import wintypes
from datetime import datetime
import statistics
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import messagebox

from src.arduino_monitor import ArduinoMonitor
from src.data_store import LifetestDataStore
from src.labmax_monitor import LabMaxMonitor
from src.picoscope_monitor import PicoScopeMonitor
from src.picoscope_live import PicoScopeLiveMonitor
from src.zaber_controller import ZaberMoveController


BASE_DIR = Path(__file__).resolve().parents[1]
DEFAULT_CONFIG = BASE_DIR / "laser_config.json"
COLORS = {
    "background": "#10141b",
    "panel": "#191f29",
    "tile": "#202936",
    "tile_empty": "#171d26",
    "border": "#303b4b",
    "text": "#edf2f8",
    "muted": "#96a4b5",
    "blue": "#55a6ff",
    "green": "#43cb8c",
    "yellow": "#f4bd4f",
    "red": "#fa6875",
    "gray": "#667386",
    "magenta": "#d946ef",
}
UI_REFRESH_MS = 500
SHELF_PAGE_MODE = "zoomed"  # Options: "zoomed", "fullscreen", "windowed".
SHELF_GRID_COLUMNS = 4


def host_memory_mb() -> tuple[float | None, float | None]:
    """Return (process working set MB, system used RAM MB) on Windows."""
    if sys.platform != "win32":
        return None, None

    class MemoryStatusEx(ctypes.Structure):
        _fields_ = [
            ("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
            ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
            ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
            ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
            ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
        ]

    class ProcessMemoryCounters(ctypes.Structure):
        _fields_ = [
            ("cb", ctypes.c_ulong), ("PageFaultCount", ctypes.c_ulong),
            ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t),
        ]

    process_mb = system_used_mb = None
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        psapi = ctypes.WinDLL("psapi", use_last_error=True)

        kernel32.GlobalMemoryStatusEx.argtypes = [ctypes.POINTER(MemoryStatusEx)]
        kernel32.GlobalMemoryStatusEx.restype = wintypes.BOOL
        kernel32.GetCurrentProcess.argtypes = []
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        psapi.GetProcessMemoryInfo.argtypes = [
            wintypes.HANDLE, ctypes.POINTER(ProcessMemoryCounters), wintypes.DWORD,
        ]
        psapi.GetProcessMemoryInfo.restype = wintypes.BOOL

        status = MemoryStatusEx()
        status.dwLength = ctypes.sizeof(status)
        if kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            system_used_mb = (status.ullTotalPhys - status.ullAvailPhys) / (1024 * 1024)
        counters = ProcessMemoryCounters()
        counters.cb = ctypes.sizeof(counters)
        handle = kernel32.GetCurrentProcess()
        if psapi.GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb):
            process_mb = counters.WorkingSetSize / (1024 * 1024)
    except (AttributeError, OSError, ctypes.ArgumentError, ValueError):
        pass
    return process_mb, system_used_mb


def load_config(path: Path) -> tuple[dict, list[dict]]:
    with path.open("r", encoding="utf-8") as stream:
        data = json.load(stream)
    lasers = data.get("lasers", [])
    if not isinstance(lasers, list):
        raise ValueError("The config file must contain a 'lasers' list.")
    return data, [laser for laser in lasers if isinstance(laser, dict)]


def label_value(laser: dict, key: str, fallback: str = "—") -> str:
    value = laser.get(key)
    return str(value).strip() if value not in (None, "") else fallback


ARDUINO_STATUS_FIELDS = (
    "type", "protocol", "elapsed_s", "state", "lt_mode", "phase",
    "temperature_c", "temperature_filtered_c", "temperature_valid",
    "setpoint_c", "enable_switch", "measurement_switch", "laser_ok",
    "temperature_ok", "voltage_ok", "control_enable", "modulation_on",
    "profile", "prf_hz", "duty_percent", "fan_on", "fan_request_percent",
    "warning", "fault", "cycle_count", "steady_seconds", "heat_seconds",
    "cool_seconds", "measurement_seconds", "eeprom_ok",
)


def _history_file_candidates(data_directory: Path, serial_number: str) -> list[Path]:
    safe_serial = Path(serial_number.strip()).name
    if not safe_serial:
        return []
    serial_directory = data_directory / safe_serial
    files = sorted(serial_directory.rglob("*.csv")) if serial_directory.is_dir() else []
    direct_file = data_directory / f"{safe_serial}.csv"
    if direct_file.is_file():
        files.append(direct_file)
    if files:
        return list(dict.fromkeys(files))
    # Windows is case-insensitive, but this also handles copied data on other systems.
    if data_directory.is_dir():
        target = f"{safe_serial}.csv".casefold()
        return [path for path in data_directory.glob("*.csv") if path.name.casefold() == target]
    return []


def load_laser_history(data_directory: Path, serial_number: str) -> dict[str, list[tuple[str, float]]]:
    """Load power and fall-time series from CSV files under the serial folder."""
    result = {"power": deque(maxlen=2000), "fall_time": deque(maxlen=2000)}
    files = _history_file_candidates(data_directory, serial_number)
    for path in files:
        try:
            with path.open("r", encoding="utf-8-sig", newline="") as stream:
                reader = csv.DictReader(stream)
                for row in reader:
                    if not row:
                        continue
                    normalized = {str(key or "").strip().casefold().replace(" ", "_"): value
                                  for key, value in row.items()}
                    stamp = str(normalized.get("time", normalized.get("timestamp", "")) or "")
                    value_text = normalized.get("value", normalized.get("reading"))
                    kind = str(normalized.get("type", normalized.get("measurement", "")) or "")
                    if value_text not in (None, ""):
                        kind_key = "".join(ch for ch in kind.casefold() if ch.isalnum())
                        if kind_key in {"power", "powerw", "opticalpower"}:
                            series = "power"
                        elif kind_key in {"falltime", "falltimens", "falltimeps", "risetime"}:
                            series = "fall_time"
                        else:
                            continue
                        try:
                            value = float(value_text)
                        except (TypeError, ValueError):
                            continue
                        if math.isfinite(value):
                            result[series].append((stamp, value))
                        continue

                    # Also accept wide CSVs with separate Power and Falltime columns.
                    for column, series in (("power", "power"), ("power_w", "power"),
                                           ("falltime", "fall_time"), ("fall_time", "fall_time"),
                                           ("fall_time_ns", "fall_time")):
                        value_text = normalized.get(column)
                        if value_text in (None, ""):
                            continue
                        try:
                            value = float(value_text)
                        except (TypeError, ValueError):
                            continue
                        if math.isfinite(value):
                            result[series].append((stamp, value))
        except (OSError, UnicodeError, csv.Error):
            continue
    return {
        key: sorted(values, key=lambda item: item[0])
        for key, values in result.items()
    }


def _history_date_label(stamp: str) -> str:
    value = str(stamp or "").strip()
    if not value:
        return "Unknown date"
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.strftime("%Y-%m-%d")
    except ValueError:
        pass
    for pattern in ("%Y%m%d-%H%M%S.%f", "%Y%m%d-%H%M%S", "%Y%m%d", "%Y-%m-%d"):
        try:
            return datetime.strptime(value, pattern).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return value[:10]


class HistoryPlot(tk.Frame):
    def __init__(self, parent: tk.Misc, title: str, unit: str) -> None:
        super().__init__(parent, bg=COLORS["panel"], highlightthickness=1,
                         highlightbackground=COLORS["border"])
        self.title = title
        self.unit = unit
        self.points: list[tuple[str, float]] = []
        self.canvas = tk.Canvas(self, bg=COLORS["panel"], highlightthickness=0, height=280)
        self.canvas.pack(fill="both", expand=True, padx=4, pady=4)
        self.canvas.bind("<Configure>", lambda _event: self.redraw())

    def set_points(self, points: list[tuple[str, float]]) -> None:
        self.points = points
        self.redraw()

    def redraw(self) -> None:
        canvas = self.canvas
        canvas.delete("all")
        width = max(canvas.winfo_width(), 320)
        height = max(canvas.winfo_height(), 210)
        left, right, top, bottom = 58, width - 14, 32, height - 54
        canvas.create_text(12, 10, text=self.title, fill=COLORS["text"],
                           anchor="nw", font=("Segoe UI", 10, "bold"))
        if not self.points:
            canvas.create_text(width / 2, height / 2, text="No historical data found",
                               fill=COLORS["muted"], font=("Segoe UI", 10))
            return
        values = [value for _, value in self.points]
        low, high = min(values), max(values)
        if high == low:
            pad = max(abs(high) * 0.05, 0.5)
            low, high = low - pad, high + pad
        else:
            pad = (high - low) * 0.08
            low, high = low - pad, high + pad
        for index in range(5):
            fraction = index / 4
            y = top + fraction * (bottom - top)
            value = high - fraction * (high - low)
            canvas.create_line(left, y, right, y, fill=COLORS["border"])
            canvas.create_text(left - 6, y, text=f"{value:.4g}", fill=COLORS["muted"],
                               anchor="e", font=("Segoe UI", 8))
        canvas.create_text(5, top - 12, text=self.unit, fill=COLORS["muted"],
                           anchor="nw", font=("Segoe UI", 8))
        span = max(high - low, 1e-12)
        denom = max(len(values) - 1, 1)
        coords = []
        for index, value in enumerate(values):
            x = left + index / denom * (right - left)
            y = bottom - (value - low) / span * (bottom - top)
            coords.extend((x, y))
        if len(coords) >= 4:
            canvas.create_line(*coords, fill=COLORS["blue"], width=2, smooth=False)
        else:
            x, y = coords
            canvas.create_oval(x - 3, y - 3, x + 3, y + 3, fill=COLORS["blue"], outline="")
        # Prefer labels at the start, middle, and end of the plotted range.
        tick_indices = sorted({0, len(self.points) // 2, len(self.points) - 1})
        for tick_position, point_index in enumerate(tick_indices):
            label = _history_date_label(self.points[point_index][0])
            x = left + point_index / denom * (right - left)
            anchor = "n"
            if tick_position == 0 and len(tick_indices) > 1:
                anchor = "nw"
            elif tick_position == len(tick_indices) - 1 and len(tick_indices) > 1:
                anchor = "ne"
            canvas.create_line(x, bottom, x, bottom + 4, fill=COLORS["muted"])
            canvas.create_text(x, bottom + 7, text=label, fill=COLORS["muted"],
                               anchor=anchor, font=("Segoe UI", 8))
        canvas.create_text(right, top - 12, text=f"{len(values)} samples",
                           fill=COLORS["muted"], anchor="ne", font=("Segoe UI", 8))


class LiveWaveformPlot(tk.Frame):
    def __init__(self, parent: tk.Misc) -> None:
        super().__init__(parent, bg=COLORS["panel"])
        self.time_ms: list[float] = []
        self.voltage_mv: list[float] = []
        self.fall_points: list[dict] = []
        self.trigger_values_v: list[float] = []
        self.trigger_channel = "EXT"
        self.waveform_channel = ""
        self.canvas = tk.Canvas(self, bg=COLORS["panel"], highlightthickness=0, height=165)
        self.canvas.pack(fill="both", expand=True)
        self.canvas.bind("<Configure>", lambda _event: self.redraw())

    def set_waveform(
        self, time_ms: list[float], voltage_mv: list[float],
        fall_points: list[dict] | None = None,
        trigger_values_v: list[float] | None = None,
        trigger_channel: str = "EXT", waveform_channel: str = "",
    ) -> None:
        self.time_ms = time_ms
        self.voltage_mv = voltage_mv
        self.fall_points = fall_points or []
        self.trigger_values_v = trigger_values_v or []
        self.trigger_channel = trigger_channel
        self.waveform_channel = waveform_channel
        self.redraw()

    def redraw(self) -> None:
        canvas = self.canvas
        canvas.delete("all")
        width = max(canvas.winfo_width(), 260)
        height = max(canvas.winfo_height(), 140)
        left, right = 48, width - 8
        top, bottom = 22, height - 42
        if len(self.voltage_mv) < 2:
            canvas.create_text(width / 2, height / 2, text="Waiting for 50 triggered waveforms",
                               fill=COLORS["muted"], font=("Segoe UI", 8))
            return
        has_trigger_trace = (
            self.trigger_channel != "EXT"
            and len(self.trigger_values_v) == len(self.voltage_mv)
        )
        if has_trigger_trace:
            lane_gap = 20
            trigger_top = top
            trigger_bottom = top + (bottom - top - lane_gap) * 0.32
            waveform_top = trigger_bottom + lane_gap
            waveform_bottom = bottom
            canvas.create_text(left, trigger_top, text=f"CH {self.trigger_channel} · TRIGGER (V)",
                               fill=COLORS["green"], anchor="sw", font=("Segoe UI", 8, "bold"))
            trigger_low = min(self.trigger_values_v)
            trigger_high = max(self.trigger_values_v)
            if trigger_high <= trigger_low:
                trigger_low -= 0.1
                trigger_high += 0.1
            else:
                margin = (trigger_high - trigger_low) * 0.08
                trigger_low -= margin
                trigger_high += margin
            for fraction in (0.0, 0.5, 1.0):
                y = trigger_bottom - fraction * (trigger_bottom - trigger_top)
                value = trigger_low + fraction * (trigger_high - trigger_low)
                canvas.create_line(left, y, right, y, fill=COLORS["border"])
                canvas.create_text(left - 5, y, text=f"{value:.3g}", fill=COLORS["muted"],
                                   anchor="e", font=("Segoe UI", 7))
            canvas.create_text(left, waveform_top, text=f"CH {self.waveform_channel or '—'} · WAVEFORM (mV)",
                               fill=COLORS["blue"], anchor="sw", font=("Segoe UI", 8, "bold"))
        else:
            waveform_top, waveform_bottom = top, bottom
            canvas.create_text(left, top, text=f"CH {self.waveform_channel or '—'} · WAVEFORM (mV)",
                               fill=COLORS["blue"], anchor="sw", font=("Segoe UI", 8, "bold"))
            if self.trigger_channel == "EXT":
                canvas.create_text(right, top, text="EXT trigger is not digitized as a trace",
                                   fill=COLORS["muted"], anchor="se", font=("Segoe UI", 7))
        for value in (0, 60, 120):
            y = waveform_bottom - value / 120.0 * (waveform_bottom - waveform_top)
            canvas.create_line(left, y, right, y, fill=COLORS["border"])
            canvas.create_text(left - 5, y, text=str(value), fill=COLORS["muted"],
                               anchor="e", font=("Segoe UI", 7))
        first_time = min(self.time_ms)
        last_time = max(self.time_ms)
        time_span = max(last_time - first_time, 1e-12)
        for division in range(11):
            tick_time = first_time + division * time_span / 10.0
            x = left + division * (right - left) / 10.0
            is_trigger_tick = abs(tick_time) <= time_span / 1000.0
            canvas.create_line(
                x, top, x, bottom,
                fill=COLORS["green"] if is_trigger_tick else COLORS["border"],
                width=2 if is_trigger_tick else 1,
            )
            label = "0" if is_trigger_tick else f"{tick_time:g}"
            anchor = "w" if division == 0 else "e" if division == 10 else "center"
            canvas.create_text(x, bottom + 11, text=label, fill=COLORS["green"] if is_trigger_tick else COLORS["muted"],
                               anchor=anchor, font=("Segoe UI", 7, "bold" if is_trigger_tick else "normal"))
        trigger_x = left + (0.0 - first_time) / time_span * (right - left)
        if first_time < 0.0 < last_time and not any(
            abs(first_time + division * time_span / 10.0) <= time_span / 1000.0
            for division in range(11)
        ):
            canvas.create_line(trigger_x, top, trigger_x, bottom,
                               fill=COLORS["green"], width=2, dash=(4, 2))
            canvas.create_text(trigger_x, bottom + 11, text="0", fill=COLORS["green"],
                               anchor="center", font=("Segoe UI", 7, "bold"))
        canvas.create_text(right, bottom + 27, text="ms", fill=COLORS["muted"],
                           anchor="e", font=("Segoe UI", 7))
        coords = []
        for sample_time, voltage in zip(self.time_ms, self.voltage_mv):
            x = left + max(0.0, min(1.0, (sample_time - first_time) / time_span)) * (right - left)
            y = waveform_bottom - max(0.0, min(120.0, voltage)) / 120.0 * (waveform_bottom - waveform_top)
            coords.extend((x, y))
        canvas.create_line(*coords, fill=COLORS["blue"], width=2, smooth=False)
        if has_trigger_trace:
            trigger_coords = []
            trigger_span = max(trigger_high - trigger_low, 1e-12)
            for sample_time, voltage in zip(self.time_ms, self.trigger_values_v):
                x = left + max(0.0, min(1.0, (sample_time - first_time) / time_span)) * (right - left)
                y = trigger_bottom - max(
                    0.0, min(1.0, (voltage - trigger_low) / trigger_span)
                ) * (trigger_bottom - trigger_top)
                trigger_coords.extend((x, y))
            canvas.create_line(*trigger_coords, fill=COLORS["green"], width=2, smooth=False)
        for point in self.fall_points:
            x = left + max(0.0, min(1.0, (float(point["time_ms"]) - first_time) / time_span)) * (right - left)
            voltage = max(0.0, min(120.0, float(point["voltage_mv"])))
            y = waveform_bottom - voltage / 120.0 * (waveform_bottom - waveform_top)
            color = COLORS["yellow"] if point.get("label") == "80%" else COLORS["red"]
            canvas.create_oval(x - 4, y - 4, x + 4, y + 4,
                               fill=color, outline=COLORS["text"], width=1)
            canvas.create_text(x + 6, y - 7, text=str(point.get("label", "")),
                               fill=color, anchor="sw", font=("Segoe UI", 7, "bold"))


class RackOverview(tk.Tk):
    def __init__(self, config_path: Path) -> None:
        super().__init__()
        self.config_path = config_path
        self.monitor: ArduinoMonitor | None = None
        self.labmax_monitor: LabMaxMonitor | None = None
        self.scope_monitor: PicoScopeMonitor | None = None
        self.scope_live_monitor: PicoScopeLiveMonitor | None = None
        self._retired_scope_live_monitors: list[PicoScopeLiveMonitor] = []
        self.zaber_controller: ZaberMoveController | None = None
        self.data_store: LifetestDataStore | None = None
        self.config_data: dict = {}
        self.laser_widgets: dict[tuple[int, int], dict[str, tk.Widget]] = {}
        self.labmax_widgets: dict[int, tuple[tk.Canvas, tk.Label]] = {}
        self.scope_widgets: dict[int, tuple[tk.Canvas, tk.Label]] = {}
        self.zaber_widgets: dict[int, tuple[tk.Canvas, tk.Label]] = {}
        self.scope_shelves: dict[int, dict] = {}
        self.shelf_pages: dict[int, dict] = {}
        self._closing = False
        self._shutdown_complete = False
        self._refresh_started = False
        self._device_online_state: dict[str, bool] = {}
        self._io_sample_time = time.monotonic()
        self._io_last_rx = 0
        self._io_last_tx = 0
        self.title("Trident Lifetest | Rack Overview")
        self.configure(bg=COLORS["background"])
        self.minsize(960, 600)
        self.geometry("1280x760")
        try:
            self.state("zoomed")
        except tk.TclError:
            pass
        self._build()
        self.reload_config()

    def _build(self) -> None:
        outer = tk.Frame(self, bg=COLORS["background"], padx=14, pady=10)
        outer.pack(fill="both", expand=True)

        header = tk.Frame(outer, bg=COLORS["background"])
        header.pack(fill="x", pady=(0, 8))
        tk.Label(
            header, text="TRIDENT  /  LIFETEST", bg=COLORS["background"],
            fg=COLORS["muted"], font=("Segoe UI", 9, "bold"),
        ).pack(side="left")
        tk.Label(
            header, text="Rack overview", bg=COLORS["background"],
            fg=COLORS["text"], font=("Segoe UI", 18, "bold"),
        ).pack(side="left", padx=(12, 0))
        self.config_label = tk.Label(
            header, text="", bg=COLORS["background"], fg=COLORS["muted"],
            font=("Segoe UI", 9),
        )
        self.config_label.pack(side="right")

        body = tk.Frame(outer, bg=COLORS["background"])
        body.pack(fill="both", expand=True)

        self.shelves_frame = tk.Frame(body, bg=COLORS["background"])
        self.shelves_frame.pack(side="left", fill="both", expand=True)

        self.instrument_panel = tk.Frame(
            body, bg=COLORS["panel"], highlightthickness=1,
            highlightbackground=COLORS["border"], padx=10, pady=10, width=190,
        )
        self.instrument_panel.pack(side="right", fill="y", padx=(10, 0))
        self.instrument_panel.pack_propagate(False)

        footer = tk.Frame(outer, bg=COLORS["background"])
        footer.pack(fill="x", pady=(8, 0))
        tk.Button(
            footer, text="Reload config", command=self.reload_config,
            bg=COLORS["tile"], fg=COLORS["text"], activebackground=COLORS["border"],
            activeforeground=COLORS["text"], relief="flat", padx=10, pady=5,
        ).pack(side="left")
        tk.Label(
            footer,
            text="Starting monitor…", bg=COLORS["background"],
            fg=COLORS["muted"], font=("Segoe UI", 9),
        ).pack(side="right")
        self.diag_label = tk.Label(
            footer, text="", bg=COLORS["background"], fg=COLORS["muted"],
            font=("Consolas", 8),
        )
        self.diag_label.pack(side="right", padx=(0, 12))

        self._build_instruments()
        self.protocol("WM_DELETE_WINDOW", self.close)

    def _build_instruments(self) -> None:
        tk.Label(
            self.instrument_panel, text="CONNECTIONS", bg=COLORS["panel"],
            fg=COLORS["muted"], font=("Segoe UI", 10, "bold"),
        ).pack(anchor="w", pady=(0, 8))
        for title, subtitle in (
            ("Scope / Vigo", "PicoSDK · channel map"),
            ("LabMax", "RS-232 · 19200 8-N-1"),
            ("Zaber stages", "3 shelf rails"),
        ):
            card = tk.Frame(
                self.instrument_panel, bg=COLORS["tile"], padx=8, pady=7,
                highlightthickness=1, highlightbackground=COLORS["border"],
            )
            card.pack(fill="x", pady=3)
            row = tk.Frame(card, bg=COLORS["tile"])
            row.pack(fill="x")
            self._light(row, COLORS["gray"])
            tk.Label(
                row, text=title, bg=COLORS["tile"], fg=COLORS["text"],
                font=("Segoe UI", 11, "bold"),
            ).pack(side="left", padx=(6, 0))
            if title == "LabMax":
                for shelf in range(1, 4):
                    shelf_row = tk.Frame(card, bg=COLORS["tile"])
                    shelf_row.pack(fill="x", pady=(3, 0))
                    light, text = self._indicator_text(
                        shelf_row, f"Shelf {shelf}", COLORS["gray"], "—"
                    )
                    self.labmax_widgets[shelf] = (light, text)
            elif title == "Scope / Vigo":
                for shelf in range(1, 4):
                    shelf_row = tk.Frame(card, bg=COLORS["tile"])
                    shelf_row.pack(fill="x", pady=(3, 0))
                    light, text = self._indicator_text(
                        shelf_row, f"Shelf {shelf}", COLORS["gray"], "unset"
                    )
                    self.scope_widgets[shelf] = (light, text)
            else:
                for shelf in range(1, 4):
                    shelf_row = tk.Frame(card, bg=COLORS["tile"])
                    shelf_row.pack(fill="x", pady=(3, 0))
                    light, text = self._indicator_text(
                        shelf_row, f"Shelf {shelf}", COLORS["gray"], "Position —"
                    )
                    self.zaber_widgets[shelf] = (light, text)

        tk.Frame(self.instrument_panel, bg=COLORS["border"], height=1).pack(fill="x", pady=9)
        tk.Label(
            self.instrument_panel, text="STATUS KEY", bg=COLORS["panel"],
            fg=COLORS["muted"], font=("Segoe UI", 10, "bold"),
        ).pack(anchor="w", pady=(0, 5))
        for color, label in (
            (COLORS["green"], "Connected / OK"),
            (COLORS["yellow"], "Warning"),
            (COLORS["red"], "Fault"),
            (COLORS["gray"], "Offline / unset"),
        ):
            row = tk.Frame(self.instrument_panel, bg=COLORS["panel"])
            row.pack(fill="x", pady=2)
            self._light(row, color)
            tk.Label(
                row, text=label, bg=COLORS["panel"], fg=COLORS["muted"],
                font=("Segoe UI", 9),
            ).pack(side="left", padx=(6, 0))

    @staticmethod
    def _light(parent: tk.Misc, color: str) -> tk.Canvas:
        light = tk.Canvas(parent, width=10, height=10, bg=parent["bg"],
                          highlightthickness=0, borderwidth=0)
        light.create_oval(1, 1, 9, 9, fill=color, outline=color)
        light.pack(side="left")
        return light

    def reload_config(self) -> None:
        try:
            config, lasers = load_config(self.config_path)
            storage = config.get("storage", {})
            if not isinstance(storage, dict):
                raise ValueError("The config 'storage' value must be an object.")
            self.data_store = LifetestDataStore(self.config_path, storage)
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            messagebox.showerror("Config load failed", f"{self.config_path}\n\n{exc}")
            return

        logger = self.data_store.logger
        logger.info("Loaded config %s with %d laser entries", self.config_path, len(lasers))
        self.config_data = config
        zaber_config = config.get("zaber", {})
        if not isinstance(zaber_config, dict):
            zaber_config = {}
        if self.zaber_controller is None:
            self.zaber_controller = ZaberMoveController(
                zaber_config, on_status=self._record_zaber_status, lasers=lasers
            )
        else:
            self.zaber_controller.configure(zaber_config, lasers)

        if self.monitor:
            self.monitor.stop()
        if self.labmax_monitor:
            self.labmax_monitor.stop()
        if self.scope_monitor:
            self.scope_monitor.stop()
        if self.scope_live_monitor:
            retired_scope_monitor = self.scope_live_monitor
            retired_scope_monitor.stop()
            self._retired_scope_live_monitors.append(retired_scope_monitor)
        ports = sorted({
            self._arduino_port(laser) for laser in lasers
            if self._arduino_port(laser)
        })
        self.monitor = ArduinoMonitor(ports, on_status=self._record_arduino_status)
        self.monitor.start()
        self.labmax_monitor = LabMaxMonitor(
            self._labmax_ports(config, lasers), on_sample=self._record_labmax_sample
        )
        self.labmax_monitor.start()
        scope_configs = config.get("scopes", [])
        if not isinstance(scope_configs, list):
            scope_configs = []
        self.scope_monitor = PicoScopeMonitor(scope_configs)
        self.scope_monitor.start()
        self.scope_live_monitor = PicoScopeLiveMonitor(
            scope_configs,
            config.get("scope_live_view", {}),
            config.get("signal_generator", {}),
            self.config_path.resolve().parent,
            on_capture=self._record_scope_capture,
        )
        self.scope_live_monitor.start()

        self.config_label.config(text=f"Config: {self.config_path.name}  •  {len(lasers)} defined")
        self.scope_shelves = self._scope_shelf_map(config)
        self.laser_widgets = {}
        for child in self.shelves_frame.winfo_children():
            child.destroy()

        indexed: dict[tuple[int, int], dict] = {}
        for laser in lasers:
            try:
                shelf = int(laser.get("shelf", 0))
                position = int(laser.get("position", 0))
            except (TypeError, ValueError):
                continue
            if shelf in (1, 2, 3) and position in range(1, 9):
                indexed[(shelf, position)] = laser

        for shelf in range(1, 4):
            section = tk.Frame(self.shelves_frame, bg=COLORS["background"])
            section.pack(fill="both", expand=True, pady=(0, 6))
            shelf_header = tk.Frame(section, bg=COLORS["background"])
            shelf_header.pack(fill="x", pady=(0, 3))
            tk.Button(
                shelf_header, text=f"SHELF {shelf}", bg=COLORS["background"],
                fg=COLORS["blue"], font=("Segoe UI", 9, "bold"),
                activebackground=COLORS["panel"], activeforeground=COLORS["text"],
                relief="flat", borderwidth=0, cursor="hand2",
                command=lambda s=shelf: self.open_shelf(s),
            ).pack(side="left")
            count = sum((shelf, pos) in indexed for pos in range(1, 9))
            tk.Label(
                shelf_header, text=f"{count}/8 configured", bg=COLORS["background"],
                fg=COLORS["muted"], font=("Segoe UI", 8),
            ).pack(side="right")

            grid = tk.Frame(section, bg=COLORS["background"])
            grid.pack(fill="both", expand=True)
            for col in range(8):
                grid.grid_columnconfigure(col, weight=1, uniform="laser")
            grid.grid_rowconfigure(0, weight=1)
            for position in range(1, 9):
                laser = indexed.get((shelf, position))
                tile = self._laser_tile(grid, shelf, position, laser)
                tile.grid(
                    row=0, column=position - 1, sticky="nsew", padx=2, pady=1
                )
                self.laser_widgets[(shelf, position)] = getattr(tile, "status_widgets", {})
        if not self._refresh_started:
            self._refresh_started = True
            self.after(UI_REFRESH_MS, self.refresh_status)

    @staticmethod
    def _arduino_port(laser: dict) -> str:
        for key in ("arduino_com_port", "arduino_com_channel", "arduino_port"):
            value = str(laser.get(key, "")).strip()
            if value:
                return value.upper()
        return ""

    @staticmethod
    def _labmax_ports(config: dict, lasers: list[dict]) -> dict[int, str]:
        """Prefer explicit shelf devices; support legacy per-laser COM fields."""
        result: dict[int, str] = {}
        devices = config.get("labmaxes", [])
        if isinstance(devices, list):
            for device in devices:
                if not isinstance(device, dict):
                    continue
                try:
                    shelf = int(device.get("shelf", 0))
                except (TypeError, ValueError):
                    continue
                port = str(device.get("com_port", device.get("port", ""))).strip().upper()
                if shelf in (1, 2, 3) and port:
                    result[shelf] = port
            if result:
                return result

        candidates: dict[int, set[str]] = {}
        for laser in lasers:
            try:
                shelf = int(laser.get("shelf", 0))
            except (TypeError, ValueError):
                continue
            port = str(laser.get("power_max_com_channel", "")).strip().upper()
            if shelf in (1, 2, 3) and port:
                candidates.setdefault(shelf, set()).add(port)
        return {
            shelf: next(iter(ports)) if len(ports) == 1 else ""
            for shelf, ports in candidates.items()
        }

    @staticmethod
    def _scope_shelf_map(config: dict) -> dict[int, dict]:
        result: dict[int, dict] = {}
        scopes = config.get("scopes", [])
        if not isinstance(scopes, list):
            return result
        for scope in scopes:
            if not isinstance(scope, dict):
                continue
            channels = scope.get("channels_by_shelf", {})
            if not isinstance(channels, dict):
                continue
            for shelf_key, assignment in channels.items():
                try:
                    shelf = int(shelf_key)
                except (TypeError, ValueError):
                    continue
                if shelf not in (1, 2, 3) or not isinstance(assignment, dict):
                    continue
                result[shelf] = {
                    "scope_id": str(scope.get("scope_id", "PICO")),
                    "model": str(scope.get("model", "PicoScope")),
                    "interface": str(scope.get("interface", "")),
                    "serial_number": str(scope.get("serial_number", scope.get("scope_serial_number", ""))).strip(),
                    "trigger_channel": str(assignment.get("trigger_channel", "")).upper(),
                    "waveform_channel": str(assignment.get("waveform_channel", "")).upper(),
                    "trigger_edge": str(assignment.get("trigger_edge", "")).strip().lower(),
                    "trigger_threshold_mv": assignment.get("trigger_threshold_mv"),
                }
        return result

    def _laser_tile(self, parent: tk.Misc, shelf: int, position: int,
                    laser: dict | None) -> tk.Frame:
        empty = laser is None
        tile = tk.Frame(
            parent, bg=COLORS["tile_empty"] if empty else COLORS["tile"],
            highlightthickness=1, highlightbackground=COLORS["border"],
            padx=6, pady=5,
        )
        if empty:
            tk.Label(tile, text=f"S{shelf} · P{position}", bg=COLORS["tile_empty"],
                     fg=COLORS["muted"], font=("Segoe UI", 9, "bold")).pack(anchor="w")
            tk.Label(tile, text="Unconfigured", bg=COLORS["tile_empty"],
                     fg=COLORS["gray"], font=("Segoe UI", 8)).pack(anchor="w", pady=(4, 0))
            return tile

        title = label_value(laser, "name", f"Laser {position}")
        tk.Label(tile, text=f"{position:02d}  {title}", bg=COLORS["tile"],
                 fg=COLORS["text"], font=("Segoe UI", 9, "bold"),
                 anchor="w").pack(fill="x")
        serial = label_value(laser, "laser_serial_number", "No serial")
        tk.Label(tile, text=serial, bg=COLORS["tile"], fg=COLORS["muted"],
                 font=("Segoe UI", 7), anchor="w").pack(fill="x", pady=(1, 3))

        line = tk.Frame(tile, bg=COLORS["tile"])
        line.pack(fill="x", pady=1)
        port = self._arduino_port(laser) or "—"
        ard_light, ard_text = self._indicator_text(
            line, "ARD", COLORS["gray"] if port == "—" else COLORS["yellow"], port
        )

        line = tk.Frame(tile, bg=COLORS["tile"])
        line.pack(fill="x", pady=1)
        enable_light, enable_text = self._indicator_text(line, "EN", COLORS["gray"], "—")
        measure_light, measure_text = self._indicator_text(line, "MEAS", COLORS["gray"], "—")
        temp_text = tk.Label(line, text="T —", bg=COLORS["tile"], fg=COLORS["muted"],
                              font=("Segoe UI", 7))
        temp_text.pack(side="left", padx=(0, 4))

        line = tk.Frame(tile, bg=COLORS["tile"])
        line.pack(fill="x", pady=1)
        self._indicator_text(line, "SCP", COLORS["gray"], "—")
        self._indicator_text(line, "Z", COLORS["gray"], "—")
        tile.status_widgets = {
            "ard_light": ard_light, "ard_text": ard_text, "port": port,
            "enable_light": enable_light, "enable_text": enable_text,
            "measure_light": measure_light, "measure_text": measure_text,
            "temp_text": temp_text,
        }
        return tile

    def _indicator_text(self, parent: tk.Misc, short: str,
                        color: str, value: str) -> tuple[tk.Canvas, tk.Label]:
        item = tk.Frame(parent, bg=COLORS["tile"])
        item.pack(side="left", padx=(0, 7))
        light = self._light(item, color)
        font_size = 8 if short.startswith("Shelf ") else 7
        text = tk.Label(item, text=f"{short} {value}", bg=COLORS["tile"],
                        fg=COLORS["muted"], font=("Segoe UI", font_size))
        text.pack(side="left", padx=(3, 0))
        return light, text

    def refresh_status(self) -> None:
        if self._closing:
            return
        snapshots = self.monitor.snapshots() if self.monitor else {}
        labmaxes = self.labmax_monitor.snapshots() if self.labmax_monitor else {}
        scope_statuses = self.scope_monitor.snapshots() if self.scope_monitor else {}
        self._log_device_disconnects(snapshots, labmaxes, scope_statuses)
        rx_total = tx_total = online = configured = 0
        for widgets in self.laser_widgets.values():
            port = widgets.get("port", "")
            if not port:
                continue
            configured += 1
            snapshot = snapshots.get(port)
            if snapshot:
                rx_total += snapshot["rx_bytes"]
                tx_total += snapshot["tx_bytes"]
            is_online = bool(snapshot and snapshot["online"])
            online += int(is_online)
            color = COLORS["green"] if is_online else COLORS["red"] if snapshot and snapshot["last_error"] else COLORS["yellow"]
            widgets["ard_light"].itemconfig(1, fill=color, outline=color)
            age = snapshot.get("status_age_s") if snapshot else None
            state = snapshot.get("status", {}).get("state", "WAIT") if snapshot else "NO PORT"
            age_text = f"{age:.1f}s" if age is not None else "—"
            widgets["ard_text"].config(text=f"ARD {port} {'ON' if is_online else 'OFF'}")
            status = snapshot.get("status", {}) if snapshot else {}
            enabled = bool(status.get("control_enable", False))
            measuring = bool(status.get("measurement_switch", False)) or state == "MEASUREMENT_MODE"
            has_status = bool(is_online and status)
            widgets["enable_light"].itemconfig(
                1, fill=COLORS["green"] if has_status and enabled else COLORS["gray"],
                outline=COLORS["green"] if has_status and enabled else COLORS["gray"],
            )
            widgets["enable_text"].config(text=f"EN {'ON' if enabled else 'OFF'}" if has_status else "EN —")
            widgets["measure_light"].itemconfig(
                1, fill=COLORS["blue"] if has_status and measuring else COLORS["gray"],
                outline=COLORS["blue"] if has_status and measuring else COLORS["gray"],
            )
            widgets["measure_text"].config(text=f"MEAS {'ON' if measuring else 'OFF'}" if has_status else "MEAS —")
            temperature = status.get("temperature_c")
            temp_valid = status.get("temperature_valid", False)
            widgets["temp_text"].config(
                text=f"T {temperature:.1f}°C" if has_status and temp_valid and isinstance(temperature, (int, float)) else "T —",
                fg=COLORS["text"] if has_status and temp_valid else COLORS["muted"],
            )

        for shelf, (light, text) in self.labmax_widgets.items():
            snapshot = labmaxes.get(shelf)
            if not snapshot:
                light.itemconfig(1, fill=COLORS["gray"], outline=COLORS["gray"])
                text.config(text=f"S{shelf} —")
                continue
            rx_total += snapshot["rx_bytes"]
            tx_total += snapshot["tx_bytes"]
            if snapshot["online"]:
                color = COLORS["green"]
                value = f"{snapshot['power_w']:.4g} W" if snapshot["power_w"] is not None else "connected"
            elif snapshot["last_error"]:
                color = COLORS["red"]
                value = snapshot["last_error"][:18]
            else:
                color = COLORS["yellow"]
                value = f"{snapshot['port']} · waiting"
            light.itemconfig(1, fill=color, outline=color)
            text.config(text=f"S{shelf} {value}")

        for shelf, (light, text) in self.scope_widgets.items():
            mapping = self.scope_shelves.get(shelf)
            if not mapping:
                light.itemconfig(1, fill=COLORS["gray"], outline=COLORS["gray"])
                text.config(text=f"Shelf {shelf} unset")
                continue
            trigger = mapping["trigger_channel"] or "?"
            waveform = mapping["waveform_channel"] or "?"
            snapshot = scope_statuses.get(mapping["scope_id"])
            if not snapshot:
                color, state = COLORS["gray"], "SDK unset"
            elif snapshot["online"]:
                color, state = COLORS["green"], "SDK OK"
            elif "unavailable" in snapshot["message"].lower() or "sdk status" in snapshot["message"].lower():
                color, state = COLORS["red"], "SDK error"
            else:
                color, state = COLORS["yellow"], "not found"
                if "assign serial" in snapshot["message"]:
                    serials = snapshot.get("detected_serials", [])
                    serial_hint = serials[0] if len(serials) == 1 else ""
                    state = f"set SN {serial_hint}".strip()
            light.itemconfig(1, fill=color, outline=color)
            text.config(text=f"Shelf {shelf} {trigger}→{waveform} · {state}")

        rail_statuses = self.zaber_controller.rail_snapshots() if self.zaber_controller else {}
        simulated_rails = bool(
            self.zaber_controller and self.zaber_controller.mode == "simulated"
        )
        for shelf, (light, text) in self.zaber_widgets.items():
            rail = rail_statuses.get(shelf)
            if not rail:
                color, value = COLORS["gray"], "Position —"
            else:
                position = rail.get("position_mm")
                position_text = (
                    f"{position:.3f} mm" if isinstance(position, (int, float)) else "Position —"
                )
                if simulated_rails:
                    color, value = COLORS["magenta"], f"SIM · {position_text}"
                elif rail.get("online"):
                    homed_text = "homed" if rail.get("homed") else "needs home"
                    color, value = COLORS["green"], f"{position_text} · {homed_text}"
                elif rail.get("state") == "error":
                    color, value = COLORS["red"], "Connection error"
                else:
                    color, value = COLORS["yellow"], "Checking rail…"
            light.itemconfig(1, fill=color, outline=color)
            text.config(text=f"Shelf {shelf} · {value}")

        self._refresh_shelf_pages(snapshots, labmaxes, scope_statuses)

        process_mb, system_mb = host_memory_mb()
        mem_text = f"RAM {process_mb:.0f}MB" if process_mb is not None else "RAM n/a"
        if system_mb is not None:
            mem_text += f" / {system_mb:.0f}MB system"
        now = time.monotonic()
        elapsed = max(now - self._io_sample_time, 0.001)
        rx_mb_s = max(rx_total - self._io_last_rx, 0) / elapsed / 1_000_000
        tx_mb_s = max(tx_total - self._io_last_tx, 0) / elapsed / 1_000_000
        self._io_sample_time = now
        self._io_last_rx = rx_total
        self._io_last_tx = tx_total
        self.diag_label.config(
            text=f"ARD online {online}/{configured}  I/O RX {rx_mb_s:.4f} MB/s TX {tx_mb_s:.4f} MB/s  {mem_text}"
        )
        self.after(UI_REFRESH_MS, self.refresh_status)

    def open_shelf(self, shelf: int) -> None:
        existing = self.shelf_pages.get(shelf)
        if existing and existing["window"].winfo_exists():
            existing["window"].lift()
            return

        window = tk.Toplevel(self)
        window.title(f"Trident Lifetest | Shelf {shelf}")
        window.configure(bg=COLORS["background"])
        window.geometry("1440x900")
        if SHELF_PAGE_MODE == "zoomed":
            try:
                window.state("zoomed")
            except tk.TclError:
                pass
        elif SHELF_PAGE_MODE == "fullscreen":
            window.attributes("-fullscreen", True)

        page = {"window": window, "tiles": []}
        self.shelf_pages[shelf] = page
        window.protocol("WM_DELETE_WINDOW", lambda s=shelf: self.close_shelf_page(s))
        window.bind("<Escape>", lambda _event, s=shelf: self.close_shelf_page(s))

        header = tk.Frame(window, bg=COLORS["background"], padx=18, pady=10)
        header.pack(fill="x")
        tk.Label(
            header, text=f"SHELF {shelf}  /  LASERS", bg=COLORS["background"],
            fg=COLORS["text"], font=("Segoe UI", 18, "bold"),
        ).pack(side="left")
        simulated = bool(self.zaber_controller and self.zaber_controller.mode == "simulated")
        mode_label = tk.Label(
            header,
            text="ZABER SIMULATION · no hardware motion" if simulated else "ZABER REAL MODE",
            bg=COLORS["background"],
            fg=COLORS["yellow"] if simulated else COLORS["green"],
            font=("Segoe UI", 10, "bold"),
        )
        mode_label.pack(side="left", padx=20)
        page["mode_label"] = mode_label
        tk.Button(
            header, text="Back to rack", command=lambda s=shelf: self.close_shelf_page(s),
            bg=COLORS["tile"], fg=COLORS["text"], relief="flat", padx=12, pady=5,
        ).pack(side="right")

        device_panel = tk.Frame(
            window, bg=COLORS["panel"], padx=10, pady=8,
            highlightthickness=1, highlightbackground=COLORS["border"],
        )
        device_panel.pack(fill="x", padx=14, pady=(0, 6))
        tk.Label(
            device_panel, text="CONNECTED DEVICES", bg=COLORS["panel"],
            fg=COLORS["muted"], font=("Segoe UI", 9, "bold"),
        ).pack(anchor="w", pady=(0, 5))
        device_cards = tk.Frame(device_panel, bg=COLORS["panel"])
        device_cards.pack(fill="x")
        for column in range(3):
            device_cards.grid_columnconfigure(column, weight=1, uniform=f"devices-{shelf}")
        device_widgets = {}
        for column, (key, title) in enumerate((
            ("labmax", "LabMax Power Meter"),
            ("scope", "Scope / Vigo"),
            ("zaber", "Zaber Rail"),
        )):
            card = tk.Frame(device_cards, bg=COLORS["tile"], padx=9, pady=6)
            card.grid(row=0, column=column, sticky="nsew", padx=3)
            tk.Label(
                card, text=title, bg=COLORS["tile"], fg=COLORS["text"],
                font=("Segoe UI", 10, "bold"),
            ).pack(anchor="w")
            status_row = tk.Frame(card, bg=COLORS["tile"])
            status_row.pack(fill="x", pady=(3, 2))
            light = self._light(status_row, COLORS["gray"])
            status_label = tk.Label(
                status_row, text="Checking…", bg=COLORS["tile"],
                fg=COLORS["muted"], font=("Segoe UI", 9), anchor="w",
            )
            status_label.pack(side="left", padx=(5, 0))
            entry = {"light": light, "label": status_label}
            if key == "zaber":
                controls = tk.Frame(card, bg=COLORS["tile"])
                controls.pack(anchor="w", pady=(3, 0))
                entry["home_button"] = tk.Button(
                    controls, text="Home", command=lambda s=shelf: self.home_rail(s),
                    bg=COLORS["border"], fg=COLORS["text"], relief="flat", padx=10,
                )
                entry["home_button"].pack(side="left", padx=(0, 5))
                entry["end_button"] = tk.Button(
                    controls, text="End", command=lambda s=shelf: self.end_rail(s),
                    bg=COLORS["border"], fg=COLORS["text"], relief="flat", padx=10,
                )
                entry["end_button"].pack(side="left")
                entry["end_hint"] = tk.Label(
                    controls, text="", bg=COLORS["tile"], fg=COLORS["muted"],
                    font=("Segoe UI", 8),
                )
                entry["end_hint"].pack(side="left", padx=(8, 0))
            device_widgets[key] = entry
        page["device_widgets"] = device_widgets

        grid = tk.Frame(window, bg=COLORS["background"], padx=12, pady=4)
        grid.pack(fill="both", expand=True)
        for column in range(SHELF_GRID_COLUMNS):
            grid.grid_columnconfigure(column, weight=1, uniform=f"shelf-{shelf}-col")
        for row in range(2):
            grid.grid_rowconfigure(row, weight=1, uniform=f"shelf-{shelf}-row")

        lasers = {}
        for laser in self.config_data.get("lasers", []):
            try:
                if int(laser.get("shelf", 0)) == shelf:
                    lasers[int(laser.get("position", 0))] = laser
            except (TypeError, ValueError):
                continue
        for position in range(1, 9):
            tile_data = self._shelf_laser_tile(
                grid, shelf, position, lasers.get(position)
            )
            tile_data["frame"].grid(
                row=(position - 1) // SHELF_GRID_COLUMNS,
                column=(position - 1) % SHELF_GRID_COLUMNS,
                sticky="nsew", padx=5, pady=5,
            )
            if tile_data.get("laser"):
                page["tiles"].append(tile_data)

    def open_laser_shortcut(self, shelf: int, position: int) -> None:
        for laser in self.config_data.get("lasers", []):
            try:
                matches = (
                    int(laser.get("shelf", 0)) == shelf
                    and int(laser.get("position", 0)) == position
                )
            except (TypeError, ValueError):
                matches = False
            if matches:
                self.open_laser_page(shelf, position, laser)
                return
        messagebox.showerror(
            "Laser not found",
            f"No configured laser at shelf {shelf}, position {position}.",
            parent=self,
        )

    def close_shelf_page(self, shelf: int) -> None:
        page = self.shelf_pages.pop(shelf, None)
        if page and page["window"].winfo_exists():
            page["window"].destroy()

    def _shelf_laser_tile(
        self, parent: tk.Misc, shelf: int, position: int,
        laser: dict | None,
    ) -> dict:
        empty = laser is None
        background = COLORS["tile"] if not empty else COLORS["tile_empty"]
        card = tk.Frame(
            parent, bg=background, padx=12, pady=10,
            highlightthickness=1, highlightbackground=COLORS["border"],
        )
        if empty:
            tk.Label(
                card, text=f"POSITION {position:02d}", bg=background,
                fg=COLORS["muted"], font=("Segoe UI", 12, "bold"),
            ).pack(anchor="w")
            tk.Label(
                card, text="Unconfigured laser position", bg=background,
                fg=COLORS["gray"], font=("Segoe UI", 10),
            ).pack(anchor="w", pady=(8, 0))
            return {"frame": card, "laser": None}

        name = label_value(laser, "name", f"Laser {position}")
        serial = label_value(laser, "laser_serial_number", "No serial")
        top = tk.Frame(card, bg=background)
        top.pack(fill="x")
        tk.Label(
            top, text=f"{position:02d}  {name}", bg=background,
            fg=COLORS["text"], font=("Segoe UI", 14, "bold"),
        ).pack(side="left")
        tk.Button(
            top, text="Details", command=lambda l=laser, s=shelf, p=position: self.open_laser_page(s, p, l),
            bg=COLORS["border"], fg=COLORS["text"], relief="flat", padx=8,
        ).pack(side="right")
        tk.Label(
            card, text=f"Serial: {serial}", bg=background,
            fg=COLORS["muted"], font=("Segoe UI", 10),
        ).pack(anchor="w", pady=(2, 7))

        arduino_panel = tk.Frame(card, bg=COLORS["panel"], padx=8, pady=7)
        arduino_panel.pack(fill="x", pady=(4, 0))
        arduino_header = tk.Frame(arduino_panel, bg=COLORS["panel"])
        arduino_header.pack(fill="x", pady=(0, 5))
        arduino_light = self._light(arduino_header, COLORS["gray"])
        arduino_connection_label = tk.Label(
            arduino_header, text=f"ARDUINO · {self._arduino_port(laser) or 'NO PORT'} · WAITING",
            bg=COLORS["panel"], fg=COLORS["muted"],
            font=("Segoe UI", 9, "bold"), anchor="w",
        )
        arduino_connection_label.pack(side="left", padx=(5, 0))
        telemetry_grid = tk.Frame(arduino_panel, bg=COLORS["panel"])
        telemetry_grid.pack(fill="x")
        telemetry_grid.grid_columnconfigure(0, weight=1, uniform=f"telemetry-{shelf}-{position}")
        telemetry_grid.grid_columnconfigure(1, weight=1, uniform=f"telemetry-{shelf}-{position}")
        telemetry_labels = {
            "laser_ok": "Laser OK",
            "enable_switch": "Enable switch",
            "measurement_switch": "Measurement switch",
            "prf_hz": "PRF",
            "duty_percent": "Duty cycle",
            "phase": "Phase",
            "temperature_c": "Temperature",
        }
        telemetry_values = {}
        for index, (field, title) in enumerate(telemetry_labels.items()):
            metric = tk.Frame(telemetry_grid, bg=COLORS["panel"])
            metric.grid(
                row=index // 2, column=index % 2,
                sticky="ew", padx=(0, 8), pady=2,
            )
            tk.Label(
                metric, text=title, bg=COLORS["panel"], fg=COLORS["muted"],
                font=("Segoe UI", 8), anchor="w",
            ).pack(anchor="w")
            value_label = tk.Label(
                metric, text="—", bg=COLORS["panel"], fg=COLORS["text"],
                font=("Segoe UI", 11, "bold"), anchor="w",
            )
            value_label.pack(anchor="w")
            telemetry_values[field] = value_label
        actions = tk.Frame(card, bg=background)
        actions.pack(fill="x", side="bottom", pady=(8, 0))
        move_button = tk.Button(
            actions, text="Move rail to this laser",
            command=lambda s=shelf, p=position, l=laser: self.move_to_laser(s, p, l),
            bg=COLORS["blue"], fg="#07111d", activebackground=COLORS["green"],
            relief="flat", font=("Segoe UI", 10, "bold"), padx=12, pady=7,
        )
        move_button.pack(side="left")
        target_label = tk.Label(
            actions, text=f"Target {label_value(laser, 'location')}",
            bg=background, fg=COLORS["muted"], font=("Segoe UI", 9),
        )
        target_label.pack(side="left", padx=(8, 0))
        move_label = tk.Label(
            actions, text="", bg=background, fg=COLORS["muted"],
            font=("Segoe UI", 9), anchor="w", wraplength=280,
        )
        move_label.pack(side="left", padx=(10, 0), fill="x", expand=True)
        return {
            "frame": card, "laser": laser, "shelf": shelf, "position": position,
            "arduino_port": self._arduino_port(laser),
            "arduino_light": arduino_light,
            "arduino_connection_label": arduino_connection_label,
            "telemetry_values": telemetry_values,
            "move_label": move_label,
            "move_button": move_button,
        }

    def open_laser_page(self, shelf: int, position: int, laser: dict) -> None:
        window = tk.Toplevel(self)
        laser_name = label_value(laser, "name", f"Laser {position}")
        serial_number = label_value(laser, "laser_serial_number", "No serial")
        window.title(f"{laser_name} | Details")
        window.configure(bg=COLORS["background"])
        window.geometry("1480x900")
        window.state("zoomed")
        body = tk.Frame(window, bg=COLORS["background"], padx=18, pady=10)
        body.pack(fill="both", expand=True)
        tk.Label(
            body, text=f"SHELF {shelf}  /  POSITION {position:02d}",
            bg=COLORS["background"], fg=COLORS["muted"],
            font=("Segoe UI", 10, "bold"),
        ).pack(anchor="w")
        tk.Label(
            body, text=f"{laser_name}  ·  {serial_number}",
            bg=COLORS["background"], fg=COLORS["text"],
            font=("Segoe UI", 18, "bold"),
        ).pack(anchor="w", pady=(2, 8))

        content = tk.Frame(body, bg=COLORS["background"])
        content.pack(fill="both", expand=True)
        content.grid_columnconfigure(0, weight=100, uniform="details")
        content.grid_columnconfigure(1, weight=63, uniform="details")
        content.grid_columnconfigure(2, weight=107, uniform="details")
        content.grid_rowconfigure(0, weight=1, uniform="detail-rows")
        content.grid_rowconfigure(1, weight=2, uniform="detail-rows")

        left = tk.Frame(content, bg=COLORS["background"])
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 8))
        left.grid_columnconfigure(0, weight=1)
        left.grid_rowconfigure(1, weight=1)
        instruments = tk.Frame(content, bg=COLORS["background"])
        instruments.grid(row=0, column=1, sticky="nsew", padx=8)
        instruments.grid_columnconfigure(0, weight=1)
        instruments.grid_rowconfigure(1, weight=1)
        right = tk.Frame(content, bg=COLORS["background"])
        right.grid(row=0, column=2, rowspan=2, sticky="nsew", padx=(8, 0))
        right.grid_rowconfigure(2, weight=1, uniform="history-plots")
        right.grid_rowconfigure(3, weight=1, uniform="history-plots")
        right.grid_columnconfigure(0, weight=1)

        tk.Label(
            left, text="LIVE ARDUINO STATUS", bg=COLORS["background"],
            fg=COLORS["muted"], font=("Segoe UI", 10, "bold"),
        ).grid(row=0, column=0, sticky="w", pady=(0, 4))
        live_panel = tk.Frame(left, bg=COLORS["panel"], padx=10, pady=8)
        live_panel.grid(row=1, column=0, sticky="nsew")
        live_panel.grid_columnconfigure(1, weight=1, uniform="status-values")
        live_panel.grid_columnconfigure(3, weight=1, uniform="status-values")
        live_header = tk.Frame(live_panel, bg=COLORS["panel"])
        live_header.grid(row=0, column=0, columnspan=4, sticky="ew", pady=(0, 5))
        connection_light = self._light(live_header, COLORS["gray"])
        connection_text = tk.Label(
            live_header, text=f"{self._arduino_port(laser) or 'No COM port'} · waiting",
            bg=COLORS["panel"], fg=COLORS["muted"], font=("Segoe UI", 9, "bold"),
        )
        connection_text.pack(side="left", padx=(5, 0))
        status_widgets = {}
        for index, field in enumerate(ARDUINO_STATUS_FIELDS):
            row_index = index // 2 + 1
            label_column = (index % 2) * 2
            title = tk.Label(
                live_panel, text=field.replace("_", " ").title(),
                bg=COLORS["panel"], fg=COLORS["muted"],
                font=("Segoe UI", 8), anchor="w",
            )
            title.grid(row=row_index, column=label_column, sticky="w", padx=(0, 5), pady=1)
            value = tk.Label(
                live_panel, text="—", bg=COLORS["panel"], fg=COLORS["text"],
                font=("Segoe UI", 9, "bold"), anchor="w",
            )
            value.grid(row=row_index, column=label_column + 1, sticky="ew", padx=(0, 12), pady=1)
            status_widgets[field] = value

        scope_assignment = self.scope_shelves.get(shelf)
        scope_id = scope_assignment.get("scope_id", "") if scope_assignment else ""
        scope_owner = f"{scope_id}:{shelf}:{position}:{serial_number}"
        power_panel = tk.Frame(
            left, bg=COLORS["panel"], padx=9, pady=5,
            highlightthickness=1, highlightbackground=COLORS["border"],
        )
        power_panel.grid(row=2, column=0, sticky="ew", pady=(6, 0))
        tk.Label(
            power_panel, text="LABMAX POWER", bg=COLORS["panel"],
            fg=COLORS["muted"], font=("Segoe UI", 9, "bold"),
        ).pack(anchor="w")
        power_line = tk.Frame(power_panel, bg=COLORS["panel"])
        power_line.pack(fill="x", pady=(2, 0))
        power_light = self._light(power_line, COLORS["gray"])
        live_power_value = tk.Label(
            power_line, text="— W", bg=COLORS["panel"], fg=COLORS["text"],
            font=("Segoe UI", 16, "bold"), anchor="w",
        )
        live_power_value.pack(side="left", padx=(6, 0))
        live_power_info = tk.Label(
            power_line, text="—", bg=COLORS["panel"],
            fg=COLORS["muted"], font=("Segoe UI", 8), anchor="w", justify="left",
            wraplength=360,
        )
        live_power_info.pack(side="left", padx=(8, 0), fill="x", expand=True)

        tk.Label(
            instruments, text="ARDUINO CONTROL", bg=COLORS["background"],
            fg=COLORS["muted"], font=("Segoe UI", 10, "bold"),
        ).grid(row=0, column=0, sticky="w", pady=(0, 4))
        control_panel = tk.Frame(instruments, bg=COLORS["panel"], padx=10, pady=8)
        control_panel.grid(row=1, column=0, sticky="nsew")
        control_panel.grid_columnconfigure(1, weight=1)
        tk.Label(
            control_panel, text="Command (cmd)", bg=COLORS["panel"],
            fg=COLORS["muted"], font=("Segoe UI", 8, "bold"), anchor="w",
        ).grid(row=0, column=0, sticky="w", padx=(0, 6), pady=3)
        command_entry = tk.Entry(
            control_panel, bg=COLORS["tile"], fg=COLORS["text"],
            insertbackground=COLORS["text"], relief="flat",
        )
        command_entry.grid(row=0, column=1, sticky="ew", pady=3)
        tk.Label(
            control_panel, text="Value (JSON)", bg=COLORS["panel"],
            fg=COLORS["muted"], font=("Segoe UI", 8, "bold"), anchor="w",
        ).grid(row=1, column=0, sticky="w", padx=(0, 6), pady=3)
        command_value_entry = tk.Entry(
            control_panel, bg=COLORS["tile"], fg=COLORS["text"],
            insertbackground=COLORS["text"], relief="flat",
        )
        command_value_entry.grid(row=1, column=1, sticky="ew", pady=3)
        tk.Label(
            control_panel, text="Examples: SET_MEASUREMENT / true · STOP / blank",
            bg=COLORS["panel"], fg=COLORS["muted"],
            font=("Segoe UI", 7), anchor="w", wraplength=300,
        ).grid(row=2, column=0, columnspan=2, sticky="w", pady=(2, 6))
        tk.Label(
            control_panel, text="Response", bg=COLORS["panel"],
            fg=COLORS["muted"], font=("Segoe UI", 8, "bold"), anchor="w",
        ).grid(row=3, column=0, columnspan=2, sticky="w")
        response_box = tk.Text(
            control_panel, height=5, wrap="word", bg=COLORS["tile"],
            fg=COLORS["text"], insertbackground=COLORS["text"],
            relief="flat", state="disabled", font=("Consolas", 8),
        )
        response_box.grid(row=4, column=0, columnspan=2, sticky="nsew", pady=(3, 6))
        control_panel.grid_rowconfigure(4, weight=1)
        last_displayed_reply = [None]

        def show_response(value: dict | str) -> None:
            response_box.config(state="normal")
            response_box.delete("1.0", "end")
            response_box.insert(
                "1.0", value if isinstance(value, str)
                else json.dumps(value, ensure_ascii=False, indent=2),
            )
            response_box.config(state="disabled")

        def send_arduino_command() -> None:
            command_name = command_entry.get().strip()
            if not command_name:
                show_response("Enter a command name, such as SET_MEASUREMENT.")
                return
            port = self._arduino_port(laser)
            command = {"cmd": command_name}
            raw_value = command_value_entry.get().strip()
            if raw_value:
                try:
                    command["value"] = json.loads(raw_value)
                except json.JSONDecodeError:
                    command["value"] = raw_value
            if not self.monitor or not port or not self.monitor.send(
                port, command, track_response=True
            ):
                show_response(f"Not sent: Arduino {port or '(no COM port)'} is not connected.")
                return
            show_response({"sent": command, "status": "waiting for Arduino response"})

        tk.Button(
            control_panel, text="Send command", command=send_arduino_command,
            bg=COLORS["blue"], fg="#07111d", relief="flat", padx=9, pady=4,
        ).grid(row=5, column=0, columnspan=2, sticky="e")
        command_entry.bind("<Return>", lambda _event: send_arduino_command())
        command_value_entry.bind("<Return>", lambda _event: send_arduino_command())

        scope_panel = tk.Frame(
            content, bg=COLORS["panel"], padx=9, pady=8,
            highlightthickness=1, highlightbackground=COLORS["border"],
        )
        scope_panel.grid(
            row=1, column=0, columnspan=2, sticky="nsew", padx=(0, 8), pady=(8, 0)
        )
        tk.Label(
            scope_panel, text="PICOSCOPE", bg=COLORS["panel"],
            fg=COLORS["muted"], font=("Segoe UI", 9, "bold"),
        ).pack(anchor="w")
        generator_controls = tk.Frame(scope_panel, bg=COLORS["panel"])
        generator_controls.pack(fill="x", pady=(3, 5))
        scope_line = tk.Frame(scope_panel, bg=COLORS["panel"])
        scope_line.pack(fill="x", pady=(6, 3))
        scope_light = self._light(scope_line, COLORS["gray"])
        scope_connection_value = tk.Label(
            scope_line, text="Checking…", bg=COLORS["panel"],
            fg=COLORS["text"], font=("Segoe UI", 10, "bold"), anchor="w",
            wraplength=360,
        )
        scope_connection_value.pack(side="left", padx=(6, 0))
        tk.Label(
            scope_panel, text="LIVE FALL TIME 80–20% · MEAN ± SD", bg=COLORS["panel"],
            fg=COLORS["muted"], font=("Segoe UI", 8, "bold"), anchor="w",
        ).pack(anchor="w")
        live_fall_value = tk.Label(
            scope_panel, text="— µs", bg=COLORS["panel"], fg=COLORS["text"],
            font=("Segoe UI", 15, "bold"), anchor="w",
        )
        live_fall_value.pack(anchor="w")
        live_capture_info = tk.Label(
            scope_panel, text="Waiting for live capture", bg=COLORS["panel"],
            fg=COLORS["muted"], font=("Segoe UI", 7), anchor="w", justify="left",
            wraplength=250,
        )
        live_capture_info.pack(anchor="w", fill="x", pady=(0, 3))
        waveform_plot = LiveWaveformPlot(scope_panel)
        waveform_plot.pack(fill="both", expand=True, pady=(1, 4))
        generator_status = tk.Label(
            generator_controls, text="Test signal output is off", bg=COLORS["panel"],
            fg=COLORS["muted"], font=("Segoe UI", 8), anchor="w", justify="left",
            wraplength=250,
        )
        generator_status.pack(side="left", anchor="w", fill="x", expand=True, padx=(0, 8))
        generator_buttons = tk.Frame(generator_controls, bg=COLORS["panel"])
        generator_buttons.pack(side="right", anchor="e")

        history_header = tk.Frame(right, bg=COLORS["background"])
        history_header.grid(row=0, column=0, sticky="ew", pady=(0, 4))
        tk.Label(
            history_header, text="HISTORICAL DATA", bg=COLORS["background"],
            fg=COLORS["muted"], font=("Segoe UI", 10, "bold"),
        ).pack(side="left")
        history_path = tk.Label(
            right, text=f"Data: data/{serial_number}/  (or data/{serial_number}.csv)",
            bg=COLORS["background"], fg=COLORS["muted"],
            font=("Segoe UI", 8), anchor="w", justify="left", wraplength=600,
        )
        history_path.grid(row=1, column=0, sticky="ew", pady=(0, 4))
        history_status = tk.Label(
            right, text="Loading history…", bg=COLORS["background"],
            fg=COLORS["muted"], font=("Segoe UI", 8), anchor="w",
        )
        history_status.grid(row=4, column=0, sticky="w", pady=(4, 0))
        power_plot = HistoryPlot(right, "POWER", "W")
        power_plot.grid(row=2, column=0, sticky="nsew", pady=(0, 5))
        fall_plot = HistoryPlot(right, "FALL TIME", "ns")
        fall_plot.grid(row=3, column=0, sticky="nsew", pady=(5, 0))

        data_directory = (
            self.data_store.data_directory if self.data_store
            else (self.config_path.parent / "data")
        )
        history_queue: queue.Queue = queue.Queue()
        last_waveform_update = [None]
        recent_fall_averages: deque[float] = deque(maxlen=10)

        def load_history() -> None:
            history_status.config(text="Loading history…")

            def worker() -> None:
                try:
                    data = load_laser_history(data_directory, serial_number)
                    history_queue.put((data, None))
                except Exception as exc:
                    history_queue.put((None, str(exc)))

            threading.Thread(target=worker, name=f"History-{serial_number}", daemon=True).start()

        def poll_history() -> None:
            if not window.winfo_exists():
                return
            try:
                data, error = history_queue.get_nowait()
            except queue.Empty:
                window.after(100, poll_history)
                return
            if error:
                history_status.config(text=f"History load error: {error}", fg=COLORS["red"])
                return
            power_plot.set_points(data["power"])
            fall_plot.set_points(data["fall_time"])
            history_status.config(
                text=f"{len(data['power'])} power · {len(data['fall_time'])} historical fall-time samples",
                fg=COLORS["muted"],
            )

        tk.Button(
            history_header, text="Reload", command=load_history,
            bg=COLORS["tile"], fg=COLORS["text"], relief="flat", padx=8,
        ).pack(side="right")

        def start_test_signal() -> None:
            if not self.scope_live_monitor or not scope_id:
                generator_status.config(text="No live PicoScope assigned to this shelf")
                return
            settings = self.scope_live_monitor.signal_generator_settings_for(scope_id)
            if scope_assignment:
                settings["trigger_edge"] = (
                    scope_assignment.get("trigger_edge") or settings.get("trigger_edge")
                )
                shelf_threshold = scope_assignment.get("trigger_threshold_mv")
                if shelf_threshold is not None:
                    settings["trigger_threshold_mv"] = float(shelf_threshold)
            waveform_path = Path(str(settings.get("waveform_csv", "data/SigGen_20261209.csv")))
            if not waveform_path.is_absolute():
                waveform_path = self.config_path.resolve().parent / waveform_path
            generator_status.config(
                text=(f"Arming for EXT {settings.get('trigger_edge', 'rising')} "
                      f"@ {settings.get('trigger_threshold_mv', 500):g} mV · "
                      f"{settings.get('shots', 1)} shot(s)/trigger · "
                      f"{settings.get('frequency_hz', 1500):g} Hz · "
                      f"{settings.get('offset_uv', 60000) / 1000:g} mV offset · "
                      f"{settings.get('peak_to_peak_uv', 120000) / 1000:g} mV p-p · "
                      f"{waveform_path.name}"),
                fg=COLORS["yellow"],
            )
            accepted, message = self.scope_live_monitor.start_signal_generator(scope_id, scope_owner)
            if not accepted:
                generator_status.config(text=f"Not started: {message}", fg=COLORS["red"])

        def stop_test_signal() -> None:
            if self.scope_live_monitor and scope_id:
                self.scope_live_monitor.stop_signal_generator(scope_id, scope_owner)
                generator_status.config(text="Stopping output · setting 0 V", fg=COLORS["yellow"])

        tk.Button(
            generator_buttons, text="Start test signal", command=start_test_signal,
            bg=COLORS["blue"], fg="#07111d", relief="flat", padx=7,
            font=("Segoe UI", 8, "bold"),
        ).pack(side="left", padx=(0, 5))
        tk.Button(
            generator_buttons, text="Stop signal", command=stop_test_signal,
            bg=COLORS["tile"], fg=COLORS["text"], relief="flat", padx=7,
            font=("Segoe UI", 8),
        ).pack(side="left")

        def refresh_arduino_status() -> None:
            if not window.winfo_exists():
                return
            port = self._arduino_port(laser)
            snapshots = self.monitor.snapshots() if self.monitor else {}
            snapshot = snapshots.get(port) if port else None
            online = bool(snapshot and snapshot.get("online"))
            status = snapshot.get("status", {}) if snapshot else {}
            has_status = online and bool(status)
            if online:
                connection_color = COLORS["green"]
                connection_value = "connected"
            elif snapshot and snapshot.get("last_error"):
                connection_color = COLORS["red"]
                connection_value = "connection error"
            else:
                connection_color = COLORS["yellow"] if port else COLORS["gray"]
                connection_value = "waiting" if port else "no COM port configured"
            connection_light.itemconfig(1, fill=connection_color, outline=connection_color)
            connection_text.config(text=f"{port or 'No COM port'} · {connection_value}")
            for field, widget in status_widgets.items():
                value = status.get(field) if has_status else None
                if value is None:
                    display = "—"
                elif isinstance(value, bool):
                    display = "true" if value else "false"
                elif isinstance(value, float):
                    display = f"{value:.5g}"
                else:
                    display = str(value)
                widget.config(text=display)
            if snapshot:
                reply_time = snapshot.get("last_reply_time")
                if reply_time and reply_time != last_displayed_reply[0]:
                    show_response(snapshot.get("last_reply", {}))
                    last_displayed_reply[0] = reply_time
            window.after(500, refresh_arduino_status)

        def refresh_instruments() -> None:
            if not window.winfo_exists():
                return
            labmaxes = self.labmax_monitor.snapshots() if self.labmax_monitor else {}
            labmax = labmaxes.get(shelf)
            if not labmax:
                power_light.itemconfig(1, fill=COLORS["gray"], outline=COLORS["gray"])
                live_power_value.config(text="— W")
                live_power_info.config(text="—")
            elif labmax.get("online"):
                power_light.itemconfig(1, fill=COLORS["green"], outline=COLORS["green"])
                power = labmax.get("power_w")
                live_power_value.config(
                    text=f"{power:.6g} W" if isinstance(power, (int, float)) else "— W"
                )
                age = labmax.get("sample_age_s")
                live_power_info.config(
                    text=f"Updated {age:.1f}s ago"
                    if isinstance(age, (int, float)) else "Updated —"
                )
            elif labmax.get("last_error"):
                power_light.itemconfig(1, fill=COLORS["red"], outline=COLORS["red"])
                live_power_value.config(text="— W")
                live_power_info.config(text="—")
            else:
                power_light.itemconfig(1, fill=COLORS["yellow"], outline=COLORS["yellow"])
                live_power_value.config(text="— W")
                live_power_info.config(text="—")

            scope_map = scope_assignment
            scope_statuses = self.scope_monitor.snapshots() if self.scope_monitor else {}
            scope_snapshot = scope_statuses.get(scope_map.get("scope_id", "")) if scope_map else None
            live_snapshots = self.scope_live_monitor.snapshots() if self.scope_live_monitor else {}
            live_capture = live_snapshots.get(scope_id) if scope_id else None
            if not scope_map:
                scope_color, scope_text = COLORS["gray"], "Not configured"
            elif live_capture and live_capture.get("state") == "error":
                scope_color, scope_text = COLORS["red"], live_capture.get("message", "Capture error")
            elif live_capture and live_capture.get("state") in {"connecting", "capturing", "live"}:
                scope_color, scope_text = COLORS["green"], "Averaging"
            elif live_capture and live_capture.get("state") == "stopping":
                scope_color, scope_text = COLORS["yellow"], "Stopping"
            elif scope_snapshot and scope_snapshot.get("online"):
                scope_color, scope_text = COLORS["green"], "SDK connected"
            elif scope_snapshot and scope_snapshot.get("checked_at") and scope_snapshot.get("message"):
                scope_color = COLORS["red"] if "status 0x" in scope_snapshot["message"].lower() else COLORS["yellow"]
                scope_text = scope_snapshot["message"]
            else:
                scope_color, scope_text = COLORS["yellow"], "Checking SDK"
            scope_light.itemconfig(1, fill=scope_color, outline=scope_color)
            scope_connection_value.config(text=scope_text)
            if live_capture:
                fall_time = live_capture.get("fall_time_ns")
                sample_count = live_capture.get("sample_count", 0)
                sample_interval = live_capture.get("sample_interval_ns")
                timestamp = live_capture.get("update_time")
                updated_text = time.strftime("%H:%M:%S", time.localtime(timestamp)) if timestamp else "—"
                rate_text = f"{sample_interval:.4g} ns/sample" if isinstance(sample_interval, (int, float)) else "choosing timebase"
                live_capture_info.config(
                    text=f"{live_capture.get('average_count', 0)} waveforms · {sample_count:,} points · {rate_text} · updated {updated_text}"
                )
                if timestamp and timestamp != last_waveform_update[0]:
                    waveform_plot.set_waveform(
                        live_capture.get("waveform_time_ms", []),
                        live_capture.get("waveform_mv", []),
                        live_capture.get("fall_points", []),
                        live_capture.get("trigger_values_v", []),
                        live_capture.get("trigger_channel", "EXT"),
                        live_capture.get("waveform_channel", ""),
                    )
                    if isinstance(fall_time, (int, float)):
                        recent_fall_averages.append(fall_time / 1000.0)
                        mean_us = statistics.mean(recent_fall_averages)
                        count = len(recent_fall_averages)
                        if count > 1:
                            stddev_us = statistics.stdev(recent_fall_averages)
                            live_fall_value.config(
                                text=f"{mean_us:.5g} ± {stddev_us:.3g} µs  (n={count})"
                            )
                        else:
                            live_fall_value.config(text=f"{mean_us:.5g} µs  (SD pending, 1/10)")
                    else:
                        live_fall_value.config(text="No falling edge found")
                    last_waveform_update[0] = timestamp
                generator_status.config(
                    text=live_capture.get("signal_generator_message", "Output off"),
                    fg=COLORS["green"] if live_capture.get("signal_generator_active") else COLORS["muted"],
                )
            else:
                live_capture_info.config(text="Waiting for live capture")
                live_fall_value.config(text="— µs")
            window.after(500, refresh_instruments)

        def close_laser_page() -> None:
            if self.scope_live_monitor and scope_id:
                self.scope_live_monitor.stop_signal_generator(scope_id, scope_owner)
                self.scope_live_monitor.stop_live(scope_id, scope_owner)
            window.destroy()

        window.protocol("WM_DELETE_WINDOW", close_laser_page)

        controls = tk.Frame(body, bg=COLORS["background"])
        controls.pack(fill="x", pady=(12, 0))
        tk.Button(
            controls, text="Move rail to this laser",
            command=lambda s=shelf, p=position, l=laser: self.move_to_laser(s, p, l),
            bg=COLORS["blue"], fg="#07111d", relief="flat", padx=12, pady=7,
        ).pack(side="left")
        tk.Button(
            controls, text="Close", command=close_laser_page,
            bg=COLORS["tile"], fg=COLORS["text"], relief="flat", padx=12, pady=7,
        ).pack(side="right")
        refresh_arduino_status()
        refresh_instruments()
        if self.scope_live_monitor and scope_id and scope_assignment:
            accepted, message = self.scope_live_monitor.start_live(
                scope_id, scope_owner, shelf,
                scope_assignment.get("waveform_channel", ""), serial_number,
                scope_assignment.get("trigger_channel", "EXT"),
                scope_assignment.get("trigger_edge") or None,
                scope_assignment.get("trigger_threshold_mv"),
            )
            if not accepted:
                scope_connection_value.config(text=message)
                scope_light.itemconfig(1, fill=COLORS["red"], outline=COLORS["red"])
        elif not scope_assignment:
            scope_connection_value.config(text="No PicoScope configured for this shelf")
        load_history()
        window.after(100, poll_history)

    def _laser_live_text(
        self, laser: dict, shelf: int,
        snapshots: dict | None = None, labmaxes: dict | None = None,
        scope_statuses: dict | None = None,
    ) -> str:
        port = self._arduino_port(laser)
        if snapshots is None:
            snapshots = self.monitor.snapshots() if self.monitor else {}
        if labmaxes is None:
            labmaxes = self.labmax_monitor.snapshots() if self.labmax_monitor else {}
        snapshot = snapshots.get(port) if port else None
        status = snapshot.get("status", {}) if snapshot else {}
        if snapshot and snapshot.get("online"):
            enabled = "ON" if status.get("control_enable") else "OFF"
            measuring = bool(status.get("measurement_switch")) or status.get("state") == "MEASUREMENT_MODE"
            temp = status.get("temperature_c")
            temp_text = f"{temp:.1f}°C" if isinstance(temp, (int, float)) and status.get("temperature_valid") else "—"
            arduino_text = "online"
        else:
            enabled, measuring, temp_text, arduino_text = "—", False, "—", "offline"
        labmax = labmaxes.get(shelf)
        power = labmax.get("power_w") if labmax and labmax.get("online") else None
        power_text = f"{power:.4g} W" if isinstance(power, (int, float)) else "—"
        scope_map = self.scope_shelves.get(shelf, {})
        if scope_statuses is None:
            scope_statuses = self.scope_monitor.snapshots() if self.scope_monitor else {}
        scope_state = scope_statuses.get(scope_map.get("scope_id", ""), {})
        scope_channels = f"{scope_map.get('trigger_channel', '?')}→{scope_map.get('waveform_channel', '?')}"
        scope_text = "SDK OK" if scope_state.get("online") else "SDK offline"
        return (
            f"ARD {arduino_text} · EN {enabled} · "
            f"MEAS {'ON' if measuring else 'OFF' if arduino_text == 'online' else '—'} · "
            f"T {temp_text} · Power {power_text} · Scope {scope_channels} {scope_text}"
        )

    def _log_device_disconnects(
        self, arduinos: dict, labmaxes: dict, scopes: dict,
    ) -> None:
        if not self.data_store:
            return

        current: dict[str, tuple[bool, str, str]] = {}
        for port, snapshot in arduinos.items():
            current[f"arduino:{port}"] = (
                bool(snapshot.get("online")), f"Arduino on {port}",
                snapshot.get("last_error") or "no recent status response",
            )
        for shelf, snapshot in labmaxes.items():
            current[f"labmax:{shelf}"] = (
                bool(snapshot.get("online")), f"LabMax on shelf {shelf}",
                snapshot.get("last_error") or "no recent power reading",
            )
        for scope_id, snapshot in scopes.items():
            current[f"scope:{scope_id}"] = (
                bool(snapshot.get("online")), f"PicoScope {scope_id}",
                snapshot.get("message") or "scope is no longer detected",
            )

        if self.zaber_controller and self.zaber_controller.mode == "real":
            for shelf, snapshot in self.zaber_controller.rail_snapshots().items():
                current[f"zaber:{shelf}"] = (
                    bool(snapshot.get("online")), f"Zaber rail on shelf {shelf}",
                    snapshot.get("message") or "rail is no longer responding",
                )

        for key, (online, label, reason) in current.items():
            was_online = self._device_online_state.get(key)
            if was_online is True and not online:
                self.data_store.logger.warning(
                    "Communication lost with %s: %s", label, reason
                )
            self._device_online_state[key] = online

    def _refresh_shelf_pages(
        self, snapshots: dict, labmaxes: dict, scope_statuses: dict,
    ) -> None:
        move_statuses = self.zaber_controller.snapshots() if self.zaber_controller else {}
        rail_statuses = self.zaber_controller.rail_snapshots() if self.zaber_controller else {}
        for shelf, page in list(self.shelf_pages.items()):
            if not page["window"].winfo_exists():
                self.shelf_pages.pop(shelf, None)
                continue
            for tile in page["tiles"]:
                port = tile.get("arduino_port", "")
                snapshot = snapshots.get(port) if port else None
                online = bool(snapshot and snapshot.get("online"))
                has_status = online and bool(snapshot.get("status"))
                status = snapshot.get("status", {}) if snapshot else {}
                if online:
                    connection_color, connection_state = COLORS["green"], "CONNECTED"
                elif snapshot and snapshot.get("last_error"):
                    connection_color, connection_state = COLORS["red"], "ERROR"
                else:
                    connection_color, connection_state = COLORS["yellow"], "WAITING"
                tile["arduino_light"].itemconfig(
                    1, fill=connection_color, outline=connection_color,
                )
                tile["arduino_connection_label"].config(
                    text=f"ARDUINO · {port or 'NO PORT'} · {connection_state}",
                    fg=COLORS["text"] if online else COLORS["muted"],
                )

                values = tile["telemetry_values"]
                laser_ok = status.get("laser_ok")
                enable_switch = status.get("enable_switch")
                measurement_switch = status.get("measurement_switch")
                prf = status.get("prf_hz")
                duty = status.get("duty_percent")
                phase = status.get("phase")
                temperature = status.get("temperature_c")
                temperature_valid = status.get(
                    "temperature_valid", isinstance(temperature, (int, float)),
                )
                display_values = {
                    "laser_ok": ("OK" if laser_ok else "NOT OK") if has_status and isinstance(laser_ok, bool) else "—",
                    "enable_switch": ("ON" if enable_switch else "OFF") if has_status and isinstance(enable_switch, bool) else "—",
                    "measurement_switch": ("ON" if measurement_switch else "OFF") if has_status and isinstance(measurement_switch, bool) else "—",
                    "prf_hz": f"{prf:g} Hz" if has_status and isinstance(prf, (int, float)) else "—",
                    "duty_percent": f"{duty:g}%" if has_status and isinstance(duty, (int, float)) else "—",
                    "phase": str(phase) if has_status and phase else "—",
                    "temperature_c": f"{temperature:.1f} °C" if has_status and temperature_valid and isinstance(temperature, (int, float)) else "—",
                }
                for field, value in display_values.items():
                    color = COLORS["text"]
                    if field == "laser_ok" and value != "—":
                        color = COLORS["green"] if laser_ok else COLORS["red"]
                    values[field].config(text=value, fg=color)
                key = f"{shelf}-{tile['position']}"
                move = move_statuses.get(key, {})
                state = move.get("state", "")
                tile["move_label"].config(text=move.get("message", ""))
                tile["move_button"].config(
                    state="disabled" if state in {"connecting", "moving"} else "normal"
                )
            simulated = bool(self.zaber_controller and self.zaber_controller.mode == "simulated")
            page["mode_label"].config(
                text="ZABER SIMULATION · no hardware motion" if simulated else "ZABER REAL MODE",
                fg=COLORS["yellow"] if simulated else COLORS["green"],
            )

            device_widgets = page["device_widgets"]
            labmax = labmaxes.get(shelf)
            if not labmax:
                labmax_color, labmax_text = COLORS["gray"], "Not configured"
            elif labmax.get("online"):
                labmax_color = COLORS["green"]
                power = labmax.get("power_w")
                labmax_text = f"{power:.4g} W" if isinstance(power, (int, float)) else "Connected"
            elif labmax.get("last_error"):
                labmax_color, labmax_text = COLORS["red"], "Connection error"
            else:
                labmax_color = COLORS["yellow"]
                labmax_text = f"{labmax.get('port', '—')} · waiting"
            self._set_device_indicator(device_widgets["labmax"], labmax_color, labmax_text)

            scope_map = self.scope_shelves.get(shelf)
            scope_snapshot = scope_statuses.get(scope_map["scope_id"]) if scope_map else None
            if not scope_map:
                scope_color, scope_text = COLORS["gray"], "Not configured"
            elif scope_snapshot and scope_snapshot.get("online"):
                scope_color, scope_text = COLORS["green"], "SDK connected"
            elif scope_snapshot and (
                "unavailable" in scope_snapshot.get("message", "").lower()
                or "sdk status" in scope_snapshot.get("message", "").lower()
            ):
                scope_color, scope_text = COLORS["red"], "SDK error"
            else:
                scope_color, scope_text = COLORS["yellow"], "Waiting for scope"
            if scope_map:
                channels = f"{scope_map['trigger_channel']}→{scope_map['waveform_channel']}"
                scope_text = f"{channels} · {scope_text}"
            self._set_device_indicator(device_widgets["scope"], scope_color, scope_text)

            rail = rail_statuses.get(shelf)
            if not rail:
                rail_color, rail_text = COLORS["gray"], "Not configured"
            elif simulated:
                rail_color = COLORS["yellow"]
                position_mm = rail.get("position_mm")
                position_text = f"{position_mm:.3f} mm" if isinstance(position_mm, (int, float)) else "Position —"
                rail_text = f"SIM · {position_text}"
            elif rail.get("online"):
                rail_color = COLORS["green"]
                position_mm = rail.get("position_mm")
                position_text = f"{position_mm:.3f} mm" if isinstance(position_mm, (int, float)) else "Position —"
                homed_text = "homed" if rail.get("homed") else "needs home"
                rail_text = f"{position_text} · {homed_text}"
            elif rail.get("state") == "error":
                rail_color, rail_text = COLORS["red"], "Connection error"
            else:
                rail_color, rail_text = COLORS["yellow"], "Checking rail…"
            self._set_device_indicator(device_widgets["zaber"], rail_color, rail_text)

            rail_busy = bool(rail and rail.get("state") in {"connecting", "moving", "homing"})
            device_widgets["zaber"]["home_button"].config(
                state="disabled" if not rail or rail_busy else "normal"
            )
            end_target = self.zaber_controller.end_target(shelf) if self.zaber_controller else None
            device_widgets["zaber"]["end_button"].config(
                state="disabled" if not rail or rail_busy or end_target is None else "normal"
            )
            device_widgets["zaber"]["end_hint"].config(
                text=f"End target: {end_target:g} mm" if end_target is not None else "Set end_position_mm_by_shelf to enable End"
            )

    @staticmethod
    def _set_device_indicator(widgets: dict, color: str, value: str) -> None:
        widgets["light"].itemconfig(1, fill=color, outline=color)
        widgets["label"].config(text=value)

    def move_to_laser(self, shelf: int, position: int, laser: dict) -> None:
        if not self.zaber_controller:
            return
        try:
            accepted = self.zaber_controller.request_move(shelf, position, laser)
        except (ValueError, RuntimeError) as exc:
            messagebox.showerror("Zaber move unavailable", str(exc))
            return
        if self.data_store:
            self.data_store.logger.info(
                "Zaber move button selected shelf %d position %d (accepted=%s)",
                shelf, position, accepted,
            )
            try:
                self.data_store.save_event("zaber_move_requested", {
                    "shelf": shelf, "position": position,
                    "laser_serial_number": laser.get("laser_serial_number"),
                    "target_location": laser.get("location"),
                    "mode": self.zaber_controller.mode,
                    "accepted": accepted,
                })
            except OSError:
                self.data_store.logger.exception("Could not save Zaber move request")

    def home_rail(self, shelf: int) -> None:
        self._request_rail_action(shelf, "home")

    def end_rail(self, shelf: int) -> None:
        self._request_rail_action(shelf, "end")

    def _request_rail_action(self, shelf: int, action: str) -> None:
        if not self.zaber_controller:
            return
        try:
            accepted = (
                self.zaber_controller.request_home(shelf)
                if action == "home" else self.zaber_controller.request_end(shelf)
            )
        except (ValueError, RuntimeError) as exc:
            messagebox.showerror(f"Zaber {action.title()} unavailable", str(exc))
            return
        if self.data_store:
            self.data_store.logger.info(
                "Zaber %s requested for shelf %d (accepted=%s)", action, shelf, accepted
            )
            try:
                self.data_store.save_event("zaber_rail_action_requested", {
                    "shelf": shelf, "action": action,
                    "mode": self.zaber_controller.mode, "accepted": accepted,
                })
            except OSError:
                self.data_store.logger.exception("Could not save Zaber %s request", action)

    def close(self) -> None:
        if self._closing:
            return
        self._closing = True
        self.title("Trident Lifetest | Disconnecting devices…")
        if self.monitor:
            self.monitor.stop()
        if self.labmax_monitor:
            self.labmax_monitor.stop()
        if self.scope_monitor:
            self.scope_monitor.stop()
        if self.scope_live_monitor:
            self.scope_live_monitor.stop()
        for monitor in self._retired_scope_live_monitors:
            monitor.stop()
        threading.Thread(
            target=self._wait_for_disconnects,
            name="Device-shutdown",
            daemon=True,
        ).start()
        self.after(50, self._finish_close_when_disconnected)

    def _wait_for_disconnects(self) -> None:
        if self.zaber_controller:
            self.zaber_controller.stop()
        for monitor in (
            self.monitor, self.labmax_monitor, self.scope_monitor,
            self.scope_live_monitor, *self._retired_scope_live_monitors,
            self.zaber_controller,
        ):
            if monitor:
                monitor.wait_stopped()
        self._shutdown_complete = True

    def _finish_close_when_disconnected(self) -> None:
        if self._shutdown_complete:
            if self.data_store:
                self.data_store.logger.info("All monitor workers stopped; GUI closing")
                for handler in list(self.data_store.logger.handlers):
                    handler.flush()
                    handler.close()
                    self.data_store.logger.removeHandler(handler)
            self.destroy()
        else:
            self.after(50, self._finish_close_when_disconnected)

    def _record_arduino_status(self, port: str, status: dict) -> None:
        if not self.data_store:
            return
        self.data_store.logger.debug("Arduino %s status: %s", port, status)
        try:
            self.data_store.save_event("arduino_status", {"port": port, "status": status})
        except OSError:
            self.data_store.logger.exception("Could not save Arduino status for %s", port)

    def _record_labmax_sample(self, shelf: int, sample: dict) -> None:
        if not self.data_store:
            return
        self.data_store.logger.debug("LabMax shelf %d sample: %s", shelf, sample)
        try:
            self.data_store.save_event("labmax_power", {"shelf": shelf, **sample})
        except OSError:
            self.data_store.logger.exception("Could not save LabMax sample for shelf %d", shelf)

    def _record_scope_capture(self, request: dict, result: dict) -> None:
        if not self.data_store:
            return
        fall_time_ns = result.get("fall_time_ns")
        self.data_store.logger.info(
            "PicoScope %s shelf %s laser %s: %s-wave average, %s samples at %.6g ns/sample, fall time %s ns",
            result.get("scope_id"), request.get("shelf"), request.get("laser_serial", "unknown"),
            result.get("average_count"), result.get("sample_count"),
            result.get("sample_interval_ns", 0.0), fall_time_ns,
        )

    def _record_zaber_status(self, key: str, status: dict) -> None:
        if not self.data_store:
            return
        if status.get("state") == "error":
            self.data_store.logger.error("Zaber move %s failed: %s", key, status.get("message"))
        else:
            self.data_store.logger.info("Zaber move %s: %s", key, status.get("message"))
        try:
            self.data_store.save_event("zaber_move_status", {
                "laser_key": key, **status,
            })
        except OSError:
            self.data_store.logger.exception("Could not save Zaber status for %s", key)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Trident laser lifetest GUI",
    )
    parser.add_argument(
        "config", nargs="?", type=Path, default=DEFAULT_CONFIG,
        help="configuration JSON file (default: laser_config.json)",
    )
    parser.add_argument(
        "--open", action="store_true", dest="open_laser",
        help="open a laser details page at startup (requires --laser and --shelf)",
    )
    parser.add_argument(
        "--laser", type=int, help="laser position on its shelf (1–8)",
    )
    parser.add_argument(
        "--shelf", type=int, help="shelf number (1–3)",
    )
    args = parser.parse_args()
    if args.open_laser and (args.laser is None or args.shelf is None):
        parser.error("--open requires both --laser and --shelf")
    if not args.open_laser and (args.laser is not None or args.shelf is not None):
        parser.error("--laser and --shelf require --open")
    if args.open_laser and not (1 <= args.laser <= 8 and 1 <= args.shelf <= 3):
        parser.error("--laser must be 1–8 and --shelf must be 1–3")

    config_path = args.config.resolve()
    app = RackOverview(config_path)
    if args.open_laser:
        app.after_idle(lambda: app.open_laser_shortcut(args.shelf, args.laser))
    app.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
