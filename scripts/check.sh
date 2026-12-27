#!/bin/sh
# Portable checks only. Real simulator acceptance is a separate, explicit step.
set -eu
cd "$(dirname "$0")/.."
uv sync --locked --group dev
.venv/bin/ruff check src tests scripts
.venv/bin/python -m pytest -q -rs
uv build --wheel --out-dir dist
