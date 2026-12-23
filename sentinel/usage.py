"""Paid-API usage meter: a local ledger of every billable call, per provider.

Why local: Sarvam has no public balance/usage API (the balance is only shown in
the dashboard), so spend is metered here from what Sarvam actually bills:
audio seconds per successful request, rounded UP to the whole second per
request, times the plan rate (pay-as-you-go: Rs 0.49/min, excl. GST).

Design
* `api_usage` holds one row per successful billable request. `request_key` is
  UNIQUE (the provider's request id when it gives one, else a random id made
  once per HTTP call), so a row can never be counted twice.
* Credit is tracked per provider "pool". The remaining balance is estimated as
  (last known balance) - (metered spend since then). The last known balance is
  the starting credit, or a reading from the provider dashboard recorded with
  `sentinel-usage sync`, which also absorbs anything the meter cannot see
  (e.g. the 1-second test call `sentinel-secret` makes).
* Adding a provider (e.g. Groq, billed in USD per token/second) only needs a
  new entry in PRICES and a `meter.record(...)` call where it is used.

The read-only widget API (usage_api.py) uses `summary()` with a read-only
database connection; it never sees keys, transcripts or messages.
"""
from __future__ import annotations

import logging
import math
import sqlite3
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

log = logging.getLogger("sentinel.usage")

SCHEMA = """
CREATE TABLE IF NOT EXISTS api_usage (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    request_key   TEXT NOT NULL UNIQUE,     -- provider:request-id; blocks double counting
    provider      TEXT NOT NULL,            -- sarvam | groq | ...
    kind          TEXT NOT NULL,            -- stt | llm | ...
    model         TEXT,
    ts            REAL NOT NULL,            -- unix time of the call
    quantity      REAL NOT NULL,            -- measured amount (e.g. audio seconds)
    billed_units  REAL NOT NULL,            -- amount after the provider's rounding
    unit          TEXT NOT NULL,            -- second | token | ...
    cost          REAL NOT NULL,            -- in the pool currency
    currency      TEXT NOT NULL,
    ref           TEXT,                     -- internal reference only, e.g. transcript:12
    note          TEXT
);
CREATE INDEX IF NOT EXISTS ix_usage_provider_ts ON api_usage(provider, ts);

-- Known balances: the starting credit, and readings copied from the provider dashboard.
CREATE TABLE IF NOT EXISTS credit_anchors (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    provider  TEXT NOT NULL,
    ts        REAL NOT NULL,
    balance   REAL NOT NULL,
    source    TEXT NOT NULL,                -- initial | dashboard
    note      TEXT
);
"""


@dataclass(frozen=True)
class Rate:
    per_unit: float          # cost per billed unit
    unit: str                # second | token ...
    currency: str
    rounding: str = "ceil"   # ceil = each request rounded up to a whole unit
    label: str = ""


# Default rates. Sarvam: https://docs.sarvam.ai/api/getting-started/pricing
# "Speech to Text ... Pay as you go Rs 0.49 per minute ... billed per second".
PRICES: dict[tuple[str, str], Rate] = {
    ("sarvam", "stt"): Rate(0.49 / 60, "second", "INR", "ceil", "Rs 0.49/min, per second, rounded up per request"),
    # ("groq", "stt"): Rate(..., "second", "USD", "ceil", "...")   # added when Groq is wired in
}


def prices_with(sarvam_rate_per_min: float) -> dict[tuple[str, str], Rate]:
    """The default prices with this server's Sarvam rate, for the bot and the admin commands alike."""
    return {**PRICES, ("sarvam", "stt"): Rate(sarvam_rate_per_min / 60, "second", "INR", "ceil",
                                              f"Rs {sarvam_rate_per_min}/min, rounded up per request")}


# Starting credit per provider pool (Sarvam gives Rs 100 to new verified users).
DEFAULT_CREDIT = {"sarvam": (100.0, "INR")}


# Opus/OGG containers report a few ms of encoder padding (8 s of speech probes as 8.0065 s);
# that must not tip a request into one more billed second.
CEIL_TOLERANCE_SEC = 0.05


def billed(quantity: float, rate: Rate) -> float:
    if rate.rounding == "ceil":
        return float(max(math.ceil(quantity - CEIL_TOLERANCE_SEC), 1)) if quantity > 0 else 0.0
    return float(quantity)


class Meter:
    def __init__(self, conn: sqlite3.Connection, prices: dict | None = None, clock=time.time):
        self.conn = conn
        self.prices = dict(PRICES if prices is None else prices)
        self.clock = clock

    def init_schema(self) -> None:
        self.conn.executescript(SCHEMA)

    # ------------------------------------------------------------------ writing
    def record(self, provider: str, kind: str, quantity: float, *, request_id: str | None = None,
               model: str | None = None, ref: str | None = None, note: str | None = None,
               ts: float | None = None) -> bool:
        """Record one successful billable request. Returns False if it was already recorded."""
        rate = self.prices[(provider, kind)]
        units = billed(quantity, rate)
        key = f"{provider}:{request_id}" if request_id else f"{provider}:local-{uuid.uuid4().hex}"
        cur = self.conn.execute(
            "INSERT OR IGNORE INTO api_usage(request_key, provider, kind, model, ts, quantity, billed_units, "
            "unit, cost, currency, ref, note) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (key, provider, kind, model, self.clock() if ts is None else ts, float(quantity), units,
             rate.unit, round(units * rate.per_unit, 6), rate.currency, ref, note))
        if cur.rowcount != 1:
            log.warning("usage row skipped: request id already recorded (%s, %s)", provider, ref)
        return cur.rowcount == 1

    def ensure_pool(self, provider: str, credit: float, currency: str) -> None:
        """Create the starting-credit anchor once; later changes go through `sync`."""
        self.conn.execute(
            "INSERT OR REPLACE INTO settings(key, value) VALUES(?, ?)", (f"credit_{provider}_currency", currency))
        if not self.conn.execute("SELECT 1 FROM credit_anchors WHERE provider=? AND source='initial'",
                                 (provider,)).fetchone():
            self.conn.execute(
                "INSERT INTO credit_anchors(provider, ts, balance, source, note) VALUES(?,?,?,?,?)",
                (provider, 0, float(credit), "initial", "starting credit"))

    def sync(self, provider: str, balance: float, note: str | None = None) -> None:
        """Record a balance read from the provider's dashboard (the new reference point)."""
        self.conn.execute(
            "INSERT INTO credit_anchors(provider, ts, balance, source, note) VALUES(?,?,?,?,?)",
            (provider, self.clock(), float(balance), "dashboard", note))

    def backfill_sarvam_transcripts(self) -> int:
        """Ledger rows for Sarvam transcripts done before metering existed (idempotent)."""
        # Runs once ever: afterwards every call is metered live as it happens.
        if self.conn.execute("SELECT 1 FROM settings WHERE key='usage_backfill_v1'").fetchone():
            return 0
        rate = self.prices[("sarvam", "stt")]
        n = 0
        for r in self.conn.execute(
                "SELECT id, billed_seconds, pieces, model, done_at FROM transcripts t "
                "WHERE status='done' AND provider='sarvam' AND billed_seconds>0 AND NOT EXISTS "
                "(SELECT 1 FROM api_usage u WHERE u.ref='transcript:' || t.id)").fetchall():
            key = f"sarvam:legacy-transcript-{r[0]}"
            # Before metering, only whole-note seconds were kept: count each piece as rounded up.
            pieces = max(int(r[2] or 1), 1)
            units = float(math.ceil(r[1])) if pieces == 1 else billed(r[1], rate) + (pieces - 1)
            cur = self.conn.execute(
                "INSERT OR IGNORE INTO api_usage(request_key, provider, kind, model, ts, quantity, billed_units, "
                "unit, cost, currency, ref, note) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (key, "sarvam", "stt", r[3], r[4] or 0, float(r[1]), units, rate.unit,
                 round(units * rate.per_unit, 6), rate.currency, f"transcript:{r[0]}",
                 "backfilled from transcripts made before metering"))
            n += cur.rowcount
        self.conn.execute("INSERT OR IGNORE INTO settings(key, value) VALUES('usage_backfill_v1', ?)",
                          (str(self.clock()),))
        return n

    def recover_missing(self, transcript_id: int | None = None) -> int:
        """Add usage for finished transcripts whose live meter rows are missing or incomplete.

        A transcription must never fail because of the meter, so a failed meter write is only logged.
        The transcript itself keeps its seconds and pieces; what the ledger lacks is added from there.
        Safe to repeat: one recovery row per transcript, and complete transcripts are left alone.
        """
        rate = self.prices[("sarvam", "stt")]
        n = 0
        for t in self.conn.execute(
                "SELECT t.id, t.billed_seconds, t.pieces, t.model, t.done_at, COUNT(u.id), "
                "COALESCE(SUM(u.quantity),0), COALESCE(SUM(u.request_key LIKE 'sarvam:legacy-%' "
                "OR u.request_key LIKE 'sarvam:recovered-%'),0) "
                "FROM transcripts t LEFT JOIN api_usage u ON u.ref='transcript:' || t.id "
                "WHERE t.status='done' AND t.provider='sarvam' AND t.billed_seconds>0 AND (? IS NULL OR t.id=?) "
                "GROUP BY t.id", (transcript_id, transcript_id)).fetchall():
            pieces, rows = max(int(t[2] or 1), 1), t[5]
            seconds = t[1] - t[6]
            if t[7] or rows >= pieces or seconds <= CEIL_TOLERANCE_SEC:
                continue
            units = billed(seconds, rate)
            cur = self.conn.execute(
                "INSERT OR IGNORE INTO api_usage(request_key, provider, kind, model, ts, quantity, billed_units, "
                "unit, cost, currency, ref, note) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (f"sarvam:recovered-transcript-{t[0]}", "sarvam", "stt", t[3], t[4] or self.clock(), seconds, units,
                 rate.unit, round(units * rate.per_unit, 6), rate.currency, f"transcript:{t[0]}",
                 f"recovered: {pieces - rows} of {pieces} requests had no meter row"))
            n += cur.rowcount
        if n:
            log.warning("recovered usage for %d transcript(s) the live meter had missed", n)
        return n


# ---------------------------------------------------------------------- reading
def _credit(conn: sqlite3.Connection, p: str, tz: ZoneInfo) -> dict | None:
    """Walk the known balances in order, so that a top-up adds credit and never hides what was consumed."""
    anchors = conn.execute("SELECT ts, balance, source FROM credit_anchors WHERE provider=? ORDER BY ts, id",
                           (p,)).fetchall()
    if not anchors:
        return None

    def spent(after: float, until: float | None = None) -> float:
        return conn.execute("SELECT COALESCE(SUM(cost),0) FROM api_usage WHERE provider=? AND ts>? "
                            "AND (? IS NULL OR ts<=?)", (p, after, until, until)).fetchone()[0]

    start, consumed, added = anchors[0][1], 0.0, 0.0
    for prev, cur in zip(anchors, anchors[1:]):
        if cur[1] <= prev[1]:
            consumed += prev[1] - cur[1]         # the provider's own figure for this period
        else:                                     # balance went up: credit was added in between
            used = spent(prev[0], cur[0])
            consumed += used
            added += cur[1] - (prev[1] - used)
    last = anchors[-1]
    since = spent(last[0])
    consumed += since
    total = start + added
    reading = next((a for a in reversed(anchors) if a[2] == "dashboard"), None)
    return {
        "initial": round(start, 2),
        "total": round(total, 2),                 # starting credit + top-ups
        "topped_up": round(added, 2),
        "remaining": round(last[1] - since, 4),
        "consumed": round(consumed, 4),
        "percent_used": round(100 * consumed / total, 3) if total else None,
        "basis": last[2],                         # initial | dashboard
        "basis_at": _iso(last[0], tz),
        "estimated": True,                        # always: there is no balance API
        # The last balance Sarvam itself showed, typed in with `sentinel-usage sync`; null = never read.
        "provider_reported": {"balance": round(reading[1], 2), "at": _iso(reading[0], tz),
                              "metered_since": round(since, 4)} if reading else None,
    }


def _day_start(now: float, tz: ZoneInfo) -> float:
    d = datetime.fromtimestamp(now, tz).replace(hour=0, minute=0, second=0, microsecond=0)
    return d.timestamp()


def _iso(ts: float | None, tz: ZoneInfo) -> str | None:
    if not ts:
        return None
    return datetime.fromtimestamp(ts, tz).isoformat(timespec="seconds")


def summary(conn: sqlite3.Connection, now: float | None = None, tz_name: str = "Asia/Kolkata",
            stale_after_sec: int = 900) -> dict:
    """Usage figures for the widget. Only aggregate numbers; nothing from messages or settings secrets."""
    now = time.time() if now is None else now
    tz = ZoneInfo(tz_name)
    today0 = _day_start(now, tz)
    week0 = today0 - 6 * 86400

    def setting(key):
        row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row[0] if row else None

    providers: dict[str, dict] = {}
    names = [r[0] for r in conn.execute(
        "SELECT provider FROM credit_anchors UNION SELECT provider FROM api_usage ORDER BY 1")]
    for p in names:
        tot = conn.execute(
            "SELECT COALESCE(SUM(cost),0), COALESCE(SUM(quantity),0), COALESCE(SUM(billed_units),0), "
            "COUNT(*), MAX(ts) FROM api_usage WHERE provider=?", (p,)).fetchone()
        today = conn.execute(
            "SELECT COALESCE(SUM(cost),0), COALESCE(SUM(quantity),0), COUNT(*) FROM api_usage "
            "WHERE provider=? AND ts>=?", (p, today0)).fetchone()
        daily = {}
        for ts, cost in conn.execute("SELECT ts, cost FROM api_usage WHERE provider=? AND ts>=?", (p, week0)):
            k = datetime.fromtimestamp(ts, tz).strftime("%Y-%m-%d")
            daily[k] = daily.get(k, 0) + cost
        week = []
        for i in range(6, -1, -1):
            k = datetime.fromtimestamp(today0 - i * 86400 + 3600, tz).strftime("%Y-%m-%d")
            week.append({"date": k, "spent": round(daily.get(k, 0), 4)})

        currency = setting(f"credit_{p}_currency") or conn.execute(
            "SELECT currency FROM api_usage WHERE provider=? LIMIT 1", (p,)).fetchone()[0]
        providers[p] = {
            "currency": currency,
            "metered_spend": round(tot[0], 4),
            "today_spend": round(today[0], 4),
            "today_requests": today[2],
            "today_audio_seconds": round(today[1], 1),
            "audio_seconds": round(tot[1], 1),
            "billed_units": round(tot[2], 1),
            "requests": tot[3],
            "last_usage_at": _iso(tot[4], tz),
            "credit": _credit(conn, p, tz),
            "last_7_days": week,
        }

    hb = setting("last_poll_ok")
    hb = float(hb) if hb else None
    bot_ok = hb is not None and now - hb < stale_after_sec
    return {
        "schema": 1,
        "generated_at": _iso(now, tz),
        "timezone": tz_name,
        "today": datetime.fromtimestamp(now, tz).strftime("%Y-%m-%d"),
        "bot": {"heartbeat_at": _iso(hb, tz), "online": bot_ok},
        "estimated": True,
        "stale": not bot_ok,
        "providers": providers,
    }


def fmt_inr(x: float) -> str:
    return f"₹{x:,.2f}" if x >= 1 or x == 0 else f"₹{x:.4f}".rstrip("0").rstrip(".")


def summary_text(s: dict) -> str:
    """Telegram /usage reply (admin only)."""
    lines = ["💳 API usage (estimated: metered on this server)"]
    for name, p in s["providers"].items():
        cur = "₹" if p["currency"] == "INR" else p["currency"] + " "
        lines.append(f"\n{name.capitalize()}")
        if p["credit"]:
            c = p["credit"]
            lines.append(f"Remaining: {cur}{c['remaining']:.2f} of {cur}{c['total']:.2f} "
                         f"({c['percent_used']:.2f}% used)")
            basis = "starting credit" if c["basis"] == "initial" else f"dashboard reading {c['basis_at'][:16]}"
            lines.append(f"Credit used: {cur}{c['consumed']:.2f}")
            lines.append(f"Based on: {basis}")
        lines.append(f"Today: {cur}{p['today_spend']:.4f} · {p['today_requests']} requests · {p['today_audio_seconds']:.0f}s audio")
        lines.append(f"Metered total: {cur}{p['metered_spend']:.4f} · {p['requests']} requests · "
                     f"{p['audio_seconds']:.0f}s audio")
    lines.append("\nCorrect it from the dashboard with: sentinel-usage sync sarvam <balance>")
    return "\n".join(lines)
