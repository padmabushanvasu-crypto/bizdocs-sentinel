#!/usr/bin/env bash
# One-time / idempotent system setup shared by install.sh and sentinel-update.
#  - swap file when the server has under 4 GB RAM (Claude Code wants 4 GB)
#  - Claude Code from Anthropic's signed apt repository (stable channel),
#    with the signing key's fingerprint checked before it is trusted
set -euo pipefail
CLAUDE_KEY_FPR=31DDDE24DDFAB679F42D7BD2BAA929FF1A7ECACE

# ---- swap -------------------------------------------------------------------
mem_kb=$(awk '/MemTotal/{print $2}' /proc/meminfo)
if (( mem_kb < 3800000 )) && [[ -z $(swapon --show --noheadings) ]]; then
  echo "Adding a 2 GB swap file (server has $((mem_kb / 1024)) MB RAM)"
  fallocate -l 2G /swapfile
  chmod 600 /swapfile
  mkswap /swapfile >/dev/null
  swapon /swapfile
  grep -q '^/swapfile ' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi

# ---- separate Linux user for Claude ---------------------------------------------
ETC=${SENTINEL_ETC_DIR:-/etc/bizdocs-sentinel}
getent group sentinel-work >/dev/null || groupadd --system sentinel-work
id sentinel-claude >/dev/null 2>&1 || \
  useradd --system --home /var/lib/bizdocs-claude --shell /usr/sbin/nologin sentinel-claude
usermod -aG sentinel-work sentinel
usermod -aG sentinel-work sentinel-claude
install -d -o sentinel-claude -g sentinel-claude -m 700 /var/lib/bizdocs-claude
install -d -o sentinel -g sentinel-work -m 2750 /var/lib/bizdocs-work
# The Claude login moves out of Sentinel's own settings.
( umask 077
  touch "$ETC/claude.env"
  if grep -qE '^(CLAUDE_CODE_OAUTH_TOKEN|ANTHROPIC_API_KEY)=' "$ETC/sentinel.env" 2>/dev/null; then
    grep -E '^(CLAUDE_CODE_OAUTH_TOKEN|ANTHROPIC_API_KEY)=' "$ETC/sentinel.env" > "$ETC/claude.env.new"
    mv "$ETC/claude.env.new" "$ETC/claude.env"
    grep -vE '^(CLAUDE_CODE_OAUTH_TOKEN|ANTHROPIC_API_KEY)=' "$ETC/sentinel.env" > "$ETC/sentinel.env.new" || true
    mv "$ETC/sentinel.env.new" "$ETC/sentinel.env"
  fi )
HERE=$(cd "$(dirname "$0")" && pwd)
printf '#!/bin/sh\nexec /usr/bin/python3 -I %s/sentinel/claude_client.py "$@"\n' "$(dirname "$HERE")" > /usr/local/bin/sentinel-claude
chmod 755 /usr/local/bin/sentinel-claude
if [[ -z ${SENTINEL_TEST:-} ]]; then
  install -m 644 "$HERE/bizdocs-claude.socket" "$HERE/bizdocs-claude@.service" /etc/systemd/system/
  systemctl daemon-reload
  systemctl enable -q --now bizdocs-claude.socket
fi
[[ ${SENTINEL_TEST:-} == users ]] && exit 0

# ---- Claude Code --------------------------------------------------------------
if ! command -v claude >/dev/null 2>&1; then
  echo "Installing Claude Code (Anthropic's signed package, stable channel)"
  install -d -m 0755 /etc/apt/keyrings
  curl -fsSL https://downloads.claude.ai/keys/claude-code.asc -o /etc/apt/keyrings/claude-code.asc.new
  fpr=$(gpg --show-keys --with-colons /etc/apt/keyrings/claude-code.asc.new 2>/dev/null | awk -F: '/^fpr/{print $10; exit}')
  if [[ $fpr != "$CLAUDE_KEY_FPR" ]]; then
    rm -f /etc/apt/keyrings/claude-code.asc.new
    echo "ERROR: Claude Code signing key did not match the published fingerprint; not installing." >&2
    exit 1
  fi
  mv /etc/apt/keyrings/claude-code.asc.new /etc/apt/keyrings/claude-code.asc
  echo "deb [signed-by=/etc/apt/keyrings/claude-code.asc] https://downloads.claude.ai/claude-code/apt/stable stable main" \
    > /etc/apt/sources.list.d/claude-code.list
  DEBIAN_FRONTEND=noninteractive apt-get update -qq
  DEBIAN_FRONTEND=noninteractive apt-get install -y -qq claude-code >/dev/null
else
  DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --only-upgrade claude-code >/dev/null 2>&1 || true
fi
echo "Claude Code: $(claude --version 2>/dev/null || echo 'not available')"
