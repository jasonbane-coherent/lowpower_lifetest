import csv
from pathlib import Path

import matplotlib.pyplot as plt


X_PERCENT = 80.0
Y_PERCENT = 20.0
SMOOTHING_SAMPLES = 101
DATA_DIR = Path(__file__).resolve().parent


def load_waveform(path):
    times = []
    voltages = []
    with path.open(newline="") as waveform_file:
        reader = csv.reader(waveform_file)
        for row in reader:
            if not row or row[0].startswith("#") or row[0] == "sample":
                continue
            times.append(float(row[1]))
            voltages.append(float(row[2]))
    if not times:
        raise ValueError(f"No waveform samples found in {path}")
    return times, voltages


def crossing_time(times, voltages, level, start_index=0):
    """Find a strictly downward crossing and linearly interpolate its time."""
    trend_window = max(3, SMOOTHING_SAMPLES // 4)
    for index in range(max(1, start_index), len(voltages)):
        previous = voltages[index - 1]
        current = voltages[index]
        # The strict previous > current test prevents an upward crossing
        # from being treated as part of the falling edge.
        left = max(0, index - trend_window)
        right = min(len(voltages) - 1, index + trend_window)
        downward_trend = voltages[right] < voltages[left]
        if previous > current and downward_trend and previous >= level >= current:
            fraction = (level - previous) / (current - previous)
            return times[index - 1] + fraction * (times[index] - times[index - 1]), index
    return None, None


def smooth(values, window):
    """Apply a centered moving average while preserving the endpoints."""
    if window < 3:
        return list(values)
    window = min(window | 1, len(values) if len(values) % 2 else len(values) - 1)
    if window < 3:
        return list(values)
    half = window // 2
    padded = [values[0]] * half + list(values) + [values[-1]] * half
    return [sum(padded[i : i + window]) / window for i in range(len(values))]


def measure_fall_time(times, voltages):
    # Use the waveform's observed minimum and maximum as its amplitude limits.
    low = min(voltages)
    high = max(voltages)
    amplitude = high - low
    if amplitude <= 0:
        raise ValueError("Channel 4 waveform has no measurable amplitude.")

    x_level = low + (X_PERCENT / 100.0) * amplitude
    y_level = low + (Y_PERCENT / 100.0) * amplitude
    # Find the 80% crossing first, then require the 20% crossing to follow it.
    # This pairs both thresholds with the same downward transition.
    search_index = 0
    while True:
        x_time, x_index = crossing_time(times, voltages, x_level, search_index)
        if x_time is None:
            raise ValueError(f"Could not find a downward crossing at {X_PERCENT:.0f}%.")
        y_time, _ = crossing_time(times, voltages, y_level, x_index)
        if y_time is not None and y_time > x_time:
            return high, low, x_level, y_level, x_time, y_time, y_time - x_time
        search_index = x_index + 1


def main():
    ch3_path = DATA_DIR / "mso3034_ch3_waveform.csv"
    ch4_path = DATA_DIR / "mso3034_ch4_waveform.csv"
    ch3_time, ch3_voltage = load_waveform(ch3_path)
    ch4_time, ch4_voltage = load_waveform(ch4_path)

    measurement_error = None
    ch4_smoothed = smooth(ch4_voltage, SMOOTHING_SAMPLES)
    try:
        high, low, x_level, y_level, x_time, y_time, fall_time = measure_fall_time(
            ch4_time, ch4_smoothed
        )
        print(f"Channel 4 high level: {high:.6g} V")
        print(f"Channel 4 low level:  {low:.6g} V")
        print(f"{X_PERCENT:.0f}% crossing: {x_time:.9g} s")
        print(f"{Y_PERCENT:.0f}% crossing: {y_time:.9g} s")
        print(f"Fall time ({X_PERCENT:.0f}% to {Y_PERCENT:.0f}%): {fall_time:.9g} s")
    except ValueError as exc:
        measurement_error = str(exc)
        print(f"Fall-time measurement unavailable: {measurement_error}")

    plt.figure(figsize=(11, 6))
    plt.plot(ch3_time, ch3_voltage, label="Channel 3")
    plt.plot(ch4_time, ch4_voltage, color="tab:orange", alpha=0.25, label="Channel 4 raw")
    plt.plot(ch4_time, ch4_smoothed, color="tab:orange", label=f"Channel 4 smoothed ({SMOOTHING_SAMPLES})")
    if measurement_error is None:
        plt.axhline(x_level, color="tab:red", linestyle="--", alpha=0.7, label="CH4 80%")
        plt.axhline(y_level, color="tab:green", linestyle="--", alpha=0.7, label="CH4 20%")
        plt.axvline(x_time, color="tab:red", linestyle=":", alpha=0.7)
        plt.axvline(y_time, color="tab:green", linestyle=":", alpha=0.7)
    plt.xlabel("Time (s)")
    plt.ylabel("Voltage (V)")
    title = "MSO3034 Waveforms"
    if measurement_error is None:
        title += f" — CH4 fall time: {fall_time:.6g} s"
    else:
        title += " — CH4 fall time unavailable"
    plt.title(title)
    plt.grid(True, alpha=0.3)
    plt.legend(loc="upper right")
    plt.tight_layout()
    plt.show()


if __name__ == "__main__":
    main()
