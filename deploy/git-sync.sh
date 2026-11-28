#!/usr/bin/env bash
# Commit any code/prompt changes (owner edits, rule updates/engine fixes) and push them to GitHub.
# Secrets, media, models and state are excluded by .gitignore.
set -u
cd "$HOME/page-to-pilot" || exit 0
exec 9>"$HOME/page-to-pilot/state/git-sync.lock"; flock -n 9 || exit 0
git add -A
git diff --cached --quiet || git commit -qm "auto-sync: $(date -u +%Y-%m-%dT%H:%MZ) code/prompt changes"
git push -q origin main 2>>"$HOME/page-to-pilot/state/git-sync.log" || true