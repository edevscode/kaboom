"""Minimal zero-dependency Telegram Bot API client over HTTPS (stdlib urllib).

All network/HTTP errors have the bot token scrubbed before raising so secrets
never leak into logs or tracebacks.
"""

from __future__ import annotations

import json
import ssl
from typing import Any, Optional
import urllib.error
import urllib.request

from kaboom.remote.config import redact_token


TELEGRAM_API_BASE = "https://api.telegram.org"


class TelegramAPIError(Exception):
    """Raised when a Telegram Bot API request fails (token always redacted)."""

    def __init__(self, message: str, status_code: Optional[int] = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class TelegramClient:
    """Lightweight synchronous HTTPS client for the Telegram Bot API."""

    def __init__(
        self,
        bot_token: str,
        api_base: str = TELEGRAM_API_BASE,
        ssl_context: Optional[ssl.SSLContext] = None,
    ) -> None:
        self._token = bot_token.strip()
        self._api_base = api_base.rstrip("/")
        self._ssl_ctx = ssl_context or ssl.create_default_context()

    def _request(
        self,
        method: str,
        payload: Optional[dict[str, Any]] = None,
        timeout: float = 15.0,
    ) -> Any:
        url = f"{self._api_base}/bot{self._token}/{method}"
        body = json.dumps(payload or {}).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=body,
            headers={
                "Content-Type": "application/json",
                "User-Agent": "KABOOM-Remote/1.3",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=self._ssl_ctx) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                err_body = exc.read().decode("utf-8", errors="replace")
                parsed_err = json.loads(err_body)
                if isinstance(parsed_err, dict) and parsed_err.get("description"):
                    detail = str(parsed_err["description"])
            except Exception:
                detail = str(exc.reason)
            finally:
                try:
                    exc.close()
                except Exception:
                    pass
            safe_msg = redact_token(f"Telegram API {method} HTTP {exc.code}: {detail}", self._token)
            raise TelegramAPIError(safe_msg, status_code=exc.code) from None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            safe_msg = redact_token(f"Telegram API {method} network error: {exc}", self._token)
            raise TelegramAPIError(safe_msg) from None

        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise TelegramAPIError(f"Telegram API {method} returned invalid JSON ({exc}).") from None

        if not isinstance(parsed, dict) or not parsed.get("ok"):
            desc = parsed.get("description", "unknown error") if isinstance(parsed, dict) else "malformed response"
            code = parsed.get("error_code") if isinstance(parsed, dict) else None
            safe_msg = redact_token(f"Telegram API {method} error: {desc}", self._token)
            raise TelegramAPIError(safe_msg, status_code=code if isinstance(code, int) else None)

        return parsed.get("result")

    def get_me(self, timeout: float = 10.0) -> dict[str, Any]:
        result = self._request("getMe", timeout=timeout)
        return result if isinstance(result, dict) else {}

    def get_updates(
        self,
        offset: Optional[int] = None,
        timeout: int = 25,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        payload: dict[str, Any] = {
            "timeout": max(0, int(timeout)),
            "limit": max(1, min(100, int(limit))),
            "allowed_updates": ["message", "callback_query"],
        }
        if offset is not None:
            payload["offset"] = int(offset)
        result = self._request("getUpdates", payload=payload, timeout=float(timeout) + 10.0)
        return result if isinstance(result, list) else []

    def send_message(
        self,
        chat_id: int,
        text: str,
        reply_markup: Optional[dict[str, Any]] = None,
        timeout: float = 12.0,
    ) -> Optional[int]:
        payload: dict[str, Any] = {
            "chat_id": int(chat_id),
            "text": text,
            "disable_web_page_preview": True,
        }
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        result = self._request("sendMessage", payload=payload, timeout=timeout)
        if isinstance(result, dict) and isinstance(result.get("message_id"), int):
            return int(result["message_id"])
        return None

    def edit_message_text(
        self,
        chat_id: int,
        message_id: int,
        text: str,
        reply_markup: Optional[dict[str, Any]] = None,
        timeout: float = 12.0,
    ) -> bool:
        payload: dict[str, Any] = {
            "chat_id": int(chat_id),
            "message_id": int(message_id),
            "text": text,
            "disable_web_page_preview": True,
        }
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        try:
            self._request("editMessageText", payload=payload, timeout=timeout)
            return True
        except TelegramAPIError as exc:
            # Benign Telegram error when editing to identical text
            if "message is not modified" in str(exc).lower():
                return True
            raise

    def answer_callback_query(
        self,
        callback_query_id: str,
        text: str = "",
        show_alert: bool = False,
        timeout: float = 8.0,
    ) -> None:
        payload: dict[str, Any] = {
            "callback_query_id": callback_query_id,
            "show_alert": bool(show_alert),
        }
        if text:
            payload["text"] = text[:180]
        self._request("answerCallbackQuery", payload=payload, timeout=timeout)

    def set_my_commands(self, commands: list[dict[str, str]], timeout: float = 10.0) -> None:
        self._request("setMyCommands", payload={"commands": commands}, timeout=timeout)
