"""In-memory stand-ins for hardware, so tests run anywhere."""

from collections import Counter
from collections.abc import Sequence
from typing import Any

from palmimo_sdk import HardwareErrorRead, Palmimo, ServoDriver, ServoPositions, ServoTelemetry

ALL_MOTORS: tuple[str, ...] = tuple(Palmimo().step())  # the 21 axes a compute-only step reports


class FakeDriver(ServoDriver):
    """A connected-looking servo bus that remembers goals and reports healthy servos."""

    def __init__(self, *, fail_connect: Exception | None = None) -> None:
        self._connected = False
        self._fail_connect = fail_connect
        self.positions = dict.fromkeys(ALL_MOTORS, 2048)

    @property
    def is_connected(self) -> bool:
        return self._connected

    def connect(self) -> None:
        if self._fail_connect is not None:
            raise self._fail_connect
        self._connected = True

    def disconnect(self) -> None:
        self._connected = False

    def _write_positions(self, positions: dict[str, int]) -> None:
        self.positions.update(positions)

    def read_positions(self) -> dict[str, int]:
        return dict(self.positions)

    def read_positions_span(self, motors: Sequence[str] | None = None) -> ServoPositions:
        return ServoPositions(positions={m: self.positions[m] for m in (motors or ALL_MOTORS)})

    def read_telemetry(self, motors: Sequence[str] | None = None) -> ServoTelemetry:
        names = list(motors or ALL_MOTORS)
        return ServoTelemetry(
            current=dict.fromkeys(names, 10),
            voltage=dict.fromkeys(names, 7.4),
            temperature=dict.fromkeys(names, 40),
            position={m: self.positions[m] for m in names},
            velocity=dict.fromkeys(names, -30.0),
            pwm=dict.fromkeys(names, 12.5),
        )

    def read_hardware_errors(self, motors: Sequence[str] | None = None) -> HardwareErrorRead:
        return HardwareErrorRead(errors=dict.fromkeys(motors or ALL_MOTORS, 0))

    def set_position_p_gain(self, value: int | None, motors: list[str] | None = None) -> None:
        pass

    def set_profile_velocity(self, ticks_per_second: int | dict[str, int]) -> None:
        pass

    def set_torque_enabled(self, enabled: bool, motors: Sequence[str] | None = None) -> None:
        pass


class ScriptedDriver(FakeDriver):
    """FakeDriver whose next reads can report latched bits, silent motors, a failed send or an exception."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.bits: dict[str, int] = {}
        self.silent: tuple[str, ...] = ()
        self.fail_with: Exception | None = None
        self.send_fails = False  # as the SDK reports a request that never went out: every motor unreached
        self.calls: Counter[str] = Counter()

    def read_hardware_errors(self, motors: Sequence[str] | None = None) -> HardwareErrorRead:
        self.calls["read_hardware_errors"] += 1
        if self.fail_with is not None:
            raise self.fail_with
        if self.send_fails:
            return HardwareErrorRead(unreached=tuple(motors or ALL_MOTORS))
        names = [m for m in (motors or ALL_MOTORS) if m not in self.silent]
        return HardwareErrorRead(errors={m: self.bits.get(m, 0) for m in names}, silent=self.silent)

    def read_telemetry(self, motors: Sequence[str] | None = None) -> ServoTelemetry:
        self.calls["read_telemetry"] += 1
        if self.fail_with is not None:
            raise self.fail_with
        if self.send_fails:
            return ServoTelemetry(unreached=tuple(motors or ALL_MOTORS))
        read = super().read_telemetry([m for m in (motors or ALL_MOTORS) if m not in self.silent])
        return ServoTelemetry(
            current=read.current,
            voltage=read.voltage,
            temperature=read.temperature,
            position=read.position,
            velocity=read.velocity,
            pwm=read.pwm,
            silent=tuple(m for m in self.silent if m in (motors or ALL_MOTORS)),
        )

    def _write_positions(self, positions: dict[str, int]) -> None:
        self.calls["write_positions"] += 1
        super()._write_positions(positions)
