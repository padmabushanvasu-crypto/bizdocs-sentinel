"""Group related group messages into draft tickets ("threads").

Rules, first match wins:
  1. An edit belongs with the message it edits.
  2. A reply belongs with the message it replies to.
  3. Photos sent together as an album belong together.
  4. A message from someone who posted in an open thread in the last
     few minutes continues that thread (people send text, then a
     screenshot, then a voice note).
  5. Otherwise it starts a new thread.

A thread becomes `ready` after a quiet period with no new messages; later
phases pick up ready threads. Linking different people's reports of the same
problem is a language task and happens in Phase 4 (duplicate detection).
"""
from __future__ import annotations

import sqlite3
import time


def _thread_of(conn: sqlite3.Connection, where: str, args: tuple) -> int | None:
    row = conn.execute(
        f"SELECT thread_id FROM messages WHERE {where} AND thread_id IS NOT NULL "
        "ORDER BY id DESC LIMIT 1", args
    ).fetchone()
    return row[0] if row else None


def assign_thread(conn: sqlite3.Connection, msg_row_id: int, window_sec: int) -> tuple[int, str]:
    """Attach a stored message to a thread. Returns (thread_id, rule_used)."""
    m = conn.execute("SELECT * FROM messages WHERE id=?", (msg_row_id,)).fetchone()
    chat, uid, sent = m["chat_id"], m["user_id"], m["sent_at"]

    tid, rule = None, ""
    if m["edit_date"]:
        tid, rule = _thread_of(conn, "chat_id=? AND message_id=? AND id<>?",
                               (chat, m["message_id"], msg_row_id)), "edit"
    if tid is None and m["reply_to_message_id"]:
        tid, rule = _thread_of(conn, "chat_id=? AND message_id=?",
                               (chat, m["reply_to_message_id"])), "reply"
        if tid is None:  # a reply to one of the bot's own messages (e.g. a clarification question)
            row = conn.execute("SELECT thread_id FROM bot_messages WHERE chat_id=? AND message_id=?",
                               (chat, m["reply_to_message_id"])).fetchone()
            if row and row[0]:
                tid, rule = row[0], "reply_to_bot"
    if tid is None and m["media_group_id"]:
        tid, rule = _thread_of(conn, "chat_id=? AND media_group_id=? AND id<>?",
                               (chat, m["media_group_id"], msg_row_id)), "album"
    if tid is None and uid is not None:
        row = conn.execute(
            "SELECT m.thread_id, m.sent_at FROM messages m JOIN threads t ON t.id=m.thread_id "
            "WHERE m.chat_id=? AND m.user_id=? AND t.status='open' AND m.id<>? "
            "ORDER BY m.sent_at DESC, m.id DESC LIMIT 1",
            (chat, uid, msg_row_id),
        ).fetchone()
        if row and sent - row["sent_at"] <= window_sec:
            tid, rule = row["thread_id"], "same_sender"

    if tid is None:
        cur = conn.execute(
            "INSERT INTO threads(chat_id, starter_user_id, opened_at, last_activity) VALUES(?,?,?,?)",
            (chat, uid, sent, sent),
        )
        tid, rule = cur.lastrowid, "new"

    conn.execute("UPDATE messages SET thread_id=? WHERE id=?", (tid, msg_row_id))
    # New information reopens a thread that has not been picked up yet.
    conn.execute(
        "UPDATE threads SET message_count=message_count+1, "
        "last_activity=MAX(last_activity, ?), "
        "status=CASE WHEN status IN ('ready','triaged','ignored','awaiting_intake') THEN 'open' ELSE status END, "
        "ready_at=CASE WHEN status IN ('ready','triaged','ignored','awaiting_intake') THEN NULL ELSE ready_at END "
        "WHERE id=?",
        (sent, tid),
    )
    return tid, rule


def close_quiet_threads(conn: sqlite3.Connection, quiet_sec: int, now: float | None = None) -> list[int]:
    """Mark open threads with no activity for `quiet_sec` as ready. Returns their ids."""
    now = time.time() if now is None else now
    rows = conn.execute(
        "SELECT id FROM threads WHERE status='open' AND last_activity <= ?", (now - quiet_sec,)
    ).fetchall()
    ids = [r[0] for r in rows]
    if ids:
        conn.executemany("UPDATE threads SET status='ready', ready_at=? WHERE id=?",
                         [(now, i) for i in ids])
    return ids
