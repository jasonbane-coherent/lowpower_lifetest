"""Compact rack overview draft for the Trident laser lifetest system."""

from __future__ import annotations

import json
import sys
import ctypes
from ctypes import wintypes
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import messagebox

from src.arduino_monitor import ArduinoMonitor
from src.data_store import LifetestDataStore
from src.labmax_monitor import LabMaxMonitor
from src.picoscope_monitor import PicoScopeMonitor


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
}
UI_REFRESH_MS = 500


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


class RackOverview(tk.Tk):
    def __init__(self, config_path: Path) -> None:
        super().__init__()
        self.config_path = config_path
        self.monitor: ArduinoMonitor | None = None
        self.labmax_monitor: LabMaxMonitor | None = None
        self.scope_monitor: PicoScopeMonitor | None = None
        self.data_store: LifetestDataStore | None = None
        self.laser_widgets: dict[tuple[int, int], dict[str, tk.Widget]] = {}
        self.labmax_widgets: dict[int, tuple[tk.Canvas, tk.Label]] = {}
        self.scope_widgets: dict[int, tuple[tk.Canvas, tk.Label]] = {}
        self.scope_shelves: dict[int, dict] = {}
        self._closing = False
        self._shutdown_complete = False
        self._refresh_started = False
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
                tk.Label(
                    card, text=subtitle, bg=COLORS["tile"], fg=COLORS["muted"],
                    font=("Segoe UI", 9),
                ).pack(anchor="w", padx=(15, 0), pady=(2, 0))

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

        if self.monitor:
            self.monitor.stop()
        if self.labmax_monitor:
            self.labmax_monitor.stop()
        if self.scope_monitor:
            self.scope_monitor.stop()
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
        window = tk.Toplevel(self)
        window.title(f"Shelf {shelf} | Laser detail")
        window.configure(bg=COLORS["background"])
        window.geometry("900x420")
        tk.Label(
            window, text=f"SHELF {shelf}  /  LASER DETAIL", bg=COLORS["background"],
            fg=COLORS["text"], font=("Segoe UI", 16, "bold"),
        ).pack(anchor="w", padx=18, pady=(16, 6))
        tk.Label(
            window, text="Detailed controls and trends will be added here.",
            bg=COLORS["background"], fg=COLORS["muted"], font=("Segoe UI", 10),
        ).pack(anchor="w", padx=18)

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
        threading.Thread(
            target=self._wait_for_disconnects,
            name="Device-shutdown",
            daemon=True,
        ).start()
        self.after(50, self._finish_close_when_disconnected)

    def _wait_for_disconnects(self) -> None:
        for monitor in (self.monitor, self.labmax_monitor, self.scope_monitor):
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


def main() -> int:
    config_path = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else DEFAULT_CONFIG
    app = RackOverview(config_path)
    app.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
