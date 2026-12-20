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

import math
import sqlite3
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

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


# ---------------------------------------------------------------------- reading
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
        anchor = conn.execute(
            "SELECT ts, balance, source, note FROM credit_anchors WHERE provider=? "
            "ORDER BY ts DESC, id DESC LIMIT 1", (p,)).fetchone()
        initial = conn.execute(
            "SELECT balance FROM credit_anchors WHERE provider=? AND source='initial' ORDER BY id LIMIT 1",
            (p,)).fetchone()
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
        credit = None
        if anchor is not None:
            since = conn.execute("SELECT COALESCE(SUM(cost),0) FROM api_usage WHERE provider=? AND ts>?",
                                 (p, anchor[0])).fetchone()[0]
            remaining = anchor[1] - since
            start = initial[0] if initial else anchor[1]
            consumed = max(start - remaining, 0.0)
            credit = {
                "initial": round(start, 2),
                "remaining": round(remaining, 4),
                "consumed": round(consumed, 4),
                "percent_used": round(100 * consumed / start, 3) if start else None,
                "basis": anchor[2],                       # initial | dashboard
                "basis_at": _iso(anchor[0], tz),
                "estimated": True,                        # always: there is no balance API
            }
        providers[p] = {
            "currency": currency,
            "metered_spend": round(tot[0], 4),
            "today_spend": round(today[0], 4),
            "today_requests": today[2],
            "audio_seconds": round(tot[1], 1),
            "billed_units": round(tot[2], 1),
            "requests": tot[3],
            "last_usage_at": _iso(tot[4], tz),
            "credit": credit,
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
            lines.append(f"Remaining: {cur}{c['remaining']:.2f} of {cur}{c['initial']:.2f} "
                         f"({c['percent_used']:.2f}% used)")
            basis = "starting credit" if c["basis"] == "initial" else f"dashboard reading {c['basis_at'][:16]}"
            lines.append(f"Based on: {basis}")
        lines.append(f"Today: {cur}{p['today_spend']:.4f} · {p['today_requests']} requests")
        lines.append(f"Metered total: {cur}{p['metered_spend']:.4f} · {p['requests']} requests · "
                     f"{p['audio_seconds']:.0f}s audio")
    lines.append("\nCorrect it from the dashboard with: sentinel-usage sync sarvam <balance>")
    return "\n".join(lines)
