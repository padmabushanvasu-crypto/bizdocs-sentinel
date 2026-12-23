#!/usr/bin/env bash
# Pull the latest BizDocs Sentinel, install anything new it needs, restart it.
# Run as root: sentinel-update
set -euo pipefail
APP_DIR=/opt/bizdocs-sentinel
DATA_DIR=/var/lib/bizdocs-sentinel
[[ $EUID -eq 0 ]] || { echo "Run as root."; exit 1; }

if [[ -z ${SENTINEL_UPDATE_STAGE2:-} ]]; then
  before=$(git -C "$APP_DIR" rev-parse --short HEAD)
  git -C "$APP_DIR" fetch -q origin main
  git -C "$APP_DIR" reset -q --hard origin/main
  # Re-run the freshly pulled copy of this script, so updates to the updater apply at once.
  install -m 755 "$APP_DIR/deploy/update.sh" /usr/local/bin/sentinel-update
  SENTINEL_UPDATE_STAGE2=1 SENTINEL_BEFORE=$before exec /usr/local/bin/sentinel-update
fi
before=${SENTINEL_BEFORE:-unknown}
after=$(git -C "$APP_DIR" rev-parse --short HEAD)

# A consistent copy of the database before the new version first opens it (the last 5 are kept).
if [[ -f $DATA_DIR/sentinel.db && $before != "$after" ]]; then
  install -d -m 700 "$DATA_DIR/backups"
  backup="$DATA_DIR/backups/$(date +%Y%m%d-%H%M%S)-$before.db"
  python3 - "$DATA_DIR/sentinel.db" "$backup" <<'PY'
import sqlite3, sys
src, dst = sqlite3.connect(sys.argv[1]), sqlite3.connect(sys.argv[2])
src.backup(dst)
assert dst.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
PY
  chmod 600 "$backup"
  echo "$before $backup" > "$DATA_DIR/backups/previous-version"
  ls -1t "$DATA_DIR"/backups/2*.db | tail -n +6 | xargs -r rm -f
  echo "Database copied to $backup"
fi
install -m 755 "$APP_DIR/deploy/rollback.sh" /usr/local/bin/sentinel-rollback

# System packages the current version needs.
missing=()
while read -r pkg; do
  [[ -z $pkg || $pkg == \#* ]] && continue
  dpkg -s "$pkg" >/dev/null 2>&1 || missing+=("$pkg")
done < "$APP_DIR/deploy/packages.txt"
if (( ${#missing[@]} )); then
  echo "Installing: ${missing[*]}"
  DEBIAN_FRONTEND=noninteractive apt-get update -qq
  DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "${missing[@]}" >/dev/null
fi

bash "$APP_DIR/deploy/system-setup.sh"
install -m 755 "$APP_DIR/deploy/sentinel-secret.sh" /usr/local/bin/sentinel-secret
install -m 755 "$APP_DIR/deploy/selfcheck.sh" /usr/local/bin/sentinel-selfcheck
install -m 755 "$APP_DIR/deploy/deploy-app-setup.sh" /usr/local/bin/sentinel-deploy-setup
install -m 644 "$APP_DIR/deploy/bizdocs-sentinel.service" /etc/systemd/system/bizdocs-sentinel.service
install -m 755 "$APP_DIR/deploy/sentinel-usage.sh" /usr/local/bin/sentinel-usage
install -m 644 "$APP_DIR/deploy/bizdocs-usage-api.service" /etc/systemd/system/bizdocs-usage-api.service
systemctl daemon-reload
# The widget API runs only once a token exists (sentinel-usage token); it is never started otherwise.
if [[ -f /etc/bizdocs-sentinel/usage-api.env ]]; then
  systemctl enable -q bizdocs-usage-api || true   # so it also comes back after a reboot
  systemctl restart bizdocs-usage-api || echo "⚠️  The widget API did not restart: sentinel-usage check"
fi
systemctl restart bizdocs-sentinel
sleep 3
if systemctl is-active -q bizdocs-sentinel; then
  echo "Updated $before -> $after and running. Checking this server (about a minute)..."
  /usr/local/bin/sentinel-selfcheck || true
else
  journalctl -u bizdocs-sentinel -n 30 --no-pager
  echo "Service failed to start. Go back to the previous version with:  sentinel-rollback"
  exit 1
fi
