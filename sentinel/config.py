"""Configuration, read from environment variables.

On the server these come from /etc/bizdocs-sentinel/sentinel.env (mode 600),
loaded by systemd. Secrets are never written to logs or the database.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

VERSION = "0.3.0"


class ConfigError(RuntimeError):
    pass


@dataclass(frozen=True)
class Config:
    bot_token: str
    data_dir: Path
    claim_code: str
    api_base: str = "https://api.telegram.org"
    poll_timeout: int = 50
    thread_window_sec: int = 300   # same sender within 5 min continues their thread
    thread_quiet_sec: int = 180    # thread is ready after 3 min of silence
    storage_cap_mb: int = 2000     # stop downloading when attachments use this much disk
    sarvam_api_key: str = ""       # empty = voice notes are saved but not transcribed
    stt_monthly_minutes: int = 600 # spending cap for speech-to-text (~Rs 300/month on Sarvam)

    @property
    def db_path(self) -> Path:
        return self.data_dir / "sentinel.db"

    @staticmethod
    def from_env(env: dict[str, str] | None = None) -> "Config":
        env = dict(os.environ if env is None else env)
        token = env.get("TELEGRAM_BOT_TOKEN", "").strip()
        if not token or ":" not in token:
            raise ConfigError("TELEGRAM_BOT_TOKEN is missing or malformed")
        claim = env.get("SENTINEL_CLAIM_CODE", "").strip()
        if len(claim) < 6:
            raise ConfigError("SENTINEL_CLAIM_CODE is missing (re-run the installer)")
        data_dir = Path(env.get("SENTINEL_DATA_DIR", "/var/lib/bizdocs-sentinel"))
        data_dir.mkdir(parents=True, exist_ok=True)
        return Config(
            bot_token=token,
            data_dir=data_dir,
            claim_code=claim,
            api_base=env.get("TELEGRAM_API_BASE", "https://api.telegram.org").rstrip("/"),
            poll_timeout=int(env.get("SENTINEL_POLL_TIMEOUT", "50")),
            thread_window_sec=int(env.get("SENTINEL_THREAD_WINDOW_SEC", "300")),
            thread_quiet_sec=int(env.get("SENTINEL_THREAD_QUIET_SEC", "180")),
            storage_cap_mb=int(env.get("SENTINEL_STORAGE_CAP_MB", "2000")),
            sarvam_api_key=env.get("SARVAM_API_KEY", "").strip(),
            stt_monthly_minutes=int(env.get("SENTINEL_STT_MONTHLY_MINUTES", "600")),
        )


def redact(text: str, secret: str) -> str:
    """Remove a secret (and its numeric bot id prefix) from any string."""
    if secret and secret in text:
        text = text.replace(secret, "<redacted>")
    return text
