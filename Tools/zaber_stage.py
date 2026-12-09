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
        self.devices: list[Any] = []
        self.device: Any = None
        self.axis: Any = None

    def connect(self) -> "ZaberStage":
        if self.connection is not None:
            return self
        self.connection = Connection.open_serial_port(
            self.port, self.baud_rate, direct=self.direct, test_port=True)
        self.devices = self.connection.detect_devices()
        if not self.devices:
            self.close()
            raise RuntimeError(f"No Zaber devices detected on {self.port}")
        self.device = self.connection.get_device(self.device_number)
        self.axis = self.device.get_axis(self.axis_number)
        return self

    def close(self) -> None:
        if self.connection is not None:
            self.connection.close()
        self.connection = self.device = self.axis = None
        self.devices = []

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
        self.axis.wait_until_idle()
        # Force a fresh position query after homing before another command.
        self.axis.get_position(Units.LENGTH_MILLIMETRES)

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

    def list_devices(self) -> list[dict[str, Any]]:
        self._require_connection()
        result = []
        for device in self.devices:
            identity = device.identity
            axis_count = int(getattr(identity, "axis_count", 1))
            axes = []
            for axis_number in range(1, axis_count + 1):
                axis = device.get_axis(axis_number)
                try:
                    position_mm = float(axis.get_position(Units.LENGTH_MILLIMETRES))
                    position_error = None
                except Exception as exc:
                    position_mm = None
                    position_error = str(exc)
                axes.append({"axis": axis_number, "position_mm": position_mm,
                             "homed": bool(axis.is_homed()),
                             "position_error": position_error})
            result.append({
                "device": int(getattr(device, "device_address", len(result) + 1)),
                "model": getattr(identity, "model", getattr(identity, "name", "unknown model")),
                "serial": getattr(identity, "serial_number", "unknown"),
                "axes": axes,
            })
        return result

    def _require_connection(self) -> None:
        if self.connection is None or self.axis is None:
            raise RuntimeError("Stage is not connected")
