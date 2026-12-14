"""Optional SDK setup: providers that send traces, logs and metrics to one or more destinations.

Destinations:

- :class:`LocalFiles`: OTLP JSON Lines files written by this process.
- :class:`DeviceCollector`: the OpenTelemetry Collector running on the robot, at a fixed local address (the default).
  Where the data goes from there (files, a cloud backend) is the Collector's configuration, not the app's.

This is the only module that imports the OpenTelemetry SDK. It needs the
``[sdk]`` extra: ``pip install palmimo-observability[sdk]``.
"""

from __future__ import annotations

import gc
import importlib.metadata
import logging
import os
import sys
import threading
from collections.abc import Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final, Protocol, runtime_checkable

from opentelemetry import _logs, metrics, trace
from opentelemetry._logs._internal import ProxyLoggerProvider  # logs API is still private upstream
from opentelemetry.exporter.otlp.common.http import Compression
from opentelemetry.exporter.otlp.json.file import FileSpanExporter
from opentelemetry.exporter.otlp.json.file._log_exporter import FileLogExporter
from opentelemetry.exporter.otlp.json.file.metric_exporter import FileMetricExporter
from opentelemetry.exporter.otlp.json.http._log_exporter import OTLPLogExporter
from opentelemetry.exporter.otlp.json.http.metric_exporter import OTLPMetricExporter
from opentelemetry.exporter.otlp.json.http.trace_exporter import OTLPSpanExporter
from opentelemetry.metrics._internal import _ProxyMeterProvider  # no public check for "not set yet"
from opentelemetry.sdk._logs import LoggerProvider
from opentelemetry.sdk._logs.export import BatchLogRecordProcessor, LogRecordExporter
from opentelemetry.sdk.metrics import AlwaysOffExemplarFilter, Histogram, MeterProvider
from opentelemetry.sdk.metrics.export import AggregationTemporality, MetricReader, PeriodicExportingMetricReader
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SpanExporter

from . import _attributes as attrs
from . import _incident, _sdk_logs, _shutdown

__all__ = [
    "DEVICE_COLLECTOR_ENDPOINT",
    "Destination",
    "DeviceCollector",
    "LocalFiles",
    "Telemetry",
    "configure",
    "default_output_dir",
]

# The Collector the Palmimo image installs (palmimo-otelcol.service) listens here, on loopback only.
DEVICE_COLLECTOR_ENDPOINT: Final = "http://127.0.0.1:4318"

# Per export, retries included. Short, so shutdown() on SIGTERM finishes even when the Collector is down.
DEVICE_COLLECTOR_TIMEOUT_S: Final = 2.0

# Longest shutdown() waits for incident dumps still being read (the reporter caps it as well).
DRAIN_INCIDENTS_S: Final = 2.0


def default_output_dir() -> Path:
    """``$XDG_STATE_HOME/palmimo/telemetry``, next to the SDK's own ``incidents`` directory."""
    state = os.environ.get("XDG_STATE_HOME", "")
    root = Path(state) if state and Path(state).is_absolute() else Path.home() / ".local" / "state"
    return root / "palmimo" / "telemetry"


@runtime_checkable
class Destination(Protocol):
    """Where :func:`configure` sends telemetry. Each call builds fresh exporters for one set of providers."""

    def span_exporter(self) -> SpanExporter: ...
    def log_exporter(self) -> LogRecordExporter: ...
    def metric_reader(self) -> MetricReader: ...


@dataclass(frozen=True)
class LocalFiles:
    """``traces.jsonl``, ``logs.jsonl`` and ``metrics.jsonl`` under *output_dir*, written by this process.

    Metrics are written every *metrics_export_interval_s* seconds and once more at shutdown. Histograms use
    delta temporality, so each line's min / max cover that interval only.
    """

    output_dir: Path = field(default_factory=default_output_dir)
    metrics_export_interval_s: float = 60.0

    def __post_init__(self) -> None:
        object.__setattr__(self, "output_dir", Path(self.output_dir))  # also accept a str

    def _ensure_dir(self) -> Path:
        self.output_dir.mkdir(parents=True, exist_ok=True)  # the file exporter does not create it
        return self.output_dir

    def span_exporter(self) -> SpanExporter:
        return FileSpanExporter(self._ensure_dir() / "traces.jsonl")

    def log_exporter(self) -> LogRecordExporter:
        return FileLogExporter(self._ensure_dir() / "logs.jsonl")

    def metric_reader(self) -> MetricReader:
        exporter = FileMetricExporter(
            self._ensure_dir() / "metrics.jsonl", preferred_temporality={Histogram: AggregationTemporality.DELTA}
        )
        return PeriodicExportingMetricReader(exporter, export_interval_millis=self.metrics_export_interval_s * 1000)


_device_export_active: ContextVar[bool] = ContextVar("palmimo_device_export_active", default=False)


class _DeviceExportFailureFilter(logging.Filter):
    def __init__(self) -> None:
        super().__init__()
        self._warned = False
        self._lock = threading.Lock()

    def filter(self, record: logging.LogRecord) -> bool:
        if _device_export_active.get() and record.levelno >= logging.WARNING:
            with self._lock:
                level = logging.DEBUG if self._warned else logging.WARNING
                self._warned = True
            record.levelno = level
            record.levelname = logging.getLevelName(level)
        return True


_device_export_failure_filter = _DeviceExportFailureFilter()
for _exporter_type in (OTLPSpanExporter, OTLPLogExporter, OTLPMetricExporter):
    logging.getLogger(_exporter_type.__module__).addFilter(_device_export_failure_filter)


class _DeviceExporter:
    def export(self, *args: Any, **kwargs: Any) -> Any:
        # Exporters share module loggers with applications; scope filtering to this export call.
        token = _device_export_active.set(True)
        try:
            return super().export(*args, **kwargs)
        finally:
            _device_export_active.reset(token)


class _DeviceSpanExporter(_DeviceExporter, OTLPSpanExporter):
    pass


class _DeviceLogExporter(_DeviceExporter, OTLPLogExporter):
    pass


class _DeviceMetricExporter(_DeviceExporter, OTLPMetricExporter):
    pass


@dataclass(frozen=True)
class DeviceCollector:
    """The OpenTelemetry Collector on the robot, over OTLP/HTTP (JSON) at :data:`DEVICE_COLLECTOR_ENDPOINT`.

    JSON, not protobuf: the protobuf exporter needs ``protobuf>=5``, which apps pinned to
    ``mediapipe==0.10.18`` (``protobuf<5``) cannot install.

    The address is fixed on purpose: an app only declares that it sends to the robot's Collector, and
    ``OTEL_EXPORTER_OTLP_*_ENDPOINT`` cannot redirect it. Export runs on background threads; if the Collector
    is down, records are retried for up to :data:`DEVICE_COLLECTOR_TIMEOUT_S` per batch, then dropped, and
    the robot carries on.
    """

    metrics_export_interval_s: float = 15.0

    @staticmethod
    def _url(signal: str) -> str:
        return f"{DEVICE_COLLECTOR_ENDPOINT}/v1/{signal}"

    def span_exporter(self) -> SpanExporter:
        return _DeviceSpanExporter(
            endpoint=self._url("traces"), timeout=DEVICE_COLLECTOR_TIMEOUT_S, compression=Compression.NONE
        )

    def log_exporter(self) -> LogRecordExporter:
        return _DeviceLogExporter(
            endpoint=self._url("logs"), timeout=DEVICE_COLLECTOR_TIMEOUT_S, compression=Compression.NONE
        )

    def metric_reader(self) -> MetricReader:
        exporter = _DeviceMetricExporter(
            endpoint=self._url("metrics"),
            timeout=DEVICE_COLLECTOR_TIMEOUT_S,
            compression=Compression.NONE,
            # A cumulative histogram's min / max cover the whole run; a Collector cannot turn that back into
            # an interval's.
            preferred_temporality={Histogram: AggregationTemporality.DELTA},
        )
        return PeriodicExportingMetricReader(exporter, export_interval_millis=self.metrics_export_interval_s * 1000)


@dataclass(frozen=True)
class Telemetry:
    """The providers :func:`configure` built. Pass them to instrumentation, or use the globals."""

    tracer_provider: TracerProvider
    logger_provider: LoggerProvider
    meter_provider: MeterProvider
    destinations: tuple[Destination, ...]
    sdk_log_forwarder: _sdk_logs.SdkLogForwarder | None = None

    def force_flush(self, timeout_millis: int = 30_000) -> bool:
        traces = self.tracer_provider.force_flush(timeout_millis)
        logs = self.logger_provider.force_flush(timeout_millis)
        metrics_ = self.meter_provider.force_flush(timeout_millis)
        return traces and logs and metrics_

    def shutdown(self) -> None:
        """Flush and close every destination (metrics get one last export). Call once, at application exit."""
        if self.sdk_log_forwarder is not None:
            _sdk_logs.uninstall(self.sdk_log_forwarder)  # before the provider closes: nothing is sent into it after
        _incident.drain_all(DRAIN_INCIDENTS_S)  # dumps still being read emit into the logger provider closed below
        for provider in (self.tracer_provider, self.logger_provider, self.meter_provider):
            _shutdown.mark_closed(provider)
            provider.shutdown()


def _palmimo_sdk_version() -> str | None:
    try:
        return importlib.metadata.version("palmimo-sdk")
    except importlib.metadata.PackageNotFoundError:
        return None


def _build_resource(
    service_name: str | None,
    service_version: str | None,
    environment: str | None,
    extra: Mapping[str, str] | None,
) -> Resource:
    script_name = Path(sys.argv[0]).name if sys.argv and sys.argv[0] else ""
    executable_name = Path(sys.executable).name if sys.executable else ""
    fallback = (
        f"unknown_service:{script_name or executable_name}" if script_name or executable_name else "unknown_service"
    )
    attributes: dict[str, str] = {}
    if service_version:
        attributes[attrs.SERVICE_VERSION] = service_version
    if environment:
        attributes[attrs.DEPLOYMENT_ENVIRONMENT_NAME] = environment
    if sdk_version := _palmimo_sdk_version():
        attributes[attrs.PALMIMO_SDK_VERSION] = sdk_version
    attributes.update(extra or {})
    attributes[attrs.SERVICE_NAME] = (
        service_name or attributes.get(attrs.SERVICE_NAME) or os.environ.get("PALMIMO_SERVICE_NAME") or fallback
    )
    # Resource.create also merges OTEL_RESOURCE_ATTRIBUTES and the SDK defaults
    # (telemetry.sdk.*, and a per-process service.instance.id).
    return Resource.create(attributes)


def _as_destinations(to: Destination | Sequence[Destination] | None) -> tuple[Destination, ...]:
    if to is None:
        return (DeviceCollector(),)
    destinations = (to,) if isinstance(to, Destination) else tuple(to)
    if not destinations:
        raise ValueError("configure(to=...) needs at least one destination")
    for destination in destinations:
        if not isinstance(destination, Destination):
            raise TypeError(f"not a destination: {destination!r} (use LocalFiles() or DeviceCollector())")
    return destinations


def _set_global_logger_and_meter_providers(logger_provider: LoggerProvider, meter_provider: MeterProvider) -> None:
    if isinstance(_logs.get_logger_provider(), ProxyLoggerProvider):
        _logs.set_logger_provider(logger_provider)
    if isinstance(metrics.get_meter_provider(), _ProxyMeterProvider):
        metrics.set_meter_provider(meter_provider)


_heap_frozen = False
_heap_frozen_lock = threading.Lock()


def _freeze_startup_heap() -> None:
    # CPython's full collection walks every tracked object, so its pause grows with the whole heap, and
    # the exports' allocations are what start one: about 30 ms on the robot for a small app, past
    # a 60 fps frame. Frozen objects are skipped. Only once per process: a later freeze would pin the
    # earlier providers, which become garbage when the app replaces them.
    global _heap_frozen
    with _heap_frozen_lock:
        if _heap_frozen:
            return
        _heap_frozen = True
    gc.collect()  # garbage left at freeze time is never collected
    gc.freeze()


def configure(
    *,
    service_name: str | None = None,
    service_version: str | None = None,
    environment: str | None = None,
    to: Destination | Sequence[Destination] | None = None,
    resource_attributes: Mapping[str, str] | None = None,
    set_global: bool | None = None,
    forward_loggers: Sequence[str] = (_sdk_logs.SDK_LOGGER_NAME,),
) -> Telemetry:
    """Build tracer, logger and meter providers that send to *to* (default: ``DeviceCollector()``).

    *to* is one destination or a list of them; every record goes to each.

    *set_global* installs the providers as the OpenTelemetry globals; it defaults to True when
    *service_name* is given and False otherwise. A global that is already set is left in place,
    and a warning names the providers that were not installed.

    *forward_loggers*: Python loggers whose WARNING and above records (and their children's) are sent to
    the new logger provider as logs, thinned, with paths cut and the exception and its traceback attached.
    The default is the SDK's own ``palmimo_sdk``. An application's loggers are not sent unless named here,
    because they can carry what users said or showed. A later ``configure()`` takes the handler over,
    :meth:`Telemetry.shutdown` removes it, and an empty tuple attaches none and removes the one an
    earlier ``configure()`` attached.

    The first setup in a process (this call, or the automatic setup an instrumentation class runs) collects
    the garbage and then calls ``gc.freeze()``: the objects alive at that point, mostly imported modules, are
    left out of later full collections, which shortens their pause in the control loop. Such an object that
    later becomes part of a garbage cycle is never freed, together with what it then references; each one
    can leak only once. ``gc.unfreeze()`` undoes the freeze.
    """
    _freeze_startup_heap()  # first: a finalizer it runs may start the automatic setup, which this call then overrides
    return _build_telemetry(
        service_name=service_name,
        service_version=service_version,
        environment=environment,
        to=to,
        resource_attributes=resource_attributes,
        set_global=set_global,
        forward_loggers=forward_loggers,
    )


def _build_telemetry(
    *,
    service_name: str | None = None,
    service_version: str | None = None,
    environment: str | None = None,
    to: Destination | Sequence[Destination] | None = None,
    resource_attributes: Mapping[str, str] | None = None,
    set_global: bool | None = None,
    forward_loggers: Sequence[str] = (_sdk_logs.SDK_LOGGER_NAME,),
) -> Telemetry:
    """:func:`configure` without the heap freeze."""
    destinations = _as_destinations(to)
    resource = _build_resource(service_name, service_version, environment, resource_attributes)

    tracer_provider = TracerProvider(resource=resource)
    logger_provider = LoggerProvider(resource=resource)
    for destination in destinations:
        tracer_provider.add_span_processor(BatchSpanProcessor(destination.span_exporter()))
        logger_provider.add_log_record_processor(BatchLogRecordProcessor(destination.log_exporter()))
    meter_provider = MeterProvider(
        resource=resource,
        metric_readers=[d.metric_reader() for d in destinations],
        exemplar_filter=AlwaysOffExemplarFilter(),  # nothing reads exemplars; each one costs a record per measurement
    )

    if set_global is None:
        set_global = service_name is not None
    if set_global:
        if isinstance(trace.get_tracer_provider(), trace.ProxyTracerProvider):
            trace.set_tracer_provider(tracer_provider)
        _set_global_logger_and_meter_providers(logger_provider, meter_provider)
        not_installed = [
            name
            for name, installed, ours in (
                ("tracer", trace.get_tracer_provider(), tracer_provider),
                ("logger", _logs.get_logger_provider(), logger_provider),
                ("meter", metrics.get_meter_provider(), meter_provider),
            )
            if installed is not ours
        ]
        if not_installed:
            logging.getLogger("palmimo_observability").warning(
                "OpenTelemetry global %s provider already set; the one from configure() was not installed. "
                "Pass telemetry.tracer_provider, logger_provider and meter_provider to the instrumentation explicitly.",
                "/".join(not_installed),
            )

    forwarder = None
    if forward_loggers:
        forwarder = _sdk_logs.install(logger_provider, forward_loggers)
    else:
        _sdk_logs.detach()  # an earlier configure() must not keep forwarding into a provider the app has replaced
    return Telemetry(tracer_provider, logger_provider, meter_provider, destinations, forwarder)
