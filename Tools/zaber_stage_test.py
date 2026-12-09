"""Safe terminal test for connecting to and optionally moving the stage."""
from __future__ import annotations
import argparse
from zaber_stage import ZaberStage


def main() -> int:
    parser = argparse.ArgumentParser(description="Connect to and test a Zaber linear stage")
    parser.add_argument("--port", required=True, help="Windows serial port, for example COM5")
    parser.add_argument("--device", type=int, default=1)
    parser.add_argument("--axis", type=int, default=1)
    parser.add_argument("--home", action="store_true", help="Home before reporting position")
    parser.add_argument("--move-absolute", type=float, metavar="MM")
    parser.add_argument("--move-relative", type=float, metavar="MM")
    parser.add_argument("--list", action="store_true", help="List every device and axis; do not move")
    args = parser.parse_args()
    if args.move_absolute is not None and args.move_relative is not None:
        parser.error("choose only one of --move-absolute or --move-relative")
    with ZaberStage(args.port, args.device, args.axis) as stage:
        if args.list:
            for item in stage.list_devices():
                print(f"Device {item['device']}: {item['model']} (serial {item['serial']})")
                for axis in item["axes"]:
                    position = axis["position_mm"]
                    position_text = f"{position:.6f} mm" if position is not None else axis["position_error"]
                    print(f"  Axis {axis['axis']}: position={position_text}, homed={axis['homed']}")
            return 0
        print(f"Connected: {stage.identify()}")
        print(f"Homed: {stage.is_homed()}")
        if args.home:
            print("Homing...")
            stage.home()
        if args.move_absolute is not None:
            print(f"Moving absolute to {args.move_absolute:g} mm...")
            stage.move_absolute_mm(args.move_absolute)
        elif args.move_relative is not None:
            print(f"Moving relative by {args.move_relative:g} mm...")
            stage.move_relative_mm(args.move_relative)
        print(f"Position: {stage.position_mm():.6f} mm")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
