#!/usr/bin/env bash
# Connect the owner's GitHub deploy app, the only identity that can merge an approved fix. Run as root:
#   sentinel-deploy-setup
# It asks for the one-time code from the "Create deploy app" page. GitHub then gives the app's private key to this
# server directly: nobody sees or copies it. Only the Sentinel service receives it (systemd credential); Claude's
# Linux user cannot read it.
set -euo pipefail
ETC=/etc/bizdocs-sentinel
SLUG=padmabushanvasu-crypto/bizdocs-V2
fail() { printf '\033[1;31mERROR: %s\033[0m\n' "$*" >&2; exit 1; }
[[ $EUID -eq 0 ]] || fail "Run as root."
umask 077
if [[ ! -s $ETC/deploy-key.pem || ${1:-} == --new ]]; then
  read -r -p "One-time code from GitHub (or the whole address of that page): " CODE </dev/tty
  CODE=${CODE##*code=}; CODE=${CODE%%&*}; CODE=$(tr -d '[:space:]' <<<"$CODE")
  [[ $CODE =~ ^[A-Za-z0-9_-]{10,100}$ ]] || fail "That is not a code. Nothing changed."
  curl -sS --max-time 30 -X POST -H "Accept: application/vnd.github+json" \
    "https://api.github.com/app-manifests/$CODE/conversions" -o "$ETC/app.json.new"
  python3 - "$ETC" <<'PY' || { rm -f "$ETC/app.json.new"; fail "GitHub did not accept the code (it works once, for one hour). Nothing changed."; }
import json, os, sys
etc = sys.argv[1]
a = json.load(open(f"{etc}/app.json.new"))
if "pem" not in a: sys.exit(1)
want = {"contents": "write", "pull_requests": "write", "statuses": "write", "metadata": "read"}
if a["owner"]["login"] != "padmabushanvasu-crypto" or a["permissions"] != want or a["events"]:
    sys.exit("The app does not have exactly the expected owner and permissions.")
open(f"{etc}/deploy-key.pem", "w").write(a["pem"])
env = [l for l in open(f"{etc}/sentinel.env").read().splitlines() if not l.startswith("SENTINEL_DEPLOY_APP_ID=")]
open(f"{etc}/sentinel.env.new", "w").write("\n".join(env + [f"SENTINEL_DEPLOY_APP_ID={a['id']}"]) + "\n")
os.replace(f"{etc}/sentinel.env.new", f"{etc}/sentinel.env")
open(f"{etc}/deploy-app-name", "w").write(a["slug"])
PY
  rm -f "$ETC/app.json.new"   # held the app's other secrets, which are not needed
fi
install -d -m 755 /etc/systemd/system/bizdocs-sentinel.service.d
printf '[Service]\nLoadCredential=deploy-key:%s/deploy-key.pem\n' "$ETC" > /etc/systemd/system/bizdocs-sentinel.service.d/deploy.conf
chmod 644 /etc/systemd/system/bizdocs-sentinel.service.d/deploy.conf
APP_ID=$(grep -E '^SENTINEL_DEPLOY_APP_ID=' "$ETC/sentinel.env" | cut -d= -f2)
check() {
  cd /opt/bizdocs-sentinel && python3 - "$APP_ID" "$ETC/deploy-key.pem" "$SLUG" <<'PY'
import sys
from types import SimpleNamespace
from sentinel.deployer import GitHub
from sentinel.release_identity import AppToken
app, key, slug = sys.argv[1:]
gh = GitHub(SimpleNamespace(github_token="", github_api="https://api.github.com", github_repo=slug, repo_url=""))
try:
    AppToken(app, key, lambda m, p, b, t: gh.raw(m, gh.root + p, b, t), slug)()
except Exception as e:
    print(e); sys.exit(1)
PY
}
until check; do
  echo; echo "Now install the app. Open this, choose “Only select repositories”, pick bizdocs-V2, tap Install:"
  echo "  https://github.com/apps/$(cat "$ETC/deploy-app-name")/installations/new"
  read -r -p "Press Enter when that is done (Ctrl+C to stop): " _ </dev/tty
done
systemctl daemon-reload
systemctl restart bizdocs-sentinel
sleep 3
systemctl is-active -q bizdocs-sentinel || { journalctl -u bizdocs-sentinel -n 20 --no-pager; fail "Sentinel did not restart."; }
printf '\033[1;32m✅ Deploy app connected. App ID: %s\033[0m\n' "$APP_ID"
