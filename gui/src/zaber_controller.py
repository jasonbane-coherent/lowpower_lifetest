"""Asynchronous real or simulated Zaber positioning and position polling."""

from __future__ import annotations

import logging
import math
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable


LOGGER = logging.getLogger("lifetest.zaber")
LOCATION_RE = re.compile(r"^\s*([-+]?\d+(?:\.\d+)?)\s*(?:mm)?\s*$", re.IGNORECASE)


def location_mm(value: Any) -> float:
    if isinstance(value, (int, float)):
        result = float(value)
    else:
        match = LOCATION_RE.match(str(value or ""))
        if not match:
            raise ValueError(f"Invalid Zaber location: {value!r}; enter millimetres")
        result = float(match.group(1))
    if not math.isfinite(result):
        raise ValueError("Zaber location must be a finite millimetre value")
    return result


class ZaberMoveController:
    """Serialize motion by rail and keep position snapshots for the GUI."""

    def __init__(
        self, config: dict[str, Any] | None = None,
        on_status: Callable[[str, dict[str, Any]], None] | None = None,
        lasers: list[dict] | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._poll_stop = threading.Event()
        self._closed = False
        self._executor = ThreadPoolExecutor(max_workers=3, thread_name_prefix="ZaberMove")
        self._statuses: dict[str, dict[str, Any]] = {}
        self._rail_statuses: dict[int, dict[str, Any]] = {}
        self._rail_definitions: dict[tuple, dict[str, Any]] = {}
        self._rail_by_shelf: dict[int, tuple] = {}
        self._laser_rail_keys: dict[tuple[int, int], tuple] = {}
        self._busy_rails: set[tuple] = set()
        self._active: dict[tuple, tuple[Any, Any]] = {}
        self._simulated_positions: dict[tuple, float] = {}
        self._end_positions: dict[int, float] = {}
        self._end_errors: dict[int, str] = {}
        self._poll_thread: threading.Thread | None = None
        self.on_status = on_status
        self.configure(config or {}, lasers or [])

    def configure(self, config: dict[str, Any], lasers: list[dict] | None = None) -> None:
        lasers = lasers or []
        with self._lock:
            self.mode = str(config.get("mode", "simulated")).strip().lower()
            if self.mode not in {"simulated", "real"}:
                self.mode = "simulated"
            try:
                self.baud_rate = int(config.get("baud_rate", 115200))
            except (TypeError, ValueError):
                self.baud_rate = 115200
            try:
                self.simulated_move_delay_s = max(
                    0.0, float(config.get("simulated_move_delay_s", 0.4))
                )
            except (TypeError, ValueError):
                self.simulated_move_delay_s = 0.4
            try:
                self.position_poll_interval_s = max(
                    0.5, float(config.get("position_poll_interval_s", 2.0))
                )
            except (TypeError, ValueError):
                self.position_poll_interval_s = 2.0

            self._rail_definitions = {}
            self._rail_by_shelf = {}
            self._laser_rail_keys = {}
            self._rail_statuses = {}
            self._end_positions = {}
            self._end_errors = {}
            end_values = config.get("end_position_mm_by_shelf", {})
            if not isinstance(end_values, dict):
                end_values = {}
            for shelf_key, end_value in end_values.items():
                try:
                    shelf = int(shelf_key)
                    if end_value not in (None, ""):
                        self._end_positions[shelf] = location_mm(end_value)
                except (TypeError, ValueError) as exc:
                    try:
                        self._end_errors[int(shelf_key)] = str(exc)
                    except (TypeError, ValueError):
                        continue

            for laser in lasers:
                try:
                    shelf = int(laser.get("shelf", 0))
                    position = int(laser.get("position", 0))
                    device_number = int(laser.get("zaber_device_number", 1))
                    axis_number = int(laser.get("zaber_axis_number", 1))
                except (TypeError, ValueError):
                    continue
                if shelf not in (1, 2, 3) or position not in range(1, 9):
                    continue
                port = str(laser.get("zaber_com_port", "")).strip().upper()
                if self.mode == "real" and not port:
                    continue
                rail_key = (
                    ("SIM", shelf, device_number, axis_number)
                    if self.mode == "simulated"
                    else (port, device_number, axis_number)
                )
                definition = self._rail_definitions.setdefault(rail_key, {
                    "port": port, "device_number": device_number,
                    "axis_number": axis_number, "shelves": set(),
                })
                definition["shelves"].add(shelf)
                self._rail_by_shelf[shelf] = rail_key
                self._laser_rail_keys[(shelf, position)] = rail_key
                if laser.get("zaber_end_location_mm") not in (None, ""):
                    try:
                        self._end_positions[shelf] = location_mm(laser["zaber_end_location_mm"])
                        self._end_errors.pop(shelf, None)
                    except ValueError as exc:
                        self._end_errors[shelf] = str(exc)

            for rail_key, definition in self._rail_definitions.items():
                for shelf in definition["shelves"]:
                    if self.mode == "simulated":
                        start = self._simulated_positions.setdefault(rail_key, 0.0)
                        self._rail_statuses[shelf] = self._rail_snapshot(
                            "simulated", f"SIM · {start:.3f} mm", online=True,
                            position_mm=start, homed=True,
                        )
                    else:
                        self._rail_statuses[shelf] = self._rail_snapshot(
                            "connecting", "Checking Zaber rail…", online=False,
                            position_mm=None, homed=None,
                        )
        LOGGER.info("Zaber mode configured: %s", self.mode)
        self._ensure_poller()

    def _ensure_poller(self) -> None:
        if self._poll_thread and self._poll_thread.is_alive():
            return
        self._poll_stop.clear()
        self._poll_thread = threading.Thread(
            target=self._poll_loop, name="Zaber-position-monitor", daemon=True
        )
        self._poll_thread.start()

    @staticmethod
    def _rail_snapshot(state: str, message: str, **values: Any) -> dict[str, Any]:
        return {"state": state, "message": message, "updated_at": time.time(), **values}

    @staticmethod
    def _status(state: str, message: str, **values: Any) -> dict[str, Any]:
        return {"state": state, "message": message, "updated_at": time.time(), **values}

    def _set_status(self, key: str, state: str, message: str, **values: Any) -> None:
        snapshot = self._status(state, message, **values)
        with self._lock:
            self._statuses[key] = snapshot
        if self.on_status:
            try:
                self.on_status(key, dict(snapshot))
            except Exception:
                LOGGER.exception("Zaber status callback failed for %s", key)

    def _set_rail_status(self, rail_key: tuple, state: str, message: str, **values: Any) -> None:
        snapshot = self._rail_snapshot(state, message, **values)
        with self._lock:
            definition = self._rail_definitions.get(rail_key)
            if definition:
                for shelf in definition["shelves"]:
                    self._rail_statuses[shelf] = dict(snapshot)

    def _poll_loop(self) -> None:
        while not self._poll_stop.is_set():
            with self._lock:
                definitions = list(self._rail_definitions.items()) if self.mode == "real" else []
                interval = self.position_poll_interval_s
            for rail_key, definition in definitions:
                if self._poll_stop.is_set():
                    break
                self._poll_real_position(rail_key, definition)
            self._poll_stop.wait(interval)

    def _poll_real_position(self, rail_key: tuple, definition: dict[str, Any]) -> None:
        with self._lock:
            if self._closed or rail_key in self._busy_rails:
                return
            self._busy_rails.add(rail_key)
        connection = None
        try:
            from zaber_motion import Units
            from zaber_motion.ascii import Connection

            port = definition["port"]
            connection = Connection.open_serial_port(
                port, self.baud_rate, direct=True, test_port=True
            )
            devices = connection.detect_devices()
            if not devices:
                raise RuntimeError(f"No Zaber device detected on {port}")
            axis = connection.get_device(definition["device_number"]).get_axis(
                definition["axis_number"]
            )
            position = float(axis.get_position(Units.LENGTH_MILLIMETRES))
            homed = bool(axis.is_homed())
            self._set_rail_status(
                rail_key, "ready", f"{position:.3f} mm · {'homed' if homed else 'not homed'}",
                online=True, position_mm=position, homed=homed,
            )
        except Exception as exc:
            LOGGER.warning("Zaber position poll failed on %s: %s", definition["port"], exc)
            self._set_rail_status(
                rail_key, "error", str(exc), online=False,
                position_mm=None, homed=None,
            )
        finally:
            if connection is not None:
                try:
                    connection.close()
                except Exception:
                    LOGGER.exception("Could not close Zaber position connection")
            with self._lock:
                self._busy_rails.discard(rail_key)

    def _rail_for_shelf(self, shelf: int) -> tuple:
        with self._lock:
            rail_key = self._rail_by_shelf.get(shelf)
        if rail_key is None:
            raise ValueError(f"No Zaber rail is configured for shelf {shelf}")
        return rail_key

    def request_move(self, shelf: int, position: int, laser: dict) -> bool:
        try:
            target_mm = location_mm(laser.get("location"))
        except ValueError:
            raise
        rail_key = self._laser_rail_keys.get((shelf, position))
        if rail_key is None:
            raise ValueError(f"No Zaber rail is configured for shelf {shelf}, position {position}")
        return self._request_action(
            shelf, position, laser, "move", target_mm, rail_key,
            f"{shelf}-{position}",
        )

    def request_home(self, shelf: int) -> bool:
        rail_key = self._rail_for_shelf(shelf)
        return self._request_action(shelf, 0, {}, "home", 0.0, rail_key, f"{shelf}-home")

    def request_end(self, shelf: int) -> bool:
        rail_key = self._rail_for_shelf(shelf)
        with self._lock:
            target = self._end_positions.get(shelf)
            error = self._end_errors.get(shelf)
        if error:
            raise ValueError(f"Shelf {shelf} end position is invalid: {error}")
        if target is None:
            raise ValueError(
                f"Set zaber.end_position_mm_by_shelf['{shelf}'] before using End"
            )
        return self._request_action(
            shelf, 0, {}, "end", target, rail_key, f"{shelf}-end"
        )

    def _request_action(
        self, shelf: int, position: int, laser: dict, action: str,
        target_mm: float | None, rail_key: tuple, status_key: str,
    ) -> bool:
        with self._lock:
            if self._closed:
                raise RuntimeError("Zaber controller is shutting down")
            if rail_key in self._busy_rails:
                self._statuses[status_key] = self._rail_snapshot(
                    "busy", "Rail is busy polling or moving"
                )
                return False
            self._busy_rails.add(rail_key)
            definition = dict(self._rail_definitions[rail_key])
            mode = self.mode
            baud_rate = self.baud_rate
            delay_s = self.simulated_move_delay_s
            state = "homing" if action == "home" else "connecting" if mode == "real" else "moving"
            message = "Homing rail…" if action == "home" else f"Target {target_mm:g} mm · {mode}"
            self._statuses[status_key] = self._rail_snapshot(state, message, target_mm=target_mm)
            current_rail = dict(self._rail_statuses.get(shelf, {}))
        self._set_rail_status(
            rail_key, state, message,
            online=(mode == "simulated"),
            position_mm=current_rail.get("position_mm"),
            homed=current_rail.get("homed"),
        )
        self._executor.submit(
            self._action_worker, status_key, rail_key, shelf, position,
            definition, action, target_mm, mode, baud_rate, delay_s,
        )
        LOGGER.info("Zaber %s requested for shelf %d at %s mm (%s)", action, shelf, target_mm, mode)
        return True

    def _action_worker(
        self, status_key: str, rail_key: tuple, shelf: int, position: int,
        definition: dict[str, Any], action: str, target_mm: float | None,
        mode: str, baud_rate: int, delay_s: float,
    ) -> None:
        connection = axis = None
        start_mm = None
        try:
            if mode == "simulated":
                with self._lock:
                    start_mm = self._simulated_positions.get(rail_key, 0.0)
                self._set_rail_status(
                    rail_key, "homing" if action == "home" else "moving",
                    "Simulating home…" if action == "home" else f"Simulating move to {target_mm:g} mm",
                    online=True, position_mm=start_mm, homed=True,
                )
                if self._stop_event.wait(delay_s):
                    raise RuntimeError("Move cancelled during GUI shutdown")
                final_mm = 0.0 if action == "home" else float(target_mm)
                with self._lock:
                    self._simulated_positions[rail_key] = final_mm
                message = f"SIM · {final_mm:.3f} mm · homed" if action == "home" else f"SIM · {final_mm:.3f} mm"
                self._set_status(status_key, "complete", message, position_mm=final_mm)
                self._set_rail_status(
                    rail_key, "simulated", message, online=True,
                    position_mm=final_mm, homed=True,
                )
                LOGGER.info("Simulated Zaber %s on shelf %d: %s", action, shelf, message)
                return

            from zaber_motion import Units
            from zaber_motion.ascii import Connection

            port = definition["port"]
            connection = Connection.open_serial_port(
                port, baud_rate, direct=True, test_port=True
            )
            with self._lock:
                if self._closed:
                    raise RuntimeError("Move cancelled during GUI shutdown")
                self._active[rail_key] = (connection, None)
            if not connection.detect_devices():
                raise RuntimeError(f"No Zaber device detected on {port}")
            axis = connection.get_device(definition["device_number"]).get_axis(
                definition["axis_number"]
            )
            with self._lock:
                if self._closed:
                    raise RuntimeError("Move cancelled during GUI shutdown")
                self._active[rail_key] = (connection, axis)
            if action == "home":
                self._set_rail_status(rail_key, "homing", "Homing…", online=True)
                axis.home()
                axis.wait_until_idle()
                final_mm = float(axis.get_position(Units.LENGTH_MILLIMETRES))
            else:
                if not axis.is_homed():
                    self._set_rail_status(
                        rail_key, "ready", "Connected · axis not homed",
                        online=True, position_mm=None, homed=False,
                    )
                    raise RuntimeError("Axis is not homed; move cancelled")
                start_mm = float(axis.get_position(Units.LENGTH_MILLIMETRES))
                if self._stop_event.is_set():
                    raise RuntimeError("Move cancelled during GUI shutdown")
                self._set_rail_status(
                    rail_key, "moving", f"Moving to {target_mm:g} mm",
                    online=True, position_mm=start_mm, homed=True,
                )
                axis.move_absolute(float(target_mm), Units.LENGTH_MILLIMETRES)
                axis.wait_until_idle()
                final_mm = float(axis.get_position(Units.LENGTH_MILLIMETRES))

            action_message = (
                f"Homed · {final_mm:.3f} mm" if action == "home"
                else f"At {final_mm:.3f} mm"
            )
            self._set_status(
                status_key, "complete", action_message,
                start_mm=start_mm, target_mm=target_mm, position_mm=final_mm,
            )
            self._set_rail_status(
                rail_key, "ready", f"{final_mm:.3f} mm · homed", online=True,
                position_mm=final_mm, homed=True,
            )
            LOGGER.info("Zaber %s completed on shelf %d: %s", action, shelf, action_message)
        except Exception as exc:
            self._set_status(status_key, "error", str(exc), target_mm=target_mm)
            LOGGER.exception("Zaber %s failed on shelf %d", action, shelf)
            with self._lock:
                rail_current = dict(self._rail_statuses.get(shelf, {}))
            if not (rail_current.get("state") == "ready" and rail_current.get("online")):
                self._set_rail_status(
                    rail_key, "error", str(exc),
                    online=bool(connection is not None and axis is not None),
                    position_mm=rail_current.get("position_mm", start_mm),
                    homed=rail_current.get("homed"),
                )
        finally:
            with self._lock:
                self._active.pop(rail_key, None)
                self._busy_rails.discard(rail_key)
            if connection is not None:
                try:
                    connection.close()
                except Exception:
                    LOGGER.exception("Could not close Zaber connection on %s", definition.get("port"))

    def snapshots(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            return {key: dict(value) for key, value in self._statuses.items()}

    def rail_snapshots(self) -> dict[int, dict[str, Any]]:
        with self._lock:
            return {shelf: dict(value) for shelf, value in self._rail_statuses.items()}

    def end_target(self, shelf: int) -> float | None:
        with self._lock:
            return self._end_positions.get(shelf)

    def stop(self) -> None:
        self._stop_event.set()
        self._poll_stop.set()
        with self._lock:
            self._closed = True
            active = list(self._active.values())
        for connection, axis in active:
            if axis is not None:
                try:
                    axis.stop()
                except Exception:
                    LOGGER.exception("Could not stop active Zaber axis")
            try:
                connection.close()
            except Exception:
                LOGGER.exception("Could not close active Zaber connection")
        self._executor.shutdown(wait=False, cancel_futures=True)

    def wait_stopped(self) -> None:
        if self._poll_thread and self._poll_thread.ident is not None:
            self._poll_thread.join()
        self._executor.shutdown(wait=True, cancel_futures=True)

