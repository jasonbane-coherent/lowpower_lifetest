# Offline Zaber stage test bundle

This folder is a self-contained Windows bundle for running the Zaber stage test without internet access.

## On the offline computer

1. Copy this entire `zaber_requirements` folder to the computer.
2. Run `setup_offline.ps1` from PowerShell. It installs the bundled Python runtime and the local `zaber-motion` wheel.
3. Open a new PowerShell window and run:

```powershell
python ..\zaber_stage_test.py --port COM5
```

Replace `COM5` with the Zaber USB serial port. Add `--home` only when it is safe for the stage to home. Movement is opt-in:

```powershell
python ..\zaber_stage_test.py --port COM5 --home --move-absolute 10
```

To inspect all three rails on the shared USB chain without moving anything:

```powershell
python .\zaber_stage_test.py --port COM5 --list
```

The listing reports each device address, model, serial number, axis, current position in millimetres, and homed state.

The bundle targets Windows 64-bit and Python 3.13. The Zaber Motion Library uses the Zaber ASCII protocol over the stage's USB serial connection.
