"""Phase 5 tests: read-only investigation in the background, with a fake `claude` and a local repo."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from sentinel.bot import Sentinel
from sentinel.config import Config
from sentinel.db import Store
from sentinel.investigate import safe_sql
from tests.test_phase1 import ADMIN, CODE, EMPLOYEE, GROUP, TOKEN, msg, upd
from tests.test_phase2 import T0, Clock, FilesAPI, gmsg
from tests.test_phase4_triage import FAKE, answer


def inv_answer(**over):
    a = {"issue_type": "code_bug", "root_cause": "GRNDetail crashes when po_quantity is null.",
         "evidence": "src/pages/GRNDetail.tsx reads line.po_quantity.toFixed without a null check.",
         "affected_files": [{"path": "src/pages/GRNDetail.tsx", "lines": "120-134", "why": "null deref"}],
         "affected_modules": ["GRN"], "db_objects": ["grn_line_items"],
         "proposed_fix": "Guard the null and show 0.", "fix_layer": "frontend", "fix_risk": "low",
         "protected_areas": [], "db_check_sql": "SELECT id FROM grn_line_items WHERE po_quantity IS NULL LIMIT 20",
         "questions_for_owner": "", "confidence": 0.8, "injection_detected": False}
    a.update(over)
    return a


def git(*args, cwd=None):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                   env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"})


class Phase5(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        # a tiny stand-in for the BizDocs repository
        self.origin = root / "origin"
        (self.origin / "src" / "pages").mkdir(parents=True)
        (self.origin / "CLAUDE.md").write_text("Read the governance docs first.\n")
        (self.origin / "src" / "pages" / "GRNDetail.tsx").write_text("export const x = 1;\n")
        git("init", "-q", "-b", "main", cwd=self.origin)
        git("add", "-A", cwd=self.origin)
        git("commit", "-qm", "init", cwd=self.origin)
        self.fake_dir = root / "fake"
        self.fake_dir.mkdir()
        os.environ["CLAUDE_CODE_OAUTH_TOKEN"] = "sk-ant-oat-test"
        wrapper = root / "claude"
        wrapper.write_text(f"#!/bin/sh\nexec {sys.executable} {FAKE} \"$@\"\n")
        wrapper.chmod(0o755)
        self.cfg = Config(bot_token=TOKEN, data_dir=root / "data", claim_code=CODE, claude_auth=True,
                          claude_bin=str(wrapper), repo_url=str(self.origin), investigations_daily=5,
                          investigation_timeout_sec=60)
        self.cfg.data_dir.mkdir()
        self.store = Store(self.cfg.db_path)
        self.api = FilesAPI()
        self.clock = Clock()
        self.make_bot()
        for u in (upd(message=msg(ADMIN, ADMIN, f"/claim {CODE}")), upd(message=msg(GROUP, ADMIN, "/bind"))):
            self.bot.process_update(u)
        self.bot.flush_outbox()
        self.api.sent.clear()
        self.store.set("autofix", "0")   # automatic fixes are covered in test_phase7_autonomous
        (self.fake_dir / "answer.json").write_text(json.dumps(answer()))
        (self.fake_dir / "inv_answer.json").write_text(json.dumps(inv_answer()))

    def make_bot(self):
        self.bot = Sentinel(self.cfg, self.store, self.api, sleep=lambda s: None, clock=self.clock)
        env = {"FAKE_CLAUDE_DIR": str(self.fake_dir)}
        self.bot.triage.runner.extra_env = env
        self.bot.investigator.runner.extra_env = env
        self.bot.connect()

    def tearDown(self):
        if self.bot.investigator.proc is not None:
            self.bot.investigator.proc.kill()
            self.bot.investigator.proc.wait()
        mirror = self.cfg.data_dir / "repos"
        subprocess.run(["chmod", "-R", "u+w", str(mirror)], check=False)
        self.store.close()
        self.tmp.cleanup()
        os.environ.pop("CLAUDE_CODE_OAUTH_TOKEN", None)

    # helpers
    def calls(self):
        p = self.fake_dir / "calls.jsonl"
        return [json.loads(l) for l in p.read_text().splitlines()] if p.exists() else []

    def inv_calls(self):
        return [c for c in self.calls() if "investigate" in c["argv"][1].lower()]

    def cycle(self, seconds=200):
        self.clock.t += seconds
        self.bot.housekeeping()
        self.bot.flush_outbox()

    def wait_done(self, limit=20):
        for _ in range(limit * 10):
            if not self.bot.investigator.busy():
                return
            time.sleep(0.1)
            self.bot.housekeeping()
            self.bot.flush_outbox()
        self.fail("investigation did not finish")

    def ticket(self, code="BD-0001"):
        return self.store.conn.execute("SELECT * FROM tickets WHERE code=?", (code,)).fetchone()

    def admin(self):
        return [t for c, t in self.api.sent if c == ADMIN]

    def report_ticket(self, text="GRN page open aagala", t=0):
        self.bot.process_update(upd(message=gmsg(EMPLOYEE, text, t=t)))
        self.cycle()  # triage -> ticket; investigation starts in the background

    # tests
    def test_full_flow_read_only(self):
        self.report_ticket()
        self.assertTrue(self.bot.investigator.busy())
        self.wait_done()
        self.assertEqual(self.ticket()["status"], "investigated")
        call = self.inv_calls()[0]
        argv = call["argv"]
        self.assertEqual(argv[argv.index("--allowedTools") + 1], "Read,Grep,Glob")
        self.assertIn("--add-dir", argv)
        self.assertIn("CLAUDE.md", call["cwd_files"])  # runs inside the repo copy
        self.assertIn("BD-0001", call["stdin"])
        self.assertIn("GRN page open aagala", call["stdin"])
        # the code copy is read-only
        mirror = self.cfg.data_dir / "repos" / "bizdocs-V2"
        self.assertEqual((mirror / "CLAUDE.md").stat().st_mode & 0o222, 0)  # no write bits for anyone
        inv = self.store.conn.execute("SELECT * FROM investigations").fetchone()
        sha = subprocess.run(["git", "-C", str(self.origin), "rev-parse", "HEAD"],
                             capture_output=True, text=True).stdout.strip()
        self.assertEqual(inv["repo_sha"], sha)
        report = [m for m in self.admin() if m.startswith("🔎 BD-0001 investigation")]
        self.assertEqual(len(report), 1)
        self.assertIn("src/pages/GRNDetail.tsx:120-134", report[0])
        self.assertIn("SELECT id FROM grn_line_items", report[0])
        self.assertIn("No changes were made", report[0])
        self.assertTrue(any("🔎 BD-0001" in t for c, t in self.api.sent if c == GROUP))
        self.assertEqual(list((self.cfg.data_dir / "work").glob("inv-*")), [])

    def test_telegram_keeps_working_during_investigation(self):
        (self.fake_dir / "inv_mode").write_text("sleep:1.5")
        self.report_ticket()
        self.assertTrue(self.bot.investigator.busy())
        self.bot.process_update(upd(message=msg(ADMIN, ADMIN, "/status")))
        self.bot.flush_outbox()
        self.assertTrue(any("Investigations: 1 running" in m for m in self.admin()))
        self.wait_done()

    def test_unsafe_sql_dropped(self):
        for bad in ("DELETE FROM grn", "SELECT 1; DROP TABLE x", "UPDATE items SET stock=0",
                    "WITH x AS (DELETE FROM a RETURNING *) SELECT * FROM x", "select set_config('a','b',false)",
                    "SELECT rpc_post_stock_ledger_row('x')", "SELECT 1 -- ; drop", "SELECT pg_terminate_backend(1)"):
            self.assertEqual(safe_sql(bad), "", bad)
        self.assertEqual(safe_sql("SELECT id FROM grn LIMIT 5;"), "SELECT id FROM grn LIMIT 5")
        ok = "SELECT item_id, count(*) FROM stock_ledger WHERE created_at > now() - interval '7 days' GROUP BY 1"
        self.assertEqual(safe_sql(ok), ok)

    def test_unsafe_sql_not_shown_in_report(self):
        (self.fake_dir / "inv_answer.json").write_text(json.dumps(inv_answer(db_check_sql="DELETE FROM grn_line_items")))
        self.report_ticket()
        self.wait_done()
        self.assertFalse(any("DELETE" in m for m in self.admin()))

    def test_restart_mid_run_requeues(self):
        (self.fake_dir / "inv_mode").write_text("sleep:30")
        self.report_ticket()
        self.assertTrue(self.bot.investigator.busy())
        self.bot.investigator.proc.kill()
        self.bot.investigator.proc.wait()
        self.bot.investigator.proc = None
        self.make_bot()  # Sentinel restarts
        self.assertEqual(self.store.conn.execute("SELECT status FROM investigations").fetchone()[0], "queued")
        (self.fake_dir / "inv_mode").unlink()
        for _ in range(3):   # one more round if Claude was killed before it had saved the session
            self.cycle()
            self.wait_done()
        self.assertEqual(self.ticket()["status"], "investigated")

    def test_timeout_kills_retries_then_fails(self):
        (self.fake_dir / "inv_mode").write_text("sleep:30")
        self.report_ticket()
        self.cycle(61)  # past the 60 s limit -> killed, requeued for later
        self.assertFalse(self.bot.investigator.busy())
        self.assertEqual(self.store.conn.execute("SELECT status FROM investigations").fetchone()[0], "queued")
        self.cycle(1000)  # second attempt starts
        self.assertTrue(self.bot.investigator.busy())
        self.cycle(61)
        self.assertEqual(self.store.conn.execute("SELECT status FROM investigations").fetchone()[0], "failed")
        self.assertTrue(any("Investigation of BD-0001 failed" in m for m in self.admin()))

    def test_triage_waits_while_investigating(self):
        (self.fake_dir / "inv_mode").write_text("sleep:2")
        self.report_ticket()
        self.bot.process_update(upd(message=gmsg(EMPLOYEE + 1, "DC print issue", t=500)))
        self.clock.t = T0 + 900
        self.bot.housekeeping()
        self.assertIsNone(self.ticket("BD-0002"))  # second triage held back
        self.wait_done()
        self.cycle(10)
        self.assertIsNotNone(self.ticket("BD-0002"))

    def test_bad_repo_url_retries_then_fails(self):
        self.bot.investigator.mirror.url = str(Path(self.tmp.name) / "missing")
        self.report_ticket()
        self.assertEqual(self.store.conn.execute("SELECT status FROM investigations").fetchone()[0], "queued")
        self.cycle(1000)
        self.assertEqual(self.store.conn.execute("SELECT status FROM investigations").fetchone()[0], "failed")

    def test_report_and_investigate_commands(self):
        self.report_ticket()
        self.wait_done()
        self.api.sent.clear()
        self.bot.process_update(upd(message=msg(ADMIN, ADMIN, "/report bd-0001")))
        self.bot.process_update(upd(message=msg(ADMIN, ADMIN, "/investigate BD-0001")))
        self.bot.process_update(upd(message=msg(EMPLOYEE, EMPLOYEE, "/report BD-0001")))
        self.bot.flush_outbox()
        self.assertTrue(any(m.startswith("🔎 BD-0001 investigation") for m in self.admin()))
        self.assertTrue(any("queued for investigation" in m for m in self.admin()))
        self.assertFalse(any("investigation" in t for c, t in self.api.sent if c == EMPLOYEE))

    def test_long_report_split_not_truncated(self):
        long_cause = " ".join(f"Sentence number {i} about the GRN picker." for i in range(70))
        long_fix = " ".join(f"Fix step {i} keeps history intact." for i in range(80))
        (self.fake_dir / "inv_answer.json").write_text(json.dumps(inv_answer(root_cause=long_cause,
                                                                             proposed_fix=long_fix)))
        self.report_ticket()
        self.wait_done()
        parts = [m for m in self.admin() if "Sentence number" in m or "Fix step" in m or "No changes were made" in m]
        self.assertGreaterEqual(len(parts), 2)
        self.assertTrue(all(len(m) <= 3900 for m in parts))
        joined = " ".join(parts)
        self.assertIn("Sentence number 0 ", joined)
        self.assertIn("Sentence number 69 about", joined)  # nothing cut off
        self.assertIn("Fix step 79 keeps", joined)
        self.assertIn("No changes were made", parts[-1])
        self.assertIn(f"(1/{len(parts)})", parts[0])

    def test_business_change_investigated_status_kept(self):
        (self.fake_dir / "answer.json").write_text(json.dumps(answer(defect_or_change="business_change")))
        self.report_ticket()
        self.wait_done()
        self.assertEqual(self.ticket()["status"], "awaiting_owner")
        self.assertTrue(any(m.startswith("🔎 BD-0001") for m in self.admin()))


if __name__ == "__main__":
    unittest.main()
