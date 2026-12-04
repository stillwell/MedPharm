#!/usr/bin/env bash
# Retake the README screenshots. Starts a 1920x1080 Xvfb display when there
# is no X display. Arguments go to capture.py (e.g. --only desktop).
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
PY="${PYTHON:-python3}"
if [[ -z "${DISPLAY:-}" ]]; then
  exec xvfb-run --auto-servernum --server-args="-screen 0 1920x1080x24" \
    "$PY" "$ROOT/tools/screenshots/capture.py" "$@"
fi
exec "$PY" "$ROOT/tools/screenshots/capture.py" "$@"
