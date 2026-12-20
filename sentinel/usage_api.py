"""Read-only usage endpoint for the "Biz Usage" phone widget: python -m sentinel.usage_api

Runs as its own small service, separate from the bot, so it can never slow or
crash the bot. Security:
* listens on 127.0.0.1 only; Caddy terminates HTTPS in front of it
* opens the database READ-ONLY (sqlite mode=ro) and runs only the aggregate
  queries in usage.summary(): no messages, transcripts, tickets or keys
* it is given only its own access token (USAGE_API_TOKEN), never the bot's env
  file, so it holds no Telegram/Sarvam/Claude secrets
* exactly one route, GET /v1/usage, needs "Authorization: Bearer <token>"
  (constant-time compare); repeated bad tokens from one address get 429
"""
from __future__ import annotations

import hmac
import json
import logging
import os
import sqlite3
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import usage

log = logging.getLogger("sentinel.usage_api")

MAX_BAD = 10          # bad tokens per address ...
BAD_WINDOW = 600      # ... per 10 minutes, then 429


class UsageAPI:
    def __init__(self, db_path: Path | str, token: str, tz: str = "Asia/Kolkata", clock=time.time):
        if len(token) < 32:
            raise ValueError("USAGE_API_TOKEN must be at least 32 characters")
        self.db_uri = f"file:{Path(db_path)}?mode=ro"
        self.token = token.encode()
        self.tz = tz
        self.clock = clock
        self._bad: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def authorized(self, header: str | None) -> bool:
        if not header or not header.startswith("Bearer "):
            return False
        return hmac.compare_digest(header[7:].strip().encode(), self.token)

    def throttled(self, ip: str) -> bool:
        with self._lock:
            now = self.clock()
            hits = [t for t in self._bad.get(ip, []) if now - t < BAD_WINDOW]
            self._bad[ip] = hits
            return len(hits) >= MAX_BAD

    def note_bad(self, ip: str) -> None:
        with self._lock:
            self._bad.setdefault(ip, []).append(self.clock())
            if len(self._bad) > 10000:  # bound memory
                self._bad.clear()

    def payload(self) -> dict:
        conn = sqlite3.connect(self.db_uri, uri=True, timeout=5)
        try:
            conn.execute("PRAGMA query_only=ON")
            return usage.summary(conn, self.clock(), self.tz)
        finally:
            conn.close()


def make_handler(api: UsageAPI):
    class Handler(BaseHTTPRequestHandler):
        server_version = "BizUsage/1"
        sys_version = ""

        def _ip(self) -> str:
            ip = self.client_address[0]
            # Behind the local Caddy proxy, trust its forwarded address only.
            if ip in ("127.0.0.1", "::1") and self.headers.get("X-Forwarded-For"):
                return self.headers["X-Forwarded-For"].split(",")[-1].strip()
            return ip

        def _send(self, code: int, body: dict) -> None:
            data = json.dumps(body, ensure_ascii=False).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)

        def do_GET(self):
            path = self.path.split("?", 1)[0]
            if path == "/healthz":
                return self._send(200, {"ok": True})
            if path != "/v1/usage":
                return self._send(404, {"error": "not found"})
            ip = self._ip()
            if api.throttled(ip):
                return self._send(429, {"error": "too many attempts"})
            if not api.authorized(self.headers.get("Authorization")):
                api.note_bad(ip)
                return self._send(401, {"error": "unauthorized"})
            try:
                return self._send(200, api.payload())
            except sqlite3.Error as e:
                log.error("database read failed: %s", type(e).__name__)
                return self._send(503, {"error": "usage data temporarily unavailable"})

        do_HEAD = do_GET

        def _deny(self):
            self._send(405, {"error": "read-only"})

        do_POST = do_PUT = do_PATCH = do_DELETE = _deny

        def log_message(self, fmt, *args):  # never log the Authorization header; path + status only
            log.info("%s %s", self._ip(), fmt % args)

    return Handler


def serve(api: UsageAPI, host: str = "127.0.0.1", port: int = 8787) -> ThreadingHTTPServer:
    srv = ThreadingHTTPServer((host, port), make_handler(api))
    srv.daemon_threads = True
    return srv


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    token = os.environ.get("USAGE_API_TOKEN", "").strip()
    data_dir = Path(os.environ.get("SENTINEL_DATA_DIR", "/var/lib/bizdocs-sentinel"))
    try:
        api = UsageAPI(data_dir / "sentinel.db", token, os.environ.get("SENTINEL_TZ", "Asia/Kolkata"))
    except ValueError as e:
        logging.critical("%s", e)
        return 2
    port = int(os.environ.get("USAGE_API_PORT", "8787"))
    srv = serve(api, "127.0.0.1", port)
    log.info("usage API on 127.0.0.1:%s (read-only)", port)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
