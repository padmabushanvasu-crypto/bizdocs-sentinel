"""Minimal Telegram Bot API client (standard library only).

Errors are re-raised without the request URL, so the bot token can never
leak into logs or tracebacks.
"""
from __future__ import annotations

import json
import socket
import urllib.error
import urllib.request
from typing import Any


class NetworkError(Exception):
    """Telegram unreachable (internet down, DNS, timeout, 5xx). Retry later."""


class TelegramError(Exception):
    """Telegram answered ok=false (bad request, forbidden, conflict...)."""

    def __init__(self, code: int, description: str, retry_after: int | None = None):
        super().__init__(f"{code}: {description}")
        self.code = code
        self.description = description
        self.retry_after = retry_after


class FileTooLarge(Exception):
    pass


class TelegramAPI:
    def __init__(self, token: str, base: str = "https://api.telegram.org"):
        self._url = f"{base}/bot{token}/"
        self._file_url = f"{base}/file/bot{token}/"

    def get_file(self, file_id: str) -> dict:
        return self.call("getFile", {"file_id": file_id})

    def download_file(self, file_path: str, dest, max_bytes: int, timeout: float = 120) -> int:
        """Stream a Telegram file into the open binary file `dest`. Returns bytes written."""
        req = urllib.request.Request(self._file_url + file_path)
        written = 0
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                while True:
                    chunk = resp.read(64 * 1024)
                    if not chunk:
                        break
                    written += len(chunk)
                    if written > max_bytes:
                        raise FileTooLarge(f"over {max_bytes} bytes")
                    dest.write(chunk)
        except urllib.error.HTTPError as e:
            if e.code >= 500:
                raise NetworkError(f"download: HTTP {e.code}") from None
            raise TelegramError(e.code, "file download refused") from None
        except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError) as e:
            raise NetworkError(f"download: {type(e).__name__}") from None
        return written

    def call(self, method: str, params: dict[str, Any] | None = None, timeout: float = 30) -> Any:
        data = json.dumps(params or {}).encode()
        req = urllib.request.Request(
            self._url + method, data=data, headers={"Content-Type": "application/json"}
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = resp.read()
        except urllib.error.HTTPError as e:  # Telegram returns JSON error bodies
            try:
                body = e.read()
            except Exception:
                body = b""
            if e.code >= 500 or not body:
                raise NetworkError(f"{method}: HTTP {e.code}") from None
        except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError, OSError) as e:
            raise NetworkError(f"{method}: {type(e).__name__}") from None

        try:
            payload = json.loads(body)
        except ValueError:
            raise NetworkError(f"{method}: invalid JSON from Telegram") from None
        if not payload.get("ok"):
            params_ = payload.get("parameters") or {}
            raise TelegramError(
                int(payload.get("error_code", 0)),
                str(payload.get("description", "unknown error")),
                params_.get("retry_after"),
            )
        return payload.get("result")

    # convenience wrappers -------------------------------------------------
    def get_me(self) -> dict:
        return self.call("getMe")

    def get_updates(self, offset: int | None, timeout: int) -> list[dict]:
        params: dict[str, Any] = {
            "timeout": timeout,
            "allowed_updates": ["message", "edited_message", "my_chat_member", "callback_query"],
        }
        if offset is not None:
            params["offset"] = offset
        return self.call("getUpdates", params, timeout=timeout + 15)

    def send_message(self, chat_id: int, text: str, reply_to: int | None = None,
                     reply_markup: dict | None = None) -> dict:
        params: dict[str, Any] = {"chat_id": chat_id, "text": text, "disable_web_page_preview": True}
        if reply_to:
            params["reply_parameters"] = {"message_id": reply_to, "allow_sending_without_reply": True}
        if reply_markup:
            params["reply_markup"] = reply_markup
        return self.call("sendMessage", params)

    def edit_message(self, chat_id: int, message_id: int, text: str) -> None:
        """Replace a message's text and remove its buttons."""
        self.call("editMessageText", {"chat_id": chat_id, "message_id": message_id, "text": text,
                                      "link_preview_options": {"is_disabled": True}})

    def answer_callback(self, callback_id: str, text: str = "", alert: bool = False) -> None:
        self.call("answerCallbackQuery", {"callback_query_id": callback_id, "text": text, "show_alert": alert})

    def set_commands(self, commands: list[dict], scope: dict) -> None:
        self.call("setMyCommands", {"commands": commands, "scope": scope})

    def leave_chat(self, chat_id: int) -> None:
        self.call("leaveChat", {"chat_id": chat_id})

    def pin(self, chat_id: int, message_id: int) -> None:
        self.call("pinChatMessage", {"chat_id": chat_id, "message_id": message_id,
                                     "disable_notification": True})
