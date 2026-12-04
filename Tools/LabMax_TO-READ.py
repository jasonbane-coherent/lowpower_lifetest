"""Read optical power data from a Coherent LabMax-TO over RS-232.

The LabMax-TO must be configured for RS-232 communication.  The tested
connection is a USB-to-RS-232 adapter on COM10 using 19200 8-N-1.
"""

from __future__ import annotations

import argparse
import re
import time

import serial


DEFAULT_PORT = "COM10"
DEFAULT_BAUD = 19200


class LabMax:
    def __init__(self, port: str = DEFAULT_PORT, baud: int = DEFAULT_BAUD):
        self.serial = serial.Serial(
            port=port,
            baudrate=baud,
            bytesize=serial.EIGHTBITS,
            parity=serial.PARITY_NONE,
            stopbits=serial.STOPBITS_ONE,
            timeout=2.0,
            write_timeout=2.0,
        )

    def close(self) -> None:
        if self.serial.is_open:
            self.serial.close()

    def command(self, text: str, delay: float = 0.15) -> str:
        """Send one LabMax command and return its CR/LF-terminated reply."""
        self.serial.reset_input_buffer()
        self.serial.write((text + "\r\n").encode("ascii"))
        self.serial.flush()
        time.sleep(delay)
        return self.serial.read_until(b"\r\n").decode("ascii", errors="replace").strip()

    def identify(self) -> str:
        return self.command("*IDN?")

    def start_measurement_stream(self) -> None:
        # LAST returns the latest sample rather than accumulating a large queue.
        self.command("CONFigure:READings:CONTinuous LAST")
        self.command("INITiate")

    def read_power(self, wait_seconds: float = 1.0) -> str:
        """Return the latest measurement record as supplied by the meter."""
        time.sleep(wait_seconds)
        count = int(self.command("FETCH:NREcords?") or "0")
        if count == 0:
            return ""
        return self.command("FETCH:NEXT?")


def power_value(record: str) -> float | None:
    """Extract the first numeric value from a LabMax measurement record."""
    match = re.search(r"(?:^|[,;])(?:PRI=)?\s*([-+]?\d+(?:\.\d*)?(?:[Ee][-+]?\d+)?)", record)
    return float(match.group(1)) if match else None


def main() -> None:
    parser = argparse.ArgumentParser(description="Read power from a LabMax-TO")
    parser.add_argument("--port", default=DEFAULT_PORT)
    parser.add_argument("--baud", type=int, default=DEFAULT_BAUD)
    parser.add_argument("--samples", type=int, default=1)
    parser.add_argument("--interval", type=float, default=1.0)
    args = parser.parse_args()

    meter = LabMax(args.port, args.baud)
    try:
        print(meter.identify())
        meter.start_measurement_stream()
        for _ in range(args.samples):
            record = meter.read_power(args.interval)
            if record:
                print(f"record={record} power={power_value(record)} W")
            else:
                print("No measurement record available")
    finally:
        meter.close()


if __name__ == "__main__":
    main()
