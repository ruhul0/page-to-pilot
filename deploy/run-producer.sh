#!/usr/bin/env bash
set -euo pipefail
ROOT="$HOME/page-to-pilot"
export PATH="$ROOT/tools:$PATH"
export OMP_NUM_THREADS=4
export TORCH_NUM_THREADS=4
mkdir -p "$ROOT/state"
cd "$ROOT"

# Produce at most one episode per invocation, respecting RAM floor and pending-review cap
exec flock -n "$ROOT/state/producer-shell.lock" \
  nice -n 15 "$ROOT/.venv/bin/python" -m autopipeline.producer --root "$ROOT" "$@" \
  >> "$ROOT/state/producer.log" 2>&1
