"""Servo metrics, fed from reads the SDK already makes. Every method records only and never raises."""

from __future__ import annotations

import time
from collections.abc import Callable, Collection, Mapping
from typing import TYPE_CHECKING

from opentelemetry.metrics import Meter
from palmimo_sdk.kinematics import DEG_PER_TICK, NEUTRAL

from . import _attributes as attrs
from ._attributes import Metric
from ._safety import never_raises

if TYPE_CHECKING:
    from palmimo_sdk import ServoTelemetry


def _servo(motor: str) -> dict[str, str]:
    return {attrs.HW_ID: motor, attrs.HW_TYPE: attrs.HW_TYPE_SERVO}


# A gauge exports only its last value, every 15 s or more: setting it at 30 Hz is wasted work on the control thread.
GAUGE_MIN_INTERVAL_S = 1.0


def _degrees(tick: int) -> float:
    return (tick - NEUTRAL) * DEG_PER_TICK


class ServoMetrics:
    """The servo instruments, created once per driver.

    Gauges are synchronous: each read sets the motor's value and the SDK exports the last
    one, so an idle robot keeps reporting its last reading. A motor missing from a read
    gets no value: the SDK treats it as unknown, not zero. Histograms hold one export interval
    (the exporters send them as deltas); the voltage and difference histograms keep only
    count, sum, min and max, which is what a spike or a stuck joint needs.
    """

    def __init__(self, meter: Meter, clock: Callable[[], float] = time.monotonic) -> None:
        self._temperature = meter.create_gauge(Metric.HW_TEMPERATURE, unit="Cel", description="Servo temperature")
        self._voltage = meter.create_gauge(Metric.HW_VOLTAGE, unit="V", description="Servo input voltage")
        self._current = meter.create_histogram(
            Metric.SERVO_CURRENT,
            unit="{raw}",
            description="Magnitude of servo present current, in the servo's raw units",
            explicit_bucket_boundaries_advisory=attrs.SERVO_CURRENT_BUCKETS,
        )
        self._voltage_range = meter.create_histogram(
            Metric.SERVO_VOLTAGE,
            unit="V",
            description="Servo input voltage per export interval",
            explicit_bucket_boundaries_advisory=[],
        )
        self._position = meter.create_gauge(Metric.SERVO_POSITION, unit="deg", description="Measured servo position")
        self._goal_position = meter.create_gauge(
            Metric.SERVO_GOAL_POSITION, unit="deg", description="Goal servo position last written"
        )
        self._position_difference = meter.create_histogram(
            Metric.SERVO_POSITION_DIFFERENCE,
            unit="deg",
            description="Magnitude of goal minus measured servo position per export interval",
            explicit_bucket_boundaries_advisory=[],
        )
        self._trajectory_difference = meter.create_histogram(
            Metric.SERVO_TRAJECTORY_DIFFERENCE,
            unit="deg",
            description="Magnitude of trajectory minus measured servo position per export interval",
            explicit_bucket_boundaries_advisory=[],
        )
        self._velocity = meter.create_histogram(
            Metric.SERVO_VELOCITY,
            unit="deg/s",
            description="Magnitude of servo angular speed per export interval",
            explicit_bucket_boundaries_advisory=[],
        )
        self._pwm = meter.create_histogram(
            Metric.SERVO_PWM,
            unit="%",
            description="Magnitude of servo output PWM per export interval",
            explicit_bucket_boundaries_advisory=[],
        )
        # Called 30 times a second for 18 motors on the control thread: build each attribute set once.
        self._motor_attributes: dict[str, dict[str, str]] = {}
        self._clock = clock  # the SDK's own guards use a monotonic clock too
        self._gauge_set_at: dict[str, float] = {}
        self._difference_attributes: dict[tuple[str, str, str | None], dict[str, str]] = {}
        self._errors = meter.create_counter(Metric.HW_ERRORS, unit="{error}", description="Servo error bits newly set")
        self._read_failures = meter.create_counter(
            Metric.DRIVER_READ_FAILURES, unit="{failure}", description="Failed servo bus reads"
        )

    def _servo(self, motor: str) -> dict[str, str]:
        found = self._motor_attributes.get(motor)
        if found is None:
            found = self._motor_attributes[motor] = _servo(motor)
        return found

    def _difference(self, motor: str, direction: str, motion: str | None) -> dict[str, str]:
        key = (motor, direction, motion)
        found = self._difference_attributes.get(key)
        if found is None:
            found = {**_servo(motor), attrs.PALMIMO_SERVO_DIRECTION: direction}
            if motion is not None:
                found[attrs.PALMIMO_MOTION_NAME] = motion
            self._difference_attributes[key] = found
        return found

    @never_raises
    def record_telemetry(
        self,
        read: ServoTelemetry,
        goals: Mapping[str, int] | None = None,
        *,
        no_difference: Collection[str] = (),
        motion: str | None = None,
    ) -> None:
        """Record one read. *goals* is motor -> goal tick, for the motors whose goal is known;
        *no_difference* lists motors whose position difference means nothing right now."""
        due = self._gauges_due({*read.temperature, *read.voltage, *read.position})
        for motor, celsius in read.temperature.items():
            if motor in due:
                self._temperature.set(celsius, self._servo(motor))
        for motor, volts in read.voltage.items():
            if motor in due:
                self._voltage.set(volts, self._servo(motor))
            self._voltage_range.record(volts, self._servo(motor))
        for motor, raw in read.current.items():
            self._current.record(
                abs(raw), self._servo(motor)
            )  # the sign is direction; the overload guard uses |current|
        # Absent on a palmimo-sdk whose ServoTelemetry predates velocity/pwm.
        for motor, speed in getattr(read, "velocity", {}).items():
            self._velocity.record(abs(speed), self._servo(motor))
        for motor, duty in getattr(read, "pwm", {}).items():
            self._pwm.record(abs(duty), self._servo(motor))
        trajectories = getattr(read, "position_trajectory", {})
        for motor, tick in read.position.items():
            goal = None if goals is None else goals.get(motor)
            if motor in due:
                self._position.set(_degrees(tick), self._servo(motor))
                if goal is not None:
                    self._goal_position.set(_degrees(goal), self._servo(motor))
            if goal is not None and motor not in no_difference:
                direction = attrs.ServoDirection.POSITIVE if goal >= tick else attrs.ServoDirection.NEGATIVE
                self._position_difference.record(
                    abs(goal - tick) * DEG_PER_TICK, self._difference(motor, direction, motion)
                )
                trajectory = trajectories.get(motor)
                if trajectory is not None:
                    direction = attrs.ServoDirection.POSITIVE if trajectory >= tick else attrs.ServoDirection.NEGATIVE
                    self._trajectory_difference.record(
                        abs(trajectory - tick) * DEG_PER_TICK, self._difference(motor, direction, motion)
                    )

    def _gauges_due(self, motors: Collection[str]) -> set[str]:
        """The motors whose gauges to set now: at most once per :data:`GAUGE_MIN_INTERVAL_S` each."""
        now = self._clock()
        due = set()
        for motor in motors:
            last = self._gauge_set_at.get(motor)
            if last is None or now - last >= GAUGE_MIN_INTERVAL_S:
                self._gauge_set_at[motor] = now
                due.add(motor)
        return due

    @never_raises
    def record_new_error_bits(self, motor: str, names: list[str]) -> None:
        for name in names:
            self._errors.add(1, {**_servo(motor), attrs.ERROR_TYPE: name})

    @never_raises
    def record_read_failure(self, operation: str, error_type: str) -> None:
        self._read_failures.add(1, {attrs.PALMIMO_DRIVER_OPERATION: operation, attrs.ERROR_TYPE: error_type})
