#!/usr/bin/env bash
# Sarvam (and later Groq) usage meter for the Biz Usage widget. Run as root:
#   sentinel-usage show                 – current figures
#   sentinel-usage sync sarvam 99.93    – copy "Credits Left" from the Sarvam dashboard
#   sentinel-usage token                – create / replace the widget access token
set -euo pipefail
APP_DIR=/opt/bizdocs-sentinel
DATA_DIR=/var/lib/bizdocs-sentinel
TOKEN_FILE=/etc/bizdocs-sentinel/usage-api.env
[[ $EUID -eq 0 ]] || { echo "Run as root."; exit 1; }

case "${1:-}" in
  token)
    umask 077
    TOKEN=$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')
    printf 'USAGE_API_TOKEN=%s\n' "$TOKEN" > "$TOKEN_FILE.new"
    chmod 600 "$TOKEN_FILE.new"; mv "$TOKEN_FILE.new" "$TOKEN_FILE"
    systemctl enable -q bizdocs-usage-api 2>/dev/null || true
    systemctl restart bizdocs-usage-api 2>/dev/null || true
    echo "New widget token (shown once; any older token stops working):"
    echo
    echo "  $TOKEN"
    echo
    echo "Paste it into the TOKEN line of the Biz Usage script in Scriptable."
    ;;
  show|sync)
    # Runs as the service user so database files keep the right owner.
    cd "$APP_DIR"
    exec runuser -u sentinel -- env SENTINEL_DATA_DIR="$DATA_DIR" python3 -m sentinel.usage_cli "$@"
    ;;
  *)
    sed -n '2,5p' "$0"; exit 1 ;;
esac
