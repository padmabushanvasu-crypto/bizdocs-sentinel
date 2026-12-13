#!/usr/bin/env bash
# Pull the latest BizDocs Sentinel and restart it. Run as root: sentinel-update
set -euo pipefail
APP_DIR=/opt/bizdocs-sentinel
[[ $EUID -eq 0 ]] || { echo "Run as root."; exit 1; }
before=$(git -C "$APP_DIR" rev-parse --short HEAD)
git -C "$APP_DIR" fetch -q origin main
git -C "$APP_DIR" reset -q --hard origin/main
after=$(git -C "$APP_DIR" rev-parse --short HEAD)
install -m 644 "$APP_DIR/deploy/bizdocs-sentinel.service" /etc/systemd/system/bizdocs-sentinel.service
systemctl daemon-reload
systemctl restart bizdocs-sentinel
sleep 3
systemctl is-active -q bizdocs-sentinel && echo "Updated $before -> $after and running." \
  || { journalctl -u bizdocs-sentinel -n 30 --no-pager; echo "Service failed to start; roll back with: git -C $APP_DIR reset --hard $before && systemctl restart bizdocs-sentinel"; exit 1; }
