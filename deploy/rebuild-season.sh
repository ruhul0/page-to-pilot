#!/bin/bash
# Re-adapt every story of a book with the current DIRECTION.md / ADAPT_PROMPT.md and
# release each one to the producer (cron renders + sends to Telegram one at a time).
# Usage: deploy/rebuild-season.sh [book_dir] [first] [last] [minutes]
set -u
cd "$HOME/page-to-pilot"
export PYTHONPATH="$PWD"
BOOK=${1:-books/taranath}
FIRST=${2:-1}
LAST=${3:-10}
MIN=${4:-5}
LOG=state/rebuild.log
notify() { .venv/bin/python scripts/tg_send.py text "$1" >/dev/null 2>&1 || true; }

for n in $(seq "$FIRST" "$LAST"); do
  nn=$(printf "%02d" "$n")
  ep="production/story-$nn"
  src="$BOOK/story_$nn.txt"
  [ -f "$src" ] || { echo "missing $src" >>"$LOG"; continue; }
  mkdir -p "$ep"
  prev="$ep/story.v1.json"; [ -f "$prev" ] || prev="$ep/story.json"
  echo "=== $(date -u +%FT%TZ) adapting story $nn" >>"$LOG"
  if nice -n 15 .venv/bin/python -m autopipeline.adapt --source "$src" --episode "$ep" \
       --story-number "$n" --minutes "$MIN" --previous "$prev" >>"$LOG" 2>&1; then
    rm -f "$ep/state.json" "$ep/timeline.json"
    echo "released $ep to producer" >>"$LOG"
  else
    notify "Page to Pilot: rewriting story $nn failed. See ~/page-to-pilot/state/rebuild.log"
  fi
done
notify "Page to Pilot: all stories rewritten with the new instructions. Episodes will arrive here one by one as they finish rendering."
