"""Trident laser life-test GUI prototype.

Run with: python lifetest_gui.py

The application stores one CSV file per laser in ./data.  The Uno R4 and
instrument adapters are intentionally isolated behind small methods so the
real Wi-Fi/protocol implementation can be added without changing the UI.
"""

from __future__ import annotations

import csv
import importlib.util
import json
import random
import re
import subprocess
import threading
import time
import tempfile
import tkinter as tk
import urllib.error
import urllib.request
from urllib.parse import urljoin
from xml.sax.saxutils import escape as xml_escape
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from tkinter import messagebox, ttk
from Tools.picoscope_liveview import PicoScopeLiveView, ScopeWaveform


LABMAX_READER = Path(__file__).with_name("LabMax_TO-READ.py")


def load_labmax_reader():
    """Load the supplied LabMax reader module (its filename contains a hyphen)."""
    spec = importlib.util.spec_from_file_location("labmax_to_read", LABMAX_READER)
    if spec is None or spec.loader is None:
        raise ImportError(f"Could not load {LABMAX_READER.name}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


DATA_DIR = Path(__file__).with_name("data")
CONFIG_FILE = Path(__file__).with_name("laser_config.json")
CSV_FIELDS = ["timestamp", "power_mw", "fall_time_ns", "temperature_c", "cycle"]


@dataclass
class LaserRecord:
    timestamp: str
    power_mw: float | None
    fall_time_ns: float | None
    temperature_c: float
    cycle: int
    runtime_hours: float | None = None


@dataclass
class LaserConfig:
    name: str
    rack: str = ""
    shelf: str = ""
    position: str = ""
    laser_serial_number: str = ""
    configuration_name: str = ""
    total_operating_hours: float = 0.0
    nominal_wavelength_nm: float = 0.0
    uno_wifi_name: str = ""
    uno_wifi_password: str = ""
    uno_ip_address: str = "192.168.4.1"
    uno_http_port: int = 80
    power_max_com_channel: str = "COM10"
    extra: dict = None

    @property
    def fall_time_high_percent(self) -> float:
        return float((self.extra or {}).get("fall_time_high_percent", 80))

    @property
    def fall_time_low_percent(self) -> float:
        return float((self.extra or {}).get("fall_time_low_percent", 20))


class ConfigurationStore:
    """Loads editable laser/Uno settings from a JSON configuration file."""

    def __init__(self, path: Path = CONFIG_FILE) -> None:
        self.path = path

    def read(self) -> list[LaserConfig]:
        with self.path.open("r", encoding="utf-8") as handle:
            payload = json.load(handle)
        result = []
        for item in payload.get("lasers", []):
            known = {"name", "rack", "shelf", "position", "laser_serial_number", "configuration_name", "total_operating_hours",
                     "nominal_wavelength_nm", "uno_wifi_name", "uno_wifi_password", "uno_ip_address",
                     "uno_http_port", "power_max_com_channel"}
            result.append(LaserConfig(
                name=item["name"],
                rack=str(item.get("rack", "")),
                shelf=str(item.get("shelf", "")),
                position=str(item.get("position", "")),
                laser_serial_number=item.get("laser_serial_number", ""),
                configuration_name=item.get("configuration_name", ""),
                total_operating_hours=float(item.get("total_operating_hours", 0)),
                nominal_wavelength_nm=float(item.get("nominal_wavelength_nm", 0)),
                uno_wifi_name=item.get("uno_wifi_name", ""),
                uno_wifi_password=item.get("uno_wifi_password", ""),
                uno_ip_address=item.get("uno_ip_address", "192.168.4.1"),
                uno_http_port=int(item.get("uno_http_port", 80)),
                power_max_com_channel=str(item.get("power_max_com_channel", "COM10")),
                extra={key: value for key, value in item.items() if key not in known},
            ))
        return result


class LaserDataStore:
    """CSV persistence: one append-only history file per laser."""

    def __init__(self, directory: Path = DATA_DIR) -> None:
        self.directory = directory
        self.directory.mkdir(parents=True, exist_ok=True)

    def path_for(self, laser: str) -> Path:
        safe_name = "".join(c if c.isalnum() or c in "-_" else "_" for c in laser)
        return self.directory / f"{safe_name}.csv"

    def read(self, laser: str, serial_number: str = "") -> list[LaserRecord]:
        serial_path = self.path_for(serial_number) if serial_number else self.path_for(laser)
        path = serial_path if serial_path.exists() else self.path_for(laser)
        if not path.exists():
            return []
        with path.open("r", newline="", encoding="utf-8") as handle:
            reader = csv.DictReader(handle)
            if reader.fieldnames and {"Time", "Type", "Value", "Unit"}.issubset(reader.fieldnames):
                records = []
                for row in reader:
                    kind = row["Type"].strip().lower()
                    value = self._convert_value(float(row["Value"]), row["Unit"], kind)
                    records.append(LaserRecord(row["Time"], value if kind == "power" else None,
                                               value if kind == "falltime" else None, 0.0,
                                               int(value) if kind == "cyclecount" else 0,
                                               value if kind == "runtime" else None))
                return records
            return [LaserRecord(row["timestamp"], float(row["power_mw"]), float(row["fall_time_ns"]),
                                float(row["temperature_c"]), int(row["cycle"])) for row in reader]

    @staticmethod
    def _convert_value(value: float, unit: str, kind: str) -> float:
        unit = unit.strip().lower()
        if kind == "power":
            return value * {"w": 1000, "mw": 1, "uw": 0.001, "µw": 0.001}.get(unit, 1)
        if kind == "falltime":
            return value * {"s": 1e9, "ms": 1e6, "us": 1e3, "µs": 1e3, "ns": 1, "ps": 0.001}.get(unit, 1)
        if kind == "runtime":
            return value * {"s": 1 / 3600, "min": 1 / 60, "h": 1, "hr": 1, "hours": 1}.get(unit, 1)
        return value

    def append(self, laser: str, record: LaserRecord) -> None:
        path = self.path_for(laser)
        needs_header = not path.exists() or path.stat().st_size == 0
        with path.open("a", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=CSV_FIELDS)
            if needs_header:
                writer.writeheader()
            writer.writerow({"timestamp": record.timestamp, "power_mw": f"{record.power_mw:.3f}",
                             "fall_time_ns": f"{record.fall_time_ns:.3f}",
                             "temperature_c": f"{record.temperature_c:.2f}",
                             "cycle": record.cycle})


class TrendCanvas(tk.Canvas):
    def plot(self, records: list[LaserRecord], field: str, color: str, title: str, unit: str) -> None:
        self.delete("all")
        width, height = max(self.winfo_width(), 300), max(self.winfo_height(), 170)
        self.create_text(18, 16, anchor="w", text=title, fill="#dbeafe", font=("Segoe UI", 12, "bold"))
        if not records:
            self.create_text(width / 2, height / 2, text="No saved readings yet", fill="#94a3b8", font=("Segoe UI", 11))
            return
        values = [getattr(row, field) for row in records if getattr(row, field) is not None][-100:]
        low, high = min(values), max(values)
        if high == low:
            low, high = low - 1, high + 1
        left, right, top, bottom = 48, width - 18, 46, height - 30
        self.create_line(left, top, left, bottom, fill="#475569")
        self.create_line(left, bottom, right, bottom, fill="#475569")
        self.create_text(8, top, anchor="w", text=f"{high:.1f} {unit}", fill="#94a3b8", font=("Segoe UI", 8))
        self.create_text(8, bottom, anchor="w", text=f"{low:.1f} {unit}", fill="#94a3b8", font=("Segoe UI", 8))
        points = []
        for i, value in enumerate(values):
            x = left if len(values) == 1 else left + i * (right - left) / (len(values) - 1)
            y = bottom - (value - low) / (high - low) * (bottom - top)
            points.extend((x, y))
        if len(points) >= 4:
            self.create_line(*points, fill=color, width=2, smooth=True)
        for i in range(0, len(points), 2):
            self.create_oval(points[i]-2, points[i+1]-2, points[i]+2, points[i+1]+2, fill=color, outline="")

    def plot_scope_placeholder(self, title: str = "Live scope · PicoScope 3205D") -> None:
        """Draw a scope placeholder until the PicoScope acquisition API is connected."""
        self.delete("all")
        width, height = max(self.winfo_width(), 300), max(self.winfo_height(), 170)
        self.create_text(18, 16, anchor="w", text=title, fill="#dbeafe", font=("Segoe UI", 12, "bold"))
        left, right, top, bottom = 42, width - 18, 46, height - 28
        for fraction in (0.25, 0.5, 0.75):
            x = left + (right - left) * fraction
            self.create_line(x, top, x, bottom, fill="#1e3a56")
        self.create_line(left, (top + bottom) / 2, right, (top + bottom) / 2, fill="#1e3a56")
        self.create_line(left, top, left, bottom, fill="#475569")
        self.create_line(left, bottom, right, bottom, fill="#475569")
        self.create_text(width / 2, height / 2, text="PicoScope connection template\nAwaiting acquisition integration", fill="#94a3b8", font=("Segoe UI", 11), justify="center")

    def plot_scope_waveform(self, waveform: ScopeWaveform, title: str = "Live scope · PicoScope 3205D") -> None:
        self.delete("all")
        width, height = max(self.winfo_width(), 300), max(self.winfo_height(), 170)
        self.create_text(18, 16, anchor="w", text=title, fill="#dbeafe", font=("Segoe UI", 12, "bold"))
        if not waveform.voltage_v: return
        left, right, top, bottom = 42, width - 18, 46, height - 28
        all_values = list(waveform.voltage_v)
        if waveform.average_voltage_v:
            all_values.extend(waveform.average_voltage_v)
        low, high = min(all_values), max(all_values)
        if high == low: high, low = low + 1, low - 1
        self.create_line(left, (top + bottom) / 2, right, (top + bottom) / 2, fill="#1e3a56")
        points = []
        for i, value in enumerate(waveform.voltage_v):
            x = left + i * (right - left) / max(1, len(waveform.voltage_v) - 1)
            y = bottom - (value - low) / (high - low) * (bottom - top)
            points.extend((x, y))
        if len(points) >= 4: self.create_line(*points, fill="#64748b", width=1)
        if waveform.average_voltage_v:
            average_points = []
            for i, value in enumerate(waveform.average_voltage_v):
                x = left + i * (right - left) / max(1, len(waveform.average_voltage_v) - 1)
                y = bottom - (value - low) / (high - low) * (bottom - top)
                average_points.extend((x, y))
            if len(average_points) >= 4:
                self.create_line(*average_points, fill="#38bdf8", width=2)
        self.create_text(right, top, anchor="ne", text=f"{high:.2f} V", fill="#94a3b8", font=("Segoe UI", 8))
        self.create_text(right, bottom, anchor="se", text=f"{low:.2f} V", fill="#94a3b8", font=("Segoe UI", 8))
        self.create_line(left, bottom, right, bottom, fill="#475569")
        if waveform.time_s:
            start_ms = waveform.time_s[0] * 1000
            end_ms = waveform.time_s[-1] * 1000
            mid_ms = (start_ms + end_ms) / 2
            for fraction, label in ((0.0, start_ms), (0.5, mid_ms), (1.0, end_ms)):
                x = left + fraction * (right - left)
                self.create_line(x, bottom, x, bottom + 5, fill="#64748b")
                self.create_text(x, bottom + 8, anchor="n", text=f"{label:.1f} ms", fill="#94a3b8", font=("Segoe UI", 8))
            self.create_text((left + right) / 2, height - 2, anchor="s", text="Time", fill="#cbd5e1", font=("Segoe UI", 8))


class LifeTestApp(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title("Trident · Lowpower Lifetest GUI")
        self.geometry("1250x760")
        self.minsize(1000, 650)
        self.configure(bg="#0b1726")
        self.store = LaserDataStore()
        self.config_store = ConfigurationStore()
        try:
            self.laser_configs = self.config_store.read()
        except (FileNotFoundError, json.JSONDecodeError, KeyError, ValueError) as error:
            messagebox.showerror("Configuration error", f"Could not load {CONFIG_FILE.name}:\n{error}")
            self.laser_configs = []
        if not self.laser_configs:
            self.laser_configs = [LaserConfig(name="Laser 1")]
        self.config_by_name = {item.name: item for item in self.laser_configs}
        self.lasers = list(self.config_by_name)
        self.uno_connected = set()
        self.pmax = None
        self.pmax_reader_module = None
        self.pmax_connected = False
        self._pmax_stop = threading.Event()
        self._pmax_thread = None
        self.selected = tk.StringVar(value=self.lasers[0])
        self.connection = tk.StringVar(value="Not connected")
        self.status = tk.StringVar(value="READY")
        self._configure_styles()
        self._build_ui()
        self.scope_live = PicoScopeLiveView(self._on_scope_waveform, self._on_scope_error)
        self._pending_scope_waveform = None
        self._scope_update_scheduled = False
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self._select_laser(self.lasers[0])
        self.bind("<Configure>", lambda _event: self._refresh_charts())

    def _configure_styles(self) -> None:
        style = ttk.Style(self)
        style.theme_use("clam")
        style.configure("TButton", background="#1f3b58", foreground="#e2e8f0", padding=10, borderwidth=0)
        style.map("TButton", background=[("active", "#2d577e")])
        style.configure("Selected.TButton", background="#f97316", foreground="white")
        style.configure("Connected.TButton", background="#166534", foreground="#dcfce7", font=("Segoe UI", 10, "bold"))
        style.configure("ConnectedSelected.TButton", background="#15803d", foreground="white", font=("Segoe UI", 10, "bold"))
        style.configure("TLabel", background="#10243a", foreground="#cbd5e1")

    def _build_ui(self) -> None:
        header = tk.Frame(self, bg="#102f4b", height=48)
        header.pack(fill="x")
        tk.Label(header, text="TRIDENT", bg="#102f4b", fg="#f8fafc", font=("Segoe UI", 17, "bold")).pack(side="left", padx=24, pady=8)
        tk.Label(header, text="LOWPOWER LIFE TEST", bg="#102f4b", fg="#7dd3fc", font=("Segoe UI", 9, "bold")).pack(side="left", pady=11)
        tk.Label(header, textvariable=self.status, bg="#102f4b", fg="#86efac", font=("Segoe UI", 10, "bold")).pack(side="right", padx=24)

        body = tk.Frame(self, bg="#0b1726")
        body.pack(fill="both", expand=True, padx=18, pady=18)
        nav = tk.Frame(body, bg="#10243a", width=180)
        nav.pack(side="left", fill="y", padx=(0, 18))
        tk.Label(nav, text="LASERS", bg="#10243a", fg="#94a3b8", font=("Segoe UI", 9, "bold")).pack(anchor="w", padx=16, pady=(18, 10))
        self.laser_buttons = {}
        for laser in self.lasers:
            button = ttk.Button(nav, text=laser, command=lambda item=laser: self._select_laser(item))
            button.pack(fill="x", padx=12, pady=5)
            self.laser_buttons[laser] = button
        tk.Frame(nav, bg="#1e3a56", height=1).pack(fill="x", padx=12, pady=18)
        ttk.Button(nav, text="Refresh CSV", command=lambda: self._select_laser(self.selected.get())).pack(fill="x", padx=12)

        content = tk.Frame(body, bg="#0b1726")
        content.pack(side="left", fill="both", expand=True)
        self.title_label = tk.Label(content, text="", bg="#0b1726", fg="#f8fafc", font=("Segoe UI", 19, "bold"), anchor="w")
        self.title_label.pack(fill="x", pady=(0, 14))
        upper = tk.Frame(content, bg="#0b1726")
        upper.pack(fill="x", expand=False, pady=(0, 10))
        upper.configure(height=250)
        upper.pack_propagate(False)
        upper.grid_rowconfigure(0, weight=1)
        upper.grid_columnconfigure(0, weight=1, minsize=220)
        upper.grid_columnconfigure(1, weight=4)

        trend_area = tk.Frame(upper, bg="#0b1726")
        trend_area.grid(row=0, column=1, sticky="nsew", padx=(14, 0))
        trend_area.grid_rowconfigure(0, weight=1)
        trend_area.grid_rowconfigure(1, weight=1)
        trend_area.grid_columnconfigure(0, weight=1)
        self.power_chart = TrendCanvas(trend_area, bg="#10243a", highlightthickness=0)
        self.power_chart.grid(row=0, column=0, sticky="nsew", pady=(0, 8))
        self.fall_chart = TrendCanvas(trend_area, bg="#10243a", highlightthickness=0)
        self.fall_chart.grid(row=1, column=0, sticky="nsew")

        self.info = tk.LabelFrame(upper, text="  LIFE TEST STATUS  ", bg="#10243a", fg="#7dd3fc", font=("Segoe UI", 10, "bold"), padx=16, pady=12)
        self.info.grid(row=0, column=0, sticky="nsew")
        self.info_labels = {}
        for key in ("Connection", "Uno status", "Power", "Serial number", "Configuration", "Wavelength", "Operating hours", "Cycles", "Start date", "Last reading"):
            row = tk.Frame(self.info, bg="#10243a")
            row.pack(fill="x", pady=4)
            tk.Label(row, text=key, width=16, anchor="w", bg="#10243a", fg="#94a3b8").pack(side="left")
            value = tk.Label(row, text="—", width=18, anchor="w", bg="#10243a", fg="#f8fafc", font=("Segoe UI", 10, "bold"))
            value.pack(side="left")
            self.info_labels[key] = value
        self.uno_button = ttk.Button(self.info, text="Connect to Uno R4", command=self._toggle_uno)
        self.uno_button.pack(fill="x", pady=(12, 0))
        self.pmax_button = ttk.Button(self.info, text="Connect PMax", command=self._toggle_pmax)
        self.pmax_button.pack(fill="x", pady=(6, 0))

        scope_area = tk.Frame(content, bg="#0b1726")
        scope_area.pack(fill="both", expand=True)
        scope_controls = tk.Frame(scope_area, bg="#10243a")
        scope_controls.pack(fill="x")
        self.scope_button = ttk.Button(scope_controls, text="Connect PicoScope", command=self._toggle_scope)
        self.scope_button.pack(side="left", padx=8, pady=6)
        tk.Label(scope_controls, text="Average:", bg="#10243a", fg="#cbd5e1").pack(side="left", padx=(18, 4))
        self.scope_average_var = tk.StringVar(value="10")
        self.scope_average_entry = ttk.Entry(scope_controls, width=5, textvariable=self.scope_average_var)
        self.scope_average_entry.pack(side="left", padx=4, pady=6)
        ttk.Button(scope_controls, text="Apply", command=self._apply_scope_average).pack(side="left", padx=4, pady=6)
        self.scope_readout = tk.Label(scope_controls, text="Fall time: —", bg="#10243a", fg="#cbd5e1")
        self.scope_readout.pack(side="left", padx=16)
        self.scope_chart = TrendCanvas(scope_area, bg="#10243a", highlightthickness=0)
        self.scope_chart.pack(fill="both", expand=True)

    def _select_laser(self, laser: str) -> None:
        self.selected.set(laser)
        self.title_label.configure(text=f"{laser}  /  Overview")
        for name, button in self.laser_buttons.items():
            if name == laser and name in self.uno_connected:
                style = "ConnectedSelected.TButton"
            elif name == laser:
                style = "Selected.TButton"
            elif name in self.uno_connected:
                style = "Connected.TButton"
            else:
                style = "TButton"
            button.configure(style=style)
        self._update_uno_button()
        self._refresh_charts()

    def _update_uno_button(self) -> None:
        if hasattr(self, "uno_button"):
            connected = self.selected.get() in self.uno_connected
            self.uno_button.configure(text="Disconnect Uno R4" if connected else "Connect to Uno R4")

    def _refresh_charts(self) -> None:
        if not hasattr(self, "power_chart"):
            return
        config = self.config_by_name[self.selected.get()]
        records = self.store.read(self.selected.get(), config.laser_serial_number)
        self.power_chart.plot(records, "power_mw", "#38bdf8", "Power trend", "mW")
        self.fall_chart.plot(records, "fall_time_ns", "#fbbf24", "Fall time trend", "ns")
        self.scope_chart.plot_scope_placeholder()
        last = records[-1] if records else None
        self.info_labels["Connection"].configure(text=self.connection.get())
        if not self.pmax_connected:
            self.info_labels["Power"].configure(text="—")
        self.info_labels["Serial number"].configure(text=config.laser_serial_number or "—")
        self.info_labels["Configuration"].configure(text=config.configuration_name or "—")
        self.info_labels["Wavelength"].configure(text=f"{config.nominal_wavelength_nm:g} nm" if config.nominal_wavelength_nm else "—")
        cycle_records = [row for row in records if row.cycle]
        runtime_records = [row for row in records if row.runtime_hours is not None]
        self.info_labels["Cycles"].configure(text=str(cycle_records[-1].cycle if cycle_records else 0))
        self.info_labels["Last reading"].configure(text=last.timestamp[:19].replace("T", " ") if last else "—")
        runtime = runtime_records[-1].runtime_hours if runtime_records else config.total_operating_hours
        self.info_labels["Operating hours"].configure(text=f"{runtime:.1f}")
        self.info_labels["Start date"].configure(text=records[0].timestamp[:10] if records else "—")

    def _connect_scope(self) -> None:
        try:
            self.connection.set(self.scope_live.connect())
            self.status.set("SCOPE CONNECTED")
            self.scope_button.configure(text="Disconnect PicoScope")
        except Exception as error:
            self.connection.set("Scope connection failed")
            self.status.set("SCOPE OFFLINE")
            messagebox.showwarning("PicoScope connection", str(error))
        self._refresh_charts()

    def _disconnect_scope(self) -> None:
        self.scope_live.disconnect()
        self.connection.set("Not connected")
        self.status.set("READY")
        self.scope_button.configure(text="Connect PicoScope")
        self._refresh_charts()

    def _toggle_scope(self) -> None:
        if self.scope_live.connected:
            self._disconnect_scope()
        else:
            self._connect_scope()

    def _apply_scope_average(self) -> None:
        try:
            count = max(1, min(1000, int(self.scope_average_var.get())))
            self.scope_average_var.set(str(count))
            self.scope_live.average_count = count
            self.scope_live.average_window.clear()
        except ValueError:
            messagebox.showwarning("Scope averaging", "Enter a whole number of waveforms to average.")

    def _on_scope_waveform(self, waveform: ScopeWaveform) -> None:
        self._pending_scope_waveform = waveform
        if not self._scope_update_scheduled:
            self._scope_update_scheduled = True
            self.after(50, self._apply_scope_waveform)

    def _apply_scope_waveform(self) -> None:
        waveform = self._pending_scope_waveform
        self._pending_scope_waveform = None
        self._scope_update_scheduled = False
        if waveform is None:
            return
        self.scope_chart.plot_scope_waveform(waveform)
        self.scope_readout.configure(text="Fall time: " + (f"{waveform.fall_time_s * 1e9:.2f} ns" if waveform.fall_time_s is not None else "—"))

    def _on_scope_error(self, error: str) -> None:
        self.after(0, lambda: messagebox.showwarning("PicoScope disconnected", error))
        self.after(0, self._disconnect_scope)

    def _on_close(self) -> None:
        self._disconnect_pmax()
        self.scope_live.disconnect()
        self.destroy()

    def _toggle_pmax(self) -> None:
        if self.pmax_connected:
            self._disconnect_pmax()
        else:
            self._connect_pmax()

    def _connect_pmax(self) -> None:
        try:
            config = self.config_by_name[self.selected.get()]
            reader = load_labmax_reader()
            self.pmax_reader_module = reader
            self.pmax = reader.LabMax(port=config.power_max_com_channel)
            identification = self.pmax.identify()
            self.pmax.start_measurement_stream()
            self.pmax_connected = True
            self._pmax_stop.clear()
            self.pmax_button.configure(text="Disconnect PMax")
            self.status.set("PMAX CONNECTED")
            self.info_labels["Power"].configure(text=f"Connected · {identification or 'LabMax-TO'}")
            self._pmax_thread = threading.Thread(target=self._pmax_loop, daemon=True)
            self._pmax_thread.start()
        except Exception as error:
            if self.pmax is not None:
                self.pmax.close()
            self.pmax = None
            self.pmax_connected = False
            self.pmax_button.configure(text="Connect PMax")
            self.status.set("PMAX OFFLINE")
            messagebox.showwarning("PMax connection", f"Could not connect to LabMax-TO.\n\n{error}")

    def _pmax_loop(self) -> None:
        reader = self.pmax
        while reader is not None and not self._pmax_stop.wait(0.05):
            try:
                record = reader.read_power(wait_seconds=0.95)
                value = self.pmax_reader_module.power_value(record) if record else None
                if value is not None:
                    unit_match = re.search(r"(?:^|[,;\s])(?:PRI=)?[-+]?\d+(?:\.\d*)?\s*([munµ]?W)\b", record, re.IGNORECASE)
                    unit = unit_match.group(1) if unit_match else "W"
                    self.after(0, self._update_pmax_power, value, unit)
            except Exception as error:
                self.after(0, self._pmax_failed, str(error))
                return

    def _update_pmax_power(self, value: float, unit: str) -> None:
        if self.pmax_connected:
            self.info_labels["Power"].configure(text=f"{value:g} {unit}")
            self.info_labels["Last reading"].configure(text=datetime.now().strftime("%Y-%m-%d %H:%M:%S"))

    def _pmax_failed(self, error: str) -> None:
        if self.pmax_connected:
            messagebox.showwarning("PMax disconnected", error)
            self._disconnect_pmax()

    def _disconnect_pmax(self) -> None:
        self._pmax_stop.set()
        if self.pmax is not None:
            self.pmax.close()
        self.pmax = None
        self.pmax_reader_module = None
        self.pmax_connected = False
        if hasattr(self, "pmax_button"):
            self.pmax_button.configure(text="Connect PMax")
        if hasattr(self, "status") and self.status.get() == "PMAX CONNECTED":
            self.status.set("READY")
        if hasattr(self, "info_labels") and "Power" in self.info_labels:
            self.info_labels["Power"].configure(text="—")

    def _toggle_uno(self) -> None:
        if self.selected.get() in self.uno_connected:
            self._disconnect_uno()
        else:
            self._connect_uno()

    def _disconnect_uno(self) -> None:
        laser = self.selected.get()
        self.uno_connected.discard(laser)
        self.connection.set("Not connected")
        self.status.set("READY")
        self.info_labels["Uno status"].configure(text="Disconnected")
        self._select_laser(laser)

    @staticmethod
    def _switch_wifi(config: LaserConfig) -> None:
        """Connect Windows to the selected Uno's Wi-Fi network."""
        ssid = config.uno_wifi_name.strip()
        if not ssid:
            raise RuntimeError("No uno_wifi_name is configured for this laser.")

        connect = subprocess.run(
            ["netsh", "wlan", "connect", f"name={ssid}", "interface=Wi-Fi"],
            capture_output=True, text=True, timeout=10,
        )
        if connect.returncode != 0 and config.uno_wifi_password:
            profile = f'''<?xml version="1.0"?>
<WLANProfile xmlns="http://www.microsoft.com/networking/WLAN/profile/v1">
  <name>{xml_escape(ssid)}</name>
  <SSIDConfig><SSID><name>{xml_escape(ssid)}</name></SSID></SSIDConfig>
  <connectionType>ESS</connectionType><connectionMode>auto</connectionMode>
  <MSM><security><authEncryption><authentication>WPA2PSK</authentication>
    <encryption>AES</encryption><useOneX>false</useOneX></authEncryption>
    <sharedKey><keyType>passPhrase</keyType><protected>false</protected>
      <keyMaterial>{xml_escape(config.uno_wifi_password)}</keyMaterial></sharedKey>
  </security></MSM>
</WLANProfile>'''
            with tempfile.NamedTemporaryFile("w", suffix=".xml", delete=False, encoding="utf-8") as handle:
                profile_path = handle.name
                handle.write(profile)
            try:
                added = subprocess.run(["netsh", "wlan", "add", "profile", f"filename={profile_path}"],
                                       capture_output=True, text=True, timeout=10)
                if added.returncode != 0:
                    raise RuntimeError(added.stderr.strip() or added.stdout.strip() or "Could not add Wi-Fi profile")
                connect = subprocess.run(
                    ["netsh", "wlan", "connect", f"name={ssid}", "interface=Wi-Fi"],
                    capture_output=True, text=True, timeout=10,
                )
            finally:
                Path(profile_path).unlink(missing_ok=True)
        if connect.returncode != 0:
            raise RuntimeError(connect.stderr.strip() or connect.stdout.strip() or f"Could not connect to {ssid}")

        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            state = subprocess.run(["netsh", "wlan", "show", "interfaces"], capture_output=True, text=True, timeout=5)
            if any(re.match(r"^\s*SSID\s*:\s*" + re.escape(ssid) + r"\s*$", line, re.IGNORECASE)
                   for line in state.stdout.splitlines()):
                return
            time.sleep(0.5)
        raise TimeoutError(f"Timed out waiting for Wi-Fi network {ssid}")

    def _connect_uno(self) -> None:
        # This workstation uses one Wi-Fi connection at a time. Clear any
        # previous logical connection before attempting the new one.
        self.uno_connected.clear()
        self._select_laser(self.selected.get())
        config = self.config_by_name[self.selected.get()]
        base_url = f"http://{config.uno_ip_address}:{config.uno_http_port}/"
        try:
            self.info_labels["Uno status"].configure(text=f"Switching to {config.uno_wifi_name}…")
            self._switch_wifi(config)
            with urllib.request.urlopen(urljoin(base_url, "status"), timeout=2) as response:
                uno_status = json.loads(response.read().decode("utf-8"))
            self.connection.set(f"Connected · {config.uno_ip_address}")
            self.status.set("UNO CONNECTED")
            self.uno_connected.add(self.selected.get())
            wifi_name = config.uno_wifi_name or "configured network"
            waveform = (f"Pin D{uno_status.get('pin', '?')} · "
                        f"{uno_status.get('frequency_hz', '?')} Hz · "
                        f"{uno_status.get('duty_percent', '?')}% duty · "
                        f"{'Enabled' if uno_status.get('enabled', False) else 'Stopped'}")
            self.info_labels["Uno status"].configure(text=waveform)
        except (urllib.error.URLError, TimeoutError, RuntimeError, json.JSONDecodeError, OSError) as error:
            self.uno_connected.discard(self.selected.get())
            self.connection.set("Connection failed")
            self.status.set("UNO OFFLINE")
            self.info_labels["Uno status"].configure(text="Unavailable")
            messagebox.showwarning("Uno R4 connection", f"Could not connect to the Uno R4.\n\n{error}")
        self._update_uno_button()
        self._select_laser(self.selected.get())
        self._refresh_charts()

    def add_demo_reading(self) -> None:
        records = self.store.read(self.selected.get())
        previous = records[-1] if records else None
        cycle = previous.cycle + 1 if previous else 1
        self.store.append(self.selected.get(), LaserRecord(datetime.now(timezone.utc).isoformat(), random.uniform(95, 105), random.uniform(8, 14), random.uniform(24, 31), cycle))
        self._refresh_charts()


if __name__ == "__main__":
    app = LifeTestApp()
    app.mainloop()
