"""Nonblocking, shelf-scoped LabMax-TO RS-232 monitor."""

from __future__ import annotations

import re
import logging
import threading
import time
from dataclasses import asdict, dataclass
from collections.abc import Callable

try:
    import serial
except ImportError:
    serial = None

LOGGER = logging.getLogger("lifetest.labmax")


POWER_RE = re.compile(r"(?:^|[,;])(?:PRI=)?\s*([-+]?\d+(?:\.\d*)?(?:[Ee][-+]?\d+)?)")


@dataclass
class LabMaxSnapshot:
    shelf: int
    port: str
    connected: bool = False
    online: bool = False
    identity: str = ""
    power_w: float | None = None
    record: str = ""
    sample_time: float | None = None
    last_error: str = ""
    rx_bytes: int = 0
    tx_bytes: int = 0
    samples: int = 0
    reconnects: int = 0

    def public(self, stale_after_s: float) -> dict:
        result = asdict(self)
        result["sample_age_s"] = (
            None if self.sample_time is None
            else max(0.0, time.time() - self.sample_time)
        )
        result["online"] = bool(
            self.connected and self.sample_time is not None
            and time.time() - self.sample_time <= stale_after_s
        )
        return result


class _ShelfWorker(threading.Thread):
    def __init__(self, owner: "LabMaxMonitor", shelf: int, port: str) -> None:
        super().__init__(name=f"LabMax-Shelf-{shelf}", daemon=True)
        self.owner = owner
        self.shelf = shelf
        self.port = port
        self.stop_event = threading.Event()
        self.connection = None
        self.ever_connected = False

    def run(self) -> None:
        if serial is None:
            self.owner._update(self.shelf, last_error="pyserial is not installed")
            return
        while not self.stop_event.is_set():
            try:
                self._connect_and_initialize()
                self._sample_loop()
            except Exception as exc:
                LOGGER.warning("LabMax shelf %s connection error: %s", self.shelf, exc)
                self.owner._update(self.shelf, connected=False, last_error=str(exc))
            finally:
                self._close()
            self.stop_event.wait(self.owner.reconnect_delay_s)

    def _connect_and_initialize(self) -> None:
        self.connection = serial.Serial(
            port=self.port, baudrate=self.owner.baudrate,
            bytesize=serial.EIGHTBITS, parity=serial.PARITY_NONE,
            stopbits=serial.STOPBITS_ONE, timeout=self.owner.timeout_s,
            write_timeout=self.owner.timeout_s,
        )
        LOGGER.info("Connected to LabMax %s for shelf %s", self.port, self.shelf)
        self.owner._update(
            self.shelf, connected=True,
            reconnects=(self.owner.snapshot(self.shelf).get("reconnects", 0)
                        + int(self.ever_connected)),
            last_error="",
        )
        self.ever_connected = True
        identity = self._command("*IDN?", delay_s=0.1)
        self.owner._update(self.shelf, identity=identity)
        self._command("CONFigure:READings:CONTinuous LAST", delay_s=0.1)
        self._command("INITiate", delay_s=0.1)

    def _command(self, command: str, delay_s: float = 0.05) -> str:
        if not self.connection or not self.connection.is_open:
            raise OSError("LabMax serial connection is closed")
        self.connection.reset_input_buffer()
        payload = (command + "\r\n").encode("ascii")
        count = self.connection.write(payload)
        self.connection.flush()
        self.owner._add_io(self.shelf, tx=count)
        LOGGER.debug("LabMax shelf %s TX: %s", self.shelf, command)
        if delay_s:
            self.stop_event.wait(delay_s)
        response = self.connection.read_until(b"\r\n")
        self.owner._add_io(self.shelf, rx=len(response))
        decoded = response.decode("ascii", errors="replace").strip()
        LOGGER.debug("LabMax shelf %s RX: %s", self.shelf, decoded)
        return decoded

    def _sample_loop(self) -> None:
        while not self.stop_event.is_set() and self.connection:
            count_text = self._command("FETCH:NREcords?", delay_s=0.05)
            try:
                count = int(count_text or "0")
            except ValueError as exc:
                raise ValueError(f"Invalid LabMax record count: {count_text!r}") from exc
            if count > 0:
                record = self._command("FETCH:NEXT?", delay_s=0.05)
                match = POWER_RE.search(record)
                power = float(match.group(1)) if match else None
                if power is None:
                    self.owner._update(self.shelf, last_error="could not parse power from LabMax record")
                else:
                    self.owner._update(
                        self.shelf, power_w=power, record=record,
                        sample_time=time.time(), samples_increment=1,
                        last_error="",
                    )
                    if self.owner.on_sample:
                        try:
                            self.owner.on_sample(self.shelf, {
                                "power_w": power,
                                "record": record,
                                "sample_time": time.time(),
                            })
                        except Exception:
                            LOGGER.exception("LabMax data callback failed for shelf %s", self.shelf)
            self.stop_event.wait(self.owner.poll_interval_s)

    def _close(self) -> None:
        if self.connection:
            try:
                self.connection.close()
            except Exception:
                pass
            self.connection = None


class LabMaxMonitor:
    """One independent LabMax reader for each configured shelf port."""

    def __init__(self, shelf_ports: dict[int, str], baudrate: int = 19200,
                 timeout_s: float = 0.6, poll_interval_s: float = 0.5,
                 reconnect_delay_s: float = 2.0, stale_after_s: float = 5.0,
                 on_sample: Callable[[int, dict], None] | None = None) -> None:
        self.baudrate = baudrate
        self.timeout_s = timeout_s
        self.poll_interval_s = poll_interval_s
        self.reconnect_delay_s = reconnect_delay_s
        self.stale_after_s = stale_after_s
        self.on_sample = on_sample
        self._lock = threading.RLock()
        self._snapshots = {
            shelf: LabMaxSnapshot(shelf=shelf, port=port)
            for shelf, port in shelf_ports.items() if port
        }
        by_port: dict[str, list[int]] = {}
        for shelf, snapshot in self._snapshots.items():
            by_port.setdefault(snapshot.port.upper(), []).append(shelf)
        self._workers: dict[int, _ShelfWorker] = {}
        for shelf, snapshot in self._snapshots.items():
            duplicate_shelves = by_port[snapshot.port.upper()]
            if len(duplicate_shelves) > 1:
                shelves = ", ".join(str(value) for value in duplicate_shelves)
                snapshot.last_error = f"port {snapshot.port} assigned to shelves {shelves}"
            else:
                self._workers[shelf] = _ShelfWorker(self, shelf, snapshot.port)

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

    def snapshots(self) -> dict[int, dict]:
        with self._lock:
            return {
                shelf: snapshot.public(self.stale_after_s)
                for shelf, snapshot in self._snapshots.items()
            }

    def snapshot(self, shelf: int) -> dict:
        with self._lock:
            snapshot = self._snapshots[shelf]
            return snapshot.public(self.stale_after_s)

    def _update(self, shelf: int, **values) -> None:
        with self._lock:
            snapshot = self._snapshots.get(shelf)
            if not snapshot:
                return
            increment = values.pop("samples_increment", 0)
            for key, value in values.items():
                setattr(snapshot, key, value)
            snapshot.samples += increment

    def _add_io(self, shelf: int, rx: int = 0, tx: int = 0) -> None:
        with self._lock:
            snapshot = self._snapshots.get(shelf)
            if snapshot:
                snapshot.rx_bytes += rx
                snapshot.tx_bytes += tx
