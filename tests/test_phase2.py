"""Phase 2 tests: attachment downloads and grouping messages into threads."""
from __future__ import annotations

import hashlib
import tempfile
import unittest
from pathlib import Path

from sentinel.bot import Sentinel
from sentinel.config import Config
from sentinel.db import Store
from sentinel.telegram_api import NetworkError, TelegramError
from tests.test_phase1 import ADMIN, CODE, EMPLOYEE, GROUP, TOKEN, FakeAPI, msg, upd

OTHER = 4444
T0 = 1765700000


class Clock:
    def __init__(self, t=T0):
        self.t = float(t)

    def __call__(self):
        return self.t


class FilesAPI(FakeAPI):
    def __init__(self):
        super().__init__()
        self.files: dict[str, bytes] = {}
        self.get_file_error: Exception | None = None
        self.download_calls = 0

    def get_file(self, file_id):
        if self.offline:
            raise NetworkError("getFile: URLError")
        if self.get_file_error:
            raise self.get_file_error
        ext = {"ph": "photos/file_1.jpg", "vo": "voice/file_2.oga", "dc": "documents/file_3.pdf"}
        return {"file_id": file_id, "file_path": ext.get(file_id[:2], "documents/x")}

    def download_file(self, file_path, dest, max_bytes, timeout=120):
        self.download_calls += 1
        if self.offline:
            raise NetworkError("download: URLError")
        data = self.files.get(file_path, b"\x89PNG fake image bytes")
        dest.write(data)
        return len(data)


def gmsg(user, text=None, t=0, **extra):
    m = msg(GROUP, user, text, **extra)
    m["date"] = T0 + t
    return m


class Phase2(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = Config(bot_token=TOKEN, data_dir=Path(self.tmp.name), claim_code=CODE)
        self.store = Store(self.cfg.db_path)
        self.api = FilesAPI()
        self.clock = Clock()
        self.bot = Sentinel(self.cfg, self.store, self.api, sleep=lambda s: None, clock=self.clock)
        self.bot.connect()
        for u in (upd(message=msg(ADMIN, ADMIN, f"/claim {CODE}")),
                  upd(message=msg(GROUP, ADMIN, "/bind"))):
            self.bot.process_update(u)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def feed(self, *messages):
        for m in messages:
            self.bot.process_update(upd(message=m))

    def thread_of(self, message_id):
        return self.store.conn.execute(
            "SELECT thread_id FROM messages WHERE message_id=? ORDER BY id LIMIT 1", (message_id,)
        ).fetchone()[0]

    def att(self):
        return self.store.conn.execute("SELECT * FROM attachments ORDER BY id").fetchall()

    # ---- downloads ---------------------------------------------------------
    def test_photo_downloaded_with_hash(self):
        data = b"screenshot-bytes"
        self.api.files["photos/file_1.jpg"] = data
        photo = [{"file_id": "ph_small", "file_unique_id": "s", "file_size": 10},
                 {"file_id": "ph_big", "file_unique_id": "b", "file_size": 16}]
        self.feed(gmsg(EMPLOYEE, photo=photo, caption="Invoice total wrong"))
        self.bot.housekeeping()
        a = self.att()[0]
        self.assertEqual(a["status"], "done")
        self.assertEqual(a["file_id"], "ph_big")
        self.assertEqual(a["sha256"], hashlib.sha256(data).hexdigest())
        path = Path(self.tmp.name) / a["local_path"]
        self.assertEqual(path.read_bytes(), data)
        self.assertTrue(path.name.endswith("_photo.jpg"))

    def test_voice_and_document_kept_with_metadata(self):
        self.feed(gmsg(EMPLOYEE, voice={"file_id": "vo1", "file_unique_id": "v", "duration": 12,
                                        "mime_type": "audio/ogg"}),
                  gmsg(EMPLOYEE, t=5, document={"file_id": "dc1", "file_unique_id": "d",
                                                "file_name": "../../etc/passwd.pdf",
                                                "mime_type": "application/pdf"}))
        self.bot.housekeeping()
        v, d = self.att()
        self.assertEqual((v["kind"], v["duration"], v["status"]), ("voice", 12, "done"))
        self.assertTrue(v["local_path"].endswith(".oga"))
        # sender's file name is only stored, never used as a path
        self.assertEqual(d["file_name"], "../../etc/passwd.pdf")
        self.assertNotIn("passwd", d["local_path"])
        self.assertTrue(d["local_path"].endswith("_document.pdf"))

    def test_too_large_not_downloaded(self):
        self.feed(gmsg(EMPLOYEE, video={"file_id": "vd1", "file_size": 50 * 1024 * 1024}))
        self.bot.housekeeping()
        self.assertEqual(self.att()[0]["status"], "too_large")
        self.assertEqual(self.api.download_calls, 0)

    def test_stickers_not_downloaded(self):
        self.feed(gmsg(EMPLOYEE, sticker={"file_id": "st1"}))
        self.assertEqual(len(self.att()), 0)

    def test_outage_keeps_file_pending_then_downloads(self):
        self.feed(gmsg(EMPLOYEE, photo=[{"file_id": "ph1"}]))
        self.api.offline = True
        with self.assertRaises(NetworkError):
            self.bot.housekeeping()
        a = self.att()[0]
        self.assertEqual((a["status"], a["attempts"]), ("pending", 0))
        self.api.offline = False
        self.bot.housekeeping()
        self.assertEqual(self.att()[0]["status"], "done")

    def test_telegram_error_retries_then_fails(self):
        self.feed(gmsg(EMPLOYEE, photo=[{"file_id": "ph1"}]))
        self.api.get_file_error = TelegramError(400, "Bad Request: wrong file_id")
        for _ in range(10):
            self.clock.t += 4000
            self.bot.housekeeping()
        a = self.att()[0]
        self.assertEqual(a["status"], "failed")
        self.assertEqual(a["attempts"], 6)
        self.assertNotIn("SECRET", a["last_error"] or "")

    def test_storage_cap(self):
        self.store.conn.execute("UPDATE settings SET value=value")  # no-op
        self.bot.downloader.cap_bytes = 10
        self.feed(gmsg(EMPLOYEE, photo=[{"file_id": "ph1", "file_size": 100}]))
        self.bot.housekeeping()
        self.assertEqual(self.att()[0]["status"], "skipped")

    def test_pending_downloads_survive_restart(self):
        self.feed(gmsg(EMPLOYEE, photo=[{"file_id": "ph1"}]))
        self.store.close()
        self.store = Store(self.cfg.db_path)
        self.bot = Sentinel(self.cfg, self.store, self.api, sleep=lambda s: None, clock=self.clock)
        self.bot.housekeeping()
        self.assertEqual(self.att()[0]["status"], "done")

    # ---- threads ------------------------------------------------------------
    def test_text_then_screenshot_then_voice_one_thread(self):
        a = gmsg(EMPLOYEE, "DC print la jig varala", t=0)
        b = gmsg(EMPLOYEE, t=40, photo=[{"file_id": "ph1"}])
        c = gmsg(EMPLOYEE, t=90, voice={"file_id": "vo1"})
        self.feed(a, b, c)
        self.assertEqual(len({self.thread_of(x["message_id"]) for x in (a, b, c)}), 1)

    def test_same_sender_after_window_new_thread(self):
        a = gmsg(EMPLOYEE, "issue one", t=0)
        b = gmsg(EMPLOYEE, "different issue", t=301)
        self.feed(a, b)
        self.assertNotEqual(self.thread_of(a["message_id"]), self.thread_of(b["message_id"]))

    def test_two_people_separate_threads(self):
        a = gmsg(EMPLOYEE, "GRN problem", t=0)
        b = gmsg(OTHER, "Stock register wrong", t=10)
        self.feed(a, b)
        self.assertNotEqual(self.thread_of(a["message_id"]), self.thread_of(b["message_id"]))

    def test_reply_from_other_person_joins_thread(self):
        a = gmsg(EMPLOYEE, "GRN 2206 qty mismatch", t=0)
        b = gmsg(OTHER, "same for GRN 2210", t=600, reply_to_message=a)
        self.feed(a, b)
        self.assertEqual(self.thread_of(a["message_id"]), self.thread_of(b["message_id"]))

    def test_album_one_thread_even_from_two_senders(self):
        a = gmsg(EMPLOYEE, t=0, photo=[{"file_id": "ph1"}], media_group_id="alb1")
        b = gmsg(OTHER, t=1, photo=[{"file_id": "ph2"}], media_group_id="alb1")
        self.feed(a, b)
        self.assertEqual(self.thread_of(a["message_id"]), self.thread_of(b["message_id"]))

    def test_edit_stays_with_original(self):
        a = gmsg(EMPLOYEE, "qty 10", t=0)
        self.feed(a)
        self.feed(gmsg(OTHER, "unrelated", t=5))
        edited = dict(a, text="qty 100", edit_date=T0 + 900)
        self.bot.process_update(upd(kind="edited_message", **edited))
        rows = self.store.conn.execute(
            "SELECT thread_id FROM messages WHERE message_id=?", (a["message_id"],)).fetchall()
        self.assertEqual(len({r[0] for r in rows}), 1)

    def test_thread_ready_after_quiet_and_reopens_on_reply(self):
        a = gmsg(EMPLOYEE, "Physical count approve aagala", t=0)
        self.feed(a)
        tid = self.thread_of(a["message_id"])
        self.clock.t = T0 + 100
        self.bot.housekeeping()
        status = lambda: self.store.conn.execute("SELECT status FROM threads WHERE id=?", (tid,)).fetchone()[0]
        self.assertEqual(status(), "open")
        self.clock.t = T0 + 181
        self.bot.housekeeping()
        self.assertEqual(status(), "ready")
        self.feed(gmsg(OTHER, "enakkum same", t=200, reply_to_message=a))
        self.assertEqual(status(), "open")

    def test_backfill_of_phase1_messages(self):
        # simulate a message stored by v0.1 (no thread, no attachment row)
        m = gmsg(EMPLOYEE, t=0, photo=[{"file_id": "ph1"}])
        self.feed(m)
        self.store.conn.execute("UPDATE messages SET thread_id=NULL")
        self.store.conn.execute("DELETE FROM attachments")
        self.store.conn.execute("DELETE FROM threads")
        bot2 = Sentinel(self.cfg, self.store, self.api, sleep=lambda s: None, clock=self.clock)
        self.assertIsNotNone(self.thread_of(m["message_id"]))
        bot2.housekeeping()
        self.assertEqual(self.att()[0]["status"], "done")

    def test_status_shows_files_and_threads(self):
        self.feed(gmsg(EMPLOYEE, "x", t=0), gmsg(EMPLOYEE, t=10, photo=[{"file_id": "ph1"}]))
        self.bot.housekeeping()
        text = self.bot.status_text()
        self.assertIn("Files saved: 1 (0 waiting, 0 not saved)", text)
        self.assertIn("Draft tickets: 1 collecting, 0 ready", text)


if __name__ == "__main__":
    unittest.main()
