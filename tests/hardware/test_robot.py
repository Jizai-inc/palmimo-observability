"""Telemetry from a real robot. Put it on the floor, then run on the robot:

    uv run --extra sdk --with "palmimo-sdk[hardware]==0.1.5" pytest -m hardware

Add --walk, --display or --speaker for those checks. Tests run in file order;
sleep and wake are last because waking can fail if the head catches on the torso plate.
"""

import asyncio
import threading
import time

import pytest
from palmimo_sdk import MotionCancelled, NeckYawDegrees, WakeAbortedError

from palmimo_observability import InstrumentedToolSet, emit_app_event, span

from .conftest import RobotSession

pytestmark = pytest.mark.hardware

SERVO_FAULT_EVENTS = {
    "palmimo.hardware.error_detected",
    "palmimo.hardware.motor_silent",
    "palmimo.hardware.communication_failed",
}


def tools(session: RobotSession) -> InstrumentedToolSet:
    return InstrumentedToolSet(session.robot, tracer_provider=session.telemetry.tracer_provider)


# --- connection and motion ------------------------------------------------------------


def test_connect_records_connect_and_wake(robot_session: RobotSession) -> None:
    outcomes = {(s.name, s.attributes.get("palmimo.outcome")) for s in robot_session.startup_spans}
    assert {("palmimo.connect", "completed"), ("palmimo.wake", "completed")} <= outcomes

    states = [
        r.log_record.attributes.get("palmimo.connection.state")
        for r in robot_session.startup_events
        if r.log_record.event_name == "palmimo.hardware.connection_changed"
    ]
    assert states == ["connected"]


def test_nod_records_one_motion_span(robot_session: RobotSession) -> None:
    assert robot_session.robot.nod()
    robot_session.robot.run(seconds=1)
    robot_session.robot.run(seconds=1)  # two run() calls, one motion
    robot_session.robot.return_to_neutral()  # stop() then IDLE frames close it
    (nod,) = robot_session.spans("palmimo.motion")
    assert nod.attributes["palmimo.motion.name"] == "nod"
    assert nod.attributes["palmimo.outcome"] == "completed"


def test_look_records_a_gaze_event(robot_session: RobotSession) -> None:
    robot_session.robot.look(yaw=NeckYawDegrees(20))
    robot_session.robot.run(seconds=1)
    robot_session.robot.look()
    robot_session.robot.run(seconds=1)
    assert robot_session.events("palmimo.gaze.target_set")


def test_walk_records_motion_changes(robot_session: RobotSession, request: pytest.FixtureRequest) -> None:
    if not request.config.getoption("--walk"):
        pytest.skip("pass --walk to walk forward (needs about 30 cm of clear floor)")
    robot_session.robot.forward()
    robot_session.robot.run(seconds=2)
    robot_session.robot.return_to_neutral()
    assert robot_session.outcomes("palmimo.motion") == ["completed"]
    assert robot_session.events("palmimo.motion.changed")


def test_cancelled_dance_is_cancelled(robot_session: RobotSession) -> None:
    threading.Timer(1.5, robot_session.robot.cancel).start()
    with pytest.raises(MotionCancelled):
        robot_session.robot.perform_dance()
    robot_session.robot.return_to_neutral()

    (dance,) = robot_session.spans("palmimo.perform_dance")
    assert dance.attributes["palmimo.outcome"] == "cancelled"
    assert "palmimo.motion.cancel_requested" in [e.name for e in dance.events]


def test_limp_neck_yaw_records_span_and_events(robot_session: RobotSession) -> None:
    with robot_session.robot.limp(["neck_yaw"]):  # yaw carries no load, so the head does not drop
        time.sleep(2)

    assert robot_session.outcomes("palmimo.limp") == ["completed"]
    active = [
        r.log_record.attributes["palmimo.limp.active"] for r in robot_session.events("palmimo.hardware.limp_changed")
    ]
    assert active == [True, False]


# --- agent tools ------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tool_call_completed(robot_session: RobotSession) -> None:
    result = await tools(robot_session).call("wave", {}, tool_call_id="hardware-test")

    assert not result.is_error
    (call,) = robot_session.spans("execute_tool wave")
    assert call.attributes["palmimo.outcome"] == "completed"
    assert call.attributes["gen_ai.tool.call.id"] == "hardware-test"
    assert call.attributes["palmimo.servo.bus_connected"] is True


@pytest.mark.asyncio
async def test_unknown_tool_is_rejected(robot_session: RobotSession) -> None:
    await tools(robot_session).call("fly", {})
    (call,) = robot_session.spans("execute_tool")
    assert (call.attributes["palmimo.outcome"], call.attributes["error.type"]) == ("rejected", "unknown_tool")


@pytest.mark.asyncio
async def test_invalid_arguments_are_rejected(robot_session: RobotSession) -> None:
    await tools(robot_session).call("look", "{not json")
    (call,) = robot_session.spans("execute_tool look")
    assert (call.attributes["palmimo.outcome"], call.attributes["error.type"]) == ("rejected", "invalid_arguments")


@pytest.mark.asyncio
async def test_cancelled_tool_is_cancelled(robot_session: RobotSession) -> None:
    toolset = tools(robot_session)
    task = asyncio.create_task(toolset.call("dance", {}))
    await asyncio.sleep(1.0)
    await toolset.cancel_running()
    await task

    (call,) = robot_session.spans("execute_tool dance")
    assert call.attributes["palmimo.outcome"] == "cancelled"
    assert "palmimo.tool.cancel_requested" in [e.name for e in call.events]


# --- face and speaker -------------------------------------------------------------------


def test_face_expression(robot_session: RobotSession, request: pytest.FixtureRequest) -> None:
    if not request.config.getoption("--display"):
        pytest.skip("pass --display to test the face display")
    robot_session.robot.set_expression("happy", hold_ms=2000)
    assert robot_session.outcomes("palmimo.set_expression") == ["completed"]


def test_say(robot_session: RobotSession, request: pytest.FixtureRequest) -> None:
    if not request.config.getoption("--speaker"):
        pytest.skip("pass --speaker to test the speaker")
    handle = robot_session.robot.say("Telemetry check.")
    assert handle is not None
    handle.join()
    assert robot_session.outcomes("palmimo.say") == ["completed"]


# --- custom API ---------------------------------------------------------------------------


def test_custom_span_and_event_are_linked(robot_session: RobotSession) -> None:
    telemetry = robot_session.telemetry
    with span("palmimo.app.hardware_test", tracer_provider=telemetry.tracer_provider):
        emit_app_event("palmimo.app.hardware_test", logger_provider=telemetry.logger_provider)

    (parent,) = robot_session.spans("palmimo.app.hardware_test")
    (event,) = robot_session.events("palmimo.app.hardware_test")
    assert event.log_record.span_id == parent.context.span_id


# --- last: sleep and wake, then the files ---------------------------------------------------


def test_sleep_then_wake(robot_session: RobotSession) -> None:
    """Checks the telemetry, not the robot: a wake the robot aborts must be recorded as failed."""
    robot_session.robot.sleep()
    try:
        robot_session.robot.wake()
    except WakeAbortedError:  # the head caught on the torso plate: a robot issue, see the SDK message
        expected_wake = ("failed", "WakeAbortedError")
    else:
        expected_wake = ("completed", None)

    assert robot_session.outcomes("palmimo.sleep") == ["completed"]
    (wake,) = robot_session.spans("palmimo.wake")
    assert (wake.attributes.get("palmimo.outcome"), wake.attributes.get("error.type")) == expected_wake


def test_files_hold_linked_otlp_records(robot_session: RobotSession) -> None:
    spans, events = robot_session.file_records()

    assert spans and events
    trace_ids = {s["traceId"] for s in spans}
    assert all(e["traceId"] in trace_ids for e in events if e.get("traceId"))
    text = (robot_session.output_dir / "traces.jsonl").read_text() + (
        robot_session.output_dir / "logs.jsonl"
    ).read_text()
    assert "Traceback" not in text and "exception.message" not in text


def test_no_servo_faults_reported(robot_session: RobotSession) -> None:
    _, events = robot_session.file_records()
    faults = [e.get("eventName") for e in events if e.get("eventName") in SERVO_FAULT_EVENTS]
    assert faults == [], "a servo reported a fault: check the robot, not the library"
