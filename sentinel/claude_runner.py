"""Run Claude Code headless (`claude -p`) in a locked-down way.

* Uses the owner's Claude plan through CLAUDE_CODE_OAUTH_TOKEN (or an API key if
  that is what is configured). `--bare` is NOT used because it ignores the plan token.
* Only the Read tool is allowed, and only inside a fresh working folder that holds
  copies of this ticket's files. Shell, editing, web and sub-agents are blocked.
* The conversation is passed on stdin as data; Claude must answer with JSON that
  matches a schema, which Sentinel validates again before acting on it.
* Only the variables Claude needs are passed to it: never the Telegram token or
  other service keys.
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
from pathlib import Path

log = logging.getLogger("sentinel.claude")

BLOCKED_TOOLS = ("Bash,Edit,Write,MultiEdit,NotebookEdit,WebFetch,WebSearch,Task,Agent,"
                 "TodoWrite,KillShell,BashOutput,Monitor,AskUserQuestion")
PASS_ENV = ("PATH", "HOME", "LANG", "LC_ALL", "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY",
            "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY")
AUTH_HINTS = ("invalid api key", "please run /login", "not logged in", "authentication",
              "oauth token", "unauthorized", "401", "credit balance")


class ClaudeError(Exception):
    def __init__(self, msg: str, auth: bool = False, limit: bool = False):
        super().__init__(msg)
        self.auth = auth
        self.limit = limit


class ClaudeRunner:
    def __init__(self, binary: str = "claude", model: str = "sonnet", timeout: int = 240,
                 max_turns: int = 8, extra_env: dict | None = None):
        self.binary = binary
        self.model = model
        self.timeout = timeout
        self.max_turns = max_turns
        self.extra_env = extra_env or {}

    def available(self) -> bool:
        env = os.environ
        has_auth = env.get("CLAUDE_CODE_OAUTH_TOKEN") or env.get("ANTHROPIC_API_KEY") \
            or self.extra_env.get("CLAUDE_CODE_OAUTH_TOKEN") or self.extra_env.get("ANTHROPIC_API_KEY")
        if not has_auth:
            return False
        try:
            subprocess.run([self.binary, "--version"], capture_output=True, timeout=30, check=True)
            return True
        except (OSError, subprocess.SubprocessError):
            return False

    def _env(self) -> dict:
        env = {k: os.environ[k] for k in PASS_ENV if k in os.environ}
        env.update(self.extra_env)
        env["DISABLE_AUTOUPDATER"] = "1"
        env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] = "1"
        return env

    def command(self, instruction: str, system: str, schema: dict) -> list[str]:
        return [
            self.binary, "-p", instruction,
            "--output-format", "json",
            "--json-schema", json.dumps(schema),
            "--model", self.model,
            "--max-turns", str(self.max_turns),
            "--permission-mode", "dontAsk",
            "--allowedTools", "Read",
            "--disallowedTools", BLOCKED_TOOLS,
            "--append-system-prompt", system,
        ]

    def run(self, instruction: str, stdin_text: str, system: str, schema: dict, workdir: Path) -> dict:
        cmd = self.command(instruction, system, schema)
        try:
            proc = subprocess.run(cmd, input=stdin_text, capture_output=True, text=True,
                                  cwd=str(workdir), env=self._env(), timeout=self.timeout)
        except subprocess.TimeoutExpired:
            raise ClaudeError(f"Claude did not finish within {self.timeout}s") from None
        except OSError as e:
            raise ClaudeError(f"could not start Claude Code: {type(e).__name__}") from None

        out = (proc.stdout or "").strip()
        try:
            data = json.loads(out.splitlines()[-1] if out else "{}")
        except ValueError:
            data = {}
        result_text = str(data.get("result") or "") + " " + (proc.stderr or "")[-500:]
        low = result_text.lower()
        if proc.returncode != 0 or data.get("is_error"):
            if any(h in low for h in AUTH_HINTS):
                raise ClaudeError("Claude login problem", auth=True)
            if "usage limit" in low or "rate limit" in low or "limit reached" in low:
                raise ClaudeError("Claude plan usage limit reached", limit=True)
            raise ClaudeError(f"Claude run failed (exit {proc.returncode})")
        so = data.get("structured_output")
        if not isinstance(so, dict):
            raise ClaudeError("Claude returned no structured answer")
        return {"output": so, "cost_usd": data.get("total_cost_usd"), "turns": data.get("num_turns"),
                "session_id": data.get("session_id")}
