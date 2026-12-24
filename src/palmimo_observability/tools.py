"""``execute_tool`` spans for :class:`palmimo_sdk.agent.AgentToolSet`."""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Iterable
from typing import Any

from opentelemetry import trace
from opentelemetry.trace import Span
from palmimo_sdk.agent import AgentToolSet, PalmimoLike, Tool, ToolResult

from . import _attributes as attrs
from ._attributes import ErrorType, Outcome
from ._otel import ensure_configured, get_tracer
from ._safety import never_raises
from ._spans import isolated_span, record_outcome

__all__ = ["InstrumentedToolSet"]

# Prefixes of the ToolResult texts AgentToolSet.call() produces in palmimo-sdk 0.1.5.
# tests/test_tools.py pins each one, so an SDK upgrade that rewords them fails loudly.
_INVALID_ARGUMENT_PREFIXES = ("Invalid JSON arguments for tool", "Invalid arguments for tool")
_INTERRUPTED_PREFIX = "interrupted:"

# A tool name the model invented is untrusted text: keep it short, and keep it out of the span name.
_MAX_UNKNOWN_TOOL_NAME = 64


def classify(*, known_tool: bool, result: ToolResult) -> tuple[str, str | None]:
    """Map one ``call()`` result to ``(palmimo.outcome, error.type)``."""
    if not known_tool:
        return Outcome.REJECTED, ErrorType.UNKNOWN_TOOL
    if result.is_error:
        if result.text.startswith(_INVALID_ARGUMENT_PREFIXES):
            return Outcome.REJECTED, ErrorType.INVALID_ARGUMENTS
        return Outcome.FAILED, ErrorType.TOOL_ERROR
    if result.text.startswith(_INTERRUPTED_PREFIX):
        return Outcome.CANCELLED, None
    return Outcome.COMPLETED, None


class InstrumentedToolSet(AgentToolSet):
    """An :class:`AgentToolSet` that records one ``execute_tool`` span per :meth:`call`.

    Behaviour is unchanged: :meth:`call` returns and raises exactly what the SDK does.
    Arguments, result text and exception messages are never recorded.

    *untraced*: tool names whose calls get no span, for a tool an app calls in a loop all day
    (a visitor tracker, say) where one span per call says nothing the robot's motion spans don't.
    """

    def __init__(
        self,
        robot: PalmimoLike,
        *,
        include: Iterable[str] | None = None,
        exclude: Iterable[str] | None = None,
        untraced: Iterable[str] = (),
        tracer_provider: trace.TracerProvider | None = None,
        **options: Any,
    ) -> None:
        ensure_configured(tracer_provider)
        # Passed through so options added in later palmimo-sdk releases (display_tags,
        # display_locale in 0.2) keep this a drop-in replacement for AgentToolSet.
        super().__init__(robot, include=include, exclude=exclude, **options)
        self._untraced = frozenset(untraced)
        self._observed_robot = robot
        self._tracer = get_tracer(tracer_provider)
        # execute_tool spans in arrival order. AgentToolSet.call() serializes callers with a FIFO
        # asyncio.Lock, so the first entry is the call holding the robot: the one cancel_running() stops.
        self._spans_in_line: deque[Span] = deque()

    async def call(self, name: str, args: dict[str, Any] | str, *, tool_call_id: str | None = None) -> ToolResult:
        if name in self._untraced:
            return await super().call(name, args)
        tool_cls = self.tool_models.get(name)
        span_name = f"execute_tool {name}" if tool_cls is not None else "execute_tool"
        with isolated_span(self._tracer, span_name) as span:
            self._record_start(span, name, tool_cls, tool_call_id)
            self._spans_in_line.append(span)
            try:
                result = await super().call(name, args)
            except asyncio.CancelledError:
                # The caller's own task was cancelled; the SDK re-raises after the robot has stopped.
                record_outcome(span, Outcome.ABORTED, ErrorType.CANCELLED)
                raise
            except BaseException as exc:  # call() should not raise; record it if it ever does
                record_outcome(span, Outcome.FAILED, type(exc).__qualname__)
                raise
            finally:
                self._spans_in_line.remove(span)
            self._record_result(span, tool_cls is not None, result)
            return result

    async def cancel_running(self) -> None:
        self._note_cancel()
        await super().cancel_running()

    @never_raises
    def _note_cancel(self) -> None:
        if not self.is_busy() or not self._spans_in_line:
            return  # the SDK only cancels a call that holds the robot
        span = self._spans_in_line[0]
        if span.is_recording():
            span.add_event(attrs.Event.TOOL_CANCEL_REQUESTED)

    @never_raises
    def _record_start(self, span: Span, name: str, tool_cls: type[Tool] | None, tool_call_id: str | None) -> None:
        span.set_attribute(attrs.GEN_AI_OPERATION_NAME, attrs.GEN_AI_OPERATION_EXECUTE_TOOL)
        span.set_attribute(attrs.GEN_AI_TOOL_TYPE, attrs.GEN_AI_TOOL_TYPE_FUNCTION)
        span.set_attribute(attrs.GEN_AI_TOOL_NAME, name if tool_cls else name[:_MAX_UNKNOWN_TOOL_NAME])
        if tool_call_id:
            span.set_attribute(attrs.GEN_AI_TOOL_CALL_ID, tool_call_id)
        if tool_cls is not None:
            span.set_attribute(attrs.PALMIMO_TOOL_LONG_RUNNING, tool_cls.long_running)
            span.set_attribute(attrs.PALMIMO_TOOL_DRIVES_SERVOS, tool_cls.drives_servos)
        span.set_attribute(attrs.PALMIMO_SERVO_BUS_CONNECTED, self._bus_connected())

    def _bus_connected(self) -> bool:
        driver = getattr(self._observed_robot, "driver", None)
        return bool(driver is not None and driver.is_connected)

    @never_raises
    def _record_result(self, span: Span, known_tool: bool, result: ToolResult) -> None:
        span.set_attribute(attrs.PALMIMO_TOOL_RESULT_IS_ERROR, result.is_error)
        outcome, error_type = classify(known_tool=known_tool, result=result)
        record_outcome(span, outcome, error_type)
