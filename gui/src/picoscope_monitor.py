"""Nonblocking PicoSDK device discovery for the rack overview."""

from __future__ import annotations

import ctypes
import importlib
import logging
import os
import re
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path

SDK_LIB = Path(os.environ.get(
    "PICOSCOPE_SDK_LIB", r"C:\Program Files\Pico Technology\SDK\lib"
))
POLL_INTERVAL_S = 3.0
SERIAL_BUFFER_SIZE = 4096
LOGGER = logging.getLogger("lifetest.picoscope")
DRIVER_NAME = re.compile(r"^ps[0-9]{4}[a-z]?$", re.IGNORECASE)
ACTIVE_SCOPE_IDS: set[str] = set()
ACTIVE_SCOPE_LOCK = threading.RLock()


@dataclass
class ScopeSnapshot:
    scope_id: str
    driver: str
    serial_number: str = ""
    online: bool = False
    message: str = "Starting SDK check"
    detected_serials: tuple[str, ...] = ()
    checked_at: float | None = None

    def public(self) -> dict:
        result = asdict(self)
        result["detected_serials"] = list(self.detected_serials)
        result["age_s"] = (
            None if self.checked_at is None
            else max(0.0, time.time() - self.checked_at)
        )
        return result


class PicoScopeMonitor:
    """Poll SDK enumeration off the UI thread and match configured serials."""

    def __init__(self, scopes: list[dict], poll_interval_s: float = POLL_INTERVAL_S) -> None:
        self.poll_interval_s = poll_interval_s
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._snapshots: dict[str, ScopeSnapshot] = {}
        self._drivers: dict[str, list[str]] = {}

        for config in scopes:
            if not isinstance(config, dict):
                continue
            scope_id = str(config.get("scope_id", "PICO")).strip() or "PICO"
            driver = str(config.get("sdk_driver", "ps3000a")).strip().lower()
            if not DRIVER_NAME.fullmatch(driver):
                driver = ""
            serial_number = str(
                config.get("serial_number", config.get("scope_serial_number", ""))
            ).strip()
            self._snapshots[scope_id] = ScopeSnapshot(
                scope_id=scope_id, driver=driver or "unknown",
                serial_number=serial_number,
            )
            if driver:
                self._drivers.setdefault(driver, []).append(scope_id)

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._poll_loop, name="PicoSDK-discovery", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def wait_stopped(self) -> None:
        """Wait for the SDK discovery call to leave its worker thread."""
        if self._thread and self._thread.ident is not None:
            self._thread.join()

    def snapshots(self) -> dict[str, dict]:
        with self._lock:
            return {key: value.public() for key, value in self._snapshots.items()}

    def _poll_loop(self) -> None:
        while not self._stop.is_set():
            for driver, configured_scope_ids in self._drivers.items():
                if self._stop.is_set():
                    break
                # Keep discovery serialized with live OpenUnit/CloseUnit calls.
                # The registry check alone is not enough: a live worker can begin
                # opening the scope immediately after discovery's check.
                with ACTIVE_SCOPE_LOCK:
                    scope_ids = [
                        scope_id for scope_id in configured_scope_ids
                        if scope_id not in ACTIVE_SCOPE_IDS
                    ]
                    if not scope_ids:
                        continue
                    try:
                        serials = self._enumerate(driver)
                        LOGGER.debug("PicoSDK %s enumerated scopes: %s", driver, serials)
                        self._apply_driver_result(
                            driver, scope_ids, serials, "",
                            allow_single_auto_match=len(configured_scope_ids) == 1,
                        )
                    except Exception as exc:
                        LOGGER.exception("PicoSDK %s discovery failed", driver)
                        self._apply_driver_result(
                            driver, scope_ids, (), str(exc),
                            allow_single_auto_match=len(configured_scope_ids) == 1,
                        )
            self._stop.wait(self.poll_interval_s)

    @staticmethod
    def _enumerate(driver_name: str) -> tuple[str, ...]:
        sdk_path = str(SDK_LIB)
        current_path = os.environ.get("PATH", "")
        if sdk_path not in current_path.split(os.pathsep):
            os.environ["PATH"] = sdk_path + os.pathsep + current_path
        try:
            module = importlib.import_module(f"picosdk.{driver_name}")
            driver = getattr(module, driver_name)
        except (ImportError, AttributeError) as exc:
            raise RuntimeError(
                f"PicoSDK Python wrapper for {driver_name} is unavailable"
            ) from exc

        count = ctypes.c_int16()
        serial_length = ctypes.c_int16(SERIAL_BUFFER_SIZE)
        serial_buffer = ctypes.create_string_buffer(SERIAL_BUFFER_SIZE)
        enumerate_units = getattr(driver, f"{driver_name}EnumerateUnits")
        status = enumerate_units(
            ctypes.byref(count), ctypes.cast(serial_buffer, ctypes.c_char_p),
            ctypes.byref(serial_length),
        )
        # PicoSDK returns PICO_NOT_FOUND (0x3) when no scope is currently
        # available. That is an ordinary offline state, not an SDK exception.
        if status == 0x00000003:
            return ()
        if status != 0:
            raise RuntimeError(f"{driver_name} SDK status 0x{status:08x}")
        raw = serial_buffer.value.decode("ascii", errors="replace")
        serials = tuple(item.strip() for item in raw.split(",") if item.strip())
        return serials[:max(0, count.value)]

    def _apply_driver_result(
        self, driver: str, scope_ids: list[str], serials: tuple[str, ...], error: str,
        allow_single_auto_match: bool = False,
    ) -> None:
        now = time.time()
        with self._lock:
            for scope_id in scope_ids:
                snapshot = self._snapshots[scope_id]
                expected = snapshot.serial_number
                if error:
                    online, message = False, error
                elif expected:
                    online = expected in serials
                    message = "SDK available" if online else f"serial {expected} not found"
                elif allow_single_auto_match and len(serials) == 1:
                    online, message = True, f"SDK available · {serials[0]}"
                elif serials:
                    online, message = False, f"{len(serials)} detected · assign serial"
                else:
                    online, message = False, "No scope detected"
                snapshot.online = online
                snapshot.message = message
                snapshot.detected_serials = serials
                snapshot.checked_at = now
