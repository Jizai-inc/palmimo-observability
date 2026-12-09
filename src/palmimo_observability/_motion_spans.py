"""One ``palmimo.motion`` span per motion, opened and closed from the frame loop.

The SDK has no motion-start / motion-end hook, so the facade calls :meth:`MotionSpans.before_frame`
and :meth:`MotionSpans.after_frame` around every ``step()``. A span opens on the first frame a
motion is actually stepped and closes when the motion ends: IDLE, another motion, a guard trip,
a cancel, a failure, ``disconnect()`` or process exit. IDLE gets no span.

Only the thread driving the robot calls these methods, except :meth:`add_event` (``cancel()``
from any thread) and :meth:`abort` (atexit / SIGTERM).
"""

from __future__ import annotations

from typing import Any

from opentelemetry import context, trace
from opentelemetry.trace import Span

from . import _attributes as attrs
from ._attributes import Outcome
from ._safety import never_raises
from ._spans import record_outcome, start_detached_span

IDLE = "idle"


class MotionSpans:
    def __init__(self, tracer: trace.Tracer) -> None:
        self._tracer = tracer
        self._span: Span | None = None
        self._motion: str | None = None
        self._cancelled_motion: str | None = None  # the motion whose span just closed as cancelled

    @property
    def span(self) -> Span | None:
        return self._span

    @never_raises
    def before_frame(self, motion: str, bus_connected: bool) -> None:
        """Make the open span match the motion this frame is about to step."""
        if self._span is not None and motion == self._motion:
            return
        if self._span is not None:
            self.close(Outcome.COMPLETED if motion == IDLE else Outcome.REPLACED)
        if motion != IDLE:
            self._open(motion, bus_connected)

    @never_raises
    def after_frame(self, motion: str, trip: str | None) -> None:
        """Close the span if the frame itself ended the motion: a guard tripped, or a one-shot finished."""
        if self._span is None:
            return
        if trip is not None:  # the SDK drops to IDLE on every trip; close even if it somehow did not
            self.close(Outcome.TRIPPED, trip)
        elif motion != self._motion:
            self.close(Outcome.COMPLETED if motion == IDLE else Outcome.REPLACED)

    def attach(self) -> object | None:
        """Make the open span current for this frame; pass the result to :func:`detach`."""
        return _attach(self._span) if self._span is not None else None

    @never_raises
    def add_event(self, name: str) -> None:
        span = self._span  # one read: cancel() may race a close on the robot thread
        if span is not None and span.is_recording():
            span.add_event(name)

    @never_raises
    def close(self, outcome: str, error_type: str | None = None) -> None:
        span, motion = self._span, self._motion
        if span is None:
            return
        self._span, self._motion = None, None
        self._cancelled_motion = motion if outcome == Outcome.CANCELLED else None
        record_outcome(span, outcome, error_type)
        span.end()

    @never_raises
    def abort(self) -> None:
        """Close the open span at process exit, so it is exported instead of lost."""
        self.close(Outcome.ABORTED)

    def _open(self, motion: str, bus_connected: bool) -> None:
        resumed = motion == self._cancelled_motion
        self._cancelled_motion = None
        attributes: dict[str, Any] = {
            attrs.PALMIMO_MOTION_NAME: motion,
            attrs.PALMIMO_SERVO_BUS_CONNECTED: bus_connected,
        }
        if resumed:
            attributes[attrs.PALMIMO_MOTION_RESUMED] = True
        span = start_detached_span(self._tracer, attrs.MOTION_SPAN_NAME, attributes)
        if span is not None:  # a failed start: no span, and the next frame tries again
            self._span, self._motion = span, motion


@never_raises
def _attach(span: Span) -> object:
    return context.attach(trace.set_span_in_context(span))


@never_raises
def detach(token: object | None) -> None:
    if token is not None:
        context.detach(token)  # type: ignore[arg-type]
