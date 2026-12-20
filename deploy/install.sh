#!/usr/bin/env bash
# BizDocs Sentinel installer for a fresh Ubuntu 24.04 server.
# Usage (as root):
#   curl -fsSL https://raw.githubusercontent.com/padmabushanvasu-crypto/bizdocs-sentinel/main/deploy/install.sh -o install.sh && bash install.sh
# Re-running is safe. Add --reset-token to replace the bot token.
set -euo pipefail

REPO_URL="${SENTINEL_REPO_URL:-https://github.com/padmabushanvasu-crypto/bizdocs-sentinel.git}"
APP_DIR=/opt/bizdocs-sentinel
DATA_DIR=/var/lib/bizdocs-sentinel
ETC_DIR=/etc/bizdocs-sentinel
ENV_FILE=$ETC_DIR/sentinel.env
SVC=bizdocs-sentinel
RESET_TOKEN=0
[[ "${1:-}" == "--reset-token" ]] && RESET_TOKEN=1

say()  { printf '\n\033[1;34m==> %s\033[0m\n' "$*"; }
fail() { printf '\n\033[1;31mERROR: %s\033[0m\n' "$*" >&2; exit 1; }

[[ $EUID -eq 0 ]] || fail "Run this as root (on Hetzner you are root by default)."
command -v apt-get >/dev/null || fail "This installer expects Ubuntu or Debian."

say "Installing system packages"
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq git python3 sqlite3 ca-certificates curl ffmpeg gnupg ufw unattended-upgrades nodejs npm >/dev/null

say "Turning on automatic security updates and the firewall"
dpkg-reconfigure -f noninteractive unattended-upgrades >/dev/null 2>&1 || true
ufw allow OpenSSH >/dev/null
ufw --force enable >/dev/null

say "Creating service user and folders"
id sentinel >/dev/null 2>&1 || useradd --system --home "$DATA_DIR" --shell /usr/sbin/nologin sentinel
install -d -o sentinel -g sentinel -m 750 "$DATA_DIR"
install -d -o root -g root -m 700 "$ETC_DIR"

say "Fetching BizDocs Sentinel"
if [[ -d $APP_DIR/.git ]]; then
  git -C "$APP_DIR" fetch -q origin main && git -C "$APP_DIR" reset -q --hard origin/main
else
  git clone -q "$REPO_URL" "$APP_DIR"
fi
chmod -R go-w "$APP_DIR"

# ---- secrets ---------------------------------------------------------------
existing_token=""
[[ -f $ENV_FILE ]] && existing_token=$(grep -E '^TELEGRAM_BOT_TOKEN=' "$ENV_FILE" | cut -d= -f2- || true)

if [[ -z $existing_token || $RESET_TOKEN -eq 1 ]]; then
  say "Telegram bot token"
  echo "Paste the token BotFather gave you, then press Enter."
  echo "(Nothing will show while you paste. That is normal.)"
  read -rs TOKEN </dev/tty; echo
  TOKEN="$(echo -n "$TOKEN" | tr -d '[:space:]')"
  [[ $TOKEN =~ ^[0-9]+:[A-Za-z0-9_-]{30,}$ ]] || fail "That does not look like a bot token. Re-run the installer."
else
  TOKEN=$existing_token
  say "Keeping the existing bot token (use --reset-token to change it)"
fi

say "Checking the token with Telegram"
# The token is passed on stdin, never on the command line, so it cannot show up in process lists.
ME=$(printf 'url = "https://api.telegram.org/bot%s/getMe"\n' "$TOKEN" | curl -s --max-time 20 -K - || true)
echo "$ME" | grep -q '"ok":true' || fail "Telegram rejected the token (or the server has no internet)."
BOT_NAME=$(echo "$ME" | python3 -c 'import json,sys; print(json.load(sys.stdin)["result"]["username"])')

# A fresh one-time code each run; it only works until an administrator has claimed the bot.
CLAIM_CODE=$(python3 -c 'import secrets; print(f"{secrets.randbelow(10**8):08d}")')

umask 077
{
  echo "TELEGRAM_BOT_TOKEN=$TOKEN"
  echo "SENTINEL_CLAIM_CODE=$CLAIM_CODE"
  echo "SENTINEL_DATA_DIR=$DATA_DIR"
  # keep every other key already saved (Sarvam, Claude, settings...)
  if [[ -f $ENV_FILE ]]; then
    grep -v -E '^(TELEGRAM_BOT_TOKEN|SENTINEL_CLAIM_CODE|SENTINEL_DATA_DIR)=' "$ENV_FILE" || true
  fi
} >"$ENV_FILE.new"
chmod 600 "$ENV_FILE.new"
mv "$ENV_FILE.new" "$ENV_FILE"
unset TOKEN existing_token

say "Swap file and Claude Code"
bash "$APP_DIR/deploy/system-setup.sh"

say "Installing the background service"
install -m 644 "$APP_DIR/deploy/bizdocs-sentinel.service" /etc/systemd/system/$SVC.service
install -m 755 "$APP_DIR/deploy/update.sh" /usr/local/bin/sentinel-update
install -m 755 "$APP_DIR/deploy/sentinel-secret.sh" /usr/local/bin/sentinel-secret
systemctl daemon-reload
systemctl enable -q $SVC
systemctl restart $SVC
sleep 4
systemctl is-active -q $SVC || { journalctl -u $SVC -n 30 --no-pager; fail "The service did not start (log above)."; }

cat <<EOF

$(printf '\033[1;32m')✅ BizDocs Sentinel is running and will start automatically after reboots.$(printf '\033[0m')

Next, on your phone (skip if you already claimed the bot - the code then does nothing):
  1. In Telegram, open a private chat with @$BOT_NAME
  2. Send exactly:   /claim $CLAIM_CODE
  3. Then open the BizDocs support group and send:   /bind

Useful commands on this server:
  systemctl status $SVC         – is it running?
  journalctl -u $SVC -f         – live log
  sentinel-update               – install the latest version
  sentinel-secret NAME          – safely set a key, e.g. sentinel-secret SARVAM_API_KEY
EOF
