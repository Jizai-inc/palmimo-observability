import builtins
import json
import sys
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from opentelemetry import _logs, metrics, trace
from opentelemetry.util._once import Once
from palmimo_sdk import Palmimo

from palmimo_observability import (
    InstrumentedDynamixelDriver,
    InstrumentedPalmimo,
    InstrumentedToolSet,
    ServoDriverTelemetry,
    _otel,
    emit_app_event,
    sdk,
    span,
    traced,
)

from .fakes import FakeDriver


@pytest.mark.parametrize(
    ("argument", "resource_name", "environment", "expected"),
    [
        ("explicit", "resource.app", "portal.app", "explicit"),
        (None, "resource.app", "portal.app", "resource.app"),
        (None, None, "portal.app", "portal.app"),
        (None, None, None, "unknown_service:app.py"),
    ],
)
def test_service_name_priority(monkeypatch, tmp_path, argument, resource_name, environment, expected):
    monkeypatch.setattr(sys, "argv", ["/apps/app.py"])
    monkeypatch.setenv("OTEL_SERVICE_NAME", "otel-name")
    if environment is None:
        monkeypatch.delenv("PALMIMO_SERVICE_NAME", raising=False)
    else:
        monkeypatch.setenv("PALMIMO_SERVICE_NAME", environment)
    kwargs = {"service_name": argument} if argument is not None else {}
    telemetry = sdk.configure(
        **kwargs,
        resource_attributes={"service.name": resource_name} if resource_name else None,
        to=sdk.LocalFiles(output_dir=tmp_path),
    )
    try:
        assert telemetry.tracer_provider.resource.attributes["service.name"] == expected
    finally:
        telemetry.shutdown()


@pytest.fixture
def auto_configuration(monkeypatch, tmp_path):
    from opentelemetry._logs import _internal as logs_internal
    from opentelemetry.metrics import _internal as metrics_internal

    for module, prefix in ((trace, "TRACER"), (logs_internal, "LOGGER"), (metrics_internal, "METER")):
        monkeypatch.setattr(module, f"_{prefix}_PROVIDER", None)
        monkeypatch.setattr(module, f"_{prefix}_PROVIDER_SET_ONCE", Once())
        proxy_name = f"_PROXY_{prefix}_PROVIDER"
        monkeypatch.setattr(module, proxy_name, type(getattr(module, proxy_name))())
    monkeypatch.setattr(_otel, "_auto_configure_attempted", False)
    configure = sdk.configure
    built = []

    def configure_for_test(**kwargs):
        telemetry = configure(**{**kwargs, "to": sdk.LocalFiles(output_dir=tmp_path)})
        built.append(telemetry)
        return telemetry

    monkeypatch.setattr(sdk, "configure", configure_for_test)
    yield built
    for telemetry in built:
        telemetry.shutdown()


class InstrumentedFakeDriver(ServoDriverTelemetry, FakeDriver):
    pass


@pytest.mark.parametrize("kind", ["facade", "driver", "mixin", "tools"])
@pytest.mark.parametrize("mode", ["automatic", "existing", "explicit"])
def test_instrumentation_auto_configuration(kind, mode, auto_configuration, tmp_path, monkeypatch):
    providers = {}
    existing = None
    if mode == "existing":
        existing = sdk.TracerProvider()
        trace.set_tracer_provider(existing)
    elif mode == "explicit":
        if kind in ("facade", "tools"):
            providers["tracer_provider"] = trace.NoOpTracerProvider()
        else:
            providers["meter_provider"] = metrics.NoOpMeterProvider()

    def construct():
        if kind == "facade":
            robot = InstrumentedPalmimo(handle_sigterm=False, driver=FakeDriver(), auto_wake=False, **providers)
            robot.connect()
            robot.disconnect()
        elif kind == "tools":
            import asyncio

            asyncio.run(InstrumentedToolSet(Palmimo(), **providers).call("wake_up", {}))
        elif kind == "mixin":
            InstrumentedFakeDriver(**providers).read_telemetry()
        else:
            driver = InstrumentedDynamixelDriver(port="/unused", **providers)
            from palmimo_sdk import DynamixelDriver

            monkeypatch.setattr(DynamixelDriver, "read_telemetry", lambda *args: FakeDriver().read_telemetry())
            driver.read_telemetry()

    try:
        construct()
        construct()
        if mode == "automatic":
            assert len(auto_configuration) == 1
            telemetry = auto_configuration[0]
            assert trace.get_tracer_provider() is telemetry.tracer_provider
            assert _logs.get_logger_provider() is telemetry.logger_provider
            assert metrics.get_meter_provider() is telemetry.meter_provider
            telemetry.force_flush()
            signal = "traces" if kind in ("facade", "tools") else "metrics"
            records = [json.loads(line) for line in (tmp_path / f"{signal}.jsonl").read_text().splitlines()]
            assert records
        else:
            assert not auto_configuration
            assert isinstance(metrics.get_meter_provider(), metrics._internal._ProxyMeterProvider)
            assert isinstance(_logs.get_logger_provider(), _logs._internal.ProxyLoggerProvider)
            if existing is not None:
                assert trace.get_tracer_provider() is existing
            else:
                assert isinstance(trace.get_tracer_provider(), trace.ProxyTracerProvider)
    finally:
        if existing is not None:
            existing.shutdown()


def test_missing_sdk_does_not_break_instrumentation(monkeypatch, auto_configuration):
    original_import = builtins.__import__
    attempts = []

    def without_sdk(name, *args, **kwargs):
        if name == "sdk" or name == "palmimo_observability.sdk":
            attempts.append(name)
            raise ImportError("SDK unavailable")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", without_sdk)
    for _ in range(2):
        robot = InstrumentedPalmimo(handle_sigterm=False)
        assert robot.step()
        robot.disconnect()
    assert len(attempts) == 1
    assert isinstance(trace.get_tracer_provider(), trace.ProxyTracerProvider)
    assert not auto_configuration


def test_helpers_do_not_auto_configure(auto_configuration):
    with span("palmimo.app.test"):
        emit_app_event("palmimo.app.test")

    @traced
    def work():
        return 42

    assert work() == 42
    assert not auto_configuration
    assert isinstance(trace.get_tracer_provider(), trace.ProxyTracerProvider)
    assert isinstance(_logs.get_logger_provider(), _logs._internal.ProxyLoggerProvider)
    assert isinstance(metrics.get_meter_provider(), metrics._internal._ProxyMeterProvider)


@pytest.mark.parametrize("signal", ["logger", "meter"])
def test_auto_configuration_preserves_other_global_providers(signal, auto_configuration):
    api = _logs if signal == "logger" else metrics
    existing = sdk.LoggerProvider() if signal == "logger" else sdk.MeterProvider()
    getattr(api, f"set_{signal}_provider")(existing)
    try:
        InstrumentedToolSet(Palmimo())
        assert len(auto_configuration) == 1
        assert getattr(api, f"get_{signal}_provider")() is existing
        assert trace.get_tracer_provider() is auto_configuration[0].tracer_provider
    finally:
        existing.shutdown()


def test_auto_configuration_discards_providers_when_application_wins(monkeypatch, auto_configuration):
    entered = threading.Event()
    resume = threading.Event()
    configure = sdk.configure
    shutdown = sdk.Telemetry.shutdown
    discarded = []

    def paused_configure(**kwargs):
        entered.set()
        assert resume.wait(5)
        return configure(**kwargs)

    def track_shutdown(telemetry):
        shutdown(telemetry)
        discarded.append(telemetry)

    monkeypatch.setattr(sdk, "configure", paused_configure)
    monkeypatch.setattr(sdk.Telemetry, "shutdown", track_shutdown)
    existing_logger = _logs.get_logger_provider()
    existing_meter = metrics.get_meter_provider()
    application = sdk.TracerProvider()
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(InstrumentedToolSet, Palmimo())
            try:
                assert entered.wait(5)
                trace.set_tracer_provider(application)
            finally:
                resume.set()
            future.result(timeout=5)
        assert trace.get_tracer_provider() is application
        assert _logs.get_logger_provider() is existing_logger
        assert metrics.get_meter_provider() is existing_meter
        assert len(auto_configuration) == 1
        assert discarded == auto_configuration
        auto_configuration.clear()
    finally:
        application.shutdown()
