"""Voice-note transcription with Sarvam AI (Saaras), built for Tamil, English and Tanglish.

* `codemix` mode keeps Tamil words in Tamil script and English words (GRN, DC,
  invoice, qty...) in English, which preserves what the employee actually said.
* Sarvam's synchronous API accepts up to 30 s per request, so longer notes are
  cut into 25 s pieces with ffmpeg and the pieces' transcripts are joined.
* A monthly minute cap stops spending; the admin is told once when it is hit.
* The original audio file is never modified.
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import socket
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

from .telegram_api import NetworkError

log = logging.getLogger("sentinel.stt")

SARVAM_URL = "https://api.sarvam.ai/speech-to-text"
MODEL = "saaras:v4"
MODE = "codemix"
CHUNK_SEC = 25
SYNC_LIMIT_SEC = 28
MAX_ATTEMPTS = 5
AUDIO_KINDS = ("voice", "audio")


class SttError(Exception):
    def __init__(self, msg: str, retryable: bool, key_problem: bool = False):
        super().__init__(msg)
        self.retryable = retryable
        self.key_problem = key_problem


class SarvamClient:
    def __init__(self, api_key: str, url: str = SARVAM_URL, timeout: float = 90):
        self.api_key = api_key
        self.url = url
        self.timeout = timeout

    def transcribe(self, path: Path) -> dict:
        boundary = uuid.uuid4().hex
        parts = []
        for name, value in (("model", MODEL), ("mode", MODE), ("language_code", "unknown")):
            parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode())
        ext = path.suffix.lower().lstrip(".") or "ogg"
        ctype = {"oga": "audio/ogg", "ogg": "audio/ogg", "opus": "audio/opus", "wav": "audio/wav",
                 "mp3": "audio/mpeg", "m4a": "audio/mp4"}.get(ext, "application/octet-stream")
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="audio.{ext}"\r\n'
            f"Content-Type: {ctype}\r\n\r\n".encode() + path.read_bytes() + b"\r\n")
        parts.append(f"--{boundary}--\r\n".encode())
        req = urllib.request.Request(
            self.url, data=b"".join(parts), method="POST",
            headers={"api-subscription-key": self.api_key,
                     "Content-Type": f"multipart/form-data; boundary={boundary}"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return json.loads(resp.read())
        except urllib.error.HTTPError as e:
            # 429 and 5xx are temporary; 400/403 mean a bad file or key.
            if e.code in (401, 403, 402):
                # 402 = credits used up; like a bad key it is not this file's fault: keep it waiting
                raise SttError(f"Sarvam HTTP {e.code}", retryable=True, key_problem=True) from None
            retry = e.code == 429 or e.code >= 500
            raise SttError(f"Sarvam HTTP {e.code}", retryable=retry) from None
        except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError) as e:
            raise NetworkError(f"Sarvam: {type(e).__name__}") from None
        except ValueError:
            raise SttError("Sarvam returned invalid JSON", retryable=True) from None


def probe_seconds(path: Path) -> float | None:
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
            capture_output=True, text=True, timeout=30, check=True).stdout.strip()
        return float(out)
    except (subprocess.SubprocessError, ValueError, FileNotFoundError):
        return None


def split_audio(path: Path, workdir: Path, chunk_sec: int = CHUNK_SEC) -> list[Path]:
    """Cut audio into mono 16 kHz WAV pieces of `chunk_sec` seconds."""
    pattern = workdir / "part%03d.wav"
    subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-i", str(path), "-ac", "1", "-ar", "16000",
         "-f", "segment", "-segment_time", str(chunk_sec), "-c:a", "pcm_s16le", str(pattern)],
        check=True, timeout=300, capture_output=True)
    return sorted(workdir.glob("part*.wav"))


class Transcriber:
    def __init__(self, store, data_dir: Path, client: SarvamClient | None,
                 monthly_minutes_cap: int, notify_admin, clock=time.time, meter=None):
        self.store = store
        self.meter = meter  # usage.Meter: records every billed Sarvam request
        self.data_dir = Path(data_dir)
        self.client = client
        self.cap_sec = monthly_minutes_cap * 60
        self.notify_admin = notify_admin
        self.clock = clock

    @property
    def enabled(self) -> bool:
        return self.client is not None

    def _month_key(self) -> str:
        t = time.gmtime(self.clock())
        return f"{t.tm_year:04d}-{t.tm_mon:02d}"

    def used_seconds_this_month(self) -> float:
        return self.store.conn.execute(
            "SELECT COALESCE(SUM(billed_seconds),0) FROM transcripts WHERE month=?",
            (self._month_key(),)).fetchone()[0]

    def _queue_new(self) -> None:
        """Create a pending transcript row for every downloaded voice/audio file."""
        self.store.conn.execute(
            "INSERT OR IGNORE INTO transcripts(attachment_id, status, created_at) "
            "SELECT a.id, 'pending', ? FROM attachments a "
            "WHERE a.status='done' AND a.kind IN ('voice','audio') "
            "AND NOT EXISTS (SELECT 1 FROM transcripts t WHERE t.attachment_id=a.id)",
            (self.clock(),))

    def has_work(self) -> bool:
        return self.enabled and self.store.conn.execute(
            "SELECT 1 FROM transcripts WHERE status='pending' AND next_try_at<=? LIMIT 1",
            (self.clock(),)).fetchone() is not None

    def run(self, limit: int = 3) -> int:
        if not self.enabled:
            return 0
        self._queue_new()
        rows = self.store.conn.execute(
            "SELECT t.*, a.local_path, a.duration FROM transcripts t JOIN attachments a "
            "ON a.id=t.attachment_id WHERE t.status='pending' AND t.next_try_at<=? "
            "ORDER BY t.id LIMIT ?", (self.clock(), limit)).fetchall()
        done = 0
        for row in rows:
            if self._one(row):
                done += 1
        return done

    def _set(self, tid: int, **f) -> None:
        cols = ",".join(f"{k}=?" for k in f)
        self.store.conn.execute(f"UPDATE transcripts SET {cols} WHERE id=?", (*f.values(), tid))

    def _one(self, row) -> bool:
        path = self.data_dir / row["local_path"]
        seconds = probe_seconds(path) or float(row["duration"] or 0)
        if self.used_seconds_this_month() + seconds > self.cap_sec:
            self._set(row["id"], status="over_budget", last_error="monthly minute cap reached")
            key = f"stt_cap_notified_{self._month_key()}"
            if self.store.get(key) is None:
                self.store.set(key, "1")
                self.notify_admin(
                    f"⚠️ Voice-note transcription paused: this month's limit of "
                    f"{self.cap_sec // 60} minutes is used up. Raise SENTINEL_STT_MONTHLY_MINUTES "
                    f"on the server to continue.")
            return False

        work = Path(tempfile.mkdtemp(prefix="stt-", dir=self.data_dir))
        try:
            pieces = [path] if seconds and seconds <= SYNC_LIMIT_SEC else split_audio(path, work)
            texts, langs = [], []
            for p in pieces:
                res = self.client.transcribe(p)
                # Sarvam has billed this request now, even if a later piece fails: meter it at once.
                self._meter(res, p, seconds if p == path else None, f"transcript:{row['id']}")
                if res.get("transcript"):
                    texts.append(res["transcript"].strip())
                if res.get("language_code"):
                    langs.append((res["language_code"], res.get("language_probability")))
        except NetworkError:
            raise  # internet down: retry when it is back, no attempt counted
        except SttError as e:
            if e.key_problem:  # not this file's fault: wait, keep the note, tell the admin
                self._set(row["id"], last_error=str(e), next_try_at=self.clock() + 3600)
                key = "stt_key_warned_" + time.strftime("%Y-%m-%d", time.gmtime(self.clock()))
                if self.store.get(key) is None:
                    self.store.set(key, "1")
                    self.notify_admin(
                        "⚠️ Sarvam stopped accepting voice notes (" + str(e) + "). If your free credit is used up, "
                        "top up at indus.sarvam.ai; if the key was changed, re-enter it with: "
                        "sentinel-secret SARVAM_API_KEY. Voice notes are kept and will be transcribed afterwards.")
                return False
            self._retry_or_fail(row, str(e), e.retryable)
            return False
        except (subprocess.SubprocessError, OSError) as e:
            self._retry_or_fail(row, f"audio processing: {type(e).__name__}", True)
            return False
        finally:
            shutil.rmtree(work, ignore_errors=True)

        lang, prob = (langs[0] if langs else (None, None))
        self._set(row["id"], status="done", text=" ".join(texts), language_code=lang,
                  language_probability=prob, provider="sarvam", model=MODEL, mode=MODE,
                  billed_seconds=seconds, month=self._month_key(), pieces=len(pieces),
                  attempts=row["attempts"] + 1, last_error=None, done_at=self.clock())
        self._recover(row["id"])
        return True

    def _recover(self, tid: int) -> None:
        """If a meter write failed during this note, add the usage now from the finished transcript."""
        if self.meter is None:
            return
        try:
            self.meter.recover_missing(tid)
        except Exception:  # tried again at the next start
            log.exception("could not check the usage of transcript %s", tid)

    def _meter(self, res: dict, piece: Path, seconds: float | None, ref: str) -> None:
        if self.meter is None:
            return
        try:
            secs = seconds or probe_seconds(piece) or float(CHUNK_SEC)
            rid = res.get("request_id")
            self.meter.record("sarvam", "stt", secs, request_id=str(rid) if rid else None,
                              model=MODEL, ref=ref)
        except Exception:  # metering must never stop a transcription
            log.exception("could not record Sarvam usage")

    def _retry_or_fail(self, row, error: str, retryable: bool) -> None:
        attempts = row["attempts"] + 1
        if not retryable or attempts >= MAX_ATTEMPTS:
            self._set(row["id"], status="failed", attempts=attempts, last_error=error)
            self.store.audit("transcript_failed", detail={"transcript": row["id"], "error": error})
        else:
            self._set(row["id"], attempts=attempts, last_error=error,
                      next_try_at=self.clock() + min(60 * 2 ** (attempts - 1), 3600))
