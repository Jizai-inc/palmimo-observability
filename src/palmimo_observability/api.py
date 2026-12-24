"""Spans and events for application code: speech, vision, app state, anything the SDK doesn't see.

Nothing sensitive is recorded automatically. Arguments, return values, exception
messages and stack traces never reach an exporter unless the caller records them
explicitly, for example with ``s.record_exception(exc)`` on the span ``span()`` yields.
"""

from __future__ import annotations

import asyncio
import functools
import inspect
import logging
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from typing import Any, Literal, overload

from opentelemetry import _logs, trace
from opentelemetry.trace import Span, SpanKind

from ._attributes import ErrorType, Outcome
from ._events import Severity, emit_event
from ._otel import get_event_logger, get_tracer
from ._safety import never_raises
from ._spans import isolated_span, record_outcome, start_detached_span

__all__ = ["emit_app_event", "record_span", "span", "traced"]

_logger = logging.getLogger("palmimo_observability")

APP_SPAN_PREFIX = "palmimo.app."

_SCALARS = (str, bool, int, float)


def _clean(attributes: Mapping[str, Any] | None) -> dict[str, Any]:
    """Keep OTel-compatible values: scalars and homogeneous lists/tuples of them; drop the rest."""
    clean: dict[str, Any] = {}
    for key, value in (attributes or {}).items():
        if isinstance(value, _SCALARS):
            clean[key] = value
        elif (
            isinstance(value, (list, tuple))
            and value
            and isinstance(value[0], _SCALARS)
            and all(type(v) is type(value[0]) for v in value)
        ):
            clean[key] = tuple(value)
        else:
            # The key only: the value is exactly what must not be written anywhere.
            _logger.debug("palmimo_observability: dropped attribute %r (%s)", key, type(value).__name__)
    return clean


@contextmanager
def span(
    name: str,
    *,
    kind: SpanKind = SpanKind.INTERNAL,
    attributes: Mapping[str, Any] | None = None,
    start_time: int | None = None,
    tracer_provider: trace.TracerProvider | None = None,
) -> Iterator[Span]:
    """Run a block inside a span; nests under any active facade, tool or app span.

    *start_time* (epoch nanoseconds, as OTel takes it) starts the span in the past, for a
    block that begins when something earlier already happened; ``None`` starts it now.

    On exit sets ``palmimo.outcome``: ``completed``, ``cancelled`` (``asyncio.CancelledError``)
    or ``failed``. A failure also sets status ERROR and ``error.type`` to the exception's
    class name. Exceptions are re-raised unchanged.
    """
    options: dict[str, Any] = {"kind": kind, "attributes": _clean(attributes)}
    if start_time is not None:
        options["start_time"] = start_time
    with isolated_span(get_tracer(tracer_provider), name, **options) as s:
        try:
            yield s
        except asyncio.CancelledError:
            record_outcome(s, Outcome.CANCELLED, ErrorType.CANCELLED)
            raise
        except BaseException as exc:
            record_outcome(s, Outcome.FAILED, type(exc).__qualname__)
            raise
        record_outcome(s, Outcome.COMPLETED)


@never_raises
def record_span(
    name: str,
    *,
    start_time: int,
    end_time: int,
    kind: SpanKind = SpanKind.INTERNAL,
    attributes: Mapping[str, Any] | None = None,
    tracer_provider: trace.TracerProvider | None = None,
) -> None:
    """Record an interval that has already ended as one span, under the active span if any.

    Times are epoch nanoseconds. An end before the start is recorded as a zero-duration span.
    Sets ``palmimo.outcome`` to ``completed``. Never raises.
    """
    s = start_detached_span(get_tracer(tracer_provider), name, _clean(attributes), kind=kind, start_time=start_time)
    if s is None:
        return
    record_outcome(s, Outcome.COMPLETED)
    s.end(end_time=max(start_time, end_time))


@overload
def traced[**P, R](name: Callable[P, R], /) -> Callable[P, R]: ...
@overload
def traced[**P, R](
    name: str | None = None,
    /,
    *,
    kind: SpanKind = SpanKind.INTERNAL,
    attributes: Mapping[str, Any] | None = None,
    tracer_provider: trace.TracerProvider | None = None,
) -> Callable[[Callable[P, R]], Callable[P, R]]: ...
def traced(
    name: str | Callable[..., Any] | None = None,
    /,
    *,
    kind: SpanKind = SpanKind.INTERNAL,
    attributes: Mapping[str, Any] | None = None,
    tracer_provider: trace.TracerProvider | None = None,
) -> Any:
    """Decorator: each call runs inside :func:`span`. Works on ``def`` and ``async def``.

    The default span name is ``palmimo.app.<function name>``. Arguments and return
    values are never read. ``@traced`` and ``@traced(...)`` both work.
    """
    if callable(name):  # bare @traced
        return traced()(name)

    def decorate[**P, R](func: Callable[P, R]) -> Callable[P, R]:
        if inspect.isgeneratorfunction(func) or inspect.isasyncgenfunction(func):
            # The span would close when the generator is created, before any work runs.
            raise TypeError(f"@traced does not support generator functions: {func.__qualname__}")
        span_name = name or APP_SPAN_PREFIX + func.__name__

        if inspect.iscoroutinefunction(func):

            @functools.wraps(func)
            async def async_wrapper(*args: P.args, **kwargs: P.kwargs) -> Any:
                with span(span_name, kind=kind, attributes=attributes, tracer_provider=tracer_provider):
                    return await func(*args, **kwargs)  # type: ignore[misc]

            return async_wrapper  # type: ignore[return-value]

        @functools.wraps(func)
        def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
            with span(span_name, kind=kind, attributes=attributes, tracer_provider=tracer_provider):
                return func(*args, **kwargs)

        return wrapper

    return decorate


def emit_app_event(
    name: str,
    *,
    attributes: Mapping[str, Any] | None = None,
    severity: Literal["info", "warn", "error"] = "info",
    logger_provider: _logs.LoggerProvider | None = None,
) -> None:
    """Emit a named event; it carries the active span's trace and span IDs. Never raises."""
    level = getattr(Severity, str(severity).upper(), None)
    if level is None:
        _logger.debug("palmimo_observability: unknown severity %r, using info", severity)
        level = Severity.INFO
    emit_event(get_event_logger(logger_provider), name, level, _clean(attributes))
