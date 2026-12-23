"""The owner's everyday buttons, keywords and Menu list."""
from __future__ import annotations

import unittest

from sentinel import menu
from tests.test_phase1 import ADMIN, EMPLOYEE, GROUP, INTRUDER, msg, upd
from tests.test_phase4_triage import answer
from tests import test_phase7_buttons as b7


class Menu(b7.Intake):
    def last(self):
        return [t for c, t in self.api.sent if c == ADMIN][-1]

    def case(self):
        self.say(EMPLOYEE, "GRN open aagala", answer())
        self.investigated()

    def test_every_button_and_menu_entry_works(self):
        for label, cmd in menu.BUTTONS:
            self.admin(label)
            self.assertNotEqual(self.last(), menu.HELP if cmd != "help" else "", label)
            self.assertEqual([b["text"] for row in self.api.menus[-1][2] for b in row], [t for t, _ in menu.BUTTONS])
        for cmd, desc in menu.COMMANDS:
            self.assertRegex(cmd, r"^[a-z]{1,32}$")
            self.assertTrue(3 <= len(desc) <= 256)
            self.admin("/" + cmd)
            if cmd != "help":
                self.assertNotEqual(self.last(), menu.HELP, cmd)

    def test_stop_and_resume_by_button_and_word(self):
        self.admin("🛑 Stop")
        self.assertTrue(self.bot.paused)
        self.assertEqual(self.store.count("audit_log", "event='emergency_stop'"), 1)
        self.admin("What needs me?")
        self.assertIn("I am stopped", self.last())
        self.admin("▶ Resume")     # some phones drop the emoji's invisible second half
        self.assertFalse(self.bot.paused)
        self.admin("stop!")
        self.assertTrue(self.bot.paused)

    def test_nobody_else_can_use_them(self):
        self.api.menus.clear()
        self.bot.process_update(upd(message=msg(INTRUDER, INTRUDER, "🛑 Stop")))
        self.bot.process_update(upd(message=msg(EMPLOYEE, EMPLOYEE, "/needs")))
        self.say(EMPLOYEE, "stop", answer(intent="unrelated", is_support_request=False))
        self.bot.flush_outbox()
        self.assertFalse(self.bot.paused)
        self.assertEqual(self.api.menus, [])

    def test_words_in_the_group_are_never_commands(self):
        self.bot.process_update(upd(message=msg(GROUP, ADMIN, "stop")))
        self.assertFalse(self.bot.paused)

    def test_needs_posts_the_open_card_again_and_kills_the_old_one(self):
        self.case()
        old = self.api.keyboards[-1]
        self.admin("👋 What needs me?")
        self.assertTrue(any("1 decision is waiting" in t for _, t in self.api.sent))
        new = self.api.keyboards[-1]
        self.assertNotEqual(old[1], new[1])
        self.assertTrue(self.tap(ADMIN, "Prepare fix", kb=old)[2])       # refused, with a message
        self.assertEqual(self.store.count("fixes"), 0)
        self.assertEqual(self.store.count("prompts", "status='open' AND kind='fix'"), 1)
        real, calls = self.bot.fixer.request, []
        self.bot.fixer.request = lambda conn, code: calls.append(code) or "queued"
        self.tap(ADMIN, "Prepare fix", kb=new)
        self.bot.fixer.request = real
        self.assertEqual(calls, ["BD-0001"])

    def test_needs_when_nothing_waits(self):
        self.admin("needs me")
        self.assertIn("No decision is waiting", self.last())

    def test_needs_names_a_ticket_that_stands_still(self):
        self.case()
        self.store.conn.execute("UPDATE prompts SET status='answered'")
        self.store.conn.execute("UPDATE tickets SET status='fix_ready'")
        self.admin("needs me")
        self.assertIn("standing still", self.last())
        self.assertIn("BD-0001", self.last())
        self.admin("bd-0001")
        self.assertIn("/done BD-0001", self.last())

    def test_a_word_that_answers_a_question_is_not_a_command(self):
        self.case()
        self.tap(ADMIN, "Request changes", chat=ADMIN)
        self.admin("status")
        self.assertEqual(self.store.count("prompts", "kind='note' AND status='open'"), 0)   # taken as the answer
        self.assertEqual(menu.command_for("status", True, False), (None, ""))
        self.assertEqual(menu.command_for("stop", False, True), ("stop", ""))
        self.assertEqual(menu.command_for("🛑 Stop", True, True), ("stop", ""))
        self.assertEqual(menu.command_for("please stop the GRN thing", False, False), (None, ""))

    def test_now_is_plain(self):
        self.case()
        self.admin("📊 What's happening?")
        self.assertIn("Running normally", self.last())
        self.assertIn("Waiting for you: 1", self.last())
        self.admin("What’s happening?")      # iPhone's curly apostrophe
        self.assertIn("Running normally", self.last())

    def test_shown_once_after_the_update_and_menu_only_for_the_owner(self):
        self.store.conn.execute("DELETE FROM settings WHERE key='menu_shown'")
        self.api.sent.clear()
        self.bot.connect(); self.bot.connect(); self.bot.flush_outbox()
        self.assertEqual(sum("You now have buttons" in t for _, t in self.api.sent), 1)
        self.assertEqual(self.api.commands[-1][1], {"type": "chat", "chat_id": ADMIN})

    def test_menu_failure_does_not_stop_the_bot(self):
        def boom(*_):
            from sentinel.telegram_api import TelegramError
            raise TelegramError(400, "no")
        self.api.set_commands = boom
        self.bot.connect()
        self.admin("status")
        self.assertIn("Running", self.last())


for _n in dir(b7.Intake):   # do not re-run the inherited tests
    if _n.startswith("test_") and _n not in Menu.__dict__:
        setattr(Menu, _n, None)

if __name__ == "__main__":
    unittest.main()
