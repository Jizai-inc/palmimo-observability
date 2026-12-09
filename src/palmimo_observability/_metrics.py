"""Servo metrics, fed from reads the SDK already makes. Every method records only and never raises."""

from __future__ import annotations

from typing import TYPE_CHECKING

from opentelemetry.metrics import Meter

from . import _attributes as attrs
from ._attributes import Metric
from ._safety import never_raises

if TYPE_CHECKING:
    from palmimo_sdk import ServoTelemetry


def _servo(motor: str) -> dict[str, str]:
    return {attrs.HW_ID: motor, attrs.HW_TYPE: attrs.HW_TYPE_SERVO}


class ServoMetrics:
    """The five servo instruments, created once per driver.

    Gauges are synchronous: each read sets the motor's value and the SDK exports the last
    one, so an idle robot keeps reporting its last reading. A motor missing from a read
    gets no value: the SDK treats it as unknown, not zero.
    """

    def __init__(self, meter: Meter) -> None:
        self._temperature = meter.create_gauge(Metric.HW_TEMPERATURE, unit="Cel", description="Servo temperature")
        self._voltage = meter.create_gauge(Metric.HW_VOLTAGE, unit="V", description="Servo input voltage")
        self._current = meter.create_histogram(
            Metric.SERVO_CURRENT,
            unit="{raw}",
            description="Magnitude of servo present current, in the servo's raw units",
            explicit_bucket_boundaries_advisory=attrs.SERVO_CURRENT_BUCKETS,
        )
        self._errors = meter.create_counter(Metric.HW_ERRORS, unit="{error}", description="Servo error bits newly set")
        self._read_failures = meter.create_counter(
            Metric.DRIVER_READ_FAILURES, unit="{failure}", description="Failed servo bus reads"
        )

    @never_raises
    def record_telemetry(self, read: ServoTelemetry) -> None:
        for motor, celsius in read.temperature.items():
            self._temperature.set(celsius, _servo(motor))
        for motor, volts in read.voltage.items():
            self._voltage.set(volts, _servo(motor))
        for motor, raw in read.current.items():
            self._current.record(abs(raw), _servo(motor))  # the sign is direction; the overload guard uses |current|

    @never_raises
    def record_new_error_bits(self, motor: str, names: list[str]) -> None:
        for name in names:
            self._errors.add(1, {**_servo(motor), attrs.ERROR_TYPE: name})

    @never_raises
    def record_read_failure(self, operation: str, error_type: str) -> None:
        self._read_failures.add(1, {attrs.PALMIMO_DRIVER_OPERATION: operation, attrs.ERROR_TYPE: error_type})
