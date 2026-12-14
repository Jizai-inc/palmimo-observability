import ast
import json
import subprocess
import sys
import textwrap
import time
import tomllib
from pathlib import Path

import pytest

from palmimo_observability._safety import never_raises

SRC = Path(__file__).resolve().parents[1] / "src" / "palmimo_observability"


def run_isolated(code: str) -> subprocess.CompletedProcess[str]:
    """Run in a fresh interpreter: OTel globals can only be set once per process."""
    return subprocess.run(
        [sys.executable, "-c", textwrap.dedent(code)], capture_output=True, text=True, check=False, timeout=30
    )


def test_only_sdk_py_imports_the_otel_sdk() -> None:
    offenders = []
    for path in SRC.rglob("*.py"):
        if path.name == "sdk.py":
            continue
        for node in ast.walk(ast.parse(path.read_text())):
            names = [a.name for a in node.names] if isinstance(node, ast.Import) else []
            if isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module]
            offenders += [f"{path.name}: {n}" for n in names if n.startswith("opentelemetry.sdk")]
    assert offenders == []


def test_sdk_extra_does_not_pull_in_protobuf() -> None:
    """Apps pin mediapipe==0.10.18, which needs protobuf<5; OTel's protobuf packages need >=5."""
    lock = tomllib.loads((SRC.parents[1] / "uv.lock").read_text())
    packages = {p["name"]: p for p in lock["package"]}
    root = packages["palmimo-observability"]
    pending = [d["name"] for d in root.get("dependencies", []) + root["optional-dependencies"]["sdk"]]
    seen: set[str] = set()
    while pending:
        name = pending.pop()
        if name not in seen:
            seen.add(name)
            pending += [d["name"] for d in packages[name].get("dependencies", [])]
    assert "protobuf" not in seen, (
        "palmimo-observability[sdk] now depends on protobuf, so apps pinned to mediapipe==0.10.18 "
        "(protobuf<5) can't install it. Use OTel's *-json-* exporters, not *-proto-*."
    )


def test_import_does_not_load_the_sdk() -> None:
    result = run_isolated("""
        import sys, palmimo_observability
        assert "opentelemetry.sdk" not in sys.modules, "importing the package pulled in the SDK"
    """)
    assert result.returncode == 0, result.stderr


def test_configure_with_a_service_name_installs_the_globals_that_unwired_instrumentation_records_to(
    tmp_path: Path,
) -> None:
    result = run_isolated(f"""
        import json
        from opentelemetry import metrics
        from palmimo_observability.sdk import LocalFiles, configure
        telemetry = configure(service_name="named-app", to=LocalFiles(output_dir={str(tmp_path)!r}))
        assert metrics.get_meter_provider() is telemetry.meter_provider
        metrics.get_meter("t").create_counter("palmimo.test.count").add(1)
        telemetry.shutdown()
        line = json.loads(open({str(tmp_path / "metrics.jsonl")!r}).read().splitlines()[-1])
        attrs = {{a["key"]: a["value"] for a in line["resourceMetrics"][0]["resource"]["attributes"]}}
        assert attrs["service.name"]["stringValue"] == "named-app", attrs
    """)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    "arguments",
    ["", 'service_name="t", set_global=False', "set_global=None"],
    ids=["no-name", "explicit-false", "none"],
)
def test_configure_leaves_globals_alone_without_a_name_or_when_told_not_to(tmp_path: Path, arguments: str) -> None:
    result = run_isolated(f"""
        from opentelemetry import metrics, trace
        from palmimo_observability.sdk import LocalFiles, configure
        configure({arguments + ", " if arguments else ""}to=LocalFiles(output_dir={str(tmp_path)!r}))
        assert isinstance(trace.get_tracer_provider(), trace.ProxyTracerProvider)
        assert type(metrics.get_meter_provider()).__name__ == "_ProxyMeterProvider"
    """)
    assert result.returncode == 0, result.stderr


def test_exit_flush_skips_providers_the_application_already_shut_down(tmp_path: Path) -> None:
    result = run_isolated(f"""
        import logging
        from opentelemetry import metrics
        from palmimo_observability import InstrumentedPalmimo, _shutdown
        from palmimo_observability.sdk import LocalFiles, configure
        records = []
        class Collect(logging.Handler):
            def emit(self, record):
                records.append(record)
        logging.getLogger().addHandler(Collect())
        telemetry = configure(service_name="t", to=LocalFiles(output_dir={str(tmp_path)!r}))
        robot = InstrumentedPalmimo(auto_wake=False)
        metrics.get_meter("t").create_counter("palmimo.test.count").add(1)
        telemetry.shutdown()
        _shutdown._on_exit()
        warnings = [r.getMessage() for r in records if r.levelno >= logging.WARNING]
        assert not warnings, warnings
    """)
    assert result.returncode == 0, result.stderr


def test_configure_warns_when_it_cannot_install_the_globals(tmp_path: Path) -> None:
    result = run_isolated(f"""
        import logging
        from opentelemetry import trace
        from opentelemetry.sdk.trace import TracerProvider
        from palmimo_observability.sdk import LocalFiles, configure
        records = []
        class Collect(logging.Handler):
            def emit(self, record):
                records.append(record)
        logging.getLogger("palmimo_observability").addHandler(Collect())
        trace.set_tracer_provider(TracerProvider())
        configure(service_name="t", to=LocalFiles(output_dir={str(tmp_path)!r}))
        assert [r.levelno for r in records] == [logging.WARNING], records
    """)
    assert result.returncode == 0, result.stderr


def test_configure_does_not_override_an_existing_global(tmp_path: Path) -> None:
    result = run_isolated(f"""
        from opentelemetry import trace
        from opentelemetry.sdk.trace import TracerProvider
        from palmimo_observability.sdk import LocalFiles, configure
        existing = TracerProvider()
        trace.set_tracer_provider(existing)
        configure(service_name="t", to=LocalFiles(output_dir={str(tmp_path)!r}), set_global=True)
        assert trace.get_tracer_provider() is existing
    """)
    assert result.returncode == 0, result.stderr
    assert "Overriding" not in result.stderr  # we checked first instead of relying on OTel's warning


def test_configure_writes_otlp_json_lines(tmp_path: Path) -> None:
    from palmimo_observability.sdk import LocalFiles, configure

    out = tmp_path / "nested" / "telemetry"  # must be created by configure()
    telemetry = configure(service_name="palmimo-test", service_version="0.1.0", to=LocalFiles(output_dir=out))
    tracer = telemetry.tracer_provider.get_tracer("test")
    logger = telemetry.logger_provider.get_logger("test")
    with tracer.start_as_current_span("palmimo.test.wave"):
        logger.emit(timestamp=time.time_ns(), event_name="palmimo.test.event", body="x")
    telemetry.shutdown()

    span_line = json.loads((out / "traces.jsonl").read_text().splitlines()[0])
    resource = {a["key"]: a["value"]["stringValue"] for a in span_line["resourceSpans"][0]["resource"]["attributes"]}
    span = span_line["resourceSpans"][0]["scopeSpans"][0]["spans"][0]
    log = json.loads((out / "logs.jsonl").read_text())["resourceLogs"][0]["scopeLogs"][0]["logRecords"][0]

    assert resource["service.name"] == "palmimo-test"
    assert resource["palmimo.sdk.version"] == "0.1.6"
    assert "service.instance.id" in resource
    assert len(span["traceId"]) == 32 and len(span["spanId"]) == 16  # hex, not base64
    assert isinstance(span["kind"], int)
    assert log["eventName"] == "palmimo.test.event"
    assert log["traceId"] == span["traceId"]


def test_configure_writes_metrics_at_shutdown(tmp_path: Path) -> None:
    from palmimo_observability.sdk import LocalFiles, configure

    telemetry = configure(service_name="palmimo-test", to=LocalFiles(output_dir=tmp_path))
    telemetry.meter_provider.get_meter("test").create_counter("palmimo.test.count").add(2)
    telemetry.shutdown()  # long before the 60 s interval: shutdown must still export

    line = json.loads((tmp_path / "metrics.jsonl").read_text().splitlines()[-1])
    (metric,) = line["resourceMetrics"][0]["scopeMetrics"][0]["metrics"]
    assert metric["name"] == "palmimo.test.count"
    assert metric["sum"]["dataPoints"][0]["asInt"] in (2, "2")


def test_configure_does_not_override_an_existing_global_meter_provider(tmp_path: Path) -> None:
    result = run_isolated(f"""
        from opentelemetry import metrics
        from opentelemetry.sdk.metrics import MeterProvider
        from palmimo_observability.sdk import LocalFiles, configure
        existing = MeterProvider()
        metrics.set_meter_provider(existing)
        telemetry = configure(service_name="t", to=LocalFiles(output_dir={str(tmp_path)!r}), set_global=True)
        assert metrics.get_meter_provider() is existing
        telemetry.shutdown()
    """)
    assert result.returncode == 0, result.stderr


def test_never_raises_swallows_telemetry_errors() -> None:
    @never_raises
    def broken() -> int:
        raise RuntimeError("bug in telemetry code")

    assert broken() is None


def test_never_raises_passes_results_through() -> None:
    assert never_raises(lambda: 42)() == 42


@pytest.mark.parametrize("module", ["_attributes", "_safety"])
def test_internal_modules_import_without_the_sdk(module: str) -> None:
    result = run_isolated(f"""
        import sys, palmimo_observability.{module}
        assert "opentelemetry.sdk" not in sys.modules
    """)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    "first_setup",
    [
        "configure(to=LocalFiles(output_dir=out / '1'))",
        "InstrumentedPalmimo(handle_sigterm=False)",  # the automatic setup, with no configure() call
    ],
)
def test_first_setup_collects_the_garbage_then_freezes_the_heap_once(tmp_path: Path, first_setup: str) -> None:
    """Full collections skip what was alive at the first setup; garbage is collected, not pinned."""
    result = run_isolated(f"""
        import gc, weakref
        from pathlib import Path
        from palmimo_observability import InstrumentedPalmimo
        from palmimo_observability.sdk import LocalFiles, configure
        out = Path({str(tmp_path)!r})
        gc.disable()  # only the setup may collect the cycle below
        class Node: pass
        before = Node()
        cycle = Node(); cycle.me = cycle; cycle_ref = weakref.ref(cycle); del cycle
        {first_setup}
        assert cycle_ref() is None, "garbage alive at setup was frozen instead of collected"
        assert not any(o is before for o in gc.get_objects()), "full collections still scan the startup heap"
        after = Node()
        configure(to=LocalFiles(output_dir=out / "2")).shutdown()
        assert any(o is after for o in gc.get_objects()), "a later configure() froze the heap again"
    """)
    assert result.returncode == 0, result.stderr


def test_instrumentation_built_from_a_finalizer_on_another_thread_does_not_hang_the_automatic_setup() -> None:
    result = run_isolated("""
        import gc, threading
        from palmimo_observability import InstrumentedPalmimo
        gc.disable()
        built = []
        class BuildsWhenCollected:
            def __del__(self):
                worker = threading.Thread(target=lambda: built.append(InstrumentedPalmimo(handle_sigterm=False)))
                worker.start(); worker.join()
        cycle = BuildsWhenCollected(); cycle.me = cycle; del cycle
        InstrumentedPalmimo(handle_sigterm=False)
        assert built, "the setup did not collect the cycle"
    """)
    assert result.returncode == 0, result.stderr


def test_configure_keeps_its_log_forwarding_when_its_collection_runs_the_automatic_setup(tmp_path: Path) -> None:
    result = run_isolated(f"""
        import gc, logging
        from palmimo_observability import InstrumentedPalmimo
        from palmimo_observability.sdk import LocalFiles, configure
        gc.disable()
        class BuildsWhenCollected:
            def __del__(self): InstrumentedPalmimo(handle_sigterm=False)
        cycle = BuildsWhenCollected(); cycle.me = cycle; del cycle
        telemetry = configure(to=LocalFiles(output_dir={str(tmp_path)!r}))
        logging.getLogger("palmimo_sdk").warning("servo bus slow")
        telemetry.shutdown()
    """)
    assert result.returncode == 0, result.stderr
    assert "servo bus slow" in (tmp_path / "logs.jsonl").read_text()
