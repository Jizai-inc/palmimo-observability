"""Servo events and metrics from the return values of reads the SDK already makes.

The driver never starts a read of its own: it only looks at what comes back from
calls the SDK's guards and flight recorder make anyway, so the bus sees exactly the
same traffic with or without instrumentation. Results and exceptions reach the
caller unchanged.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterable, Sequence
from typing import Any, Final, TypeVar

from opentelemetry import _logs, metrics
from palmimo_sdk import (
    SAFE_MAX_TICK,
    SAFE_MIN_TICK,
    DynamixelDriver,
    HardwareErrorRead,
    ServoPositions,
    ServoTelemetry,
    describe_hardware_error,
    palmimo_motor_ids,
)
from palmimo_sdk.kinematics import NEUTRAL

from . import _attributes as attrs
from ._attributes import DriverEvent, ErrorType
from ._events import Severity, emit_event
from ._metrics import ServoMetrics
from ._otel import ensure_configured, get_event_logger, get_meter
from ._safety import never_raises
from ._throttle import Throttle

__all__ = ["InstrumentedDynamixelDriver", "ServoDriverTelemetry"]

# The SDK logs repeated read failures at most every 5 s (READ_FAILURE_LOG_INTERVAL_S); match it.
FAILURE_EVENT_MIN_INTERVAL_S: Final = 5.0

# A flaky cable flips a motor between silent and answering on every guard sweep: same limit, per motor.
SILENCE_EVENT_MIN_INTERVAL_S: Final = 5.0

R = TypeVar("R")


class ServoDriverTelemetry:
    """Mixin for any :class:`palmimo_sdk.ServoDriver`; list it *before* the driver class.

    ``class MyInstrumentedDriver(ServoDriverTelemetry, MySimulatorDriver): ...``
    """

    def __init__(
        self,
        *args: Any,
        logger_provider: _logs.LoggerProvider | None = None,
        meter_provider: metrics.MeterProvider | None = None,
        **kwargs: Any,
    ) -> None:
        ensure_configured(logger_provider, meter_provider)
        self._obs_logger_provider = logger_provider  # None: the globals; the facade flushes these on exit
        self._obs_meter_provider = meter_provider
        self._obs_logger = get_event_logger(logger_provider)
        self._obs_metrics = ServoMetrics(get_meter(meter_provider))
        self._obs_lock = threading.Lock()
        self._obs_bits: dict[str, int] = {}
        self._obs_silent: set[str] = set()
        self._obs_goals: dict[str, int] = {}  # last goal written per motor, as the SDK's flight recorder keeps it
        self._obs_unpowered: set[str] = set()  # torque switched off since connect(): their goals mean nothing
        self._obs_motion: str | None = None
        self._obs_failure_throttle = Throttle(FAILURE_EVENT_MIN_INTERVAL_S)  # per operation
        self._obs_silence_throttle = Throttle(SILENCE_EVENT_MIN_INTERVAL_S)  # per motor
        super().__init__(*args, **kwargs)

    # --- lifecycle ---------------------------------------------------------------
    def connect(self) -> None:
        super().connect()  # type: ignore[misc]
        self._obs_reset()

    # --- observed writes -----------------------------------------------------------
    def write_positions(self, positions: dict[str, int]) -> None:
        super().write_positions(positions)  # type: ignore[misc]
        self._obs_remember_goals(positions)

    def set_torque_enabled(self, enabled: bool, motors: Sequence[str] | None = None) -> None:
        super().set_torque_enabled(enabled, motors)  # type: ignore[misc]
        self._obs_torque_changed(enabled, motors)

    def _obs_set_motion(self, motion: str | None) -> None:
        """Name the motion the next frame's reads belong to (``None``: unknown). Set by the facade."""
        self._obs_motion = motion

    # --- observed reads ------------------------------------------------------------
    def read_hardware_errors(self, motors: Sequence[str] | None = None) -> HardwareErrorRead:
        read = self._obs_call("read_hardware_errors", super().read_hardware_errors, motors)  # type: ignore[misc]
        self._obs_hardware_errors(read)
        self._obs_sweep("read_hardware_errors", read.silent, read.unreached, read.errors)
        return read

    def read_telemetry(self, motors: Sequence[str] | None = None) -> ServoTelemetry:
        read = self._obs_call("read_telemetry", super().read_telemetry, motors)  # type: ignore[misc]
        self._obs_record_telemetry(read)
        self._obs_sweep("read_telemetry", read.silent, read.unreached, read.temperature)
        return read

    def read_positions_span(self, motors: Sequence[str] | None = None) -> ServoPositions:
        read = self._obs_call("read_positions_span", super().read_positions_span, motors)  # type: ignore[misc]
        self._obs_sweep("read_positions_span", read.silent, read.unreached, read.positions)
        return read

    # --- helpers -------------------------------------------------------------------
    def _obs_call(self, operation: str, read: Callable[[Sequence[str] | None], R], motors: Sequence[str] | None) -> R:
        try:
            return read(motors)
        except (NotImplementedError, KeyError):
            raise  # the SDK reads both as a missing capability (see its flight recorder): not a bus failure
        except Exception as exc:
            self._obs_failed(operation, type(exc).__qualname__)
            raise

    @never_raises
    def _obs_remember_goals(self, positions: dict[str, int]) -> None:
        # Same rule as the SDK's flight recorder: clamped to the safe range, unnamed motors at NEUTRAL.
        # The SDK clamped (and warned) already; clamping again here stays quiet.
        with self._obs_lock:
            self._obs_goals = {
                motor: max(SAFE_MIN_TICK, min(SAFE_MAX_TICK, positions.get(motor, NEUTRAL)))
                for motor in palmimo_motor_ids()
                if motor not in self._obs_unpowered
            }

    @never_raises
    def _obs_torque_changed(self, enabled: bool, motors: Sequence[str] | None) -> None:
        names = list(palmimo_motor_ids() if motors is None else motors)
        with self._obs_lock:
            if enabled:
                self._obs_unpowered.difference_update(names)
            else:
                self._obs_unpowered.update(names)
                for motor in names:
                    self._obs_goals.pop(motor, None)

    @never_raises
    def _obs_record_telemetry(self, read: ServoTelemetry) -> None:
        with self._obs_lock:
            goals = self._obs_goals
            latched = [motor for motor, bits in self._obs_bits.items() if bits]
        self._obs_metrics.record_telemetry(read, goals, no_difference=latched, motion=self._obs_motion)

    @never_raises
    def _obs_reset(self) -> None:
        with self._obs_lock:
            self._obs_bits.clear()
            self._obs_silent.clear()
            self._obs_goals = {}
            self._obs_unpowered.clear()
        self._obs_failure_throttle.clear()
        self._obs_silence_throttle.clear()

    @never_raises
    def _obs_hardware_errors(self, read: HardwareErrorRead) -> None:
        events: list[tuple[Severity, dict[str, Any]]] = []
        new_bits: list[tuple[str, int]] = []
        with self._obs_lock:
            for motor, bits in read.errors.items():
                previous = self._obs_bits.get(motor)
                self._obs_bits[motor] = bits
                if newly_set := bits & ~(previous or 0):  # bits latched before this connection count too, once
                    new_bits.append((motor, newly_set))
                if previous is None:
                    if bits:  # latched before this connection: report once
                        events.append((Severity.ERROR, _error_attributes(motor, bits, None, preexisting=True)))
                elif bits != previous:
                    severity = Severity.INFO if bits == 0 else Severity.ERROR
                    events.append((severity, _error_attributes(motor, bits, previous, preexisting=False)))
        for severity, attributes in events:  # emit outside the lock
            emit_event(self._obs_logger, DriverEvent.ERROR_DETECTED, severity, attributes)
        for motor, bits in new_bits:
            self._obs_metrics.record_new_error_bits(motor, _error_names(bits))

    @never_raises
    def _obs_sweep(
        self, operation: str, silent: Sequence[str], unreached: Sequence[str], answered: Iterable[str]
    ) -> None:
        if unreached and not silent:
            # No motor to blame, so the request itself did not get through: a loose cable looks like this.
            self._obs_failed(operation, ErrorType.UNREACHED)
        with self._obs_lock:
            newly_silent = [m for m in silent if m not in self._obs_silent]
            self._obs_silent.update(newly_silent)
            self._obs_silent.difference_update(answered)
        for motor in newly_silent:
            dropped = self._obs_silence_throttle.admit(motor)
            if dropped is None:
                continue
            emit_event(
                self._obs_logger,
                DriverEvent.MOTOR_SILENT,
                Severity.WARN,
                {
                    attrs.HW_ID: motor,
                    attrs.HW_TYPE: attrs.HW_TYPE_SERVO,
                    attrs.PALMIMO_DRIVER_OPERATION: operation,
                    attrs.PALMIMO_DRIVER_SILENCE_COUNT: dropped + 1,
                },
            )

    @never_raises
    def _obs_failed(self, operation: str, error_type: str) -> None:
        """*error_type*: the exception's class name only (messages can hold paths), or an :class:`ErrorType`."""
        self._obs_metrics.record_read_failure(operation, error_type)  # every failure, unlike the event
        dropped = self._obs_failure_throttle.admit(operation)
        if dropped is None:
            return
        emit_event(
            self._obs_logger,
            DriverEvent.COMMUNICATION_FAILED,
            Severity.WARN,
            {
                attrs.PALMIMO_DRIVER_OPERATION: operation,
                attrs.ERROR_TYPE: error_type,
                attrs.PALMIMO_DRIVER_FAILURE_COUNT: dropped + 1,
            },
        )


def _error_attributes(motor: str, bits: int, previous: int | None, *, preexisting: bool) -> dict[str, Any]:
    names = _error_names(bits)
    return {
        attrs.HW_ID: motor,
        attrs.HW_TYPE: attrs.HW_TYPE_SERVO,
        attrs.PALMIMO_HARDWARE_ERROR_BITS: bits,
        attrs.PALMIMO_HARDWARE_ERROR_NAMES: names or None,
        attrs.PALMIMO_HARDWARE_ERROR_BITS_PREVIOUS: previous,
        attrs.PALMIMO_HARDWARE_PREEXISTING: True if preexisting else None,
    }


def _error_names(bits: int) -> list[str]:
    return [name for name in describe_hardware_error(bits).split(",") if name != "-"]


class InstrumentedDynamixelDriver(ServoDriverTelemetry, DynamixelDriver):
    """:class:`palmimo_sdk.DynamixelDriver` with servo events and metrics.

    Takes the same arguments, plus ``logger_provider=`` and ``meter_provider=``.
    """
