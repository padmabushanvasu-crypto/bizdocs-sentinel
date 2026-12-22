"""Phase 7a: questions answered with Telegram inline buttons.

Every question is one row in `prompts`. Rules enforced here, never by Claude:
  * only the person who was asked, or the administrator, can answer
    (owner questions: only the administrator);
  * a tap is matched to its question by id + random token + chat, so it can never
    act on another question or ticket;
  * the first valid tap wins; later taps change nothing;
  * a question stops working when it is superseded, when the ticket has moved on, or
    after 7 days;
  * an answered question shows what was chosen and by whom, and loses its buttons.
Nothing here merges or changes data. "Prepare fix" does exactly what the owner's /fix
command does; "Approve and put live" only records the approval, which deployer.py checks
again before it acts.
"""
from __future__ import annotations

import json
import re
import secrets
import time

from . import pilot

EXPIRY_SEC = 7 * 86400
_DATA = re.compile(r"p:([0-9]{1,12}):([0-9a-f]{8}):([0-9]{1,2})")
OPEN_TICKETS = ("triaged", "needs_info", "awaiting_owner", "investigated", "fix_ready",
                "awaiting_verification", "reopened")
OPEN_SQL = "(" + ",".join(f"'{s}'" for s in OPEN_TICKETS) + ")"
RECENT_CLOSED_SEC = 30 * 86400
DEFER_SEC = 86400
LATER_SEC = 4 * 3600
MAX_REMINDERS = 3
MAX_REPORTER_QUESTIONS = 3
OWNER_KINDS = ("decision", "fix", "review", "deploy", "after_deploy", "merge_link", "note", "confirm_close", "send_answer")
# Never fixed without asking first, whatever Claude says about the risk.
SENSITIVE = re.compile(r"stock|ledger|invoice|pric|cost|gst|tax|payment|amount|bom|conver|numbering|auth|permission|"
                       r"role|audit|supabase", re.I)
MORE = [("explain", "❓ Explain further"), ("note", "✏️ Request changes"), ("defer", "⏰ Defer 1 day"),
        ("reject", "✖️ Reject")]

TEXTS = {
    "ask_screenshot": {
        "en": "Is this screenshot related to an issue?",
        "tl": "Indha screenshot edhavadhu issue pathi-ah?",
        "ta": "இந்த ஸ்கிரீன்ஷாட் ஏதாவது பிரச்சனை பற்றியதா?"},
    "ask_message": {
        "en": "Is this about a BizDocs issue?",
        "tl": "Idhu BizDocs issue pathi-ah?",
        "ta": "இது BizDocs பிரச்சனை பற்றியதா?"},
    "opt_new": {"en": "Yes, report a new issue", "tl": "Aama, pudhu issue", "ta": "ஆம், புதிய பிரச்சனை"},
    "opt_existing": {"en": "Update an existing issue", "tl": "Already sonna issue",
                     "ta": "ஏற்கனவே சொன்ன பிரச்சனை"},
    "opt_general": {"en": "No, general discussion", "tl": "Illa, general discussion",
                    "ta": "இல்லை, பொதுவான பேச்சு"},
    "pick": {"en": "Which issue is this about?", "tl": "Idhu endha issue pathi?",
             "ta": "இது எந்தப் பிரச்சனை பற்றியது?"},
    "opt_none": {"en": "None of these", "tl": "Idhula edhuvum illa", "ta": "இவற்றில் எதுவும் இல்லை"},
    "opt_other": {"en": "Something else", "tl": "Vera", "ta": "வேறு"},
    "how_to_reply": {
        "en": "Reply to this message with text, a screenshot or a voice note.",
        "tl": "Indha message-ku text, screenshot illa voice note-la reply pannunga.",
        "ta": "இந்த message-க்கு text, screenshot அல்லது voice note மூலம் reply பண்ணுங்க."},
    "verify": {"en": "{code}: {title}\nThis is now live. Is it working for you?",
               "tl": "{code}: {title}\nIdhu ippo live. Ungalukku correct-ah work aagudha?",
               "ta": "{code}: {title}\nஇது இப்போது live. உங்களுக்கு சரியாக வேலை செய்கிறதா?"},
    "opt_works": {"en": "Yes, working correctly", "tl": "Aama, work aagudhu", "ta": "ஆம், வேலை செய்கிறது"},
    "opt_broken": {"en": "No, still facing the issue", "tl": "Innum problem irukku", "ta": "இன்னும் பிரச்சனை உள்ளது"},
    "opt_later": {"en": "I will check later", "tl": "Apram check panren", "ta": "பிறகு பார்க்கிறேன்"},
    "answered_ask": {"en": "Does this solve it?", "tl": "Idhu solve aagudha?", "ta": "இது பிரச்சனையைத் தீர்க்கிறதா?"},
    "still_broken": {"en": "What is still wrong?", "tl": "Innum enna problem irukku?",
                     "ta": "இன்னும் என்ன பிரச்சனை உள்ளது?"},
    "closed_ok": {"en": "{code} is closed. Thanks for checking.",
                  "tl": "{code} close panniyachu. Check pannadhukku thanks.",
                  "ta": "{code} முடிக்கப்பட்டது. சரிபார்த்ததற்கு நன்றி."},
    "added": {"en": "Added to {code}: {title}", "tl": "{code}-la add panniyachu: {title}",
              "ta": "{code}-இல் சேர்க்கப்பட்டது: {title}"},
    "reopened": {"en": "{code} is open again: {title}", "tl": "{code} marubadiyum open panniyachu: {title}",
                 "ta": "{code} மீண்டும் திறக்கப்பட்டது: {title}"},
    "rejected": {"en": "{code}: the admin decided not to change this for now.",
                 "tl": "{code}: ippo idha maatha vendam-nu admin mudivu pannirukkaanga.",
                 "ta": "{code}: இதை இப்போது மாற்ற வேண்டாம் என்று admin முடிவு செய்துள்ளார்."},
    "not_yours": {"en": "This question is for the person who posted the message.",
                  "tl": "Indha kelvi message potta person-ku mattum.",
                  "ta": "இந்தக் கேள்வி message அனுப்பியவருக்கு மட்டும்."},
    "inactive": {"en": "This question is no longer active.", "tl": "Indha kelvi ippo active-ah illa.",
                 "ta": "இந்தக் கேள்வி இப்போது செயலில் இல்லை."},
}


def lang_key(original_language: str | None) -> str:
    return {"english": "en", "tamil": "ta"}.get(original_language or "", "tl")


def say(key: str, lang: str, **kw) -> str:
    return TEXTS[key][lang].format(**kw)


class Buttons:
    def __init__(self, store, fixer, clock=time.time):
        self.store = store
        self.fixer = fixer
        self.clock = clock
        self.investigator = self.deployer = None   # set by the bot

    # ------------------------------------------------------------------ asking
    def ask(self, conn, kind: str, chat_id: int, text: str, options: list[tuple[str, str]], *,
            user_id: int | None = None, reply_to: int | None = None, thread_id: int | None = None,
            ticket_id: int | None = None, ref: int | None = None, lang: str = "en",
            per_row: int = 1) -> int:
        """Post a question. `options` are (value, label). Older questions of the same kind are retired."""
        if ticket_id:
            self.retire(conn, "ticket_id=? AND kind=?", (ticket_id, kind))
        elif thread_id:
            self.retire(conn, "thread_id=? AND kind=?", (thread_id, kind))
        now = self.clock()
        cur = conn.execute(
            "INSERT INTO prompts(token, kind, chat_id, user_id, thread_id, ticket_id, ref, lang, text, options, "
            "per_row, created_at, expires_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (secrets.token_hex(4), kind, chat_id, user_id, thread_id, ticket_id, ref, lang, text,
             json.dumps([list(o) for o in options], ensure_ascii=False), per_row, now, now + EXPIRY_SEC))
        pid = cur.lastrowid
        self.store.enqueue(conn, "send", chat_id=chat_id, text=text, reply_to=reply_to, thread_id=thread_id,
                           ticket_id=ticket_id, kind=kind, prompt_id=pid)
        return pid

    def markup(self, prompt_id: int) -> dict | None:
        """The keyboard for a question, or None once it is no longer open."""
        p = self.store.conn.execute("SELECT * FROM prompts WHERE id=?", (prompt_id,)).fetchone()
        if not p or p["status"] != "open":
            return None
        if p["kind"] == "note":
            return {"force_reply": True}
        keys = [{"text": label[:60], "url": value[4:]} if value.startswith("url:") else
                {"text": label[:60], "callback_data": f"p:{p['id']}:{p['token']}:{i}"}
                for i, (value, label) in enumerate(json.loads(p["options"]))]
        n = max(1, p["per_row"])
        return {"inline_keyboard": [keys[i:i + n] for i in range(0, len(keys), n)]}

    def sent(self, prompt_id: int, message_id: int) -> None:
        self.store.conn.execute("UPDATE prompts SET message_id=? WHERE id=?", (message_id, prompt_id))

    def _edit(self, conn, p, line: str) -> None:
        if p["message_id"]:
            self.store.enqueue(conn, "edit", chat_id=p["chat_id"], message_id=p["message_id"],
                               text=f"{p['text'][:3700]}\n\n{line}")

    def retire(self, conn, where: str, args: tuple) -> None:
        """Questions that no longer matter: buttons removed, taps refused."""
        for p in conn.execute(f"SELECT * FROM prompts WHERE status IN ('open','deferred') AND ({where})", args).fetchall():
            conn.execute("UPDATE prompts SET status='stale' WHERE id=?", (p["id"],))
            self._edit(conn, p, "⏹ " + say("inactive", p["lang"]))

    def retire_ticket(self, conn, ticket_id: int) -> None:
        self.retire(conn, "ticket_id=?", (ticket_id,))

    def expire(self, conn) -> None:
        """Put deferred questions back, and end the ones nobody answered."""
        now = self.clock()
        for p in conn.execute("SELECT * FROM prompts WHERE status='deferred' AND remind_at<=?", (now,)).fetchall():
            conn.execute("UPDATE prompts SET status='stale' WHERE id=?", (p["id"],))
            if self._still_valid(conn, p):
                self._repeat(conn, p, p["reminders"] + 1)
        old = conn.execute("SELECT * FROM prompts WHERE status='open' AND expires_at<=?", (now,)).fetchall()
        self.retire(conn, "status='open' AND expires_at<=?", (now,))
        for p in old:
            t = self._ticket(conn, p["ticket_id"]) if p["ticket_id"] else None
            if p["kind"] == "note":     # the owner never wrote the change: the decision itself still stands
                parent = conn.execute("SELECT * FROM prompts WHERE id=?", (p["ref"],)).fetchone()
                if self._still_valid(conn, parent):
                    self._repeat(conn, parent, 0)
            elif p["kind"] in ("fix", "review", "deploy") and self._still_valid(conn, p) and p["reminders"] < MAX_REMINDERS:
                self._repeat(conn, p, p["reminders"] + 1)
            elif p["kind"] == "verify" and t["status"] == "awaiting_verification":
                self.ask_close(conn, t, f"{t['reporter_name'] or 'The reporter'} has not said whether it works.")

    def _repeat(self, conn, p, reminders: int) -> None:
        pid = self.ask(conn, p["kind"], p["chat_id"], p["text"], [tuple(o) for o in json.loads(p["options"])],
                       user_id=p["user_id"], thread_id=p["thread_id"], ticket_id=p["ticket_id"], ref=p["ref"],
                       lang=p["lang"], per_row=p["per_row"])
        conn.execute("UPDATE prompts SET reminders=? WHERE id=?", (reminders, pid))

    # ------------------------------------------------------------------ answering
    def on_callback(self, conn, cq: dict) -> None:
        def answer(text: str = "", alert: bool = False):
            self.store.enqueue(conn, "answer", callback_id=cq["id"], text=text[:200], alert=alert)

        user = cq.get("from") or {}
        uid = user.get("id")
        chat_id = ((cq.get("message") or {}).get("chat") or {}).get("id")
        m = _DATA.fullmatch(str(cq.get("data") or ""))
        p = None
        if m:
            p = conn.execute("SELECT * FROM prompts WHERE id=? AND token=? AND chat_id=?",
                             (int(m[1]), m[2], chat_id)).fetchone()
        if p is None:
            self.store.audit("button_unknown", uid, chat_id, None, conn)
            return answer()
        lang = p["lang"]
        admin = self.store.get_int("admin_user_id")
        allowed = uid is not None and (uid == admin or (p["kind"] not in OWNER_KINDS and uid == p["user_id"]))
        if not allowed:
            self.store.audit("button_refused", uid, chat_id, {"prompt": p["id"]}, conn)
            return answer(say("not_yours", lang), True)
        if p["status"] == "open" and (p["expires_at"] <= self.clock() or not self._still_valid(conn, p)):
            self.retire(conn, "id=?", (p["id"],))
            self.store.audit("button_stale", uid, chat_id, {"prompt": p["id"]}, conn)
            return answer(say("inactive", lang), True)
        if p["status"] != "open":
            self.store.audit("button_stale", uid, chat_id, {"prompt": p["id"]}, conn)
            return answer(say("inactive", lang), p["status"] == "stale")
        options = json.loads(p["options"])
        idx = int(m[3])
        if idx >= len(options):
            return answer()
        value, label = options[idx]
        if p["kind"] == "clarify" and value == "other":
            return answer(say("how_to_reply", lang), True)  # stays open: they answer by replying

        shared = {"explain": self._explain, "note": self._note, "defer": self._defer, "later": self._defer}
        act = shared.get(value) if p["kind"] in ("decision", "fix", "review", "deploy", "verify", "send_answer") else None
        refusal = (act or getattr(self, f"_do_{p['kind']}"))(conn, p, value, label, user)
        if refusal:
            return answer(refusal, True)
        name = " ".join(x for x in (user.get("first_name"), user.get("last_name")) if x) or "?"
        state = "deferred" if value in ("defer", "later") else "answered"
        conn.execute("UPDATE prompts SET status=?, answer=?, answer_label=?, answered_by=?, answered_at=? "
                     "WHERE id=?", (state, value, label, uid, self.clock(), p["id"]))
        if p["ticket_id"]:
            self.event(conn, p["ticket_id"], "button", {"question": p["kind"], "answer": value, "by": uid})
        self.store.audit("button_answer", uid, chat_id, {"prompt": p["id"], "answer": value}, conn)
        self._edit(conn, p, f"✔️ {label} ({name})")
        answer(label)

    def _ticket(self, conn, tid):
        return conn.execute("SELECT * FROM tickets WHERE id=?", (tid,)).fetchone()

    def _still_valid(self, conn, p) -> bool:
        """The ticket must still be at the point where the question was asked."""
        if not p["ticket_id"]:
            return True
        if p["kind"] == "after_deploy":   # undoing stays possible after the reporter confirmed; rollback() checks the rest
            return True
        t = self._ticket(conn, p["ticket_id"])
        if t["status"] in ("closed", "duplicate"):
            return False
        if p["kind"] == "verify":
            return t["status"] == "awaiting_verification"
        if p["kind"] == "clarify":
            return t["status"] == "needs_info"
        if p["kind"] == "decision":
            return t["status"] == "awaiting_owner"
        if p["kind"] == "deploy":   # only the newest fix, and only while nothing newer is being prepared
            r = conn.execute("SELECT id, status FROM fixes WHERE ticket_id=? ORDER BY id DESC LIMIT 1",
                             (t["id"],)).fetchone()
            return r is not None and r["id"] == p["ref"] and r["status"] == "ready"
        if p["kind"] in ("fix", "review", "send_answer"):  # only the newest finished investigation may lead to a fix
            r = conn.execute("SELECT MAX(id) FROM investigations WHERE ticket_id=? AND status='done' "
                             "AND kind='investigate'", (t["id"],)).fetchone()
            return r[0] == p["ref"]
        return True

    # ------------------------------------------------------------------ employee questions
    def _requeue_thread(self, conn, thread_id: int) -> None:
        conn.execute("UPDATE threads SET status='ready', ready_at=?, ai_attempts=0, next_try_at=0 "
                     "WHERE id=? AND status<>'open'", (self.clock(), thread_id))

    def pickable(self, conn, limit: int = 6):
        return conn.execute(
            f"SELECT * FROM tickets WHERE status IN {OPEN_SQL} OR (status='closed' AND resolution='resolved' "
            "AND updated_at>?) ORDER BY updated_at DESC LIMIT ?",
            (self.clock() - RECENT_CLOSED_SEC, limit)).fetchall()

    def ask_intake(self, conn, thread, first, lang: str, screenshot: bool) -> None:
        opts = [("new", say("opt_new", lang))]
        if self.pickable(conn, 1):
            opts.append(("existing", say("opt_existing", lang)))
        opts.append(("general", say("opt_general", lang)))
        self.ask(conn, "intake", thread["chat_id"], say("ask_screenshot" if screenshot else "ask_message", lang),
                 opts, user_id=first["user_id"], reply_to=first["message_id"], thread_id=thread["id"], lang=lang)

    def ask_pick(self, conn, chat_id, thread_id, user_id, reply_to, lang) -> bool:
        rows = self.pickable(conn)
        if not rows:
            return False
        opts = [(r["code"], f"{r['code']} {r['title'] or ''}"[:45]) for r in rows]
        self.ask(conn, "pick", chat_id, say("pick", lang), opts + [("none", say("opt_none", lang))],
                 user_id=user_id, reply_to=reply_to, thread_id=thread_id, lang=lang)
        return True

    def _do_intake(self, conn, p, value, label, user):
        if value == "general":
            conn.execute("UPDATE threads SET status='ignored' WHERE id=?", (p["thread_id"],))
        elif value == "existing" and self.ask_pick(conn, p["chat_id"], p["thread_id"], p["user_id"],
                                                   p["message_id"], p["lang"]):
            pass
        else:
            self._requeue_thread(conn, p["thread_id"])

    def _do_pick(self, conn, p, value, label, user):
        if value == "none":
            self._requeue_thread(conn, p["thread_id"])
            return None
        t = conn.execute("SELECT * FROM tickets WHERE code=?", (value,)).fetchone()
        if t is None or t["status"] == "duplicate":
            return say("inactive", p["lang"])
        self.join(conn, p["thread_id"], t, p["lang"])

    def _do_clarify(self, conn, p, value, label, user):
        self._requeue_thread(conn, p["thread_id"])

    def _do_verify(self, conn, p, value, label, user):
        t = self._ticket(conn, p["ticket_id"])
        if value == "works":
            self.event(conn, t["id"], "verified", {"by": user.get("id")})
            self.close(conn, t, "resolved")
            self.reply(conn, t, say("closed_ok", p["lang"], code=t["code"]))
            self.tell_owner(conn, f"✅ {t['code']} confirmed working and closed.\n{t['title']}")
        else:
            q = say("still_broken", p["lang"])
            conn.execute("UPDATE tickets SET status='needs_info', clarification_question=?, updated_at=? WHERE id=?",
                         (q, self.clock(), t["id"]))
            self.event(conn, t["id"], "still_broken", {"by": user.get("id")})
            self.reply(conn, t, f"❓ {t['code']}: {q}\n\n↩️ {say('how_to_reply', p['lang'])}",
                       reply_to=p["message_id"])
            self.tell_owner(conn, f"🔁 {t['code']} is still not working for the reporter. I asked what is wrong.")

    # ------------------------------------------------------------------ owner questions
    def _report(self, conn, kind, t, text, question, options, ref) -> None:
        """A long report ends in its buttons: earlier parts first, the question under the last one."""
        from .investigate import split_message
        parts = split_message(text, 3300)
        for extra in parts[:-1]:
            self.tell_owner(conn, extra)
        self._owner_ask(conn, kind, t, f"{parts[-1]}\n\n{question}", options, ref=ref)

    owner_ask = property(lambda self: self._owner_ask)

    def ask_fix_report(self, conn, t, inv_id: int, text: str) -> None:
        self._report(conn, "fix", t, text, f"⚖️ DECISION for {t['code']}: prepare a fix?\nThis only prepares and tests a "
                     "change. Nothing goes live; you are asked again for that.",
                     [("fix", "🛠 Prepare fix"), *MORE], inv_id)

    def ask_review(self, conn, t, inv_id: int, text: str) -> None:
        self._report(conn, "review", t, text, f"⚖️ DECISION for {t['code']}: there is no code change I can prepare as it "
                     "stands. How should I go on?", MORE, inv_id)

    def ask_deploy(self, conn, t, fix_id: int, text: str) -> None:
        f = conn.execute("SELECT * FROM fixes WHERE id=?", (fix_id,)).fetchone()
        files = [x["path"] for x in json.loads(f["result_json"] or "{}").get("files") or []]
        hot = sorted({m[0].lower() for p in files for m in [SENSITIVE.search(p)] if m})
        warn = f"\n🛡 The changed files deal with: {', '.join(hot)}." if hot else ""
        slug = self.deployer.gh.base.split("/repos/")[1]
        self._report(conn, "deploy", t, text, f"🚦 DECISION for {t['code']}: put F{fix_id} (version "
                     f"{f['head_sha'][:7]}) live for everyone?{warn}\nThis is for exactly this version.",
                     [("deploy", "🚀 Approve and put live"), *MORE,
                      (f"url:https://github.com/{slug}/pull/{f['pr_number']}/files", "👁 See the change")], fix_id)

    def ask_again(self, conn, t, kind: str, ref: int, text: str) -> None:
        """The same decision again, under a new message (after an explanation)."""
        if kind == "deploy":
            f = conn.execute("SELECT status FROM fixes WHERE id=?", (ref,)).fetchone()
            if f and f["status"] == "ready":
                return self.ask_deploy(conn, t, ref, text)
        elif kind in ("fix", "review", "send_answer"):
            return (self.ask_fix_report if kind == "fix" else self.ask_review)(conn, t, ref, text)
        self.tell_owner(conn, text)

    # ---- what follows an investigation ----------------------------------------
    def may_prepare_alone(self, conn, t, rep: dict) -> bool:
        """Low-risk only. Decided here from facts, not by asking Claude for permission."""
        places = [f["path"] for f in rep["affected_files"]] + rep["db_objects"] + [t["affected_area"] or ""]
        return (self.store.get("autofix", "0") == "1" and not pilot.active(self.store) and self.fixer.ready()
                and rep["issue_type"] == "code_bug" and rep["fix_layer"] == "frontend" and rep["fix_risk"] == "low"
                and rep["confidence"] >= 0.7 and not rep["protected_areas"] and not rep["injection_detected"]
                and not t["injection_detected"] and t["defect_or_change"] == "defect"
                and bool(rep["affected_files"]) and not any(SENSITIVE.search(p) for p in places)
                and conn.execute("SELECT 1 FROM fixes WHERE ticket_id=?", (t["id"],)).fetchone() is None)

    def after_investigation(self, conn, t, inv_id: int, rep: dict, text: str) -> None:
        self.retire(conn, "ticket_id=? AND kind IN ('decision','fix','review','send_answer')", (t["id"],))
        lang = lang_key(t["original_language"])
        asked = conn.execute("SELECT COUNT(*) FROM ticket_events WHERE ticket_id=? AND event='claude_asked'",
                             (t["id"],)).fetchone()[0]
        if rep["issue_type"] == "needs_more_info" and rep["reporter_question"] and asked < MAX_REPORTER_QUESTIONS:
            q, opts = rep["reporter_question"], list(dict.fromkeys(o for o in rep["reporter_options"] if o))
            conn.execute("UPDATE tickets SET status='needs_info', clarification_question=?, updated_at=? WHERE id=?",
                         (q, self.clock(), t["id"]))
            self.event(conn, t["id"], "claude_asked", {"question": q})
            self.ask_reporter(conn, t, q, opts, lang)
            self.tell_owner(conn, f"❓ {t['code']}: I asked {t['reporter_name'] or 'the reporter'}: {q}\n"
                                  "Nothing for you to do; I continue when they answer.")
            return
        if rep["issue_type"] in ("user_error", "expected_behaviour") and rep["reporter_answer"] \
                and rep["confidence"] >= 0.7 and pilot.active(self.store):
            self._report(conn, "send_answer", t, text, f"⚖️ DECISION for {t['code']}: nothing is broken. Send this answer to "
                         f"{t['reporter_name'] or 'the reporter'}?\n“{rep['reporter_answer']}”",
                         [("send", "✅ Send this answer"), *MORE], inv_id)
            return
        if rep["issue_type"] in ("user_error", "expected_behaviour") and rep["reporter_answer"] \
                and rep["confidence"] >= 0.7:
            conn.execute("UPDATE tickets SET status='awaiting_verification', updated_at=? WHERE id=?",
                         (self.clock(), t["id"]))
            self.event(conn, t["id"], "explained_to_reporter")
            self._ask_verify(conn, t, f"💡 {t['code']}: {rep['reporter_answer']}\n\n{say('answered_ask', lang)}", lang)
            self.tell_owner(conn, f"💡 {t['code']}: no fault in BizDocs. I explained it to "
                                  f"{t['reporter_name'] or 'the reporter'}:\n{rep['reporter_answer']}\n"
                                  f"Full report: /report {t['code']}")
            return
        self.reply(conn, t, f"🔎 {t['code']}: we have checked the system and found the likely cause. "
                            "Next step is decided by the admin. / காரணம் கண்டறியப்பட்டது."
                   if rep["issue_type"] != "cannot_determine" else f"🔎 {t['code']}: we are looking into this further.")
        if self.may_prepare_alone(conn, t, rep):
            self.fixer.request(conn, t["code"], auto=True)
            self.tell_owner(conn, f"🛠 {t['code']}: {t['title']}\nA small, low-risk screen fault. I am preparing and testing "
                                  f"a fix, and will ask you before it goes live. Details: /report {t['code']}")
        elif rep["fix_layer"] in ("frontend", "both") and rep["issue_type"] in (
                "code_bug", "business_rule", "enhancement", "configuration"):
            self.ask_fix_report(conn, t, inv_id, text)
        else:
            self.ask_review(conn, t, inv_id, text)

    def ask_reporter(self, conn, t, question: str, options: list[str], lang: str) -> None:
        r = conn.execute("SELECT message_id FROM messages WHERE thread_id=? AND chat_id=? ORDER BY sent_at DESC, id DESC "
                         "LIMIT 1", (t["thread_id"], t["chat_id"])).fetchone()
        reply_to = r[0] if r else None
        if len(options) >= 2:
            self.ask(conn, "clarify", t["chat_id"], f"❓ {t['code']}: {question}",
                     [(f"a{i}", o) for i, o in enumerate(options)] + [("other", say("opt_other", lang))],
                     user_id=t["reporter_user_id"], reply_to=reply_to, thread_id=t["thread_id"], ticket_id=t["id"],
                     lang=lang)
        else:
            self.reply(conn, t, f"❓ {t['code']}: {question}\n\n↩️ {say('how_to_reply', lang)}", reply_to=reply_to)

    def reinvestigate(self, conn, t, note: str) -> None:
        conn.execute("UPDATE tickets SET status='investigated', updated_at=? WHERE id=?", (self.clock(), t["id"]))
        self.retire(conn, "ticket_id=? AND kind IN ('decision','fix','review','deploy')", (t["id"],))
        self.investigator.queue(conn, t["id"], note=note)

    # ---- choices shared by all decisions ---------------------------------------
    def _explain(self, conn, p, value, label, user):
        if self.investigator is None or not self.investigator.enabled:
            return "Claude is not available on the server."
        self.investigator.queue(conn, p["ticket_id"], kind="explain", reply_kind=p["kind"], reply_ref=p["ref"])
        self.tell_owner(conn, "💬 I am writing a plain explanation. The decision comes back with it.")

    def _defer(self, conn, p, value, label, user):
        if p["reminders"] >= MAX_REMINDERS and value == "later":
            conn.execute("UPDATE prompts SET remind_at=? WHERE id=?", (self.clock() + DEFER_SEC, p["id"]))
            return
        conn.execute("UPDATE prompts SET remind_at=? WHERE id=?",
                     (self.clock() + (LATER_SEC if value == "later" else DEFER_SEC), p["id"]))

    def _note(self, conn, p, value, label, user):
        self.retire(conn, "kind='note' AND ticket_id=?", (p["ticket_id"],))
        self._owner_ask(conn, "note", self._ticket(conn, p["ticket_id"]),
                        f"✏️ {self._ticket(conn, p['ticket_id'])['code']}: what should be different? Reply here with text, "
                        "a voice note or a screenshot.", [], ref=p["id"])

    def owner_message(self, conn, msg: dict) -> bool:
        """An ordinary private message from the owner. True if it belongs to a decision."""
        admin = self.store.get_int("admin_user_id")
        rid = (msg.get("reply_to_message") or {}).get("message_id")
        note = None
        if rid:
            p = conn.execute("SELECT * FROM prompts WHERE chat_id=? AND message_id=? ORDER BY id DESC LIMIT 1",
                             (admin, rid)).fetchone()
            if p is not None and p["kind"] == "note" and p["status"] == "open":
                note = p
            elif p is not None and p["kind"] in ("decision", "fix", "review", "deploy") \
                    and p["status"] in ("open", "deferred") and self._still_valid(conn, p):
                self._note(conn, p, None, None, None)     # answering a decision in words = asking for changes
                note = conn.execute("SELECT * FROM prompts WHERE kind='note' AND ref=? ORDER BY id DESC LIMIT 1",
                                    (p["id"],)).fetchone()
                conn.execute("UPDATE prompts SET status='answered', answer='note' WHERE id=?", (p["id"],))
                self._edit(conn, p, "✔️ Request changes")
        else:
            notes = conn.execute("SELECT * FROM prompts WHERE kind='note' AND status='open'").fetchall()
            if len(notes) > 1:
                self.tell_owner(conn, "More than one ticket is waiting for your words. Please reply directly to the "
                                      "✏️ message of the right one.")
                return True
            note = notes[0] if notes else None
        if note is None:
            return False
        t = self._ticket(conn, note["ticket_id"])
        row = self.save_owner_message(conn, msg, t["thread_id"])   # becomes part of the ticket Claude reads
        if row:
            conn.execute("UPDATE prompts SET status='waiting', answer=?, answered_by=?, answered_at=? WHERE id=?",
                         (str(row), admin, self.clock(), note["id"]))
        return True

    save_owner_message = None   # set by the bot

    def run_notes(self) -> None:
        """Pass on the owner's words once a voice note is transcribed or a screenshot is downloaded."""
        for p in self.store.conn.execute("SELECT * FROM prompts WHERE status='waiting'").fetchall():
            m = self.store.conn.execute(
                "SELECT m.text, m.caption, a.status AS a_status, a.kind, t.status AS t_status, t.text AS spoken FROM messages m "
                "LEFT JOIN attachments a ON a.message_row_id=m.id LEFT JOIN transcripts t ON t.attachment_id=a.id "
                "WHERE m.id=?", (int(p["answer"]),)).fetchone()
            voice = m["kind"] in ("voice", "audio")
            if m["a_status"] == "pending" or voice and m["a_status"] == "done" and m["t_status"] in (None, "pending") \
                    and self.clock() - p["answered_at"] < 900:
                continue
            text = " ".join(x for x in (m["text"], m["caption"], m["spoken"]) if x).strip()
            with self.store.tx() as conn:
                if not text and (voice or not m["kind"]):
                    conn.execute("UPDATE prompts SET status='open' WHERE id=?", (p["id"],))
                    self.tell_owner(conn, "I could not understand that voice note. Please type it, or send it again.")
                    continue
                conn.execute("UPDATE prompts SET status='answered' WHERE id=?", (p["id"],))
                parent = conn.execute("SELECT * FROM prompts WHERE id=?", (p["ref"],)).fetchone()
                t = self._ticket(conn, p["ticket_id"])
                self.event(conn, t["id"], "owner_note", {"text": text[:1000]})
                if t["status"] in ("closed", "duplicate") or not self._still_valid(conn, parent):
                    self.tell_owner(conn, f"{t['code']} has moved on since that question, so I did not act on your note.")
                    continue
                note = text or "See the owner's screenshot in the conversation."
                if parent["kind"] == "deploy":
                    fid = self.fixer.rework(conn, parent["ref"], note)
                    self.tell_owner(conn, f"👍 {t['code']}: changing the fix as you said (F{fid}). The earlier version can no "
                                          f"longer go live.\n“{note[:300]}”")
                else:
                    self.reinvestigate(conn, t, note)
                    self.tell_owner(conn, f"👍 {t['code']}: Claude continues with your guidance.\n“{note[:300]}”")

    def ask_decision(self, conn, t) -> None:
        if self.investigator is not None and self.investigator.enabled:
            return   # one decision, with the facts: it comes with the investigation
        self._owner_ask(conn, "decision", t, f"⚖️ {t['code']}: {t['title']}\nThis changes how BizDocs works. Go ahead?",
                        [("go", "✅ Go ahead"), ("reject", "✖️ Don't change")])

    def ask_close(self, conn, t, why: str) -> None:
        self._owner_ask(conn, "confirm_close", t, f"{t['code']}: {t['title']}\n{why}\nClose the ticket?",
                        [("close", "Close it"), ("keep", "Keep open")])

    def _owner_ask(self, conn, kind, t, text, options, ref=None) -> None:
        admin = self.store.get_int("admin_user_id")
        if admin:
            self.ask(conn, kind, admin, text, options, user_id=admin, ticket_id=t["id"], ref=ref, per_row=2)

    def _reject(self, conn, t) -> None:
        self.close(conn, t, "rejected")
        self.reply(conn, t, say("rejected", lang_key(t["original_language"]), code=t["code"]))

    def _do_decision(self, conn, p, value, label, user):
        t = self._ticket(conn, p["ticket_id"])
        if value == "reject":
            self._reject(conn, t)
            return
        done = conn.execute("SELECT 1 FROM investigations WHERE ticket_id=? AND status='done'", (t["id"],)).fetchone()
        conn.execute("UPDATE tickets SET status=?, owner_approved=1, updated_at=? WHERE id=?",
                     ("investigated" if done else "triaged", self.clock(), t["id"]))

    def _do_fix(self, conn, p, value, label, user):
        t = self._ticket(conn, p["ticket_id"])
        if value == "reject":
            self._reject(conn, t)
            return None
        before = conn.execute("SELECT COUNT(*) FROM fixes").fetchone()[0]
        text = self.fixer.request(conn, t["code"])
        if conn.execute("SELECT COUNT(*) FROM fixes").fetchone()[0] == before:
            return text  # refused (for example no GitHub token): say why, keep the button
        if t["status"] == "awaiting_owner":
            conn.execute("UPDATE tickets SET status='investigated', owner_approved=1 WHERE id=?", (t["id"],))
        self.tell_owner(conn, text)

    def _do_send_answer(self, conn, p, value, label, user):
        t = self._ticket(conn, p["ticket_id"])
        if value == "reject":
            self._reject(conn, t)
            return
        rep = json.loads(conn.execute("SELECT result_json FROM investigations WHERE id=?", (p["ref"],)).fetchone()[0])
        lang = lang_key(t["original_language"])
        conn.execute("UPDATE tickets SET status='awaiting_verification', updated_at=? WHERE id=?", (self.clock(), t["id"]))
        self.event(conn, t["id"], "explained_to_reporter")
        self._ask_verify(conn, t, f"💡 {t['code']}: {rep['reporter_answer']}\n\n{say('answered_ask', lang)}", lang)

    def _do_review(self, conn, p, value, label, user):
        self._reject(conn, self._ticket(conn, p["ticket_id"]))

    def _do_deploy(self, conn, p, value, label, user):
        t = self._ticket(conn, p["ticket_id"])
        if value == "reject":
            conn.execute("UPDATE fixes SET status='refused' WHERE id=?", (p["ref"],))
            self._reject(conn, t)
            return None
        refusal = self.deployer.approve(conn, p["ref"], user.get("id"))
        if not refusal:
            self.tell_owner(conn, f"🚦 {t['code']}: approved. I run the last checks, put it live and tell you the result.")
        return refusal

    def _do_after_deploy(self, conn, p, value, label, user):
        t = self._ticket(conn, p["ticket_id"])
        if value == "rollback":
            refusal = self.deployer.rollback(conn, p["ref"], user.get("id"))
            if not refusal:
                self.tell_owner(conn, f"⏪ {t['code']}: undoing it now.")
            return refusal
        self.tell_owner(conn, f"Kept. When {t['code']} is fine, send /done {t['code']} and I ask the reporter.")
        return None

    def _do_confirm_close(self, conn, p, value, label, user):
        if value == "close":
            t = self._ticket(conn, p["ticket_id"])
            self.close(conn, t, "resolved")
            self.reply(conn, t, say("closed_ok", lang_key(t["original_language"]), code=t["code"]))

    # ------------------------------------------------------------------ ticket actions
    def event(self, conn, ticket_id, event, detail=None) -> None:
        conn.execute("INSERT INTO ticket_events(ticket_id, ts, event, detail) VALUES(?,?,?,?)",
                     (ticket_id, self.clock(), event, json.dumps(detail, ensure_ascii=False) if detail else None))

    def tell_owner(self, conn, text) -> None:
        admin = self.store.get_int("admin_user_id")
        if admin:
            self.store.enqueue(conn, "send", chat_id=admin, text=text[:3800])

    def reply(self, conn, t, text, reply_to=None) -> None:
        """Post in the group about a ticket, under its latest message."""
        if reply_to is None:
            r = conn.execute("SELECT message_id FROM messages WHERE thread_id=? AND chat_id=? ORDER BY sent_at DESC, id DESC "
                             "LIMIT 1", (t["thread_id"], t["chat_id"])).fetchone()
            reply_to = r[0] if r else None
        self.store.enqueue(conn, "send", chat_id=t["chat_id"], text=text, reply_to=reply_to,
                           thread_id=t["thread_id"], ticket_id=t["id"], kind="info")

    def close(self, conn, t, resolution: str) -> None:
        conn.execute("UPDATE tickets SET status='closed', resolution=?, updated_at=? WHERE id=?",
                     (resolution, self.clock(), t["id"]))
        conn.execute("UPDATE investigations SET status='cancelled' WHERE ticket_id=? AND status='queued'", (t["id"],))
        conn.execute("UPDATE fixes SET status='cancelled' WHERE ticket_id=? AND status='queued'", (t["id"],))
        self.event(conn, t["id"], "closed", {"resolution": resolution})
        self.retire_ticket(conn, t["id"])

    def absorb(self, conn, thread_id: int, t) -> None:
        """Move a draft's messages into an existing ticket's conversation."""
        if thread_id == t["thread_id"]:
            return
        moved = conn.execute("UPDATE messages SET thread_id=? WHERE thread_id=?", (t["thread_id"], thread_id)).rowcount
        conn.execute("UPDATE bot_messages SET thread_id=?, ticket_id=? WHERE thread_id=?",
                     (t["thread_id"], t["id"], thread_id))
        conn.execute("UPDATE prompts SET thread_id=? WHERE thread_id=?", (t["thread_id"], thread_id))
        conn.execute("UPDATE threads SET status='merged' WHERE id=?", (thread_id,))
        conn.execute("UPDATE threads SET message_count=message_count+?, last_activity=MAX(last_activity, "
                     "(SELECT last_activity FROM threads WHERE id=?)) WHERE id=?", (moved, thread_id, t["thread_id"]))
        self.event(conn, t["id"], "messages_added", {"count": moved})

    def join(self, conn, thread_id: int, t, lang: str) -> None:
        """New information for an existing ticket: add it and read the ticket again."""
        self.absorb(conn, thread_id, t)
        if t["status"] in ("closed", "awaiting_verification"):
            conn.execute("UPDATE tickets SET status='reopened', resolution=NULL, updated_at=? WHERE id=?",
                         (self.clock(), t["id"]))
            self.event(conn, t["id"], "reopened")
            self.retire_ticket(conn, t["id"])
            self.reply(conn, t, "🔁 " + say("reopened", lang, code=t["code"], title=t["title"]))
            self.tell_owner(conn, f"🔁 {t['code']} was reported again and is open.\n{t['title']}")
        else:
            self.reply(conn, t, "➕ " + say("added", lang, code=t["code"], title=t["title"]))
        self._requeue_thread(conn, t["thread_id"])

    def mark_live(self, conn, code: str) -> str:
        """Owner says a ticket's change is live: ask the reporter to check it."""
        t = conn.execute("SELECT * FROM tickets WHERE code=?", (code.strip().upper(),)).fetchone()
        if not t:
            return "Usage: /done BD-0001"
        if t["status"] in ("closed", "duplicate"):
            return f"{t['code']} is already {t['status']}."
        self.retire_ticket(conn, t["id"])
        conn.execute("UPDATE tickets SET status='awaiting_verification', updated_at=? WHERE id=?",
                     (self.clock(), t["id"]))
        self.event(conn, t["id"], "live")
        lang = lang_key(t["original_language"])
        self._ask_verify(conn, t, "🚀 " + say("verify", lang, code=t["code"], title=t["title"]), lang)
        return f"{t['code']}: I asked {t['reporter_name'] or 'the reporter'} in the group to confirm it works."

    def _ask_verify(self, conn, t, text: str, lang: str) -> None:
        r = conn.execute("SELECT message_id FROM messages WHERE thread_id=? AND user_id=? AND chat_id=? "
                         "ORDER BY sent_at DESC, id DESC LIMIT 1",
                         (t["thread_id"], t["reporter_user_id"], t["chat_id"])).fetchone()
        self.ask(conn, "verify", t["chat_id"], text,
                 [("works", say("opt_works", lang)), ("broken", say("opt_broken", lang)),
                  ("later", say("opt_later", lang))],
                 user_id=t["reporter_user_id"], reply_to=r[0] if r else None, thread_id=t["thread_id"],
                 ticket_id=t["id"], lang=lang)

    def close_command(self, conn, code: str) -> str:
        t = conn.execute("SELECT * FROM tickets WHERE code=?", (code.strip().upper(),)).fetchone()
        if not t:
            return "Usage: /close BD-0001"
        if t["status"] in ("closed", "duplicate"):
            return f"{t['code']} is already {t['status']}."
        self.close(conn, t, "resolved")
        return f"{t['code']} closed. Nothing was posted in the group."
