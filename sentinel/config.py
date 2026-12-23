"""Configuration, read from environment variables.

On the server these come from /etc/bizdocs-sentinel/sentinel.env (mode 600),
loaded by systemd. Secrets are never written to logs or the database.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

VERSION = "0.8.1"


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
    claude_auth: bool = False      # a Claude plan token or API key is configured
    claude_bin: str = "claude"
    claude_model: str = "sonnet"
    claude_triage_model: str = "haiku"   # sorts group messages; the main model re-reads only the doubtful ones
    app_url: str = "https://bizdocs-v2.vercel.app"   # checked before and after every deployment
    ai_daily_runs: int = 40        # max Claude triage runs per day (protects plan limits)
    repo_url: str = "https://github.com/padmabushanvasu-crypto/bizdocs-V2.git"
    repo_branch: str = "main"
    investigations_daily: int = 10 # max investigations per day
    investigation_timeout_sec: int = 1800
    parallel_ai: bool = False      # allow triage while an investigation runs (needs >= 4 GB RAM)
    sarvam_credit_inr: float = 100.0      # starting Sarvam credit (free signup grant)
    sarvam_stt_rate_per_min: float = 0.49 # Sarvam pay-as-you-go speech-to-text, Rs/min excl. GST
    timezone: str = "Asia/Kolkata"        # for "today" in usage figures
    # Phase 6: fixes on sentinel/* branches, only on the owner's /fix command
    work_dir: Path | None = None   # copies of code and files that Claude works in; None = inside data_dir
    deploy_app_id: str = ""        # GitHub App that merges after approval; its key comes from systemd credentials
    deploy_key: str = ""           # path of that key
    sentry_token: str = ""         # optional, read only: error reports BizDocs already sends to Sentry
    sentry_api: str = "https://us.sentry.io/api/0"
    sentry_org: str = "4511123639894016"
    sentry_project: str = "4511123672465408"
    github_token: str = ""         # fine-grained token for bizdocs-V2 (contents read/write); main is protected
    fixes_daily: int = 3
    fix_timeout_sec: int = 3600    # whole fix job
    fix_claude_timeout_sec: int = 1500
    fix_max_turns: int = 80
    fix_min_ram_mb: int = 3500     # refuse to fix on the 1 GB server
    fix_node_heap_mb: int = 2560
    fix_full_build: str = "auto"   # auto = only with >= 6 GB RAM (vite build needs ~4.5 GB); else Vercel preview
    fix_install_cmd: tuple = ("npm", "ci", "--ignore-scripts", "--no-audit", "--no-fund", "--prefer-offline")
    fix_test_cmd: tuple = ("npm", "test")
    fix_typecheck_cmd: tuple = ("npx", "--no-install", "tsc", "--noEmit", "-p", "tsconfig.app.json")
    fix_build_cmd: tuple = ("npm", "run", "build")
    fix_checks: str = "auto"       # auto = GitHub Actions for github.com repos (free, 16 GB); local = on this server
    github_repo: str = ""          # owner/repo; derived from repo_url when empty
    github_api: str = "https://api.github.com"
    github_workflow: str = "sentinel-checks.yml"
    fix_ci_timeout_sec: int = 1800
    fix_ci_start_timeout_sec: int = 300
    fix_ci_poll_sec: float = 20

    @property
    def work_root(self) -> Path:
        return self.work_dir or self.data_dir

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
            claude_auth=bool(env.get("CLAUDE_CODE_OAUTH_TOKEN", "").strip()
                             or env.get("ANTHROPIC_API_KEY", "").strip()
                             or env.get("SENTINEL_CLAUDE_ISOLATED") == "1"),
            work_dir=Path(env["SENTINEL_WORK_DIR"]) if env.get("SENTINEL_WORK_DIR") else None,
            deploy_app_id=env.get("SENTINEL_DEPLOY_APP_ID", "").strip(),
            deploy_key=str(Path(env["CREDENTIALS_DIRECTORY"]) / "deploy-key") if env.get("CREDENTIALS_DIRECTORY") else "",
            sentry_token=env.get("SENTRY_TOKEN", "").strip(),
            claude_bin=env.get("SENTINEL_CLAUDE_BIN", "claude"),
            claude_model=env.get("SENTINEL_CLAUDE_MODEL", "sonnet"),
            claude_triage_model=env.get("SENTINEL_CLAUDE_TRIAGE_MODEL", "haiku"),
            app_url=env.get("SENTINEL_APP_URL", "https://bizdocs-v2.vercel.app"),
            ai_daily_runs=int(env.get("SENTINEL_AI_DAILY_RUNS", "40")),
            repo_url=env.get("SENTINEL_REPO_URL", "https://github.com/padmabushanvasu-crypto/bizdocs-V2.git"),
            repo_branch=env.get("SENTINEL_REPO_BRANCH", "main"),
            investigations_daily=int(env.get("SENTINEL_INVESTIGATIONS_DAILY", "10")),
            investigation_timeout_sec=int(env.get("SENTINEL_INVESTIGATION_TIMEOUT_SEC", "1800")),
            parallel_ai=env.get("SENTINEL_PARALLEL_AI", "0") == "1",
            sarvam_credit_inr=float(env.get("SARVAM_CREDIT_INR", "100")),
            sarvam_stt_rate_per_min=float(env.get("SARVAM_STT_RATE_PER_MIN", "0.49")),
            timezone=env.get("SENTINEL_TZ", "Asia/Kolkata"),
            github_token=env.get("GITHUB_TOKEN", "").strip(),
            fixes_daily=int(env.get("SENTINEL_FIXES_DAILY", "3")),
            fix_timeout_sec=int(env.get("SENTINEL_FIX_TIMEOUT_SEC", "3600")),
            fix_min_ram_mb=int(env.get("SENTINEL_FIX_MIN_RAM_MB", "3500")),
            fix_node_heap_mb=int(env.get("SENTINEL_FIX_NODE_HEAP_MB", "2560")),
            fix_full_build=env.get("SENTINEL_FIX_FULL_BUILD", "auto"),
            fix_checks=env.get("SENTINEL_FIX_CHECKS", "auto"),
        )


def redact(text: str, secret: str) -> str:
    """Remove a secret (and its numeric bot id prefix) from any string."""
    if secret and secret in text:
        text = text.replace(secret, "<redacted>")
    return text
