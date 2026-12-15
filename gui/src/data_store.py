"""Configurable application logging and append-only telemetry storage."""

from __future__ import annotations

import csv
import json
import logging
import os
import re
import threading
from datetime import datetime
from pathlib import Path
from typing import Any


class LifetestDataStore:
    def __init__(self, config_path: Path, settings: dict[str, Any]) -> None:
        config_dir = config_path.resolve().parent
        self.log_directory = self._resolve_directory(
            config_dir, settings.get("log_directory", "logs")
        )
        self.data_directory = self._resolve_directory(
            config_dir, settings.get("data_directory", "data")
        )
        self.log_directory.mkdir(parents=True, exist_ok=True)
        self.data_directory.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

        level_name = str(settings.get("log_level", "DEBUG")).upper()
        level = getattr(logging, level_name, logging.DEBUG)
        if not isinstance(level, int):
            level = logging.DEBUG
        self.logger = logging.getLogger("lifetest")
        self.logger.setLevel(level)
        self.logger.propagate = False
        for handler in list(self.logger.handlers):
            self.logger.removeHandler(handler)
            handler.close()
        file_handler = logging.FileHandler(
            self.log_directory / "lifetest.log", mode="a", encoding="utf-8"
        )
        file_handler.setLevel(level)
        file_handler.setFormatter(logging.Formatter(
            "%(asctime)s %(levelname)s [%(threadName)s] %(name)s: %(message)s"
        ))
        self.logger.addHandler(file_handler)
        warning_log_name = str(
            settings.get("warning_error_log_file", "lifetest_warnings_errors.log")
        ).strip() or "lifetest_warnings_errors.log"
        warning_log_path = Path(os.path.expandvars(os.path.expanduser(warning_log_name)))
        if not warning_log_path.is_absolute():
            warning_log_path = self.log_directory / warning_log_path
        warning_log_path = warning_log_path.resolve()
        debug_log_path = (self.log_directory / "lifetest.log").resolve()
        if os.path.normcase(str(warning_log_path)) == os.path.normcase(str(debug_log_path)):
            file_handler.close()
            self.logger.removeHandler(file_handler)
            raise ValueError("warning_error_log_file must be different from lifetest.log")
        warning_log_path.parent.mkdir(parents=True, exist_ok=True)
        warning_handler = logging.FileHandler(
            warning_log_path, mode="a", encoding="utf-8"
        )
        warning_handler.setLevel(logging.WARNING)
        warning_handler.setFormatter(logging.Formatter(
            "%(asctime)s %(levelname)s [%(threadName)s] %(name)s: %(message)s"
        ))
        self.logger.addHandler(warning_handler)
        self.logger.info(
            "Logging started at %s; debug log: %s; warning/error log: %s; telemetry directory: %s",
            level_name, debug_log_path, warning_log_path, self.data_directory,
        )

    @staticmethod
    def _resolve_directory(config_dir: Path, value: Any) -> Path:
        raw = os.path.expandvars(os.path.expanduser(str(value).strip()))
        path = Path(raw)
        return path.resolve() if path.is_absolute() else (config_dir / path).resolve()

    def save_event(self, category: str, payload: dict[str, Any]) -> None:
        now = datetime.now().astimezone()
        event = {
            "timestamp": now.isoformat(timespec="milliseconds"),
            "category": category,
            **payload,
        }
        path = self.data_directory / f"telemetry-{now:%Y-%m-%d}.jsonl"
        line = json.dumps(event, ensure_ascii=False, separators=(",", ":"), default=str)
        with self._lock:
            with path.open("a", encoding="utf-8", newline="\n") as stream:
                stream.write(line + "\n")

    def save_laser_sample(
        self, serial_number: str, measurement_type: str, value: float,
        unit: str, uncertainty: float | None = None,
    ) -> Path:
        safe_serial = re.sub(r"[^A-Za-z0-9._-]+", "_", str(serial_number)).strip("._")
        if not safe_serial:
            raise ValueError("A laser serial number is required for per-laser data")
        directory = self.data_directory / safe_serial
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / "measurements.csv"
        now = datetime.now().astimezone()
        with self._lock:
            needs_header = not path.exists() or path.stat().st_size == 0
            with path.open("a", encoding="utf-8", newline="") as stream:
                writer = csv.writer(stream)
                if needs_header:
                    writer.writerow(("Time", "Type", "Value", "Unit", "Uncertainty"))
                writer.writerow((
                    now.strftime("%Y%m%d-%H%M%S.%f"), measurement_type,
                    f"{float(value):.9g}", unit,
                    "" if uncertainty is None else f"{float(uncertainty):.9g}",
                ))
        return path

