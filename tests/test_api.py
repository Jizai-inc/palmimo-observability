"""Step 6: span(), @traced and emit_app_event for application code."""

import asyncio
import time
from contextlib import nullcontext
from typing import Any

import pytest
from opentelemetry.sdk import trace as sdk_trace
from opentelemetry.sdk._logs import LoggerProvider
from opentelemetry.sdk._logs.export import InMemoryLogRecordExporter
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind, StatusCode

from palmimo_observability import InstrumentedPalmimo, emit_app_event, record_span, span, traced

SECRET = "/home/alice/recordings/2026-12-01.wav"


def finished(exporter: InMemorySpanExporter, name: str) -> ReadableSpan:
    (match,) = [s for s in exporter.get_finished_spans() if s.name == name]
    return match


def all_text(s: ReadableSpan) -> str:
    """Everything an exporter would write for this span, as one string."""
    parts: list[Any] = [s.name, s.status.description, *s.attributes.values()]
    for event in s.events:
        parts += [event.name, *event.attributes.values()]
    return " ".join(str(p) for p in parts)


# --- span() ------------------------------------------------------------------------


def test_span_records_completed_with_given_attributes(
    tracer_provider: TracerProvider, span_exporter: InMemorySpanExporter
) -> None:
    with span(
        "palmimo.stt.transcribe",
        kind=SpanKind.CLIENT,
        attributes={"palmimo.stt.model": "whisper-small"},
        tracer_provider=tracer_provider,
    ) as s:
        s.set_attribute("palmimo.stt.audio_ms", 1200)

    recorded = finished(span_exporter, "palmimo.stt.transcribe")
    assert recorded.kind is SpanKind.CLIENT
    assert dict(recorded.attributes) == {
        "palmimo.stt.model": "whisper-small",
        "palmimo.stt.audio_ms": 1200,
        "palmimo.outcome": "completed",
    }
    assert recorded.status.status_code is StatusCode.UNSET


def test_span_uses_given_start_time(tracer_provider: TracerProvider, span_exporter: InMemorySpanExporter) -> None:
    start = 1_700_000_000_000_000_001
    with span("palmimo.app.response", start_time=start, tracer_provider=tracer_provider):
        pass

    assert finished(span_exporter, "palmimo.app.response").start_time == start


@pytest.mark.parametrize("error", [None, ValueError, asyncio.CancelledError])
def test_span_exports_zero_duration_when_clock_precedes_start(
    error: type[BaseException] | None,
    monkeypatch: pytest.MonkeyPatch,
    tracer_provider: TracerProvider,
    span_exporter: InMemorySpanExporter,
) -> None:
    start = 1_700_000_000_000_000_001
    monkeypatch.setattr(time, "time_ns", lambda: start - 1)
    monkeypatch.setattr(sdk_trace, "time_ns", time.time_ns)

    with pytest.raises(error) if error else nullcontext():
        with span("palmimo.app.response", start_time=start, tracer_provider=tracer_provider):
            if error is not None:
                raise error()

    recorded = finished(span_exporter, "palmimo.app.response")
    assert recorded.start_time == recorded.end_time == start


def test_record_span_exports_completed_interval_under_active_span(
    tracer_provider: TracerProvider, span_exporter: InMemorySpanExporter
) -> None:
    start = 1_700_000_000_000_000_001
    end = start + 250_000_000
    with span("palmimo.app.turn", start_time=start - 1, tracer_provider=tracer_provider) as parent:
        record_span(
            "palmimo.app.utterance",
            start_time=start,
            end_time=end,
            kind=SpanKind.CLIENT,
            attributes={"palmimo.app.input": "audio"},
            tracer_provider=tracer_provider,
        )
        (child,) = span_exporter.get_finished_spans()
        assert child.name == "palmimo.app.utterance"
        assert child.parent == parent.get_span_context()
        assert child.context.trace_id == parent.get_span_context().trace_id
        assert (child.start_time, child.end_time) == (start, end)
        assert child.kind is SpanKind.CLIENT
        assert dict(child.attributes) == {"palmimo.app.input": "audio", "palmimo.outcome": "completed"}


def test_record_span_exports_zero_duration_when_end_precedes_start(
    tracer_provider: TracerProvider, span_exporter: InMemorySpanExporter
) -> None:
    start = 1_700_000_000_000_000_001
    record_span(
        "palmimo.app.utterance",
        start_time=start,
        end_time=start - 250_000_000,
        tracer_provider=tracer_provider,
    )

    recorded = finished(span_exporter, "palmimo.app.utterance")
    assert recorded.start_time == recorded.end_time == start


def test_span_exception_records_class_name_only_and_reraises(
    tracer_provider: TracerProvider, span_exporter: InMemorySpanExporter
) -> None:
    error = FileNotFoundError(SECRET)
    with pytest.raises(FileNotFoundError) as raised, span("palmimo.app.load", tracer_provider=tracer_provider):
        raise error
    assert raised.value is error

    recorded = finished(span_exporter, "palmimo.app.load")
    assert recorded.status.status_code is StatusCode.ERROR
    assert recorded.status.description is None
    assert recorded.attributes["error.type"] == "FileNotFoundError"
    assert recorded.attributes["palmimo.outcome"] == "failed"
    assert recorded.events == ()  # no exception event: it would carry the message and stack
    assert SECRET not in all_text(recorded)


@pytest.mark.asyncio
async def test_span_cancellation_is_cancelled(
    tracer_provider: TracerProvider, span_exporter: InMemorySpanExporter
) -> None:
    async def work() -> None:
        with span("palmimo.app.listen", tracer_provider=tracer_provider):
            await asyncio.sleep(10)

    task = asyncio.create_task(work())
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    recorded = finished(span_exporter, "palmimo.app.listen")
    assert recorded.attributes["palmimo.outcome"] == "cancelled"
    assert recorded.attributes["error.type"] == "cancelled"


def test_explicit_record_exception_is_the_opt_in(
    tracer_provider: TracerProvider, span_exporter: InMemorySpanExporter
) -> None:
    with pytest.raises(ValueError), span("palmimo.app.parse", tracer_provider=tracer_provider) as s:
        try:
            raise ValueError("bad frame header")
        except ValueError as exc:
            s.record_exception(exc)  # the caller chose to record the message here
            raise

    (event,) = finished(span_exporter, "palmimo.app.parse").events
    assert event.name == "exception"
    assert event.attributes["exception.message"] == "bad frame header"


def test_span_nests_under_a_facade_span(tracer_provider: TracerProvider, span_exporter: InMemorySpanExporter) -> None:
    def on_step(_positions: dict[str, int]) -> None:
        with span("palmimo.app.on_step", tracer_provider=tracer_provider):
            pass

    robot = InstrumentedPalmimo(tracer_provider=tracer_provider, on_step=on_step)  # compute-only
    robot.forward()
    robot.step()
    robot.stop()  # the next frame closes the motion span
    span_exporter.clear()
    robot.forward()
    robot.run(steps=1)
    robot.stop()
    robot.step()

    motion_span = finished(span_exporter, "palmimo.motion")
    (child, _idle_frame) = [s for s in span_exporter.get_finished_spans() if s.name == "palmimo.app.on_step"]
    assert child.parent is not None and child.parent.span_id == motion_span.context.span_id
    assert child.context.trace_id == motion_span.context.trace_id


def test_span_without_a_provider_is_a_no_op() -> None:
    with span("palmimo.app.anything", attributes={"k": 1}) as s:  # global no-op provider
        s.set_attribute("k", 2)


# --- attribute guard ----------------------------------------------------------------


def test_unsupported_attribute_values_are_dropped(
    tracer_provider: TracerProvider, span_exporter: InMemorySpanExporter
) -> None:
    attributes = {
        "ok.str": "a",
        "ok.bool": True,
        "ok.list": ["x", "y"],
        "bad.none": None,
        "bad.dict": {"path": SECRET},
        "bad.object": object(),
        "bad.mixed": [1, "two"],
        "bad.empty": [],
    }
    with span("palmimo.app.guarded", attributes=attributes, tracer_provider=tracer_provider):
        pass

    recorded = finished(span_exporter, "palmimo.app.guarded")
    assert {k for k in recorded.attributes if k != "palmimo.outcome"} == {"ok.str", "ok.bool", "ok.list"}
    assert recorded.attributes["ok.list"] == ("x", "y")
    assert SECRET not in all_text(recorded)


# --- @traced ------------------------------------------------------------------------


def test_traced_sync_default_name_and_unchanged_result(
    tracer_provider: TracerProvider, span_exporter: InMemorySpanExporter
) -> None:
    @traced(tracer_provider=tracer_provider)
    def detect(frame: str) -> list[str]:
        """Find faces."""
        return ["face"]

    assert detect(SECRET) == ["face"]
    assert (detect.__name__, detect.__doc__) == ("detect", "Find faces.")

    recorded = finished(span_exporter, "palmimo.app.detect")
    assert dict(recorded.attributes) == {"palmimo.outcome": "completed"}  # no argument, no result
    assert SECRET not in all_text(recorded)


@pytest.mark.asyncio
async def test_traced_async_custom_name(tracer_provider: TracerProvider, span_exporter: InMemorySpanExporter) -> None:
    @traced("palmimo.cv.detect", attributes={"palmimo.cv.model": "yolo-n"}, tracer_provider=tracer_provider)
    async def detect() -> int:
        await asyncio.sleep(0)
        return 3

    assert await detect() == 3
    recorded = finished(span_exporter, "palmimo.cv.detect")
    assert recorded.attributes["palmimo.cv.model"] == "yolo-n"


def test_traced_failure_reraises(tracer_provider: TracerProvider, span_exporter: InMemorySpanExporter) -> None:
    @traced(tracer_provider=tracer_provider)
    def fail() -> None:
        raise RuntimeError(SECRET)

    with pytest.raises(RuntimeError, match="alice"):
        fail()
    recorded = finished(span_exporter, "palmimo.app.fail")
    assert recorded.attributes["error.type"] == "RuntimeError"
    assert SECRET not in all_text(recorded)


def test_bare_traced_decorator() -> None:
    @traced
    def plain() -> str:
        return "ok"

    assert plain() == "ok"
    assert plain.__name__ == "plain"


def test_traced_rejects_generator_functions() -> None:
    with pytest.raises(TypeError, match="generator"):

        @traced
        def frames():  # type: ignore[no-untyped-def]
            yield 1


# --- emit_app_event -------------------------------------------------------------------


def test_emit_app_event_joins_the_active_trace(
    tracer_provider: TracerProvider,
    span_exporter: InMemorySpanExporter,
    logger_provider: LoggerProvider,
    log_exporter: InMemoryLogRecordExporter,
) -> None:
    with span("palmimo.app.session", tracer_provider=tracer_provider):
        emit_app_event(
            "palmimo.app.state_changed",
            attributes={"palmimo.app.state": "listening", "bad.dict": {"text": SECRET}},
            severity="warn",
            logger_provider=logger_provider,
        )

    (record,) = log_exporter.get_finished_logs()
    parent = finished(span_exporter, "palmimo.app.session")
    assert record.log_record.event_name == "palmimo.app.state_changed"
    assert record.log_record.severity_text == "WARN"
    assert dict(record.log_record.attributes or {}) == {"palmimo.app.state": "listening"}
    assert record.log_record.trace_id == parent.context.trace_id
    assert record.log_record.span_id == parent.context.span_id


def test_emit_app_event_unknown_severity_falls_back_to_info(
    logger_provider: LoggerProvider, log_exporter: InMemoryLogRecordExporter
) -> None:
    emit_app_event("palmimo.app.ping", severity="loud", logger_provider=logger_provider)  # type: ignore[arg-type]
    (record,) = log_exporter.get_finished_logs()
    assert record.log_record.severity_text == "INFO"
