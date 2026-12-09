#!/usr/bin/env bash
# Install margin-alert on the server (run as root from the repo root).
# Adds only new files: /opt/margin-alert/, /etc/margin-alert/, and the
# margin-alert.service + margin-alert.timer units. Touches nothing of edgar-alert.
set -euo pipefail
REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
[[ $EUID -eq 0 ]] || { echo "Run as root: sudo $0" >&2; exit 1; }
[[ -r /etc/edgar-alert/edgar-alert.env ]] || {
  echo "/etc/edgar-alert/edgar-alert.env not found; the RoboStrategy bot config is expected there." >&2; exit 1; }

install -d -m 755 /opt/margin-alert
install -m 755 "$REPO_DIR/margin_watch.py" /opt/margin-alert/margin_watch.py
install -d -m 700 /etc/margin-alert
[[ -f /etc/margin-alert/margin-alert.env ]] || \
  install -m 600 "$REPO_DIR/systemd/margin-alert.env.example" /etc/margin-alert/margin-alert.env
install -m 644 "$REPO_DIR/systemd/margin-alert.service" /etc/systemd/system/
install -m 644 "$REPO_DIR/systemd/margin-alert.timer" /etc/systemd/system/
systemctl daemon-reload
echo "Installed. Next: see README 'Install on the server' steps 3-5."
