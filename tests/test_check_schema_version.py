from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "check_schema_version.py"


@pytest.mark.parametrize(
    ("tagged", "changed", "version", "schema", "expected"),
    [
        pytest.param(True, True, "0.1.0", "ok", 1, id="changed-tagged-version-fails"),
        pytest.param(True, True, "0.2.0", "ok", 0, id="bumped-version-passes"),
        pytest.param(False, True, "0.1.0", "ok", 0, id="no-tags-passes"),
        pytest.param(True, False, "0.1.0", "ok", 0, id="unchanged-model-passes"),
        pytest.param(True, True, "0.2.0", "missing", 1, id="bumped-version-without-schema-file-fails"),
        pytest.param(True, True, "0.2.0", "other-url", 1, id="bumped-version-with-mismatched-schema-url-fails"),
    ],
)
def test_schema_version_protects_released_model(tmp_path, tagged, changed, version, schema, expected):
    env = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}

    def git(*args):
        subprocess.run(["git", *args], cwd=tmp_path, env=env, check=True, capture_output=True)

    git("init")
    git("config", "user.name", "Schema test")
    git("config", "user.email", "schema@example.invalid")
    model = tmp_path / "model"
    model.mkdir()
    manifest = model / "manifest.yaml"
    manifest.write_text("schema_url: https://palmimo.dev/schemas/observability/0.1.0\n")
    definition = model / "attributes.yaml"
    definition.write_text("attributes: []\n")
    git("add", "model")
    git("commit", "-m", "Initial registry")
    if tagged:
        git("tag", "schema-v0.1.0")
    if changed:
        definition.write_text("attributes: [new_attribute]\n")
    manifest.write_text(f"schema_url: https://palmimo.dev/schemas/observability/{version}\n")
    if schema != "missing":
        (tmp_path / "schemas").mkdir()
        schema_version = version if schema == "ok" else "0.0.1"
        (tmp_path / "schemas" / version).write_text(
            f"schema_url: https://palmimo.dev/schemas/observability/{schema_version}\n"
        )

    result = subprocess.run([sys.executable, str(SCRIPT)], cwd=tmp_path, env=env, capture_output=True, text=True)

    assert result.returncode == expected, result.stdout + result.stderr
