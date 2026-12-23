"""Usage ledger admin commands (run through the sentinel-usage wrapper).

  show                       print the current usage summary (JSON)
  sync PROVIDER BALANCE [NOTE]
                             record the balance shown on the provider dashboard;
                             estimates continue from this figure
  audit                      compare finished transcripts with the ledger (read-only)
  test FILE                  one real Sarvam request through the bot's own client and meter
  key-check                  record the 1-second request made by sentinel-secret
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import time
from pathlib import Path

from .db import Store
from . import usage

COMMANDS = ("show", "sync", "audit", "test", "key-check")


def audit(db: Path, tz: str, now: float | None = None) -> tuple[bool, str]:
    """Is every finished Sarvam transcript in the ledger, and is transcription itself running?"""
    now = time.time() if now is None else now
    c = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
    try:
        one = lambda q, *a: c.execute(q, a).fetchone()
        done, secs = one("SELECT COUNT(*), COALESCE(SUM(billed_seconds),0) FROM transcripts "
                         "WHERE status='done' AND provider='sarvam'")
        missing = one("SELECT COUNT(*) FROM transcripts t WHERE status='done' AND provider='sarvam' "
                      "AND billed_seconds>0 AND NOT EXISTS (SELECT 1 FROM api_usage u WHERE u.ref='transcript:'||t.id)")[0]
        metered = one("SELECT COALESCE(SUM(quantity),0) FROM api_usage WHERE provider='sarvam' "
                      "AND ref LIKE 'transcript:%'")[0]
        other = one("SELECT COUNT(*) FROM api_usage WHERE provider='sarvam' AND ref NOT LIKE 'transcript:%'")[0]
        recovered = one("SELECT COUNT(*) FROM api_usage WHERE request_key LIKE 'sarvam:recovered-%'")[0]
        states = dict(c.execute("SELECT status, COUNT(*) FROM transcripts GROUP BY status"))
        paused = one("SELECT value FROM settings WHERE key='paused'")
        err = one("SELECT last_error FROM transcripts WHERE status<>'done' AND last_error IS NOT NULL ORDER BY id DESC")
        s = usage.summary(c, now, tz)
    finally:
        c.close()
    p = s["providers"].get("sarvam")
    if p is None:
        return False, "❌ No Sarvam meter in the database yet (the bot has not started with it)."
    k = p["credit"]
    lines = [
        f"{'❌' if missing else '✅'} Meter: {done - missing} of {done} finished voice notes recorded "
        f"({secs:.0f}s transcribed, {metered:.0f}s metered, retries included"
        + (f"; {recovered} recovered" if recovered else "") + (f"; {other} test requests" if other else "") + ")",
        f"ℹ️  Voice notes waiting {states.get('pending', 0)}, failed {states.get('failed', 0)}, "
        f"over the monthly limit {states.get('over_budget', 0)}" + (f". Last problem: {err[0]}" if err else ""),
        f"ℹ️  Last metered voice note: {p['last_usage_at'] or 'none'}",
        f"{'✅' if s['bot']['online'] else '❌'} Bot last seen: {s['bot']['heartbeat_at'] or 'never'}"
        + (" (paused: voice notes wait until /resume)" if paused and paused[0] == "1" else ""),
        f"ℹ️  Estimate: ₹{k['remaining']:.2f} left, ₹{k['consumed']:.2f} used, today {p['today_audio_seconds']:.0f}s, "
        f"all time {p['audio_seconds']:.0f}s",
    ]
    r = k["provider_reported"]
    lines.append(f"ℹ️  Last balance read from Sarvam: ₹{r['balance']:.2f} at {r['at']}, ₹{r['metered_since']:.4f} metered since"
                 if r else "ℹ️  No balance read from Sarvam yet: sentinel-usage sync sarvam <Credits Left>")
    return not missing and s["bot"]["online"], "\n".join(lines)


def main(argv: list[str]) -> int:
    data_dir = Path(os.environ.get("SENTINEL_DATA_DIR", "/var/lib/bizdocs-sentinel"))
    tz = os.environ.get("SENTINEL_TZ", "Asia/Kolkata")
    if not argv or argv[0] not in COMMANDS:
        print(__doc__)
        return 1
    if argv[0] == "audit":
        ok, text = audit(data_dir / "sentinel.db", tz)
        print(text)
        return 0 if ok else 1
    store = Store(data_dir / "sentinel.db")
    meter = usage.Meter(store.conn, usage.prices_with(float(os.environ.get("SARVAM_STT_RATE_PER_MIN", "0.49"))))
    try:
        if argv[0] == "key-check":
            meter.record("sarvam", "stt", 1.0, ref="key-check", note="sentinel-secret key test")
            return 0
        if argv[0] == "test":
            return run_test(store, meter, Path(argv[1]), data_dir)
        if argv[0] == "sync":
            if len(argv) < 3:
                print("Usage: sync PROVIDER BALANCE [NOTE]")
                return 1
            provider, balance = argv[1].lower(), float(argv[2])
            if provider not in {p for p, _ in usage.PRICES} or not 0 <= balance < 1e7:
                print(f"Unknown provider or bad balance: {provider} {balance}")
                return 1
            meter.sync(provider, balance, " ".join(argv[3:]) or "dashboard reading")
            print(f"Recorded {provider} balance {balance:.2f}.")
        print(json.dumps(usage.summary(store.conn, tz_name=tz), indent=2, ensure_ascii=False))
    finally:
        store.close()
    return 0


def run_test(store: Store, meter: usage.Meter, audio: Path, data_dir: Path, client=None) -> int:
    from .stt import SarvamClient, SttError, Transcriber, probe_seconds
    from .telegram_api import NetworkError
    key = os.environ.get("SARVAM_API_KEY", "").strip()
    if client is None and not key:
        print("❌ No Sarvam key on this server.")
        return 1
    client = client or SarvamClient(key)
    before = meter.conn.execute("SELECT COUNT(*) FROM api_usage").fetchone()[0]
    try:
        res = client.transcribe(audio)
    except (SttError, NetworkError) as e:
        print(f"❌ Sarvam did not accept the test request: {e}")
        return 1
    # The same metering step the bot runs after every voice note.
    Transcriber(store, data_dir, client, 1, lambda t: None, meter=meter)._meter(res, audio, probe_seconds(audio), "test")
    row = meter.conn.execute("SELECT billed_units, cost FROM api_usage ORDER BY id DESC LIMIT 1").fetchone()
    if meter.conn.execute("SELECT COUNT(*) FROM api_usage").fetchone()[0] != before + 1:
        print("❌ Sarvam answered, but the meter did not record it.")
        return 1
    print(f"✅ Real Sarvam request answered and metered: {row[0]:.0f}s, ₹{row[1]:.4f}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
