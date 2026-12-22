"""Phase 7a tests: conversational intake and inline buttons."""
from __future__ import annotations

import json
import unittest

from tests.test_phase1 import ADMIN, EMPLOYEE, GROUP, INTRUDER, msg, upd
from tests.test_phase2 import gmsg
from tests.test_phase4_triage import OTHER, Phase4 as _Base, answer
from tests.test_phase5_investigate import inv_answer

_cb = [0]


def cb_upd(**cq):
    return upd(cq, kind="callback_query")


class _Helpers(_Base):
    def tap(self, user, label, chat=GROUP, kb=None):
        """Tap a button by its label on the newest keyboard that has it (or on a saved one)."""
        kbs = [kb] if kb else [k for k in reversed(self.api.keyboards) if k[0] == chat]
        for k in kbs:
            for b in (b for row in k[3] for b in row):
                if label in b["text"]:
                    _cb[0] += 1
                    self.bot.process_update(cb_upd(id=f"cb{_cb[0]}",
                                                message={"message_id": k[1], "chat": {"id": k[0]}},
                                                data=b["callback_data"], **{"from": {"id": user, "first_name": f"U{user}"}}))
                    self.bot.flush_outbox()
                    return self.api.answers[-1]
        self.fail(f"no button {label!r} in {self.api.keyboards}")

    def say(self, user, text, a=None, **kw):
        if a is not None:
            self.set_answer(a)
        self.post(gmsg(user, text, t=int(self.clock.t) - 1765700000, **kw))
        self.settle(400)

    def admin(self, text):
        self.bot.process_update(upd(message=msg(ADMIN, ADMIN, text)))
        self.bot.flush_outbox()

    def events(self, code="BD-0001"):
        return [r[0] for r in self.store.conn.execute(
            "SELECT e.event FROM ticket_events e JOIN tickets t ON t.id=e.ticket_id WHERE t.code=?", (code,))]

    def investigated(self, code="BD-0001", **over):
        """Pretend an investigation of the ticket finished."""
        t = self.ticket(code)
        self.store.conn.execute("DELETE FROM investigations WHERE ticket_id=? AND status='queued'", (t["id"],))
        cur = self.store.conn.execute("INSERT INTO investigations(ticket_id,status,created_at,repo_sha) VALUES(?,?,?,?)",
                                      (t["id"], "running", self.clock.t, "abc1234"))
        row = self.store.conn.execute("SELECT * FROM investigations WHERE id=?", (cur.lastrowid,)).fetchone()
        with self.store.tx() as conn:
            self.bot.investigator._apply(conn, row, {"output": inv_answer(**over)})
        self.bot.flush_outbox()


AMBIG = dict(intent="ambiguous", is_support_request=True, confidence=0.5)


class Intake(_Helpers):
    def test_unclear_screenshot_asks_then_new_issue(self):
        self.say(EMPLOYEE, None, answer(**AMBIG), photo=[{"file_id": "ph1"}])
        self.assertEqual(self.store.count("tickets"), 0)
        self.assertIn("screenshot", self.api.keyboards[-1][2])
        self.set_answer(answer(intent="new_issue"))
        self.tap(EMPLOYEE, "pudhu issue")
        self.settle()
        self.assertEqual(self.ticket()["status"], "triaged")
        self.assertIn("answered: Aama, pudhu issue", self.calls()[-1]["stdin"])
        self.assertIn("✔️ Aama, pudhu issue", self.api.edits[0][2])

    def test_general_answer_creates_nothing(self):
        self.say(EMPLOYEE, "idhu paarunga", answer(**AMBIG))
        self.tap(EMPLOYEE, "general discussion")
        self.settle()
        self.assertEqual(self.store.count("tickets"), 0)
        self.assertEqual([c["argv"][c["argv"].index("--model") + 1] for c in self.calls()], ["haiku", "sonnet"])

    def test_confirmed_issue_that_claude_still_doubts_asks_for_details(self):
        self.say(EMPLOYEE, "idhu paarunga", answer(**AMBIG))
        self.tap(EMPLOYEE, "pudhu issue")
        self.settle()
        self.assertEqual(self.ticket()["status"], "needs_info")
        self.assertEqual(self.store.count("investigations"), 0)

    def test_low_confidence_is_asked_not_logged(self):
        self.say(EMPLOYEE, "stock?", answer(confidence=0.2))
        self.assertEqual(self.store.count("tickets"), 0)
        self.assertEqual(self.store.count("prompts", "kind='intake'"), 1)

    def test_unclear_is_asked_only_once(self):
        self.say(EMPLOYEE, "idhu", answer(**AMBIG))
        q = self.api.keyboards[-1][1]
        self.say(EMPLOYEE, "hmm", reply_to_message={"message_id": q})
        self.assertEqual(self.store.count("prompts"), 1)

    def test_update_existing_via_picker(self):
        self.say(EMPLOYEE, "GRN open aagala", answer())
        self.say(OTHER, "idhu paarunga", answer(**AMBIG))
        self.tap(OTHER, "Already sonna")
        self.set_answer(answer(intent="additional_evidence"))
        self.tap(OTHER, "BD-0001")
        self.settle()
        self.assertEqual(self.store.count("tickets"), 1)
        self.assertIn("idhu paarunga", self.calls()[-1]["stdin"])
        self.assertIn("GRN open aagala", self.calls()[-1]["stdin"])
        self.assertTrue(any("BD-0001-la add" in m for m in self.group_msgs()))

    def test_follow_up_joins_named_ticket(self):
        self.say(EMPLOYEE, "GRN open aagala", answer())
        self.say(OTHER, "andha GRN 2206 dhaan", answer(intent="follow_up", related_ticket="BD-0001"))
        self.settle()
        self.assertEqual(self.store.count("tickets"), 1)
        self.assertEqual(self.store.count("threads", "status='merged'"), 1)

    def test_follow_up_without_ticket_asks_which(self):
        self.say(EMPLOYEE, "GRN open aagala", answer())
        self.say(OTHER, "adhe problem innum", answer(intent="follow_up"))
        self.assertIn("endha issue", self.api.keyboards[-1][2])
        self.assertEqual(self.store.count("tickets"), 1)

    def test_thanks_reply_does_not_change_ticket(self):
        self.say(EMPLOYEE, "GRN open aagala", answer())
        mid = self.store.conn.execute("SELECT message_id FROM bot_messages LIMIT 1").fetchone()[0]
        n = len(self.group_msgs())
        self.say(EMPLOYEE, "ok thanks", answer(intent="acknowledgment", is_support_request=False,
                                               category="unrelated", title="Thanks"),
                 reply_to_message={"message_id": mid})
        self.assertEqual(self.ticket()["title"], "GRN page does not open")
        self.assertEqual(len(self.group_msgs()), n)

    def test_plain_ok_costs_no_claude_run(self):
        for t in ("ok", "Thanks sir 🙏", "👍", "சரி", "Good morning all"):
            self.say(EMPLOYEE, t)
        self.assertEqual(self.calls(), [])
        self.say(EMPLOYEE, "ok but stock wrong")
        self.assertEqual(len(self.calls()), 1)

    def test_surrounding_chat_is_given_and_masked(self):
        self.say(OTHER, "GRN 2206 screen paathiya, call 9840950950", answer(intent="general_discussion"))
        self.say(EMPLOYEE, "aama adhu varala", answer())
        ctx = self.calls()[-1]["stdin"].split("<recent_group_chat>")[1]
        self.assertIn("GRN 2206 screen", ctx)
        self.assertNotIn("9840950950", ctx)
        self.assertNotIn(f"U{OTHER}", ctx)

    def test_explanation_without_ticket_is_silent(self):
        self.say(EMPLOYEE, "adhu apdi dhaan work aagum", answer(intent="expected_behaviour"))
        self.assertEqual((self.store.count("tickets"), self.group_msgs()), (0, []))

    def test_explanation_of_ticket_goes_to_owner(self):
        self.say(EMPLOYEE, "GRN open aagala", answer())
        self.say(OTHER, "QC mudiyaama open aagadhu", answer(intent="expected_behaviour", related_ticket="BD-0001"))
        self.assertIn("explained_as_expected", self.events())
        self.tap(ADMIN, "Close it", chat=ADMIN)
        self.assertEqual(self.ticket()["status"], "closed")


class ButtonRules(_Helpers):
    def ask(self):
        self.say(EMPLOYEE, "error varudhu", answer(needs_clarification=True, clarification_question="Eppo varudhu?",
                                                   clarification_options=["Always", "Sometimes"]))
        return self.api.keyboards[-1]

    def test_only_the_asked_person_or_owner(self):
        self.ask()
        self.assertTrue(self.tap(INTRUDER, "Always")[2])
        self.assertEqual(self.store.count("prompts", "status='open'"), 1)
        self.set_answer(answer())
        self.tap(ADMIN, "Always")
        self.settle()
        self.assertEqual(self.ticket()["status"], "triaged")

    def test_second_tap_changes_nothing(self):
        kb = self.ask()
        self.tap(EMPLOYEE, "Always", kb=kb)
        self.tap(EMPLOYEE, "Sometimes", kb=kb)
        p = self.store.conn.execute("SELECT answer_label FROM prompts").fetchone()
        self.assertEqual(p[0], "Always")
        self.assertEqual(self.events().count("button"), 1)
        self.assertEqual(len(self.api.edits), 1)

    def test_typed_reply_retires_the_buttons(self):
        kb = self.ask()
        self.say(EMPLOYEE, "GRN 2206 mattum", answer(), reply_to_message={"message_id": kb[1]})
        self.assertEqual(self.ticket()["status"], "triaged")
        self.assertTrue(self.tap(EMPLOYEE, "Always", kb=kb)[2])
        self.assertEqual(self.store.conn.execute("SELECT status FROM prompts").fetchone()[0], "stale")

    def test_something_else_keeps_question_open(self):
        self.ask()
        self.assertIn("reply", self.tap(EMPLOYEE, "Vera")[1])
        self.assertEqual(self.store.count("prompts", "status='open'"), 1)

    def test_forged_and_foreign_data_ignored(self):
        kb = self.ask()
        data = kb[3][0][0]["callback_data"]
        pid, tok = data.split(":")[1:3]
        for chat, d in ((GROUP, f"p:{pid}:deadbeef:0"), (OTHER, data), (GROUP, "junk"), (GROUP, f"p:{pid}:{tok}:99"),
                        (GROUP, "p:²:x:0")):
            self.bot.process_update(cb_upd(id="x", message={"message_id": 1, "chat": {"id": chat}},
                                        data=d, **{"from": {"id": EMPLOYEE}}))
        self.assertEqual(self.store.count("prompts", "status='open'"), 1)
        self.assertEqual(self.store.count("audit_log", "event='update_error'"), 0)

    def test_expires_after_a_week(self):
        kb = self.ask()
        self.settle(8 * 86400)
        self.assertTrue(self.tap(EMPLOYEE, "Always", kb=kb)[2])

    def test_callback_data_fits_telegram_limit(self):
        for _, _, _, rows in [self.ask()]:
            for b in (b for r in rows for b in r):
                self.assertLessEqual(len(b["callback_data"].encode()), 64)

    def test_open_question_does_not_block_others(self):
        self.ask()
        self.say(OTHER, "DC print varala", answer(title="DC print missing"))
        self.assertEqual(self.ticket("BD-0002")["status"], "triaged")

    def test_question_answered_before_sending_is_not_posted(self):
        self.api.offline = True
        self.set_answer(answer(needs_clarification=True, clarification_question="Eppo?",
                               clarification_options=["A", "B"]))
        self.post(gmsg(EMPLOYEE, "error varudhu"))
        self.clock.t += 400
        self.bot.housekeeping()
        with self.store.tx() as conn:
            self.bot.buttons.retire(conn, "1=1", ())
        self.api.offline = False
        self.bot.flush_outbox()
        self.assertEqual(self.api.keyboards, [])


class Lifecycle(_Helpers):
    def live(self):
        self.say(EMPLOYEE, "GRN open aagala", answer())
        self.admin("/done BD-0001")
        return self.api.keyboards[-1]

    def test_reporter_confirms_by_button(self):
        self.live()
        self.assertEqual(self.ticket()["status"], "awaiting_verification")
        self.assertTrue(self.tap(OTHER, "work aagudhu")[2])
        self.tap(EMPLOYEE, "work aagudhu")
        t = self.ticket()
        self.assertEqual((t["status"], t["resolution"]), ("closed", "resolved"))
        self.assertIn("verified", self.events())

    def test_reporter_confirms_by_text(self):
        kb = self.live()
        self.say(EMPLOYEE, "ippo super", answer(intent="resolution_confirmation", related_ticket="BD-0001"))
        self.assertEqual(self.ticket()["status"], "closed")
        self.assertTrue(self.tap(EMPLOYEE, "Innum", kb=kb)[2])

    def test_someone_else_confirming_needs_owner(self):
        self.live()
        self.say(OTHER, "enakku work aagudhu", answer(intent="resolution_confirmation", related_ticket="BD-0001"))
        self.assertEqual(self.ticket()["status"], "awaiting_verification")
        self.tap(ADMIN, "Keep open", chat=ADMIN)
        self.assertEqual(self.ticket()["status"], "awaiting_verification")

    def test_still_broken_asks_then_rechecks(self):
        self.say(EMPLOYEE, "GRN open aagala", answer())
        self.investigated()
        self.admin("/done BD-0001")
        kb = self.api.keyboards[-1]
        self.tap(EMPLOYEE, "Innum problem")
        self.assertEqual(self.ticket()["status"], "needs_info")
        self.say(EMPLOYEE, "GRN 2206 innum error", answer(intent="clarification"),
                 reply_to_message={"message_id": kb[1]})
        self.assertEqual(self.ticket()["status"], "triaged")
        self.assertEqual(self.store.count("investigations", "status='queued'"), 1)

    def test_recurring_issue_reopens_closed_ticket(self):
        self.live()
        self.tap(EMPLOYEE, "work aagudhu")
        self.say(OTHER, "marubadiyum GRN open aagala", answer(intent="recurring_issue", related_ticket="BD-0001"))
        self.assertIn("BD-0001: GRN page", self.calls()[-1]["stdin"].split("<recently_resolved>")[-1])
        self.settle()
        self.assertEqual(self.store.count("tickets"), 1)
        self.assertEqual(self.ticket()["status"], "triaged")
        self.assertIn("reopened", self.events())

    def test_employees_cannot_use_owner_commands(self):
        self.say(EMPLOYEE, "GRN open aagala", answer())
        for c in ("/done BD-0001", "/close BD-0001"):
            self.bot.process_update(upd(message=msg(EMPLOYEE, EMPLOYEE, c)))
            self.bot.process_update(upd(message=gmsg(EMPLOYEE, c)))
        self.assertEqual(self.ticket()["status"], "triaged")


class OwnerButtons(_Helpers):
    CHANGE = dict(defect_or_change="business_change", category="feature_request", intent="feature_request")

    def test_business_change_approve_and_not_asked_again(self):
        self.say(EMPLOYEE, "DC edit venum", answer(**self.CHANGE))
        self.tap(ADMIN, "Go ahead", chat=ADMIN)
        self.assertEqual(self.ticket()["status"], "triaged")
        mid = self.store.conn.execute("SELECT message_id FROM bot_messages LIMIT 1").fetchone()[0]
        self.say(EMPLOYEE, "DC-1087 mari", answer(**{**self.CHANGE, "intent": "clarification"}),
                 reply_to_message={"message_id": mid})
        self.assertEqual(self.ticket()["status"], "triaged")

    def test_business_change_reject_tells_group(self):
        self.say(EMPLOYEE, "DC edit venum", answer(**self.CHANGE))
        self.tap(ADMIN, "Don't change", chat=ADMIN)
        self.assertEqual(self.ticket()["resolution"], "rejected")
        self.assertTrue(any("maatha vendam" in m for m in self.group_msgs()))
        self.bot.investigator.queue_new()
        self.assertEqual(self.store.count("investigations", "status='queued'"), 0)

    def test_prepare_fix_button_queues_one_fix(self):
        self.say(EMPLOYEE, "GRN open aagala", answer())
        self.investigated()
        kb = self.api.keyboards[-1]
        real, calls = self.bot.fixer.request, []

        def fake(conn, code):
            calls.append(code)
            if len(calls) == 1:
                return "Fixes need a GitHub token first"
            conn.execute("INSERT INTO fixes(ticket_id,status,created_at) VALUES(1,'queued',0)")
            return "queued"
        self.bot.fixer.request = fake
        self.assertIn("token", self.tap(ADMIN, "Prepare fix", kb=kb)[1])   # refused: button stays
        self.tap(ADMIN, "Prepare fix", kb=kb)
        self.tap(ADMIN, "Prepare fix", kb=kb)
        self.assertEqual((len(calls), self.store.count("fixes")), (2, 1))
        self.bot.fixer.request = real

    def test_fix_button_dies_when_reinvestigated(self):
        self.say(EMPLOYEE, "GRN open aagala", answer())
        self.investigated()
        kb = self.api.keyboards[-1]
        self.investigated(fix_layer="database")
        self.assertTrue(self.tap(ADMIN, "Prepare fix", kb=kb)[2])
        self.assertEqual(self.store.count("fixes"), 0)

    def test_no_fix_button_for_database_or_user_error(self):
        self.say(EMPLOYEE, "GRN open aagala", answer())
        self.investigated(fix_layer="database")
        self.investigated(issue_type="user_error", fix_layer="none")
        self.assertEqual(self.store.count("prompts", "kind='fix'"), 0)

    def test_closed_ticket_gets_no_group_post_from_late_investigation(self):
        self.say(EMPLOYEE, "GRN open aagala", answer())
        self.admin("/close BD-0001")
        n = len(self.group_msgs())
        self.investigated()
        self.assertEqual(len(self.group_msgs()), n)
        self.assertEqual(self.ticket()["status"], "closed")


for _c in (Intake, ButtonRules, Lifecycle, OwnerButtons):   # do not re-run the inherited phase 4 tests
    for _n in dir(_Base):
        if _n.startswith("test_") and _n not in _c.__dict__:
            setattr(_c, _n, None)
del _Base, _Helpers, _c

if __name__ == "__main__":
    unittest.main()
