"""Tracer and logger lookup: the injected provider if one was given, else the global one.

Instrumentation classes can lazily install the optional SDK; function helpers
only look up providers and never configure them.
"""

import logging
import threading

from opentelemetry import _logs, metrics, trace

from ._attributes import SCHEMA_URL, SCOPE_NAME
from ._safety import never_raises
from ._version import __version__


def get_tracer(tracer_provider: trace.TracerProvider | None = None) -> trace.Tracer:
    return trace.get_tracer(SCOPE_NAME, __version__, tracer_provider=tracer_provider, schema_url=SCHEMA_URL)


def get_event_logger(logger_provider: _logs.LoggerProvider | None = None) -> _logs.Logger:
    return _logs.get_logger(SCOPE_NAME, __version__, logger_provider=logger_provider, schema_url=SCHEMA_URL)


def get_meter(meter_provider: metrics.MeterProvider | None = None) -> metrics.Meter:
    return metrics.get_meter(SCOPE_NAME, __version__, meter_provider=meter_provider, schema_url=SCHEMA_URL)


_auto_configure_lock = threading.Lock()
_auto_configure_attempted = False


@never_raises
def ensure_configured(*providers: object) -> None:
    """Install default global providers once when a class has no injected providers.

    An existing global tracer provider opts the application out of automatic setup.
    Existing logger and meter providers are preserved by configure().
    SDK import and setup failures leave instrumentation usable without telemetry.
    """
    global _auto_configure_attempted
    if any(provider is not None for provider in providers):
        return
    with _auto_configure_lock:
        if _auto_configure_attempted:
            return
        if not isinstance(trace.get_tracer_provider(), trace.ProxyTracerProvider):
            return
        _auto_configure_attempted = True
        try:
            from .sdk import _build_telemetry, _freeze_startup_heap, _set_global_logger_and_meter_providers
        except ImportError:
            logging.getLogger("palmimo_observability").debug(
                "Automatic telemetry setup needs palmimo-observability[sdk]", exc_info=True
            )
            return
        telemetry = _build_telemetry(set_global=False)
        if isinstance(trace.get_tracer_provider(), trace.ProxyTracerProvider):
            trace.set_tracer_provider(telemetry.tracer_provider)
        if trace.get_tracer_provider() is not telemetry.tracer_provider:
            telemetry.shutdown()
            return
        _set_global_logger_and_meter_providers(telemetry.logger_provider, telemetry.meter_provider)
    # After the lock: the collection runs finalizers, and one that waits for another thread building
    # instrumentation would wait on it forever.
    _freeze_startup_heap()
