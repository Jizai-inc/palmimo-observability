"""Non-global, in-memory providers so tests never touch OTel's set-once globals.

With PALMIMO_LIVE_CHECK_OTLP set to a Weaver live-check OTLP/HTTP address, every provider the suite builds also
exports to it (scripts/check_live_telemetry.py). Without it nothing here changes.
"""

import os
from collections.abc import Iterator

import pytest
from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter
from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk._logs import LoggerProvider
from opentelemetry.sdk._logs.export import InMemoryLogRecordExporter, SimpleLogRecordProcessor
from opentelemetry.sdk.metrics import Histogram, MeterProvider
from opentelemetry.sdk.metrics.export import (
    AggregationTemporality,
    InMemoryMetricReader,
    PeriodicExportingMetricReader,
)
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from palmimo_observability import _otel

LIVE_CHECK_ENV = "PALMIMO_LIVE_CHECK_OTLP"
# The reader only exports on flush: the suite's providers are shut down or flushed at teardown.
NEVER_S = 3600 * 1000


def _live_check_endpoint() -> str | None:
    return os.environ.get(LIVE_CHECK_ENV) or None


def _live_check_span_processor(endpoint: str) -> SimpleSpanProcessor:
    return SimpleSpanProcessor(OTLPSpanExporter(endpoint=f"{endpoint}/v1/traces"))


def _live_check_log_processor(endpoint: str) -> SimpleLogRecordProcessor:
    return SimpleLogRecordProcessor(OTLPLogExporter(endpoint=f"{endpoint}/v1/logs"))


def _live_check_metric_reader(endpoint: str) -> PeriodicExportingMetricReader:
    exporter = OTLPMetricExporter(endpoint=f"{endpoint}/v1/metrics")
    return PeriodicExportingMetricReader(exporter, export_interval_millis=NEVER_S)


@pytest.fixture(autouse=True)
def _live_check_for_configure(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Give the providers that ``configure()`` builds the live-check exporters too (they never see the fixtures)."""
    endpoint = _live_check_endpoint()
    if endpoint is None:
        yield
        return
    from palmimo_observability import sdk

    built: list[MeterProvider] = []

    class LiveTracerProvider(sdk.TracerProvider):  # type: ignore[misc]
        def __init__(self, *args, **kwargs) -> None:
            super().__init__(*args, **kwargs)
            self.add_span_processor(_live_check_span_processor(endpoint))

    class LiveLoggerProvider(sdk.LoggerProvider):  # type: ignore[misc]
        def __init__(self, *args, **kwargs) -> None:
            super().__init__(*args, **kwargs)
            self.add_log_record_processor(_live_check_log_processor(endpoint))

    class LiveMeterProvider(sdk.MeterProvider):  # type: ignore[misc]
        def __init__(self, *args, metric_readers=(), **kwargs) -> None:
            readers = [*metric_readers, _live_check_metric_reader(endpoint)]
            super().__init__(*args, metric_readers=readers, **kwargs)
            built.append(self)

    monkeypatch.setattr(sdk, "TracerProvider", LiveTracerProvider)
    monkeypatch.setattr(sdk, "LoggerProvider", LiveLoggerProvider)
    monkeypatch.setattr(sdk, "MeterProvider", LiveMeterProvider)
    yield
    for provider in built:
        provider.force_flush()


def pytest_addoption(parser: pytest.Parser) -> None:
    group = parser.getgroup("palmimo robot", "options for tests marked hardware")
    group.addoption("--robot-port", default=None, help="servo bus port; detected automatically if omitted")
    group.addoption("--walk", action="store_true", help="also walk forward (needs about 30 cm of clear floor)")
    group.addoption("--display", action="store_true", help="also test the face display")
    group.addoption("--speaker", action="store_true", help="also test the speaker")


@pytest.fixture
def span_exporter() -> InMemorySpanExporter:
    return InMemorySpanExporter()


@pytest.fixture
def tracer_provider(span_exporter: InMemorySpanExporter) -> Iterator[TracerProvider]:
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(span_exporter))  # synchronous: spans visible at once
    if endpoint := _live_check_endpoint():
        provider.add_span_processor(_live_check_span_processor(endpoint))
    yield provider
    provider.shutdown()


@pytest.fixture
def log_exporter() -> InMemoryLogRecordExporter:
    return InMemoryLogRecordExporter()


@pytest.fixture
def logger_provider(log_exporter: InMemoryLogRecordExporter) -> Iterator[LoggerProvider]:
    provider = LoggerProvider()
    provider.add_log_record_processor(SimpleLogRecordProcessor(log_exporter))
    if endpoint := _live_check_endpoint():
        provider.add_log_record_processor(_live_check_log_processor(endpoint))
    yield provider
    provider.shutdown()


@pytest.fixture
def metric_reader() -> InMemoryMetricReader:
    # Same temporality as configure(): histograms per interval, counters and gauges cumulative.
    return InMemoryMetricReader(preferred_temporality={Histogram: AggregationTemporality.DELTA})


@pytest.fixture
def meter_provider(metric_reader: InMemoryMetricReader) -> Iterator[MeterProvider]:
    readers = [metric_reader]
    if endpoint := _live_check_endpoint():
        readers.append(_live_check_metric_reader(endpoint))
    provider = MeterProvider(metric_readers=readers)
    yield provider
    provider.shutdown()  # one last export for the live-check reader


@pytest.fixture(autouse=True)
def _disable_auto_configuration(monkeypatch: pytest.MonkeyPatch) -> None:
    # Auto-configuration tests re-enable this with isolated OTel globals and a test destination.
    monkeypatch.setattr(_otel, "_auto_configure_attempted", True)
