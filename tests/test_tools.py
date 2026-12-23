import asyncio
import inspect
from typing import ClassVar

import pytest
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind, StatusCode
from palmimo_sdk import Palmimo
from palmimo_sdk.agent import AgentToolSet, PalmimoLike, Tool, ToolResult

from palmimo_observability import InstrumentedToolSet

SECRET = "secret-detail-7f3a"


class BoomTool(Tool):
    """A tool whose execute() raises, with a message that must never be recorded."""

    name: ClassVar[str] = "boom"
    description: ClassVar[str] = "Always fails."

    def execute(self, robot: PalmimoLike) -> ToolResult:
        raise RuntimeError(SECRET)


@pytest.fixture
def tools(tracer_provider: TracerProvider) -> InstrumentedToolSet:
    toolset = InstrumentedToolSet(Palmimo(), tracer_provider=tracer_provider)
    toolset.register(BoomTool)
    return toolset


@pytest.mark.asyncio
async def test_untraced_tool_runs_without_a_span(
    tracer_provider: TracerProvider, span_exporter: InMemorySpanExporter
) -> None:
    toolset = InstrumentedToolSet(Palmimo(), untraced=["wake_up"], tracer_provider=tracer_provider)

    result = await toolset.call("wake_up", {})
    await toolset.call("sleep", {})

    assert not result.is_error
    assert [s.name for s in span_exporter.get_finished_spans()] == ["execute_tool sleep"]


def only_span(exporter: InMemorySpanExporter) -> ReadableSpan:
    spans = exporter.get_finished_spans()
    assert len(spans) == 1, [s.name for s in spans]
    return spans[0]


def assert_no_secret_text(span: ReadableSpan, *forbidden: str) -> None:
    values = [str(v) for v in (span.attributes or {}).values()] + [span.status.description or ""]
    values += [str(v) for event in span.events for v in (event.attributes or {}).values()]
    for text in forbidden:
        assert not any(text in v for v in values), f"{text!r} leaked into the span"


@pytest.mark.asyncio
async def test_completed_tool(tools: InstrumentedToolSet, span_exporter: InMemorySpanExporter) -> None:
    result = await tools.call("wake_up", {}, tool_call_id="call_1")

    span = only_span(span_exporter)
    assert not result.is_error
    assert span.name == "execute_tool wake_up"
    assert span.kind is SpanKind.INTERNAL
    assert span.status.status_code is StatusCode.UNSET
    assert span.attributes == {
        "gen_ai.operation.name": "execute_tool",
        "gen_ai.tool.type": "function",
        "gen_ai.tool.name": "wake_up",
        "gen_ai.tool.call.id": "call_1",
        "palmimo.tool.long_running": False,
        "palmimo.tool.drives_servos": True,
        "palmimo.servo.bus_connected": False,
        "palmimo.tool.result.is_error": False,
        "palmimo.outcome": "completed",
    }


@pytest.mark.asyncio
async def test_unknown_tool_is_rejected(tools: InstrumentedToolSet, span_exporter: InMemorySpanExporter) -> None:
    result = await tools.call("x" * 200, {})

    span = only_span(span_exporter)
    assert result.is_error
    assert span.name == "execute_tool"  # invented names stay out of the span name
    assert span.attributes["gen_ai.tool.name"] == "x" * 64
    assert span.attributes["palmimo.outcome"] == "rejected"
    assert span.attributes["error.type"] == "unknown_tool"
    assert span.status.status_code is StatusCode.ERROR
    assert "palmimo.tool.drives_servos" not in span.attributes


@pytest.mark.asyncio
@pytest.mark.parametrize("args", ["{not json", {"unexpected": 1}])
async def test_bad_arguments_are_rejected(
    tools: InstrumentedToolSet, span_exporter: InMemorySpanExporter, args: object
) -> None:
    result = await tools.call("wake_up", args)

    span = only_span(span_exporter)
    assert result.is_error
    assert span.attributes["palmimo.outcome"] == "rejected"
    assert span.attributes["error.type"] == "invalid_arguments"
    assert_no_secret_text(span, "unexpected", "not json")


@pytest.mark.asyncio
async def test_raising_tool_is_failed_without_message(
    tools: InstrumentedToolSet, span_exporter: InMemorySpanExporter
) -> None:
    result = await tools.call("boom", {})

    span = only_span(span_exporter)
    assert result.is_error and SECRET in result.text  # the caller still gets the SDK's message
    assert span.attributes["palmimo.outcome"] == "failed"
    assert span.attributes["error.type"] == "tool_error"
    assert span.status.status_code is StatusCode.ERROR
    assert span.status.description is None
    assert span.events == ()  # no exception event
    assert_no_secret_text(span, SECRET)


@pytest.mark.asyncio
async def test_cancel_running_is_cancelled_not_error(
    tools: InstrumentedToolSet, span_exporter: InMemorySpanExporter
) -> None:
    task = asyncio.create_task(tools.call("wave", {}))
    await asyncio.sleep(0.3)
    await tools.cancel_running()
    result = await asyncio.wait_for(task, timeout=5)

    span = only_span(span_exporter)
    assert result.text.startswith("interrupted:")
    assert span.attributes["palmimo.outcome"] == "cancelled"
    assert "error.type" not in span.attributes
    assert span.status.status_code is StatusCode.UNSET


@pytest.mark.asyncio
async def test_cancelled_caller_is_aborted_and_still_raises(
    tools: InstrumentedToolSet, span_exporter: InMemorySpanExporter
) -> None:
    task = asyncio.create_task(tools.call("wave", {}))
    await asyncio.sleep(0.3)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=5)

    span = only_span(span_exporter)
    assert span.attributes["palmimo.outcome"] == "aborted"
    assert span.attributes["error.type"] == "cancelled"
    assert span.status.status_code is StatusCode.ERROR


@pytest.mark.asyncio
@pytest.mark.parametrize(("name", "args"), [("wake_up", {}), ("nope", {}), ("wake_up", "{bad"), ("boom", {})])
async def test_results_match_the_plain_toolset(tools: InstrumentedToolSet, name: str, args: object) -> None:
    plain = AgentToolSet(Palmimo())
    plain.register(BoomTool)

    assert await tools.call(name, args) == await plain.call(name, args)


@pytest.mark.asyncio
async def test_parent_span_is_kept(
    tools: InstrumentedToolSet, tracer_provider: TracerProvider, span_exporter: InMemorySpanExporter
) -> None:
    with tracer_provider.get_tracer("test").start_as_current_span("invoke_agent palmimo") as parent:
        await tools.call("wake_up", {})

    tool_span = next(s for s in span_exporter.get_finished_spans() if s.name == "execute_tool wake_up")
    assert tool_span.parent is not None
    assert tool_span.parent.span_id == parent.get_span_context().span_id


@pytest.mark.asyncio
async def test_works_with_no_provider_configured() -> None:
    result = await InstrumentedToolSet(Palmimo()).call("wake_up", {})  # global no-op provider
    assert not result.is_error


def test_sdk_message_prefixes_still_match() -> None:
    """Pins the palmimo-sdk 0.1.5 wording that classify() depends on."""

    async def results() -> list[ToolResult]:
        toolset = AgentToolSet(Palmimo())
        return [await toolset.call("wake_up", "{bad"), await toolset.call("wake_up", {"unexpected": 1})]

    bad_json, bad_args = asyncio.run(results())
    assert bad_json.text.startswith("Invalid JSON arguments for tool")
    assert bad_args.text.startswith("Invalid arguments for tool")


@pytest.mark.asyncio
async def test_cancel_running_adds_a_span_event(
    tools: InstrumentedToolSet, span_exporter: InMemorySpanExporter
) -> None:
    task = asyncio.create_task(tools.call("wave", {}))
    await asyncio.sleep(0.3)
    await tools.cancel_running()
    await asyncio.wait_for(task, timeout=5)

    span = only_span(span_exporter)
    assert [e.name for e in span.events] == ["palmimo.tool.cancel_requested"]


@pytest.mark.asyncio
async def test_cancel_event_goes_to_the_running_call_when_calls_overlap(
    tools: InstrumentedToolSet, span_exporter: InMemorySpanExporter
) -> None:
    """The SDK serializes overlapping calls; a cancel must be noted on the call holding the robot, not the waiter."""
    first = asyncio.create_task(tools.call("wave", {}, tool_call_id="first"))
    await asyncio.sleep(0.3)
    second = asyncio.create_task(tools.call("wave", {}, tool_call_id="second"))
    await asyncio.sleep(0.05)  # second is now waiting for the SDK's call lock

    await tools.cancel_running()  # stops first
    await asyncio.wait_for(first, timeout=5)
    await asyncio.sleep(0.3)  # second now holds the robot
    await tools.cancel_running()  # stops second
    await asyncio.wait_for(second, timeout=5)

    spans = {s.attributes["gen_ai.tool.call.id"]: s for s in span_exporter.get_finished_spans()}
    for call_id in ("first", "second"):
        assert spans[call_id].attributes["palmimo.outcome"] == "cancelled", call_id
        assert [e.name for e in spans[call_id].events] == ["palmimo.tool.cancel_requested"], call_id


@pytest.mark.skipif(
    "display_locale" not in inspect.signature(AgentToolSet.__init__).parameters,
    reason="palmimo-sdk before 0.2 has no display options",
)
def test_display_options_reach_the_sdk_toolset() -> None:
    robot = Palmimo()
    options = {"display_tags": ["greeting"], "display_locale": "ja"}

    instrumented = InstrumentedToolSet(robot, **options)

    assert instrumented.to_openai_tools() == AgentToolSet(robot, **options).to_openai_tools()
