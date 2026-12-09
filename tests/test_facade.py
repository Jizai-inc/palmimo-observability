import threading
import time
from collections.abc import Iterator

import pytest
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind, StatusCode
from palmimo_sdk import MotionCancelled, Palmimo

from palmimo_observability import InstrumentedPalmimo, InstrumentedToolSet
from palmimo_observability.facade import TRACED_METHODS

from .fakes import FakeDriver

SECRET = "secret-detail-9c1e"


@pytest.fixture
def robot(tracer_provider: TracerProvider) -> InstrumentedPalmimo:
    return InstrumentedPalmimo(tracer_provider=tracer_provider)  # compute-only: no driver


def spans_named(exporter: InMemorySpanExporter, name: str) -> list[ReadableSpan]:
    return [s for s in exporter.get_finished_spans() if s.name == name]


def test_run_records_one_span_per_motion(robot: InstrumentedPalmimo, span_exporter: InMemorySpanExporter) -> None:
    robot.forward()  # a setter: no span of its own
    for _ in range(5):
        robot.run(steps=2)  # many short run() calls, one motion
    robot.stop()
    robot.run(steps=1)  # the IDLE frame closes it

    (span,) = span_exporter.get_finished_spans()
    assert span.name == "palmimo.motion"
    assert span.kind is SpanKind.INTERNAL
    assert span.status.status_code is StatusCode.UNSET
    assert span.attributes == {
        "palmimo.servo.bus_connected": False,
        "palmimo.motion.name": "forward",
        "palmimo.outcome": "completed",
    }


def test_setters_record_nothing_until_a_frame_runs(
    robot: InstrumentedPalmimo, span_exporter: InMemorySpanExporter
) -> None:
    robot.wave()
    robot.look(0.2, 0.1)
    robot.nod()
    robot.stop()
    robot.run(steps=3)  # idle: no span either

    assert span_exporter.get_finished_spans() == ()


def test_cancel_is_an_outcome_not_an_error(robot: InstrumentedPalmimo, span_exporter: InMemorySpanExporter) -> None:
    robot.forward()
    threading.Timer(0.2, robot.cancel).start()
    with pytest.raises(MotionCancelled):
        robot.run(seconds=5)

    (span,) = spans_named(span_exporter, "palmimo.motion")
    assert span.attributes["palmimo.outcome"] == "cancelled"
    assert "error.type" not in span.attributes
    assert span.status.status_code is StatusCode.UNSET
    assert [e.name for e in span.events] == ["palmimo.motion.cancel_requested"]


def test_failure_records_the_class_name_only(
    tracer_provider: TracerProvider, span_exporter: InMemorySpanExporter
) -> None:
    robot = InstrumentedPalmimo(driver=FakeDriver(fail_connect=RuntimeError(SECRET)), tracer_provider=tracer_provider)
    with pytest.raises(RuntimeError, match=SECRET):  # the caller still sees the SDK's exception
        robot.connect()

    (span,) = spans_named(span_exporter, "palmimo.connect")
    assert span.attributes["palmimo.outcome"] == "failed"
    assert span.attributes["error.type"] == "RuntimeError"
    assert span.status.status_code is StatusCode.ERROR
    assert span.status.description is None
    assert span.events == ()
    assert not any(SECRET in str(v) for v in span.attributes.values())


def test_say_without_a_speaker_is_skipped_and_text_is_never_recorded(
    robot: InstrumentedPalmimo, span_exporter: InMemorySpanExporter
) -> None:
    assert robot.say(f"my PIN is {SECRET}") is None

    (span,) = spans_named(span_exporter, "palmimo.say")
    assert span.attributes["palmimo.outcome"] == "skipped"
    assert not any(SECRET in str(v) for v in span.attributes.values())


def test_connect_and_disconnect_nest_their_inner_calls(
    tracer_provider: TracerProvider, span_exporter: InMemorySpanExporter
) -> None:
    with InstrumentedPalmimo(driver=FakeDriver(), tracer_provider=tracer_provider):
        pass

    connect = spans_named(span_exporter, "palmimo.connect")[0]
    wake = spans_named(span_exporter, "palmimo.wake")[0]
    assert wake.parent is not None and wake.parent.span_id == connect.context.span_id
    assert connect.attributes["palmimo.outcome"] == "completed"
    assert spans_named(span_exporter, "palmimo.disconnect")[0].attributes["palmimo.outcome"] == "completed"


@pytest.mark.asyncio
async def test_tool_span_is_the_parent_of_facade_spans(
    tracer_provider: TracerProvider, span_exporter: InMemorySpanExporter
) -> None:
    robot = InstrumentedPalmimo(tracer_provider=tracer_provider)
    await InstrumentedToolSet(robot, tracer_provider=tracer_provider).call("wake_up", {})

    tool = spans_named(span_exporter, "execute_tool wake_up")[0]
    wake = spans_named(span_exporter, "palmimo.wake")[0]
    assert wake.parent is not None and wake.parent.span_id == tool.context.span_id  # across asyncio.to_thread
    assert wake.context.trace_id == tool.context.trace_id


@pytest.fixture(scope="module")
def connected() -> Iterator[tuple[InstrumentedPalmimo, InMemorySpanExporter]]:
    """One connected robot for the limp tests: connect() and disconnect() run real 1.5 s glides."""
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    robot = InstrumentedPalmimo(driver=FakeDriver(), tracer_provider=provider)
    with robot:
        yield robot, exporter


@pytest.mark.parametrize(
    ("method", "call"),
    [
        ("sleep", lambda r: r.sleep(duration=0.01)),
        ("set_expression", lambda r: r.set_expression("happy")),
        ("play_realtime", lambda r: r.play_realtime([], fps=50)),
        ("play_keyframes", lambda r: r.play_keyframes([])),  # rejected by the SDK: the span still ends
    ],
)
def test_traced_method_records_a_span_named_after_it(
    robot: InstrumentedPalmimo, span_exporter: InMemorySpanExporter, method: str, call
) -> None:
    exporter = span_exporter
    try:
        call(robot)
    except ValueError:
        pass
    span = spans_named(exporter, f"palmimo.{method}")[-1]
    assert span.attributes["palmimo.operation.name"] == method
    assert "palmimo.outcome" in span.attributes


def test_limp_span_covers_the_with_block(connected: tuple[InstrumentedPalmimo, InMemorySpanExporter]) -> None:
    robot, exporter = connected
    exporter.clear()
    with robot.limp(["leg_1_yaw"]):
        time.sleep(0.1)  # a hand moving the joint

    (span,) = spans_named(exporter, "palmimo.limp")
    assert span.attributes["palmimo.outcome"] == "completed"
    assert span.end_time - span.start_time >= 100_000_000  # ns: the span lasted the whole block


def test_error_inside_limp_block_is_recorded_and_raised(
    connected: tuple[InstrumentedPalmimo, InMemorySpanExporter],
) -> None:
    robot, exporter = connected
    exporter.clear()
    with pytest.raises(KeyError), robot.limp(["leg_1_yaw"]):
        raise KeyError(SECRET)

    (span,) = spans_named(exporter, "palmimo.limp")
    assert span.attributes["palmimo.outcome"] == "failed"
    assert span.attributes["error.type"] == "KeyError"


def test_return_values_match_the_plain_facade(robot: InstrumentedPalmimo) -> None:
    plain = Palmimo()
    robot.forward()
    plain.forward()
    assert robot.run(steps=10) == plain.run(steps=10)
    assert robot.say("hi") is plain.say("hi") is None


def test_every_traced_method_still_exists_on_the_sdk() -> None:
    """Fails loudly if a palmimo-sdk upgrade renames or removes an allow-listed method."""
    assert [m for m in TRACED_METHODS if not callable(getattr(Palmimo, m, None))] == []


def test_works_with_no_provider_configured() -> None:
    robot = InstrumentedPalmimo()
    robot.forward()
    assert robot.run(steps=3)
