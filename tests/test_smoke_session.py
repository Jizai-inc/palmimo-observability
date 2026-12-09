"""The smoke script end to end: configure() and the real file exporters, with every instrumented piece."""

import importlib.util
import json
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "smoke_session.py"


def _load_script():
    spec = importlib.util.spec_from_file_location("smoke_session", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_smoke_session_writes_and_passes_its_checks(tmp_path: Path) -> None:
    """Takes ~6 s: connect() and disconnect() run the SDK's real wake and rest glides."""
    assert _load_script().main(["--output-dir", str(tmp_path)]) == 0
    for name in ("traces.jsonl", "logs.jsonl"):
        lines = (tmp_path / name).read_text(encoding="utf-8").splitlines()
        assert lines, f"{name} is empty"
        for line in lines:
            json.loads(line)  # every line is one complete OTLP JSON object
