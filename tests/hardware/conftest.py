"""One connected robot and one telemetry session for the whole hardware run.

Spans and events go to both the usual JSONL files (kept for inspection) and
in-memory exporters (cleared before each test, so each test sees only its own).
"""

import json
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from opentelemetry.sdk._logs import ReadableLogRecord
from opentelemetry.sdk._logs.export import InMemoryLogRecordExporter, SimpleLogRecordProcessor
from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from palmimo_sdk import FaceDisplay, Speaker

from palmimo_observability import InstrumentedDynamixelDriver, InstrumentedPalmimo
from palmimo_observability.sdk import LocalFiles, Telemetry, configure, default_output_dir

OUTPUT_DIR = pytest.StashKey[Path]()


@dataclass
class RobotSession:
    robot: InstrumentedPalmimo
    telemetry: Telemetry
    output_dir: Path
    span_exporter: InMemorySpanExporter
    log_exporter: InMemoryLogRecordExporter
    startup_spans: tuple[ReadableSpan, ...]
    startup_events: tuple[ReadableLogRecord, ...]

    def spans(self, name: str) -> list[ReadableSpan]:
        return [s for s in self.span_exporter.get_finished_spans() if s.name == name]

    def outcomes(self, name: str) -> list[Any]:
        return [s.attributes.get("palmimo.outcome") for s in self.spans(name)]

    def events(self, name: str) -> list[ReadableLogRecord]:
        return [r for r in self.log_exporter.get_finished_logs() if r.log_record.event_name == name]

    def file_records(self) -> tuple[list[dict], list[dict]]:
        """Flush, then read every span and event back from the JSONL files."""
        self.telemetry.force_flush()
        spans = _read(self.output_dir / "traces.jsonl", "resourceSpans", "scopeSpans", "spans")
        events = _read(self.output_dir / "logs.jsonl", "resourceLogs", "scopeLogs", "logRecords")
        return spans, events


def _read(path: Path, resource_key: str, scope_key: str, record_key: str) -> list[dict]:
    records: list[dict] = []
    for line in path.read_text().splitlines():
        for resource in json.loads(line).get(resource_key, []):
            for scope in resource.get(scope_key, []):
                records.extend(scope.get(record_key, []))
    return records


@pytest.fixture(scope="session")
def robot_session(request: pytest.FixtureRequest) -> Iterator[RobotSession]:
    config = request.config
    output_dir = default_output_dir() / time.strftime("hardware-test-%Y%m%d-%H%M%S")
    config.stash[OUTPUT_DIR] = output_dir

    telemetry = configure(service_name="palmimo-hardware-test", to=LocalFiles(output_dir=output_dir))
    span_exporter, log_exporter = InMemorySpanExporter(), InMemoryLogRecordExporter()
    telemetry.tracer_provider.add_span_processor(SimpleSpanProcessor(span_exporter))
    telemetry.logger_provider.add_log_record_processor(SimpleLogRecordProcessor(log_exporter))

    robot = InstrumentedPalmimo(
        driver=InstrumentedDynamixelDriver(
            port=config.getoption("--robot-port"), logger_provider=telemetry.logger_provider
        ),
        display=FaceDisplay() if config.getoption("--display") else None,
        speaker=Speaker() if config.getoption("--speaker") else None,
        tracer_provider=telemetry.tracer_provider,
        logger_provider=telemetry.logger_provider,
    )
    try:
        robot.connect()
        yield RobotSession(
            robot=robot,
            telemetry=telemetry,
            output_dir=output_dir,
            span_exporter=span_exporter,
            log_exporter=log_exporter,
            startup_spans=span_exporter.get_finished_spans(),
            startup_events=tuple(log_exporter.get_finished_logs()),
        )
    finally:
        robot.disconnect()
        telemetry.shutdown()


@pytest.fixture(autouse=True)
def fresh_records(robot_session: RobotSession) -> None:
    robot_session.span_exporter.clear()
    robot_session.log_exporter.clear()


def pytest_terminal_summary(terminalreporter: pytest.TerminalReporter, config: pytest.Config) -> None:
    if OUTPUT_DIR in config.stash:
        terminalreporter.write_line(f"Telemetry files: {config.stash[OUTPUT_DIR]}")
