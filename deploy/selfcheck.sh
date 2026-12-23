#!/usr/bin/env bash
# Checks this server for real: isolation, Claude, session resume, database, GitHub. Changes nothing.
# Runs at the end of every sentinel-update; by hand:  sentinel-selfcheck
set -uo pipefail
ETC=/etc/bizdocs-sentinel; DATA=/var/lib/bizdocs-sentinel; WORK=/var/lib/bizdocs-work; APP=/opt/bizdocs-sentinel
[[ $EUID -eq 0 ]] || { echo "Run as root."; exit 1; }
bad=0
say() { if [[ $1 == 0 ]]; then echo "✅ $2"; else echo "❌ $2"; bad=1; fi; }
no() { ! runuser -u sentinel-claude -- "$@" >/dev/null 2>&1; }

systemctl is-active -q bizdocs-sentinel; say $? "Sentinel is running ($(git -C $APP rev-parse --short HEAD))"
no cat $ETC/sentinel.env; say $? "Claude cannot read Sentinel's keys"
no cat $DATA/sentinel.db; say $? "Claude cannot read the database or approvals"
no cat $ETC/deploy-key.pem; say $? "Claude cannot read the deployment key"
! grep -qE '^(CLAUDE_CODE_OAUTH_TOKEN|ANTHROPIC_API_KEY)=' $ETC/sentinel.env; say $? "The Claude login is kept apart from Sentinel"
[[ $(sqlite3 "file:$DATA/sentinel.db?mode=ro" "PRAGMA integrity_check" 2>/dev/null) == ok ]]; say $? "Database is healthy"
[[ -s $DATA/backups/previous-version ]]; say $? "A database copy and a version to go back to exist"

out=$(cd / && runuser -u sentinel -- env SENTINEL_CLAUDE_ISOLATED=1 PYTHONPATH=$APP WORK=$WORK python3 - 2>&1 <<'PY'
import os, shutil, tempfile, uuid
from pathlib import Path
from sentinel.claude_runner import ClaudeError, ClaudeRunner
os.umask(0o027)
d = Path(tempfile.mkdtemp(dir=os.environ["WORK"])); d.chmod(0o2750)
r = ClaudeRunner("/usr/local/bin/sentinel-claude", "haiku", timeout=120)
s = {"type": "object", "properties": {"word": {"type": "string"}}, "required": ["word"], "additionalProperties": False}
sid, word = str(uuid.uuid4()), "mango" + uuid.uuid4().hex[:4]
try:
    r.run(f"Remember the word {word}. Answer with it.", "", "Answer with the JSON only.", s, d, session=sid)
    back = r.run("Which word did I ask you to remember?", "", "Answer with the JSON only.", s, d, session=sid, resume=True)
    print("RESUMED" if word in back["output"]["word"] else "FORGOT")
except ClaudeError as e:
    print("ERROR", e)
finally:
    shutil.rmtree(d, ignore_errors=True)
PY
)
[[ $out == RESUMED ]]; say $? "Claude answers from its own user and continues a saved session${out:+ ($out)}"

# The step that hands a working copy to Claude, under the same limits as the service (RestrictSUIDSGID refuses chmod there).
out=$(systemd-run --quiet --wait --pipe --collect -p User=sentinel -p Group=sentinel -p SupplementaryGroups=sentinel-work \
  -p UMask=0027 -p NoNewPrivileges=true -p RestrictSUIDSGID=true --setenv=PYTHONPATH=$APP --setenv=WORK=$WORK \
  /usr/bin/python3 -c '
import os, shutil, subprocess, sys
from pathlib import Path
from sentinel.fixer import SHARE_SCRIPT
top = Path(os.environ["WORK"]) / "selfcheck-share"
shutil.rmtree(top, ignore_errors=True)
(top / "tree/src").mkdir(parents=True); (top / "tree/src/a").write_text("x")
try:
    subprocess.run([sys.executable, "-I", "-c", SHARE_SCRIPT, str(top / "tree")], check=True, umask=0o007)
    ok = all((top / p).stat().st_mode & 0o060 == 0o060 for p in ("tree", "tree/src", "tree/src/a"))
    print("SHARED" if ok and (top / "tree/src").stat().st_mode & 0o2000 else "NOT SHARED")
finally:
    shutil.rmtree(top, ignore_errors=True)
' 2>&1 </dev/null | tail -1)
[[ $out == SHARED ]]; say $? "A fix's working copy can be handed to Claude${out:+ ($out)}"

( set -a; . $ETC/sentinel.env; set +a
  code=$(printf 'header = "Authorization: Bearer %s"\n' "${GITHUB_TOKEN:-none}" | curl -s -o /dev/null -w '%{http_code}' --max-time 20 -K - https://api.github.com/repos/padmabushanvasu-crypto/bizdocs-V2)
  [[ $code == 200 ]] ); say $? "GitHub accepts the branch account"
if [[ -f $ETC/deploy-key.pem ]]; then echo "ℹ️  Deploy app: connected"; else echo "ℹ️  Deploy app: not connected yet (sentinel-deploy-setup)"; fi
if [[ -f $ETC/usage-api.env ]]; then
  # The widget only: a problem here never means Sentinel itself is broken.
  if out=$(/usr/local/bin/sentinel-usage check 2>&1); then echo "ℹ️  iPhone usage widget: working"
  else echo "ℹ️  iPhone usage widget needs attention (Sentinel is not affected). Run: sentinel-usage check --repair"; grep '❌' <<<"$out" | sed 's/^/     /'; fi
fi
[[ $bad == 0 ]] && echo "All checks passed." || echo "Something needs attention. Send me this screen. To go back: sentinel-rollback"
exit $bad
