"""Turns changes in the facade's cached safety state into events, one frame at a time.

Every value read here is something the SDK already holds: attribute reads, no bus
access, nothing consumed (``drain_*_trips()`` stays available to the application).
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from opentelemetry import trace
from opentelemetry._logs import Logger

from . import _attributes as attrs
from ._attributes import ErrorType, Event
from ._events import Severity, emit_event
from ._incident import IncidentReporter
from ._safety import never_raises

if TYPE_CHECKING:
    from palmimo_sdk import Palmimo

# Severity of a thermal transition, by the state it moves to.
_THERMAL_SEVERITY = {
    "normal": Severity.INFO,
    "warm": Severity.WARN,
    "unmonitored": Severity.WARN,
    "hot": Severity.ERROR,
}


@dataclass(frozen=True)
class _Snapshot:
    overload_trip: object
    rail_trip: object
    thermal_state: str
    neck_lock: bool
    incident_path: Path | None
    motion: str

    @classmethod
    def of(cls, robot: Palmimo) -> _Snapshot:
        return cls(
            overload_trip=robot.last_overload_trip,
            rail_trip=robot.last_rail_trip,
            thermal_state=robot.neck_thermal_state.value,
            neck_lock=robot.neck_lock_active,
            incident_path=robot.last_incident_path,
            motion=robot.motion,
        )


class StepObserver:
    """Call :meth:`after_step` after every frame and :meth:`baseline` after each ``connect()``.

    Without an explicit baseline (a compute-only robot), the first frame becomes the baseline.
    """

    def __init__(self, logger: Logger) -> None:
        self._logger = logger
        self._incidents = IncidentReporter(logger)
        self._previous: _Snapshot | None = None

    @never_raises
    def baseline(self, robot: Palmimo) -> None:
        """Take the robot's current state as the reference: only later changes are reported."""
        self._previous = _Snapshot.of(robot)

    @never_raises
    def catch_up_incident(self, robot: Palmimo) -> None:
        """Report a dump written outside ``step()`` (``connect()`` and ``disconnect()`` flush an open window).

        Call before :meth:`baseline`, which would otherwise absorb the new path unreported.
        """
        current = _Snapshot.of(robot)
        previous = self._previous
        if previous is None or current.incident_path == previous.incident_path:
            return
        self._previous = replace(previous, incident_path=current.incident_path)
        if current.incident_path is not None:
            self._incidents.report(current.incident_path, wait=True)  # off the control loop: read it here

    def drain_incidents(self, timeout_s: float) -> None:
        """Wait for dumps still being read; see :meth:`IncidentReporter.drain`."""
        self._incidents.drain(timeout_s)

    @never_raises
    def after_step(self, robot: Palmimo) -> str | None:
        """Emit this frame's events. Returns the ``error.type`` of a guard trip this frame, if any."""
        current = _Snapshot.of(robot)
        previous, self._previous = self._previous, current
        if previous is None:
            return None  # baseline: a trip from an earlier session is not news
        trip: str | None = None
        if current.overload_trip is not previous.overload_trip and current.overload_trip is not None:
            self._overload_trip(current.overload_trip)
            trip = ErrorType.OVERLOAD_TRIP
        if current.rail_trip is not previous.rail_trip and current.rail_trip is not None:
            self._rail_trip(current.rail_trip)
            trip = trip or ErrorType.RAIL_TRIP
        if current.thermal_state != previous.thermal_state:
            self._thermal_transition(previous.thermal_state, current, robot.neck_temperature_c)
        if current.neck_lock != previous.neck_lock:
            emit_event(
                self._logger,
                Event.NECK_LOCK_CHANGED,
                Severity.WARN if current.neck_lock else Severity.INFO,
                {attrs.HW_ID: attrs.HW_ID_NECK, attrs.PALMIMO_NECK_LOCK_ACTIVE: current.neck_lock},
            )
        if current.incident_path != previous.incident_path and current.incident_path is not None:
            self._incidents.report(current.incident_path)
        if current.motion != previous.motion:
            emit_event(
                self._logger,
                Event.MOTION_CHANGED,
                Severity.INFO,
                {attrs.PALMIMO_MOTION_PREVIOUS: previous.motion, attrs.PALMIMO_MOTION_NAME: current.motion},
            )
        return trip

    def _overload_trip(self, trip: Any) -> None:
        attributes = {
            attrs.HW_ID: trip.motor,
            attrs.HW_TYPE: attrs.HW_TYPE_SERVO,
            attrs.PALMIMO_OVERLOAD_CHANNEL: trip.channel,
            attrs.PALMIMO_OVERLOAD_CURRENT_RAW: trip.current,
            attrs.PALMIMO_OVERLOAD_THRESHOLD_RAW: trip.threshold,
            attrs.PALMIMO_OVERLOAD_SAMPLES: trip.samples,
            attrs.PALMIMO_MOTION_NAME: trip.motion or None,
        }
        emit_event(self._logger, Event.OVERLOAD_TRIP, Severity.ERROR, attributes)
        _add_span_event(Event.MOTION_OVERLOAD_TRIP, attributes)

    def _rail_trip(self, trip: Any) -> None:
        attributes = {
            attrs.HW_ID: trip.motor,
            attrs.HW_TYPE: attrs.HW_TYPE_SERVO,
            attrs.PALMIMO_RAIL_VOLTAGE: trip.voltage,
            attrs.PALMIMO_RAIL_THRESHOLD: trip.threshold,
            attrs.PALMIMO_RAIL_SAMPLES: trip.samples,
            attrs.PALMIMO_MOTION_NAME: trip.motion or None,
        }
        emit_event(self._logger, Event.RAIL_TRIP, Severity.ERROR, attributes)
        _add_span_event(Event.MOTION_RAIL_TRIP, attributes)

    def _thermal_transition(self, previous_state: str, current: _Snapshot, temperature_c: float | None) -> None:
        emit_event(
            self._logger,
            Event.THERMAL_TRANSITION,
            _THERMAL_SEVERITY.get(current.thermal_state, Severity.WARN),
            {
                attrs.HW_ID: attrs.HW_ID_NECK,
                attrs.HW_TYPE: attrs.HW_TYPE_SERVO,
                attrs.PALMIMO_STATE_PREVIOUS: previous_state,
                attrs.HW_STATE: current.thermal_state,
                attrs.HW_TEMPERATURE: temperature_c,
                attrs.PALMIMO_NECK_LOCK_ACTIVE: current.neck_lock,
            },
        )


def _add_span_event(name: str, attributes: dict[str, Any]) -> None:
    span = trace.get_current_span()  # the palmimo.motion span the facade made current for this frame
    if span.is_recording():
        span.add_event(name, {k: v for k, v in attributes.items() if v is not None})
