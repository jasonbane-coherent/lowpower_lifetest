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


class RackOverview(tk.Tk):
    def __init__(self, config_path: Path) -> None:
        super().__init__()
        self.config_path = config_path
        self.monitor: ArduinoMonitor | None = None
        self.labmax_monitor: LabMaxMonitor | None = None
        self.scope_monitor: PicoScopeMonitor | None = None
        self.zaber_controller: ZaberMoveController | None = None
        self.data_store: LifetestDataStore | None = None
        self.config_data: dict = {}
        self.laser_widgets: dict[tuple[int, int], dict[str, tk.Widget]] = {}
        self.labmax_widgets: dict[int, tuple[tk.Canvas, tk.Label]] = {}
        self.scope_widgets: dict[int, tuple[tk.Canvas, tk.Label]] = {}
        self.scope_shelves: dict[int, dict] = {}
        self.shelf_pages: dict[int, dict] = {}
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
        window.title(f"{laser_name} | Details")
        window.configure(bg=COLORS["background"])
        window.geometry("900x720")
        body = tk.Frame(window, bg=COLORS["background"], padx=20, pady=16)
        body.pack(fill="both", expand=True)
        tk.Label(
            body, text=f"SHELF {shelf}  /  POSITION {position:02d}",
            bg=COLORS["background"], fg=COLORS["muted"],
            font=("Segoe UI", 10, "bold"),
        ).pack(anchor="w")
        tk.Label(
            body, text=label_value(laser, "name", f"Laser {position}"),
            bg=COLORS["background"], fg=COLORS["text"],
            font=("Segoe UI", 20, "bold"),
        ).pack(anchor="w", pady=(2, 12))
        live = self._laser_live_text(laser, shelf)
        tk.Label(
            body, text=live, bg=COLORS["tile"], fg=COLORS["text"],
            font=("Segoe UI", 11, "bold"), anchor="w", padx=10, pady=8,
        ).pack(fill="x", pady=(0, 12))
        fields = tk.Frame(body, bg=COLORS["panel"], padx=12, pady=10)
        fields.pack(fill="both", expand=True)
        for key, value in laser.items():
            display_value = json.dumps(value, ensure_ascii=False) if isinstance(value, (dict, list)) else str(value)
            row = tk.Frame(fields, bg=COLORS["panel"])
            row.pack(fill="x", pady=2)
            tk.Label(
                row, text=f"{key.replace('_', ' ').title()}: ", width=26,
                bg=COLORS["panel"], fg=COLORS["muted"],
                font=("Segoe UI", 10, "bold"), anchor="w",
            ).pack(side="left", anchor="n")
            tk.Label(
                row, text=display_value, bg=COLORS["panel"], fg=COLORS["text"],
                font=("Segoe UI", 10), anchor="w", justify="left", wraplength=550,
            ).pack(side="left", fill="x", expand=True)
        controls = tk.Frame(body, bg=COLORS["background"])
        controls.pack(fill="x", pady=(12, 0))
        tk.Button(
            controls, text="Move rail to this laser",
            command=lambda s=shelf, p=position, l=laser: self.move_to_laser(s, p, l),
            bg=COLORS["blue"], fg="#07111d", relief="flat", padx=12, pady=7,
        ).pack(side="left")
        tk.Button(
            controls, text="Close", command=window.destroy,
            bg=COLORS["tile"], fg=COLORS["text"], relief="flat", padx=12, pady=7,
        ).pack(side="right")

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
        threading.Thread(
            target=self._wait_for_disconnects,
            name="Device-shutdown",
            daemon=True,
        ).start()
        self.after(50, self._finish_close_when_disconnected)

    def _wait_for_disconnects(self) -> None:
        if self.zaber_controller:
            self.zaber_controller.stop()
        for monitor in (self.monitor, self.labmax_monitor, self.scope_monitor, self.zaber_controller):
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
    config_path = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else DEFAULT_CONFIG
    app = RackOverview(config_path)
    app.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
