import os
import csv
from datetime import datetime, timezone
import pyvisa


WAVEFORM_COUNT = 10

# Initialize the VISA resource manager
# Use the native VISA backend (TekVISA or NI-VISA).
rm = pyvisa.ResourceManager()

# Connect to the MSO3034 over USB.
resource_str = os.getenv(
    "SCOPE_RESOURCE",
    "USB0::0x0699::0x0423::C030202::INSTR",
)
scope = None

try:
  resources = [resource_str]

  for candidate in resources:
    print(f"Testing connection to: {candidate}")
    try:
      candidate_scope = rm.open_resource(candidate, open_timeout=10000)
      candidate_scope.timeout = 10000
      candidate_scope.read_termination = "\n"
      candidate_scope.write_termination = "\n"
      idn = candidate_scope.query("*IDN?").strip()
      print(f"  Connected: {idn}")
      if "MSO3034" in idn.upper():
        scope = candidate_scope
        print("MSO3034 USB connection test passed.")

        # Acquire and average ten triggered waveforms before downloading data.
        scope.timeout = 60000
        scope.write("ACQuire:MODe AVErage")
        scope.write(f"ACQuire:NUMAVg {WAVEFORM_COUNT}")
        scope.write("ACQuire:STOPAfter SEQuence")
        scope.write("ACQuire:STATE RUN")
        scope.query("*OPC?")
        print(f"Acquisition complete: averaged {WAVEFORM_COUNT} waveforms.")

        # Request one display snapshot and save the returned PNG locally.
        scope.write("SAVe:IMAGe:FILEFormat PNG")
        scope.write("SAVe:IMAGe:INKSaver OFF")
        scope.read_termination = None
        scope.set_visa_attribute(pyvisa.constants.VI_ATTR_TERMCHAR_EN, False)
        scope.write("HARDCopy STARt")
        image_data = scope.read_raw()
        if b"IEND" not in image_data:
          raise RuntimeError("Screenshot transfer ended before a complete PNG was received.")
        snapshot_path = os.path.join(os.path.dirname(__file__), "mso3034_snapshot.png")
        with open(snapshot_path, "wb") as snapshot_file:
          snapshot_file.write(image_data)
        print(f"Snapshot saved to: {snapshot_path}")

        # Timestamp the start of the shared waveform acquisition/download.
        acquisition_timestamp = datetime.now(timezone.utc).isoformat()

        # Download Channel 3 and Channel 4 waveform samples.
        for channel in (3, 4):
          scope.write(f"DATa:SOUrce CH{channel}")
          scope.write("DATa:ENCdg RIBinary")
          scope.write("DATa:WIDth 1")
          scope.write("DATa:STARt 1")
          scope.write("DATa:STOP 5000000")

          xzero = float(scope.query("WFMOutpre:XZEro?"))
          xincr = float(scope.query("WFMOutpre:XINcr?"))
          ymult = float(scope.query("WFMOutpre:YMUlt?"))
          yzero = float(scope.query("WFMOutpre:YZEro?"))
          yoff = float(scope.query("WFMOutpre:YOFf?"))
          samples = scope.query_binary_values(
              "CURVe?", datatype="b", container=list, header_fmt="ieee"
          )
          waveform_path = os.path.join(
              os.path.dirname(__file__), f"mso3034_ch{channel}_waveform.csv"
          )
          with open(waveform_path, "w", newline="") as waveform_file:
            writer = csv.writer(waveform_file)
            writer.writerow(["# acquisition_timestamp_utc", acquisition_timestamp])
            writer.writerow(["# channel", f"CH{channel}"])
            writer.writerow(["# waveform_count", WAVEFORM_COUNT])
            writer.writerow(["# acquisition_mode", "AVERAGE"])
            writer.writerow(["# time_resolution_s_per_sample", xincr])
            writer.writerow(["# voltage_resolution_V_per_code", ymult])
            writer.writerow(["sample", "time_s", "voltage_V"])
            for index, raw_value in enumerate(samples):
              time_s = xzero + index * xincr
              voltage_v = (raw_value - yoff) * ymult + yzero
              writer.writerow([index + 1, time_s, voltage_v])
          print(f"Channel {channel} waveform saved to: {waveform_path} ({len(samples)} samples)")
        break
      candidate_scope.close()
    except Exception as exc:
      print(f"  Could not query device: {exc}")

  if scope is None:
    raise RuntimeError("No connected USB instrument identified as MSO3034.")

finally:
  # Always close the connection cleanly
  if scope is not None:
    scope.close()
  rm.close()
