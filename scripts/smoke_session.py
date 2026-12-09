"""Record one short robot session through the real exporters, then read the files back and check them.

    uv run --extra sdk python scripts/smoke_session.py                      # fake servo bus
    uv run --extra sdk python scripts/smoke_session.py --port /dev/ttyUSB0  # the real robot
    uv run --extra sdk python scripts/smoke_session.py --collector /var/log/palmimo/telemetry

--collector DIR sends through the robot's OpenTelemetry Collector (DeviceCollector) instead of
writing files directly, then reads the files the Collector writes in DIR. Only this run's records
are checked (by service.instance.id), plus the host.name the Collector adds.

The session: connect, one app event, one agent tool call (``nod``, neck only), a short
``run()``, disconnect. All of it sits under one ``palmimo.app.session`` span, so every
span and event in the output should share one trace ID. Exits 1 if a check fails.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import tempfile
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from palmimo_sdk import HardwareErrorRead, Palmimo, ServoDriver, ServoPositions, ServoTelemetry

from palmimo_observability import (
    InstrumentedDynamixelDriver,
    InstrumentedPalmimo,
    InstrumentedToolSet,
    ServoDriverTelemetry,
    emit_app_event,
    span,
)
from palmimo_observability.sdk import DeviceCollector, LocalFiles, Telemetry, configure

SERVICE_NAME = "palmimo-observability-smoke"
ROOT_SPAN = "palmimo.app.session"
APP_EVENT = "palmimo.app.state_changed"
EXPECTED_SPANS = (ROOT_SPAN, "palmimo.connect", "execute_tool nod", "palmimo.motion", "palmimo.disconnect")
PER_MOTOR_METRICS = ("hw.temperature", "hw.voltage", "palmimo.servo.current")
STATUS_ERROR = 2  # OTLP StatusCode.STATUS_CODE_ERROR
COLLECTOR_WAIT_S = 20.0  # the Collector batches, then writes: give it a moment after shutdown()


# --- fake servo bus ----------------------------------------------------------------
class FakeBus(ServoDriver):
    """A connected-looking servo bus with healthy servos: the robot without the robot."""

    def __init__(self) -> None:
        self._connected = False
        self.positions = dict.fromkeys(Palmimo().step(), 2048)  # every axis a compute-only step reports

    @property
    def is_connected(self) -> bool:
        return self._connected

    def connect(self) -> None:
        self._connected = True

    def disconnect(self) -> None:
        self._connected = False

    def _write_positions(self, positions: dict[str, int]) -> None:
        self.positions.update(positions)

    def read_positions(self) -> dict[str, int]:
        return dict(self.positions)

    def read_positions_span(self, motors: Sequence[str] | None = None) -> ServoPositions:
        return ServoPositions(positions={m: self.positions[m] for m in (motors or self.positions)})

    def read_telemetry(self, motors: Sequence[str] | None = None) -> ServoTelemetry:
        names = list(motors or self.positions)
        return ServoTelemetry(
            current=dict.fromkeys(names, 10),
            voltage=dict.fromkeys(names, 7.4),
            temperature=dict.fromkeys(names, 40),
            position={m: self.positions[m] for m in names},
        )

    def read_hardware_errors(self, motors: Sequence[str] | None = None) -> HardwareErrorRead:
        return HardwareErrorRead(errors=dict.fromkeys(motors or self.positions, 0))

    def set_position_p_gain(self, value: int | None, motors: list[str] | None = None) -> None:
        pass

    def set_profile_velocity(self, ticks_per_second: int | dict[str, int]) -> None:
        pass

    def set_torque_enabled(self, enabled: bool, motors: Sequence[str] | None = None) -> None:
        pass


class InstrumentedFakeBus(ServoDriverTelemetry, FakeBus):
    """The fake bus with the same driver telemetry the real one gets."""


# --- the session -------------------------------------------------------------------
def record_session(telemetry: Telemetry, port: str | None) -> None:
    providers = {"tracer_provider": telemetry.tracer_provider, "logger_provider": telemetry.logger_provider}
    logs = {"logger_provider": telemetry.logger_provider}
    bus = {**logs, "meter_provider": telemetry.meter_provider}
    driver = InstrumentedDynamixelDriver(port=port, **bus) if port else InstrumentedFakeBus(**bus)
    robot = InstrumentedPalmimo(driver=driver, **providers)
    tools = InstrumentedToolSet(robot, tracer_provider=telemetry.tracer_provider)

    bus = {"palmimo.app.bus": "dynamixel" if port else "fake"}
    with span(ROOT_SPAN, attributes=bus, tracer_provider=telemetry.tracer_provider):
        robot.connect()
        try:
            emit_app_event(APP_EVENT, attributes={"palmimo.app.state": "listening"}, **logs)
            result = asyncio.run(tools.call("nod", {"seconds": 1.0}, tool_call_id="call_smoke_1"))
            print(f"tool nod: is_error={result.is_error} text={result.text!r}")
            robot.run(steps=30)
        finally:
            robot.disconnect()


# --- reading the files back ----------------------------------------------------------
def _value(value: dict[str, Any]) -> Any:
    """One OTLP/JSON AnyValue as a Python value (intValue arrives as a string)."""
    if "intValue" in value:
        return int(value["intValue"])
    if "arrayValue" in value:
        return [_value(v) for v in value["arrayValue"].get("values", [])]
    for key in ("stringValue", "boolValue", "doubleValue"):
        if key in value:
            return value[key]
    return None


def _attributes(items: list[dict[str, Any]] | None) -> dict[str, Any]:
    return {item["key"]: _value(item.get("value", {})) for item in items or []}


def read_jsonl(
    path: Path, resource_key: str, scope_key: str, record_key: str, instance_id: str | None = None
) -> tuple[list[dict], list[dict]]:
    """Every record in an OTLP JSON Lines file, plus the resource attributes of each batch.

    With *instance_id*, only batches from that process (``service.instance.id``): a Collector's
    files also hold earlier runs and other apps. A missing file reads as empty.
    """
    resources, records = [], []
    if not path.exists():
        return resources, records
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        for resource in json.loads(line).get(resource_key, []):
            attributes = _attributes(resource.get("resource", {}).get("attributes"))
            if instance_id is not None and attributes.get("service.instance.id") != instance_id:
                continue
            resources.append(attributes)
            for scope in resource.get(scope_key, []):
                records.extend(scope.get(record_key, []))
    return resources, records


def _number(point: dict[str, Any], key: str) -> float:
    value = point.get(key, 0)
    return float(value)  # int64 fields (asInt, count) arrive as strings


def report_metrics(output_dir: Path, instance_id: str | None = None) -> list[str]:
    """Print one line per metric from metrics.jsonl and check the per-motor servo metrics."""
    resources, metrics = read_jsonl(
        output_dir / "metrics.jsonl", "resourceMetrics", "scopeMetrics", "metrics", instance_id
    )
    print(f"\n{len(metrics)} metric entries (one per metric per export)  ({output_dir / 'metrics.jsonl'})")
    motors_by_metric: dict[str, set[str]] = {}
    for metric in metrics:
        kind = next(k for k in ("gauge", "sum", "histogram") if k in metric)
        data_points = metric[kind].get("dataPoints", [])
        motors = {_attributes(p.get("attributes")).get("hw.id") for p in data_points} - {None}
        motors_by_metric.setdefault(metric["name"], set()).update(motors)
        if kind == "histogram":
            count = sum(_number(p, "count") for p in data_points)
            peak = max((_number(p, "max") for p in data_points), default=0)
            summary = f"{int(count)} readings, max {peak:g}"
        else:
            values = [_number(p, "asDouble") if "asDouble" in p else _number(p, "asInt") for p in data_points]
            summary = f"{min(values):g}..{max(values):g}" if values else "no points"
        print(f"  {metric['name']:<30} {kind:<9} {metric.get('unit', ''):<9} {len(motors):>2} motors  {summary}")

    failures = [f"no {name!r} values for any motor" for name in PER_MOTOR_METRICS if not motors_by_metric.get(name)]
    if not resources:
        failures.append("metrics.jsonl is empty")
    return failures


def report_and_check(output_dir: Path, instance_id: str | None = None) -> list[str]:
    span_resources, spans = read_jsonl(output_dir / "traces.jsonl", "resourceSpans", "scopeSpans", "spans", instance_id)
    log_resources, logs = read_jsonl(output_dir / "logs.jsonl", "resourceLogs", "scopeLogs", "logRecords", instance_id)
    names_by_id = {s["spanId"]: s["name"] for s in spans}

    print(f"\n{len(spans)} spans  ({output_dir / 'traces.jsonl'})")
    for s in sorted(spans, key=lambda s: int(s["startTimeUnixNano"])):
        a = _attributes(s.get("attributes"))
        ms = (int(s["endTimeUnixNano"]) - int(s["startTimeUnixNano"])) / 1e6
        parent = names_by_id.get(s.get("parentSpanId", ""), "-")
        error = f"  error.type={a['error.type']}" if "error.type" in a else ""
        print(f"  {s['name']:<24} {a.get('palmimo.outcome', '?'):<10} {ms:>8.1f} ms  parent={parent}{error}")

    print(f"\n{len(logs)} events  ({output_dir / 'logs.jsonl'})")
    for r in sorted(logs, key=lambda r: int(r.get("timeUnixNano", 0))):
        a = _attributes(r.get("attributes"))
        detail = " ".join(f"{k}={v}" for k, v in a.items())
        print(f"  {r.get('severityText', '?'):<5} {r.get('eventName', '?'):<40} {detail}")

    failures: list[str] = []
    names = [s["name"] for s in spans]
    failures += [f"missing span {name!r}" for name in EXPECTED_SPANS if name not in names]
    errors = [s["name"] for s in spans if s.get("status", {}).get("code") == STATUS_ERROR]
    failures += [f"span {name!r} has status ERROR" for name in errors]

    roots = [s for s in spans if s["name"] == ROOT_SPAN]
    if roots:
        trace_id = roots[0]["traceId"]
        failures += [f"span {s['name']!r} is in another trace" for s in spans if s["traceId"] != trace_id]
        failures += [f"event {r.get('eventName')!r} is in another trace" for r in logs if r.get("traceId") != trace_id]

    connection_states = {
        _attributes(r.get("attributes")).get("palmimo.connection.state")
        for r in logs
        if r.get("eventName") == "palmimo.hardware.connection_changed"
    }
    for state in ("connected", "disconnected"):
        if state not in connection_states:
            failures.append(f"missing connection_changed {state!r}")
    if not any(_attributes(r.get("attributes")).get("palmimo.motion.name") == "nod" for r in logs):
        failures.append("missing motion.changed to 'nod' (the first motion after connect)")
    if not any(r.get("eventName") == "palmimo.hardware.thermal_transition" for r in logs):
        failures.append("missing thermal_transition (the neck guard's first reading after connect)")
    if not any(r.get("eventName") == APP_EVENT for r in logs):
        failures.append(f"missing event {APP_EVENT!r}")
    if not span_resources or not log_resources:
        failures.append("no resource in one of the files")
    elif any(r.get("service.name") != SERVICE_NAME for r in span_resources + log_resources):
        failures.append(f"resource service.name is not {SERVICE_NAME!r}")
    return failures


def check_collector_extras(output_dir: Path, instance_id: str) -> list[str]:
    """What only the Collector adds: host.name on the app's own records.

    The image's default Collector does not collect host metrics, so their absence is not a failure.
    """
    span_resources, _ = read_jsonl(output_dir / "traces.jsonl", "resourceSpans", "scopeSpans", "spans", instance_id)
    if not any(r.get("host.name") for r in span_resources):
        return ["the Collector did not add host.name to this run's resource"]
    return []


def wait_for_collector(output_dir: Path, instance_id: str) -> None:
    """Return once this run's root span and servo metrics are in the Collector's files, or after a timeout."""
    deadline = time.monotonic() + COLLECTOR_WAIT_S
    while time.monotonic() < deadline:
        _, spans = read_jsonl(output_dir / "traces.jsonl", "resourceSpans", "scopeSpans", "spans", instance_id)
        _, metrics = read_jsonl(output_dir / "metrics.jsonl", "resourceMetrics", "scopeMetrics", "metrics", instance_id)
        if any(s["name"] == ROOT_SPAN for s in spans) and metrics:
            return
        time.sleep(0.5)


# --- entry point -----------------------------------------------------------------------
def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--port", help="servo bus serial port; omit to use a fake bus")
    where = parser.add_mutually_exclusive_group()
    where.add_argument("--output-dir", type=Path, help="where to write the files (default: a new temp folder)")
    where.add_argument("--collector", type=Path, metavar="DIR", help="send to the robot's Collector; it writes DIR")
    args = parser.parse_args(argv)
    if args.collector:
        output_dir, destination = args.collector, DeviceCollector()
    else:
        output_dir = args.output_dir or Path(tempfile.mkdtemp(prefix="palmimo-telemetry-"))
        destination = LocalFiles(output_dir=output_dir)

    # Providers are passed explicitly, never installed globally: OTel globals are set-once per process.
    telemetry = configure(service_name=SERVICE_NAME, environment="robot" if args.port else "fake", to=destination)
    instance_id = str(telemetry.tracer_provider.resource.attributes["service.instance.id"])
    try:
        record_session(telemetry, args.port)
    finally:
        telemetry.shutdown()  # flush every batch processor before reading the files

    if args.collector:
        wait_for_collector(output_dir, instance_id)
    failures = report_and_check(output_dir, instance_id) + report_metrics(output_dir, instance_id)
    if args.collector:
        failures += check_collector_extras(output_dir, instance_id)
    if failures:
        print("\nFAILED:\n" + "\n".join(f"  - {f}" for f in failures))
        return 1
    print(f"\nOK: all checks passed. Files in {output_dir}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
