"""The palmimo_sdk logger's WARNING and above, sent as OTel logs."""

import io
import json
import logging
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from opentelemetry.sdk._logs import LoggerProvider
from opentelemetry.sdk._logs.export import InMemoryLogRecordExporter

from palmimo_observability import _sdk_logs, _throttle
from palmimo_observability.sdk import LocalFiles, configure


@pytest.fixture
def forwarding(logger_provider: LoggerProvider) -> Iterator[None]:
    # my_app.camera.sub is listed under its parent too: a record must still go out once
    forwarder = _sdk_logs.install(logger_provider, ("palmimo_sdk", "my_app.camera", "my_app.camera.sub"))
    yield
    _sdk_logs.uninstall(forwarder)


def sent(exporter: InMemoryLogRecordExporter) -> list[Any]:
    return [r.log_record for r in exporter.get_finished_logs()]


@pytest.mark.parametrize(
    ("logger", "level", "expected"),
    [
        ("palmimo_sdk.thermal", logging.WARNING, 1),
        ("palmimo_sdk", logging.ERROR, 1),
        ("palmimo_sdk.thermal", logging.INFO, 0),
        ("my_app", logging.ERROR, 0),
        ("my_app.other", logging.WARNING, 0),
        ("my_app.camera", logging.WARNING, 1),
        ("my_app.camera.sub", logging.WARNING, 1),
    ],
)
def test_only_chosen_loggers_warnings_and_above_are_sent(
    forwarding: None, log_exporter: InMemoryLogRecordExporter, logger: str, level: int, expected: int
) -> None:
    logging.getLogger("palmimo_sdk").setLevel(logging.DEBUG)
    logging.getLogger("my_app").setLevel(logging.DEBUG)
    logging.getLogger("my_app.camera").setLevel(logging.DEBUG)
    logging.getLogger(logger).log(level, "something %s", "happened")

    records = sent(log_exporter)
    assert len(records) == expected
    assert all(r.event_name is None and r.body == "something happened" for r in records)


def test_repeated_warning_is_sent_once_per_interval_with_the_dropped_count(
    forwarding: None, log_exporter: InMemoryLogRecordExporter, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [100.0]
    monkeypatch.setattr(_throttle.time, "monotonic", lambda: now[0])
    log = logging.getLogger("palmimo_sdk.io")
    for failing_motor in (1, 2, 3):  # one format string, different values
        log.warning("read failed on motor %d", failing_motor)
    now[0] += _sdk_logs.LOG_MIN_INTERVAL_S
    log.warning("read failed on motor %d", 4)

    first, second = sent(log_exporter)
    assert "palmimo.sdk.suppressed_logs" not in first.attributes
    assert second.attributes["palmimo.sdk.suppressed_logs"] == 2


@pytest.mark.parametrize(
    ("template", "argument", "kept", "secret"),
    [
        (
            "Could not write %s",
            "/home/alice/.local/state/palmimo/incidents/incident-1.jsonl",
            "incident-1.jsonl",
            "state",
        ),
        ("Opened %s", "file:///home/alice/state/dump.jsonl", "dump.jsonl", "state"),
        ("dir:%s", "/home/alice/state", "state", "lice"),
        ("PATH=%s", "/home/alice/bin:/home/alice/sbin", "sbin", "lice"),
        ("POST %s", "http://127.0.0.1:4318/v1/logs", "http://127.0.0.1:4318/.../logs", "/v1"),
        ("GET %s", "https://example.com/a/b", "https://example.com/.../b", "/a/"),
        ("Could not write %s", "/home/Alice Smith/private/dump.jsonl", "dump.jsonl", "Smith"),
        ("Opened %s", "/home/Alice Smith/My Documents/dump.jsonl", "dump.jsonl", "Documents"),
        ("Opened %s and then retried afterwards", "/home/alice/a.txt", "a.txt and then retried afterwards", "lice"),
        ("Opened %s", "/home/O'Connor/private/dump.jsonl", "dump.jsonl", "Connor"),
        ("Opened %s", "/home/a (old)/x.log", "x.log", "(old)"),
        ("Opened %s", '"/home/a/b c/d.log",', '"d.log",', "b c"),
        ("Opened %s", "(see /var/lib/x/y.log).", "(see y.log).", "/var"),
        ("Opened %s", "file:///home/Alice Smith/private/dump.jsonl", "file://.../dump.jsonl", "Smith"),
        ("Opened %s", "file:///home/O'Connor/x.log", "file://.../x.log", "Connor"),
    ],
)
def test_full_paths_never_reach_the_body_or_attributes(
    forwarding: None, log_exporter: InMemoryLogRecordExporter, template: str, argument: str, kept: str, secret: str
) -> None:
    try:
        raise OSError(f"cannot write {argument}")
    except OSError:
        logging.getLogger("palmimo_sdk.flight").warning(template, argument, exc_info=True)

    (record,) = sent(log_exporter)
    visible = json.dumps([record.body, dict(record.attributes)])
    assert kept in record.body
    assert "/home" not in visible
    assert secret not in visible
    assert "/" not in str(record.attributes["code.file.path"])


@pytest.mark.parametrize("app_handler", [False, True])
def test_a_warning_reaches_the_console_unless_the_app_handles_it(
    forwarding: None, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, app_handler: bool
) -> None:
    stream = io.StringIO()
    handlers = [logging.StreamHandler(stream)] if app_handler else []
    monkeypatch.setattr(logging.root, "handlers", handlers)
    for _ in range(3):  # the same format string: thinned for OTel, never for the console
        logging.getLogger("palmimo_sdk.io").warning("bus read failed")

    console = capsys.readouterr().err if not app_handler else stream.getvalue()
    elsewhere = stream.getvalue() if not app_handler else capsys.readouterr().err
    assert console.count("bus read failed") == 3
    assert elsewhere == ""  # printed once, by whoever handles it


def test_an_error_burst_is_cut_to_three_then_one_a_second(
    forwarding: None, log_exporter: InMemoryLogRecordExporter, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [100.0]
    monkeypatch.setattr(_throttle.time, "monotonic", lambda: now[0])
    log = logging.getLogger("palmimo_sdk.io")
    for _ in range(6):  # a consumer that raises on every camera frame
        log.error("bus failed")
    now[0] += 1.0
    log.error("bus failed")

    records = sent(log_exporter)
    assert len(records) == 4
    assert records[-1].attributes["palmimo.sdk.suppressed_logs"] == 3  # frames 4 to 6, not the ones that went out
    assert "palmimo.sdk.suppressed_logs" not in records[0].attributes


@pytest.mark.parametrize(("level", "first_burst"), [(logging.WARNING, 1), (logging.ERROR, 3)])
def test_thinning_remembers_a_bounded_number_of_formats(
    forwarding: None,
    log_exporter: InMemoryLogRecordExporter,
    monkeypatch: pytest.MonkeyPatch,
    level: int,
    first_burst: int,
) -> None:
    monkeypatch.setattr(_throttle.time, "monotonic", lambda: 100.0)  # nothing is ever due again
    log = logging.getLogger("palmimo_sdk.io")
    for _ in range(first_burst):  # an error burst uses up the format's free passes
        log.log(level, "the first format")
    for index in range(_sdk_logs.MAX_THINNING_KEYS):  # a format built per record, never the same twice
        log.log(level, f"unique {index}")
    log.log(level, "the first format")  # forgotten by now: it counts as new

    assert len(sent(log_exporter)) == first_burst + _sdk_logs.MAX_THINNING_KEYS + 1


def probes_sent(directory: Path) -> int:
    path = directory / "logs.jsonl"
    return path.read_text().count("palmimo-sdk-probe") if path.exists() else 0


@pytest.mark.parametrize(("forward", "second_sends"), [(("palmimo_sdk",), 2), ((), 0)])
def test_configure_twice_sends_each_warning_once_and_shutdown_stops_it(
    tmp_path: Path, forward: tuple[str, ...], second_sends: int
) -> None:
    first = configure(service_name="t", to=LocalFiles(output_dir=tmp_path / "first"), forward_loggers=forward)
    second = configure(service_name="t", to=LocalFiles(output_dir=tmp_path / "second"), forward_loggers=forward)
    logging.getLogger("palmimo_sdk").warning("palmimo-sdk-probe one")
    first.shutdown()  # an older Telemetry closing does not switch off the newer one
    logging.getLogger("palmimo_sdk").warning("palmimo-sdk-probe two")
    second.shutdown()
    logging.getLogger("palmimo_sdk").warning("palmimo-sdk-probe three")

    assert probes_sent(tmp_path / "first") == 0  # a newer configure() took over: one handler, no double send
    assert probes_sent(tmp_path / "second") == second_sends  # "one" and "two"; nothing after shutdown


def test_configure_without_forwarding_removes_an_earlier_forwarder(tmp_path: Path) -> None:
    first = configure(service_name="t", to=LocalFiles(output_dir=tmp_path / "first"))
    second = configure(service_name="t", to=LocalFiles(output_dir=tmp_path / "second"), forward_loggers=())
    logging.getLogger("palmimo_sdk").warning("palmimo-sdk-probe one")
    first.shutdown()
    second.shutdown()

    assert probes_sent(tmp_path / "first") == 0
    assert probes_sent(tmp_path / "second") == 0


def test_exception_attributes_carry_a_stacktrace_without_home_paths(
    forwarding: None, log_exporter: InMemoryLogRecordExporter
) -> None:
    namespace: dict[str, Any] = {}
    package = "/home/Alice Smith/app/.venv/lib/python3.12/site-packages/palmimo_sdk/robot.py"
    exec(
        compile("def fail():\n    raise ValueError('cannot read /home/Alice Smith/x/dump.jsonl')", package, "exec"),
        namespace,
    )
    app = "/home/Alice Smith/app/main.py"
    exec(compile("def run(fail):\n    fail()", app, "exec"), namespace)
    try:
        namespace["run"](namespace["fail"])
    except ValueError:
        logging.getLogger("palmimo_sdk.robot").error("step failed", exc_info=True)

    (record,) = sent(log_exporter)
    attributes = dict(record.attributes)
    stacktrace = attributes["exception.stacktrace"]
    assert attributes["exception.type"] == "ValueError"
    assert attributes["exception.message"] == "cannot read dump.jsonl"
    assert 'File "palmimo_sdk/robot.py"' in stacktrace  # where in the package: kept
    assert 'File "main.py"' in stacktrace  # elsewhere: the file name only
    for leaked in ("/home", "lice", "site-packages"):
        assert leaked not in stacktrace
