"""Step 5b: servo metrics from the driver, fed only by reads the SDK already makes."""

from typing import Any

import pytest
from opentelemetry.sdk._logs import LoggerProvider
from opentelemetry.sdk._logs.export import InMemoryLogRecordExporter
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from palmimo_sdk import ServoTelemetry

from palmimo_observability import ServoDriverTelemetry, _metrics

from .fakes import ALL_MOTORS, ScriptedDriver


class SignedCurrentDriver(ScriptedDriver):
    """Reports the telemetry set in ``next_read`` instead of the fake's healthy defaults."""

    next_read: ServoTelemetry | None = None

    def read_telemetry(self, motors: Any = None) -> ServoTelemetry:
        read = super().read_telemetry(motors)
        return self.next_read or read


class MeteredDriver(ServoDriverTelemetry, SignedCurrentDriver):
    pass


@pytest.fixture
def bus(logger_provider: LoggerProvider, meter_provider: MeterProvider) -> MeteredDriver:
    driver = MeteredDriver(logger_provider=logger_provider, meter_provider=meter_provider)
    driver.connect()
    return driver


def collect(reader: InMemoryMetricReader) -> dict[str, dict[tuple, Any]]:
    """One collection (= one export interval): metric name -> {sorted attribute items: data point}."""
    data = reader.get_metrics_data()
    found: dict[str, dict[tuple, Any]] = {}
    for resource in data.resource_metrics if data else []:
        for scope in resource.scope_metrics:
            for metric in scope.metrics:
                by_attrs = found.setdefault(metric.name, {})
                for point in metric.data.data_points:
                    by_attrs[tuple(sorted(point.attributes.items()))] = point
    return found


def points(reader: InMemoryMetricReader, name: str) -> dict[tuple, Any]:
    """Data points of one metric. Each call is a new collection: use :func:`collect` for several metrics."""
    return collect(reader).get(name, {})


def servo(motor: str, **extra: str) -> tuple:
    return tuple(sorted({"hw.id": motor, "hw.type": "servo", **extra}.items()))


# --- gauges and histogram ---------------------------------------------------------


def test_telemetry_read_sets_gauges_and_records_current_magnitude(
    bus: MeteredDriver, metric_reader: InMemoryMetricReader
) -> None:
    bus.next_read = ServoTelemetry(
        current={"leg_1_yaw": -300, "leg_2_yaw": 40},
        voltage={"leg_1_yaw": 7.4, "leg_2_yaw": 7.2},
        temperature={"leg_1_yaw": 41, "leg_2_yaw": 39},
    )
    bus.read_telemetry(["leg_1_yaw", "leg_2_yaw"])

    data = collect(metric_reader)
    temperature, voltage, current = data["hw.temperature"], data["hw.voltage"], data["palmimo.servo.current"]
    assert {k: p.value for k, p in temperature.items()} == {servo("leg_1_yaw"): 41, servo("leg_2_yaw"): 39}
    assert voltage[servo("leg_1_yaw")].value == 7.4
    assert (current[servo("leg_1_yaw")].min, current[servo("leg_1_yaw")].max) == (300, 300)  # sign dropped
    assert current[servo("leg_2_yaw")].sum == 40


def test_gauge_keeps_the_last_value_and_histogram_covers_each_interval_only(
    bus: MeteredDriver, metric_reader: InMemoryMetricReader
) -> None:
    for amps in (100, 900, 50):  # a spike between exports
        bus.next_read = ServoTelemetry(current={"leg_1_yaw": amps}, temperature={"leg_1_yaw": 40 + amps // 100})
        bus.read_telemetry(["leg_1_yaw"])

    first = collect(metric_reader)
    current = first["palmimo.servo.current"][servo("leg_1_yaw")]
    assert (current.count, current.min, current.max) == (3, 50, 900)  # the spike survives the export
    assert first["hw.temperature"][servo("leg_1_yaw")].value == 40  # last reading, not the peak

    # Next interval with no reads: the histogram is empty, the gauge still reports the last reading.
    second = collect(metric_reader)
    assert second.get("palmimo.servo.current", {}) == {}
    assert second["hw.temperature"][servo("leg_1_yaw")].value == 40


def test_motor_missing_from_a_read_gets_no_value(bus: MeteredDriver, metric_reader: InMemoryMetricReader) -> None:
    bus.silent = ("leg_4_yaw",)
    bus.read_telemetry()

    motors = {dict(k)["hw.id"] for k in points(metric_reader, "hw.temperature")}
    assert motors == set(ALL_MOTORS) - {"leg_4_yaw"}


# --- hw.errors ----------------------------------------------------------------------


def test_error_counter_counts_each_newly_set_bit_once(bus: MeteredDriver, metric_reader: InMemoryMetricReader) -> None:
    bus.read_hardware_errors()  # baseline: all clear
    bus.bits = {"leg_5_pitch2": 0x04}  # Overheating
    bus.read_hardware_errors()
    bus.read_hardware_errors()  # unchanged: not counted again
    bus.bits = {"leg_5_pitch2": 0x24}  # + Overload
    bus.read_hardware_errors()
    bus.bits = {}  # clearing is not an error
    bus.read_hardware_errors()

    errors = {k: p.value for k, p in points(metric_reader, "hw.errors").items()}
    assert errors == {
        servo("leg_5_pitch2", **{"error.type": "Overheating"}): 1,
        servo("leg_5_pitch2", **{"error.type": "Overload"}): 1,
    }


def test_bits_latched_before_connect_count_once(bus: MeteredDriver, metric_reader: InMemoryMetricReader) -> None:
    bus.bits = {"leg_2_yaw": 0x20}
    for _ in range(3):
        bus.read_hardware_errors()

    errors = {k: p.value for k, p in points(metric_reader, "hw.errors").items()}
    assert errors == {servo("leg_2_yaw", **{"error.type": "Overload"}): 1}


# --- read failures ------------------------------------------------------------------


def test_every_read_failure_is_counted_even_when_the_event_is_rate_limited(
    bus: MeteredDriver, metric_reader: InMemoryMetricReader, log_exporter: InMemoryLogRecordExporter
) -> None:
    bus.fail_with = OSError("/dev/ttyUSB0 vanished")
    for _ in range(3):
        with pytest.raises(OSError):
            bus.read_telemetry()

    failures = points(metric_reader, "palmimo.driver.read_failures")
    key = tuple(sorted({"palmimo.driver.operation": "read_telemetry", "error.type": "OSError"}.items()))
    assert failures[key].value == 3
    events = [r for r in log_exporter.get_finished_logs() if r.log_record.event_name.endswith("communication_failed")]
    assert len(events) == 1


def test_capability_probe_is_not_a_failure(bus: MeteredDriver, metric_reader: InMemoryMetricReader) -> None:
    bus.fail_with = NotImplementedError()
    with pytest.raises(NotImplementedError):
        bus.read_hardware_errors()

    assert points(metric_reader, "palmimo.driver.read_failures") == {}


# --- isolation ----------------------------------------------------------------------


def test_a_broken_instrument_does_not_change_the_read(bus: MeteredDriver, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_: Any, **__: Any) -> None:
        raise RuntimeError("bug in telemetry code")

    monkeypatch.setattr(bus._obs_metrics._temperature, "set", boom)
    read = bus.read_telemetry(["leg_1_yaw"])
    assert read.temperature == {"leg_1_yaw": 40}


def test_works_with_no_meter_provider_configured() -> None:
    driver = MeteredDriver()  # global no-op providers
    driver.connect()
    assert driver.read_telemetry(["neck_yaw"]).temperature == {"neck_yaw": 40}
    assert isinstance(driver._obs_metrics, _metrics.ServoMetrics)
