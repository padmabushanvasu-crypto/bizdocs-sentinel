"""SQLite storage. One file, WAL mode, survives restarts.

Exactly-once processing: an update's effects and the new polling offset are
committed in the same transaction, so a crash either replays the whole update
or none of it, and `updates_seen` blocks any duplicate.
"""
from __future__ import annotations

import json
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from . import usage

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS updates_seen (
    update_id   INTEGER PRIMARY KEY,
    processed_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS messages (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id             INTEGER NOT NULL,
    message_id          INTEGER NOT NULL,
    user_id             INTEGER,
    username            TEXT,
    full_name           TEXT,
    sent_at             INTEGER NOT NULL,
    edit_date           INTEGER NOT NULL DEFAULT 0,
    text                TEXT,
    caption             TEXT,
    reply_to_message_id INTEGER,
    media_kind          TEXT,
    file_id             TEXT,
    file_unique_id      TEXT,
    media_group_id      TEXT,
    raw_json            TEXT NOT NULL,
    received_at         REAL NOT NULL,
    status              TEXT NOT NULL DEFAULT 'new',
    UNIQUE (chat_id, message_id, edit_date)
);
CREATE INDEX IF NOT EXISTS ix_messages_status ON messages(status);

CREATE TABLE IF NOT EXISTS audit_log (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    ts        REAL NOT NULL,
    event     TEXT NOT NULL,
    actor_id  INTEGER,
    chat_id   INTEGER,
    detail    TEXT
);
CREATE INDEX IF NOT EXISTS ix_audit_event ON audit_log(event);

-- Outgoing Telegram actions. Written in the same transaction as the update
-- that caused them, sent afterwards, retried through internet outages.
CREATE TABLE IF NOT EXISTS outbox (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    action      TEXT NOT NULL,          -- send | send_pin | leave | edit | answer
    params      TEXT NOT NULL,          -- JSON
    created_at  REAL NOT NULL,
    attempts    INTEGER NOT NULL DEFAULT 0,
    last_error  TEXT,
    done_at     REAL,
    gave_up     INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS ix_outbox_pending ON outbox(done_at, gave_up);

-- Phase 2: downloaded files. One row per media message.
CREATE TABLE IF NOT EXISTS attachments (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    message_row_id  INTEGER NOT NULL REFERENCES messages(id),
    kind            TEXT NOT NULL,           -- photo | voice | audio | document | video | video_note
    file_id         TEXT NOT NULL,
    file_unique_id  TEXT,
    mime_type       TEXT,
    file_name       TEXT,                    -- original name for documents (display only)
    declared_size   INTEGER,
    duration        INTEGER,                 -- seconds, for voice/audio/video
    status          TEXT NOT NULL DEFAULT 'pending',  -- pending | done | too_large | skipped | failed
    local_path      TEXT,                    -- relative to data_dir
    size            INTEGER,
    sha256          TEXT,
    attempts        INTEGER NOT NULL DEFAULT 0,
    last_error      TEXT,
    next_try_at     REAL NOT NULL DEFAULT 0,
    created_at      REAL NOT NULL,
    downloaded_at   REAL,
    UNIQUE (message_row_id)
);
CREATE INDEX IF NOT EXISTS ix_attach_status ON attachments(status, next_try_at);

-- Phase 2: related messages grouped into one draft ticket ("thread").
CREATE TABLE IF NOT EXISTS threads (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id         INTEGER NOT NULL,
    starter_user_id INTEGER,
    status          TEXT NOT NULL DEFAULT 'open',   -- open | ready | (later phases: triaged, ...)
    opened_at       REAL NOT NULL,
    last_activity   REAL NOT NULL,
    ready_at        REAL,
    message_count   INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS ix_threads_status ON threads(status, last_activity);

-- Phase 3: speech-to-text of voice notes. The audio file is kept unchanged.
CREATE TABLE IF NOT EXISTS transcripts (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    attachment_id        INTEGER NOT NULL UNIQUE REFERENCES attachments(id),
    status               TEXT NOT NULL DEFAULT 'pending',  -- pending | done | failed | over_budget
    text                 TEXT,
    language_code        TEXT,
    language_probability REAL,
    provider             TEXT,
    model                TEXT,
    mode                 TEXT,
    pieces               INTEGER,
    billed_seconds       REAL NOT NULL DEFAULT 0,
    month                TEXT,                              -- YYYY-MM, for the spending cap
    attempts             INTEGER NOT NULL DEFAULT 0,
    last_error           TEXT,
    next_try_at          REAL NOT NULL DEFAULT 0,
    created_at           REAL NOT NULL,
    done_at              REAL
);
CREATE INDEX IF NOT EXISTS ix_transcripts_status ON transcripts(status, next_try_at);

-- Phase 4: tickets created from triaged threads.
CREATE TABLE IF NOT EXISTS tickets (
    id                     INTEGER PRIMARY KEY AUTOINCREMENT,
    code                   TEXT NOT NULL UNIQUE,          -- BD-0001
    thread_id              INTEGER NOT NULL UNIQUE REFERENCES threads(id),
    chat_id                INTEGER NOT NULL,
    reporter_user_id       INTEGER,
    reporter_name          TEXT,
    status                 TEXT NOT NULL,   -- triaged | needs_info | awaiting_owner | duplicate | closed ...
    category               TEXT,
    priority               TEXT,
    severity               TEXT,
    title                  TEXT,
    summary_en             TEXT,
    affected_area          TEXT,
    document_refs          TEXT,            -- JSON list
    defect_or_change       TEXT,
    original_language      TEXT,
    clarification_question TEXT,
    duplicate_of_id        INTEGER REFERENCES tickets(id),
    confidence             REAL,
    injection_detected     INTEGER NOT NULL DEFAULT 0,
    screenshot_findings    TEXT,
    report_count           INTEGER NOT NULL DEFAULT 1,
    ai_runs                INTEGER NOT NULL DEFAULT 0,
    last_ai_json           TEXT,
    created_at             REAL NOT NULL,
    updated_at             REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_tickets_status ON tickets(status);

CREATE TABLE IF NOT EXISTS ticket_events (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_id  INTEGER NOT NULL REFERENCES tickets(id),
    ts         REAL NOT NULL,
    event      TEXT NOT NULL,
    detail     TEXT
);

-- Phase 5: read-only investigations of the BizDocs code.
CREATE TABLE IF NOT EXISTS investigations (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_id    INTEGER NOT NULL REFERENCES tickets(id),
    status       TEXT NOT NULL,          -- queued | running | done | failed
    repo_sha     TEXT,                   -- exact code version investigated
    attempts     INTEGER NOT NULL DEFAULT 0,
    next_try_at  REAL NOT NULL DEFAULT 0,
    started_at   REAL,
    finished_at  REAL,
    turns        INTEGER,
    result_json  TEXT,
    error        TEXT,
    created_at   REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_inv_status ON investigations(status, next_try_at);

-- Phase 6: owner-requested fixes, each on its own sentinel/* branch. Approval (Phase 7)
-- binds to head_sha: any new commit means a new approval.
CREATE TABLE IF NOT EXISTS fixes (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_id        INTEGER NOT NULL REFERENCES tickets(id),
    investigation_id INTEGER REFERENCES investigations(id),
    status           TEXT NOT NULL,     -- queued | running | ready | no_fix | rejected | checks_failed | failed
    branch           TEXT,
    note             TEXT,              -- owner's note for Claude
    base_sha         TEXT,
    head_sha         TEXT,
    pushed           INTEGER NOT NULL DEFAULT 0,
    attempts         INTEGER NOT NULL DEFAULT 0,
    next_try_at      REAL NOT NULL DEFAULT 0,
    result_json      TEXT,
    diff             TEXT,
    error            TEXT,
    created_at       REAL NOT NULL,
    started_at       REAL,
    finished_at      REAL
);
CREATE INDEX IF NOT EXISTS ix_fixes_status ON fixes(status, next_try_at);

-- Phase 7a: questions with inline buttons.
CREATE TABLE IF NOT EXISTS prompts (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    token        TEXT NOT NULL,
    kind         TEXT NOT NULL,      -- intake | pick | clarify | verify | decision | fix | confirm_close
    chat_id      INTEGER NOT NULL,
    message_id   INTEGER,            -- known once Telegram accepted the message
    user_id      INTEGER,            -- who may answer (the administrator always may)
    thread_id    INTEGER REFERENCES threads(id),
    ticket_id    INTEGER REFERENCES tickets(id),
    ref          INTEGER,            -- fix: the investigation it is based on
    lang         TEXT NOT NULL DEFAULT 'en',
    text         TEXT NOT NULL,
    options      TEXT NOT NULL,      -- JSON [[value, label], ...]
    per_row      INTEGER NOT NULL DEFAULT 1,
    status       TEXT NOT NULL DEFAULT 'open',   -- open | answered | stale
    answer       TEXT,
    answer_label TEXT,
    answered_by  INTEGER,
    answered_at  REAL,
    created_at   REAL NOT NULL,
    expires_at   REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_prompts_open ON prompts(status, expires_at);

-- Phase 7b: approved deployments. One row per approval; approved_by + head_sha are the approval.
CREATE TABLE IF NOT EXISTS deployments (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    kind          TEXT NOT NULL,     -- deploy | rollback | external (merged on GitHub by the owner)
    fix_id        INTEGER REFERENCES fixes(id),
    ticket_id     INTEGER NOT NULL REFERENCES tickets(id),
    head_sha      TEXT NOT NULL,
    pr_number     INTEGER NOT NULL,
    branch        TEXT NOT NULL,
    status        TEXT NOT NULL,     -- approved | merging | owner_merge | building | checking | smoking | verified | ...
    approved_by   INTEGER,
    approved_at   REAL,
    rollback_sha  TEXT,              -- main before the merge
    merge_sha     TEXT,
    before_bundle TEXT,
    signed        INTEGER NOT NULL DEFAULT 0,   -- the approval was posted to GitHub for this commit
    note          TEXT,                          -- what could not be verified
    errors_at     REAL,                          -- when new app errors were looked up afterwards
    attempts      INTEGER NOT NULL DEFAULT 0,
    next_at       REAL NOT NULL DEFAULT 0,
    error         TEXT,
    created_at    REAL NOT NULL,
    updated_at    REAL NOT NULL,
    finished_at   REAL
);
-- The same commit can never be deployed twice at once.
CREATE UNIQUE INDEX IF NOT EXISTS ix_deploy_once ON deployments(head_sha)
    WHERE status IN ('approved','merging','owner_merge','building','checking','smoking','verified');

CREATE TABLE IF NOT EXISTS claude_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, kind TEXT NOT NULL, model TEXT, turns INTEGER
);

-- Messages the bot posted in the group, so a reply to the bot joins the right ticket.
CREATE TABLE IF NOT EXISTS bot_messages (
    chat_id    INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    thread_id  INTEGER,
    ticket_id  INTEGER,
    kind       TEXT,
    sent_at    REAL NOT NULL,
    PRIMARY KEY (chat_id, message_id)
);
"""

# Columns added after the first release. Applied once, in order, on startup.
MIGRATIONS = [
    ("messages", "thread_id", "ALTER TABLE messages ADD COLUMN thread_id INTEGER REFERENCES threads(id)"),
    ("threads", "ai_attempts", "ALTER TABLE threads ADD COLUMN ai_attempts INTEGER NOT NULL DEFAULT 0"),
    ("investigations", "kind", "ALTER TABLE investigations ADD COLUMN kind TEXT NOT NULL DEFAULT 'investigate'"),
    ("investigations", "note", "ALTER TABLE investigations ADD COLUMN note TEXT"),
    ("investigations", "interrupted", "ALTER TABLE investigations ADD COLUMN interrupted INTEGER NOT NULL DEFAULT 0"),
    ("investigations", "reply_kind", "ALTER TABLE investigations ADD COLUMN reply_kind TEXT"),
    ("investigations", "reply_ref", "ALTER TABLE investigations ADD COLUMN reply_ref INTEGER"),
    ("tickets", "session_id", "ALTER TABLE tickets ADD COLUMN session_id TEXT"),
    ("tickets", "fix_session_id", "ALTER TABLE tickets ADD COLUMN fix_session_id TEXT"),
    ("fixes", "mode", "ALTER TABLE fixes ADD COLUMN mode TEXT NOT NULL DEFAULT 'new'"),
    ("fixes", "parent_id", "ALTER TABLE fixes ADD COLUMN parent_id INTEGER"),
    ("fixes", "auto", "ALTER TABLE fixes ADD COLUMN auto INTEGER NOT NULL DEFAULT 0"),
    ("fixes", "pr_number", "ALTER TABLE fixes ADD COLUMN pr_number INTEGER"),
    ("fixes", "pr_closed", "ALTER TABLE fixes ADD COLUMN pr_closed INTEGER NOT NULL DEFAULT 0"),
    ("fixes", "interrupted", "ALTER TABLE fixes ADD COLUMN interrupted INTEGER NOT NULL DEFAULT 0"),
    ("prompts", "remind_at", "ALTER TABLE prompts ADD COLUMN remind_at REAL"),
    ("prompts", "reminders", "ALTER TABLE prompts ADD COLUMN reminders INTEGER NOT NULL DEFAULT 0"),
    ("tickets", "resolution", "ALTER TABLE tickets ADD COLUMN resolution TEXT"),
    ("tickets", "owner_approved", "ALTER TABLE tickets ADD COLUMN owner_approved INTEGER NOT NULL DEFAULT 0"),
    ("threads", "next_try_at", "ALTER TABLE threads ADD COLUMN next_try_at REAL NOT NULL DEFAULT 0"),
]


class Store:
    def __init__(self, path: Path | str):
        self.path = str(path)
        self.clock = time.time
        self.conn = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.executescript(SCHEMA)
        self.conn.executescript(usage.SCHEMA)
        self._migrate()

    def _migrate(self) -> None:
        for table, column, ddl in MIGRATIONS:
            cols = {r["name"] for r in self.conn.execute(f"PRAGMA table_info({table})")}
            if column not in cols:
                self.conn.execute(ddl)
        self.conn.execute("CREATE INDEX IF NOT EXISTS ix_messages_thread ON messages(thread_id)")

    def close(self) -> None:
        self.conn.close()

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield self.conn
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        else:
            self.conn.execute("COMMIT")

    # ---- settings -------------------------------------------------------
    def get(self, key: str, default: str | None = None) -> str | None:
        row = self.conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default

    def get_int(self, key: str, default: int | None = None) -> int | None:
        v = self.get(key)
        return int(v) if v is not None else default

    def set(self, key: str, value: Any, conn: sqlite3.Connection | None = None) -> None:
        (conn or self.conn).execute(
            "INSERT INTO settings(key,value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, str(value)),
        )

    # ---- dedupe ---------------------------------------------------------
    def seen(self, update_id: int) -> bool:
        return (
            self.conn.execute("SELECT 1 FROM updates_seen WHERE update_id=?", (update_id,)).fetchone()
            is not None
        )

    def mark_seen(self, conn: sqlite3.Connection, update_id: int) -> None:
        conn.execute(
            "INSERT OR IGNORE INTO updates_seen(update_id, processed_at) VALUES(?,?)",
            (update_id, time.time()),
        )

    # ---- audit ----------------------------------------------------------
    def audit(self, event: str, actor_id: int | None = None, chat_id: int | None = None,
              detail: Any = None, conn: sqlite3.Connection | None = None) -> None:
        if detail is not None and not isinstance(detail, str):
            detail = json.dumps(detail, ensure_ascii=False)
        (conn or self.conn).execute(
            "INSERT INTO audit_log(ts,event,actor_id,chat_id,detail) VALUES(?,?,?,?,?)",
            (self.clock(), event, actor_id, chat_id, detail),
        )

    # ---- messages -------------------------------------------------------
    def save_message(self, conn: sqlite3.Connection, row: dict[str, Any]) -> int | None:
        """Insert a message; return its row id, or None if it was a duplicate."""
        cols = ",".join(row)
        qs = ",".join("?" for _ in row)
        cur = conn.execute(f"INSERT OR IGNORE INTO messages({cols}) VALUES({qs})", tuple(row.values()))
        return cur.lastrowid if cur.rowcount == 1 else None

    # ---- outbox ---------------------------------------------------------
    def enqueue(self, conn: sqlite3.Connection, action: str, **params: Any) -> None:
        conn.execute(
            "INSERT INTO outbox(action,params,created_at) VALUES(?,?,?)",
            (action, json.dumps(params, ensure_ascii=False), time.time()),
        )

    def pending_outbox(self, limit: int = 20) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM outbox WHERE done_at IS NULL AND gave_up=0 ORDER BY id LIMIT ?", (limit,)
        ).fetchall()

    def outbox_result(self, oid: int, ok: bool, error: str | None = None, give_up: bool = False) -> None:
        if ok:
            self.conn.execute("UPDATE outbox SET done_at=?, attempts=attempts+1 WHERE id=?",
                              (time.time(), oid))
        else:
            self.conn.execute(
                "UPDATE outbox SET attempts=attempts+1, last_error=?, gave_up=? WHERE id=?",
                (error, 1 if give_up else 0, oid),
            )

    def count(self, table: str, where: str = "1=1", args: tuple = ()) -> int:
        assert table in {"messages", "audit_log", "updates_seen", "outbox", "attachments", "threads", "transcripts",
                         "tickets", "ticket_events", "bot_messages",
                         "investigations", "api_usage", "fixes", "prompts", "deployments", "claude_runs"}
        return self.conn.execute(f"SELECT COUNT(*) FROM {table} WHERE {where}", args).fetchone()[0]
