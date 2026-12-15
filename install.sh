#!/usr/bin/env bash
# Installs doctor's systemd user services for this checkout.
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
UNIT_DIR="$HOME/.config/systemd/user"
mkdir -p "$UNIT_DIR"

for unit in doctor-watch.service doctor-nightly.service doctor-nightly.timer doctor-weekly.service doctor-weekly.timer; do
    sed "s|@APP_DIR@|$APP_DIR|g" "$APP_DIR/deploy/$unit" > "$UNIT_DIR/$unit"
done

systemctl --user daemon-reload
systemctl --user enable --now doctor-watch.service doctor-nightly.timer doctor-weekly.timer
systemctl --user list-timers --no-pager | grep doctor
