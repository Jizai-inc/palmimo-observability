"""Span helpers shared by every instrumented class."""

from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager
from typing import Any, Final

from opentelemetry import trace
from opentelemetry.trace import INVALID_SPAN, Span, SpanKind, Status, StatusCode

from . import _attributes as attrs
from ._safety import never_raises

# Privacy defaults for every span the library starts: no exception events (they carry
# the message and stack trace) and no automatic "Type: message" status description.
SPAN_OPTIONS: Final[dict[str, Any]] = {
    "kind": SpanKind.INTERNAL,
    "record_exception": False,
    "set_status_on_exception": False,
}


@contextmanager
def isolated_span(tracer: trace.Tracer, name: str, **options: Any) -> Iterator[Span]:
    """``tracer.start_as_current_span`` with :data:`SPAN_OPTIONS`, made safe to wrap robot work in.

    The OTel SDK does not catch errors from span processors, so an app-supplied provider can
    raise when a span starts or ends. Here a failed start yields a non-recording span and
    the block still runs; a failed end is logged and dropped. The block's own result or
    exception always reaches the caller unchanged. Every span in this library starts here.
    """
    entered = _enter(tracer, name, {**SPAN_OPTIONS, **options})
    if entered is None:
        yield INVALID_SPAN
        return
    manager, span = entered
    try:
        yield span
    except BaseException as exc:
        _exit(manager, exc)
        raise
    _exit(manager, None)


@never_raises
def _enter(tracer: trace.Tracer, name: str, options: dict[str, Any]) -> tuple[AbstractContextManager[Span], Span]:
    manager = tracer.start_as_current_span(name, **options)
    return manager, manager.__enter__()


@never_raises
def _exit(manager: AbstractContextManager[Span], exc: BaseException | None) -> None:
    if exc is None:
        manager.__exit__(None, None, None)
    else:
        manager.__exit__(type(exc), exc, exc.__traceback__)


@never_raises
def start_detached_span(tracer: trace.Tracer, name: str, attributes: dict[str, Any], **options: Any) -> Span | None:
    """Start a span that is not made current and outlives this call; ``None`` if the start failed.

    For spans whose start and end happen in different calls (``palmimo.motion``). The caller ends it.
    *options* override :data:`SPAN_OPTIONS` and may carry ``start_time``.
    """
    return tracer.start_span(name, attributes=attributes, **{**SPAN_OPTIONS, **options})


@never_raises
def record_outcome(span: Span, outcome: str, error_type: str | None = None) -> None:
    """Set ``palmimo.outcome``; with an *error_type*, also ``error.type`` and status ERROR."""
    span.set_attribute(attrs.PALMIMO_OUTCOME, outcome)
    if error_type is not None:
        span.set_attribute(attrs.ERROR_TYPE, error_type)
        span.set_status(Status(StatusCode.ERROR))  # no description: it could carry sensitive text
