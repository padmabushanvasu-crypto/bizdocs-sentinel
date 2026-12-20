#!/usr/bin/env bash
# Pull the latest BizDocs Sentinel, install anything new it needs, restart it.
# Run as root: sentinel-update
set -euo pipefail
APP_DIR=/opt/bizdocs-sentinel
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
install -m 644 "$APP_DIR/deploy/bizdocs-sentinel.service" /etc/systemd/system/bizdocs-sentinel.service
install -m 755 "$APP_DIR/deploy/sentinel-usage.sh" /usr/local/bin/sentinel-usage
install -m 644 "$APP_DIR/deploy/bizdocs-usage-api.service" /etc/systemd/system/bizdocs-usage-api.service
systemctl daemon-reload
# The widget API runs only once a token exists (sentinel-usage token); it is never started otherwise.
if [[ -f /etc/bizdocs-sentinel/usage-api.env ]]; then systemctl restart bizdocs-usage-api || true; fi
systemctl restart bizdocs-sentinel
sleep 3
if systemctl is-active -q bizdocs-sentinel; then
  echo "Updated $before -> $after and running."
else
  journalctl -u bizdocs-sentinel -n 30 --no-pager
  echo "Service failed to start. Roll back with:"
  echo "  git -C $APP_DIR reset --hard $before && systemctl restart bizdocs-sentinel"
  exit 1
fi
