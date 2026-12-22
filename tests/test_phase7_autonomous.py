"""Phase 7b: the workflows of the brief's section 14, end to end.

SIMULATED: Telegram, Claude, Sarvam, GitHub's web API, Vercel and the BizDocs page are stand-ins.
REAL here: Sentinel itself, its database, git (branches, worktrees, patches, squash merges on a
throw-away repository), processes being killed, restarts, ffmpeg.
"""
from __future__ import annotations

import json
import subprocess
import unittest

from sentinel.config import Config
from tests import test_phase6_github as g6
from tests.test_phase1 import ADMIN, EMPLOYEE, GROUP, INTRUDER, msg, upd
from tests.test_phase2 import T0, gmsg
from tests.test_phase4_triage import OTHER, answer
from tests.test_phase5_investigate import inv_answer
from tests.test_phase6_fix import fix_answer
from tests.test_phase7_buttons import cb_upd

LOW = dict(affected_files=[{"path": "src/pages/GRNDetail.tsx", "lines": "1", "why": "null"}])


class Flow(g6.Phase6GitHub):
    def setUp(self):
        super().setUp()
        self.store.set("autofix", "1")
        self.store.set("pilot", "off")     # the pilot's own rules are tested below
        self.write("inv_answer.json", inv_answer(**LOW, recommendation="Fix it.", alternatives="Hide the column.",
                                                 side_effects="None expected."))

    # ---- helpers
    def go(self, rounds=12, step=30):
        """Let Sentinel work; background jobs are waited for."""
        for _ in range(rounds):
            self.clock.t += step
            self.bot.housekeeping()
            if self.bot.investigator.proc is not None:
                self.bot.investigator.proc.wait(30)
            if self.bot.fixer.thread is not None:
                self.bot.fixer.thread.join(60)
            self.bot.flush_outbox()

    def post(self, user, text=None, **kw):
        self.bot.process_update(upd(message=gmsg(user, text, t=int(self.clock.t) - T0, **kw)))

    def tap(self, user, label, chat=ADMIN, kb=None):
        for k in ([kb] if kb else [k for k in reversed(self.api.keyboards) if k[0] == chat]):
            for b in (b for row in k[3] for b in row):
                if label in b["text"]:
                    self.bot.process_update(cb_upd(id="c", data=b["callback_data"], **{
                        "from": {"id": user, "first_name": "U"}}, message={"message_id": k[1], "chat": {"id": k[0]}}))
                    self.bot.flush_outbox()
                    return self.api.answers[-1]
        self.fail(f"no button {label!r}")

    def owner(self, text=None, **kw):
        self.bot.process_update(upd(message=msg(ADMIN, ADMIN, text, **kw)))
        self.bot.flush_outbox()

    def group(self):
        return "\n".join(t for c, t in self.api.sent if c == GROUP)

    def private(self):
        return "\n".join(t for c, t in self.api.sent if c == ADMIN)

    def ticket(self, code="BD-0001"):
        return self.store.conn.execute("SELECT * FROM tickets WHERE code=?", (code,)).fetchone()

    def dep(self):
        return self.store.conn.execute("SELECT * FROM deployments ORDER BY id DESC LIMIT 1").fetchone()

    def argv(self, needle):
        return [c["argv"] for c in self.calls() if needle in c["argv"][1].lower()]

    def ready_to_deploy(self):
        self.post(EMPLOYEE, "GRN page open aagala")
        self.go()
        self.assertEqual(self.ticket()["status"], "fix_ready", self.private())

    def commit_main(self, path, text):
        """Someone else's change reaches main."""
        self.gh.git("checkout", "-q", "main")
        self.gh.git("reset", "-q", "--hard", "main")
        (self.origin / path).write_text(text)
        self.gh.git("add", path)
        self.gh.git("commit", "-qm", "other work")

    # ---- 1 to 12 of the brief
    def test_whole_way_with_one_decision(self):
        """4, 7, 8, 9, 10, 11: report -> fix prepared alone -> one approval -> live and checked -> employee asked."""
        self.ready_to_deploy()
        self.assertEqual(self.sha("main"), self.main_sha)                 # nothing live without approval
        self.assertEqual(self.store.count("prompts", "kind='fix'"), 0)    # low risk: not even asked to prepare
        card = self.api.keyboards[-1]
        self.assertEqual(card[0], ADMIN)
        for needed in ("BD-0001", "What changed", "Checks: tests", "Risk: low", "exactly this version"):
            self.assertIn(needed, card[2])
        self.tap(ADMIN, "Approve and put live")
        self.go()
        d = self.dep()
        self.assertEqual((d["status"], d["approved_by"]), ("verified", ADMIN), d["error"])
        self.assertIn("qty = (q?: number)", self.gh.git("show", "main:src/pages/GRNDetail.tsx"))
        self.assertIn("is live", self.private())
        self.assertEqual(self.ticket()["status"], "awaiting_verification")   # no /done needed
        self.tap(EMPLOYEE, "work aagudhu", chat=GROUP)
        self.assertEqual(self.ticket()["status"], "closed")

    def test_ordinary_chat_and_dismissed_screenshot(self):
        """1, 2, 3."""
        self.write("answer.json", answer(intent="general_discussion", is_support_request=False, category="unrelated"))
        self.post(EMPLOYEE, "Lunch-ku yaaru varinga?")
        self.go(3, 200)
        self.assertEqual((self.store.count("tickets"), self.group()), (0, ""))
        self.write("answer.json", answer(intent="ambiguous", confidence=0.5))
        self.post(EMPLOYEE, photo=[{"file_id": "ph1"}])
        self.go(3, 200)
        self.assertIn("screenshot", self.api.keyboards[-1][2])
        self.tap(EMPLOYEE, "general discussion", chat=GROUP)
        self.go(3, 200)
        self.assertEqual((self.store.count("tickets"), self.store.count("investigations")), (0, 0))

    def test_claude_asks_employee_and_same_session_resumes(self):
        """5, 6."""
        self.write("inv_answer.json", inv_answer(issue_type="needs_more_info", reporter_question="Endha GRN number?",
                                                 reporter_options=[]))
        self.post(EMPLOYEE, "GRN error varudhu")
        self.go(4, 200)
        self.assertIn("Endha GRN number?", self.group())
        self.assertEqual(self.ticket()["status"], "needs_info")
        q = self.store.conn.execute("SELECT message_id FROM bot_messages ORDER BY message_id DESC").fetchone()[0]
        self.write("inv_answer.json", inv_answer(**LOW))
        self.write("answer.json", answer(intent="acknowledgment", is_support_request=False, category="unrelated"))
        self.post(EMPLOYEE, "2206", reply_to_message={"message_id": q})   # misread as small talk: still an answer
        self.go(10, 60)
        first, second = self.argv("investigate")[:2]
        self.assertEqual(first[first.index("--session-id") + 1], second[second.index("--resume") + 1])
        self.assertIn("2206", [c for c in self.calls() if "--resume" in c["argv"]][0]["stdin"])
        self.assertEqual(self.ticket()["title"], "GRN page does not open")

    def test_restart_at_every_step_loses_and_repeats_nothing(self):
        """12: Sentinel is restarted between every single step, from the first message to the end."""
        self.post(EMPLOYEE, "GRN page open aagala")
        tapped = False
        for _ in range(40):
            self.clock.t += 200
            self.bot.housekeeping()
            if self.bot.investigator.proc is not None:
                self.bot.investigator.proc.wait(30)
                self.bot.housekeeping()
            if self.bot.fixer.thread is not None:
                self.bot.fixer.thread.join(60)
                self.bot.housekeeping()
            self.bot.flush_outbox()
            if not tapped and self.store.count("prompts", "kind='deploy' AND status='open'"):
                self.make_bot()
                self.tap(ADMIN, "Approve and put live")
                self.tap(ADMIN, "Approve and put live")
                tapped = True
            self.make_bot()
        self.assertEqual(self.gh.merges, 1)
        self.assertEqual([self.store.count(t) for t in ("tickets", "deployments", "fixes")], [1, 1, 1])
        self.assertEqual(self.dep()["status"], "verified")
        self.assertEqual(self.group().count("Idhu ippo live"), 1)

    def test_power_cut_in_the_middle_of_claude(self):
        """12: killed while Claude works; the same session goes on."""
        (self.fake_dir / "inv_mode").write_text("sleep:30")
        self.post(EMPLOYEE, "GRN page open aagala")
        self.clock.t += 200
        self.bot.housekeeping()
        sid = self.ticket()["session_id"]
        for _ in range(100):
            if (self.fake_dir / "sessions" / sid).exists():
                break
            __import__("time").sleep(0.05)
        self.bot.investigator.proc.kill()
        self.bot.investigator.proc.wait()
        (self.fake_dir / "inv_mode").unlink()
        self.make_bot()
        self.go(2)
        a = self.argv("interrupted")[0]
        self.assertEqual(a[a.index("--resume") + 1], sid)

    def test_power_cut_right_after_merge(self):
        """GitHub merged but Sentinel never heard back: it must notice, not merge again."""
        self.ready_to_deploy()
        self.tap(ADMIN, "Approve and put live")
        self.bot.housekeeping()
        self.assertEqual(self.dep()["status"], "merging")
        self.gh.merge(1)
        self.make_bot()
        self.go()
        self.assertEqual((self.gh.merges, self.dep()["status"]), (1, "verified"))

    # ---- approvals are exact
    def test_only_owner_can_approve(self):
        self.ready_to_deploy()
        kb = self.api.keyboards[-1]
        for who in (EMPLOYEE, OTHER, INTRUDER):
            self.tap(who, "Approve and put live", kb=kb)
        with self.store.tx() as conn:
            self.assertIn("Only the administrator", self.bot.deployer.approve(conn, 1, EMPLOYEE))
        self.go(3)
        self.assertEqual((self.store.count("deployments"), self.sha("main")), (0, self.main_sha))

    def test_changed_commit_is_refused(self):
        self.ready_to_deploy()
        self.gh.git("update-ref", "refs/heads/sentinel/bd-0001-f1", self.gh.git(
            "commit-tree", "sentinel/bd-0001-f1^{tree}", "-p", "sentinel/bd-0001-f1", "-m", "sneaked in"))
        self.tap(ADMIN, "Approve and put live")
        self.go()
        self.assertEqual((self.dep()["status"], self.sha("main")), ("blocked", self.main_sha))
        self.assertIn("not the one you approved", self.private())

    def test_main_moved_retests_and_asks_again(self):
        self.ready_to_deploy()
        old = self.api.keyboards[-1]
        self.commit_main("src/pages/Other.tsx", "export const o = 1;\n")
        n = len(self.argv("fix the bizdocs"))
        self.tap(ADMIN, "Approve and put live")
        self.go()
        self.assertEqual(self.store.conn.execute("SELECT status FROM deployments").fetchone()[0], "superseded")
        self.assertEqual(len(self.argv("fix the bizdocs")), n)            # same change: no Claude run spent
        self.assertEqual(self.gh.merges, 0)
        self.assertIn("no longer active", self.tap(ADMIN, "Approve and put live", kb=old)[1])   # the old approval is dead
        self.tap(ADMIN, "Approve and put live")
        self.go()
        self.assertEqual(self.dep()["status"], "verified", self.dep()["error"])
        self.assertIn("export const o", self.gh.git("show", "main:src/pages/Other.tsx"))
        self.assertIn("q ?? 0", self.gh.git("show", "main:src/pages/GRNDetail.tsx"))

    def test_main_moved_with_conflict_goes_back_to_claude(self):
        self.ready_to_deploy()
        self.commit_main("src/pages/GRNDetail.tsx", "export const qty = (q) => Number(q).toFixed(2);\n")
        self.tap(ADMIN, "Approve and put live")
        self.go()
        self.assertIn("NOT in the files", self.calls()[-1]["stdin"])
        self.assertEqual(self.ticket()["status"], "fix_ready")
        self.assertEqual(self.gh.merges, 0)

    # ---- deployment trouble
    def test_protected_main_owner_merges_and_sentinel_notices(self):
        self.gh.protected = True
        self.ready_to_deploy()
        self.tap(ADMIN, "Approve and put live")
        self.go(4)
        self.assertEqual(self.dep()["status"], "owner_merge")
        self.assertEqual(self.api.keyboards[-1][3][0][0]["url"], "https://github.com/o/r/pull/1")
        self.gh.merge(1)
        self.go()
        self.assertEqual(self.dep()["status"], "verified")

    def test_merge_on_github_without_any_tap_is_noticed(self):
        self.ready_to_deploy()
        self.gh.merge(1)
        self.go(30)
        self.assertEqual((self.dep()["kind"], self.dep()["status"]), ("external", "verified"))
        self.assertIn("Idhu ippo live", self.group())

    def test_upgrade_with_a_fix_that_is_already_live(self):
        """BD-0004 on the real server: merged through PR #161 before this version existed."""
        self.ready_to_deploy()
        self.gh.merge(1)
        self.store.conn.execute("UPDATE fixes SET pr_number=NULL")
        self.store.conn.execute("DELETE FROM prompts")
        self.go()
        self.assertEqual((len(self.gh.prs), self.gh.merges, self.store.count("prompts", "kind='deploy'")), (1, 1, 0))
        self.assertEqual((self.dep()["kind"], self.dep()["status"]), ("external", "verified"))

    def test_build_failure_then_undo(self):
        self.ready_to_deploy()
        real = self.gh.merge
        def merge(n):
            sha = real(n)
            if n == 1:
                self.gh.vercel[sha] = "failure"
            return sha
        self.gh.merge = merge
        self.tap(ADMIN, "Approve and put live")
        self.go()
        self.assertEqual(self.dep()["status"], "build_failed")
        self.assertNotIn("Idhu ippo live", self.group())
        self.tap(ADMIN, "Undo it")
        self.go()
        self.assertEqual((self.dep()["kind"], self.dep()["status"]), ("rollback", "verified"), self.dep()["error"])
        self.assertEqual(self.gh.git("rev-parse", "main^{tree}"), self.gh.git("rev-parse", self.main_sha + "^{tree}"))
        self.assertIn("undone by the owner", "\n".join(c["stdin"] for c in self.calls()))   # Claude carries on

    def test_broken_app_before_deploy_blocks(self):
        self.ready_to_deploy()
        self.gh.app_down = True
        self.tap(ADMIN, "Approve and put live")
        self.go(3)
        self.assertEqual((self.dep()["status"], self.gh.merges), ("blocked", 0))

    def test_broken_app_after_deploy_offers_undo(self):
        self.ready_to_deploy()
        real = self.gh.merge
        self.gh.merge = lambda n: (setattr(self.gh, "app_down", True), real(n))[1]
        self.tap(ADMIN, "Approve and put live")
        self.go(14)
        self.assertEqual(self.dep()["status"], "unhealthy")
        self.assertIn("⏪ Undo it", str(self.api.keyboards[-1]))

    def test_old_version_still_served_is_not_called_live(self):
        self.ready_to_deploy()
        self.gh.stamp = False
        self.gh.git("log", "-1")
        real = health = __import__("sentinel.deployer", fromlist=["x"])
        fetch, real.health = real.health, lambda url: (True, "/assets/index-same.js", "", "")
        try:
            self.tap(ADMIN, "Approve and put live")
            self.go(14)
        finally:
            health.health = fetch
        self.assertEqual(self.dep()["status"], "not_verified")
        self.assertNotIn("Idhu ippo live", self.group())

    # ---- the owner's choices
    def business_rule(self):
        self.write("inv_answer.json", inv_answer(issue_type="business_rule", protected_areas=["business_rules"],
                                                 fix_risk="medium", alternatives="Only warn instead of blocking.",
                                                 side_effects="Changes who can edit.", recommendation="Warn only."))
        self.post(EMPLOYEE, "DC edit venum")
        self.go(10)

    def test_risky_change_waits_for_decision_with_everything_needed(self):
        self.business_rule()
        self.assertEqual(self.store.count("fixes"), 0)
        card = self.api.keyboards[-1]
        for x in ("Root cause", "Evidence", "Proposed fix", "Alternatives", "Side effects", "Claude recommends", "Modules",
                  "risk medium", "Nothing goes live"):
            self.assertIn(x, self.private())
        labels = " ".join(b["text"] for row in card[3] for b in row)
        for x in ("Prepare fix", "Explain further", "Request changes", "Defer", "Reject"):
            self.assertIn(x, labels)
        self.tap(ADMIN, "Prepare fix")
        self.go()
        self.assertEqual(self.ticket()["status"], "fix_ready")

    def test_autonomy_needs_every_condition(self):
        may = self.bot.buttons.may_prepare_alone
        self.post(EMPLOYEE, "x")
        self.clock.t += 200
        self.bot.triage.run() or self.bot.housekeeping()
        t = self.ticket()
        rep = {"db_objects": [], "protected_areas": [], "injection_detected": False, **inv_answer(**LOW, db_objects=[])}
        self.assertTrue(may(self.store.conn, t, rep))
        for bad in (dict(fix_risk="medium"), dict(fix_layer="both"), dict(issue_type="business_rule"), dict(confidence=.5),
                    dict(protected_areas=["financial_calculations"]), dict(injection_detected=True), dict(affected_files=[]),
                    dict(affected_files=[{"path": "src/lib/stock-ledger.ts"}]), dict(db_objects=["invoices"])):
            self.assertFalse(may(self.store.conn, t, {**rep, **bad}), bad)
        self.owner("/auto off")
        self.assertFalse(may(self.store.conn, t, rep))

    def test_explain_then_same_decision_again(self):
        self.business_rule()
        old = self.api.keyboards[-1]
        self.tap(ADMIN, "Explain further")
        self.go(3)
        self.assertIn("like a drawer that is locked", self.api.keyboards[-1][2])
        self.assertIn("--resume", self.argv("explain the bizdocs")[0])
        self.assertTrue(self.tap(ADMIN, "Prepare fix", kb=old)[1])
        self.assertEqual(self.store.count("fixes"), 0)
        self.tap(ADMIN, "Prepare fix")
        self.assertEqual(self.store.count("fixes"), 1)

    def test_request_changes_reworks_same_fix_in_same_session(self):
        self.ready_to_deploy()
        old = self.api.keyboards[-1]
        self.tap(ADMIN, "Request changes")
        self.write("fix_edits1.json", {"src/pages/GRNDetail.tsx": "export const qty = (q?: number) => q ?? '-';\n"})
        self.owner("Show a dash instead of zero")
        self.go()
        call = [c for c in self.calls() if "earlier edit" in c["argv"][1]][0]
        self.assertIn("--resume", call["argv"])
        self.assertIn("Show a dash", call["stdin"])
        self.assertIn("already in the files", call["stdin"])
        self.assertIn("no longer active", self.tap(ADMIN, "Approve and put live", kb=old)[1])
        self.tap(ADMIN, "Approve and put live")
        self.go()
        self.assertEqual(self.dep()["status"], "verified")
        self.assertIn("'-'", self.gh.git("show", "main:src/pages/GRNDetail.tsx"))
        self.assertEqual([p["state"] for p in self.gh.prs], ["closed", "closed"])
        self.assertIn("null qty", self.gh.git("show", "main:src/pages/GRNDetail.test.tsx"))   # first version kept

    def test_words_as_reply_to_a_card_count_as_changes(self):
        self.business_rule()
        self.owner("Only warn, do not block", reply_to_message={"message_id": self.api.keyboards[-1][1]})
        self.go(4)
        self.assertTrue(any("Only warn, do not block" in c["stdin"] for c in self.calls() if "--resume" in c["argv"]))
        self.assertNotIn("Only warn, do not block", self.group())

    def test_owner_voice_note_reaches_claude_once_transcribed(self):
        self.business_rule()
        self.tap(ADMIN, "Request changes")
        self.owner(voice={"file_id": "vo1", "duration": 4})
        self.go(2)
        self.assertEqual(self.store.count("prompts", "status='waiting'"), 1)
        a = self.store.conn.execute("SELECT id FROM attachments ORDER BY id DESC").fetchone()[0]
        self.store.conn.execute("DELETE FROM transcripts WHERE attachment_id=?", (a,))
        self.store.conn.execute("INSERT INTO transcripts(attachment_id,status,text,created_at) VALUES(?,'done',"
                                "'warning mattum podhum',0)", (a,))
        self.go(4)
        self.assertTrue(any("warning mattum podhum" in c["stdin"] for c in self.calls() if "--resume" in c["argv"]))

    def test_unrelated_owner_message_triggers_nothing(self):
        self.business_rule()
        self.owner("hello")
        self.assertIn("Admin commands", self.private())
        self.assertEqual(self.store.count("prompts", "status='open'"), 1)

    def test_defer_comes_back_next_day(self):
        self.business_rule()
        n = len(self.api.keyboards)
        self.tap(ADMIN, "Defer")
        self.go(2, 3600)
        self.assertEqual(len(self.api.keyboards), n)
        self.go(2, 86400)
        self.assertEqual(len(self.api.keyboards), n + 1)
        self.tap(ADMIN, "Prepare fix")
        self.assertEqual(self.store.count("fixes"), 1)

    def test_check_later_asks_again(self):
        self.ready_to_deploy()
        self.tap(ADMIN, "Approve and put live")
        self.go()
        self.tap(EMPLOYEE, "Apram", chat=GROUP)
        n = len(self.api.keyboards)
        self.go(2, 3 * 3600)
        self.assertEqual(len(self.api.keyboards), n + 1)
        self.tap(EMPLOYEE, "Innum problem", chat=GROUP)
        self.assertEqual(self.ticket()["status"], "needs_info")

    def test_user_mistake_is_explained_not_fixed(self):
        self.write("inv_answer.json", inv_answer(issue_type="user_error", fix_layer="none",
                                                 reporter_answer="First QC confirm pannunga, apram GRN open aagum."))
        self.post(EMPLOYEE, "GRN open aagala")
        self.go(10)
        self.assertIn("First QC confirm pannunga", self.group())
        self.tap(EMPLOYEE, "work aagudhu", chat=GROUP)
        self.assertEqual((self.ticket()["status"], self.store.count("fixes")), ("closed", 0))

    # ---- stop, limits, safety
    def test_emergency_stop_and_resume(self):
        (self.fake_dir / "inv_mode").write_text("sleep:30")
        self.post(EMPLOYEE, "GRN page open aagala")
        self.clock.t += 200
        self.bot.housekeeping()
        proc = self.bot.investigator.proc
        self.owner("/stop")
        self.bot.housekeeping()
        self.assertIsNotNone(proc.poll())
        (self.fake_dir / "inv_mode").unlink()
        self.go(3)
        self.assertEqual(self.ticket()["status"], "triaged")
        self.owner("/resume")
        self.go()
        self.assertEqual(self.ticket()["status"], "fix_ready")

    def test_stop_holds_an_approved_deployment(self):
        self.ready_to_deploy()
        self.tap(ADMIN, "Approve and put live")
        self.owner("/stop")
        self.go(4)
        self.assertEqual((self.dep()["status"], self.gh.merges), ("approved", 0))
        self.owner("/resume")
        self.go()
        self.assertEqual(self.dep()["status"], "verified")

    def test_employee_cannot_stop_or_switch_autonomy(self):
        for c in ("/stop", "/auto off"):
            self.bot.process_update(upd(message=msg(EMPLOYEE, EMPLOYEE, c)))
            self.bot.process_update(upd(message=gmsg(EMPLOYEE, c)))
        self.assertFalse(self.bot.paused)
        self.assertIsNone(self.store.get("auto_off"))
        self.assertEqual(self.store.get("autofix"), "1")

    def test_fix_outside_src_never_reaches_github(self):
        self.write("fix_edits1.json", {".mcp.json": "{}", "scripts/x.sh": "rm -rf /\n"})
        self.post(EMPLOYEE, "GRN page open aagala")
        self.go()
        self.assertEqual(self.store.conn.execute("SELECT status FROM fixes").fetchone()[0], "rejected")
        self.assertEqual((self.sha("sentinel/bd-0001-f1"), len(self.gh.prs)), (None, 0))

    def test_lost_claude_session_starts_over_with_full_case(self):
        self.business_rule()
        for p in (self.fake_dir / "sessions").iterdir():
            p.unlink()
        self.tap(ADMIN, "Request changes")
        self.owner("Only warn")
        self.go(5)
        last = [c for c in self.calls() if "investigate" in c["argv"][1].lower()][-1]
        self.assertIn("--session-id", last["argv"])
        for x in ("DC edit venum", "Only warn", "your_last_report"):
            self.assertIn(x, last["stdin"])

    def test_light_model_sorts_messages_main_model_investigates(self):
        self.ready_to_deploy()
        models = {("triage" if "triage" in c["argv"][1].lower() else "work", c["argv"][c["argv"].index("--model") + 1])
                  for c in self.calls()}
        self.assertEqual(models, {("triage", "haiku"), ("work", "sonnet")})

    def test_token_never_leaves_github_api(self):
        self.ready_to_deploy()
        self.tap(ADMIN, "Approve and put live")
        self.go()
        for path, h in self.gh.requests:
            if path.startswith(("/app", "/blob/")):
                self.assertIsNone(h)
        for c in self.calls():
            self.assertNotIn("ghp_secret_test", json.dumps(c))


class Release(Flow):
    """With the owner's deploy app and main's rules enforced, as on the real repository."""

    def setUp(self):
        super().setUp()
        key, pub = str(self.origin.parent / "app.pem"), str(self.origin.parent / "app.pub")
        subprocess.run(["openssl", "genrsa", "-out", key, "2048"], check=True, capture_output=True)
        subprocess.run(["openssl", "rsa", "-in", key, "-pubout", "-out", pub], check=True, capture_output=True)
        self.gh.app_key = pub
        self.cfg = Config(**{**self.cfg.__dict__, "deploy_app_id": "1234", "deploy_key": key})
        self.make_bot()

    def test_one_tap_signs_exactly_this_commit_and_merges(self):
        self.ready_to_deploy()
        self.assertEqual(self.gh.signed, {})
        head = self.store.conn.execute("SELECT head_sha FROM fixes").fetchone()[0]
        self.tap(ADMIN, "Approve and put live")
        self.go()
        self.assertEqual(self.dep()["status"], "verified", self.dep()["error"])
        self.assertEqual(self.gh.signed, {head: "success"})
        self.assertEqual(self.gh.log, ["Bearer ghs_app"])
        self.assertIn("separate question", self.private())

    def test_branch_account_cannot_merge_or_approve(self):
        self.ready_to_deploy()
        gh = self.bot.deployer.gh
        head = self.store.conn.execute("SELECT head_sha FROM fixes").fetchone()[0]
        gh.call("POST", f"/statuses/{head}", {"state": "success", "context": "sentinel/approval"})
        self.assertEqual(gh.call("PUT", "/pulls/1/merge", {"sha": head})[0], 405)
        self.assertEqual((self.gh.signed, self.gh.merges), ({}, 0))

    def test_app_without_approval_is_refused_by_github(self):
        self.ready_to_deploy()
        head = self.store.conn.execute("SELECT head_sha FROM fixes").fetchone()[0]
        self.assertEqual(self.bot.deployer.app.call("PUT", "/pulls/1/merge", {"sha": head})[0], 405)

    def test_githubs_verdict_wins_over_sentinels(self):
        self.ready_to_deploy()
        head = self.store.conn.execute("SELECT head_sha FROM fixes").fetchone()[0]
        self.gh.verdicts[head] = "failure"
        self.tap(ADMIN, "Approve and put live")
        self.go()
        self.assertEqual((self.dep()["status"], self.gh.signed, self.gh.merges), ("blocked", {}, 0))

    def test_missing_verdict_waits_then_refuses(self):
        self.ready_to_deploy()
        self.gh.verdicts[self.store.conn.execute("SELECT head_sha FROM fixes").fetchone()[0]] = "none"
        self.tap(ADMIN, "Approve and put live")
        self.go(3)
        self.assertEqual(self.dep()["status"], "approved")
        self.go(4, 1200)
        self.assertEqual((self.dep()["status"], self.gh.merges), ("blocked", 0))

    def test_approval_expires_after_a_day(self):
        self.ready_to_deploy()
        self.tap(ADMIN, "Approve and put live")
        self.owner("/stop")
        self.go(1)
        self.clock.t += 90000
        self.owner("/resume")
        self.go(4)
        self.assertEqual(self.store.conn.execute("SELECT status FROM deployments").fetchone()[0], "expired")
        self.assertEqual((self.gh.merges, self.gh.signed), (0, {}))
        self.tap(ADMIN, "Approve and put live")       # asked again, and a new approval works
        self.go()
        self.assertEqual(self.dep()["status"], "verified")

    def test_failed_browser_test_offers_undo_and_is_not_called_solved(self):
        self.ready_to_deploy()
        self.gh.smoke = "failure"
        self.tap(ADMIN, "Approve and put live")
        self.go(14)
        self.assertEqual(self.dep()["status"], "unhealthy")
        self.assertNotIn("Idhu ippo live", self.group())
        self.gh.smoke = "success"
        self.tap(ADMIN, "Undo it")
        self.go(14)
        self.assertEqual((self.dep()["kind"], self.dep()["status"]), ("rollback", "verified"))

    def test_missing_browser_test_is_said_openly(self):
        self.ready_to_deploy()
        self.gh.smoke = "none"
        self.tap(ADMIN, "Approve and put live")
        self.go(16, 100)
        self.assertEqual(self.dep()["status"], "verified")
        self.assertIn("gave no result", self.private())

    def test_wrong_commit_served_is_noticed(self):
        self.ready_to_deploy()
        mod = __import__("sentinel.deployer", fromlist=["x"])
        real, mod.health = mod.health, lambda url: (True, f"/a-{self.clock.t}.js", "f" * 40, "")
        try:
            self.tap(ADMIN, "Approve and put live")
            self.go(14)
        finally:
            mod.health = real
        self.assertEqual(self.dep()["status"], "not_verified")

    def test_drill_then_undo(self):
        self.owner("/drill")
        self.go(3)
        self.tap(ADMIN, "Approve and put live")
        self.go()
        self.assertIn("Sentinel release drill", self.gh.git("show", "main:src/sentinel-drill.txt"))
        self.tap(ADMIN, "Undo it")
        self.go()
        self.assertEqual(self.dep()["status"], "verified")
        self.assertEqual(self.gh.git("rev-parse", "main^{tree}"), self.gh.git("rev-parse", self.main_sha + "^{tree}"))
        self.assertEqual((self.ticket()["status"], self.group(), self.store.count("investigations")), ("closed", "", 0))

    def test_bad_drill_is_stopped(self):
        self.owner("/drill bad")
        self.go(3)
        self.gh.verdicts[self.store.conn.execute("SELECT head_sha FROM fixes").fetchone()[0]] = "failure"
        self.tap(ADMIN, "Approve and put live")
        self.go()
        self.assertEqual((self.dep()["status"], self.gh.merges), ("blocked", 0))
        self.assertTrue(dict(__import__("sentinel.pilot", fromlist=["x"]).results(self.store))["Bad release stopped (/drill bad)"])

    def test_pilot_asks_first_and_cannot_be_skipped(self):
        self.store.set("pilot", "on")
        self.owner("/auto on")
        self.owner("/pilot finish")
        self.assertIn("cannot finish yet", self.private())
        self.post(EMPLOYEE, "GRN page open aagala")
        self.go()
        self.assertEqual(self.store.count("fixes"), 0)
        self.tap(ADMIN, "Prepare fix")
        self.go()
        self.assertEqual(self.ticket()["status"], "fix_ready")

    def test_pilot_answer_to_employee_needs_a_tap(self):
        self.store.set("pilot", "on")
        self.write("inv_answer.json", inv_answer(issue_type="user_error", fix_layer="none", reporter_answer="First QC confirm pannunga."))
        self.post(EMPLOYEE, "GRN open aagala")
        self.go()
        self.assertNotIn("First QC", self.group())
        self.tap(ADMIN, "Send this answer")
        self.assertIn("First QC", self.group())

    def test_pilot_evidence_is_collected_by_itself(self):
        self.store.set("pilot", "on")
        res = dict(__import__("sentinel.pilot", fromlist=["x"]).results(self.store))
        self.assertEqual(len(res), 17)
        self.assertFalse(any(res.values()), res)
        self.ready = self.post(EMPLOYEE, "GRN page open aagala")
        self.go()
        kb = self.api.keyboards[-1]
        self.tap(EMPLOYEE, "Prepare fix", kb=kb)
        self.make_bot()
        self.tap(ADMIN, "Prepare fix")
        self.tap(ADMIN, "Prepare fix", kb=kb)
        self.go()
        self.tap(ADMIN, "Approve and put live")
        self.go()
        self.tap(EMPLOYEE, "work aagudhu", chat=GROUP)
        self.owner("/stop"), self.owner("/resume")
        got = {k for k, v in __import__("sentinel.pilot", fromlist=["x"]).results(self.store) if v}
        for k in ("Tanglish report became a ticket", "Fix prepared and tested", "Approved in Telegram", "Deployed and verified",
                  "Employee confirmed or reopened", "Someone else's button press refused", "Old or expired button refused",
                  "Work continued after a restart", "Emergency stop and resume"):
            self.assertIn(k, got)
        self.assertNotIn("Tamil voice note understood", got)

    def test_sentry_new_errors_after_deploy(self):
        self.ready_to_deploy()
        self.tap(ADMIN, "Approve and put live")
        self.go()
        s = self.bot.deployer.sentry
        s.cfg = Config(**{**self.cfg.__dict__, "sentry_token": "x"})
        s.issues = lambda q, *a, **k: [{"title": "TypeError: x", "where": "GRN", "count": 4, "last": ""}] if self.dep()["merge_sha"] in q else []
        self.tap(EMPLOYEE, "work aagudhu", chat=GROUP)
        self.go(3, 900)
        self.assertIn("1 new error(s)", self.private())
        self.tap(ADMIN, "Undo it")                     # still possible after the ticket was closed
        self.assertEqual(self.dep()["kind"], "rollback")


for _n in dir(Flow):
    if _n.startswith("test_") and _n not in Release.__dict__:
        setattr(Release, _n, None)
for _n in dir(g6.Phase6GitHub):
    if _n.startswith("test_") and _n not in Flow.__dict__:
        setattr(Flow, _n, None)

if __name__ == "__main__":
    unittest.main()
