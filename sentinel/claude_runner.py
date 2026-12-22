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
import signal
import subprocess
import threading
from pathlib import Path

log = logging.getLogger("sentinel.claude")

BLOCKED_TOOLS = ("Bash,Edit,Write,MultiEdit,NotebookEdit,WebFetch,WebSearch,Task,Agent,"
                 "TodoWrite,KillShell,BashOutput,Monitor,AskUserQuestion")
# Phase 6 fix runs may edit files inside their worktree, but still get no shell, web or sub-agents.
FIX_BLOCKED_TOOLS = ("Bash,NotebookEdit,WebFetch,WebSearch,Task,Agent,TodoWrite,KillShell,BashOutput,"
                     "Monitor,AskUserQuestion")
PASS_ENV = ("PATH", "HOME", "LANG", "LC_ALL", "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY",
            "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY", "SENTINEL_CLAUDE_SOCKET")
AUTH_HINTS = ("invalid api key", "please run /login", "not logged in", "authentication",
              "oauth token", "unauthorized", "401", "credit balance")


class ClaudeError(Exception):
    def __init__(self, msg: str, auth: bool = False, limit: bool = False, lost_session: bool = False):
        super().__init__(msg)
        self.auth = auth
        self.limit = limit
        self.lost_session = lost_session


class ClaudeRunner:
    def __init__(self, binary: str = "claude", model: str = "sonnet", timeout: int = 240,
                 max_turns: int = 8, extra_env: dict | None = None):
        self.binary = binary
        self.model = model
        self.timeout = timeout
        self.max_turns = max_turns
        self.extra_env = extra_env or {}
        self.proc: subprocess.Popen | None = None
        self._lock = threading.Lock()

    def kill(self) -> None:
        """Emergency stop of a foreground run."""
        with self._lock:
            if self.proc is not None and self.proc.poll() is None:
                try:
                    os.killpg(self.proc.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    self.proc.kill()

    def available(self) -> bool:
        env = os.environ
        has_auth = env.get("CLAUDE_CODE_OAUTH_TOKEN") or env.get("ANTHROPIC_API_KEY") \
            or self.extra_env.get("CLAUDE_CODE_OAUTH_TOKEN") or self.extra_env.get("ANTHROPIC_API_KEY")
        if not has_auth and env.get("SENTINEL_CLAUDE_ISOLATED") != "1":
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

    def command(self, instruction: str, system: str, schema: dict, allowed: str = "Read",
                max_turns: int | None = None, add_dirs: tuple = (),
                blocked: str = BLOCKED_TOOLS, model: str | None = None, session: str | None = None,
                resume: bool = False) -> list[str]:
        cmd = [
            self.binary, "-p", instruction,
            "--output-format", "json",
            "--json-schema", json.dumps(schema),
            "--model", model or self.model,
            "--max-turns", str(max_turns or self.max_turns),
            "--permission-mode", "dontAsk",
            "--allowedTools", allowed,
            "--disallowedTools", blocked,
            "--append-system-prompt", system,
            # The BizDocs repo is only data here: its hooks and MCP servers must never run on this server.
            "--strict-mcp-config", "--settings", '{"disableAllHooks":true}',
        ]
        for d in add_dirs:
            cmd += ["--add-dir", str(d)]
        if session:   # documented: --session-id names a new session, --resume continues it from any folder
            cmd += ["--resume" if resume else "--session-id", session]
        else:
            cmd += ["--no-session-persistence"]
        return cmd

    @staticmethod
    def parse(returncode: int, stdout: str, stderr: str) -> dict:
        out = (stdout or "").strip()
        try:
            data = json.loads(out.splitlines()[-1] if out else "{}")
        except ValueError:
            data = {}
        low = (str(data.get("result") or "") + " " + (stderr or "")[-500:]).lower()
        if returncode != 0 or data.get("is_error"):
            if "no conversation found" in low:
                raise ClaudeError("the saved Claude session is gone", lost_session=True)
            if any(h in low for h in AUTH_HINTS):
                raise ClaudeError("Claude login problem", auth=True)
            if "usage limit" in low or "rate limit" in low or "limit reached" in low:
                raise ClaudeError("Claude plan usage limit reached", limit=True)
            if "max turns" in low or data.get("subtype") == "error_max_turns":
                raise ClaudeError("Claude ran out of steps before finishing")
            raise ClaudeError(f"Claude run failed (exit {returncode})")
        so = data.get("structured_output")
        if not isinstance(so, dict):
            raise ClaudeError("Claude returned no structured answer")
        return {"output": so, "cost_usd": data.get("total_cost_usd"), "turns": data.get("num_turns"),
                "session_id": data.get("session_id")}

    def run(self, instruction: str, stdin_text: str, system: str, schema: dict, workdir: Path,
            allowed: str = "Read", max_turns: int | None = None, add_dirs: tuple = (),
            blocked: str = BLOCKED_TOOLS, timeout: int | None = None, model: str | None = None,
            session: str | None = None, resume: bool = False) -> dict:
        cmd = self.command(instruction, system, schema, allowed=allowed, max_turns=max_turns,
                           add_dirs=add_dirs, blocked=blocked, model=model, session=session, resume=resume)
        limit = timeout or self.timeout
        try:
            with self._lock:
                proc = self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                                    stderr=subprocess.PIPE, text=True, cwd=str(workdir),
                                                    env=self._env(), start_new_session=True)
            out, err = proc.communicate(stdin_text, timeout=limit)
        except subprocess.TimeoutExpired:
            self.kill()
            proc.communicate()
            raise ClaudeError(f"Claude did not finish within {limit}s") from None
        except OSError as e:
            raise ClaudeError(f"could not start Claude Code: {type(e).__name__}") from None
        finally:
            self.proc = None
        return self.parse(proc.returncode, out, err)

    # ---- background runs (long investigations must not block Telegram) --------
    def start(self, instruction: str, stdin_text: str, system: str, schema: dict, cwd: Path,
              logdir: Path, allowed: str, max_turns: int, add_dirs: tuple = (), session: str | None = None,
              resume: bool = False) -> subprocess.Popen:
        cmd = self.command(instruction, system, schema, allowed=allowed, max_turns=max_turns, add_dirs=add_dirs,
                           session=session, resume=resume)
        logdir.mkdir(parents=True, exist_ok=True)
        (logdir / "stdin.txt").write_text(stdin_text)
        try:
            with open(logdir / "stdin.txt", "rb") as fin, open(logdir / "stdout.json", "wb") as fout, \
                    open(logdir / "stderr.txt", "wb") as ferr:
                # the child keeps its own copies of these files; ours are closed straight away
                return subprocess.Popen(cmd, cwd=str(cwd), env=self._env(), stdin=fin, stdout=fout,
                                        stderr=ferr, start_new_session=True)
        except OSError as e:
            raise ClaudeError(f"could not start Claude Code: {type(e).__name__}") from None

    def collect(self, proc: subprocess.Popen, logdir: Path) -> dict:
        rc = proc.wait()
        return self.parse(rc, (logdir / "stdout.json").read_text(errors="replace"),
                          (logdir / "stderr.txt").read_text(errors="replace"))
