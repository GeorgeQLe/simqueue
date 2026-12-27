#!/bin/sh
# Portable checks only. Real simulator acceptance is a separate, explicit step.
set -eu
cd "$(dirname "$0")/.."
# Do not let uv fall back to a cache in the user's home directory.
case "${TMPDIR:-}" in
  /*) ;;
  *) echo "Set TMPDIR to an absolute scratch directory on the developer volume" >&2; exit 1 ;;
esac
TMPDIR="$(cd -P "$TMPDIR" && pwd -P)"
export TMPDIR
export UV_CACHE_DIR="$TMPDIR/simqueue-uv-cache"
if [ ! -w "$TMPDIR" ] || [ -L "$UV_CACHE_DIR" ]; then
  echo "Use writable scratch storage with a non-symlink uv cache" >&2
  exit 1
fi
if [ "$(uname -s)" = Darwin ]; then
  PYTHONPATH=src python3 -B -S - <<'PY'
import os
from pathlib import Path

from simqueue.storage import verify_external

scratch = Path(os.environ["TMPDIR"])
volume = next(path for path in (scratch, *scratch.parents) if os.path.ismount(path))
verify_external(volume)
if Path.cwd().stat().st_dev != scratch.stat().st_dev:
    raise SystemExit("Keep the checkout on the same external volume as TMPDIR")
PY
fi
uv sync --locked --group dev
.venv/bin/ruff check src tests scripts
.venv/bin/python -m pytest -q -rs
uv build --wheel --out-dir dist
