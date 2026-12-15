"""Phase 3a tests: voice-note transcription with a fake Sarvam server and real ffmpeg."""
from __future__ import annotations

import shutil
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from sentinel.bot import Sentinel
from sentinel.config import Config
from sentinel.db import Store
from sentinel.stt import SarvamClient
from tests.test_phase1 import ADMIN, CODE, EMPLOYEE, GROUP, TOKEN, msg, upd
from tests.test_phase2 import T0, Clock, FilesAPI, gmsg

HAVE_FFMPEG = shutil.which("ffmpeg") and shutil.which("ffprobe")
TAMIL = "GRN பக்கம் open ஆகல, error வருது"


def make_audio(seconds: int) -> bytes:
    with tempfile.TemporaryDirectory() as d:
        out = Path(d) / "v.ogg"
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                        f"sine=frequency=440:duration={seconds}", "-c:a", "libopus", str(out)],
                       check=True)
        return out.read_bytes()


class FakeSarvam(BaseHTTPRequestHandler):
    requests: list[dict] = []
    status = 200

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        FakeSarvam.requests.append({"key": self.headers.get("api-subscription-key"), "body": body})
        if FakeSarvam.status != 200:
            self.send_response(FakeSarvam.status); self.end_headers(); return
        import json
        n = len(FakeSarvam.requests)
        data = json.dumps({"request_id": str(n), "transcript": f"{TAMIL} #{n}",
                           "language_code": "ta-IN", "language_probability": 0.93}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(data))); self.end_headers()
        self.wfile.write(data)

    def log_message(self, *a):
        pass


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg not installed")
class Phase3Stt(unittest.TestCase):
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

    def setUp(self, key="sk_test_123", cap=600):
        FakeSarvam.requests = []
        FakeSarvam.status = 200
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = Config(bot_token=TOKEN, data_dir=Path(self.tmp.name), claim_code=CODE,
                          sarvam_api_key=key, stt_monthly_minutes=cap)
        self.store = Store(self.cfg.db_path)
        self.api = FilesAPI()
        self.clock = Clock()
        self.bot = Sentinel(self.cfg, self.store, self.api, sleep=lambda s: None, clock=self.clock)
        if key:
            self.bot.transcriber.client = SarvamClient(key, url=self.url, timeout=10)
        self.bot.connect()
        for u in (upd(message=msg(ADMIN, ADMIN, f"/claim {CODE}")),
                  upd(message=msg(GROUP, ADMIN, "/bind"))):
            self.bot.process_update(u)
        self.bot.flush_outbox()
        self.api.sent.clear()

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def voice(self, data: bytes, duration: int):
        self.api.files["voice/file_2.oga"] = data
        self.bot.process_update(upd(message=gmsg(
            EMPLOYEE, voice={"file_id": "vo1", "duration": duration, "mime_type": "audio/ogg"})))

    def tr(self):
        return self.store.conn.execute("SELECT * FROM transcripts").fetchone()

    def test_short_note_one_request_codemix(self):
        self.voice(self.short, 8)
        self.bot.housekeeping()
        t = self.tr()
        self.assertEqual(t["status"], "done")
        self.assertEqual(t["text"], f"{TAMIL} #1")
        self.assertEqual((t["language_code"], t["mode"], t["model"], t["pieces"]),
                         ("ta-IN", "codemix", "saaras:v4", 1))
        self.assertEqual(len(FakeSarvam.requests), 1)
        req = FakeSarvam.requests[0]
        self.assertEqual(req["key"], "sk_test_123")
        self.assertIn(b'name="mode"\r\n\r\ncodemix', req["body"])
        self.assertIn(b'name="language_code"\r\n\r\nunknown', req["body"])
        # original audio untouched
        a = self.store.conn.execute("SELECT * FROM attachments").fetchone()
        self.assertEqual((Path(self.tmp.name) / a["local_path"]).read_bytes(), self.short)

    def test_long_note_split_into_pieces_and_joined(self):
        self.voice(self.long, 60)
        self.bot.housekeeping()
        t = self.tr()
        self.assertEqual(t["status"], "done")
        self.assertEqual(t["pieces"], 3)
        self.assertEqual(t["text"], f"{TAMIL} #1 {TAMIL} #2 {TAMIL} #3")
        self.assertAlmostEqual(t["billed_seconds"], 60, delta=1)
        # temporary pieces cleaned up
        self.assertEqual(list(Path(self.tmp.name).glob("stt-*")), [])

    def test_bad_key_keeps_note_and_warns_admin_once(self):
        FakeSarvam.status = 403
        self.voice(self.short, 8)
        self.bot.housekeeping()
        self.clock.t += 4000
        self.bot.housekeeping()
        self.bot.flush_outbox()
        self.assertEqual(self.tr()["status"], "pending")
        warnings = [t for c, t in self.api.sent if c == ADMIN and "stopped accepting" in t]
        self.assertEqual(len(warnings), 1)
        FakeSarvam.status = 200
        self.clock.t += 4000
        self.bot.housekeeping()
        self.assertEqual(self.tr()["status"], "done")

    def test_credits_used_up_keeps_notes_and_warns(self):
        FakeSarvam.status = 402
        self.voice(self.short, 8)
        self.bot.housekeeping()
        self.bot.flush_outbox()
        self.assertEqual(self.tr()["status"], "pending")
        self.assertTrue(any("top up" in t for c, t in self.api.sent if c == ADMIN))

    def test_server_errors_retry_then_fail(self):
        FakeSarvam.status = 503
        self.voice(self.short, 8)
        for _ in range(8):
            self.bot.housekeeping()
            self.clock.t += 4000
        t = self.tr()
        self.assertEqual((t["status"], t["attempts"]), ("failed", 5))

    def test_monthly_cap(self):
        self.store.close(); self.tmp.cleanup()
        self.setUp(cap=0)
        self.voice(self.short, 8)
        self.bot.housekeeping()
        self.bot.housekeeping()
        self.bot.flush_outbox()
        self.assertEqual(self.tr()["status"], "over_budget")
        self.assertEqual(len(FakeSarvam.requests), 0)
        self.assertEqual(sum("limit" in t for c, t in self.api.sent if c == ADMIN), 1)

    def test_no_key_means_off(self):
        self.store.close(); self.tmp.cleanup()
        self.setUp(key="")
        self.voice(self.short, 8)
        self.bot.housekeeping()
        self.assertIsNone(self.tr())
        self.assertIn("off (no Sarvam key)", self.bot.status_text())

    def test_outage_no_attempt_counted(self):
        self.bot.transcriber.client = SarvamClient("k", url="http://127.0.0.1:9/x", timeout=2)
        self.voice(self.short, 8)
        from sentinel.telegram_api import NetworkError
        with self.assertRaises(NetworkError):
            self.bot.housekeeping()
        self.assertEqual((self.tr()["status"], self.tr()["attempts"]), ("pending", 0))

    def test_paused_does_not_transcribe(self):
        self.bot.process_update(upd(message=msg(ADMIN, ADMIN, "/pause")))
        self.voice(self.short, 8)
        self.bot.housekeeping()
        self.assertEqual(len(FakeSarvam.requests), 0)

    def test_voice_command_admin_private_only(self):
        self.voice(self.short, 8)
        self.bot.housekeeping()
        self.bot.process_update(upd(message=msg(ADMIN, ADMIN, "/voice")))
        self.bot.process_update(upd(message=msg(EMPLOYEE, EMPLOYEE, "/voice")))
        self.bot.flush_outbox()
        to_admin = [t for c, t in self.api.sent if c == ADMIN]
        self.assertTrue(any(TAMIL in t for t in to_admin))
        self.assertFalse(any(TAMIL in t for c, t in self.api.sent if c == EMPLOYEE))
        self.assertIn("Voice notes transcribed: 1 (0 waiting)", self.bot.status_text())


if __name__ == "__main__":
    unittest.main()
