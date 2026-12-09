"""Step 4: safety and motion events from InstrumentedPalmimo.

The compute-only robot never trips or overheats on its own, so tests replace the
facade's cached read-only properties (the same values the observer reads) or record
trips into the SDK's own trip log.
"""

import json
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from opentelemetry.sdk._logs import LoggerProvider, ReadableLogRecord
from opentelemetry.sdk._logs.export import InMemoryLogRecordExporter
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode
from palmimo_sdk import MotionCancelled, NeckPitchDegrees, NeckThermalState, NeckYawDegrees, OverloadTrip, RailTrip

from palmimo_observability import InstrumentedPalmimo, _incident, _throttle
from palmimo_observability.sdk import LocalFiles, configure

from .fakes import FakeDriver

SECRET = "secret-detail-41b2"


@dataclass
class Cached:
    """Stand-in values for the facade's cached safety properties."""

    thermal: NeckThermalState = NeckThermalState.NORMAL
    lock: bool = False
    incident: Path | None = None
    temperature: float | None = 41.0
    extra: dict[str, Any] = field(default_factory=dict)


@pytest.fixture
def cached(monkeypatch: pytest.MonkeyPatch) -> Cached:
    values = Cached()
    monkeypatch.setattr(InstrumentedPalmimo, "neck_thermal_state", property(lambda _: values.thermal))
    monkeypatch.setattr(InstrumentedPalmimo, "neck_lock_active", property(lambda _: values.lock))
    monkeypatch.setattr(InstrumentedPalmimo, "last_incident_path", property(lambda _: values.incident))
    monkeypatch.setattr(InstrumentedPalmimo, "neck_temperature_c", property(lambda _: values.temperature))
    return values


@pytest.fixture
def robot(tracer_provider: TracerProvider, logger_provider: LoggerProvider) -> InstrumentedPalmimo:
    return InstrumentedPalmimo(tracer_provider=tracer_provider, logger_provider=logger_provider)


def events(exporter: InMemoryLogRecordExporter, name: str | None = None) -> list[ReadableLogRecord]:
    records = exporter.get_finished_logs()
    return [r for r in records if name is None or r.log_record.event_name == name]


def attrs_of(record: ReadableLogRecord) -> dict[str, Any]:
    return dict(record.log_record.attributes or {})


def overload_trip(motor: str = "leg_3_pitch1", motion: str = "wave") -> OverloadTrip:
    return OverloadTrip(motor=motor, current=1240, threshold=1200, samples=3, motion=motion, channel="leg")


# --- trips -------------------------------------------------------------------


def test_overload_trip_is_reported_once(robot: InstrumentedPalmimo, log_exporter: InMemoryLogRecordExporter) -> None:
    robot.step()  # baseline
    robot._leg_safety.overload_trips.record(overload_trip())
    robot.step()
    robot.step()  # same trip object: no second event

    (record,) = events(log_exporter, "palmimo.hardware.overload_trip")
    assert record.log_record.severity_text == "ERROR"
    assert record.log_record.timestamp is not None
    assert attrs_of(record) == {
        "hw.id": "leg_3_pitch1",
        "hw.type": "servo",
        "palmimo.overload.channel": "leg",
        "palmimo.overload.current_raw": 1240,
        "palmimo.overload.threshold_raw": 1200,
        "palmimo.overload.samples": 3,
        "palmimo.motion.name": "wave",
    }


def test_rail_trip_is_reported(robot: InstrumentedPalmimo, log_exporter: InMemoryLogRecordExporter) -> None:
    robot.step()
    robot._leg_safety.rail_trips.record(RailTrip(voltage=3.62, motor="leg_1_yaw", threshold=3.8, samples=6, motion=""))
    robot.step()

    (record,) = events(log_exporter, "palmimo.hardware.rail_trip")
    assert attrs_of(record)["palmimo.rail.voltage"] == pytest.approx(3.62)
    assert "palmimo.motion.name" not in attrs_of(record)  # empty motion is dropped


def test_trip_from_before_the_first_frame_is_not_reported(
    robot: InstrumentedPalmimo, log_exporter: InMemoryLogRecordExporter
) -> None:
    robot._leg_safety.overload_trips.record(overload_trip())  # e.g. kept from a previous session
    robot.step()
    robot.step()

    assert events(log_exporter, "palmimo.hardware.overload_trip") == []


def test_trip_during_run_joins_and_closes_the_motion_span(
    tracer_provider: TracerProvider,
    logger_provider: LoggerProvider,
    span_exporter: InMemorySpanExporter,
    log_exporter: InMemoryLogRecordExporter,
) -> None:
    frames = {"n": 0}

    def on_step(_positions: dict[str, int]) -> None:  # runs inside step(), as the SDK's guards do
        frames["n"] += 1
        if frames["n"] == 3:
            robot._leg_safety.overload_trips.record(overload_trip())

    robot = InstrumentedPalmimo(on_step=on_step, tracer_provider=tracer_provider, logger_provider=logger_provider)
    robot.wave()
    robot.run(steps=5)

    motion_span = span_exporter.get_finished_spans()[0]
    (record,) = events(log_exporter, "palmimo.hardware.overload_trip")
    assert record.log_record.trace_id == motion_span.context.trace_id
    assert record.log_record.span_id == motion_span.context.span_id
    assert [e.name for e in motion_span.events] == ["palmimo.motion.overload_trip"]
    assert motion_span.attributes["palmimo.outcome"] == "tripped"
    assert motion_span.attributes["error.type"] == "overload_trip"
    assert motion_span.status.status_code is StatusCode.ERROR


# --- thermal, lock, incidents --------------------------------------------------


def test_thermal_transitions_have_severity_by_target_state(
    robot: InstrumentedPalmimo, log_exporter: InMemoryLogRecordExporter, cached: Cached
) -> None:
    robot.step()
    for state in (NeckThermalState.WARM, NeckThermalState.HOT, NeckThermalState.WARM, NeckThermalState.UNMONITORED):
        cached.thermal = state
        robot.step()
        robot.step()  # unchanged: nothing more

    records = events(log_exporter, "palmimo.hardware.thermal_transition")
    assert [(attrs_of(r)["palmimo.state.previous"], attrs_of(r)["hw.state"]) for r in records] == [
        ("normal", "warm"),
        ("warm", "hot"),
        ("hot", "warm"),
        ("warm", "unmonitored"),
    ]
    assert [r.log_record.severity_text for r in records] == ["WARN", "ERROR", "WARN", "WARN"]
    assert attrs_of(records[1])["hw.temperature"] == 41.0


def test_neck_lock_changes(robot: InstrumentedPalmimo, log_exporter: InMemoryLogRecordExporter, cached: Cached) -> None:
    robot.step()
    cached.lock = True
    robot.step()
    cached.lock = False
    robot.step()

    records = events(log_exporter, "palmimo.hardware.neck_lock_changed")
    assert [(attrs_of(r)["palmimo.neck.lock_active"], r.log_record.severity_text) for r in records] == [
        (True, "WARN"),
        (False, "INFO"),
    ]


HEADER = {
    "kind": "header",
    "schema": "palmimo-incident/1",
    "trigger": ["leg_1_yaw"],
    "trigger_bits": {"leg_1_yaw": 0x24},
    "truncated": False,
}


def fast_row(motion: str, currents: dict[str, int | None], volts: float = 7.4, tier: str = "fast") -> dict[str, Any]:
    return {
        "kind": "sample",
        "tier": tier,
        "motion": motion,
        "axes": {name: {"current": value, "voltage": volts} for name, value in currents.items()},
    }


def write_dump(path: Path, rows: list[Any], header: dict[str, Any] = HEADER) -> Path:
    path.write_text("".join(json.dumps(line) + "\n" for line in [header, *rows]))
    return path


def report_incident(robot: InstrumentedPalmimo, cached: Cached, path: Path) -> None:
    robot.step()
    cached.incident = path
    robot.step()
    robot._obs_flush(5000)  # the dump is read on a worker thread: flush waits for it


def test_incident_reports_header_but_not_the_directory(
    robot: InstrumentedPalmimo, log_exporter: InMemoryLogRecordExporter, cached: Cached, tmp_path: Path
) -> None:
    incident = tmp_path / "private-user-dir" / "incident-20261130.jsonl"
    incident.parent.mkdir()
    write_dump(incident, [{"t": 0.0}])

    report_incident(robot, cached, incident)

    (record,) = events(log_exporter, "palmimo.hardware.incident_recorded")
    assert attrs_of(record) == {
        "palmimo.incident.file": "incident-20261130.jsonl",
        "palmimo.incident.schema": "palmimo-incident/1",
        "palmimo.incident.trigger": ("leg_1_yaw",),
        "palmimo.hardware.error_names": ("Overheating", "Overload"),  # 0x24 = bits 2 and 5
        "palmimo.incident.truncated": False,
    }


def test_incident_summarizes_the_fast_rows_of_the_window(
    robot: InstrumentedPalmimo, log_exporter: InMemoryLogRecordExporter, cached: Cached, tmp_path: Path
) -> None:
    rows = [
        fast_row("idle", {"leg_1_yaw": 10, "leg_2_yaw": 10}),
        fast_row("forward", {"leg_1_yaw": -100, "leg_2_yaw": 50}),
        fast_row("forward", {"leg_1_yaw": -300, "leg_2_yaw": 100}, volts=7.0),  # |-300| + |100| = 400, the peak
        fast_row("wave", {"leg_1_yaw": None, "leg_2_yaw": 900}),  # a missing axis: out of the total, not the maximum
        fast_row("nod", {"leg_1_yaw": 20, "leg_2_yaw": 20}),
        fast_row("ctx", {"leg_1_yaw": 5000, "leg_2_yaw": 5000}, volts=3.0, tier="context"),  # 1 Hz rows are left out
    ]
    header = HEADER | {"ts": "2026-12-01T10:00:00+00:00"}
    report_incident(robot, cached, write_dump(tmp_path / "incident-a.jsonl", rows, header=header))

    (record,) = events(log_exporter, "palmimo.hardware.incident_recorded")
    summary = {k: v for k, v in attrs_of(record).items() if k.startswith(("palmimo.incident.", "palmimo.motion."))}
    assert summary == {
        "palmimo.incident.file": "incident-a.jsonl",
        "palmimo.incident.schema": "palmimo-incident/1",
        "palmimo.incident.trigger": ("leg_1_yaw",),
        "palmimo.incident.truncated": False,
        "palmimo.incident.current_total_max": 400,
        "palmimo.incident.current_max": 900,
        "palmimo.incident.current_max_motor": "leg_2_yaw",
        "palmimo.incident.voltage_min": 7.0,
        "palmimo.motion.name": "wave",  # the row of the largest single-axis current, which has no total
        "palmimo.motion.previous": "forward",
        "palmimo.incident.motion_next": "nod",
    }
    assert record.log_record.timestamp == 1_796_119_200_000_000_000  # the trigger's time, not when it was noticed


@pytest.mark.parametrize(
    "dump",
    [
        pytest.param(lambda p: p.write_text(json.dumps(HEADER) + "\nnot json\n"), id="damaged_row"),
        pytest.param(
            lambda p: write_dump(p, [{"kind": "sample", "tier": "fast", "motion": "x"}]), id="row_without_axes"
        ),
        pytest.param(lambda p: write_dump(p, [], header=HEADER | {"schema": "palmimo-incident/2"}), id="other_schema"),
        pytest.param(lambda p: p.write_text("[]\n"), id="not_an_object"),
        pytest.param(lambda p: p.write_text(""), id="empty"),
    ],
)
def test_unreadable_dump_still_reports_the_event_without_a_summary(
    robot: InstrumentedPalmimo, log_exporter: InMemoryLogRecordExporter, cached: Cached, tmp_path: Path, dump: Any
) -> None:
    path = tmp_path / "incident-b.jsonl"
    dump(path)

    report_incident(robot, cached, path)

    (record,) = events(log_exporter, "palmimo.hardware.incident_recorded")
    assert attrs_of(record)["palmimo.incident.file"] == "incident-b.jsonl"
    assert not {k for k in attrs_of(record) if k.endswith(("current_max", "current_total_max", "voltage_min"))}


def test_unreadable_incident_still_reports_the_file_name(
    robot: InstrumentedPalmimo, log_exporter: InMemoryLogRecordExporter, cached: Cached, tmp_path: Path
) -> None:
    report_incident(robot, cached, tmp_path / "incident-missing.jsonl")

    (record,) = events(log_exporter, "palmimo.hardware.incident_recorded")
    assert attrs_of(record) == {"palmimo.incident.file": "incident-missing.jsonl"}


@pytest.mark.parametrize("operation", ["connect", "disconnect"])
def test_dump_written_inside_connect_or_disconnect_is_exported_by_shutdown(
    cached: Cached, tmp_path: Path, operation: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    dump = write_dump(tmp_path / "incident-c.jsonl", [])
    read = _incident.read_dump

    def slow_read(path: Path) -> _incident.Dump:
        time.sleep(0.3)  # a slow disk: a worker thread would still be reading when the app shuts down
        return read(path)

    monkeypatch.setattr(_incident, "read_dump", slow_read)

    class FlushingDriver(FakeDriver):
        def connect(self) -> None:
            super().connect()
            if operation == "connect":
                cached.incident = dump  # reset_for_connect() flushes the previous session's open window

        def disconnect(self) -> None:
            super().disconnect()
            if operation == "disconnect":
                cached.incident = dump  # disconnect() flushes an open window

    telemetry = configure(service_name="t", to=LocalFiles(output_dir=tmp_path / "telemetry"), forward_loggers=())
    robot = InstrumentedPalmimo(
        driver=FlushingDriver(),
        auto_wake=False,
        handle_sigterm=False,
        tracer_provider=telemetry.tracer_provider,
        logger_provider=telemetry.logger_provider,
    )
    robot.step()  # a previous frame: the reference the dump is new against
    robot.connect()
    if operation == "disconnect":
        robot.disconnect()
    telemetry.shutdown()  # no flush of the library's own in between: this is the exit path of an app

    exported = (tmp_path / "telemetry" / "logs.jsonl").read_text()
    assert exported.count("incident-c.jsonl") == 1


def test_dump_noticed_in_step_is_exported_by_shutdown_while_still_being_read(
    cached: Cached, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    read = _incident.read_dump

    def slow_read(path: Path) -> _incident.Dump:
        time.sleep(0.3)  # a slow disk: the worker is still reading when the app shuts down
        return read(path)

    monkeypatch.setattr(_incident, "read_dump", slow_read)
    telemetry = configure(service_name="t", to=LocalFiles(output_dir=tmp_path / "telemetry"))
    robot = InstrumentedPalmimo(
        handle_sigterm=False, tracer_provider=telemetry.tracer_provider, logger_provider=telemetry.logger_provider
    )
    robot.step()
    cached.incident = write_dump(tmp_path / "incident-e.jsonl", [])
    robot.step()  # notices the dump and starts reading it on a worker
    robot.disconnect()
    telemetry.shutdown()

    assert (tmp_path / "telemetry" / "logs.jsonl").read_text().count("incident-e.jsonl") == 1


def test_dump_is_reported_without_a_thread_when_none_can_start(
    robot: InstrumentedPalmimo,
    log_exporter: InMemoryLogRecordExporter,
    cached: Cached,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def no_thread(self: threading.Thread) -> None:
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(threading.Thread, "start", no_thread)
    robot.step()
    cached.incident = write_dump(tmp_path / "incident-d.jsonl", [])
    robot.step()

    (record,) = events(log_exporter, "palmimo.hardware.incident_recorded")
    assert attrs_of(record) == {"palmimo.incident.file": "incident-d.jsonl"}


def test_dump_still_being_read_at_flush_is_reported_without_a_summary(
    robot: InstrumentedPalmimo,
    log_exporter: InMemoryLogRecordExporter,
    cached: Cached,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    release = threading.Event()

    def slow_read(path: Path) -> _incident.Dump:
        release.wait(10)
        return _incident.Dump({"palmimo.incident.schema": "palmimo-incident/1"}, None)

    monkeypatch.setattr(_incident, "read_dump", slow_read)
    try:
        robot.step()
        cached.incident = tmp_path / "incident-slow.jsonl"
        robot.step()
        robot._obs_flush(100)  # shutdown does not wait for a slow disk
        (record,) = events(log_exporter, "palmimo.hardware.incident_recorded")
        assert attrs_of(record) == {"palmimo.incident.file": "incident-slow.jsonl"}
    finally:
        release.set()
    robot._obs_flush(5000)
    assert len(events(log_exporter, "palmimo.hardware.incident_recorded")) == 1  # the late worker adds nothing


# --- motion requests -------------------------------------------------------------


def test_motion_changes_are_reported(robot: InstrumentedPalmimo, log_exporter: InMemoryLogRecordExporter) -> None:
    robot.step()
    robot.forward()
    robot.run(steps=3)
    robot.wave()
    robot.step()

    changes = [
        (attrs_of(r)["palmimo.motion.previous"], attrs_of(r)["palmimo.motion.name"])
        for r in events(log_exporter, "palmimo.motion.changed")
    ]
    assert changes == [("idle", "forward"), ("forward", "wave")]


def test_refused_nod_emits_thermal_refused(
    robot: InstrumentedPalmimo, log_exporter: InMemoryLogRecordExporter, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(robot._thermal, "_neck_lock_active", True)
    monkeypatch.setattr(robot._thermal, "_state", NeckThermalState.HOT)

    assert robot.nod() is False  # the SDK's own answer is unchanged
    assert robot.look(0.5, 0.0) is False

    records = events(log_exporter, "palmimo.motion.thermal_refused")
    assert [attrs_of(r)["palmimo.operation.name"] for r in records] == ["nod", "look"]
    assert attrs_of(records[0])["palmimo.neck.thermal_state"] == "hot"


def test_thermal_refusals_are_rate_limited_per_method(
    robot: InstrumentedPalmimo, log_exporter: InMemoryLogRecordExporter, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = {"now": 100.0}
    monkeypatch.setattr(_throttle.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(robot._thermal, "_neck_lock_active", True)
    monkeypatch.setattr(robot._thermal, "_state", NeckThermalState.HOT)

    robot.look(0.2, 0.0)
    for _ in range(29):  # a face tracker calling every frame on a hot neck
        clock["now"] += 0.03
        robot.look(0.3, 0.0)
    robot.nod()  # its own budget: not hidden by the look() flood
    clock["now"] += 1.0
    robot.look(0.4, 0.0)

    records = events(log_exporter, "palmimo.motion.thermal_refused")
    assert [
        (attrs_of(r)["palmimo.operation.name"], attrs_of(r).get("palmimo.motion.suppressed_refusals")) for r in records
    ] == [("look", None), ("nod", None), ("look", 29)]
    assert all(r.log_record.severity_text == "WARN" for r in records)


def test_gaze_events_are_rate_limited(
    robot: InstrumentedPalmimo, log_exporter: InMemoryLogRecordExporter, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = {"now": 100.0}
    monkeypatch.setattr(_throttle.time, "monotonic", lambda: clock["now"])

    robot.look(0.2, -0.4)
    for _ in range(29):  # a face tracker calling every frame
        clock["now"] += 0.03
        robot.look(0.3, -0.3)
    clock["now"] += 1.0
    robot.look(NeckPitchDegrees(10.0), 0.1)

    first, second = events(log_exporter, "palmimo.gaze.target_set")
    assert attrs_of(first) == {"palmimo.gaze.pitch": 0.2, "palmimo.gaze.yaw": -0.4}
    assert attrs_of(second) == {
        "palmimo.gaze.pitch_deg": 10.0,
        "palmimo.gaze.yaw": 0.1,
        "palmimo.gaze.suppressed_updates": 29,
    }


def test_gaze_event_reports_a_yaw_given_in_degrees(
    robot: InstrumentedPalmimo, log_exporter: InMemoryLogRecordExporter
) -> None:
    robot.look(0.0, NeckYawDegrees(-15.0))

    (record,) = events(log_exporter, "palmimo.gaze.target_set")
    assert attrs_of(record)["palmimo.gaze.yaw_deg"] == -15.0


def test_gaze_event_interval_is_configurable(
    tracer_provider: TracerProvider,
    logger_provider: LoggerProvider,
    log_exporter: InMemoryLogRecordExporter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = {"now": 100.0}
    monkeypatch.setattr(_throttle.time, "monotonic", lambda: clock["now"])
    robot = InstrumentedPalmimo(
        tracer_provider=tracer_provider, logger_provider=logger_provider, gaze_event_interval_s=30.0
    )

    robot.look(0.2, -0.4)
    for _ in range(59):  # one update a second: all inside the 30 s window but the first
        clock["now"] += 0.5
        robot.look(0.3, -0.3)
    clock["now"] += 1.0
    robot.look(0.1, 0.1)

    first, second = events(log_exporter, "palmimo.gaze.target_set")
    assert "palmimo.gaze.suppressed_updates" not in attrs_of(first)
    assert attrs_of(second)["palmimo.gaze.suppressed_updates"] == 59


def test_cancel_adds_a_span_event_to_the_running_motion(
    robot: InstrumentedPalmimo, span_exporter: InMemorySpanExporter
) -> None:
    robot.forward()
    threading.Timer(0.2, robot.cancel).start()  # from another thread, as AgentToolSet does
    with pytest.raises(MotionCancelled):
        robot.run(seconds=5)

    (span,) = span_exporter.get_finished_spans()
    assert [e.name for e in span.events] == ["palmimo.motion.cancel_requested"]


# --- lifecycle -------------------------------------------------------------------


def test_connection_and_limp_events(
    tracer_provider: TracerProvider, logger_provider: LoggerProvider, log_exporter: InMemoryLogRecordExporter
) -> None:
    robot = InstrumentedPalmimo(driver=FakeDriver(), tracer_provider=tracer_provider, logger_provider=logger_provider)
    with robot, robot.limp(["leg_1_yaw"]):
        pass

    states = [
        attrs_of(r)["palmimo.connection.state"] for r in events(log_exporter, "palmimo.hardware.connection_changed")
    ]
    limp = [attrs_of(r) for r in events(log_exporter, "palmimo.hardware.limp_changed")]
    assert states == ["connected", "disconnected"]
    assert limp == [
        {"palmimo.limp.active": True, "palmimo.joints": ("leg_1_yaw",)},
        {"palmimo.limp.active": False, "palmimo.joints": ("leg_1_yaw",)},
    ]


def test_failed_connect_reports_class_name_only(
    tracer_provider: TracerProvider, logger_provider: LoggerProvider, log_exporter: InMemoryLogRecordExporter
) -> None:
    driver = FakeDriver(fail_connect=RuntimeError(SECRET))
    robot = InstrumentedPalmimo(driver=driver, tracer_provider=tracer_provider, logger_provider=logger_provider)
    with pytest.raises(RuntimeError):
        robot.connect()

    (record,) = events(log_exporter, "palmimo.hardware.connection_changed")
    assert attrs_of(record) == {"palmimo.connection.state": "failed", "error.type": "RuntimeError"}
    assert record.log_record.severity_text == "ERROR"


# --- isolation ---------------------------------------------------------------------


def test_broken_observer_does_not_change_step(robot: InstrumentedPalmimo, monkeypatch: pytest.MonkeyPatch) -> None:
    expected = InstrumentedPalmimo().step()

    def broken(_robot: object) -> None:
        raise RuntimeError("bug in telemetry code")

    monkeypatch.setattr("palmimo_observability._observer._Snapshot.of", broken)
    assert robot.step() == expected


def test_events_without_any_provider_do_nothing() -> None:
    robot = InstrumentedPalmimo()
    robot.step()
    robot.wave()
    robot.step()
    assert robot.look(0.1, 0.1) is True


def test_baseline_is_taken_at_connect_so_the_first_motion_and_thermal_reading_are_reported(
    logger_provider: LoggerProvider, log_exporter: InMemoryLogRecordExporter
) -> None:
    """connect()'s wake glide never calls step(): the first frame after it is already inside the first motion."""
    robot = InstrumentedPalmimo(driver=FakeDriver(), logger_provider=logger_provider)
    robot._leg_safety.overload_trips.record(overload_trip())  # before connect: not this session's news
    robot.connect()  # no disconnect(): its rest glide takes ~2.6 s and a fake bus holds nothing
    robot.nod()
    robot.run(steps=3)

    motion = [attrs_of(r) for r in events(log_exporter, "palmimo.motion.changed")]
    (thermal,) = events(log_exporter, "palmimo.hardware.thermal_transition")
    assert motion[0] == {"palmimo.motion.previous": "idle", "palmimo.motion.name": "nod"}
    assert attrs_of(thermal)["palmimo.state.previous"] == "unmonitored"
    assert attrs_of(thermal)["hw.state"] == "normal"
    assert events(log_exporter, "palmimo.hardware.overload_trip") == []
