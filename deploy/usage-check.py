"""Check the Biz Usage widget's whole path on this server: service, token, Tailscale, HTTPS address, phone.

Run as root through:  sentinel-usage check            (changes nothing)
                      sentinel-usage check --repair   (also starts the widget API and puts its Tailscale address back)
Never touches the bot, the token or the firewall. Prints no secrets.
"""
import json
import os
import shutil
import subprocess
import sys
import time

TOKEN_FILE = os.environ.get("USAGE_TOKEN_FILE", "/etc/bizdocs-sentinel/usage-api.env")
CADDYFILE = os.environ.get("USAGE_CADDYFILE", "/etc/caddy/Caddyfile")
SVC = "bizdocs-usage-api"
bad = False


def say(ok, text):
    global bad
    bad = bad or ok is False
    print({True: "✅", False: "❌", None: "ℹ️ "}[ok], text)


def run(*cmd, stdin=None, timeout=40):
    try:
        r = subprocess.run(cmd, input=stdin, capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout.strip(), r.stderr.strip()
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, "", type(e).__name__


def fetch(url, token, resolve=None):
    """(HTTP status, body). The token goes in on stdin, never on the command line."""
    cmd = ["curl", "-sS", "--max-time", "20", "-w", "\n%{http_code}", "-K", "-"]
    if resolve:
        cmd += ["--resolve", resolve]
    code, out, err = run(*cmd, url, stdin=f'header = "Authorization: Bearer {token}"\n')
    body, _, status = out.rpartition("\n")
    return (int(status) if status.isdigit() else 0), body, err


def data_ok(body):
    try:
        return "sarvam" in json.loads(body)["providers"]
    except (ValueError, KeyError, TypeError):
        return False


def handlers(serve):
    """(host:port, mount) of every Tailscale address that leads to the widget API."""
    found = []
    for conf in [serve, *(serve.get("Foreground") or {}).values()]:
        for host, web in (conf.get("Web") or {}).items():
            for mount, h in (web.get("Handlers") or {}).items():
                if str(h.get("Proxy", "")).rstrip("/").endswith((":8787", ":8787/v1/usage")):
                    found.append((host, mount, h["Proxy"]))
    return found


def tailscale(token, repair):
    code, out, err = run("tailscale", "status", "--json")
    if code != 0 and repair:
        run("systemctl", "enable", "--now", "tailscaled")
        time.sleep(3)
        code, out, err = run("tailscale", "status", "--json")
    try:
        st = json.loads(out)
    except ValueError:
        return say(False, f"Tailscale is not running on the server ({err[:120]}). Fix: systemctl enable --now tailscaled")
    if st.get("BackendState") != "Running":
        return say(False, f"Tailscale on the server is {st.get('BackendState')}. Fix: tailscale up  (then open the link it shows)")
    me = st.get("Self") or {}
    name = me.get("DNSName", "").rstrip(".")
    ip = next((i for i in me.get("TailscaleIPs") or [] if ":" not in i), "")
    say(True, f"Tailscale is connected as {name}" + (f" (login expires {me['KeyExpiry'][:10]})" if me.get("KeyExpiry") else ""))

    def served():
        try:
            return handlers(json.loads(run("tailscale", "serve", "status", "--json")[1] or "{}"))
        except ValueError:
            return []
    found = served()
    if not found and repair:
        print("   No Tailscale address leads to the widget API. Putting it back (private to your Tailscale network)...")
        _, o, e = run("tailscale", "serve", "--bg", "8787")
        found = served()
        if not found:
            print("   Tailscale said:", (o or e)[:400])
    if not found:
        say(False, "No Tailscale address leads to the widget API, so the phone cannot reach it. Fix: sentinel-usage check --repair")
    for host, mount, proxy in found:
        h, _, port = host.partition(":")
        port = port or "443"
        base = f"https://{h}" + ("" if port == "443" else f":{port}") + mount.rstrip("/")
        url = base if proxy.rstrip("/").endswith("/v1/usage") else base + "/v1/usage"
        code, body, err = fetch(url, token, f"{h}:{port}:{ip}")
        good = code == 200 and data_ok(body)
        say(good, f"Widget address {url} " + ("answers with current figures" if good else f"failed (HTTP {code or 'none'} {err[:120]})"))
    phones = [p for p in (st.get("Peer") or {}).values() if p.get("OS") == "iOS"]
    for p in phones:
        say(True if p.get("Online") else None, f"iPhone {p.get('HostName')}: " + (
            "connected to Tailscale" if p.get("Online") else
            f"NOT connected, last seen {str(p.get('LastSeen'))[:16]} UTC. The widget shows OFFLINE until Tailscale is switched on there"))
    if not phones:
        say(False, "No iPhone is in this Tailscale network. Sign in to Tailscale on the phone with the same account")


def main():
    repair = "--repair" in sys.argv
    if not os.path.exists(TOKEN_FILE):
        say(False, "No widget token exists. Fix: sentinel-usage token, then run Biz Usage in Scriptable to enter it")
        return 1
    with open(TOKEN_FILE) as f:
        token = next((x.split("=", 1)[1].strip() for x in f if x.startswith("USAGE_API_TOKEN=")), "")
    active = run("systemctl", "is-active", "-q", SVC)[0] == 0
    enabled = run("systemctl", "is-enabled", "-q", SVC)[0] == 0
    if repair and not (active and enabled):
        print(f"   Widget API was {'running' if active else 'STOPPED'} and {'set' if enabled else 'NOT set'} to start after a reboot. Repairing...")
        run("systemctl", "enable", "--now", SVC)
        time.sleep(2)
        active = run("systemctl", "is-active", "-q", SVC)[0] == 0
        enabled = run("systemctl", "is-enabled", "-q", SVC)[0] == 0
    say(active, "Widget API is " + ("running" if active else f"not running. Log: journalctl -u {SVC} -n 20"))
    say(enabled, "Widget API " + ("starts by itself after a reboot" if enabled else "would NOT start after a reboot"))
    code, body, err = fetch("http://127.0.0.1:8787/v1/usage", token)
    say(code == 200 and data_ok(body), f"/v1/usage on the server with the widget token: HTTP {code or 'none'} {err[:120]}".rstrip())
    if shutil.which("tailscale"):
        tailscale(token, repair)
    elif os.path.exists(CADDYFILE) and "127.0.0.1:8787" in open(CADDYFILE).read():
        say(run("systemctl", "is-active", "-q", "caddy")[0] == 0, "Public HTTPS (Caddy) for the widget; Tailscale is not installed")
    else:
        say(False, "Neither Tailscale nor Caddy publishes the widget API on this server")
    return int(bad)


if __name__ == "__main__":
    sys.exit(main())
