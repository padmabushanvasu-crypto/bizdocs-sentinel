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
Nothing here can merge, deploy or change data. "Prepare fix" does exactly what the
owner's /fix command does.
"""
from __future__ import annotations

import json
import re
import secrets
import time

EXPIRY_SEC = 7 * 86400
_DATA = re.compile(r"p:([0-9]{1,12}):([0-9a-f]{8}):([0-9]{1,2})")
OPEN_TICKETS = ("triaged", "needs_info", "awaiting_owner", "investigated", "fix_ready",
                "awaiting_verification", "reopened")
OPEN_SQL = "(" + ",".join(f"'{s}'" for s in OPEN_TICKETS) + ")"
RECENT_CLOSED_SEC = 30 * 86400
OWNER_KINDS = ("decision", "fix", "confirm_close")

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
    "opt_works": {"en": "Yes, working", "tl": "Aama, work aagudhu", "ta": "ஆம், வேலை செய்கிறது"},
    "opt_broken": {"en": "Still a problem", "tl": "Innum problem irukku", "ta": "இன்னும் பிரச்சனை உள்ளது"},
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
        keys = [{"text": label[:60], "callback_data": f"p:{p['id']}:{p['token']}:{i}"}
                for i, (_, label) in enumerate(json.loads(p["options"]))]
        n = max(1, p["per_row"])
        return {"inline_keyboard": [keys[i:i + n] for i in range(0, len(keys), n)]}

    def sent(self, prompt_id: int, message_id: int) -> None:
        self.store.conn.execute("UPDATE prompts SET message_id=? WHERE id=?", (message_id, prompt_id))

    def _edit(self, conn, p, line: str) -> None:
        if p["message_id"]:
            self.store.enqueue(conn, "edit", chat_id=p["chat_id"], message_id=p["message_id"],
                               text=f"{p['text']}\n\n{line}")

    def retire(self, conn, where: str, args: tuple) -> None:
        """Questions that no longer matter: buttons removed, taps refused."""
        for p in conn.execute(f"SELECT * FROM prompts WHERE status='open' AND {where}", args).fetchall():
            conn.execute("UPDATE prompts SET status='stale' WHERE id=?", (p["id"],))
            self._edit(conn, p, "⏹ " + say("inactive", p["lang"]))

    def retire_ticket(self, conn, ticket_id: int) -> None:
        self.retire(conn, "ticket_id=?", (ticket_id,))

    def expire(self, conn) -> None:
        self.retire(conn, "expires_at<=?", (self.clock(),))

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
            return answer(say("inactive", lang), True)
        if p["status"] != "open":
            return answer(say("inactive", lang), p["status"] == "stale")
        options = json.loads(p["options"])
        idx = int(m[3])
        if idx >= len(options):
            return answer()
        value, label = options[idx]
        if p["kind"] == "clarify" and value == "other":
            return answer(say("how_to_reply", lang), True)  # stays open: they answer by replying

        refusal = getattr(self, f"_do_{p['kind']}")(conn, p, value, label, user)
        if refusal:
            return answer(refusal, True)
        name = " ".join(x for x in (user.get("first_name"), user.get("last_name")) if x) or "?"
        conn.execute("UPDATE prompts SET status='answered', answer=?, answer_label=?, answered_by=?, answered_at=? "
                     "WHERE id=?", (value, label, uid, self.clock(), p["id"]))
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
        t = self._ticket(conn, p["ticket_id"])
        if t["status"] in ("closed", "duplicate"):
            return False
        if p["kind"] == "verify":
            return t["status"] == "awaiting_verification"
        if p["kind"] == "clarify":
            return t["status"] == "needs_info"
        if p["kind"] == "decision":
            return t["status"] == "awaiting_owner"
        if p["kind"] == "fix":  # only the newest finished investigation may lead to a fix
            r = conn.execute("SELECT MAX(id) FROM investigations WHERE ticket_id=? AND status='done'",
                             (t["id"],)).fetchone()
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
    def ask_decision(self, conn, t) -> None:
        self._owner_ask(conn, "decision", t, f"⚖️ {t['code']}: {t['title']}\nThis changes how BizDocs works. Go ahead?",
                        [("go", "✅ Go ahead"), ("reject", "✖️ Don't change")])

    def ask_fix(self, conn, t, inv_id: int) -> None:
        self._owner_ask(conn, "fix", t, f"🛠 {t['code']}: {t['title']}\nPrepare a tested fix on its own branch? "
                        "Nothing goes live from this.",
                        [("fix", "🛠 Prepare fix"), ("reject", "✖️ Don't change")], ref=inv_id)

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
            r = conn.execute("SELECT message_id FROM messages WHERE thread_id=? ORDER BY sent_at DESC, id DESC LIMIT 1",
                             (t["thread_id"],)).fetchone()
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
        r = conn.execute("SELECT message_id FROM messages WHERE thread_id=? AND user_id=? ORDER BY sent_at DESC, id DESC "
                         "LIMIT 1", (t["thread_id"], t["reporter_user_id"])).fetchone()
        self.ask(conn, "verify", t["chat_id"], "🚀 " + say("verify", lang, code=t["code"], title=t["title"]),
                 [("works", say("opt_works", lang)), ("broken", say("opt_broken", lang))],
                 user_id=t["reporter_user_id"], reply_to=r[0] if r else None, thread_id=t["thread_id"],
                 ticket_id=t["id"], lang=lang)
        return f"{t['code']}: I asked {t['reporter_name'] or 'the reporter'} in the group to confirm it works."

    def close_command(self, conn, code: str) -> str:
        t = conn.execute("SELECT * FROM tickets WHERE code=?", (code.strip().upper(),)).fetchone()
        if not t:
            return "Usage: /close BD-0001"
        if t["status"] in ("closed", "duplicate"):
            return f"{t['code']} is already {t['status']}."
        self.close(conn, t, "resolved")
        return f"{t['code']} closed. Nothing was posted in the group."
