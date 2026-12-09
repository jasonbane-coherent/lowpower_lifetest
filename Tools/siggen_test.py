"""Load a CSV waveform into the PicoScope 3205D signal generator."""

from ctypes import byref, c_double, c_int16, c_uint32
import csv
import os
from pathlib import Path

SDK_LIB = Path(os.environ.get("PICOSCOPE_SDK_LIB", r"C:\Program Files\Pico Technology\SDK\lib"))
WAVEFORM_CSV = Path(r"C:\Users\Jason.Bane\Documents\Trident\Lifetest\data\SigGen_20261209.csv")
FREQUENCY_HZ = 1500.0
OUTPUT_PEAK_TO_PEAK_UV = 120_000
OUTPUT_OFFSET_UV = 60_000  # shifts -60..+60 mV to 0..120 mV


def main() -> None:
    os.environ["PATH"] = str(SDK_LIB) + os.pathsep + os.environ.get("PATH", "")
    from picosdk.ps3000a import ps3000a

    values = []
    with WAVEFORM_CSV.open(newline="", encoding="utf-8") as file:
        for row in csv.reader(file):
            if row and not row[0].lstrip().startswith("#"):
                values.append(float(row[0]))
    if not values:
        raise RuntimeError(f"No waveform samples found in {WAVEFORM_CSV}")
    peak = max(abs(value) for value in values) or 1.0
    samples = (c_int16 * len(values))(*[max(-32767, min(32767, round(value / peak * 32767))) for value in values])

    handle = c_int16()
    try:
        status = ps3000a.ps3000aOpenUnit(byref(handle), None)
        if status != 0:
            raise RuntimeError(f"Could not open PicoScope (status 0x{status:08x})")
        phase = c_uint32()
        status = ps3000a.ps3000aSigGenFrequencyToPhase(handle, c_double(FREQUENCY_HZ), 0, len(values), byref(phase))
        if status != 0:
            raise RuntimeError(f"Could not calculate generator phase (status 0x{status:08x})")
        status = ps3000a.ps3000aSetSigGenArbitrary(
            handle,
            OUTPUT_OFFSET_UV,
            OUTPUT_PEAK_TO_PEAK_UV,
            phase.value,
            phase.value,
            0,
            0,
            samples,
            len(values),
            0,  # up sweep
            0,  # no extra operation
            0,  # single arbitrary-waveform index
            0,
            0,
            0,  # immediate generator trigger
            0,  # no trigger source
            0,
        )
        if status != 0:
            raise RuntimeError(f"Could not configure signal generator (status 0x{status:08x})")
        print(f"Signal generator configured: {FREQUENCY_HZ:g} Hz, 0..{OUTPUT_PEAK_TO_PEAK_UV / 1000:g} mV")
        print(f"Waveform: {WAVEFORM_CSV} ({len(values)} samples)")
        print("The output remains active until the scope is closed or reconfigured.")
        input("Press Enter to stop the signal generator... ")
    finally:
        if handle.value:
            ps3000a.ps3000aSigGenSoftwareControl(handle, 0)
            ps3000a.ps3000aCloseUnit(handle)
            print("Signal generator stopped and PicoScope closed")


if __name__ == "__main__":
    main()
