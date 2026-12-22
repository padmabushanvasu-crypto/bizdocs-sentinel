#!/usr/bin/env bash
# Go back to the BizDocs Sentinel version that ran before the last sentinel-update.
# Run as root:  sentinel-rollback              (code only; the database stays, older versions can read it)
#               sentinel-rollback --database   (also restore the database copy taken just before that update;
#                                               messages and tickets received since then are lost)
set -euo pipefail
APP_DIR=${SENTINEL_APP_DIR:-/opt/bizdocs-sentinel}
DATA_DIR=${SENTINEL_DATA_DIR:-/var/lib/bizdocs-sentinel}
[[ ${SENTINEL_TEST:-} || $EUID -eq 0 ]] || { echo "Run as root."; exit 1; }
[[ -f $DATA_DIR/backups/previous-version ]] || { echo "No earlier version is recorded. Nothing changed."; exit 1; }
read -r prev backup < "$DATA_DIR/backups/previous-version"
git -C "$APP_DIR" cat-file -e "$prev^{commit}" || { echo "Version $prev is not on this server. Nothing changed."; exit 1; }
if [[ ${1:-} == --database ]]; then
  python3 - "$backup" <<'PY'
import sqlite3, sys
c = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True)
sys.exit(0 if c.execute("PRAGMA integrity_check").fetchone()[0] == "ok" else "The database copy is damaged. Nothing changed.")
PY
fi
systemctl stop bizdocs-sentinel
if [[ ${1:-} == --database ]]; then
  mv "$DATA_DIR/sentinel.db" "$DATA_DIR/backups/before-rollback-$(date +%Y%m%d-%H%M%S).db"
  rm -f "$DATA_DIR/sentinel.db-wal" "$DATA_DIR/sentinel.db-shm"
  cp "$backup" "$DATA_DIR/sentinel.db"
  chown --reference="$DATA_DIR" "$DATA_DIR/sentinel.db"
fi
git -C "$APP_DIR" reset -q --hard "$prev"
ETC=${SENTINEL_ETC_DIR:-/etc/bizdocs-sentinel}
if [[ ! -f $APP_DIR/sentinel/claude_gate.py && -s $ETC/claude.env ]]; then
  # That version runs Claude itself, so it needs the Claude login back in its own settings.
  ( umask 077; { grep -vE '^(CLAUDE_CODE_OAUTH_TOKEN|ANTHROPIC_API_KEY)=' "$ETC/sentinel.env"; cat "$ETC/claude.env"; } > "$ETC/sentinel.env.new" )
  mv "$ETC/sentinel.env.new" "$ETC/sentinel.env"
fi
UNITS=${SENTINEL_UNIT_DIR:-/etc/systemd/system}
[[ -f $APP_DIR/deploy/bizdocs-sentinel.service ]] && install -m 644 "$APP_DIR/deploy/bizdocs-sentinel.service" "$UNITS/bizdocs-sentinel.service"
systemctl daemon-reload
systemctl start bizdocs-sentinel
sleep "${SENTINEL_WAIT:-3}"
systemctl is-active -q bizdocs-sentinel || { journalctl -u bizdocs-sentinel -n 30 --no-pager; exit 1; }
echo "Rolled back to $(git -C "$APP_DIR" rev-parse --short HEAD) and running. sentinel-update installs the latest again."
