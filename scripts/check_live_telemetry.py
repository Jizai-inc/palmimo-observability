"""Hold what the library really emits against the registry in model/, with Weaver's live-check.

    WEAVER=/path/to/weaver uv run --extra sdk python scripts/check_live_telemetry.py [--report report.json]

Starts a live-check receiver, sends it the whole pytest suite (tests/conftest.py exports every provider it
builds when PALMIMO_LIVE_CHECK_OTLP is set) and one smoke session through ``configure()``, then reads the report.
Exits 1, with one line per reason, if Weaver reports a violation, or if the checks Weaver does not make fail:
a declared name never emitted, a signal with no samples, a span event without its declared attributes, a name
declared in model/ that model/reserved.json does not reserve, a ``palmimo.`` name in the report that is neither
reserved nor an app name used by the tests, a matcher that never matched, or the suite failing.

The advice rules are in policies/live_check/, the matchers and filters in .weaver.toml, the reserved names in
model/reserved.json.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import urllib.request
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))

STARTUP_TIMEOUT_S = 120.0
STOP_TIMEOUT_S = 300.0  # /stop waits until the receiver has judged every sample
SIGNALS = ("span", "log", "metric", "resource")  # entity types that must have at least one sample
LISTEN_ADDRESS = "127.0.0.1"
MAX_LISTED_VIOLATIONS = 25
# Prefixes the tests give to an app's own names. Anything else under ``palmimo.`` must be reserved in
# model/reserved.json, so a namespace the library starts using without a declaration fails here instead of
# passing as an app name.
APP_NAME_PREFIXES = ("palmimo.app.", "palmimo.test.", "palmimo.stt.", "palmimo.cv.")
# palmimo.operation.name also names the neck methods a hot neck refuses (palmimo.motion.thermal_refused);
# those methods have no span, so the span names its template expands to are never emitted.
SPANLESS_OPERATIONS = frozenset({"palmimo.nod", "palmimo.head_shake", "palmimo.look"})


class Weaver:
    """A ``weaver registry live-check --output http`` process and its admin port."""

    def __init__(self, binary: str) -> None:
        self._stdout = tempfile.TemporaryFile()
        self._ready = threading.Event()
        self._stderr_lines: list[str] = []
        self.otlp_port = 0
        self.admin_port = 0
        self._process = subprocess.Popen(
            [binary, "registry", "live-check", "-r", "model", "--v2", "--format", "json", "--output", "http"],
            cwd=ROOT,
            stdout=self._stdout,
            stderr=subprocess.PIPE,
            text=True,
        )
        self._reader = threading.Thread(target=self._read_stderr, daemon=True)
        self._reader.start()

    def _read_stderr(self) -> None:
        assert self._process.stderr is not None
        for line in self._process.stderr:
            self._stderr_lines.append(line)
            if match := re.search(rf"OTLP HTTP listener started on {LISTEN_ADDRESS}:(\d+)", line):
                self.otlp_port = int(match[1])
            if match := re.search(rf"POST to http://{LISTEN_ADDRESS}:(\d+)/stop", line):
                self.admin_port = int(match[1])
            if self.otlp_port and self.admin_port:
                self._ready.set()
        self._ready.set()  # the process ended

    def wait_ready(self) -> None:
        if not self._ready.wait(STARTUP_TIMEOUT_S) or not (self.otlp_port and self.admin_port):
            self.kill()
            tail = "".join(self._stderr_lines[-15:])
            raise RuntimeError(f"weaver did not start a live-check receiver:\n{tail}")

    @property
    def otlp_endpoint(self) -> str:
        return f"http://{LISTEN_ADDRESS}:{self.otlp_port}"

    def _admin(self, path: str, method: str, timeout: float) -> bytes:
        request = urllib.request.Request(f"http://{LISTEN_ADDRESS}:{self.admin_port}{path}", method=method)
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.read()

    def stop_and_report(self) -> dict[str, Any]:
        self._admin("/stop", "POST", STOP_TIMEOUT_S)
        return json.loads(self._admin("/report", "GET", 60))

    def shutdown(self) -> int:
        """End the process after the report was read; its exit code carries violations and coverage."""
        self._admin("/shutdown", "POST", 30)
        code = self._process.wait(timeout=60)
        self._reader.join(timeout=5)
        return code

    def kill(self) -> None:
        if self._process.poll() is None:
            self._process.kill()
            self._process.wait()

    def diagnostics(self) -> str:
        return "".join(self._stderr_lines)


class _LiveCheckDestination:
    """A ``configure()`` destination that sends protobuf OTLP/HTTP to the receiver (it takes nothing else)."""

    def __init__(self, endpoint: str) -> None:
        self._endpoint = endpoint

    def span_exporter(self):  # noqa: ANN201
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

        return OTLPSpanExporter(endpoint=f"{self._endpoint}/v1/traces")

    def log_exporter(self):  # noqa: ANN201
        from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter

        return OTLPLogExporter(endpoint=f"{self._endpoint}/v1/logs")

    def metric_reader(self):  # noqa: ANN201
        from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
        from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader

        exporter = OTLPMetricExporter(endpoint=f"{self._endpoint}/v1/metrics")
        return PeriodicExportingMetricReader(exporter, export_interval_millis=3600 * 1000)


def run_pytest(endpoint: str) -> int:
    env = {**os.environ, "PALMIMO_LIVE_CHECK_OTLP": endpoint}
    return subprocess.run([sys.executable, "-m", "pytest", "-q"], cwd=ROOT, env=env, check=False).returncode


def run_smoke_session(endpoint: str) -> None:
    import smoke_session

    from palmimo_observability.sdk import configure

    telemetry = configure(
        service_name=smoke_session.SERVICE_NAME, environment="fake", to=_LiveCheckDestination(endpoint)
    )
    try:
        smoke_session.record_session(telemetry, None)
    finally:
        telemetry.shutdown()


def _model_documents() -> Iterator[dict[str, Any]]:
    for path in sorted((ROOT / "model").glob("*.yaml")):
        if path.name != "manifest.yaml":
            yield yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def _span_event_definitions() -> list[dict[str, Any]]:
    return [
        event
        for document in _model_documents()
        for event in document.get("events") or []
        if (event.get("annotations") or {}).get("palmimo", {}).get("signal") == "span_event"
    ]


def declared_span_events() -> set[str]:
    return {event["name"] for event in _span_event_definitions()}


def span_event_attributes() -> dict[str, tuple[set[str], set[str]]]:
    """For each declared span event: its required attribute keys and all the keys it may carry."""
    return {
        event["name"]: (
            {a["ref"] for a in event.get("attributes") or [] if a.get("requirement_level") == "required"},
            {a["ref"] for a in event.get("attributes") or []},
        )
        for event in _span_event_definitions()
    }


def _expand_template(pattern: str, enums: dict[str, list[str]]) -> list[str]:
    """Span names a template stands for; a placeholder that is not an enum leaves the literal part before it."""
    match = re.search(r"\{([^}]+)\}", pattern)
    if not match:
        return [pattern]
    members = enums.get(match[1])
    if not members:
        return [pattern[: match.start()]]
    return [
        name
        for member in members
        for name in _expand_template(pattern[: match.start()] + member + pattern[match.end() :], enums)
    ]


def declared_names() -> set[str]:
    """The attribute keys, span names, event names and metric names that model/ defines (not upstream refs)."""
    documents = list(_model_documents())
    attributes = [a for d in documents for a in d.get("attributes") or []]
    enums = {a["key"]: [m["value"] for m in a["type"]["members"]] for a in attributes if isinstance(a["type"], dict)}
    names = {a["key"] for a in attributes}
    for document in documents:
        for span in document.get("spans") or []:
            for template in span["name"]["templates"]:
                names.update(_expand_template(template, enums))
        names.update(e["name"] for e in document.get("events") or [])
        names.update(m["name"] for m in document.get("metrics") or [])
    return names


def declared_span_names() -> tuple[set[str], set[str]]:
    """Span names model/ declares: exact names, and the literal prefixes of templates with an open placeholder."""
    documents = list(_model_documents())
    attributes = [a for d in documents for a in d.get("attributes") or []]
    enums = {a["key"]: [m["value"] for m in a["type"]["members"]] for a in attributes if isinstance(a["type"], dict)}
    exact: set[str] = set()
    prefixes: set[str] = set()
    for document in documents:
        for span in document.get("spans") or []:
            for template in span["name"]["templates"]:
                for name in _expand_template(template, enums):
                    (prefixes if re.search(r"\{[^}]+\}", template) and name == template.split("{")[0] else exact).add(
                        name
                    )
    return exact - SPANLESS_OPERATIONS, prefixes


def unseen_span_names(report: dict[str, Any]) -> list[str]:
    """Weaver counts a span type as seen once any of its names is, so each declared name is checked here."""
    seen = {sample["span"]["name"] for sample in report.get("samples", []) if sample.get("span")}
    exact, prefixes = declared_span_names()
    missing = exact - seen
    missing |= {f"{prefix}*" for prefix in prefixes if not any(name.startswith(prefix) for name in seen)}
    return sorted(missing)


def load_reserved() -> Callable[[str], bool]:
    reserved = json.loads((ROOT / "model" / "reserved.json").read_text(encoding="utf-8"))
    names, prefixes = set(reserved["names"]), tuple(reserved["prefixes"])
    return lambda name: name in names or name.startswith(prefixes)


def unreserved_declarations() -> list[str]:
    """Names declared in model/ that model/reserved.json does not cover, so the live check would not hold them."""
    is_reserved = load_reserved()
    uncovered = sorted(name for name in declared_names() if not is_reserved(name))
    return [f"declared in model/ but not reserved in model/reserved.json: {', '.join(uncovered)}"] if uncovered else []


def _walk(node: Any) -> Iterator[dict[str, Any]]:
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from _walk(value)
    elif isinstance(node, list):
        for item in node:
            yield from _walk(item)


def seen_span_events(report: dict[str, Any]) -> set[str]:
    return {
        event["name"]
        for node in _walk(report.get("samples", []))
        for event in node.get("span_events") or []
        if isinstance(event, dict) and "name" in event
    }


def emitted_names(report: dict[str, Any]) -> set[str]:
    """Every attribute key, span name, span event name, event name and metric name in the report."""
    statistics = report.get("statistics", {})
    names = {key for kind in ("registry", "non_registry") for key in statistics.get(f"seen_{kind}_attributes") or {}}
    for sample in report.get("samples", []):
        if span := sample.get("span"):
            names.add(span["name"])
        if log := sample.get("log"):
            if log.get("event_name"):  # log records of the SDK's own logging carry no event name
                names.add(log["event_name"])
        if metric := sample.get("metric"):
            names.add(metric["name"])
    return names | seen_span_events(report)


def stray_names(report: dict[str, Any]) -> list[str]:
    """``palmimo.`` names that are neither reserved nor an app name the tests use."""
    is_reserved = load_reserved()
    return sorted(
        name
        for name in emitted_names(report)
        if name.startswith("palmimo.") and not is_reserved(name) and not name.startswith(APP_NAME_PREFIXES)
    )


def span_event_attribute_failures(report: dict[str, Any]) -> list[str]:
    """Weaver matches a span event to one group that lists every span event attribute as optional."""
    declared = span_event_attributes()
    found: Counter[str] = Counter()
    for sample in report.get("samples", []):
        for event in (sample.get("span") or {}).get("span_events") or []:
            if event.get("name") not in declared:
                continue
            required, allowed = declared[event["name"]]
            keys = {a["name"] for a in event.get("attributes") or []}
            missing, extra = sorted(required - keys), sorted(keys - allowed)
            if missing or extra:
                found[f"span event {event['name']}: missing required {missing}, undeclared {extra}"] += 1
    return [f"{message} (x{count})" for message, count in sorted(found.items())]


def violations(report: dict[str, Any]) -> Counter[str]:
    found: Counter[str] = Counter()
    for node in _walk(report.get("samples", [])):
        if node.get("level") == "violation" and "message" in node:
            found[f"{node.get('id', '?')}: {node['message']}"] += 1
    return found


def unseen_names(statistics: dict[str, Any], span_events: set[str]) -> list[str]:
    """Declared names with no sample. Weaver lists span events here too but never counts them, so they are left out."""
    seen = {}
    for key in ("attributes", "metrics", "events", "spans"):
        seen.update({f"{key[:-1]} {name}": n for name, n in (statistics.get(f"seen_registry_{key}") or {}).items()})
    return sorted(name for name, n in seen.items() if not n and name.removeprefix("event ") not in span_events)


def failures_from_report(report: dict[str, Any], weaver_exit: int | None) -> list[str]:
    statistics = report.get("statistics", {})
    failures: list[str] = []

    found = violations(report)
    for message, count in found.most_common(MAX_LISTED_VIOLATIONS):
        failures.append(f"violation x{count}: {message}")
    if len(found) > MAX_LISTED_VIOLATIONS:
        failures.append(f"... and {len(found) - MAX_LISTED_VIOLATIONS} more violation kinds (see the report)")

    if not any(statistics.get(f"seen_registry_{key}") for key in ("attributes", "metrics", "events", "spans")):
        failures.append("the report has no registry statistics")
    if unseen := unseen_names(statistics, declared_span_events()):
        failures.append(f"declared but never emitted: {', '.join(unseen)}")

    if unseen_spans := unseen_span_names(report):
        failures.append(f"span names declared but never emitted: {', '.join(unseen_spans)}")

    by_type = statistics.get("total_entities_by_type", {})
    failures += [f"no {signal} samples reached the receiver" for signal in SIGNALS if not by_type.get(signal)]

    missing_events = sorted(declared_span_events() - seen_span_events(report))
    if missing_events:
        failures.append(f"span events declared but never emitted: {', '.join(missing_events)}")
    failures += span_event_attribute_failures(report)
    if stray := stray_names(report):
        failures.append(
            f"emitted under palmimo. but neither reserved in model/reserved.json nor an app name the tests use: "
            f"{', '.join(stray)}"
        )

    failures += [f"matcher {m['id']} matched no sample" for m in statistics.get("matchers", []) if not m.get("matched")]
    failures += [
        f"matcher {m['id']} failed on {m['errors']} samples: {m.get('first_error')}"
        for m in statistics.get("matchers", [])
        if m.get("errors")
    ]
    if not statistics.get("matchers"):
        failures.append("the report lists no matchers (is .weaver.toml read?)")

    if weaver_exit not in (0, None) and not failures:
        failures.append(f"weaver exited {weaver_exit}")
    return failures


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--report", type=Path, help="write Weaver's JSON report here")
    args = parser.parse_args(argv)

    binary = os.environ.get("WEAVER") or shutil.which("weaver")
    if not binary:
        print("weaver not found: set WEAVER or put it on PATH", file=sys.stderr)
        return 1

    try:
        subprocess.run([str(ROOT / "scripts/get_weaver.sh"), "--check", binary], check=True)
    except (OSError, subprocess.CalledProcessError) as error:
        print(f"cannot use weaver: {error}", file=sys.stderr)
        return 1

    failures = unreserved_declarations()
    weaver = Weaver(binary)
    report: dict[str, Any] = {}
    weaver_exit: int | None = None
    try:
        weaver.wait_ready()
        suite_exit = run_pytest(weaver.otlp_endpoint)
        if suite_exit != 0:
            failures.append(f"pytest exited {suite_exit}")
        run_smoke_session(weaver.otlp_endpoint)
        report = weaver.stop_and_report()
        if args.report:
            args.report.write_text(json.dumps(report, indent=2), encoding="utf-8")
        weaver_exit = weaver.shutdown()
    except Exception as error:
        failures.append(f"{type(error).__name__}: {error}")
    finally:
        weaver.kill()

    if report:
        failures += failures_from_report(report, weaver_exit)
    if failures:
        print("\nlive-check FAILED:\n" + "\n".join(f"  - {f}" for f in failures))
        return 1
    print(f"\nlive-check OK: entities {report['statistics']['total_entities_by_type']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
