"""The robot's default Collector pipeline with a real Collector binary, and DeviceCollector end to end.

Opt in, with otelcol-k8s or otelcol-contrib on PATH, or OTELCOL_BIN pointing at one:

    OTELCOL_BIN=/path/to/otelcol-contrib uv run --extra sdk pytest -m collector

Uses port 4318 and 13133 on 127.0.0.1, like the robot.
"""

import importlib.util
import os
import shutil
import socket
import subprocess
import time
import urllib.request
from collections.abc import Iterator
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
CONFIG = ROOT / "tests" / "collector" / "config.yaml"
SMOKE = ROOT / "scripts" / "smoke_session.py"
HEALTH_URL = "http://127.0.0.1:13133"

pytestmark = pytest.mark.collector


@pytest.fixture(scope="module")
def otelcol() -> str:
    binary = os.environ.get("OTELCOL_BIN") or shutil.which("otelcol-k8s") or shutil.which("otelcol-contrib")
    if not binary:
        pytest.fail("no Collector found: put otelcol-k8s or otelcol-contrib on PATH or set OTELCOL_BIN (see README)")
    return binary


def _healthy() -> bool:
    try:
        with urllib.request.urlopen(HEALTH_URL, timeout=0.5):
            return True
    except OSError:
        return False


@pytest.fixture
def running_collector(otelcol: str, tmp_path: Path) -> Iterator[Path]:
    with socket.socket() as probe:
        if probe.connect_ex(("127.0.0.1", 4318)) == 0:
            pytest.fail("something is already listening on 127.0.0.1:4318; stop it first")
    out = tmp_path / "telemetry"
    out.mkdir()  # the file exporter needs it; on the robot systemd's LogsDirectory= creates it
    log = (tmp_path / "collector.log").open("w")
    process = subprocess.Popen(
        [otelcol, f"--config={CONFIG}"],
        env={**os.environ, "PALMIMO_TELEMETRY_DIR": str(out)},
        stdout=log,
        stderr=subprocess.STDOUT,
    )
    try:
        deadline = time.monotonic() + 15
        while not _healthy():
            if process.poll() is not None or time.monotonic() > deadline:
                pytest.fail(f"collector did not start:\n{(tmp_path / 'collector.log').read_text()}")
            time.sleep(0.2)
        yield out
    finally:
        process.terminate()
        process.wait(timeout=10)
        log.close()


def test_config_validates(otelcol: str, tmp_path: Path) -> None:
    result = subprocess.run(
        [otelcol, "validate", f"--config={CONFIG}"],
        env={**os.environ, "PALMIMO_TELEMETRY_DIR": str(tmp_path)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_smoke_session_through_the_collector(running_collector: Path) -> None:
    """Takes ~10 s: the smoke session, then the Collector's batch and file write."""
    spec = importlib.util.spec_from_file_location("smoke_session", SMOKE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.main(["--collector", str(running_collector)]) == 0
