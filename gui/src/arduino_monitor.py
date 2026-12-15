"""Background serial monitoring for configured lifetest Arduino controllers."""

from __future__ import annotations

import json
import logging
import queue
import threading
import time
from collections import deque
from dataclasses import asdict, dataclass, field
from typing import Any
from collections.abc import Callable

try:
    import serial
except ImportError:  # GUI remains usable without pyserial or connected boards.
    serial = None

LOGGER = logging.getLogger("lifetest.arduino")


@dataclass
class PortSnapshot:
    port: str
    connected: bool = False
    online: bool = False
    status: dict[str, Any] = field(default_factory=dict)
    last_reply: dict[str, Any] = field(default_factory=dict)
    last_reply_time: float | None = None
    last_message_time: float | None = None
    last_error: str = ""
    rx_bytes: int = 0
    tx_bytes: int = 0
    messages: int = 0
    reconnects: int = 0

    def public(self) -> dict[str, Any]:
        result = asdict(self)
        result["status_age_s"] = (
            None if self.last_message_time is None
            else max(0.0, time.time() - self.last_message_time)
        )
        return result


class _PortWorker(threading.Thread):
    def __init__(self, owner: "ArduinoMonitor", port: str) -> None:
        super().__init__(name=f"ArduinoMonitor-{port}", daemon=True)
        self.owner = owner
        self.port = port
        self.stop_event = threading.Event()
        self.connection = None
        self.buffer = bytearray()
        self.last_request = 0.0
        self.ever_connected = False
        self.command_queue: queue.Queue[tuple[dict[str, Any], bool]] = queue.Queue()
        self.pending_replies: deque[tuple[str, bool]] = deque()

    def run(self) -> None:
        if serial is None:
            self.owner._error(self.port, "pyserial is not installed")
            return
        while not self.stop_event.is_set():
            try:
                self._connect()
                self._read_loop()
            except Exception as exc:  # Serial/USB errors vary by platform.
                LOGGER.warning("Arduino %s connection error: %s", self.port, exc)
                self.owner._disconnected(self.port, str(exc))
            finally:
                self._close()
            self.stop_event.wait(self.owner.reconnect_delay_s)

    def _connect(self) -> None:
        self.connection = serial.Serial(
            port=self.port, baudrate=self.owner.baudrate,
            timeout=0.15, write_timeout=0.5,
        )
        LOGGER.info("Connected to Arduino on %s", self.port)
        self.buffer.clear()
        self.owner._connected(self.port)
        self.send({"cmd": "HELLO"})

    def _read_loop(self) -> None:
        while not self.stop_event.is_set() and self.connection:
            while True:
                try:
                    message, track_response = self.command_queue.get_nowait()
                except queue.Empty:
                    break
                self._send_now(message, track_response)
            waiting = self.connection.in_waiting
            chunk = self.connection.read(min(max(waiting, 1), 512))
            if chunk:
                self.owner._received(self.port, len(chunk))
                self.buffer.extend(chunk)
                if len(self.buffer) > self.owner.max_line_bytes:
                    self.buffer.clear()
                    self.owner._error(self.port, "serial line exceeded size limit")
                while b"\n" in self.buffer:
                    line, _, remainder = self.buffer.partition(b"\n")
                    self.buffer = bytearray(remainder)
                    self._handle_line(line)
            now = time.monotonic()
            if now - self.last_request >= self.owner.status_request_interval_s:
                self.send({"cmd": "GET_STATUS"})
                self.last_request = now

    def _handle_line(self, line: bytes) -> None:
        try:
            message = json.loads(line.decode("utf-8", errors="strict").strip())
        except (UnicodeDecodeError, json.JSONDecodeError):
            self.owner._error(self.port, "received non-JSON serial line")
            return
        if isinstance(message, dict):
            if message.get("type") in {"ACK", "ERROR"}:
                command_name = str(message.get("cmd", ""))
                for index, (pending_command, track_response) in enumerate(self.pending_replies):
                    if pending_command == command_name:
                        del self.pending_replies[index]
                        if track_response:
                            self.owner._reply(self.port, message)
                        break
            self.owner._message(self.port, message)

    def send(self, message: dict[str, Any], track_response: bool = False) -> bool:
        if not self.connection or not self.connection.is_open:
            return False
        self.command_queue.put((dict(message), track_response))
        return True

    def _send_now(self, message: dict[str, Any], track_response: bool) -> None:
        payload = (json.dumps(message, separators=(",", ":")) + "\n").encode("utf-8")
        try:
            count = self.connection.write(payload)
            self.owner._transmitted(self.port, count)
            LOGGER.debug("Arduino %s TX: %s", self.port, payload.decode("utf-8").strip())
            if count != len(payload):
                raise OSError(f"short serial write ({count}/{len(payload)} bytes)")
            self.pending_replies.append((str(message.get("cmd", "")), track_response))
        except Exception as exc:
            self.owner._error(self.port, str(exc))
            raise

    def _close(self) -> None:
        if self.connection:
            try:
                self.connection.close()
            except Exception:
                pass
            self.connection = None
        while True:
            try:
                self.command_queue.get_nowait()
            except queue.Empty:
                break
        self.pending_replies.clear()


class ArduinoMonitor:
    """Own serial workers and expose immutable, lock-protected snapshots."""

    def __init__(self, ports: list[str], baudrate: int = 115200,
                 reconnect_delay_s: float = 2.0,
                 status_request_interval_s: float = 2.0,
                 offline_after_s: float = 5.0,
                 max_line_bytes: int = 4096,
                 on_status: Callable[[str, dict[str, Any]], None] | None = None) -> None:
        self.baudrate = baudrate
        self.reconnect_delay_s = reconnect_delay_s
        self.status_request_interval_s = status_request_interval_s
        self.offline_after_s = offline_after_s
        self.max_line_bytes = max_line_bytes
        self.on_status = on_status
        self._lock = threading.RLock()
        self._snapshots = {p: PortSnapshot(port=p) for p in dict.fromkeys(ports) if p}
        self._workers = {p: _PortWorker(self, p) for p in self._snapshots}

    def start(self) -> None:
        for worker in self._workers.values():
            worker.start()

    def stop(self) -> None:
        for worker in self._workers.values():
            worker.stop_event.set()

    def wait_stopped(self) -> None:
        """Wait until every worker has closed its serial connection."""
        for worker in self._workers.values():
            if worker.ident is not None:
                worker.join()

    def snapshots(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            now = time.time()
            result = {}
            for port, snapshot in self._snapshots.items():
                item = snapshot.public()
                item["online"] = bool(
                    snapshot.connected and snapshot.last_message_time is not None
                    and now - snapshot.last_message_time <= self.offline_after_s
                )
                result[port] = item
            return result

    def send(self, port: str, command: dict[str, Any],
             track_response: bool = False) -> bool:
        worker = self._workers.get(port)
        return worker.send(command, track_response) if worker else False

    def _with(self, port: str, update) -> None:
        with self._lock:
            snapshot = self._snapshots.get(port)
            if snapshot:
                update(snapshot)

    def _connected(self, port: str) -> None:
        worker = self._workers.get(port)
        def update(s: PortSnapshot) -> None:
            if worker and worker.ever_connected:
                s.reconnects += 1
            s.connected = True
            s.last_error = ""
        self._with(port, update)
        if worker:
            worker.ever_connected = True

    def _disconnected(self, port: str, error: str) -> None:
        LOGGER.info("Arduino %s disconnected: %s", port, error)
        self._with(port, lambda s: (setattr(s, "connected", False), setattr(s, "last_error", error)))

    def _error(self, port: str, error: str) -> None:
        self._with(port, lambda s: setattr(s, "last_error", error))

    def _received(self, port: str, count: int) -> None:
        self._with(port, lambda s: setattr(s, "rx_bytes", s.rx_bytes + count))

    def _transmitted(self, port: str, count: int) -> None:
        self._with(port, lambda s: setattr(s, "tx_bytes", s.tx_bytes + count))

    def _message(self, port: str, message: dict[str, Any]) -> None:
        def update(s: PortSnapshot) -> None:
            s.last_message_time = time.time()
            s.messages += 1
            s.last_error = ""
            if message.get("type") == "STATUS":
                s.status = message
        self._with(port, update)
        if message.get("type") == "STATUS" and self.on_status:
            try:
                self.on_status(port, message)
            except Exception:
                LOGGER.exception("Arduino status callback failed for %s", port)

    def _reply(self, port: str, message: dict[str, Any]) -> None:
        def update(snapshot: PortSnapshot) -> None:
            snapshot.last_reply = dict(message)
            snapshot.last_reply_time = time.time()
        self._with(port, update)
