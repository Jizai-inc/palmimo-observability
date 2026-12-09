#!/usr/bin/env bash
# Regenerate everything derived from model/: the name constants, the README tables and model/TYPES.md.
# Run from anywhere; WEAVER names the weaver binary (default: weaver on PATH).
set -euo pipefail

cd "$(dirname "$0")/.."
weaver="${WEAVER:-weaver}"

scripts/get_weaver.sh --check "$weaver"

"$weaver" registry check -r model --v2 --quiet
"$weaver" registry generate -r model --v2 --quiet -t templates python src/palmimo_observability
"$weaver" registry generate -r model --v2 --quiet -t templates types model
"$weaver" registry update-markdown -r model --v2 --quiet -t templates --target readme .

uv run ruff format src/palmimo_observability/_semconv.py
