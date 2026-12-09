"""Record a short session on the real robot and keep the telemetry files.

For checks a person has to do: watch the motions, turn the head, pull a cable.
The automated checks are the hardware tests (tests/hardware).

    uv run --extra sdk --with "palmimo-sdk[hardware]==0.1.5" python scripts/record_session.py --hold 30

--hold keeps the robot connected and idle for that many seconds, so you can unplug a
servo cable (expect palmimo.hardware.motor_silent) or the USB cable (expect
palmimo.hardware.communication_failed) while it records.
"""

import argparse
import asyncio
import time
from pathlib import Path

from palmimo_sdk import NeckYawDegrees

from palmimo_observability import InstrumentedDynamixelDriver, InstrumentedPalmimo, InstrumentedToolSet
from palmimo_observability.sdk import LocalFiles, configure, default_output_dir


def record(robot: InstrumentedPalmimo, *, walk: bool, hold: float) -> None:
    print("connect (wakes the robot)")
    robot.connect()

    print("nod, look left, look centre")
    robot.nod()
    robot.run(seconds=2)
    robot.look(yaw=NeckYawDegrees(20))
    robot.run(seconds=1)
    robot.look()
    robot.run(seconds=1)

    if walk:
        print("walk forward for 2 seconds")
        robot.forward()
        robot.run(seconds=2)
        robot.return_to_neutral()

    print("tool call: wave")
    asyncio.run(InstrumentedToolSet(robot).call("wave", {}, tool_call_id="record-session"))

    if hold:
        print(f"holding for {hold:g} seconds: pull a cable or move the head now")
        robot.run(seconds=hold)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--port", help="servo bus port; detected automatically if omitted")
    parser.add_argument("--walk", action="store_true", help="also walk forward for 2 seconds")
    parser.add_argument("--hold", type=float, default=0, help="stay connected and idle for this many seconds")
    parser.add_argument("--output-dir", type=Path, help="default: a new folder under the telemetry directory")
    args = parser.parse_args()

    output_dir = args.output_dir or default_output_dir() / time.strftime("session-%Y%m%d-%H%M%S")
    telemetry = configure(service_name="palmimo-record-session", to=LocalFiles(output_dir=output_dir), set_global=True)
    robot = InstrumentedPalmimo(driver=InstrumentedDynamixelDriver(port=args.port))
    try:
        record(robot, walk=args.walk, hold=args.hold)
    finally:
        print("disconnect (parks the robot)")
        robot.disconnect()
        telemetry.shutdown()
        print(f"Files: {output_dir}")


if __name__ == "__main__":
    main()
