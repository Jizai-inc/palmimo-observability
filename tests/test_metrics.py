"""Step 5b: servo metrics from the driver, fed only by reads the SDK already makes."""

from types import SimpleNamespace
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


@pytest.fixture
def clock(bus: MeteredDriver) -> list[float]:
    now = [1000.0]
    bus._obs_metrics._clock = lambda: now[0]
    return now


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
    bus: MeteredDriver, metric_reader: InMemoryMetricReader, clock: list[float]
) -> None:
    for amps in (100, 900, 50):  # a spike between exports
        clock[0] += 1.0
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


def test_gauges_are_set_once_a_second_per_motor_and_histograms_every_read(
    bus: MeteredDriver, metric_reader: InMemoryMetricReader, clock: list[float]
) -> None:
    def read(at: float, **celsius: int) -> dict[str, Any]:
        clock[0] = 2000.0 + at
        bus.next_read = ServoTelemetry(
            current=dict.fromkeys(celsius, 10), voltage=dict.fromkeys(celsius, 7.4), temperature=celsius
        )
        bus.read_telemetry(list(celsius))
        return collect(metric_reader)

    read(0.0, leg_1_yaw=40)
    at_half = read(0.5, leg_1_yaw=41, leg_2_yaw=50)  # leg_1_yaw was set 0.5 s ago; leg_2_yaw never
    at_one = read(1.0, leg_1_yaw=42)

    temperature = at_half["hw.temperature"]
    assert (temperature[servo("leg_1_yaw")].value, temperature[servo("leg_2_yaw")].value) == (40, 50)
    assert at_one["hw.temperature"][servo("leg_1_yaw")].value == 42
    assert at_one["palmimo.servo.current"][servo("leg_1_yaw")].count == 1  # histograms are delta, one read each time


@pytest.mark.parametrize(
    ("metric", "field", "readings", "expected"),
    [
        ("palmimo.servo.velocity", "velocity", (-90.5, 20.0), (90.5, 20.0)),
        ("palmimo.servo.pwm", "pwm", (-35.0, 10.0), (35.0, 10.0)),
    ],
)
def test_velocity_and_pwm_are_recorded_as_magnitudes(
    bus: MeteredDriver,
    metric_reader: InMemoryMetricReader,
    metric: str,
    field: str,
    readings: tuple[float, float],
    expected: tuple[float, float],
) -> None:
    bus.next_read = ServoTelemetry(**{field: {"leg_1_yaw": readings[0], "leg_2_yaw": readings[1]}})
    bus.read_telemetry(["leg_1_yaw", "leg_2_yaw"])

    recorded = points(metric_reader, metric)
    assert (recorded[servo("leg_1_yaw")].max, recorded[servo("leg_2_yaw")].max) == expected


def test_telemetry_without_velocity_or_pwm_still_records_the_other_metrics(
    meter_provider: MeterProvider, metric_reader: InMemoryMetricReader
) -> None:
    older = SimpleNamespace(  # a ServoTelemetry from a palmimo-sdk that predates velocity and pwm
        temperature={"leg_1_yaw": 40}, voltage={"leg_1_yaw": 7.4}, current={"leg_1_yaw": 10}, position={}
    )
    _metrics.ServoMetrics(meter_provider.get_meter("t")).record_telemetry(older)  # type: ignore[arg-type]

    data = collect(metric_reader)
    assert "palmimo.servo.current" in data
    assert not {"palmimo.servo.velocity", "palmimo.servo.pwm"} & data.keys()


@pytest.mark.parametrize(
    ("goal", "measured", "position_deg", "goal_deg"),
    [(2248, 2148, 8.7890625, 17.578125), (1848, 1948, -8.7890625, -17.578125)],
)
def test_position_gauges_and_voltage_histogram_carry_degrees_and_volts(
    bus: MeteredDriver,
    metric_reader: InMemoryMetricReader,
    goal: int,
    measured: int,
    position_deg: float,
    goal_deg: float,
) -> None:
    bus.write_positions({"leg_1_yaw": goal})
    bus.positions["leg_1_yaw"] = measured
    before_read = collect(metric_reader)
    bus.next_read = ServoTelemetry(position={"leg_1_yaw": measured}, voltage={"leg_1_yaw": 7.4})
    bus.read_telemetry(["leg_1_yaw"])

    data = collect(metric_reader)
    assert "palmimo.servo.goal_position" not in before_read  # set when the measurement arrives, not when written
    assert data["palmimo.servo.position"][servo("leg_1_yaw")].value == position_deg
    assert data["palmimo.servo.goal_position"][servo("leg_1_yaw")].value == goal_deg
    assert data["palmimo.servo.voltage"][servo("leg_1_yaw")].sum == 7.4


def test_motor_missing_from_a_read_gets_no_value(bus: MeteredDriver, metric_reader: InMemoryMetricReader) -> None:
    bus.silent = ("leg_4_yaw",)
    bus.read_telemetry()

    motors = {dict(k)["hw.id"] for k in points(metric_reader, "hw.temperature")}
    assert motors == set(ALL_MOTORS) - {"leg_4_yaw"}


# --- position difference --------------------------------------------------------------


def difference(recorded: dict[tuple, Any], motor: str = "leg_1_yaw") -> dict[str, Any]:
    """direction -> data point of palmimo.servo.position_difference for one motor."""
    return {
        dict(key)["palmimo.servo.direction"]: point for key, point in recorded.items() if dict(key)["hw.id"] == motor
    }


@pytest.mark.parametrize(
    ("goal", "measured", "direction", "degrees"),
    [(2148, 2048, "positive", 8.7890625), (2048, 2148, "negative", 8.7890625), (2048, 2048, "positive", 0.0)],
)
def test_position_difference_is_recorded_with_its_direction(
    bus: MeteredDriver, metric_reader: InMemoryMetricReader, goal: int, measured: int, direction: str, degrees: float
) -> None:
    bus.write_positions({"leg_1_yaw": goal})
    bus.positions["leg_1_yaw"] = measured
    bus.read_telemetry(["leg_1_yaw"])

    recorded = difference(points(metric_reader, "palmimo.servo.position_difference"))
    assert list(recorded) == [direction]
    assert recorded[direction].sum == degrees


def test_goal_is_clamped_and_unnamed_motors_are_held_at_neutral(
    bus: MeteredDriver, metric_reader: InMemoryMetricReader
) -> None:
    bus.write_positions({"leg_1_yaw": 100})  # below the safe range
    bus.positions.update({"leg_1_yaw": 300, "leg_2_yaw": 2148})
    bus.read_telemetry(["leg_1_yaw", "leg_2_yaw"])

    recorded = points(metric_reader, "palmimo.servo.position_difference")
    assert difference(recorded, "leg_1_yaw")["negative"].sum == 8.7890625
    assert difference(recorded, "leg_2_yaw")["negative"].sum == 8.7890625


@pytest.mark.parametrize(
    ("cause", "others_recorded"), [("torque_off", True), ("torque_off_all", False), ("error_bits", True)]
)
def test_no_difference_for_a_motor_without_torque_or_with_a_hardware_error(
    bus: MeteredDriver, metric_reader: InMemoryMetricReader, cause: str, others_recorded: bool
) -> None:
    bus.write_positions({"leg_1_yaw": 2148})
    if cause == "torque_off":
        bus.set_torque_enabled(False, ["leg_1_yaw"])
    elif cause == "torque_off_all":
        bus.set_torque_enabled(False)
    else:
        bus.bits = {"leg_1_yaw": 0x20}
        bus.read_hardware_errors()
    bus.write_positions({"leg_1_yaw": 2148})  # a later frame must not bring the goal back
    bus.read_telemetry(["leg_1_yaw", "leg_2_yaw"])

    recorded = points(metric_reader, "palmimo.servo.position_difference")
    assert difference(recorded) == {}
    assert bool(difference(recorded, "leg_2_yaw")) is others_recorded


def test_motion_name_is_attached_only_when_the_facade_provides_it(
    bus: MeteredDriver, metric_reader: InMemoryMetricReader
) -> None:
    bus.write_positions({"leg_1_yaw": 2148})
    bus.read_telemetry(["leg_1_yaw"])
    bus._obs_set_motion("forward")
    bus.read_telemetry(["leg_1_yaw"])

    recorded = points(metric_reader, "palmimo.servo.position_difference")
    assert {dict(key).get("palmimo.motion.name") for key in recorded} == {None, "forward"}


@pytest.mark.parametrize(
    ("trajectory", "measured", "direction", "degrees"),
    [(2148, 2048, "positive", 8.7890625), (0, 100, "negative", 8.7890625), (2048, 2048, "positive", 0.0)],
)
def test_trajectory_difference_is_recorded_with_its_direction(
    meter_provider: MeterProvider,
    metric_reader: InMemoryMetricReader,
    trajectory: int,
    measured: int,
    direction: str,
    degrees: float,
) -> None:
    read = SimpleNamespace(
        temperature={},
        voltage={},
        current={},
        position={"leg_1_yaw": measured},
        position_trajectory={"leg_1_yaw": trajectory},
    )
    metrics = _metrics.ServoMetrics(meter_provider.get_meter("t"))
    metrics.record_telemetry(read, {"leg_1_yaw": 2248}, motion="forward")  # type: ignore[arg-type]

    recorded = points(metric_reader, "palmimo.servo.trajectory_difference")
    assert {key: (point.count, point.sum) for key, point in recorded.items()} == {
        servo("leg_1_yaw", **{"palmimo.servo.direction": direction, "palmimo.motion.name": "forward"}): (1, degrees)
    }


@pytest.mark.parametrize(
    ("goals", "no_difference", "trajectory_fields"),
    [
        pytest.param({}, (), {"position_trajectory": {"leg_1_yaw": 2148}}, id="torque-off"),
        pytest.param({"leg_1_yaw": 2248}, ("leg_1_yaw",), {"position_trajectory": {"leg_1_yaw": 2148}}, id="excluded"),
        pytest.param({"leg_1_yaw": 2248}, (), {}, id="older-sdk"),
        pytest.param({"leg_1_yaw": 2248}, (), {"position_trajectory": {"leg_2_yaw": 2148}}, id="missing-motor"),
    ],
)
def test_trajectory_difference_requires_an_eligible_motor_with_a_trajectory(
    meter_provider: MeterProvider,
    metric_reader: InMemoryMetricReader,
    goals: dict[str, int],
    no_difference: tuple[str, ...],
    trajectory_fields: dict[str, dict[str, int]],
) -> None:
    read = SimpleNamespace(temperature={}, voltage={}, current={}, position={"leg_1_yaw": 2048}, **trajectory_fields)
    metrics = _metrics.ServoMetrics(meter_provider.get_meter("t"))
    metrics.record_telemetry(read, goals, no_difference=no_difference)  # type: ignore[arg-type]

    data = collect(metric_reader)
    assert "palmimo.servo.trajectory_difference" not in data
    assert data["palmimo.servo.position"][servo("leg_1_yaw")].value == 0.0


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
