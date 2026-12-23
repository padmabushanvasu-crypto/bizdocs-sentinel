"""Usage recovery, top-ups, the ledger audit and the widget path check."""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from sentinel import usage, usage_cli
from tests.test_usage import RATE, MeterInBot, MeterUnit as _MeterUnit
from tests.test_phase3_stt import HAVE_FFMPEG

ROOT = Path(__file__).resolve().parent.parent
TOKEN = "k" * 43
_setup, _teardown = _MeterUnit.setUp, _MeterUnit.tearDown
_Bot = MeterInBot
del MeterInBot, _MeterUnit   # imported for their fixtures only


class Credit(unittest.TestCase):
    setUp, tearDown = _setup, _teardown

    def credit(self):
        return usage.summary(self.store.conn, self.now)["providers"]["sarvam"]["credit"]

    def use(self, seconds, rid):
        self.now += 10
        self.meter.record("sarvam", "stt", seconds, request_id=rid)
        self.now += 10

    def test_top_up_adds_credit_and_keeps_what_was_used(self):
        self.use(600, "a")                              # Rs 4.90
        self.meter.sync("sarvam", 595.1)                # Rs 500 bought
        self.use(600, "b")
        c = self.credit()
        self.assertAlmostEqual(c["consumed"], 9.8, places=3)
        self.assertAlmostEqual(c["remaining"], 590.2, places=3)
        self.assertEqual((c["total"], c["topped_up"]), (600.0, 500.0))

    def test_reading_is_kept_apart_from_the_estimate(self):
        self.assertIsNone(self.credit()["provider_reported"])
        self.use(60, "a")
        self.meter.sync("sarvam", 99.0)                 # Sarvam charged more than was metered
        self.use(60, "b")
        c = self.credit()
        self.assertEqual(c["provider_reported"]["balance"], 99.0)
        self.assertAlmostEqual(c["provider_reported"]["metered_since"], 0.49, places=4)
        self.assertAlmostEqual(c["remaining"], 98.51, places=4)
        self.assertAlmostEqual(c["consumed"], 1.49, places=4)

    def test_today_audio(self):
        self.use(60, "a")
        self.now += 86400
        self.use(30, "b")
        p = usage.summary(self.store.conn, self.now)["providers"]["sarvam"]
        self.assertEqual((p["today_audio_seconds"], p["audio_seconds"]), (30.0, 90.0))


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg not installed")
class Recovery(unittest.TestCase):
    setUpClass, tearDownClass = classmethod(_Bot.setUpClass.__func__), classmethod(_Bot.tearDownClass.__func__)
    setUp, tearDown, _bot, voice, rows = _Bot.setUp, _Bot.tearDown, _Bot._bot, _Bot.voice, _Bot.rows

    def break_meter(self, fail_calls):
        real, n = self.bot.meter.record, [0]

        def record(*a, **k):
            n[0] += 1
            if n[0] in fail_calls:
                raise RuntimeError("database is locked")
            return real(*a, **k)
        self.bot.meter.record = record

    def test_lost_write_is_recovered_at_once_and_only_once(self):
        self.break_meter({1})
        self.voice(self.short, 8)
        self.bot.housekeeping()
        self.assertEqual([r["request_key"] for r in self.rows()], ["sarvam:recovered-transcript-1"])
        self.assertAlmostEqual(self.rows()[0]["cost"], 8 * RATE, places=5)
        self.bot = self._bot()
        self.assertEqual(len(self.rows()), 1)

    def test_one_lost_piece_of_a_long_note(self):
        self.break_meter({2})
        self.voice(self.long, 60)
        self.bot.housekeeping()
        self.assertEqual(sum(r["billed_units"] for r in self.rows()), 60)
        self.assertEqual(self.bot.meter.recover_missing(), 0)

    def test_restart_recovers_what_an_older_version_lost(self):
        self.voice(self.short, 8)
        self.bot.housekeeping()
        self.store.conn.execute("DELETE FROM api_usage")
        ok, text = usage_cli.audit(self.cfg.db_path, "Asia/Kolkata", self.clock.t)
        self.assertFalse(ok)
        self.assertIn("❌ Meter: 0 of 1", text)
        self.bot = self._bot()
        self.assertEqual(len(self.rows()), 1)
        self.assertIn("✅ Meter: 1 of 1", usage_cli.audit(self.cfg.db_path, "Asia/Kolkata", self.clock.t)[1])

    def test_old_backfilled_long_notes_are_left_alone(self):
        self.voice(self.long, 60)
        self.bot.housekeeping()
        self.store.conn.execute("DELETE FROM api_usage")
        self.store.conn.execute("DELETE FROM settings WHERE key='usage_backfill_v1'")
        self.assertEqual(self.bot.meter.backfill_sarvam_transcripts(), 1)
        self.assertEqual(self.bot.meter.recover_missing(), 0)

    def test_test_request_uses_the_real_client_and_meter(self):
        f = Path(self.tmp.name) / "t.oga"
        f.write_bytes(self.short)
        self.assertEqual(usage_cli.run_test(self.store, self.bot.meter, f, self.cfg.data_dir,
                                            self.bot.transcriber.client), 0)
        self.assertEqual([(r["ref"], r["billed_units"]) for r in self.rows()], [("test", 8.0)])


SYSTEMCTL = """#!/bin/sh
echo "systemctl $*" >> "$FAKE/calls"
case "$1" in
  is-active) [ -f "$FAKE/active" ] ;;
  is-enabled) [ -f "$FAKE/enabled" ] ;;
  enable) touch "$FAKE/active" "$FAKE/enabled" ;;
esac
"""
TAILSCALE = """#!/bin/sh
echo "tailscale $*" >> "$FAKE/calls"
case "$*" in
  "status --json") cat "$FAKE/status" ;;
  "serve status --json") cat "$FAKE/serve" ;;
  "serve --bg 8787") cp "$FAKE/serve.good" "$FAKE/serve" ;;
esac
"""
CURL = """#!/bin/sh
grep -q "Bearer $TOKEN" || { printf '{}\\n401'; exit 0; }
[ -f "$FAKE/active" ] || { echo refused >&2; printf '\\n000'; exit 7; }
printf '{"providers":{"sarvam":{}}}\\n200'
"""
GOOD = {"Web": {"srv.tail1.ts.net:443": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:8787"}}}}}


class PathCheck(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        for name, body in (("systemctl", SYSTEMCTL), ("tailscale", TAILSCALE), ("curl", CURL)):
            (self.d / name).write_text(body)
            (self.d / name).chmod(stat.S_IRWXU)
        for f in ("active", "enabled", "calls"):
            (self.d / f).touch()
        (self.d / "token").write_text(f"USAGE_API_TOKEN={TOKEN}\n")
        (self.d / "serve").write_text(json.dumps(GOOD))
        (self.d / "serve.good").write_text(json.dumps(GOOD))
        self.status()

    def tearDown(self):
        self.tmp.cleanup()

    def status(self, state="Running", phone=True):
        (self.d / "status").write_text(json.dumps({
            "BackendState": state, "Self": {"DNSName": "srv.tail1.ts.net.", "TailscaleIPs": ["100.1.2.3"]},
            "Peer": {"x": {"OS": "iOS", "HostName": "iphone", "Online": phone, "LastSeen": "2026-12-22T10:00:00Z"}}}))

    def check(self, *args):
        r = subprocess.run([sys.executable, "-I", str(ROOT / "deploy/usage-check.py"), *args], text=True,
                           capture_output=True, env={"PATH": f"{self.d}:{os.environ['PATH']}", "FAKE": str(self.d),
                                                     "TOKEN": TOKEN, "USAGE_TOKEN_FILE": str(self.d / "token")})
        self.assertEqual(r.stderr, "")
        self.assertNotIn(TOKEN, r.stdout)
        return r.returncode, r.stdout

    def test_all_good(self):
        code, out = self.check()
        self.assertEqual(code, 0, out)
        self.assertIn("https://srv.tail1.ts.net/v1/usage answers", out)

    def test_plain_check_changes_nothing(self):
        (self.d / "active").unlink()
        (self.d / "serve").write_text("{}")
        self.assertEqual(self.check()[0], 1)
        calls = (self.d / "calls").read_text()
        self.assertNotIn("enable --now", calls)
        self.assertNotIn("serve --bg", calls)

    def test_api_and_address_lost_in_a_reboot_are_repaired(self):
        (self.d / "active").unlink()
        (self.d / "enabled").unlink()
        (self.d / "serve").write_text("{}")
        code, out = self.check("--repair")
        self.assertEqual(code, 0, out)
        self.assertIn("STOPPED", out)
        self.assertIn("Putting it back", out)

    def test_tailscale_logged_out_and_phone_off(self):
        self.status(state="NeedsLogin")
        code, out = self.check()
        self.assertEqual(code, 1)
        self.assertIn("tailscale up", out)
        self.status(phone=False)
        self.assertIn("NOT connected, last seen 2026-12-22T10:00", self.check()[1])


if __name__ == "__main__":
    unittest.main()
