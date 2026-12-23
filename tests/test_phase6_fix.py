"""Phase 6 tests: owner-requested fixes in worktrees, with a fake `claude`, a local repo and stand-in checks."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from collections import Counter
from pathlib import Path

from sentinel.bot import Sentinel
from sentinel.config import Config
from sentinel.db import Store
from sentinel.fixer import FixJob, guard_changes, test_counts, tsc_errors
from tests.test_phase1 import ADMIN, CODE, EMPLOYEE, GROUP, TOKEN, msg, upd
from tests.test_phase2 import Clock, FilesAPI, gmsg
from tests.test_phase4_triage import FAKE, answer
from tests.test_phase5_investigate import git, inv_answer

CHECK_TESTS = r'''
import json, os, sys, pathlib
keys = sorted(os.environ)
pathlib.Path(os.environ["HOME"], "check_env.json").write_text(json.dumps(keys))
src = [p for p in pathlib.Path("src").rglob("*") if p.is_file()]
tests = sum(1 for p in src if ".test." in p.name)
if any("BROKEN" in p.read_text() for p in src):
    print(" Tests  1 failed | %d passed (4)" % (2 + tests)); sys.exit(1)
print(" Tests  %d passed (%d)" % (3 + tests, 3 + tests))
'''
CHECK_TYPES = r'''
import sys, pathlib
n = 0
for p in sorted(pathlib.Path("src").rglob("*.tsx")):
    for line in p.read_text().splitlines():
        if "TYPEERR" in line:
            n += 1
            print(f"{p}(1,1): error TS2322: Type '{line.strip()[:20]}' is not assignable.")
sys.exit(2 if n else 0)
'''
GOOD = "export const qty = (q?: number) => q ?? 0;\n"


def fix_answer(**over):
    a = {"cannot_fix": False, "cannot_fix_reason": "", "summary": "Guarded the null quantity on the GRN page.",
         "how_to_check": "Open GRN 2877; the page loads.", "test_added": True, "sql_proposal": "",
         "fix_risk": "low", "protected_areas": [], "injection_detected": False}
    a.update(over)
    return a


class Phase6(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.origin = root / "origin"
        (self.origin / "src" / "pages").mkdir(parents=True)
        (self.origin / "supabase" / "migrations").mkdir(parents=True)
        (self.origin / "CLAUDE.md").write_text("Read the governance docs first.\n")
        (self.origin / "src" / "pages" / "GRNDetail.tsx").write_text("export const qty = (q) => q.toFixed();\n")
        (self.origin / "src" / "pages" / "Old.tsx").write_text("const x: number = 'TYPEERR';\n")  # existing error
        (self.origin / "supabase" / "migrations" / "001.sql").write_text("select 1;\n")
        (self.origin / "package.json").write_text("{}\n")
        (self.origin / "check_tests.py").write_text(CHECK_TESTS)
        (self.origin / "check_types.py").write_text(CHECK_TYPES)
        (self.origin / ".gitignore").write_text("node_modules\ndist\n")
        (self.origin / "node_modules").mkdir()  # an ignored folder, as in the real repo
        (self.origin / "node_modules" / "x.js").write_text("1\n")
        git("init", "-q", "-b", "main", cwd=self.origin)
        git("add", "-A", cwd=self.origin)
        git("commit", "-qm", "init", cwd=self.origin)
        self.main_sha = self.sha("main")
        self.fake_dir = root / "fake"
        self.fake_dir.mkdir()
        os.environ["CLAUDE_CODE_OAUTH_TOKEN"] = "sk-ant-oat-test"
        wrapper = root / "claude"
        wrapper.write_text(f"#!/bin/sh\nexec {sys.executable} {FAKE} \"$@\"\n")
        wrapper.chmod(0o755)
        self.cfg = Config(
            bot_token=TOKEN, data_dir=root / "data", claim_code=CODE, claude_auth=True, claude_bin=str(wrapper),
            repo_url=str(self.origin), investigations_daily=5, investigation_timeout_sec=60,
            github_token="ghp_secret_test", fix_min_ram_mb=0, fix_full_build="never",
            fix_install_cmd=(sys.executable, "-c", "pass"), fix_test_cmd=(sys.executable, "check_tests.py"),
            fix_typecheck_cmd=(sys.executable, "check_types.py"), fix_build_cmd=(), fix_checks="local")
        self.cfg.data_dir.mkdir()
        self.store = Store(self.cfg.db_path)
        self.api = FilesAPI()
        self.clock = Clock()
        self.make_bot()
        for u in (upd(message=msg(ADMIN, ADMIN, f"/claim {CODE}")), upd(message=msg(GROUP, ADMIN, "/bind"))):
            self.bot.process_update(u)
        self.bot.flush_outbox()
        self.api.sent.clear()
        self.store.set("autofix", "0")   # these tests start fixes by hand
        self.write("answer.json", answer())
        self.write("inv_answer.json", inv_answer())
        self.write("fix_answer.json", fix_answer())
        self.write("fix_edits1.json", {"src/pages/GRNDetail.tsx": GOOD,
                                       "src/pages/GRNDetail.test.tsx": "it('null qty', () => {});\n"})

    def make_bot(self, cfg=None):
        self.bot = Sentinel(cfg or self.cfg, self.store, self.api, sleep=lambda s: None, clock=self.clock)
        env = {"FAKE_CLAUDE_DIR": str(self.fake_dir)}
        for r in (self.bot.triage.runner, self.bot.investigator.runner, self.bot.fixer.runner):
            r.extra_env = env
        self.bot.connect()

    def tearDown(self):
        if self.bot.fixer.thread is not None:
            self.bot.fixer.thread.join(30)
        if self.bot.investigator.proc is not None:
            self.bot.investigator.proc.kill()
            self.bot.investigator.proc.wait()
        subprocess.run(["chmod", "-R", "u+w", str(self.cfg.data_dir / "repos")], check=False, capture_output=True)
        self.store.close()
        self.tmp.cleanup()
        os.environ.pop("CLAUDE_CODE_OAUTH_TOKEN", None)

    # ---------------------------------------------------------------- helpers
    def write(self, name, obj):
        (self.fake_dir / name).write_text(json.dumps(obj))

    def sha(self, ref):
        r = subprocess.run(["git", "-C", str(self.origin), "rev-parse", "--verify", "-q", ref],
                           capture_output=True, text=True)
        return r.stdout.strip() or None

    def calls(self):
        p = self.fake_dir / "calls.jsonl"
        return [json.loads(l) for l in p.read_text().splitlines()] if p.exists() else []

    def fix_calls(self):
        return [c for c in self.calls() if c["argv"][1].lower().startswith("fix the bizdocs")
                or "previous change" in c["argv"][1].lower()]

    def admin(self):
        return [t for c, t in self.api.sent if c == ADMIN]

    def say(self, text):
        self.bot.process_update(upd(message=msg(ADMIN, ADMIN, text)))
        self.bot.flush_outbox()

    def investigated_ticket(self):
        self.bot.process_update(upd(message=gmsg(EMPLOYEE, "GRN page open aagala", t=0)))
        self.clock.t += 200
        self.bot.housekeeping()
        for _ in range(200):
            if not self.bot.investigator.busy():
                break
            time.sleep(0.05)
            self.bot.housekeeping()
        self.bot.flush_outbox()
        self.assertEqual(self.ticket()["status"], "investigated")

    def run_fix(self, command="/fix BD-0001"):
        self.say(command)
        self.bot.housekeeping()
        self.assertTrue(self.bot.fixer.busy(), self.admin()[-1:])
        for _ in range(600):
            self.bot.housekeeping()
            if not self.bot.fixer.busy():
                break
            time.sleep(0.05)
        self.bot.flush_outbox()
        self.assertFalse(self.bot.fixer.busy(), "fix did not finish")
        return self.store.conn.execute("SELECT * FROM fixes ORDER BY id DESC LIMIT 1").fetchone()

    def ticket(self, code="BD-0001"):
        return self.store.conn.execute("SELECT * FROM tickets WHERE code=?", (code,)).fetchone()

    # ---------------------------------------------------------------- tests
    def test_happy_path_pushes_branch_only(self):
        self.investigated_ticket()
        fix = self.run_fix("/fix BD-0001 keep the old picker")
        self.assertEqual(fix["status"], "ready", fix["error"])
        self.assertEqual(fix["branch"], "sentinel/bd-0001-f1")
        self.assertEqual(self.sha("main"), self.main_sha)  # main untouched
        self.assertEqual(self.sha("sentinel/bd-0001-f1"), fix["head_sha"])
        show = subprocess.run(["git", "-C", str(self.origin), "show", "sentinel/bd-0001-f1:src/pages/GRNDetail.tsx"],
                              capture_output=True, text=True).stdout
        self.assertEqual(show, GOOD)
        author = subprocess.run(["git", "-C", str(self.origin), "log", "-1", "--format=%an|%P",
                                 "sentinel/bd-0001-f1"], capture_output=True, text=True).stdout.strip()
        self.assertEqual(author, f"BizDocs Sentinel|{self.main_sha}")
        self.assertEqual(self.ticket()["status"], "fix_ready")
        # how Claude was run
        call = self.fix_calls()[0]
        argv = call["argv"]
        self.assertEqual(argv[argv.index("--allowedTools") + 1], "Read,Grep,Glob,Edit,Write,MultiEdit")
        blocked = argv[argv.index("--disallowedTools") + 1].split(",")
        self.assertIn("Bash", blocked)
        self.assertIn("WebFetch", blocked)
        self.assertNotIn("Edit", blocked)
        self.assertIn("CLAUDE.md", call["cwd_files"])
        self.assertIn("<investigation_report>", call["stdin"])
        self.assertIn("<owner_note>\nkeep the old picker", call["stdin"])
        self.assertNotIn("GITHUB_TOKEN", call["env"])
        self.assertNotIn("TELEGRAM_BOT_TOKEN", call["env"])
        # the checks ran without any keys
        env_keys = json.loads((self.cfg.data_dir / "check_env.json").read_text())
        for k in ("CLAUDE_CODE_OAUTH_TOKEN", "GITHUB_TOKEN", "TELEGRAM_BOT_TOKEN", "ANTHROPIC_API_KEY"):
            self.assertNotIn(k, env_keys)
        # report
        rep = "\n".join(m for m in self.admin() if "F1" in m)
        self.assertIn("fix ready", rep)
        self.assertIn("src/pages/GRNDetail.tsx +1 −1", rep)
        self.assertIn("tests 4 passed", rep)
        self.assertIn("type errors 1 (main has 1)", rep)
        self.assertIn("Nothing was merged", rep)
        self.assertTrue(any("🛠 BD-0001: a fix has been prepared" in t for c, t in self.api.sent if c == GROUP))
        # worktree and files cleaned up
        self.assertEqual(list((self.cfg.data_dir / "work" / "fixes").glob("*")), [])
        res = json.loads(fix["result_json"])
        self.assertEqual(res["rounds"], 1)

    def test_fix_requires_investigation_and_admin(self):
        self.say("/fix BD-0001")
        self.assertIn("Ticket not found", self.admin()[-1])
        self.bot.process_update(upd(message=gmsg(EMPLOYEE, "GRN page open aagala", t=0)))
        (self.fake_dir / "inv_mode").write_text("sleep:5")
        self.clock.t += 200
        self.bot.housekeeping()  # ticket created, investigation running
        self.say("/fix BD-0001")
        self.assertIn("no finished investigation", self.admin()[-1])
        self.bot.process_update(upd(message=msg(EMPLOYEE, EMPLOYEE, "/fix BD-0001")))
        self.bot.flush_outbox()
        self.assertEqual(self.store.count("fixes"), 0)
        self.bot.investigator.proc.kill()
        self.bot.investigator.proc.wait()
        self.bot.investigator.proc = None

    def test_protected_files_rejected(self):
        self.investigated_ticket()
        self.write("fix_edits1.json", {"src/pages/GRNDetail.tsx": GOOD,
                                       "supabase/migrations/002.sql": "alter table grn add x int;\n"})
        fix = self.run_fix()
        self.assertEqual(fix["status"], "rejected")
        self.assertIsNone(self.sha("sentinel/bd-0001-f1"))
        self.assertIn("touches protected file supabase/migrations/002.sql", "\n".join(self.admin()))
        self.assertIn("Nothing was pushed", "\n".join(self.admin()))
        self.assertEqual(self.ticket()["status"], "investigated")

    def test_failed_checks_get_second_round(self):
        self.investigated_ticket()
        self.write("fix_edits1.json", {"src/pages/GRNDetail.tsx": "BROKEN\n"})
        self.write("fix_edits2.json", {"src/pages/GRNDetail.tsx": GOOD})
        fix = self.run_fix()
        self.assertEqual(fix["status"], "ready", fix["error"])
        calls = self.fix_calls()
        self.assertEqual(len(calls), 2)
        self.assertIn("<verification_output>", calls[1]["stdin"])
        self.assertIn("tests fail", calls[1]["stdin"])
        self.assertEqual(json.loads(fix["result_json"])["rounds"], 2)
        self.assertNotIn("BROKEN", fix["diff"])

    def test_checks_fail_twice_nothing_pushed(self):
        self.investigated_ticket()
        self.write("fix_edits1.json", {"src/pages/GRNDetail.tsx": "BROKEN\n"})
        fix = self.run_fix()
        self.assertEqual(fix["status"], "checks_failed")
        self.assertIsNone(self.sha("sentinel/bd-0001-f1"))
        self.assertIn("fix failed the checks", "\n".join(self.admin()))

    def test_new_type_error_fails_but_existing_one_is_ok(self):
        self.investigated_ticket()
        self.write("fix_edits1.json", {"src/pages/GRNDetail.tsx": "const y: number = 'TYPEERR';\n"})
        self.write("fix_edits2.json", {"src/pages/GRNDetail.tsx": "const y: number = 'TYPEERR';\n"})
        fix = self.run_fix()
        self.assertEqual(fix["status"], "checks_failed")
        self.assertIn("new type error", "\n".join(self.admin()))

    def test_cannot_fix(self):
        self.investigated_ticket()
        self.write("fix_edits1.json", {})
        self.write("fix_answer.json", fix_answer(cannot_fix=True, cannot_fix_reason="Data problem: run the SQL.",
                                                 sql_proposal="UPDATE grn SET x=1 WHERE id=5"))
        fix = self.run_fix()
        self.assertEqual(fix["status"], "no_fix")
        rep = "\n".join(self.admin())
        self.assertIn("Data problem: run the SQL.", rep)
        self.assertIn("SQL to review (NOT run)", rep)
        self.assertIsNone(self.sha("sentinel/bd-0001-f1"))

    def test_low_ram_refused(self):
        self.investigated_ticket()
        cfg = Config(**{**self.cfg.__dict__, "fix_min_ram_mb": 10**9})
        self.make_bot(cfg)
        self.say("/fix BD-0001")
        self.assertIn("Local fix checks need about 4 GB", self.admin()[-1])
        self.assertEqual(self.store.count("fixes"), 0)
        self.say("/status")
        self.assertIn("fixes off (needs", self.admin()[-1])

    def test_no_token_for_github_url(self):
        cfg = Config(**{**self.cfg.__dict__, "github_token": "", "fix_checks": "auto",
                        "repo_url": "https://github.com/padmabushanvasu-crypto/bizdocs-V2.git"})
        job = FixJob({"branch": "sentinel/bd-0001-f1", "work_dir": str(self.cfg.data_dir / "w"), "code": "BD-0001"},
                     None, cfg, self.cfg.data_dir)
        self.assertFalse(job.push())  # nothing attempted without a token
        self.make_bot(cfg)
        self.say("/status")
        self.assertIn("fixes off (needs GITHUB_TOKEN)", self.admin()[-1])
        local = Config(**{**cfg.__dict__, "fix_checks": "local"})
        self.make_bot(local)
        self.say("/status")
        self.assertIn("local only", self.admin()[-1])

    def test_push_refuses_main(self):
        for branch in ("main", "feature/x"):
            job = FixJob({"branch": branch, "work_dir": str(self.cfg.data_dir / "w"), "code": "BD-0001"},
                         None, self.cfg, self.cfg.data_dir)
            with self.assertRaises(RuntimeError):
                job.push()

    def test_fixes_diff_and_status_commands(self):
        self.investigated_ticket()
        self.run_fix()
        self.api.sent.clear()
        self.say("/fixes")
        self.assertIn("F1 BD-0001 ready · sentinel/bd-0001-f1", self.admin()[-1])
        self.say("/diff F1")
        self.assertIn("+export const qty = (q?: number) => q ?? 0;", self.admin()[-1])
        self.say("/diff BD-0001")
        self.assertIn("F1 change", self.admin()[-1])
        self.say("/status")
        st = self.admin()[-1]
        self.assertIn("v0.8.2", st)
        self.assertIn("1 fix ready", st)
        self.assertIn("Fixes: none running, 0 queued", st)
        self.assertIn("fixes on /fix", st)
        self.say("/fix BD-0001")  # a second attempt is allowed once the first finished
        self.assertIn("queued for fixing (job F2)", self.admin()[-1])

    def test_duplicate_request_and_daily_cap(self):
        self.investigated_ticket()
        (self.fake_dir / "fix_mode").write_text("sleep:1")
        self.say("/fix BD-0001")
        self.say("/fix BD-0001")
        self.assertIn("already queued or running", self.admin()[-1])
        self.bot.housekeeping()
        self.bot.fixer.thread.join(30)
        self.bot.housekeeping()
        self.store.set(f"fix_runs_{self.bot.fixer._day()}", 99)
        self.say("/fix BD-0001")
        self.bot.housekeeping()
        self.assertFalse(self.bot.fixer.busy())
        self.bot.flush_outbox()
        self.assertIn("Daily fix limit reached", self.admin()[-1])

    def test_investigation_waits_while_fixing(self):
        self.investigated_ticket()
        (self.fake_dir / "fix_mode").write_text("sleep:1.5")
        self.say("/fix BD-0001")
        self.bot.housekeeping()
        self.assertTrue(self.bot.fixer.busy())
        self.say("/investigate BD-0001")
        self.bot.housekeeping()
        self.assertFalse(self.bot.investigator.busy())
        self.bot.fixer.thread.join(30)
        self.bot.housekeeping()  # fix applied
        self.bot.housekeeping()  # now the investigation may start
        self.assertTrue(self.bot.investigator.busy())

    def test_restart_mid_fix_requeues(self):
        self.investigated_ticket()
        self.say("/fix BD-0001")
        self.store.conn.execute("UPDATE fixes SET status='running'")
        (self.cfg.data_dir / "work" / "fixes" / "fix-1").mkdir(parents=True)
        self.make_bot()
        self.assertEqual(self.store.conn.execute("SELECT status FROM fixes").fetchone()[0], "queued")
        self.assertFalse((self.cfg.data_dir / "work" / "fixes").exists())

    def test_claude_limit_pauses_and_requeues(self):
        self.investigated_ticket()
        (self.fake_dir / "fix_mode").write_text("limit")
        fix = self.run_fix()
        self.assertEqual(fix["status"], "queued")
        self.assertIn("paused for an hour", "\n".join(self.admin()))

    # ---------------------------------------------------------------- units
    def test_guard_changes(self):
        z = "0" * 7
        raw = "\n".join([
            f":100644 100644 {z} {z} M\tsrc/a.tsx",
            f":000000 120000 {z} {z} A\tsrc/link",
            f":100644 000000 {z} {z} D\tsrc/b.test.ts",
            f":100644 100644 {z} {z} M\tpackage.json",
            f":100644 100644 {z} {z} M\t.env.production",
            f":100644 100644 {z} {z} R100\tsrc/c.tsx\tsrc/d.tsx",
        ])
        files, problems = guard_changes(raw, "3\t1\tsrc/a.tsx")
        self.assertEqual(files[0]["added"], 3)
        text = "\n".join(problems)
        for bit in ("symbolic link src/link", "deletes src/b.test.ts", "protected file package.json",
                    "protected file .env.production", "renames src/c.tsx"):
            self.assertIn(bit, text)
        many = "\n".join(f":100644 100644 {z} {z} M\tsrc/f{i}.tsx" for i in range(16))
        self.assertIn("changes 16 files (limit 15)", guard_changes(many, "")[1])
        self.assertEqual(guard_changes(f":100644 100644 {z} {z} M\tsrc/pages/X.tsx", "900\t0\tsrc/pages/X.tsx")[1],
                         ["changes 900 lines (limit 800)"])

    def test_parsers_and_compare(self):
        out = ("src/a.tsx(12,4): error TS2322: Type 'x' is wrong.\n"
               "src/a.tsx(40,1): error TS2322: Type 'x' is wrong.\nFound 2 errors.")
        self.assertEqual(tsc_errors(out), Counter({("src/a.tsx", "TS2322", "Type 'x' is wrong."): 2}))
        self.assertEqual(test_counts("\x1b[2m Tests \x1b[22m 3 failed | 428 passed (431)"), (428, 3))
        base = {"tests": {"rc": 0, "passed": 431, "failed": 0},
                "types": {"rc": 2, "errors": [["src/a.tsx", "TS2322", "m", 1]]}}
        same = {"tests": {"rc": 0, "passed": 432, "failed": 0},
                "types": {"rc": 2, "errors": [["src/a.tsx", "TS2322", "m", 1]]}}
        self.assertEqual(FixJob.compare(base, same), [])
        fewer = {"tests": {"rc": 0, "passed": 420, "failed": 0}, "types": {"rc": 0, "errors": []}}
        self.assertIn("fewer tests pass", FixJob.compare(base, fewer)[0])
        newerr = {"tests": {"rc": 0, "passed": 431, "failed": 0},
                  "types": {"rc": 2, "errors": [["src/a.tsx", "TS2322", "m", 2]]}}
        self.assertIn("1 new type error", FixJob.compare(base, newerr)[0])


if __name__ == "__main__":
    unittest.main()
