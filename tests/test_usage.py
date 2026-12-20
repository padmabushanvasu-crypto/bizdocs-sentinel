"""Usage meter, ledger de-duplication and the read-only widget API."""
from __future__ import annotations

import json
import sqlite3
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from zoneinfo import ZoneInfo

from sentinel import usage
from sentinel.bot import Sentinel
from sentinel.config import Config
from sentinel.db import Store
from sentinel.stt import SarvamClient
from sentinel.usage_api import UsageAPI, serve
from tests.test_phase1 import ADMIN, CODE, EMPLOYEE, GROUP, TOKEN, msg, upd
from tests.test_phase2 import Clock, FilesAPI, gmsg
from tests.test_phase3_stt import HAVE_FFMPEG, TAMIL, make_audio

RATE = 0.49 / 60
IST = ZoneInfo("Asia/Kolkata")
API_TOKEN = "t" * 43


class FakeSarvam(BaseHTTPRequestHandler):
    calls = 0
    fail_on: set[int] = set()

    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        FakeSarvam.calls += 1
        n = FakeSarvam.calls
        if n in FakeSarvam.fail_on:
            self.send_response(500); self.end_headers(); return
        data = json.dumps({"request_id": f"req-{n}", "transcript": f"{TAMIL} #{n}",
                           "language_code": "ta-IN"}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(data))); self.end_headers()
        self.wfile.write(data)

    def log_message(self, *a):
        pass


def ist(y, mo, d, h=0, mi=0) -> float:
    return datetime(y, mo, d, h, mi, tzinfo=IST).timestamp()


class MeterUnit(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "s.db")
        self.now = ist(2026, 12, 20, 12)
        self.meter = usage.Meter(self.store.conn, clock=lambda: self.now)
        self.meter.ensure_pool("sarvam", 100, "INR")

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_rounds_each_request_up_and_prices_it(self):
        self.meter.record("sarvam", "stt", 4.8665, request_id="a")
        self.meter.record("sarvam", "stt", 2.0, request_id="b")
        rows = self.store.conn.execute("SELECT billed_units, cost FROM api_usage ORDER BY id").fetchall()
        self.assertEqual([r[0] for r in rows], [5.0, 2.0])
        self.assertAlmostEqual(rows[0][1], 5 * RATE, places=6)
        rate = usage.PRICES[("sarvam", "stt")]
        self.assertEqual([usage.billed(q, rate) for q in (8.0065, 8.2, 0.3, 0)], [8.0, 9.0, 1.0, 0.0])

    def test_same_request_id_never_counted_twice(self):
        self.assertTrue(self.meter.record("sarvam", "stt", 5, request_id="dup"))
        self.assertFalse(self.meter.record("sarvam", "stt", 5, request_id="dup"))
        self.assertEqual(self.store.count("api_usage"), 1)

    def test_pool_created_once(self):
        self.meter.ensure_pool("sarvam", 100, "INR")
        self.meter.ensure_pool("sarvam", 500, "INR")
        self.assertEqual(self.store.conn.execute("SELECT COUNT(*) FROM credit_anchors").fetchone()[0], 1)

    def test_legacy_backfill_idempotent(self):
        # the two real transcripts made before metering: 4.8665s and 2.6865s
        for tid, secs in ((1, 4.8665), (2, 2.6865)):
            self.store.conn.execute("INSERT INTO messages(chat_id,message_id,sent_at,raw_json,received_at) "
                                    "VALUES(1,?,0,'{}',0)", (tid,))
            self.store.conn.execute("INSERT INTO attachments(id,message_row_id,kind,file_id,created_at) "
                                    "VALUES(?,?,'voice','f',0)", (tid, tid))
            self.store.conn.execute(
                "INSERT INTO transcripts(attachment_id,status,provider,model,pieces,billed_seconds,created_at,done_at)"
                " VALUES(?,'done','sarvam','saaras:v4',1,?,0,?)", (tid, secs, ist(2026, 12, 14, 23)))
        self.assertEqual(self.meter.backfill_sarvam_transcripts(), 2)
        self.assertEqual(self.meter.backfill_sarvam_transcripts(), 0)
        self.store.conn.execute("DELETE FROM settings WHERE key='usage_backfill_v1'")
        self.assertEqual(self.meter.backfill_sarvam_transcripts(), 0)   # rows exist: still not re-added
        s = usage.summary(self.store.conn, self.now)["providers"]["sarvam"]
        self.assertEqual(s["billed_units"], 8.0)          # 5 + 3 seconds, as Sarvam bills
        self.assertAlmostEqual(s["metered_spend"], 8 * RATE, places=4)
        self.assertEqual(s["requests"], 2)

    def test_dashboard_sync_avoids_double_counting_old_spend(self):
        # old spend already reflected in the Rs 99.93 dashboard balance
        self.meter.record("sarvam", "stt", 8, request_id="old", ts=self.now - 86400 * 6)
        self.meter.sync("sarvam", 99.93)
        c = usage.summary(self.store.conn, self.now)["providers"]["sarvam"]["credit"]
        self.assertEqual((c["remaining"], c["consumed"], c["percent_used"]), (99.93, 0.07, 0.07))
        self.assertEqual(c["basis"], "dashboard")
        # new usage after the reading is subtracted from it
        self.now += 60
        self.meter.record("sarvam", "stt", 60, request_id="new")
        c = usage.summary(self.store.conn, self.now)["providers"]["sarvam"]["credit"]
        self.assertAlmostEqual(c["remaining"], 99.93 - 0.49, places=4)
        self.assertAlmostEqual(c["consumed"], 0.07 + 0.49, places=4)

    def test_without_sync_starts_from_initial_credit(self):
        self.meter.record("sarvam", "stt", 120, request_id="x")
        c = usage.summary(self.store.conn, self.now)["providers"]["sarvam"]["credit"]
        self.assertAlmostEqual(c["remaining"], 100 - 0.98, places=4)
        self.assertEqual(c["basis"], "initial")
        self.assertTrue(c["estimated"])

    def test_today_uses_indian_day_boundary(self):
        self.meter.record("sarvam", "stt", 60, request_id="y", ts=ist(2026, 12, 19, 23, 59))
        self.meter.record("sarvam", "stt", 120, request_id="t", ts=ist(2026, 12, 20, 0, 1))
        s = usage.summary(self.store.conn, self.now)
        p = s["providers"]["sarvam"]
        self.assertEqual(s["today"], "2026-12-20")
        self.assertAlmostEqual(p["today_spend"], 0.98, places=4)
        self.assertEqual(p["today_requests"], 1)
        self.assertEqual([d["spent"] for d in p["last_7_days"]][-2:], [0.49, 0.98])
        self.assertEqual(len(p["last_7_days"]), 7)

    def test_survives_restart(self):
        self.meter.record("sarvam", "stt", 30, request_id="p")
        self.meter.sync("sarvam", 99.5)
        self.store.close()
        self.store = Store(Path(self.tmp.name) / "s.db")
        c = usage.summary(self.store.conn, self.now + 1)["providers"]["sarvam"]
        self.assertEqual(c["requests"], 1)
        self.assertEqual(c["credit"]["remaining"], 99.5)

    def test_heartbeat_marks_stale(self):
        self.store.set("last_poll_ok", self.now - 60)
        self.assertFalse(usage.summary(self.store.conn, self.now)["stale"])
        self.store.set("last_poll_ok", self.now - 3600)
        s = usage.summary(self.store.conn, self.now)
        self.assertTrue(s["stale"])
        self.assertFalse(s["bot"]["online"])

    def test_future_provider_slots_in(self):
        prices = dict(usage.PRICES)
        prices[("groq", "stt")] = usage.Rate(0.000031, "second", "USD")
        m = usage.Meter(self.store.conn, prices, clock=lambda: self.now)
        m.ensure_pool("groq", 25, "USD")
        m.record("groq", "stt", 100, request_id="g1")
        s = usage.summary(self.store.conn, self.now)["providers"]
        self.assertEqual(set(s), {"sarvam", "groq"})
        self.assertEqual(s["groq"]["currency"], "USD")
        self.assertEqual(s["sarvam"]["metered_spend"], 0)


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg not installed")
class MeterInBot(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), FakeSarvam)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.url = f"http://127.0.0.1:{cls.srv.server_port}/speech-to-text"
        cls.short = make_audio(8)
        cls.long = make_audio(60)

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def setUp(self):
        FakeSarvam.calls = 0
        FakeSarvam.fail_on = set()
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = Config(bot_token=TOKEN, data_dir=Path(self.tmp.name), claim_code=CODE,
                          sarvam_api_key="sk_test_123")
        self.store = Store(self.cfg.db_path)
        self.api = FilesAPI()
        self.clock = Clock()
        self.bot = self._bot()
        self.bot.connect()
        for u in (upd(message=msg(ADMIN, ADMIN, f"/claim {CODE}")), upd(message=msg(GROUP, ADMIN, "/bind"))):
            self.bot.process_update(u)
        self.bot.flush_outbox()
        self.api.sent.clear()

    def _bot(self):
        bot = Sentinel(self.cfg, self.store, self.api, sleep=lambda s: None, clock=self.clock)
        bot.transcriber.client = SarvamClient("sk_test_123", url=self.url, timeout=10)
        return bot

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def voice(self, data: bytes, duration: int):
        self.api.files["voice/file_2.oga"] = data
        self.bot.process_update(upd(message=gmsg(
            EMPLOYEE, voice={"file_id": "vo1", "duration": duration, "mime_type": "audio/ogg"})))

    def rows(self):
        return self.store.conn.execute("SELECT * FROM api_usage ORDER BY id").fetchall()

    def test_short_note_metered_once_with_request_id(self):
        self.voice(self.short, 8)
        self.bot.housekeeping()
        self.bot.housekeeping()
        r = self.rows()
        self.assertEqual(len(r), 1)
        self.assertEqual(r[0]["request_key"], "sarvam:req-1")
        self.assertEqual(r[0]["billed_units"], 8.0)
        self.assertEqual(r[0]["ref"], "transcript:1")

    def test_long_note_each_piece_billed_separately(self):
        self.voice(self.long, 60)
        self.bot.housekeeping()
        self.assertEqual([x["billed_units"] for x in self.rows()], [25.0, 25.0, 10.0])

    def test_failed_piece_keeps_already_billed_piece_and_retry_is_counted(self):
        FakeSarvam.fail_on = {2}
        self.voice(self.long, 60)
        self.bot.housekeeping()
        self.assertEqual(len(self.rows()), 1)       # piece 1 was billed by Sarvam before piece 2 failed
        self.clock.t += 3600
        self.bot.housekeeping()                     # retry sends all 3 again: Sarvam bills them again
        self.assertEqual(len(self.rows()), 4)
        self.assertEqual(len({x["request_key"] for x in self.rows()}), 4)

    def test_restart_does_not_duplicate_backfill(self):
        self.voice(self.short, 8)
        self.bot.housekeeping()
        self.bot = self._bot()                       # simulated service restart
        self.bot = self._bot()
        self.assertEqual(len(self.rows()), 1)        # the live row only; no "legacy" copy of it
        legacy = [x for x in self.rows() if x["request_key"].startswith("sarvam:legacy")]
        self.assertEqual(legacy, [])

    def test_usage_command_admin_only(self):
        self.voice(self.short, 8)
        self.bot.housekeeping()
        self.bot.process_update(upd(message=msg(EMPLOYEE, EMPLOYEE, "/usage")))
        self.bot.process_update(upd(message=msg(ADMIN, ADMIN, "/usage")))
        self.bot.flush_outbox()
        texts = [s for s in self.api.sent if s[0] == ADMIN]
        self.assertTrue(any("Remaining: ₹99.93 of ₹100.00" in s[1] for s in texts), texts)
        self.assertFalse(any("Remaining" in s[1] for s in self.api.sent if s[0] == EMPLOYEE))


class WidgetAPI(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "sentinel.db"
        store = Store(self.db)
        m = usage.Meter(store.conn)
        m.ensure_pool("sarvam", 100, "INR")
        m.record("sarvam", "stt", 8, request_id="r1", ref="transcript:1")
        # sensitive data that must never come out of the endpoint
        store.set("secret_probe", "sk_live_SHOULD_NOT_LEAK")
        store.conn.execute("INSERT INTO messages(chat_id,message_id,sent_at,raw_json,received_at,text) "
                           "VALUES(1,1,0,'{}',0,'customer invoice 4471 private')")
        store.close()
        self.api = UsageAPI(self.db, API_TOKEN)
        self.srv = serve(self.api, "127.0.0.1", 0)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.srv.server_port}"

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.tmp.cleanup()

    def get(self, path, token=None, method="GET", ip=None):
        req = urllib.request.Request(self.base + path, method=method)
        if token:
            req.add_header("Authorization", f"Bearer {token}")
        if ip:
            req.add_header("X-Forwarded-For", ip)
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, r.read().decode(), dict(r.headers)
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode(), dict(e.headers)

    def test_requires_token(self):
        self.assertEqual(self.get("/v1/usage")[0], 401)
        self.assertEqual(self.get("/v1/usage", "wrong" * 9)[0], 401)
        code, body, headers = self.get("/v1/usage", API_TOKEN)
        self.assertEqual(code, 200)
        self.assertEqual(headers["Cache-Control"], "no-store")
        p = json.loads(body)["providers"]["sarvam"]
        self.assertAlmostEqual(p["credit"]["remaining"], 100 - 8 * RATE, places=4)

    def test_token_in_query_string_not_accepted(self):
        self.assertEqual(self.get(f"/v1/usage?token={API_TOKEN}")[0], 401)

    def test_exposes_no_secrets_or_messages(self):
        body = self.get("/v1/usage", API_TOKEN)[1]
        for bad in ("sk_live", "customer invoice", "transcript:1", "request_key", "r1", API_TOKEN):
            self.assertNotIn(bad, body)

    def test_only_one_route_and_read_only(self):
        self.assertEqual(self.get("/", API_TOKEN)[0], 404)
        self.assertEqual(self.get("/v1/usage/../settings", API_TOKEN)[0], 404)
        self.assertEqual(self.get("/v1/usage", API_TOKEN, method="POST")[0], 405)
        self.assertEqual(self.get("/v1/usage", API_TOKEN, method="DELETE")[0], 405)
        self.assertEqual(self.get("/healthz")[1], '{"ok": true}')

    def test_database_opened_read_only(self):
        conn = sqlite3.connect(self.api.db_uri, uri=True)
        with self.assertRaises(sqlite3.OperationalError):
            conn.execute("DELETE FROM api_usage")
        conn.close()

    def test_brute_force_throttled_per_address(self):
        for _ in range(10):
            self.assertEqual(self.get("/v1/usage", "x" * 40, ip="203.0.113.9")[0], 401)
        self.assertEqual(self.get("/v1/usage", API_TOKEN, ip="203.0.113.9")[0], 429)
        self.assertEqual(self.get("/v1/usage", API_TOKEN, ip="198.51.100.4")[0], 200)

    def test_short_token_refused(self):
        with self.assertRaises(ValueError):
            UsageAPI(self.db, "short")

    def test_missing_database_gives_503_not_crash(self):
        api = UsageAPI(Path(self.tmp.name) / "nope.db", API_TOKEN)
        srv = serve(api, "127.0.0.1", 0)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            req = urllib.request.Request(f"http://127.0.0.1:{srv.server_port}/v1/usage",
                                         headers={"Authorization": f"Bearer {API_TOKEN}"})
            with self.assertRaises(urllib.error.HTTPError) as e:
                urllib.request.urlopen(req, timeout=5)
            self.assertEqual(e.exception.code, 503)
        finally:
            srv.shutdown(); srv.server_close()


if __name__ == "__main__":
    unittest.main()
