"""configure(to=...): LocalFiles, DeviceCollector, and both at once."""

import json
import logging
import socket
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
import urllib3
from opentelemetry.exporter.otlp.json.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor

from palmimo_observability import sdk
from palmimo_observability.sdk import DeviceCollector, LocalFiles, configure


class _Receiver(ThreadingHTTPServer):
    """A stand-in Collector: records the path of every OTLP/HTTP request and answers 200."""

    def __init__(self) -> None:
        self.paths: list[str] = []
        self.metric_bodies: list[dict[str, Any]] = []
        super().__init__(("127.0.0.1", 0), _Handler)

    @property
    def endpoint(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}"


class _Handler(BaseHTTPRequestHandler):
    server: _Receiver

    def do_POST(self) -> None:
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        self.server.paths.append(self.path)
        if self.path == "/v1/metrics":
            self.server.metric_bodies.append(json.loads(body))
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()

    def log_message(self, format: str, *args: object) -> None:
        pass


@pytest.fixture
def receiver(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Receiver]:
    server = _Receiver()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setattr(sdk, "DEVICE_COLLECTOR_ENDPOINT", server.endpoint)
    yield server
    server.shutdown()
    server.server_close()


def _record_one_of_each(telemetry: sdk.Telemetry) -> None:
    with telemetry.tracer_provider.get_tracer("test").start_as_current_span("palmimo.test.wave"):
        telemetry.logger_provider.get_logger("test").emit(timestamp=time.time_ns(), event_name="palmimo.test.event")
    telemetry.meter_provider.get_meter("test").create_counter("palmimo.test.count").add(1)


def test_default_destination_is_device_collector() -> None:
    telemetry = configure(service_name="t")
    assert telemetry.destinations == (DeviceCollector(),)
    telemetry.shutdown()


def test_local_files_accepts_a_str(tmp_path: Path) -> None:
    output_dir: Any = str(tmp_path)
    assert LocalFiles(output_dir=output_dir).output_dir == tmp_path


def test_device_collector_sends_every_signal_to_the_collector(receiver: _Receiver) -> None:
    telemetry = configure(service_name="t", to=DeviceCollector())
    _record_one_of_each(telemetry)
    telemetry.shutdown()
    assert sorted(set(receiver.paths)) == ["/v1/logs", "/v1/metrics", "/v1/traces"]


def test_device_collector_histogram_covers_one_interval_only(receiver: _Receiver) -> None:
    telemetry = configure(service_name="t", to=DeviceCollector())
    histogram = telemetry.meter_provider.get_meter("test").create_histogram("palmimo.test.spike")
    histogram.record(900)
    telemetry.meter_provider.force_flush()
    histogram.record(5)
    telemetry.shutdown()

    points = [
        point
        for body in receiver.metric_bodies
        for resource in body["resourceMetrics"]
        for scope in resource["scopeMetrics"]
        for metric in scope["metrics"]
        if metric["name"] == "palmimo.test.spike"
        for point in metric["histogram"]["dataPoints"]
    ]
    assert [(point["min"], point["max"]) for point in points] == [(900, 900), (5, 5)]


def test_otlp_endpoint_env_vars_cannot_redirect_the_device_collector(
    receiver: _Receiver, monkeypatch: pytest.MonkeyPatch
) -> None:
    for var in ("OTEL_EXPORTER_OTLP_ENDPOINT", "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"):
        monkeypatch.setenv(var, "http://203.0.113.1:4318")  # TEST-NET-3: would time out if used
    telemetry = configure(service_name="t", to=DeviceCollector())
    _record_one_of_each(telemetry)
    telemetry.shutdown()
    assert "/v1/traces" in receiver.paths


def test_every_record_goes_to_each_destination(receiver: _Receiver, tmp_path: Path) -> None:
    telemetry = configure(service_name="t", to=[LocalFiles(output_dir=tmp_path), DeviceCollector()])
    _record_one_of_each(telemetry)
    telemetry.shutdown()
    assert sorted(set(receiver.paths)) == ["/v1/logs", "/v1/metrics", "/v1/traces"]
    for name in ("traces.jsonl", "logs.jsonl", "metrics.jsonl"):
        assert (tmp_path / name).read_text().strip(), f"{name} is empty"


def test_a_missing_collector_does_not_block_recording_or_shutdown(monkeypatch: pytest.MonkeyPatch) -> None:
    with socket.socket() as probe:  # a free port with nothing listening
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    monkeypatch.setattr(sdk, "DEVICE_COLLECTOR_ENDPOINT", f"http://127.0.0.1:{port}")
    telemetry = configure(service_name="t", to=DeviceCollector())

    started = time.monotonic()
    for _ in range(100):
        _record_one_of_each(telemetry)
    assert time.monotonic() - started < 0.5  # recording never waits on the network

    started = time.monotonic()
    telemetry.shutdown()
    # One bounded export attempt per signal, run one after another.
    assert time.monotonic() - started < 3 * sdk.DEVICE_COLLECTOR_TIMEOUT_S + 1


@pytest.mark.parametrize("bad", [[], ["not a destination"]])
def test_configure_rejects_bad_destinations(bad: Any) -> None:
    with pytest.raises((ValueError, TypeError)):
        configure(service_name="t", to=bad)


def test_repeated_device_export_failures_do_not_add_warnings(monkeypatch, caplog) -> None:
    def refused(*args, **kwargs):
        raise urllib3.exceptions.NewConnectionError(None, "connection refused")

    monkeypatch.setattr(urllib3.PoolManager, "request", refused)
    monkeypatch.setattr(sdk, "DEVICE_COLLECTOR_TIMEOUT_S", 0.001)
    monkeypatch.setattr(sdk._device_export_failure_filter, "_warned", False)
    caplog.set_level(logging.DEBUG)
    debug_count = 0
    for _ in range(2):
        telemetry = configure(to=DeviceCollector())
        _record_one_of_each(telemetry)
        telemetry.shutdown()
        levels = [record.levelno for record in caplog.records]
        assert levels.count(logging.WARNING) == 1
        assert logging.ERROR not in levels
        assert levels.count(logging.DEBUG) > debug_count
        debug_count = levels.count(logging.DEBUG)

    caplog.clear()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(OTLPSpanExporter(timeout=0.001)))
    try:
        with provider.get_tracer("test").start_as_current_span("palmimo.test.wave"):
            pass
        assert [record.levelno for record in caplog.records] == [logging.ERROR]
    finally:
        provider.shutdown()
