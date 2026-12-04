"""Reusable connection and motion wrapper for a Zaber X-series stage."""
from __future__ import annotations
from contextlib import AbstractContextManager
from typing import Any
from zaber_motion import Units
from zaber_motion.ascii import Connection


class ZaberStage(AbstractContextManager["ZaberStage"]):
    def __init__(self, port: str, device_number: int = 1, axis_number: int = 1,
                 baud_rate: int = 115200, direct: bool = True) -> None:
        self.port, self.device_number, self.axis_number = port, device_number, axis_number
        self.baud_rate, self.direct = baud_rate, direct
        self.connection: Connection | None = None
        self.device: Any = None
        self.axis: Any = None

    def connect(self) -> "ZaberStage":
        if self.connection is not None:
            return self
        self.connection = Connection.open_serial_port(
            self.port, self.baud_rate, direct=self.direct, test_port=True)
        devices = self.connection.detect_devices()
        if not devices:
            self.close()
            raise RuntimeError(f"No Zaber devices detected on {self.port}")
        self.device = self.connection.get_device(self.device_number)
        self.axis = self.device.get_axis(self.axis_number)
        return self

    def close(self) -> None:
        if self.connection is not None:
            self.connection.close()
        self.connection = self.device = self.axis = None

    def __enter__(self) -> "ZaberStage":
        return self.connect()

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        self.close()

    def identify(self) -> str:
        self._require_connection()
        identity = self.device.identity
        model = getattr(identity, "model", getattr(identity, "name", "unknown model"))
        serial = getattr(identity, "serial_number", "unknown serial")
        firmware = getattr(identity, "firmware_version", "unknown firmware")
        return f"{model} (serial {serial}, firmware {firmware})"

    def is_homed(self) -> bool:
        self._require_connection()
        return bool(self.axis.is_homed())

    def home(self) -> None:
        self._require_connection()
        self.axis.home()

    def position_mm(self) -> float:
        self._require_connection()
        return float(self.axis.get_position(Units.LENGTH_MILLIMETRES))

    def move_absolute_mm(self, position_mm: float) -> None:
        self._require_connection()
        self.axis.move_absolute(float(position_mm), Units.LENGTH_MILLIMETRES)

    def move_relative_mm(self, distance_mm: float) -> None:
        self._require_connection()
        self.axis.move_relative(float(distance_mm), Units.LENGTH_MILLIMETRES)

    def stop(self) -> None:
        self._require_connection()
        self.axis.stop()

    def _require_connection(self) -> None:
        if self.connection is None or self.axis is None:
            raise RuntimeError("Stage is not connected")
