#!/usr/bin/env bash
set -euo pipefail
ROOT="$HOME/page-to-pilot"
export PATH="$ROOT/tools:$PATH"
export OMP_NUM_THREADS=1
export OPENBLAS_NUM_THREADS=1
mkdir -p "$ROOT/state"
cd "$ROOT"

# Keep a single isolated worker alive outside Dokploy without interrupting other services
exec flock -n "$ROOT/state/worker-shell.lock" \
  nice -n 15 "$ROOT/.venv/bin/python" -m autopipeline.cli --root "$ROOT" worker \
  >> "$ROOT/state/worker.log" 2>&1
