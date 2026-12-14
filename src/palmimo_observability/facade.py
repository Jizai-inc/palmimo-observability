"""Facade instrumentation: ``palmimo.<method>`` spans, ``palmimo.motion`` spans and safety / motion events."""

from __future__ import annotations

import contextlib
import functools
import time
from collections.abc import Callable, Iterable, Iterator
from typing import Any, Final

from opentelemetry import _logs, metrics, trace
from opentelemetry.trace import Span
from palmimo_sdk import MotionCancelled, NeckPitchDegrees, NeckYawDegrees, Palmimo

from . import _attributes as attrs
from . import _shutdown
from ._attributes import Event, Outcome
from ._events import Severity, emit_event
from ._motion_spans import IDLE, MotionSpans, detach
from ._observer import StepObserver
from ._otel import ensure_configured, get_event_logger, get_tracer
from ._run_failures import RunFailures
from ._safety import never_raises
from ._spans import isolated_span, record_outcome
from ._throttle import Throttle
from .driver import ServoDriverTelemetry

__all__ = ["TRACED_METHODS", "InstrumentedPalmimo"]

# Methods that do real work when called. Gesture and gaze setters (forward(), wave(),
# look(), nod(), ...) only pick a target and return at once, and run() only steps the
# current motion: what they start is recorded as one palmimo.motion span per motion,
# opened and closed from step().
TRACED_METHODS: Final = (
    "connect",
    "disconnect",
    "wake",
    "sleep",
    "return_to_neutral",
    "perform_dance",
    "play_realtime",
    "play_keyframes",
    "set_expression",
    "say",
)

# Rare, explicit, self-contained performances: they keep a span of their own, and the motion
# spans their frames open nest under it and close with it.
_PLAY_METHODS: Final = frozenset({"perform_dance", "play_realtime", "play_keyframes"})

# Methods that return None when they had nothing to act on (no display / no speaker).
_NONE_MEANS_SKIPPED: Final = frozenset({"set_expression", "say"})

# look() may be called every frame by a face tracker: at most one gaze event per interval
# by default. An app whose tracker runs all day can pass a longer gaze_event_interval_s.
GAZE_EVENT_MIN_INTERVAL_S: Final = 1.0

# A hot neck refuses every one of those frames: at most one refusal event per method per interval.
REFUSAL_EVENT_MIN_INTERVAL_S: Final = 1.0


class InstrumentedPalmimo(Palmimo):
    """A :class:`Palmimo` facade that records spans for :data:`TRACED_METHODS` and safety events.

    Behaviour is unchanged: every method returns and raises exactly what the SDK does.
    Arguments (speech text, expression names, poses) are never recorded.

    *handle_sigterm*: on SIGTERM, close any open ``palmimo.motion`` span and flush before the
    process dies (see :mod:`palmimo_observability._shutdown`). Installed only while SIGTERM has
    its default action, so an application's own handler always wins. Pass ``False`` to opt out.

    *gaze_event_interval_s*: at most one ``palmimo.gaze.target_set`` event per this many seconds;
    each event counts the updates suppressed since the last one.
    """

    def __init__(
        self,
        *args: Any,
        tracer_provider: trace.TracerProvider | None = None,
        logger_provider: _logs.LoggerProvider | None = None,
        handle_sigterm: bool = True,
        gaze_event_interval_s: float = GAZE_EVENT_MIN_INTERVAL_S,
        **kwargs: Any,
    ) -> None:
        ensure_configured(tracer_provider, logger_provider)
        # Set before Palmimo.__init__, in case it calls an overridden method.
        self._obs_tracer_provider = tracer_provider
        self._obs_logger_provider = logger_provider
        self._obs_tracer = get_tracer(tracer_provider)
        self._obs_logger = get_event_logger(logger_provider)
        self._obs_observer = StepObserver(self._obs_logger)
        self._obs_motions = MotionSpans(self._obs_tracer)
        self._obs_run_failures = RunFailures(self._obs_logger)
        self._obs_recorded_failure: int | None = None  # id() of the exception step() already recorded
        self._obs_play_span: Span | None = None  # the perform_dance / play_* span in flight, for cancel()
        self._obs_gaze_throttle = Throttle(gaze_event_interval_s)
        self._obs_refusal_throttle = Throttle(REFUSAL_EVENT_MIN_INTERVAL_S)
        super().__init__(*args, **kwargs)
        _shutdown.register(self, handle_sigterm=handle_sigterm)

    # --- frame loop: motion spans and frame events ----------------------------
    def step(self) -> dict[str, int]:
        self._obs_recorded_failure = None  # ids are reused once an exception is freed
        self._obs_before_frame()
        token = self._obs_motions.attach()  # driver events and trips join the motion span
        try:
            positions = super().step()
        except BaseException as exc:
            detach(token)
            self._obs_record_failure(exc)
            raise
        try:
            trip = self._obs_observer.after_step(self)
        finally:
            detach(token)
        self._obs_after_frame(trip)
        return positions

    def run(self, *args: Any, **kwargs: Any) -> dict[str, int]:
        """:meth:`Palmimo.run`. No span of its own: its frames feed the ``palmimo.motion`` span."""
        self._obs_recorded_failure = None
        try:
            return super().run(*args, **kwargs)
        except MotionCancelled:
            self._obs_motions.close(Outcome.CANCELLED)  # an outcome, not an error
            raise
        except BaseException as exc:
            self._obs_record_failure(exc)
            raise

    # --- requests that only set a target --------------------------------------
    def cancel(self) -> None:
        self._obs_note_cancel()
        super().cancel()

    def nod(self) -> bool:
        return self._obs_check_refusal("nod", super().nod())

    def head_shake(self) -> bool:
        return self._obs_check_refusal("head_shake", super().head_shake())

    def look(self, pitch: Any = 0.0, yaw: Any = 0.0) -> bool:
        accepted = super().look(pitch, yaw)
        if accepted:
            self._obs_note_gaze(pitch, yaw)
        else:
            self._obs_check_refusal("look", accepted)
        return accepted

    # --- limp -----------------------------------------------------------------
    @contextlib.contextmanager
    def limp(self, joints: Iterable[str]) -> Iterator[None]:
        """:meth:`Palmimo.limp`, with one ``palmimo.limp`` span covering the whole ``with`` block."""
        joint_list = list(joints)
        with isolated_span(self._obs_tracer, "palmimo.limp") as span:
            self._obs_record_start(span, "limp")
            try:
                with super().limp(joint_list):
                    self._obs_limp_event(True, joint_list)
                    try:
                        yield
                    finally:
                        self._obs_limp_event(False, joint_list)
            except MotionCancelled:
                record_outcome(span, Outcome.CANCELLED)
                raise
            except BaseException as exc:
                record_outcome(span, Outcome.FAILED, type(exc).__qualname__)
                raise
            record_outcome(span, Outcome.COMPLETED)

    # --- telemetry-only helpers (never raise) ---------------------------------
    @never_raises
    def _obs_before_frame(self) -> None:
        self._obs_motions.before_frame(self.motion, self.is_connected)
        if isinstance(self.driver, ServoDriverTelemetry):
            self.driver._obs_set_motion(self.motion)  # the reads this frame's guards make belong to it

    @never_raises
    def _obs_after_frame(self, trip: str | None) -> None:
        self._obs_motions.after_frame(self.motion, trip)
        self._obs_run_failures.success()

    @never_raises
    def _obs_record_failure(self, exc: BaseException) -> None:
        """A frame or run() raised: close the motion span and count the failure, once per exception."""
        if id(exc) == self._obs_recorded_failure:
            return  # step() already recorded it on its way up through run()
        self._obs_recorded_failure = id(exc)
        error_type = type(exc).__qualname__
        if not isinstance(exc, Exception):  # KeyboardInterrupt, SystemExit: the app is stopping
            self._obs_motions.close(Outcome.ABORTED)
            return
        self._obs_motions.close(Outcome.FAILED, error_type)
        self._obs_run_failures.failure(error_type)

    @never_raises
    def _obs_abort_open_spans(self) -> None:
        """Process exit: close the open motion span so it is exported instead of lost."""
        self._obs_motions.close(Outcome.COMPLETED if self.motion == IDLE else Outcome.ABORTED)

    @never_raises
    def _obs_flush(self, timeout_millis: int) -> None:
        deadline = time.monotonic() + timeout_millis / 1000
        self._obs_observer.drain_incidents(timeout_millis / 1000)  # their events must be in the logs before the flush
        providers: list[Any] = [
            self._obs_tracer_provider or trace.get_tracer_provider(),
            self._obs_logger_provider or _logs.get_logger_provider(),
        ]
        driver = self.driver
        if isinstance(driver, ServoDriverTelemetry):  # its metrics and events may go to providers of its own
            providers.append(driver._obs_logger_provider or _logs.get_logger_provider())
            providers.append(driver._obs_meter_provider or metrics.get_meter_provider())
        flushed: set[int] = set()
        for provider in providers:
            remaining_millis = max(0, int((deadline - time.monotonic()) * 1000))
            if not remaining_millis:
                break
            force_flush = getattr(provider, "force_flush", None)  # the API's no-op providers have none
            if id(provider) not in flushed and callable(force_flush) and not _shutdown.is_closed(provider):
                flushed.add(id(provider))
                force_flush(remaining_millis)

    @never_raises
    def _obs_before_traced(self, method_name: str) -> None:
        if method_name == "disconnect":
            # A motion already stopped (stop() with no frame since) ended normally.
            self._obs_motions.close(Outcome.COMPLETED if self.motion == IDLE else Outcome.DISCONNECTED)
        elif method_name in _PLAY_METHODS:
            self._obs_motions.close(Outcome.REPLACED)  # a performance takes over the frame loop

    @never_raises
    def _obs_after_play(self, outcome: str, error_type: str | None = None) -> None:
        """Close a motion span the performance's own frames opened, with the performance."""
        self._obs_motions.close(outcome, error_type)

    @never_raises
    def _obs_record_start(self, span: Span, method_name: str) -> None:
        span.set_attribute(attrs.PALMIMO_OPERATION_NAME, method_name)
        span.set_attribute(attrs.PALMIMO_SERVO_BUS_CONNECTED, self.is_connected)
        if method_name in _PLAY_METHODS:
            span.set_attribute(attrs.PALMIMO_MOTION_NAME, self.motion)

    @never_raises
    def _obs_after(self, method_name: str, error_type: str | None) -> None:
        """Lifecycle events that follow a traced call."""
        if method_name == "connect":
            # Snapshot now, not on the next frame: connect()'s wake glide never calls step(), so the
            # next frame is already inside the first motion, after its start and the thermal guard's
            # first reading. Trips from an earlier session land in the baseline and stay quiet.
            self._obs_observer.catch_up_incident(self)  # connect() flushes the previous session's open window
            self._obs_observer.baseline(self)
            state, severity = ("failed", Severity.ERROR) if error_type else ("connected", Severity.INFO)
        elif method_name == "disconnect":
            self._obs_observer.catch_up_incident(self)  # disconnect() flushes an open window, even when it fails
            if error_type is not None:
                return
            state, severity = "disconnected", Severity.INFO
        else:
            return
        emit_event(
            self._obs_logger,
            Event.CONNECTION_CHANGED,
            severity,
            {attrs.PALMIMO_CONNECTION_STATE: state, attrs.ERROR_TYPE: error_type},
        )

    @never_raises
    def _obs_note_cancel(self) -> None:
        # cancel() usually arrives from another thread: one read of each span.
        self._obs_motions.add_event(Event.MOTION_CANCEL_REQUESTED)
        span = self._obs_play_span
        if span is not None and span.is_recording():
            span.add_event(Event.MOTION_CANCEL_REQUESTED)

    def _obs_check_refusal(self, method_name: str, accepted: bool) -> bool:
        if not accepted:
            self._obs_refused(method_name)
        return accepted

    @never_raises
    def _obs_refused(self, method_name: str) -> None:
        dropped = self._obs_refusal_throttle.admit(method_name)
        if dropped is None:
            return
        emit_event(
            self._obs_logger,
            Event.THERMAL_REFUSED,
            Severity.WARN,
            {
                attrs.PALMIMO_OPERATION_NAME: method_name,
                attrs.PALMIMO_NECK_THERMAL_STATE: self.neck_thermal_state.value,
                attrs.PALMIMO_NECK_LOCK_ACTIVE: self.neck_lock_active,
                attrs.PALMIMO_REFUSALS_SUPPRESSED: dropped or None,
            },
        )

    @never_raises
    def _obs_note_gaze(self, pitch: Any, yaw: Any) -> None:
        dropped = self._obs_gaze_throttle.admit()
        if dropped is None:
            return
        attributes: dict[str, Any] = {attrs.PALMIMO_GAZE_SUPPRESSED: dropped or None}
        attributes.update(_axis(pitch, NeckPitchDegrees, attrs.PALMIMO_GAZE_PITCH, attrs.PALMIMO_GAZE_PITCH_DEG))
        attributes.update(_axis(yaw, NeckYawDegrees, attrs.PALMIMO_GAZE_YAW, attrs.PALMIMO_GAZE_YAW_DEG))
        emit_event(self._obs_logger, Event.GAZE_TARGET_SET, Severity.INFO, attributes)

    @never_raises
    def _obs_limp_event(self, active: bool, joints: list[str]) -> None:
        emit_event(
            self._obs_logger,
            Event.LIMP_CHANGED,
            Severity.INFO,
            {attrs.PALMIMO_LIMP_ACTIVE: active, attrs.PALMIMO_JOINTS: joints},
        )


def _axis(value: Any, degrees_type: type, normalized_key: str, degrees_key: str) -> dict[str, float]:
    """A plain number or a ``*Normalized`` wrapper is normalized [-1, 1]; ``*Degrees`` stays degrees."""
    if isinstance(value, degrees_type):
        return {degrees_key: float(value.value)}
    return {normalized_key: float(getattr(value, "value", value))}


def _traced(method_name: str) -> Callable[..., Any]:
    original = getattr(Palmimo, method_name)
    is_play = method_name in _PLAY_METHODS

    @functools.wraps(original)
    def wrapper(self: InstrumentedPalmimo, *args: Any, **kwargs: Any) -> Any:
        self._obs_before_traced(method_name)
        with isolated_span(self._obs_tracer, attrs.FACADE_SPAN_PREFIX + method_name) as span:
            self._obs_record_start(span, method_name)
            outer_play_span = self._obs_play_span
            if is_play:
                self._obs_play_span = span
            try:
                result = original(self, *args, **kwargs)
            except MotionCancelled:
                record_outcome(span, Outcome.CANCELLED)  # an outcome, not an error
                if is_play:
                    self._obs_after_play(Outcome.CANCELLED)
                raise
            except BaseException as exc:
                record_outcome(span, Outcome.FAILED, type(exc).__qualname__)
                if is_play:
                    self._obs_after_play(Outcome.FAILED, type(exc).__qualname__)
                self._obs_after(method_name, type(exc).__qualname__)
                raise
            finally:
                self._obs_play_span = outer_play_span  # restore, in case performances nest
            if is_play:
                self._obs_after_play(Outcome.COMPLETED)
            skipped = method_name in _NONE_MEANS_SKIPPED and result is None
            record_outcome(span, Outcome.SKIPPED if skipped else Outcome.COMPLETED)
            self._obs_after(method_name, None)
            return result

    return wrapper


for _method in TRACED_METHODS:
    setattr(InstrumentedPalmimo, _method, _traced(_method))
del _method
