#!/usr/bin/env bash
# Standalone dashboard container; routed by existing Traefik. No tunnel or Dokploy app.
set -euo pipefail
ROOT="$HOME/page-to-pilot"
cd "$ROOT"
mkdir -p state/studio/jobs state/studio/uploads
"$ROOT/.venv/bin/python" -c 'from autopipeline.studio_store import Store; from pathlib import Path; Store.prepare_key(Path.cwd())'
# A host worker owns pipeline changes; the web container only submits validated commands.
setsid nohup nice -n 15 "$ROOT/.venv/bin/python" -m autopipeline.studio_control --root "$ROOT" \
  >> "$ROOT/state/studio-worker.log" 2>&1 < /dev/null &
# Builds (render + Claude video audit) run in their own worker; it exits at once if already running.
setsid nohup nice -n 15 "$ROOT/.venv/bin/python" -m autopipeline.studio_control --root "$ROOT" --role build \
  >> "$ROOT/state/studio-build.log" 2>&1 < /dev/null &
[ "$(sudo -n docker info --format '{{.Swarm.LocalNodeState}}')" = active ] || exit 1
sudo -n docker compose -p btp-studio -f deploy/studio.compose.yml up -d >> state/studio.log 2>&1
printf '%s\n' "${STUDIO_PUBLIC_URL:-https://studio.example.com}" > state/studio_url.txt
