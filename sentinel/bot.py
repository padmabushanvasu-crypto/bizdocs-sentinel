"""BizDocs Sentinel — Phase 1: Telegram connectivity.

Responsibilities in this phase:
  * long-poll Telegram, resume from the last committed offset after restarts
  * lock the administrator to the Telegram account that proves the claim code
  * bind exactly one support group (admin sends /bind inside it)
  * store every group message (text, captions, media references) for later phases
  * ignore every other chat; leave groups that are not the bound group
  * never execute anything sent through Telegram; commands are a fixed allow-list
  * survive internet outages (backoff + durable outbox for replies)
"""
from __future__ import annotations

import hmac
import json
import logging
import sqlite3
import time
from typing import Any, Callable

from . import attachments as att
from .config import VERSION, Config, redact
from .db import Store
from .investigate import Investigator, RepoMirror
from .fixer import Fixer
from .claude_runner import ClaudeRunner
from .stt import SarvamClient, Transcriber
from . import pilot, usage
from .triage import Triage
from .buttons import Buttons
from . import menu
from .deployer import Deployer
from .threads import assign_thread, close_quiet_threads
from .telegram_api import NetworkError, TelegramAPI, TelegramError

log = logging.getLogger("sentinel")

MAX_CLAIM_FAILURES = 5
OUTBOX_MAX_ATTEMPTS = 8

AI_NOTICE = (
    "🤖 BizDocs Sentinel is now active in this group.\n\n"
    "Messages, screenshots, voice notes and documents posted here are processed by AI "
    "to investigate and fix BizDocs issues. Please do not share passwords, bank details "
    "or personal information here.\n\n"
    "இந்தக் குழுவில் பகிரப்படும் செய்திகள், படங்கள், குரல் பதிவுகள் மற்றும் ஆவணங்கள் "
    "BizDocs பிரச்சனைகளைத் தீர்க்க AI மூலம் செயலாக்கப்படுகின்றன. "
    "கடவுச்சொற்கள் அல்லது தனிப்பட்ட விவரங்களை இங்கே பகிர வேண்டாம்."
)

ADMIN_HELP = (
    "Admin commands:\n"
    "/needs · /now · /help – the everyday ones, also on the buttons\n"
    "/status – all technical details and counters\n"
    "/stop – emergency stop: end Claude now, nothing merges or goes live\n"
    "/auto on|off – prepare low-risk fixes without asking (never puts them live)\n"
    "/pilot – the live pilot: what is proven, what is missing · /pilot finish\n"
    "/drill – harmless practice release · /drill bad – one that must be stopped\n"
    "/deploys – recent deployments\n"
    "/pause – stop processing (messages are still saved)\n"
    "/resume – resume processing\n"
    "/voice – last 3 voice-note transcripts (private chat only)\n"
    "/usage – Sarvam spend and estimated credit left (private chat only)\n"
    "/tickets – open tickets · /ticket BD-0001 – details · /retry N – re-run a failed draft\n"
    "/report BD-0001 – investigation report · /investigate BD-0001 – investigate again\n"
    "/fix BD-0001 [note] – prepare a tested fix on its own branch (never merged)\n"
    "/fixes – recent fixes · /diff F3 – show a fix's change\n"
    "/done BD-0001 – only for changes made outside Sentinel: asks the reporter to confirm\n"
    "/close BD-0001 – close a ticket without posting in the group\n"
    "/bind – (inside the support group) authorise that group"
)

MEDIA_KINDS = ("photo", "voice", "audio", "video", "video_note", "document", "sticker", "animation")


def _full_name(user: dict | None) -> str | None:
    if not user:
        return None
    return " ".join(p for p in (user.get("first_name"), user.get("last_name")) if p) or None


def _command(msg: dict, bot_username: str | None) -> tuple[str | None, str]:
    """Return (command, args) if the message is a bot command addressed to us."""
    text = (msg.get("text") or "").strip()
    if not text.startswith("/"):
        return None, ""
    head, _, args = text.partition(" ")
    cmd, _, target = head[1:].partition("@")
    if target and bot_username and target.lower() != bot_username.lower():
        return None, ""  # command for a different bot
    return cmd.lower(), args.strip()


class Sentinel:
    def __init__(self, cfg: Config, store: Store, api: TelegramAPI,
                 sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.time):
        self.cfg = cfg
        self.store = store
        self.api = api
        self.sleep = sleep
        self.clock = store.clock = clock
        self.bot_id: int | None = None
        self.bot_username: str | None = None
        self.started_at = clock()
        self._offline_since: float | None = None
        self._abort = False
        self._menu_due = False
        self.downloader = att.Downloader(store, api, cfg.data_dir, cfg.bot_token,
                                         cfg.storage_cap_mb, clock=clock)
        prices = dict(usage.PRICES)
        prices[("sarvam", "stt")] = usage.Rate(cfg.sarvam_stt_rate_per_min / 60, "second", "INR", "ceil",
                                               f"Rs {cfg.sarvam_stt_rate_per_min}/min, rounded up per request")
        self.meter = usage.Meter(store.conn, prices, clock=clock)
        self.meter.ensure_pool("sarvam", cfg.sarvam_credit_inr, "INR")
        self.meter.backfill_sarvam_transcripts()
        self.transcriber = Transcriber(
            store, cfg.data_dir,
            SarvamClient(cfg.sarvam_api_key) if cfg.sarvam_api_key else None,
            cfg.stt_monthly_minutes, self._notify_admin, clock=clock, meter=self.meter)
        runner = ClaudeRunner(cfg.claude_bin, cfg.claude_model) if cfg.claude_auth else None
        if runner is not None and not runner.available():
            log.error("Claude Code is not installed or not runnable; triage is off.")
            runner = None
        self.triage = Triage(store, cfg.data_dir, runner, cfg.ai_daily_runs, self._notify_admin, clock=clock,
                             light_model=cfg.claude_triage_model)
        inv_runner = ClaudeRunner(cfg.claude_bin, cfg.claude_model) if runner is not None else None
        self.investigator = Investigator(
            store, cfg.data_dir, inv_runner,
            RepoMirror(cfg.work_root / "repos" / "bizdocs-V2", cfg.repo_url, cfg.repo_branch),
            cfg.investigations_daily, cfg.investigation_timeout_sec, self._notify_admin, clock=clock)
        fix_runner = ClaudeRunner(cfg.claude_bin, cfg.claude_model) if runner is not None else None
        self.fixer = Fixer(store, cfg, fix_runner, self.investigator, self._notify_admin, clock=clock)
        self.triage.work_root = self.investigator.work_root = cfg.work_root
        self.buttons = Buttons(store, self.fixer, clock=clock)
        self.triage.buttons = self.investigator.buttons = self.buttons
        self.deployer = Deployer(store, cfg, self.fixer, self.buttons, clock=clock)
        self.buttons.investigator, self.buttons.deployer = self.investigator, self.deployer
        self.buttons.save_owner_message = self._save_owner_message
        self.fixer.deployer = self.deployer
        self.investigator.app_errors = self.deployer.sentry.for_case
        self._backfill()

    def _notify_admin(self, text: str) -> None:
        if self.admin_id:
            with self.store.tx() as conn:
                self.store.enqueue(conn, "send", chat_id=self.admin_id, text=text)

    def _backfill(self) -> None:
        """Give messages saved before Phase 2 a thread and queue their files."""
        rows = self.store.conn.execute(
            "SELECT id, raw_json FROM messages WHERE thread_id IS NULL ORDER BY id").fetchall()
        if not rows:
            return
        with self.store.tx() as conn:
            for r in rows:
                assign_thread(conn, r["id"], self.cfg.thread_window_sec)
                media = att.media_of(json.loads(r["raw_json"]))
                if media:
                    att.queue(conn, r["id"], media[0], media[1], self.clock())
            self.store.audit("phase2_backfill", detail={"messages": len(rows)}, conn=conn)

    # ------------------------------------------------------------------ state
    @property
    def admin_id(self) -> int | None:
        return self.store.get_int("admin_user_id")

    @property
    def group_id(self) -> int | None:
        return self.store.get_int("group_chat_id")

    @property
    def paused(self) -> bool:
        return self.store.get("paused", "0") == "1"

    # ------------------------------------------------------------------ startup
    def connect(self) -> None:
        me = self.api.get_me()
        self.bot_id = me["id"]
        self.bot_username = me.get("username")
        log.info("Connected to Telegram as @%s (id %s)", self.bot_username, self.bot_id)
        self.store.audit("startup", detail={"version": VERSION, "bot": self.bot_username})
        if self.admin_id:
            self._install_menu()
            if self.store.get("menu_shown") != "1":   # once, after the update that brought the buttons
                with self.store.tx() as conn:
                    self.store.set("menu_shown", "1", conn)
                    self.store.enqueue(conn, "send", chat_id=self.admin_id, keys=True,
                                       text="🆕 You now have buttons for everyday things.\n\n" + menu.HELP)

    def _install_menu(self) -> None:
        try:
            menu.install(self.api, self.admin_id)
        except (NetworkError, TelegramError) as e:   # only a convenience: never keeps Sentinel from working
            log.warning("could not set the command menu: %s", e)

    # ------------------------------------------------------------------ polling
    def poll_once(self) -> int:
        """One getUpdates round. Returns number of updates processed."""
        offset = self.store.get_int("tg_offset")
        # Short poll while files are waiting, so downloads are not held up.
        busy = (self.downloader.has_work() or self.transcriber.has_work() or self.triage.has_work()
                or self.investigator.has_work() or self.fixer.has_work())
        timeout = 1 if busy else 10 if self.deployer.active() else self.cfg.poll_timeout
        updates = self.api.get_updates(offset, timeout)
        for upd in updates:
            self.process_update(upd)
        return len(updates)

    def process_update(self, upd: dict) -> None:
        uid = upd["update_id"]
        if self.store.seen(uid):
            with self.store.tx() as conn:
                self.store.set("tg_offset", uid + 1, conn)
            return
        with self.store.tx() as conn:
            conn.execute("SAVEPOINT upd")
            try:
                self._dispatch(conn, upd)
            except Exception as e:  # a bad update must never wedge the queue, nor half-apply
                conn.execute("ROLLBACK TO upd")
                log.exception("update %s failed", uid)
                self.store.audit("update_error", detail={"update_id": uid,
                                 "error": redact(repr(e), self.cfg.bot_token)}, conn=conn)
            self.store.mark_seen(conn, uid)
            self.store.set("tg_offset", uid + 1, conn)

    def _dispatch(self, conn: sqlite3.Connection, upd: dict) -> None:
        if "my_chat_member" in upd:
            self._on_membership(conn, upd["my_chat_member"])
        elif "message" in upd:
            self._on_message(conn, upd["message"], edited=False)
        elif "edited_message" in upd:
            self._on_message(conn, upd["edited_message"], edited=True)
        elif "callback_query" in upd:
            self.buttons.on_callback(conn, upd["callback_query"])

    # ------------------------------------------------------------------ handlers
    def _on_membership(self, conn: sqlite3.Connection, m: dict) -> None:
        chat = m["chat"]
        status = m.get("new_chat_member", {}).get("status")
        actor = m.get("from", {}).get("id")
        self.store.audit("membership", actor, chat["id"],
                         {"status": status, "title": chat.get("title")}, conn)
        if status not in ("member", "administrator") or chat["type"] == "private":
            return
        gid = self.group_id
        if gid is not None and chat["id"] != gid:
            self.store.audit("left_unauthorised_group", actor, chat["id"], chat.get("title"), conn)
            self.store.enqueue(conn, "leave", chat_id=chat["id"])
            return
        if gid is None and self.admin_id:
            self.store.enqueue(conn, "send", chat_id=self.admin_id,
                               text=f"I was added to “{chat.get('title')}”. "
                                    "Send /bind inside that group to make it the support group.")

    def _on_message(self, conn: sqlite3.Connection, msg: dict, edited: bool) -> None:
        chat = msg["chat"]
        user = msg.get("from") or {}
        if user.get("is_bot"):
            return

        # Group upgraded to a supergroup: Telegram gives it a new id.
        if msg.get("migrate_to_chat_id") and chat["id"] == self.group_id:
            self.store.set("group_chat_id", msg["migrate_to_chat_id"], conn)
            self.store.audit("group_migrated", None, chat["id"],
                             {"new_id": msg["migrate_to_chat_id"]}, conn)
            return

        cmd, args = _command(msg, self.bot_username) if not edited else (None, "")

        if chat["type"] == "private":
            self._on_private(conn, msg, user, cmd, args)
            return

        gid = self.group_id
        if gid is None:
            if cmd == "bind":
                self._bind(conn, msg, user)
            return  # nothing is stored until a group is authorised

        if chat["id"] != gid:
            self.store.audit("ignored_other_group", user.get("id"), chat["id"], None, conn)
            return

        if cmd:
            self._group_command(conn, msg, user, cmd)
            return

        self._store_group_message(conn, msg, user, edited)

    def _on_private(self, conn, msg, user, cmd, args) -> None:
        uid = user.get("id")
        if cmd == "claim":
            self._claim(conn, msg, user, args)
            return
        if uid is not None and uid == self.admin_id:
            if not cmd:
                note_open = conn.execute("SELECT 1 FROM prompts WHERE kind='note' AND status='open'").fetchone() is not None
                cmd, args = menu.command_for(msg.get("text"), bool(msg.get("reply_to_message")), note_open)
            if cmd in ("needs", "now", "more",
                       "status", "pause", "resume", "help", "start", "voice", "tickets", "ticket", "retry",
                       "report", "investigate", "usage", "fix", "fixes", "diff", "done", "close",
                       "stop", "auto", "deploys", "pilot", "drill"):
                self._admin_command(conn, msg["chat"]["id"], cmd, args)
            elif cmd or not self.buttons.owner_message(conn, msg):
                self.store.enqueue(conn, "send", chat_id=uid, text=menu.HELP, keys=True)
            return
        # Anyone else: say nothing useful, store nothing they sent.
        self.store.audit("private_message_ignored", uid, msg["chat"]["id"], None, conn)
        if cmd == "start":
            self.store.enqueue(conn, "send", chat_id=msg["chat"]["id"],
                               text="Please report BizDocs issues in the BizDocs support group.")

    def _claim(self, conn, msg, user, code: str) -> None:
        uid = user.get("id")
        chat_id = msg["chat"]["id"]
        if self.admin_id is not None:
            self.store.audit("claim_rejected_already_claimed", uid, chat_id, None, conn)
            self.store.enqueue(conn, "send", chat_id=chat_id, text="This bot already has an administrator.")
            return
        failures = self.store.get_int("claim_failures", 0) or 0
        if failures >= MAX_CLAIM_FAILURES:
            self.store.audit("claim_locked", uid, chat_id, None, conn)
            self.store.enqueue(conn, "send", chat_id=chat_id,
                               text="Claiming is locked after too many wrong codes. Re-run the installer.")
            return
        if code and hmac.compare_digest(code.encode(), self.cfg.claim_code.encode()):
            self.store.set("admin_user_id", uid, conn)
            self.store.set("admin_name", _full_name(user) or "", conn)
            self.store.audit("admin_claimed", uid, chat_id, {"username": user.get("username")}, conn)
            self.store.enqueue(conn, "send", chat_id=chat_id,
                               text="✅ You are now the BizDocs Sentinel administrator.\n\n"
                                    "Next: open the support group and send /bind there.\n\n" + menu.HELP, keys=True)
            self.store.set("menu_shown", "1", conn)
            self._menu_due = True   # set after this update is saved
        else:
            self.store.set("claim_failures", failures + 1, conn)
            self.store.audit("claim_failed", uid, chat_id, {"attempt": failures + 1}, conn)
            self.store.enqueue(conn, "send", chat_id=chat_id, text="That code is not correct.")

    def _bind(self, conn, msg, user) -> None:
        uid = user.get("id")
        chat = msg["chat"]
        if uid is None or uid != self.admin_id:
            self.store.audit("unauthorised_command", uid, chat["id"], {"command": "bind"}, conn)
            return  # stay silent in an unbound group
        self.store.set("group_chat_id", chat["id"], conn)
        self.store.set("group_title", chat.get("title") or "", conn)
        self.store.audit("group_bound", uid, chat["id"], {"title": chat.get("title")}, conn)
        self.store.enqueue(conn, "send_pin", chat_id=chat["id"], text=AI_NOTICE)
        self.store.enqueue(conn, "send", chat_id=uid,
                           text=f"✅ “{chat.get('title')}” is now the authorised support group "
                                f"(id {chat['id']}). The AI notice has been posted there.")

    def _group_command(self, conn, msg, user, cmd: str) -> None:
        uid = user.get("id")
        chat_id = msg["chat"]["id"]
        if cmd == "bind" and uid == self.admin_id:
            self.store.enqueue(conn, "send", chat_id=chat_id, text="This group is already authorised.",
                               reply_to=msg["message_id"])
            return
        if cmd in ("status", "pause", "resume", "bind", "help", "stop"):
            if uid != self.admin_id:
                self.store.audit("unauthorised_command", uid, chat_id, {"command": cmd}, conn)
                self.store.enqueue(conn, "send", chat_id=chat_id, reply_to=msg["message_id"],
                                   text="Only the administrator can use this command.")
                return
            self._admin_command(conn, chat_id, cmd)
            return
        # Unknown /something from an employee: keep it as an ordinary message.
        self._store_group_message(conn, msg, user, edited=False)

    def _admin_command(self, conn, chat_id: int, cmd: str, args: str = "") -> None:
        if cmd == "stop":
            self.store.set("paused", "1", conn)
            self.store.audit("emergency_stop", self.admin_id, chat_id, None, conn)
            self._abort = True   # carried out right after this update is saved
            text = ("🛑 Stopped. Claude is being ended now, and nothing new starts, merges or goes live. Messages are "
                    "still saved. A change already merged finishes at Vercel. /resume continues where it was.")
        elif cmd == "auto":
            if args.strip().lower() == "on" and pilot.active(self.store):
                self.store.enqueue(conn, "send", chat_id=chat_id, text="Only after the live pilot. See /pilot.")
                return
            if args.strip().lower() in ("on", "off"):
                self.store.set("autofix", "1" if args.strip().lower() == "on" else "0", conn)
                self.store.audit("autofix", self.admin_id, chat_id, args.strip().lower(), conn)
            text = ("Low-risk fixes are prepared without asking: "
                    + ("ON" if self.store.get("autofix", "0") == "1" else "OFF")
                    + ". Going live always needs your approval. Change with /auto on or /auto off.")
        elif cmd == "pilot" and chat_id == self.admin_id:
            text = pilot.command(self.store, conn, args.strip().lower())
        elif cmd == "drill" and chat_id == self.admin_id:
            text = self.deployer.drill(conn, args.strip().lower() == "bad")
        elif cmd == "deploys":
            text = self.deployer.list_text()
        elif cmd == "pause":
            self.store.set("paused", "1", conn)
            self.store.audit("paused", self.admin_id, chat_id, None, conn)
            text = "⏸ Paused. Messages are still saved; nothing will be processed."
        elif cmd == "resume":
            self.store.set("paused", "0", conn)
            self.store.audit("resumed", self.admin_id, chat_id, None, conn)
            text = "▶️ Resumed."
        elif cmd == "status":
            text = self.status_text()
        elif cmd == "needs" and chat_id == self.admin_id:
            return menu.needs(self, conn)
        elif cmd == "now" and chat_id == self.admin_id:
            text = menu.now(self)
        elif cmd == "more" and chat_id == self.admin_id:
            text = ADMIN_HELP
        elif cmd == "usage" and chat_id == self.admin_id:
            text = usage.summary_text(usage.summary(self.store.conn, self.clock(), self.cfg.timezone))
        elif cmd == "voice" and chat_id == self.admin_id:
            text = self.recent_transcripts()
        elif cmd == "tickets" and chat_id == self.admin_id:
            text = self.ticket_list()
        elif cmd == "ticket" and chat_id == self.admin_id:
            text = self.ticket_detail(args)
        elif cmd == "retry" and chat_id == self.admin_id:
            text = self.retry_thread(conn, args)
        elif cmd == "report" and chat_id == self.admin_id:
            from .investigate import split_message
            parts = split_message(self.investigator.last_report(args))
            for extra in parts[:-1]:
                self.store.enqueue(conn, "send", chat_id=chat_id, text=extra)
            text = parts[-1]
        elif cmd == "investigate" and chat_id == self.admin_id:
            text = self.investigator.requeue(args.strip()) if args.strip() else "Usage: /investigate BD-0001"
        elif cmd == "fix" and chat_id == self.admin_id:
            text = self.fixer.request(conn, args)
        elif cmd == "done" and chat_id == self.admin_id:
            text = self.buttons.mark_live(conn, args)
        elif cmd == "close" and chat_id == self.admin_id:
            text = self.buttons.close_command(conn, args)
        elif cmd == "fixes" and chat_id == self.admin_id:
            text = self.fixer.list_text()
        elif cmd == "diff" and chat_id == self.admin_id:
            parts = self.fixer.diff_text(args)
            for extra in parts[:-1]:
                self.store.enqueue(conn, "send", chat_id=chat_id, text=extra)
            text = parts[-1]
        else:
            text = menu.HELP if chat_id == self.admin_id else ADMIN_HELP
        self.store.enqueue(conn, "send", chat_id=chat_id, text=text, keys=chat_id == self.admin_id)

    def _save_owner_message(self, conn, msg, thread_id: int) -> int | None:
        """The owner's private words about a ticket, kept with that ticket."""
        return self._store_group_message(conn, msg, msg.get("from") or {}, edited=False, thread_id=thread_id)

    def _store_group_message(self, conn, msg, user, edited: bool, thread_id: int | None = None) -> int | None:
        kind, file_id, file_uid = None, None, None
        for k in MEDIA_KINDS:
            if k in msg:
                kind = k
                obj = msg[k][-1] if k == "photo" else msg[k]  # largest photo size
                file_id, file_uid = obj.get("file_id"), obj.get("file_unique_id")
                break
        row = {
            "chat_id": msg["chat"]["id"],
            "message_id": msg["message_id"],
            "user_id": user.get("id"),
            "username": user.get("username"),
            "full_name": _full_name(user),
            "sent_at": msg.get("date", 0),
            "edit_date": msg.get("edit_date", 0) if edited else 0,
            "text": msg.get("text"),
            "caption": msg.get("caption"),
            "reply_to_message_id": (msg.get("reply_to_message") or {}).get("message_id"),
            "media_kind": kind,
            "file_id": file_id,
            "file_unique_id": file_uid,
            "media_group_id": msg.get("media_group_id"),
            "raw_json": json.dumps(msg, ensure_ascii=False),
            "received_at": self.clock(),
        }
        row_id = self.store.save_message(conn, row)
        if row_id is None:
            self.store.audit("duplicate_message", user.get("id"), msg["chat"]["id"],
                             {"message_id": msg["message_id"]}, conn)
            return None
        if thread_id is None:
            assign_thread(conn, row_id, self.cfg.thread_window_sec)
        else:
            conn.execute("UPDATE messages SET thread_id=? WHERE id=?", (thread_id, row_id))
        media = att.media_of(msg)
        if media and not edited:
            att.queue(conn, row_id, media[0], media[1], self.clock())
        return row_id

    # ------------------------------------------------------------------ housekeeping
    def housekeeping(self) -> None:
        if self._menu_due:
            self._menu_due = False
            self._install_menu()
        if self._abort:
            self._abort = False
            self.investigator.abort()
            self.fixer.abort()
        self.deployer.tick(self.paused)
        self.downloader.run()
        if not self.paused:
            self.transcriber.run()
            self.buttons.run_notes()
        with self.store.tx() as conn:
            ready = close_quiet_threads(conn, self.cfg.thread_quiet_sec, self.clock())
            self.buttons.expire(conn)
            for tid in ready:
                self.store.audit("thread_ready", chat_id=self.group_id, detail={"thread": tid}, conn=conn)
        # Understand one ready draft per cycle, once its voice notes are transcribed.
        # On a small server only one Claude process runs at a time.
        claude_free = self.cfg.parallel_ai or not (self.investigator.busy() or self.fixer.busy())
        if not self.paused and not self.transcriber.has_work() and claude_free:
            self.triage.run()
        # Investigations and fixes run in the background; finishing one is always allowed.
        # Only one of them runs at a time (one Claude process on a small server).
        self.investigator.tick(allow_start=not self.paused and not self.triage.has_work()
                               and not self.fixer.busy())
        self.fixer.tick(allow_start=not self.paused and not self.triage.has_work()
                        and not self.investigator.busy())

    # ------------------------------------------------------------------ outbox
    def flush_outbox(self) -> None:
        for item in self.store.pending_outbox():
            p = json.loads(item["params"])
            try:
                if item["action"] == "send":
                    markup = self.buttons.markup(p["prompt_id"]) if p.get("prompt_id") else None
                    if p.get("prompt_id") and markup is None:  # answered or replaced before it was sent
                        self.store.outbox_result(item["id"], True)
                        continue
                    if markup is None and p.get("keys") and p["chat_id"] == self.admin_id:
                        markup = menu.KEYBOARD
                    extra = {"reply_markup": markup} if markup else {}
                    sent = self.api.send_message(p["chat_id"], p["text"], p.get("reply_to"), **extra)
                    if markup and p.get("prompt_id") and isinstance(sent, dict):
                        self.buttons.sent(p["prompt_id"], sent["message_id"])
                    if p.get("thread_id") and isinstance(sent, dict) and sent.get("message_id"):
                        self.store.conn.execute(
                            "INSERT OR IGNORE INTO bot_messages(chat_id, message_id, thread_id, ticket_id, kind, sent_at) "
                            "VALUES(?,?,?,?,?,?)", (p["chat_id"], sent["message_id"], p["thread_id"],
                                                    p.get("ticket_id"), p.get("kind"), self.clock()))
                elif item["action"] == "send_pin":
                    sent = self.api.send_message(p["chat_id"], p["text"])
                    try:
                        self.api.pin(p["chat_id"], sent["message_id"])
                    except TelegramError:
                        pass  # bot is not a group admin; the notice is still posted
                elif item["action"] == "edit":
                    self.api.edit_message(p["chat_id"], p["message_id"], p["text"])
                elif item["action"] == "answer":
                    self.api.answer_callback(p["callback_id"], p["text"], p["alert"])
                elif item["action"] == "leave":
                    self.api.leave_chat(p["chat_id"])
                self.store.outbox_result(item["id"], True)
            except NetworkError as e:
                self.store.outbox_result(item["id"], False, str(e))
                raise  # stop flushing; the main loop backs off
            except TelegramError as e:
                if e.retry_after:
                    self.store.outbox_result(item["id"], False, str(e))
                    self.sleep(min(e.retry_after, 60))
                    return
                give_up = item["attempts"] + 1 >= OUTBOX_MAX_ATTEMPTS or 400 <= e.code < 500
                self.store.outbox_result(item["id"], False, str(e), give_up=give_up)

    # ------------------------------------------------------------------ status
    def status_text(self) -> str:
        c = self.store.count
        last_ok = self.store.get("last_poll_ok")
        ago = f"{int(self.clock() - float(last_ok))}s ago" if last_ok else "never"
        up_min = int((self.clock() - self.started_at) / 60)
        files_done = c("attachments", "status='done'")
        files_wait = c("attachments", "status='pending'")
        files_bad = c("attachments", "status IN ('failed','too_large','skipped')")
        t_open = c("threads", "status='open'")
        t_ready = c("threads", "status='ready'")
        if self.transcriber.enabled:
            used = int(self.transcriber.used_seconds_this_month() / 60)
            v_done = c("transcripts", "status='done'")
            v_wait = c("transcripts", "status='pending'")
            stt = (f"Voice notes transcribed: {v_done} ({v_wait} waiting) · "
                   f"{used}/{self.cfg.stt_monthly_minutes} min this month")
        else:
            stt = "Voice notes transcribed: off (no Sarvam key)"
        if self.triage.enabled:
            k_open = c("tickets", "status='triaged'")
            k_info = c("tickets", "status='needs_info'")
            k_owner = c("tickets", "status='awaiting_owner'")
            k_inv = c("tickets", "status='investigated'")
            i_q = c("investigations", "status='queued'")
            i_run = "1 running" if self.investigator.busy() else "none running"
            k_fix = c("tickets", "status='fix_ready'")
            f_q = c("fixes", "status='queued'")
            f_run = "1 running" if self.fixer.busy() else "none running"
            ai = (f"Claude: on · {self.triage.runs_today()}/{self.cfg.ai_daily_runs} triage, "
                  f"{self.investigator.runs_today()}/{self.cfg.investigations_daily} investigations, "
                  f"{self.fixer.runs_today()}/{self.cfg.fixes_daily} fixes today\n"
                  f"Tickets: {k_open} open, {k_inv} investigated, {k_info} waiting for reply, "
                  f"{k_owner} need your decision, {k_fix} fix ready\nInvestigations: {i_run}, {i_q} queued\n"
                  f"Fixes: {f_run}, {f_q} queued")
        else:
            ai = "Claude: off (no token on the server)"
        today = self.clock() - self.clock() % 86400
        runs = self.store.conn.execute("SELECT COALESCE(model,'?') m, COUNT(*) n FROM claude_runs WHERE ts>=? GROUP BY m "
                                       "ORDER BY n DESC", (today,)).fetchall()
        dep = self.deployer.active()
        ai += ("\nClaude runs today: " + (", ".join(f"{r['m']} {r['n']}" for r in runs) or "none")
               + "\nDeployment: " + (f"D{dep['id']} {dep['status'].replace('_', ' ')}" if dep else "none running")
               + f" · low-risk fixes without asking: {'on' if self.store.get('autofix', '0') == '1' else 'off'}"
               + f"\nPilot: {'running' if pilot.active(self.store) else 'finished'}"
               + f" · merges by: {'deploy app' if self.deployer.app else 'you, on GitHub'}"
               + f" · app errors: {'Sentry' if self.deployer.sentry.enabled else 'not connected'}")
        return (
            f"BizDocs Sentinel v{VERSION}\n"
            f"Mode: {'⏸ paused' if self.paused else '▶️ running'} · {self.fixer.mode_text()}\n"
            f"Group: {self.store.get('group_title') or 'not bound'}\n"
            f"Messages saved: {c('messages')}\n"
            f"Files saved: {files_done} ({files_wait} waiting, {files_bad} not saved)\n"
            f"Draft tickets: {t_open} collecting, {t_ready} ready\n"
            f"{stt}\n"
            f"{ai}\n"
            f"Unsent replies: {c('outbox', 'done_at IS NULL AND gave_up=0')}\n"
            f"Last Telegram contact: {ago}\n"
            f"Uptime: {up_min} min"
        )

    def ticket_list(self) -> str:
        rows = self.store.conn.execute(
            "SELECT code, status, priority, title, report_count FROM tickets "
            "WHERE status NOT IN ('closed','duplicate') ORDER BY "
            "CASE priority WHEN 'P1' THEN 1 WHEN 'P2' THEN 2 WHEN 'P3' THEN 3 ELSE 4 END, id DESC LIMIT 25").fetchall()
        if not rows:
            return "No open tickets." if self.triage.enabled else \
                "No tickets yet. Claude is not set up on the server, so drafts are waiting."
        icon = {"triaged": "📝", "needs_info": "❓", "awaiting_owner": "⚖️", "investigated": "🔎", "fix_ready": "🛠",
                "awaiting_verification": "🚀", "reopened": "🔁"}
        return "\n".join(f"{icon.get(r['status'], '•')} {r['code']} {r['priority']} {r['title']}"
                         + (f" (×{r['report_count']})" if r["report_count"] > 1 else "") for r in rows) \
            + (f"\n\n📝 new · ❓ waiting for the team · ⚖️ your decision · 🔎 investigated · 🛠 fix ready · 🚀 being "
               f"checked · 🔁 reopened\nSend a code, such as {rows[0]['code']}, to see it.")

    def ticket_detail(self, code: str) -> str:
        t = self.store.conn.execute("SELECT * FROM tickets WHERE code=?", (code.strip().upper(),)).fetchone()
        if not t:
            return "Ticket not found. Use /tickets to see codes."
        refs = ", ".join(json.loads(t["document_refs"] or "[]")) or "—"
        return (f"{t['code']} · {t['status'].replace('_', ' ')} · {t['priority']}/{t['severity']}\n{t['title']}\n"
                f"Area: {t['affected_area'] or '—'} · Docs: {refs}\nReporter: {t['reporter_name'] or '?'} · "
                f"reports: {t['report_count']}\n\n{(t['summary_en'] or '')[:1500]}"
                + (f"\n\nAsked: {t['clarification_question']}" if t["status"] == "needs_info" else "") + menu.next_steps(t))

    def retry_thread(self, conn, arg: str) -> str:
        try:
            tid = int(arg.strip().lstrip("Tt"))
        except ValueError:
            return "Usage: /retry 12"
        cur = conn.execute("UPDATE threads SET status='ready', ai_attempts=0, next_try_at=0, ready_at=? "
                           "WHERE id=? AND status IN ('triage_failed','ignored')", (self.clock(), tid))
        return f"Draft T{tid} queued again." if cur.rowcount else "That draft is not failed or ignored."

    def recent_transcripts(self, n: int = 3) -> str:
        rows = self.store.conn.execute(
            "SELECT t.status, t.text, t.language_code, t.billed_seconds, t.last_error, m.full_name "
            "FROM transcripts t JOIN attachments a ON a.id=t.attachment_id "
            "JOIN messages m ON m.id=a.message_row_id ORDER BY t.id DESC LIMIT ?", (n,)).fetchall()
        if not self.transcriber.enabled:
            return "Speech-to-text is not set up yet (no Sarvam key on the server)."
        if not rows:
            return "No voice notes transcribed yet."
        out = []
        for r in rows:
            who = r["full_name"] or "someone"
            if r["status"] == "done":
                out.append(f"🎙 {who} · {int(r['billed_seconds'])}s · {r['language_code'] or '?'}\n{r['text'] or '(silence)'}")
            else:
                out.append(f"🎙 {who} · {r['status']}" + (f" ({r['last_error']})" if r["last_error"] else ""))
        return "\n\n".join(out)

    # ------------------------------------------------------------------ main loop
    def run_forever(self, stop: Callable[[], bool] = lambda: False) -> None:
        backoff = 2.0
        while not stop():
            try:
                if self.bot_id is None:
                    self.connect()
                self.flush_outbox()
                self.poll_once()
                self.flush_outbox()
                self.housekeeping()
                self.store.set("last_poll_ok", self.clock())
                if self._offline_since is not None:
                    mins = int((self.clock() - self._offline_since) / 60)
                    log.info("Telegram reachable again after %s min", mins)
                    self.store.audit("network_restored", detail={"offline_minutes": mins})
                    if mins >= 10 and self.admin_id:
                        with self.store.tx() as conn:
                            self.store.enqueue(conn, "send", chat_id=self.admin_id,
                                               text=f"⚠️ Sentinel lost its internet connection for "
                                                    f"{mins} min. It has caught up; no messages were lost.")
                    self._offline_since = None
                backoff = 2.0
            except NetworkError as e:
                if self._offline_since is None:
                    self._offline_since = self.clock()
                    self.store.audit("network_down", detail=str(e))
                log.warning("Telegram unreachable (%s); retrying in %.0fs", e, backoff)
                self.sleep(backoff)
                backoff = min(backoff * 2, 60)
            except TelegramError as e:
                if e.code == 401:
                    log.critical("Telegram rejected the bot token. Fix it and restart.")
                    self.store.audit("token_rejected")
                    raise
                if e.code == 409:
                    log.error("Another copy of this bot is polling Telegram. Waiting.")
                wait = e.retry_after or backoff
                self.sleep(wait)
                backoff = min(backoff * 2, 60)
