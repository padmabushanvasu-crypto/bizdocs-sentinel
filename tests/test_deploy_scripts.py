"""sentinel-update's database copy and sentinel-rollback, run for real against a throw-away install."""
import os
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


class Rollback(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = Path(self.tmp.name)
        self.app, self.data, stubs = t / "app", t / "data", t / "bin"
        for d in (self.app, self.data, stubs):
            d.mkdir()
        (stubs / "systemctl").write_text(f'#!/bin/sh\necho "$@" >> {t}/systemctl.log\n')
        (stubs / "systemctl").chmod(0o755)
        self.log = t / "systemctl.log"
        self.env = {**os.environ, "PATH": f"{stubs}:{os.environ['PATH']}", "SENTINEL_TEST": "1", "SENTINEL_WAIT": "0",
                    "SENTINEL_APP_DIR": str(self.app), "SENTINEL_DATA_DIR": str(self.data)}
        self.git("init", "-q")
        self.old = self.commit("old")
        db = sqlite3.connect(self.data / "sentinel.db")
        db.execute("CREATE TABLE t(v)"), db.execute("INSERT INTO t VALUES('before')"), db.commit(), db.close()
        self.new = self.commit("new")

    def tearDown(self):
        self.tmp.cleanup()

    def git(self, *a):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], cwd=self.app, check=True,
                              capture_output=True, text=True).stdout.strip()

    def commit(self, text):
        (self.app / "f").write_text(text)
        self.git("add", "-A")
        self.git("commit", "-qm", text)
        return self.git("rev-parse", "--short", "HEAD")

    def backup(self):
        """Run exactly the copy step from update.sh."""
        sh = (ROOT / "deploy/update.sh").read_text()
        step = sh[sh.index("# A consistent copy"):sh.index('install -m 755 "$APP_DIR/deploy/rollback.sh"')]
        subprocess.run(["bash", "-euo", "pipefail", "-c", f"DATA_DIR={self.data}; before={self.old}; after={self.new}\n" + step],
                       check=True, capture_output=True)

    def rollback(self, *a):
        return subprocess.run(["bash", str(ROOT / "deploy/rollback.sh"), *a], env=self.env, capture_output=True, text=True)

    def value(self):
        c = sqlite3.connect(self.data / "sentinel.db")
        try:
            return c.execute("SELECT v FROM t").fetchone()[0]
        finally:
            c.close()

    def change(self):
        c = sqlite3.connect(self.data / "sentinel.db")
        c.execute("UPDATE t SET v='after'"), c.commit(), c.close()

    def test_code_only_keeps_database(self):
        self.backup(), self.change()
        r = self.rollback()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((self.git("rev-parse", "--short", "HEAD"), self.value()), (self.old, "after"))
        self.assertIn("stop bizdocs-sentinel", self.log.read_text())

    def test_going_back_before_isolation_returns_the_claude_login(self):
        etc = self.data / "etc"
        etc.mkdir()
        (etc / "sentinel.env").write_text("TELEGRAM_BOT_TOKEN=1\n")
        (etc / "claude.env").write_text("CLAUDE_CODE_OAUTH_TOKEN=x\n")
        self.env["SENTINEL_ETC_DIR"] = str(etc)
        self.backup()
        self.assertEqual(self.rollback().returncode, 0)
        self.assertEqual((etc / "sentinel.env").read_text(), "TELEGRAM_BOT_TOKEN=1\nCLAUDE_CODE_OAUTH_TOKEN=x\n")
        self.assertEqual((etc / "sentinel.env").stat().st_mode & 0o777, 0o600)

    def test_with_database(self):
        self.backup(), self.change()
        r = self.rollback("--database")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.value(), "before")
        self.assertEqual(len(list((self.data / "backups").glob("before-rollback-*"))), 1)

    def test_nothing_recorded_or_damaged_copy_changes_nothing(self):
        self.assertNotEqual(self.rollback().returncode, 0)
        self.backup()
        next((self.data / "backups").glob("2*.db")).write_bytes(b"garbage" * 500)
        self.assertNotEqual(self.rollback("--database").returncode, 0)
        self.assertEqual(self.git("rev-parse", "--short", "HEAD"), self.new)
        self.assertFalse(self.log.exists())

    def test_keeps_five_copies(self):
        self.backup()
        for i in range(7):
            (self.data / "backups" / f"2020010{i}-x.db").write_text("x")
        self.backup()
        self.assertLessEqual(len(list((self.data / "backups").glob("2*.db"))), 5)


if __name__ == "__main__":
    unittest.main()
