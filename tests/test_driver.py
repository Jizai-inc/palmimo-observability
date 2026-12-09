"""Step 5a: servo events from the driver, observed without extra bus reads."""

from collections import Counter
from pathlib import Path
from typing import Any

import pytest
from opentelemetry.sdk._logs import LoggerProvider, ReadableLogRecord
from opentelemetry.sdk._logs.export import InMemoryLogRecordExporter
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from palmimo_sdk import DynamixelDriver, HardwareErrorRead
from palmimo_sdk._flight_recorder import AxisSample, ServoFlightRecorder  # no public way to write a dump

from palmimo_observability import InstrumentedDynamixelDriver, InstrumentedPalmimo, ServoDriverTelemetry, _throttle
from palmimo_observability._incident import read_dump

from .fakes import ScriptedDriver

SECRET_PATH = "/home/alice/private/serial-port"


class InstrumentedScriptedDriver(ServoDriverTelemetry, ScriptedDriver):
    pass


@pytest.fixture
def bus(logger_provider: LoggerProvider) -> InstrumentedScriptedDriver:
    driver = InstrumentedScriptedDriver(logger_provider=logger_provider)
    driver.connect()
    return driver


def events(exporter: InMemoryLogRecordExporter, name: str) -> list[ReadableLogRecord]:
    return [r for r in exporter.get_finished_logs() if r.log_record.event_name == name]


def attrs_of(record: ReadableLogRecord) -> dict[str, Any]:
    return dict(record.log_record.attributes or {})


# --- error_detected ------------------------------------------------------------


def test_preexisting_latch_is_reported_once(
    bus: InstrumentedScriptedDriver, log_exporter: InMemoryLogRecordExporter
) -> None:
    bus.bits = {"leg_2_yaw": 0x20}  # latched before this connection
    for _ in range(3):
        bus.read_hardware_errors()

    (record,) = events(log_exporter, "palmimo.hardware.error_detected")
    assert record.log_record.severity_text == "ERROR"
    assert attrs_of(record) == {
        "hw.id": "leg_2_yaw",
        "hw.type": "servo",
        "palmimo.hardware.error_bits": 0x20,
        "palmimo.hardware.error_names": ("Overload",),
        "palmimo.hardware.preexisting": True,
    }


def test_new_and_cleared_bits(bus: InstrumentedScriptedDriver, log_exporter: InMemoryLogRecordExporter) -> None:
    bus.read_hardware_errors()  # baseline: all clear
    bus.bits = {"leg_5_pitch2": 0x04}
    bus.read_hardware_errors()
    bus.read_hardware_errors()  # unchanged: nothing
    bus.bits = {}
    bus.read_hardware_errors()

    new, cleared = events(log_exporter, "palmimo.hardware.error_detected")
    assert attrs_of(new)["palmimo.hardware.error_names"] == ("Overheating",)
    assert attrs_of(new)["palmimo.hardware.error_bits.previous"] == 0
    assert "palmimo.hardware.preexisting" not in attrs_of(new)
    assert (new.log_record.severity_text, cleared.log_record.severity_text) == ("ERROR", "INFO")
    assert attrs_of(cleared)["palmimo.hardware.error_bits"] == 0
    assert "palmimo.hardware.error_names" not in attrs_of(cleared)


def test_reconnect_takes_a_new_baseline(
    bus: InstrumentedScriptedDriver, log_exporter: InMemoryLogRecordExporter
) -> None:
    bus.bits = {"neck_yaw": 0x01}
    bus.read_hardware_errors()
    bus.disconnect()
    bus.connect()
    bus.read_hardware_errors()

    records = events(log_exporter, "palmimo.hardware.error_detected")
    assert [attrs_of(r)["palmimo.hardware.preexisting"] for r in records] == [True, True]


# --- motor_silent ----------------------------------------------------------------


def test_silent_motor_reported_once_until_it_answers(
    bus: InstrumentedScriptedDriver, log_exporter: InMemoryLogRecordExporter, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = {"now": 1000.0}
    monkeypatch.setattr(_throttle.time, "monotonic", lambda: clock["now"])
    bus.silent = ("leg_1_yaw",)
    bus.read_telemetry()
    bus.read_telemetry()
    bus.read_hardware_errors()  # still silent, other operation: still one event
    bus.silent = ()
    bus.read_telemetry()  # answers again
    clock["now"] += 5.0
    bus.silent = ("leg_1_yaw",)
    bus.read_telemetry()  # silent again: new event

    records = events(log_exporter, "palmimo.hardware.motor_silent")
    assert [attrs_of(r)["palmimo.driver.operation"] for r in records] == ["read_telemetry", "read_telemetry"]
    assert attrs_of(records[0])["hw.id"] == "leg_1_yaw"
    assert records[0].log_record.severity_text == "WARN"


def test_flapping_motor_is_rate_limited_per_motor(
    bus: InstrumentedScriptedDriver, log_exporter: InMemoryLogRecordExporter, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = {"now": 1000.0}
    monkeypatch.setattr(_throttle.time, "monotonic", lambda: clock["now"])

    for _ in range(10):  # a flaky cable: silent, answers, silent, ... every sweep
        bus.silent = ("leg_1_yaw",)
        bus.read_telemetry()
        bus.silent = ()
        bus.read_telemetry()
        clock["now"] += 0.1
    bus.silent = ("leg_2_yaw",)  # another motor has its own limit
    bus.read_telemetry()
    clock["now"] += 5.0
    bus.silent = ("leg_1_yaw",)
    bus.read_telemetry()

    records = events(log_exporter, "palmimo.hardware.motor_silent")
    assert [(attrs_of(r)["hw.id"], attrs_of(r)["palmimo.driver.silence_count"]) for r in records] == [
        ("leg_1_yaw", 1),
        ("leg_2_yaw", 1),
        ("leg_1_yaw", 10),  # 9 dropped + this one
    ]


# --- communication_failed --------------------------------------------------------


def test_failure_is_reraised_and_rate_limited(
    bus: InstrumentedScriptedDriver, log_exporter: InMemoryLogRecordExporter, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = {"now": 1000.0}
    monkeypatch.setattr(_throttle.time, "monotonic", lambda: clock["now"])
    error = OSError(f"could not open {SECRET_PATH}")
    bus.fail_with = error

    for _ in range(4):
        with pytest.raises(OSError) as raised:
            bus.read_telemetry()
        assert raised.value is error  # the same exception object reaches the caller
        clock["now"] += 1.0
    clock["now"] += 5.0
    with pytest.raises(OSError):
        bus.read_telemetry()

    first, second = events(log_exporter, "palmimo.hardware.communication_failed")
    assert attrs_of(first) == {
        "palmimo.driver.operation": "read_telemetry",
        "error.type": "OSError",
        "palmimo.driver.failure_count": 1,
    }
    assert attrs_of(second)["palmimo.driver.failure_count"] == 4  # 3 suppressed + this one
    assert not any(SECRET_PATH in str(v) for r in (first, second) for v in attrs_of(r).values())


@pytest.mark.parametrize("error", [NotImplementedError(), KeyError("Hardware_Error_Status")])
def test_missing_capability_is_not_a_bus_failure(
    bus: InstrumentedScriptedDriver, log_exporter: InMemoryLogRecordExporter, error: Exception
) -> None:
    bus.fail_with = error  # the SDK's flight recorder reads both as "this driver can't do that"
    with pytest.raises(type(error)) as raised:
        bus.read_hardware_errors()
    assert raised.value is error
    assert events(log_exporter, "palmimo.hardware.communication_failed") == []


def test_unsent_request_is_a_communication_failure(
    bus: InstrumentedScriptedDriver, log_exporter: InMemoryLogRecordExporter, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = {"now": 1000.0}
    monkeypatch.setattr(_throttle.time, "monotonic", lambda: clock["now"])
    bus.send_fails = True  # a loose cable: no motor is asked and nothing raises

    read = bus.read_hardware_errors()
    bus.read_hardware_errors()  # same operation inside 5 s: counted, not reported
    clock["now"] += 5.0
    bus.read_hardware_errors()
    bus.read_telemetry()  # another operation has its own limit

    assert read.unreached and not read.errors  # the SDK's answer is unchanged
    records = events(log_exporter, "palmimo.hardware.communication_failed")
    assert [
        (attrs_of(r)["palmimo.driver.operation"], attrs_of(r)["palmimo.driver.failure_count"]) for r in records
    ] == [
        ("read_hardware_errors", 1),
        ("read_hardware_errors", 2),
        ("read_telemetry", 1),
    ]
    assert {attrs_of(r)["error.type"] for r in records} == {"unreached"}
    assert events(log_exporter, "palmimo.hardware.motor_silent") == []  # unreached is not evidence about a motor


# --- behaviour preservation ---------------------------------------------------------


def test_returns_the_object_super_returned(bus: InstrumentedScriptedDriver, monkeypatch: pytest.MonkeyPatch) -> None:
    sentinel = HardwareErrorRead(errors={"leg_1_yaw": 0})
    monkeypatch.setattr(ScriptedDriver, "read_hardware_errors", lambda self, motors=None: sentinel)
    assert bus.read_hardware_errors() is sentinel


def fast_robot(
    driver: ScriptedDriver, tracer_provider: TracerProvider, logger_provider: LoggerProvider
) -> InstrumentedPalmimo:
    """A connected-capable robot with a frame clock: the guards poll on frame count, not wall time."""
    clock = {"t": 0.0}

    def tick(_positions: dict[str, int]) -> None:
        clock["t"] += 1 / 60

    return InstrumentedPalmimo(
        driver=driver,
        auto_wake=False,  # public option: no 1.5 s wake glide
        thermal_clock=lambda: clock["t"],  # public test hook for the guards' timers
        on_step=tick,
        tracer_provider=tracer_provider,
        logger_provider=logger_provider,
    )


def test_no_extra_driver_calls_during_a_motion(
    tracer_provider: TracerProvider, logger_provider: LoggerProvider
) -> None:
    def calls_during_motion(driver: ScriptedDriver) -> Counter[str]:
        robot = fast_robot(driver, tracer_provider, logger_provider)
        robot.connect()
        driver.calls.clear()
        robot.forward()
        robot.step_n(120)  # two seconds of frames, not paced to wall time
        return Counter(driver.calls)  # no disconnect(): the SDK's takes ~2.6 s and a fake bus holds nothing

    plain = calls_during_motion(ScriptedDriver())
    instrumented = calls_during_motion(InstrumentedScriptedDriver(logger_provider=logger_provider))
    assert instrumented == plain
    assert plain["write_positions"] == 120
    assert plain["read_telemetry"] > 0 and plain["read_hardware_errors"] > 0


def test_position_difference_names_the_motion_the_facade_is_running(
    tracer_provider: TracerProvider, logger_provider: LoggerProvider, meter_provider: MeterProvider, metric_reader
) -> None:
    driver = InstrumentedScriptedDriver(logger_provider=logger_provider, meter_provider=meter_provider)
    robot = fast_robot(driver, tracer_provider, logger_provider)
    robot.connect()
    robot.forward()
    robot.step_n(120)

    data = metric_reader.get_metrics_data()
    names = {
        dict(point.attributes).get("palmimo.motion.name")
        for resource in data.resource_metrics
        for scope in resource.scope_metrics
        for metric in scope.metrics
        if metric.name == "palmimo.servo.position_difference"
        for point in metric.data.data_points
    }
    assert names == {"forward"}


def test_driver_events_join_the_motion_span(
    tracer_provider: TracerProvider,
    logger_provider: LoggerProvider,
    span_exporter: InMemorySpanExporter,
    log_exporter: InMemoryLogRecordExporter,
) -> None:
    driver = InstrumentedScriptedDriver(logger_provider=logger_provider)
    robot = fast_robot(driver, tracer_provider, logger_provider)
    robot.connect()
    driver.silent = ("leg_4_yaw",)  # the guards' next sweep inside run() sees it
    robot.forward()
    robot.run(steps=10)
    robot.stop()
    robot.step()  # closes the motion span

    (motion_span,) = [s for s in span_exporter.get_finished_spans() if s.name == "palmimo.motion"]
    (record,) = events(log_exporter, "palmimo.hardware.motor_silent")
    assert record.log_record.trace_id == motion_span.context.trace_id
    assert record.log_record.span_id == motion_span.context.span_id


# --- the real DynamixelDriver -------------------------------------------------------


def test_instrumented_dynamixel_driver_wraps_the_real_methods(
    logger_provider: LoggerProvider, log_exporter: InMemoryLogRecordExporter, monkeypatch: pytest.MonkeyPatch
) -> None:
    read = HardwareErrorRead(errors={"leg_1_yaw": 0x01})
    monkeypatch.setattr(DynamixelDriver, "read_hardware_errors", lambda self, motors=None: read)

    driver = InstrumentedDynamixelDriver(port="/dev/null", logger_provider=logger_provider)  # no connect needed

    assert driver.read_hardware_errors() is read
    assert InstrumentedDynamixelDriver.__mro__.index(ServoDriverTelemetry) < InstrumentedDynamixelDriver.__mro__.index(
        DynamixelDriver
    )
    (record,) = events(log_exporter, "palmimo.hardware.error_detected")
    assert attrs_of(record)["palmimo.hardware.error_names"] == ("InputVoltage",)


def test_incident_dump_by_the_sdks_own_recorder_is_summarized(tmp_path: Path) -> None:
    clock = {"t": 0.0}
    recorder = ServoFlightRecorder(tmp_path, clock=lambda: clock["t"], post_s=0.1, post_max_s=0.2)
    recorder.observe_hardware_errors(0.0, HardwareErrorRead(errors={"leg_1_yaw": 0}), "forward")  # baseline
    for step, (current, motion) in enumerate([(100, "forward"), (-700, "forward"), (300, "wave")], start=1):
        axes = {
            "leg_1_yaw": AxisSample(current=current, position=2048, goal=2048, temperature=40, voltage=7.2),
            "leg_2_yaw": AxisSample(current=50, position=2048, goal=2048, temperature=40, voltage=7.4),
        }
        recorder.capture_fast(step / 30, motion, axes)
    recorder.observe_hardware_errors(0.1, HardwareErrorRead(errors={"leg_1_yaw": 0x20}), "wave")
    clock["t"] = 0.5
    path = recorder.flush()
    assert path is not None

    dump = read_dump(path)

    assert dump.attributes["palmimo.incident.current_max"] == 700
    assert dump.attributes["palmimo.incident.current_max_motor"] == "leg_1_yaw"
    assert dump.attributes["palmimo.incident.current_total_max"] == 750
    assert dump.attributes["palmimo.incident.voltage_min"] == 7.2
    assert dump.attributes["palmimo.motion.name"] == "forward"
    assert dump.attributes["palmimo.incident.motion_next"] == "wave"
    assert dump.timestamp_ns is not None
