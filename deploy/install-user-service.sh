#!/bin/sh
set -eu
project="$HOME/page-to-pilot"
test -f "$project/.secrets/config.json" || { echo 'Run configure first.'; exit 1; }
test -x "$project/.venv/bin/python" || { echo 'Create the project virtualenv first.'; exit 1; }
mkdir -p "$HOME/.config/systemd/user"
destination="$HOME/.config/systemd/user/page-to-pilot.service"
test ! -e "$destination" || { echo 'Service already exists; inspect it before replacing.'; exit 1; }
cp "$project/deploy/page-to-pilot.service" "$destination"
systemctl --user daemon-reload
systemctl --user enable --now page-to-pilot.service
systemctl --user status page-to-pilot.service --no-pager