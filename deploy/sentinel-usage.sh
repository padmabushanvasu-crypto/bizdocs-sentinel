#!/usr/bin/env bash
# Sarvam (and later Groq) usage meter for the Biz Usage widget. Run as root:
#   sentinel-usage show                 – current figures
#   sentinel-usage sync sarvam 99.93    – copy "Credits Left" from the Sarvam dashboard
#   sentinel-usage token                – create / replace the widget access token
#   sentinel-usage check [--repair]     – test the widget's whole path; --repair also fixes what it safely can
#   sentinel-usage test                 – one real 5-second Sarvam request (about Rs 0.04), then check it was counted
set -euo pipefail
APP_DIR=/opt/bizdocs-sentinel
DATA_DIR=/var/lib/bizdocs-sentinel
TOKEN_FILE=/etc/bizdocs-sentinel/usage-api.env
[[ $EUID -eq 0 ]] || { echo "Run as root."; exit 1; }

as_sentinel() {  # runs as the service user so database files keep the right owner
  cd "$APP_DIR"
  runuser -u sentinel -- env SENTINEL_DATA_DIR="$DATA_DIR" python3 -m sentinel.usage_cli "$@"
}
api_figures() {  # what the phone would get: seconds and spend, straight from /v1/usage
  sed 's/^USAGE_API_TOKEN=\(.*\)$/header = "Authorization: Bearer \1"/' "$TOKEN_FILE" \
    | curl -fs --max-time 20 -K - http://127.0.0.1:8787/v1/usage \
    | python3 -c 'import json,sys; p=json.load(sys.stdin)["providers"]["sarvam"]; print(p["requests"], p["audio_seconds"], p["metered_spend"], p["credit"]["remaining"])' 2>/dev/null
}

case "${1:-}" in
  check)
    rc=0
    as_sentinel audit || rc=1
    python3 -I "$APP_DIR/deploy/usage-check.py" "${@:2}" || rc=1
    exit $rc
    ;;
  test)
    [[ -f $TOKEN_FILE ]] || { echo "Run 'sentinel-usage token' first."; exit 1; }
    tmp=$(mktemp -d /var/tmp/usage-test.XXXXXX); trap 'rm -rf "$tmp"' EXIT
    chmod 755 "$tmp"
    ffmpeg -nostdin -v error -f lavfi -i anullsrc=r=16000:cl=mono -t 5 "$tmp/test.wav"
    chmod 644 "$tmp/test.wav"
    read -r r0 s0 c0 b0 < <(api_figures) || { echo "❌ /v1/usage does not answer. Run: sentinel-usage check --repair"; exit 1; }
    # systemd hands over the Sarvam key, so it never appears on a command line.
    systemd-run --quiet --wait --pipe --collect -p User=sentinel -p Group=sentinel -p UMask=0027 \
      -p EnvironmentFile=/etc/bizdocs-sentinel/sentinel.env -p WorkingDirectory="$APP_DIR" \
      --setenv=SENTINEL_DATA_DIR="$DATA_DIR" /usr/bin/python3 -m sentinel.usage_cli test "$tmp/test.wav" </dev/null
    read -r r1 s1 c1 b1 < <(api_figures) || { echo "❌ /v1/usage stopped answering."; exit 1; }
    echo "/v1/usage before: $r0 requests, ${s0}s, Rs $c0 metered, Rs $b0 left"
    echo "/v1/usage after:  $r1 requests, ${s1}s, Rs $c1 metered, Rs $b1 left"
    if (( r1 > r0 )); then echo "✅ The widget's figures moved with real Sarvam usage."; else echo "❌ /v1/usage did not change."; exit 1; fi
    ;;
  token)
    umask 077
    TOKEN=$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')
    printf 'USAGE_API_TOKEN=%s\n' "$TOKEN" > "$TOKEN_FILE.new"
    chmod 600 "$TOKEN_FILE.new"; mv "$TOKEN_FILE.new" "$TOKEN_FILE"
    systemctl enable -q bizdocs-usage-api || true
    systemctl restart bizdocs-usage-api || echo "⚠️  The widget API did not start: sentinel-usage check"
    echo "New widget token (shown once; any older token stops working):"
    echo
    echo "  $TOKEN"
    echo
    echo "Run Biz Usage in the Scriptable app, tap 'Change URL / token' and paste it there."
    ;;
  show|sync)
    as_sentinel "$@"
    ;;
  *)
    sed -n '2,7p' "$0"; exit 1 ;;
esac
