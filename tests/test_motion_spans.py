"""palmimo.motion spans: one per motion, every motion transition, run failures, shutdown."""

import json
import random
import signal
import subprocess
import sys
import textwrap
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from opentelemetry.context import Context
from opentelemetry.sdk._logs import LoggerProvider, ReadableLogRecord
from opentelemetry.sdk._logs.export import InMemoryLogRecordExporter
from opentelemetry.sdk.trace import ReadableSpan, Span, SpanProcessor, TracerProvider
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode
from palmimo_sdk import MotionCancelled, RailTrip
from palmimo_sdk.engine import Motion

from palmimo_observability import InstrumentedPalmimo
from palmimo_observability._run_failures import RunFailures


class FrameHook:
    """on_step callback: runs a queued action inside a chosen future frame."""

    def __init__(self) -> None:
        self.frame = 0
        self.actions: dict[int, Callable[[], None]] = {}

    def at(self, frames_from_now: int, action: Callable[[], None]) -> None:
        self.actions[self.frame + frames_from_now] = action

    def __call__(self, _positions: dict[str, int]) -> None:
        self.frame += 1
        action = self.actions.pop(self.frame, None)
        if action is not None:
            action()


class BusError(RuntimeError):
    pass


def fail() -> None:
    raise BusError("servo bus timeout")


@pytest.fixture
def hook() -> FrameHook:
    return FrameHook()


@pytest.fixture
def robot(tracer_provider: TracerProvider, logger_provider: LoggerProvider, hook: FrameHook) -> InstrumentedPalmimo:
    return InstrumentedPalmimo(
        on_step=hook, tracer_provider=tracer_provider, logger_provider=logger_provider, handle_sigterm=False
    )


def motion_spans(exporter: InMemorySpanExporter) -> list[ReadableSpan]:
    return [s for s in exporter.get_finished_spans() if s.name == "palmimo.motion"]


def summary(exporter: InMemorySpanExporter) -> list[tuple[str, str]]:
    return [(s.attributes["palmimo.motion.name"], s.attributes["palmimo.outcome"]) for s in motion_spans(exporter)]


def events(exporter: InMemoryLogRecordExporter, name: str) -> list[ReadableLogRecord]:
    return [r for r in exporter.get_finished_logs() if r.log_record.event_name == name]


def attrs_of(record: ReadableLogRecord) -> dict[str, Any]:
    return dict(record.log_record.attributes or {})


# --- opening and closing --------------------------------------------------------------


def test_many_run_calls_make_one_span(robot: InstrumentedPalmimo, span_exporter: InMemorySpanExporter) -> None:
    robot.forward()
    for _ in range(20):
        robot.run(steps=2)
    assert motion_spans(span_exporter) == []  # still walking: not exported yet
    robot.stop()
    robot.step()
    assert summary(span_exporter) == [("forward", "completed")]


def test_idle_gets_no_span(robot: InstrumentedPalmimo, span_exporter: InMemorySpanExporter) -> None:
    robot.run(steps=10)
    robot.disconnect()
    assert motion_spans(span_exporter) == []


def test_setter_alone_opens_nothing(robot: InstrumentedPalmimo, span_exporter: InMemorySpanExporter) -> None:
    robot.forward()
    robot.backward()
    robot.stop()
    robot.step()
    assert motion_spans(span_exporter) == []  # forward and backward were never stepped


def test_another_motion_replaces_the_open_one(robot: InstrumentedPalmimo, span_exporter: InMemorySpanExporter) -> None:
    robot.forward()
    robot.run(steps=3)
    robot.rotate_left()
    robot.run(steps=3)
    robot.stop()
    robot.step()
    assert summary(span_exporter) == [("forward", "replaced"), ("rotate_left", "completed")]


def test_motion_ending_inside_a_frame_closes_after_that_frame(
    robot: InstrumentedPalmimo, span_exporter: InMemorySpanExporter, hook: FrameHook
) -> None:
    robot.wave()
    hook.at(3, lambda: setattr(robot._engine, "motion", Motion.IDLE))  # as a one-shot finishing would
    robot.run(steps=3)
    assert summary(span_exporter) == [("wave", "completed")]


def test_a_trip_closes_the_span_as_an_error(
    robot: InstrumentedPalmimo, span_exporter: InMemorySpanExporter, hook: FrameHook
) -> None:
    from .test_facade_events import overload_trip

    robot.forward()
    robot.step()
    hook.at(1, lambda: robot._leg_safety.overload_trips.record(overload_trip(motion="forward")))
    robot.run(steps=1)

    (span,) = motion_spans(span_exporter)
    assert span.attributes["palmimo.outcome"] == "tripped"
    assert span.attributes["error.type"] == "overload_trip"
    assert span.status.status_code is StatusCode.ERROR
    assert [e.name for e in span.events] == ["palmimo.motion.overload_trip"]


def test_a_rail_trip_closes_the_span_as_an_error(
    robot: InstrumentedPalmimo, span_exporter: InMemorySpanExporter, hook: FrameHook
) -> None:
    robot.forward()
    robot.step()
    hook.at(
        1,
        lambda: robot._leg_safety.rail_trips.record(
            RailTrip(voltage=3.62, motor="leg_1_yaw", threshold=3.8, samples=6, motion="forward")
        ),
    )
    robot.run(steps=1)

    (span,) = motion_spans(span_exporter)
    assert span.attributes["error.type"] == "rail_trip"
    assert [e.name for e in span.events] == ["palmimo.motion.rail_trip"]


def test_disconnect_closes_a_running_motion(robot: InstrumentedPalmimo, span_exporter: InMemorySpanExporter) -> None:
    robot.forward()
    robot.run(steps=2)
    robot.disconnect()
    assert summary(span_exporter) == [("forward", "disconnected")]


def test_stop_then_disconnect_is_completed(robot: InstrumentedPalmimo, span_exporter: InMemorySpanExporter) -> None:
    robot.forward()
    robot.run(steps=2)
    robot.stop()  # no frame after it
    robot.disconnect()
    assert summary(span_exporter) == [("forward", "completed")]


def test_frame_events_join_the_motion_span(
    robot: InstrumentedPalmimo, span_exporter: InMemorySpanExporter, log_exporter: InMemoryLogRecordExporter
) -> None:
    robot.step()  # the observer's baseline frame
    robot.forward()
    robot.run(steps=2)
    robot.stop()
    robot.step()

    (span,) = motion_spans(span_exporter)
    started, _stopped = events(log_exporter, "palmimo.motion.changed")  # idle -> forward, after its first frame
    assert attrs_of(started)["palmimo.motion.name"] == "forward"
    assert started.log_record.span_id == span.context.span_id


def test_motion_span_nests_under_the_current_span(
    robot: InstrumentedPalmimo, tracer_provider: TracerProvider, span_exporter: InMemorySpanExporter
) -> None:
    from palmimo_observability import span

    with span("palmimo.app.session", tracer_provider=tracer_provider):
        robot.forward()
        robot.run(steps=2)
        robot.disconnect()

    (motion,) = motion_spans(span_exporter)
    (session,) = [s for s in span_exporter.get_finished_spans() if s.name == "palmimo.app.session"]
    assert motion.parent is not None and motion.parent.span_id == session.context.span_id


def test_dance_motion_spans_nest_under_and_close_with_the_dance(
    robot: InstrumentedPalmimo, span_exporter: InMemorySpanExporter
) -> None:
    robot.forward()
    robot.run(steps=2)
    robot.perform_dance(sways=1, end_hold=0.05, settle=0.05)

    (dance,) = [s for s in span_exporter.get_finished_spans() if s.name == "palmimo.perform_dance"]
    first, *inner = motion_spans(span_exporter)
    assert (first.attributes["palmimo.motion.name"], first.attributes["palmimo.outcome"]) == ("forward", "replaced")
    assert inner, "the dance's own frames open motion spans"
    assert all(s.parent is not None and s.parent.span_id == dance.context.span_id for s in inner)
    assert all(s.end_time <= dance.end_time for s in inner)


# --- cancel and resume (change 2) ---------------------------------------------------------


def test_cancel_closes_as_cancelled_and_a_resume_is_tagged(
    robot: InstrumentedPalmimo, span_exporter: InMemorySpanExporter, hook: FrameHook
) -> None:
    robot.forward()
    hook.at(3, robot.cancel)
    with pytest.raises(MotionCancelled):
        robot.run(steps=50)
    robot.run(steps=2)  # same motion again: a second attempt
    robot.disconnect()

    cancelled, resumed = motion_spans(span_exporter)
    assert cancelled.attributes["palmimo.outcome"] == "cancelled"
    assert cancelled.status.status_code is StatusCode.UNSET
    assert [e.name for e in cancelled.events] == ["palmimo.motion.cancel_requested"]
    assert "palmimo.motion.resumed" not in cancelled.attributes
    assert resumed.attributes["palmimo.motion.resumed"] is True
    assert resumed.attributes["palmimo.motion.name"] == "forward"


def test_a_different_motion_after_cancel_is_not_resumed(
    robot: InstrumentedPalmimo, span_exporter: InMemorySpanExporter, hook: FrameHook
) -> None:
    robot.forward()
    hook.at(2, robot.cancel)
    with pytest.raises(MotionCancelled):
        robot.run(steps=50)
    robot.backward()
    robot.run(steps=2)
    robot.forward()
    robot.run(steps=2)  # forward again, but not straight after its cancel
    robot.disconnect()

    assert [s.attributes.get("palmimo.motion.resumed") for s in motion_spans(span_exporter)] == [None, None, None]


# --- run failures (change 1) ----------------------------------------------------------------


def test_a_failing_frame_closes_the_span_and_emits_run_failed(
    robot: InstrumentedPalmimo,
    span_exporter: InMemorySpanExporter,
    log_exporter: InMemoryLogRecordExporter,
    hook: FrameHook,
) -> None:
    robot.forward()
    hook.at(2, fail)
    with pytest.raises(BusError, match="servo bus timeout"):  # the caller still gets the SDK's exception
        robot.run(steps=5)

    (span,) = motion_spans(span_exporter)
    assert span.attributes["palmimo.outcome"] == "failed"
    assert span.attributes["error.type"] == "BusError"
    assert span.status.status_code is StatusCode.ERROR
    (record,) = events(log_exporter, "palmimo.motion.run_failed")  # once, not again by run()
    assert attrs_of(record) == {"error.type": "BusError", "palmimo.motion.failure_count": 1}
    assert record.log_record.severity_text == "ERROR"
    assert "servo bus timeout" not in str(attrs_of(record))


def test_a_failure_while_idle_still_emits_run_failed(
    robot: InstrumentedPalmimo,
    span_exporter: InMemorySpanExporter,
    log_exporter: InMemoryLogRecordExporter,
    hook: FrameHook,
) -> None:
    hook.at(1, fail)
    with pytest.raises(BusError):
        robot.run(steps=3)
    assert span_exporter.get_finished_spans() == ()
    assert len(events(log_exporter, "palmimo.motion.run_failed")) == 1


def test_bad_run_arguments_are_counted_once(
    robot: InstrumentedPalmimo, log_exporter: InMemoryLogRecordExporter
) -> None:
    with pytest.raises(ValueError):
        robot.run(seconds=-1)
    (record,) = events(log_exporter, "palmimo.motion.run_failed")
    assert attrs_of(record)["error.type"] == "ValueError"


def test_a_failing_loop_is_rate_limited_then_recovers(
    robot: InstrumentedPalmimo, log_exporter: InMemoryLogRecordExporter, hook: FrameHook
) -> None:
    clock = {"now": 0.0}
    robot._obs_run_failures = RunFailures(robot._obs_logger, interval_s=10.0, clock=lambda: clock["now"])
    robot.forward()
    for _ in range(450):  # 30 s of a dead bus at 15 frames a second
        hook.at(1, fail)
        with pytest.raises(BusError):
            robot.run(steps=1)
        clock["now"] += 1 / 15
    robot.run(steps=1)  # fixed

    failed = [attrs_of(r)["palmimo.motion.failure_count"] for r in events(log_exporter, "palmimo.motion.run_failed")]
    assert len(failed) == 3  # first failure, then one summary per 10 s: not 450 events
    (recovered,) = events(log_exporter, "palmimo.motion.run_recovered")
    assert attrs_of(recovered)["palmimo.motion.failure_count"] == 450
    assert attrs_of(recovered)["palmimo.motion.failure_duration_s"] == pytest.approx(30, abs=0.1)
    assert recovered.log_record.severity_text == "INFO"


def test_a_step_only_loop_counts_every_failure(
    robot: InstrumentedPalmimo, log_exporter: InMemoryLogRecordExporter, hook: FrameHook
) -> None:
    for _ in range(20):  # an app pacing its own step() calls, never run()
        hook.at(1, fail)
        with pytest.raises(BusError):
            robot.step()
    robot.step()

    (recovered,) = events(log_exporter, "palmimo.motion.run_recovered")
    assert attrs_of(recovered)["palmimo.motion.failure_count"] == 20


class TestRunFailures:
    """The rate limiter on its own, with a fake clock."""

    @pytest.fixture
    def clock(self) -> dict[str, float]:
        return {"now": 100.0}

    @pytest.fixture
    def failures(self, logger_provider: LoggerProvider, clock: dict[str, float]) -> RunFailures:
        return RunFailures(logger_provider.get_logger("test"), interval_s=10.0, clock=lambda: clock["now"])

    def emitted(self, log_exporter: InMemoryLogRecordExporter) -> list[tuple[str, dict[str, Any]]]:
        return [(r.log_record.event_name, attrs_of(r)) for r in log_exporter.get_finished_logs()]

    def test_first_failure_emits_at_once(self, failures: RunFailures, log_exporter: InMemoryLogRecordExporter) -> None:
        failures.failure("BusTimeout")
        assert self.emitted(log_exporter) == [
            ("palmimo.motion.run_failed", {"error.type": "BusTimeout", "palmimo.motion.failure_count": 1})
        ]
        assert failures.failing

    def test_repeats_wait_for_the_interval(
        self, failures: RunFailures, log_exporter: InMemoryLogRecordExporter, clock: dict[str, float]
    ) -> None:
        failures.failure("BusTimeout")
        for _ in range(149):
            clock["now"] += 0.06
            failures.failure("BusTimeout")
        assert len(self.emitted(log_exporter)) == 1  # 8.9 s in: still quiet
        clock["now"] += 1.2
        failures.failure("BusTimeout")
        assert self.emitted(log_exporter)[-1][1]["palmimo.motion.failure_count"] == 150

    def test_a_new_error_type_flushes_and_emits_at_once(
        self, failures: RunFailures, log_exporter: InMemoryLogRecordExporter, clock: dict[str, float]
    ) -> None:
        failures.failure("BusTimeout")
        clock["now"] += 1
        failures.failure("BusTimeout")
        failures.failure("BusTimeout")
        clock["now"] += 1
        failures.failure("PortNotFound")
        assert self.emitted(log_exporter) == [
            ("palmimo.motion.run_failed", {"error.type": "BusTimeout", "palmimo.motion.failure_count": 1}),
            ("palmimo.motion.run_failed", {"error.type": "BusTimeout", "palmimo.motion.failure_count": 2}),
            ("palmimo.motion.run_failed", {"error.type": "PortNotFound", "palmimo.motion.failure_count": 1}),
        ]

    def test_success_emits_recovered_once(
        self, failures: RunFailures, log_exporter: InMemoryLogRecordExporter, clock: dict[str, float]
    ) -> None:
        failures.success()  # not failing: nothing
        failures.failure("BusTimeout")
        clock["now"] += 4
        failures.failure("BusTimeout")
        failures.success()
        failures.success()
        assert self.emitted(log_exporter)[-1] == (
            "palmimo.motion.run_recovered",
            {"error.type": "BusTimeout", "palmimo.motion.failure_count": 2, "palmimo.motion.failure_duration_s": 4.0},
        )
        assert len(self.emitted(log_exporter)) == 2
        assert not failures.failing

    def test_a_new_outage_starts_fresh(
        self, failures: RunFailures, log_exporter: InMemoryLogRecordExporter, clock: dict[str, float]
    ) -> None:
        failures.failure("BusTimeout")
        failures.success()
        clock["now"] += 1
        failures.failure("BusTimeout")  # inside the old interval, but a new outage: emits at once
        assert [name for name, _ in self.emitted(log_exporter)] == [
            "palmimo.motion.run_failed",
            "palmimo.motion.run_recovered",
            "palmimo.motion.run_failed",
        ]


# --- randomized sequences -------------------------------------------------------------------


class OpenSpanTracker(SpanProcessor):
    """Fails the test the moment a second palmimo.motion span opens while one is open."""

    def __init__(self) -> None:
        self.open: set[int] = set()
        self.started = 0
        self.max_open = 0

    def on_start(self, span: Span, parent_context: Context | None = None) -> None:
        if span.name == "palmimo.motion":
            self.open.add(span.context.span_id)
            self.started += 1
            self.max_open = max(self.max_open, len(self.open))

    def on_end(self, span: ReadableSpan) -> None:
        self.open.discard(span.context.span_id)


@pytest.mark.parametrize("seed", range(25))
def test_random_sequences_keep_one_open_span_and_close_all(seed: int) -> None:
    from .test_facade_events import overload_trip

    rng = random.Random(seed)
    tracker = OpenSpanTracker()
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(tracker)
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor

    provider.add_span_processor(SimpleSpanProcessor(exporter))
    hook = FrameHook()
    robot = InstrumentedPalmimo(on_step=hook, tracer_provider=provider, handle_sigterm=False)
    setters = [robot.forward, robot.backward, robot.rotate_left, robot.wave, robot.dance, robot.stop, robot.creep]

    for _ in range(60):
        action = rng.choice(["set", "set", "run", "run", "step", "cancel", "fail", "trip", "end", "disconnect"])
        if action == "set":
            rng.choice(setters)()
        elif action == "run":
            robot.run(steps=rng.randint(0, 4))
        elif action == "step":
            robot.step()
        elif action == "cancel":
            hook.at(rng.randint(1, 3), robot.cancel)
            try:
                robot.run(steps=5)
            except MotionCancelled:
                pass
        elif action == "fail":
            hook.at(1, fail)
            with pytest.raises(BusError):
                robot.run(steps=2)
        elif action == "trip":
            hook.at(1, lambda: robot._leg_safety.overload_trips.record(overload_trip(motion=robot.motion)))
            robot.run(steps=1)
        elif action == "end":
            hook.at(1, lambda: setattr(robot._engine, "motion", Motion.IDLE))
            robot.run(steps=1)
        else:
            robot.disconnect()
        assert tracker.max_open <= 1
    robot.disconnect()

    assert tracker.open == set(), "disconnect() closes every motion span"
    spans = [s for s in exporter.get_finished_spans() if s.name == "palmimo.motion"]
    assert len(spans) == tracker.started
    allowed = {"completed", "replaced", "cancelled", "failed", "tripped", "disconnected"}
    assert {s.attributes["palmimo.outcome"] for s in spans} <= allowed


# --- process exit (change 3) ----------------------------------------------------------------

_CHILD = """
import os, signal, sys, time
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor, SpanExporter, SpanExportResult
from palmimo_observability import InstrumentedPalmimo

class Printer(SpanExporter):
    def export(self, spans):
        for s in spans:
            print(s.name, s.attributes.get("palmimo.motion.name"), s.attributes.get("palmimo.outcome"), flush=True)
        return SpanExportResult.SUCCESS

provider = TracerProvider()
provider.add_span_processor(SimpleSpanProcessor(Printer()))
{setup}
robot = InstrumentedPalmimo(tracer_provider=provider)
robot.forward()
robot.run(steps=3)
{ending}
print("not reached" if {kills} else "end of script", flush=True)
"""


def run_child(ending: str, *, setup: str = "", kills: bool = False) -> subprocess.CompletedProcess[str]:
    code = textwrap.dedent(_CHILD).format(setup=setup, ending=ending, kills=kills)
    return subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)


def test_normal_exit_without_disconnect_exports_an_aborted_span() -> None:
    child = run_child("")
    assert child.returncode == 0, child.stderr
    assert child.stdout.splitlines() == ["end of script", "palmimo.motion forward aborted"]


def test_exit_after_stop_is_completed() -> None:
    child = run_child("robot.stop()")
    assert child.stdout.splitlines() == ["end of script", "palmimo.motion forward completed"]


def test_sigterm_exports_the_span_then_dies_as_sigterm() -> None:
    child = run_child("os.kill(os.getpid(), signal.SIGTERM); time.sleep(5)", kills=True)
    assert child.returncode == -signal.SIGTERM  # same exit as without the library
    assert child.stdout.splitlines() == ["palmimo.motion forward aborted"]


def test_an_app_sigterm_handler_is_left_alone() -> None:
    setup = "signal.signal(signal.SIGTERM, lambda *_: (print('app handler', flush=True), sys.exit(3)))"
    child = run_child("os.kill(os.getpid(), signal.SIGTERM); time.sleep(5)", setup=setup, kills=True)
    assert child.returncode == 3
    assert child.stdout.splitlines() == ["app handler", "palmimo.motion forward aborted"]  # via atexit


def test_sigterm_handling_can_be_turned_off() -> None:
    child = run_child("print(signal.getsignal(signal.SIGTERM) is signal.SIG_DFL, flush=True)").stdout
    assert child.splitlines()[0] == "False"
    opted_out = "tracer_provider=provider, handle_sigterm=False)"
    code = textwrap.dedent(_CHILD).replace("tracer_provider=provider)", opted_out)
    code = code.format(setup="", ending="print(signal.getsignal(signal.SIGTERM) is signal.SIG_DFL)", kills=False)
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60).stdout
    assert out.splitlines()[0] == "True"


@pytest.mark.parametrize("automatic", [True, False])
def test_sigterm_exports_metrics_before_the_periodic_interval(tmp_path, automatic) -> None:
    code = f"""
        import os, signal
        from pathlib import Path
        from opentelemetry import metrics
        from palmimo_observability import InstrumentedPalmimo, sdk

        output = Path({str(tmp_path)!r})
        destination = sdk.LocalFiles(output_dir=output, metrics_export_interval_s=3600)
        if {automatic!r}:
            sdk.DeviceCollector = lambda: destination
        else:
            telemetry = sdk.configure(to=destination, set_global=True)
        robot = InstrumentedPalmimo()
        metrics.get_meter("test").create_counter("palmimo.test.count").add(7)
        assert not (output / "metrics.jsonl").read_text()
        os.kill(os.getpid(), signal.SIGTERM)
    """
    child = subprocess.run([sys.executable, "-c", textwrap.dedent(code)], capture_output=True, text=True, timeout=10)
    assert child.returncode == -signal.SIGTERM, child.stderr
    records = [json.loads(line) for line in (tmp_path / "metrics.jsonl").read_text().splitlines()]
    metric = records[0]["resourceMetrics"][0]["scopeMetrics"][0]["metrics"][0]
    assert metric["name"] == "palmimo.test.count"
    assert metric["sum"]["dataPoints"][0]["asInt"] in (7, "7")


def test_sigterm_exports_the_metrics_of_the_facades_driver_given_its_own_provider(tmp_path) -> None:
    code = f"""
        import os, signal
        from pathlib import Path
        from palmimo_observability import InstrumentedPalmimo, ServoDriverTelemetry, sdk
        from tests.fakes import FakeDriver

        class Driver(ServoDriverTelemetry, FakeDriver):
            pass

        output = Path({str(tmp_path)!r})
        telemetry = sdk.configure(to=sdk.LocalFiles(output_dir=output, metrics_export_interval_s=3600))  # not global
        driver = Driver(meter_provider=telemetry.meter_provider, logger_provider=telemetry.logger_provider)
        robot = InstrumentedPalmimo(
            driver=driver,
            auto_wake=False,
            tracer_provider=telemetry.tracer_provider,
            logger_provider=telemetry.logger_provider,
        )
        driver.connect()
        driver.read_telemetry()
        assert not (output / "metrics.jsonl").read_text()
        os.kill(os.getpid(), signal.SIGTERM)
    """
    child = subprocess.run(
        [sys.executable, "-c", textwrap.dedent(code)],
        capture_output=True,
        text=True,
        timeout=30,
        cwd=Path(__file__).resolve().parent.parent,
    )
    assert child.returncode == -signal.SIGTERM, child.stderr
    assert "palmimo.servo.current" in (tmp_path / "metrics.jsonl").read_text()
