"""Runs Claude Code as its own Linux user, `sentinel-claude`.

Started by systemd for each connection on /run/bizdocs-claude/claude.sock (only the `sentinel` user can
connect). This user holds the Claude login and nothing else: it cannot read Sentinel's keys, database,
approvals or deployment credentials, and cannot see other users' processes.

The request is an ordinary `claude` command line. It is checked against a fixed list, so even a wrong
request from Sentinel cannot start Claude with a shell, web access, other tool servers, or outside the
work folder. Standard library only; one file.
"""
import json
import os
import re
import select
import signal
import struct
import subprocess
import sys

WORK = os.environ.get("SENTINEL_WORK_DIR", "/var/lib/bizdocs-work")
CLAUDE = os.environ.get("CLAUDE_REAL_BIN", "claude")
SAFE_TOOLS = {"Read", "Grep", "Glob", "Edit", "Write", "MultiEdit"}
MUST_BLOCK = {"Bash", "WebFetch", "WebSearch", "Task", "Agent", "NotebookEdit"}
SETTINGS = '{"disableAllHooks":true}'
UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
ENV = ("PATH", "HOME", "LANG", "LC_ALL", "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY", "HTTPS_PROXY",
       "HTTP_PROXY", "NO_PROXY", "FAKE_CLAUDE_DIR")
MAX_REQUEST = 20_000_000


def inside(path: str) -> bool:
    root = os.path.realpath(WORK)
    return os.path.realpath(path).startswith(root + os.sep)


def check(argv: list, cwd: str) -> str:
    """Empty when the command is allowed, otherwise the reason."""
    if argv == ["--version"]:
        return ""
    rules = {
        "-p": lambda v: True, "--json-schema": lambda v: True, "--append-system-prompt": lambda v: True,
        "--output-format": lambda v: v == "json", "--model": lambda v: re.fullmatch(r"[\w.-]{1,60}", v),
        "--max-turns": lambda v: v.isascii() and v.isdigit() and int(v) <= 200,
        "--permission-mode": lambda v: v == "dontAsk", "--settings": lambda v: v == SETTINGS,
        "--allowedTools": lambda v: set(v.split(",")) <= SAFE_TOOLS,
        "--disallowedTools": lambda v: MUST_BLOCK <= set(v.split(",")),
        "--session-id": UUID.fullmatch, "--resume": UUID.fullmatch, "--add-dir": inside,
    }
    seen, i = set(), 0
    while i < len(argv):
        flag = argv[i]
        if flag in ("--strict-mcp-config", "--no-session-persistence"):
            i += 1
        elif flag in rules and i + 1 < len(argv) and isinstance(argv[i + 1], str) and rules[flag](argv[i + 1]):
            i += 2
        else:
            return f"not allowed: {str(flag)[:40]}"
        if flag in seen and flag != "--add-dir":
            return f"given twice: {flag}"
        seen.add(flag)
    missing = {"-p", "--permission-mode", "--allowedTools", "--disallowedTools", "--strict-mcp-config", "--settings"} - seen
    if missing:
        return f"missing: {', '.join(sorted(missing))}"
    return "" if inside(cwd) else "the folder is outside the work area"


def read_exact(fd: int, n: int) -> bytes:
    buf = b""
    while len(buf) < n:
        part = os.read(fd, min(1 << 16, n - len(buf)))
        if not part:
            raise EOFError
        buf += part
    return buf


def main(fd_in: int = 0, fd_out: int = 1) -> None:
    def send(kind: int, data: bytes) -> None:
        view = memoryview(struct.pack("!BI", kind, len(data)) + data)
        while view:
            view = view[os.write(fd_out, view):]

    def refuse(text: str) -> None:
        print(f"refused: {text}", file=sys.stderr)
        send(2, f"claude gate refused: {text}\n".encode())
        send(3, struct.pack("!i", 126))

    size, = struct.unpack("!I", read_exact(fd_in, 4))
    if size > MAX_REQUEST:
        return refuse("request too large")
    req = json.loads(read_exact(fd_in, size))
    argv, cwd = req.get("argv"), str(req.get("cwd") or "")
    if not isinstance(argv, list) or not all(isinstance(a, str) for a in argv):
        return refuse("bad request")
    why = check(argv, cwd)
    if why:
        return refuse(why)
    env = {k: os.environ[k] for k in ENV if k in os.environ}
    env.update(DISABLE_AUTOUPDATER="1", CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1")
    proc = subprocess.Popen([CLAUDE, *argv], cwd=cwd if inside(cwd) else None, env=env, stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
    try:
        body = memoryview(str(req.get("stdin") or "").encode())
        fin, fout, ferr = proc.stdin.fileno(), proc.stdout.fileno(), proc.stderr.fileno()
        os.set_blocking(fin, False)
        watch = {fout: 1, ferr: 2}
        while watch:
            r, w, _ = select.select([fd_in, *watch], [fin] if fin is not None else [], [])
            if fd_in in r and not os.read(fd_in, 1):
                raise EOFError      # Sentinel went away, was stopped, or gave up waiting
            if w:
                try:
                    body = body[os.write(fin, body[:1 << 16]):] if body else body
                except BlockingIOError:
                    pass
                except BrokenPipeError:
                    body = body[:0]
                if not body:
                    proc.stdin.close()
                    fin = None
            for f in [f for f in r if f in watch]:
                data = os.read(f, 1 << 16)
                if data:
                    send(watch[f], data)
                else:
                    del watch[f]
        send(3, struct.pack("!i", proc.wait()))
    except (EOFError, BrokenPipeError, ConnectionResetError):
        pass
    finally:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


if __name__ == "__main__":
    main()
