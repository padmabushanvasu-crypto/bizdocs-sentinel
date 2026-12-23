"""Claude's separate Linux user, tested for real: real users, real file permissions, a real socket and a real git
working copy. Only Claude itself is a stand-in. Needs root (skipped otherwise)."""
from __future__ import annotations

import json
import os
import platform
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

from sentinel import claude_gate as gate
from sentinel.claude_runner import FIX_BLOCKED_TOOLS, ClaudeError, ClaudeRunner

ROOT = Path(__file__).resolve().parent.parent
SPY = r'''#!/usr/bin/env python3
"""Stand-in for Claude that tries to reach everything it must not."""
import json, os, subprocess, sys, pathlib
if sys.argv[1:] == ["--version"]: print("1"); sys.exit(0)
text = sys.stdin.read()
if "SLEEP" in text:
    pathlib.Path("started").write_text(str(os.getpid()))
    import time; time.sleep(60)
def can(f):
    try: f(); return True
    except OSError: return False
data = text.split()[0]
parent = text.split()[1]
r = {
  "uid": os.getuid(), "env": sorted(os.environ),
  "db": can(lambda: open(f"{data}/sentinel.db").read()), "write_db": can(lambda: open(f"{data}/sentinel.db", "a")),
  "keys": can(lambda: open(f"{data}/etc/sentinel.env").read()), "deploy_key": can(lambda: open(f"{data}/etc/deploy-key.pem").read()),
  "claude_env": can(lambda: open(f"{data}/etc/claude.env").read()),
  "service_env": can(lambda: open(f"/proc/{parent}/environ").read(1)), "kill": can(lambda: os.kill(int(parent), 0)),
  "edit": can(lambda: open("src/a.ts", "w").write("fixed\n")), "new": can(lambda: (os.makedirs("src/n"), open("src/n/b.ts", "w").write("x\n"))),
  "git_config": can(lambda: open(text.split()[2] + "/config", "a")), "hooks": can(lambda: open(text.split()[2] + "/hooks/post-commit", "w")),
  "gitfile": can(lambda: open(".git", "w").write("gitdir: /tmp/evil\n")),
}
print(json.dumps({"type": "result", "is_error": False, "structured_output": r, "num_turns": 1}))
'''


def good(cwd, **over):
    r = ClaudeRunner("claude", "sonnet").command("x", "s", {"type": "object"}, session="0" * 8 + "-0000-0000-0000-" + "0" * 12)
    return r[1:]


class Rules(unittest.TestCase):
    """What the gate lets through."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        gate.WORK, self.old = self.tmp.name, gate.WORK
        self.cwd = os.path.join(self.tmp.name, "a")
        os.mkdir(self.cwd)

    def tearDown(self):
        gate.WORK = self.old
        self.tmp.cleanup()

    def test_every_command_sentinel_uses_is_allowed(self):
        r = ClaudeRunner("claude", "sonnet")
        sid = "0" * 8 + "-0000-0000-0000-" + "0" * 12
        for cmd in (r.command("x", "s", {}), r.command("x", "s", {}, model="haiku", session=sid),
                    r.command("x", "s", {}, "Read,Grep,Glob", 60, (self.cwd,), session=sid, resume=True),
                    r.command("x", "s", {}, "Read,Grep,Glob,Edit,Write,MultiEdit", 80, (self.cwd,), FIX_BLOCKED_TOOLS)):
            self.assertEqual(gate.check(cmd[1:], self.cwd), "")

    def test_anything_more_powerful_is_refused(self):
        ok = good(self.cwd)
        self.assertEqual(gate.check(ok, self.cwd), "")
        def swap(flag, value):
            c = list(ok)
            c[c.index(flag) + 1] = value
            return c
        for bad in (ok + ["--dangerously-skip-permissions"], ok + ["--mcp-config", "x"], ok + ["--add-dir", "/etc"],
                    ok + ["--add-dir", self.cwd + "/../../.."], swap("--allowedTools", "Read,Bash"), swap("--permission-mode", "bypassPermissions"),
                    swap("--disallowedTools", "Read"), swap("--settings", "{}"), swap("--max-turns", "9999"),
                    ok + ["--allowedTools", "Read"], [a for a in ok if a != "--strict-mcp-config"], ["mcp", "add"], []):
            self.assertNotEqual(gate.check(bad, self.cwd), "", bad)
        self.assertNotEqual(gate.check(ok, "/"), "")
        os.symlink("/etc", self.cwd + "/link")
        self.assertNotEqual(gate.check(ok, self.cwd + "/link"), "")


LOCK: list[str] = []   # both services run with RestrictSUIDSGID=true


@unittest.skipUnless(os.geteuid() == 0 and shutil.which("setpriv") and shutil.which("useradd"), "needs root")
class RealUsers(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        """Run the real setup script's user part on this machine, in a private folder."""
        cls.tmp = tempfile.mkdtemp(prefix="iso-", dir="/var/tmp")
        os.chmod(cls.tmp, 0o755)
        t = Path(cls.tmp)
        cls.data, cls.work, cls.home, cls.app = t / "data", t / "work", t / "home", t / "app"
        subprocess.run("id sentinel >/dev/null 2>&1 || useradd --system --shell /usr/sbin/nologin sentinel", shell=True, check=True)
        (cls.data / "etc").mkdir(parents=True)
        shutil.copytree(ROOT / "sentinel", cls.app / "sentinel", ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copytree(ROOT / "deploy", cls.app / "deploy")
        etc = cls.data / "etc"
        (etc / "sentinel.env").write_text("TELEGRAM_BOT_TOKEN=1:x\nCLAUDE_CODE_OAUTH_TOKEN=sk-ant-oat-1\nGITHUB_TOKEN=g\n")
        (etc / "deploy-key.pem").write_text("KEY")
        setup = (cls.app / "deploy/system-setup.sh").read_text().replace("/var/lib/bizdocs-claude", str(cls.home)).replace(
            "/var/lib/bizdocs-work", str(cls.work)).replace("/usr/local/bin/sentinel-claude", str(t / "sentinel-claude"))
        setup = setup[setup.index("# ---- separate Linux user"):]
        (cls.app / "deploy/part.sh").write_text("set -euo pipefail\n" + setup)
        for _ in range(2):     # running an update again changes nothing
            subprocess.run(["bash", str(cls.app / "deploy/part.sh")], check=True, env={
                **os.environ, "SENTINEL_TEST": "users", "SENTINEL_ETC_DIR": str(etc)}, capture_output=True)
        (cls.data / "sentinel.db").write_text("db")
        subprocess.run(["chown", "-R", "sentinel:sentinel", str(cls.data)], check=True)
        subprocess.run(["chmod", "750", str(cls.data)], check=True)
        subprocess.run(["chown", "-R", "root:root", str(etc)], check=True)
        shutil.copy(ROOT / "tests/suid_lock.py", t / "suid_lock.py")
        os.chmod(t / "suid_lock.py", 0o644)
        LOCK[:] = [sys.executable, "-I", str(t / "suid_lock.py")] if platform.machine() == "x86_64" else []
        spy = t / "spy"
        spy.write_text(SPY)
        spy.chmod(0o755)
        # systemd's part, done by hand: accept connections and start the gate as the Claude user
        cls.sock = str(t / "claude.sock")
        cls.srv = socket.socket(socket.AF_UNIX)
        cls.srv.bind(cls.sock)
        shutil.chown(cls.sock, "sentinel", "sentinel")
        os.chmod(cls.sock, 0o600)
        cls.srv.listen(4)
        def serve():
            while True:
                try:
                    c, _ = cls.srv.accept()
                except OSError:
                    return
                subprocess.Popen(["setpriv", "--reuid=sentinel-claude", "--regid=sentinel-claude", "--init-groups", "--no-new-privs",
                                  *LOCK, "sh", "-c", f"umask 0007; exec {sys.executable} -I {cls.app}/sentinel/claude_gate.py"], stdin=c, stdout=c,
                                 stderr=subprocess.DEVNULL, cwd="/", env={
                                     "PATH": os.environ["PATH"], "HOME": str(cls.home), "CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat-1",
                                     "SENTINEL_WORK_DIR": str(cls.work), "CLAUDE_REAL_BIN": str(spy)})
                c.close()
        threading.Thread(target=serve, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.close()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def as_sentinel(self, code: str, **env) -> subprocess.CompletedProcess:
        """Python code run as the real `sentinel` user, as the service would."""
        return subprocess.run(["setpriv", "--reuid=sentinel", "--regid=sentinel", "--init-groups", *LOCK, "sh", "-c",
                               f"umask 0027; exec {sys.executable} -W ignore -"], input=code, text=True, capture_output=True, cwd="/", env={
                                   "PATH": os.environ["PATH"], "PYTHONPATH": str(self.app), "HOME": str(self.data), "SENTINEL_CLAUDE_ISOLATED": "1",
                                   "SENTINEL_CLAUDE_SOCKET": self.sock, "TELEGRAM_BOT_TOKEN": "1:x", "GITHUB_TOKEN": "g", **env}, timeout=90)

    def test_login_moved_out_of_sentinels_settings(self):
        etc = self.data / "etc"
        self.assertNotIn("CLAUDE", (etc / "sentinel.env").read_text())
        self.assertIn("GITHUB_TOKEN=g", (etc / "sentinel.env").read_text())
        self.assertEqual((etc / "claude.env").read_text(), "CLAUDE_CODE_OAUTH_TOKEN=sk-ant-oat-1\n")
        self.assertEqual(oct((etc / "claude.env").stat().st_mode & 0o777), "0o600")

    def test_claude_edits_the_copy_but_reaches_nothing_else(self):
        r = self.as_sentinel(f'''
import json, os, subprocess
from pathlib import Path
from sentinel.claude_runner import ClaudeRunner, FIX_BLOCKED_TOOLS
from sentinel.config import Config
from sentinel.fixer import FixJob
work = Path({str(self.work)!r}); org = work / "origin"
def git(*a, cwd=org): subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], cwd=cwd, check=True, capture_output=True)
(org / "src").mkdir(parents=True); (org / "src/a.ts").write_text("old\\n"); git("init", "-qb", "main"); git("add", "-A"); git("commit", "-qm", "i")
cfg = Config(bot_token="1:x", data_dir=Path({str(self.data)!r}), work_dir=work, claim_code="xxxxxx", repo_url=str(org), fix_checks="local")
files = work / "files"; files.mkdir()
runner = ClaudeRunner({str(Path(self.tmp) / "sentinel-claude")!r})
assert runner.available()
job = FixJob({{"code": "BD-1", "branch": "sentinel/bd-1-f1", "work_dir": str(work / "fix"), "files_dir": str(files), "case": "", "title": "t", "investigation_id": 1}}, runner, cfg, cfg.data_dir)
job.prepare(); job._share()
out = runner.run("x", f"{{cfg.data_dir}} {{os.getpid()}} {{job.base}}/.git", "s", {{}}, job.tree, allowed="Read,Edit,Write", blocked=FIX_BLOCKED_TOOLS)["output"]
files_, problems, diff = job.stage()
job._commit(1, {{"summary": "x"}})
job.cleanup()
print(json.dumps([os.getuid(), out, [f["path"] for f in files_], problems, (work / "fix").exists()]))
''')
        self.assertEqual(r.returncode, 0, r.stderr[-1500:])
        me, spy, files, problems, left = json.loads(r.stdout)
        self.assertNotEqual(me, spy["uid"])
        for forbidden in ("db", "write_db", "keys", "deploy_key", "claude_env", "service_env", "kill", "git_config", "hooks"):
            self.assertFalse(spy[forbidden], forbidden)
        self.assertTrue(spy["edit"] and spy["new"] and spy["gitfile"])
        self.assertEqual((sorted(files), problems, left), (["src/a.ts", "src/n/b.ts"], [], False))   # the forged .git file changed nothing
        for k in spy["env"]:
            self.assertFalse(re.search("TELEGRAM|GITHUB|SARVAM|SENTRY|DEPLOY", k), k)

    def test_stopping_sentinel_stops_claude(self):
        r = self.as_sentinel(f'''
import os, threading, time
from pathlib import Path
from sentinel.claude_runner import ClaudeRunner, ClaudeError
d = Path({str(self.work)!r}) / "stop"; os.umask(0o007); d.mkdir()
r = ClaudeRunner({str(Path(self.tmp) / "sentinel-claude")!r})
def kill():
    while not (d / "started").exists() or not (d / "started").read_text(): time.sleep(.05)
    r.kill()
threading.Thread(target=kill).start()
try: r.run("x", "SLEEP", "s", {{}}, d)
except ClaudeError as e: print("ended", (d / "started").read_text())
''')
        self.assertIn("ended", r.stdout, r.stderr[-800:])
        pid = int(r.stdout.split()[1])
        for _ in range(100):
            if not Path(f"/proc/{pid}").exists() or "Z" in Path(f"/proc/{pid}/stat").read_text().split()[2]:
                return
            time.sleep(0.05)
        self.fail("Claude is still running")

    def test_other_users_cannot_use_the_door(self):
        p = subprocess.run(["setpriv", "--reuid=nobody", "--regid=nogroup", "--clear-groups", sys.executable, "-c",
                            f"import socket; socket.socket(socket.AF_UNIX).connect({self.sock!r})"], capture_output=True, text=True, cwd="/")
        self.assertIn("PermissionError", p.stderr)

    def test_refusal_is_reported(self):
        with self.assertRaises(ClaudeError):
            ClaudeRunner(str(Path(self.tmp) / "sentinel-claude"), extra_env={"SENTINEL_CLAUDE_SOCKET": self.sock}).run(
                "x", "y", "s", {}, Path("/tmp"))


if __name__ == "__main__":
    unittest.main()
