#!/usr/bin/env bash
# Safely set a key or setting for BizDocs Sentinel. Run as root:
#   sentinel-secret SARVAM_API_KEY
# Secret values are typed hidden, are never shown or put on a command line,
# and are stored only in /etc/bizdocs-sentinel/sentinel.env (root-only).
set -euo pipefail
ENV_FILE=/etc/bizdocs-sentinel/sentinel.env
SVC=bizdocs-sentinel

SECRETS="SARVAM_API_KEY CLAUDE_CODE_OAUTH_TOKEN ANTHROPIC_API_KEY GITHUB_TOKEN SENTRY_TOKEN"
SETTINGS="SENTINEL_STT_MONTHLY_MINUTES SENTINEL_AI_DAILY_RUNS SENTINEL_STORAGE_CAP_MB SENTINEL_THREAD_WINDOW_SEC SENTINEL_THREAD_QUIET_SEC SENTINEL_INVESTIGATIONS_DAILY SENTINEL_FIXES_DAILY SENTINEL_FIX_TIMEOUT_SEC"

say()  { printf '\033[1;34m%s\033[0m\n' "$*"; }
fail() { printf '\033[1;31mERROR: %s\033[0m\n' "$*" >&2; exit 1; }

[[ $EUID -eq 0 ]] || fail "Run as root."
NAME="${1:-}"
if [[ -z $NAME ]]; then
  echo "Usage: sentinel-secret NAME"
  echo "Keys:     $SECRETS"
  echo "Settings: $SETTINGS"
  exit 1
fi
is_secret=0; allowed=0
for n in $SECRETS; do [[ $n == "$NAME" ]] && is_secret=1 && allowed=1; done
for n in $SETTINGS; do [[ $n == "$NAME" ]] && allowed=1; done
# The Claude login belongs to the isolated Claude user, not to Sentinel.
[[ $NAME == CLAUDE_CODE_OAUTH_TOKEN || $NAME == ANTHROPIC_API_KEY ]] && ENV_FILE=/etc/bizdocs-sentinel/claude.env
[[ $allowed -eq 1 ]] || fail "$NAME is not a Sentinel key or setting."

if [[ $is_secret -eq 1 ]]; then
  echo "Paste the value for $NAME, then press Enter."
  echo "(Nothing will show while you paste. That is normal.)"
  read -rs VALUE </dev/tty
  # Phones often copy a long value with line breaks in it: collect the rest of the paste too.
  while IFS= read -rs -t 1 more </dev/tty; do VALUE+="$more"; done
  echo
else
  read -r -p "New value for $NAME: " VALUE </dev/tty
  [[ $VALUE =~ ^[0-9]+$ ]] || fail "Please enter a whole number."
fi
VALUE="$(printf '%s' "$VALUE" | tr -d '[:space:]')"
[[ -n $VALUE ]] || fail "Nothing was entered; nothing changed."
[[ $VALUE != *\'* && $VALUE != *\"* ]] || fail "The value contains quote characters; please check it."
if [[ $NAME == CLAUDE_CODE_OAUTH_TOKEN && $VALUE != sk-ant-oat* ]]; then
  if [[ $VALUE == *#* ]]; then
    fail "That is the login CODE from the browser, not the token. Paste the code into 'claude setup-token'; it then prints a token starting with sk-ant-oat. Nothing changed."
  fi
  fail "A Claude token starts with sk-ant-oat. Run 'claude setup-token' and copy the token it prints. Nothing changed."
fi

# ---- optional live check ----------------------------------------------------
if [[ $NAME == SARVAM_API_KEY ]]; then
  say "Checking the key with Sarvam (1 second of silence, costs almost nothing)..."
  tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
  ffmpeg -nostdin -v error -f lavfi -i anullsrc=r=16000:cl=mono -t 1 "$tmp/s.wav"
  code=$(printf 'header = "api-subscription-key: %s"\n' "$VALUE" | curl -s -o /dev/null \
         -w '%{http_code}' --max-time 30 -K - -F "file=@$tmp/s.wav" \
         --form-string model=saaras:v4 --form-string mode=codemix \
         https://api.sarvam.ai/speech-to-text || true)
  case $code in
    200) say "✅ Sarvam accepted the key."
         # Sarvam bills this second too, so it goes into the usage meter.
         (cd /opt/bizdocs-sentinel && runuser -u sentinel -- env SENTINEL_DATA_DIR=/var/lib/bizdocs-sentinel \
           python3 -m sentinel.usage_cli key-check) >/dev/null 2>&1 || true ;;
    401|403) fail "Sarvam rejected that key (HTTP $code). Nothing changed." ;;
    *) echo "Could not confirm the key (HTTP ${code:-none}); saving it anyway." ;;
  esac
fi

if [[ $NAME == CLAUDE_CODE_OAUTH_TOKEN ]]; then
  say "Checking the token with Claude (one tiny request)..."
  if ! command -v claude >/dev/null; then
    echo "Claude Code is not installed yet; run sentinel-update first. Saving the token anyway."
  else
    # exported (not passed as an argument) so the token never appears in the process list
    check=$(cd /tmp && export CLAUDE_CODE_OAUTH_TOKEN="$VALUE" HOME=/var/lib/bizdocs-claude DISABLE_AUTOUPDATER=1 \
            && timeout 120 runuser -u sentinel-claude -- claude -p "Reply with the single word OK" \
            --max-turns 1 --disallowedTools "Bash,Edit,Write,WebFetch,WebSearch" 2>&1 | tail -3 || true)
    if grep -qi "ok" <<<"$check" && ! grep -qiE "invalid|login|unauthor|error" <<<"$check"; then
      say "✅ Claude accepted the token."
    else
      echo "Claude said: $check"
      fail "Claude did not accept that token. Nothing changed."
    fi
  fi
fi

# ---- write ------------------------------------------------------------------
umask 077
touch "$ENV_FILE"
grep -v -E "^${NAME}=" "$ENV_FILE" > "$ENV_FILE.new" || true
printf '%s=%s\n' "$NAME" "$VALUE" >> "$ENV_FILE.new"
chmod 600 "$ENV_FILE.new"
mv "$ENV_FILE.new" "$ENV_FILE"
unset VALUE

systemctl restart $SVC
sleep 3
if systemctl is-active -q $SVC; then
  say "✅ $NAME saved and Sentinel restarted."
else
  journalctl -u $SVC -n 20 --no-pager
  fail "Sentinel did not restart (log above)."
fi
