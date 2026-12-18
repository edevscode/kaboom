"""Resilient zero-dependency Telegram Bot API client over persistent HTTPS Keep-Alive.

Uses dual thread-safe `http.client.HTTPSConnection` pools (one dedicated to long-polling
`getUpdates`, one for fast interactive calls like `sendMessage` / `editMessageText` /
`answerCallbackQuery`) with snappy connect timeouts, TCP keep-alive, and automatic retry
on transient handshake drops or stale Keep-Alive disconnects.

All network/HTTP errors have the bot token scrubbed before raising so secrets never leak
into logs or tracebacks.
"""

from __future__ import annotations

import http.client
import json
import secrets
import socket
import ssl
import threading
import time
from typing import Any, Callable, Optional
from urllib.parse import urlparse

from kaboom.remote.config import redact_token


TELEGRAM_API_BASE = "https://api.telegram.org"
DEFAULT_CONNECT_TIMEOUT = 6.0


class TelegramAPIError(Exception):
    """Raised when a Telegram Bot API request fails (token always redacted)."""

    def __init__(self, message: str, status_code: Optional[int] = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class _KeepAliveChannel:
    """Thread-safe persistent HTTP(S) connection channel with clean reconnect."""

    def __init__(
        self,
        scheme: str,
        host: str,
        port: int,
        ssl_context: ssl.SSLContext,
        connection_factory: Optional[Callable[[str, int, float, ssl.SSLContext], http.client.HTTPConnection]] = None,
    ) -> None:
        self._scheme = scheme
        self._host = host
        self._port = port
        self._ssl_ctx = ssl_context
        self._factory = connection_factory
        self._lock = threading.Lock()
        self._conn: Optional[http.client.HTTPConnection] = None

    def _new_connection(self, connect_timeout: float) -> http.client.HTTPConnection:
        if self._factory is not None:
            return self._factory(self._host, self._port, connect_timeout, self._ssl_ctx)
        if self._scheme == "http":
            return http.client.HTTPConnection(self._host, self._port, timeout=connect_timeout)
        return http.client.HTTPSConnection(
            self._host,
            self._port,
            timeout=connect_timeout,
            context=self._ssl_ctx,
        )

    def _reset_locked(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None

    def close(self) -> None:
        with self._lock:
            self._reset_locked()

    def post_json(
        self,
        path: str,
        body: bytes,
        connect_timeout: float,
        read_timeout: float,
        max_attempts: int,
    ) -> tuple[int, str, str]:
        """POST JSON over a reused TLS socket, reconnecting automatically on transient drops."""
        return self.post_raw(
            path=path,
            body=body,
            content_type="application/json",
            connect_timeout=connect_timeout,
            read_timeout=read_timeout,
            max_attempts=max_attempts,
        )

    def post_raw(
        self,
        path: str,
        body: bytes,
        content_type: str,
        connect_timeout: float,
        read_timeout: float,
        max_attempts: int,
    ) -> tuple[int, str, str]:
        """POST an arbitrary payload (JSON or multipart/form-data) over a reused TLS socket.

        Returns `(status_code, reason, response_body_text)`.
        """
        last_err: Optional[Exception] = None
        attempts = max(1, int(max_attempts))

        with self._lock:
            for attempt in range(attempts):
                reused = self._conn is not None and self._conn.sock is not None
                try:
                    if self._conn is None or self._conn.sock is None:
                        self._reset_locked()
                        conn = self._new_connection(connect_timeout)
                        conn.connect()
                        if conn.sock is not None:
                            try:
                                conn.sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
                            except OSError:
                                pass
                        self._conn = conn

                    assert self._conn is not None
                    if self._conn.sock is not None:
                        self._conn.sock.settimeout(read_timeout)
                    self._conn.timeout = read_timeout

                    self._conn.request(
                        "POST",
                        path,
                        body=body,
                        headers={
                            "Content-Type": content_type,
                            "Content-Length": str(len(body)),
                            "User-Agent": "KABOOM-Remote/1.4",
                            "Connection": "keep-alive",
                        },
                    )
                    resp = self._conn.getresponse()
                    raw = resp.read().decode("utf-8", errors="replace")
                    status = int(resp.status)
                    reason = str(resp.reason or "")

                    # Respect explicit Connection: close from server cleanly
                    if (resp.getheader("Connection") or "").lower() == "close":
                        self._reset_locked()

                    return status, reason, raw

                except (
                    http.client.HTTPException,
                    OSError,
                    TimeoutError,
                    ssl.SSLError,
                ) as exc:
                    last_err = exc
                    self._reset_locked()
                    if attempt + 1 >= attempts:
                        break
                    # Immediate retry if a reused Keep-Alive socket went stale; short backoff otherwise
                    if not reused:
                        time.sleep(min(1.5, 0.4 * (attempt + 1)))

        assert last_err is not None
        raise last_err

    def get_bytes(
        self,
        path: str,
        connect_timeout: float,
        read_timeout: float,
        max_bytes: int,
        max_attempts: int = 3,
    ) -> tuple[int, str, bytes]:
        """Download binary bytes (e.g., Telegram voice note) with strict size cap."""
        last_err: Optional[Exception] = None
        attempts = max(1, int(max_attempts))

        with self._lock:
            for attempt in range(attempts):
                reused = self._conn is not None and self._conn.sock is not None
                try:
                    if self._conn is None or self._conn.sock is None:
                        self._reset_locked()
                        conn = self._new_connection(connect_timeout)
                        conn.connect()
                        if conn.sock is not None:
                            try:
                                conn.sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
                            except OSError:
                                pass
                        self._conn = conn

                    assert self._conn is not None
                    if self._conn.sock is not None:
                        self._conn.sock.settimeout(read_timeout)
                    self._conn.timeout = read_timeout

                    self._conn.request(
                        "GET",
                        path,
                        headers={
                            "User-Agent": "KABOOM-Remote/1.4",
                            "Connection": "keep-alive",
                        },
                    )
                    resp = self._conn.getresponse()
                    status = int(resp.status)
                    reason = str(resp.reason or "")

                    # Read up to max_bytes + 1 so oversized payloads never exhaust RAM
                    data = resp.read(max_bytes + 1)
                    if len(data) > max_bytes:
                        self._reset_locked()
                        raise ValueError(f"Downloaded file exceeds limit ({max_bytes} bytes).")

                    if (resp.getheader("Connection") or "").lower() == "close":
                        self._reset_locked()

                    return status, reason, data

                except (
                    http.client.HTTPException,
                    OSError,
                    TimeoutError,
                    ssl.SSLError,
                ) as exc:
                    last_err = exc
                    self._reset_locked()
                    if attempt + 1 >= attempts:
                        break
                    if not reused:
                        time.sleep(min(1.5, 0.4 * (attempt + 1)))

        assert last_err is not None
        raise last_err


class TelegramClient:
    """Persistent Keep-Alive HTTPS client for the Telegram Bot API."""

    def __init__(
        self,
        bot_token: str,
        api_base: str = TELEGRAM_API_BASE,
        ssl_context: Optional[ssl.SSLContext] = None,
        connect_timeout: float = DEFAULT_CONNECT_TIMEOUT,
        connection_factory: Optional[Callable[[str, int, float, ssl.SSLContext], http.client.HTTPConnection]] = None,
    ) -> None:
        self._token = bot_token.strip()
        parsed = urlparse(api_base.rstrip("/"))
        scheme = (parsed.scheme or "https").lower()
        host = parsed.hostname or "api.telegram.org"
        port = parsed.port or (443 if scheme == "https" else 80)
        self._base_path = parsed.path.rstrip("/")
        self._ssl_ctx = ssl_context or ssl.create_default_context()
        self._connect_timeout = max(2.0, float(connect_timeout))

        # Separate persistent channels so interactive replies never block behind 25s getUpdates
        self._poll_channel = _KeepAliveChannel(
            scheme=scheme,
            host=host,
            port=port,
            ssl_context=self._ssl_ctx,
            connection_factory=connection_factory,
        )
        self._api_channel = _KeepAliveChannel(
            scheme=scheme,
            host=host,
            port=port,
            ssl_context=self._ssl_ctx,
            connection_factory=connection_factory,
        )

    def close(self) -> None:
        """Close persistent HTTPS connections cleanly."""
        self._poll_channel.close()
        self._api_channel.close()

    def _request(
        self,
        method: str,
        payload: Optional[dict[str, Any]] = None,
        timeout: float = 12.0,
        use_poll_channel: bool = False,
        max_attempts: int = 3,
    ) -> Any:
        path = f"{self._base_path}/bot{self._token}/{method}"
        body = json.dumps(payload or {}).encode("utf-8")
        channel = self._poll_channel if use_poll_channel else self._api_channel

        try:
            status, reason, raw = channel.post_json(
                path=path,
                body=body,
                connect_timeout=self._connect_timeout,
                read_timeout=float(timeout),
                max_attempts=max_attempts,
            )
        except (http.client.HTTPException, OSError, TimeoutError, ssl.SSLError) as exc:
            safe_msg = redact_token(f"Telegram API {method} network error: {exc}", self._token)
            raise TelegramAPIError(safe_msg) from None

        if status >= 400:
            detail = reason
            try:
                parsed_err = json.loads(raw)
                if isinstance(parsed_err, dict) and parsed_err.get("description"):
                    detail = str(parsed_err["description"])
            except Exception:
                pass
            safe_msg = redact_token(f"Telegram API {method} HTTP {status}: {detail}", self._token)
            raise TelegramAPIError(safe_msg, status_code=status) from None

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
        result = self._request("getMe", timeout=timeout, max_attempts=3)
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
        result = self._request(
            "getUpdates",
            payload=payload,
            timeout=float(timeout) + 10.0,
            use_poll_channel=True,
            max_attempts=2,
        )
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
        result = self._request("sendMessage", payload=payload, timeout=timeout, max_attempts=3)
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
            self._request("editMessageText", payload=payload, timeout=timeout, max_attempts=3)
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
        self._request("answerCallbackQuery", payload=payload, timeout=timeout, max_attempts=2)

    def set_my_commands(self, commands: list[dict[str, str]], timeout: float = 10.0) -> None:
        self._request("setMyCommands", payload={"commands": commands}, timeout=timeout, max_attempts=2)

    def set_chat_menu_button(
        self,
        chat_id: int,
        text: str,
        web_app_url: str,
        timeout: float = 10.0,
    ) -> None:
        """Pin a persistent 1-tap Mini App button right next to the Telegram chat input bar."""
        payload: dict[str, Any] = {
            "chat_id": int(chat_id),
            "menu_button": {
                "type": "web_app",
                "text": text[:32],
                "web_app": {"url": web_app_url},
            },
        }
        self._request("setChatMenuButton", payload=payload, timeout=timeout, max_attempts=2)

    def clear_chat_menu_button(self, chat_id: int, timeout: float = 10.0) -> None:
        """Restore default Telegram chat menu button when WebApp tunnel is disabled."""
        self._request(
            "setChatMenuButton",
            payload={"chat_id": int(chat_id), "menu_button": {"type": "default"}},
            timeout=timeout,
            max_attempts=2,
        )

    def get_file(self, file_id: str, timeout: float = 10.0) -> dict[str, Any]:
        """Resolve a Telegram file_id to its downloadable `file_path` metadata."""
        result = self._request("getFile", payload={"file_id": file_id}, timeout=timeout, max_attempts=3)
        return result if isinstance(result, dict) else {}

    def download_file(
        self,
        file_path: str,
        max_bytes: int = 5 * 1024 * 1024,
        timeout: float = 20.0,
    ) -> bytes:
        """Download a Telegram file (e.g., voice note .oga) cleanly with token redaction."""
        clean_path = file_path.lstrip("/")
        if not clean_path or ".." in clean_path:
            raise TelegramAPIError("Invalid Telegram file_path.")
        url_path = f"{self._base_path}/file/bot{self._token}/{clean_path}"
        try:
            status, reason, data = self._api_channel.get_bytes(
                path=url_path,
                connect_timeout=self._connect_timeout,
                read_timeout=float(timeout),
                max_bytes=max_bytes,
                max_attempts=3,
            )
        except ValueError as exc:
            raise TelegramAPIError(str(exc)) from None
        except (http.client.HTTPException, OSError, TimeoutError, ssl.SSLError) as exc:
            safe_msg = redact_token(f"Telegram file download network error: {exc}", self._token)
            raise TelegramAPIError(safe_msg) from None

        if status >= 400:
            safe_msg = redact_token(f"Telegram file download HTTP {status}: {reason}", self._token)
            raise TelegramAPIError(safe_msg, status_code=status) from None
        return data

    def _request_multipart(
        self,
        method: str,
        fields: dict[str, str],
        file_field_name: str,
        filename: str,
        file_bytes: bytes,
        file_mime: str = "image/png",
        timeout: float = 20.0,
        max_attempts: int = 2,
    ) -> Any:
        bnd = f"----KaboomTg{secrets.token_hex(12)}"
        chunks: list[bytes] = []
        for key, val in fields.items():
            chunks.append(f"--{bnd}\r\n".encode("ascii"))
            chunks.append(f'Content-Disposition: form-data; name="{key}"\r\n\r\n'.encode("utf-8"))
            chunks.append(f"{val}\r\n".encode("utf-8"))
        chunks.append(f"--{bnd}\r\n".encode("ascii"))
        chunks.append(
            (
                f'Content-Disposition: form-data; name="{file_field_name}"; filename="{filename}"\r\n'
                f"Content-Type: {file_mime}\r\n\r\n"
            ).encode("utf-8")
        )
        chunks.append(file_bytes)
        chunks.append(f"\r\n--{bnd}--\r\n".encode("ascii"))
        body = b"".join(chunks)

        path = f"{self._base_path}/bot{self._token}/{method}"
        try:
            status, reason, raw = self._api_channel.post_raw(
                path=path,
                body=body,
                content_type=f"multipart/form-data; boundary={bnd}",
                connect_timeout=self._connect_timeout,
                read_timeout=float(timeout),
                max_attempts=max_attempts,
            )
        except (http.client.HTTPException, OSError, TimeoutError, ssl.SSLError) as exc:
            safe_msg = redact_token(f"Telegram API {method} network error: {exc}", self._token)
            raise TelegramAPIError(safe_msg) from None

        if status >= 400:
            detail = reason
            try:
                parsed_err = json.loads(raw)
                if isinstance(parsed_err, dict) and parsed_err.get("description"):
                    detail = str(parsed_err["description"])
            except Exception:
                pass
            safe_msg = redact_token(f"Telegram API {method} HTTP {status}: {detail}", self._token)
            raise TelegramAPIError(safe_msg, status_code=status) from None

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

    def send_photo(
        self,
        chat_id: int,
        photo_bytes: bytes,
        caption: str = "",
        reply_markup: Optional[dict[str, Any]] = None,
        filename: str = "screen.png",
        timeout: float = 20.0,
    ) -> Optional[int]:
        """Upload an in-memory PNG screenshot to Telegram and return its `message_id`."""
        fields: dict[str, str] = {"chat_id": str(int(chat_id))}
        if caption:
            fields["caption"] = caption[:1024]
        if reply_markup is not None:
            fields["reply_markup"] = json.dumps(reply_markup)
        result = self._request_multipart(
            method="sendPhoto",
            fields=fields,
            file_field_name="photo",
            filename=filename,
            file_bytes=photo_bytes,
            file_mime="image/png",
            timeout=timeout,
            max_attempts=2,
        )
        if isinstance(result, dict) and isinstance(result.get("message_id"), int):
            return int(result["message_id"])
        return None

    def edit_message_media_photo(
        self,
        chat_id: int,
        message_id: int,
        photo_bytes: bytes,
        caption: str = "",
        reply_markup: Optional[dict[str, Any]] = None,
        filename: str = "screen.png",
        timeout: float = 20.0,
    ) -> bool:
        """Replace an existing photo message in-place for spam-free live visual monitoring."""
        media_obj: dict[str, Any] = {
            "type": "photo",
            "media": "attach://photo",
        }
        if caption:
            media_obj["caption"] = caption[:1024]
        fields: dict[str, str] = {
            "chat_id": str(int(chat_id)),
            "message_id": str(int(message_id)),
            "media": json.dumps(media_obj),
        }
        if reply_markup is not None:
            fields["reply_markup"] = json.dumps(reply_markup)
        try:
            self._request_multipart(
                method="editMessageMedia",
                fields=fields,
                file_field_name="photo",
                filename=filename,
                file_bytes=photo_bytes,
                file_mime="image/png",
                timeout=timeout,
                max_attempts=2,
            )
            return True
        except TelegramAPIError as exc:
            if "message is not modified" in str(exc).lower():
                return True
            raise
