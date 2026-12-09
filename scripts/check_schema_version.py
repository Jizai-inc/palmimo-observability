"""Check the schema version in model/manifest.yaml: its schemas/<version> file exists and agrees with the manifest,
and model/ is unchanged since the version's schema-v<version> tag, if there is one. Fetch tags before running."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import yaml


def main() -> int:
    try:
        schema_url = yaml.safe_load(Path("model/manifest.yaml").read_text(encoding="utf-8"))["schema_url"]
        version = schema_url.rsplit("/", 1)[-1]
        schema_file = Path("schemas") / version
        if not schema_file.is_file():
            print(
                f"ERROR: {schema_file} is missing; add it for the version named in model/manifest.yaml", file=sys.stderr
            )
            return 1
        if yaml.safe_load(schema_file.read_text(encoding="utf-8"))["schema_url"] != schema_url:
            print(f"ERROR: schema_url in {schema_file} differs from model/manifest.yaml", file=sys.stderr)
            return 1
        tag = f"schema-v{version}"
        if not subprocess.check_output(["git", "tag", "--list", tag], text=True).strip():
            return 0
        diff = subprocess.run(["git", "diff", "--quiet", tag, "--", "model"], check=False)
        if diff.returncode not in (0, 1):
            raise RuntimeError(f"git diff exited {diff.returncode}")
        if diff.returncode:
            print(f"ERROR: model/ differs from {tag}; bump schema_url in model/manifest.yaml", file=sys.stderr)
            return 1
    except (
        OSError,
        KeyError,
        TypeError,
        AttributeError,
        yaml.YAMLError,
        subprocess.CalledProcessError,
        RuntimeError,
    ) as error:
        print(f"ERROR: cannot check schema version: {str(error).replace(chr(10), ' ')}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
