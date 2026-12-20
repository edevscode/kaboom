"""Authenticated localhost-only HTTP API server for the DeeDee Mini App / Phone Web HUD.

Uses pure Python stdlib `http.server.ThreadingHTTPServer` bound strictly to `127.0.0.1:0`
(ephemeral loopback port). Every `/api/*` endpoint enforces strict single-owner auth via:
  1. Telegram WebApp `X-Telegram-Init-Data` cryptographic HMAC-SHA256 verification
     (checking signature, `auth_date` freshness, and exact `authorized_user_id`), OR
  2. Per-boot 256-bit cryptographically random Bearer token delivered strictly in the
     private owner Telegram DM `#token=<secret>` URL fragment.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import secrets
import threading
import time
from typing import Any, Optional, Protocol
from urllib.parse import parse_qs, parse_qsl, urlparse

from kaboom.remote.screen import ScreenCaptureError, ScreenLockedError
from kaboom.remote.tts import TTSError
from kaboom.remote.voice import MAX_VOICE_BYTES
from kaboom.remote.webapp_ui import render_deedee_hud_html


MAX_COMMAND_BODY_BYTES = 16 * 1024  # 16 KB cap for JSON command payloads
MAX_TTS_BODY_BYTES = 4 * 1024       # 4 KB cap for TTS synthesis payloads
MAX_INIT_DATA_AGE_SECONDS = 24 * 3600


class HudBackend(Protocol):
    """Interface implemented by KaboomRemoteController for the DeeDee Web HUD."""

    def get_hud_status_dict(self) -> dict[str, Any]: ...
    def capture_hud_screen_bytes(self) -> bytes: ...
    def synthesize_hud_tts_bytes(self, text: str) -> bytes: ...
    def handle_hud_command(
        self,
        text: str,
        from_voice: bool = False,
        require_wake_word: bool = False,
        defer_execution: bool = False,
        strict_keywords: bool = False,
        multi_chunk_prompt: bool = False,
    ) -> dict[str, Any]: ...
    def handle_hud_voice(
        self,
        audio_bytes: bytes,
        mime_type: str,
        require_wake_word: bool = False,
        defer_execution: bool = False,
        strict_keywords: bool = False,
        multi_chunk_prompt: bool = False,
    ) -> dict[str, Any]: ...
    def handle_hud_prompt_idle(self) -> dict[str, Any]: ...
    def execute_pending_hud_action(self, action_id: str) -> dict[str, Any]: ...


def verify_telegram_init_data(
    init_data: str,
    bot_token: str,
    expected_user_id: int,
    max_age_seconds: int = MAX_INIT_DATA_AGE_SECONDS,
    now_ts: Optional[float] = None,
) -> bool:
    """Verify official Telegram Mini App `initData` HMAC-SHA256 signature & owner user_id."""
    if not init_data or not bot_token or expected_user_id <= 0:
        return False

    try:
        pairs = parse_qsl(init_data, keep_blank_values=True, strict_parsing=False)
    except ValueError:
        return False
    if not pairs:
        return False

    kv = dict(pairs)
    supplied_hash = kv.get("hash", "")
    if not supplied_hash or len(supplied_hash) != 64:
        return False

    # Validate auth_date freshness
    try:
        auth_date = int(kv.get("auth_date", "0"))
    except ValueError:
        return False
    now = float(now_ts if now_ts is not None else time.time())
    if auth_date <= 0 or abs(now - auth_date) > max_age_seconds:
        return False

    # Build canonical data_check_string (alphabetical, excluding 'hash')
    data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(pairs) if k != "hash")
    secret_key = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
    expected_hash = hmac.new(secret_key, data_check_string.encode("utf-8"), hashlib.sha256).hexdigest()
    if not secrets.compare_digest(supplied_hash.lower(), expected_hash.lower()):
        return False

    # Strictly enforce single authorized Telegram owner user_id
    raw_user = kv.get("user", "")
    try:
        user_obj = json.loads(raw_user)
    except (ValueError, json.JSONDecodeError):
        return False
    if not isinstance(user_obj, dict):
        return False
    uid = user_obj.get("id")
    return isinstance(uid, int) and not isinstance(uid, bool) and uid == expected_user_id


def verify_bearer_token(auth_header: str, expected_token: str) -> bool:
    """Constant-time validation of `Authorization: Bearer <token>`."""
    if not auth_header or not expected_token:
        return False
    parts = auth_header.strip().split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return False
    return secrets.compare_digest(parts[1].strip(), expected_token)


class DeeDeeWebAppServer:
    """Localhost-only ThreadingHTTPServer hosting the DeeDee HUD and authenticated APIs."""

    def __init__(
        self,
        backend: HudBackend,
        bot_token: str,
        authorized_user_id: int,
        logger: logging.Logger,
        assistant_name: str = "DeeDee",
        session_token: Optional[str] = None,
        port: int = 0,
    ) -> None:
        self._backend = backend
        self._bot_token = bot_token
        self._authorized_user_id = int(authorized_user_id)
        self._logger = logger
        self._assistant_name = assistant_name or "DeeDee"
        self.session_token = session_token or secrets.token_urlsafe(32)
        self._requested_port = int(port)
        self._httpd: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None

    @property
    def port(self) -> int:
        if self._httpd is None:
            return 0
        return int(self._httpd.server_address[1])

    def is_request_authorized(self, auth_header: str, init_data_header: str) -> bool:
        """Accept either a verified Telegram Mini App signature OR our per-boot Bearer token."""
        if init_data_header and verify_telegram_init_data(
            init_data=init_data_header,
            bot_token=self._bot_token,
            expected_user_id=self._authorized_user_id,
        ):
            return True
        if auth_header and verify_bearer_token(auth_header, self.session_token):
            return True
        return False

    def start(self) -> int:
        """Bind to 127.0.0.1 and start serving in a lightweight daemon thread."""
        if self._httpd is not None:
            return self.port

        owner_server = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                # Silence default stderr access logs so tokens/paths never leak
                return

            def _send_bytes(
                self,
                status: int,
                body: bytes,
                content_type: str,
                extra_headers: Optional[dict[str, str]] = None,
            ) -> None:
                self.send_response(status)
                if content_type:
                    self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Referrer-Policy", "no-referrer")
                if extra_headers:
                    for hk, hv in extra_headers.items():
                        self.send_header(hk, hv)
                self.send_header("Connection", "close")
                self.end_headers()
                if body:
                    try:
                        self.wfile.write(body)
                    except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
                        return

            def _attach_inline_tts(self, payload: dict[str, Any]) -> None:
                """Pre-synthesize spoken_reply right into JSON to save a full mobile HTTPS roundtrip."""
                inline_hdr = (self.headers.get("X-DeeDee-Inline-TTS", "") or "").strip().lower()
                if inline_hdr not in ("1", "true", "yes"):
                    return
                if payload.get("ignored"):
                    return
                spoken = str(payload.get("spoken_reply") or "").strip()
                if not spoken:
                    return
                try:
                    wav_bytes = owner_server._backend.synthesize_hud_tts_bytes(spoken)
                    if wav_bytes:
                        payload["tts_b64"] = base64.b64encode(wav_bytes).decode("ascii")
                except Exception:
                    return

            def _send_json(self, status: int, payload: dict[str, Any]) -> None:
                encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self._send_bytes(status, encoded, "application/json; charset=utf-8")

            def _require_auth(self) -> bool:
                auth_hdr = self.headers.get("Authorization", "")
                init_hdr = self.headers.get("X-Telegram-Init-Data", "")
                if owner_server.is_request_authorized(auth_hdr, init_hdr):
                    return True
                # Drain small unread POST bodies so Windows TCP does not send RST before client reads 401
                try:
                    clen = int(self.headers.get("Content-Length", "0"))
                    if 0 < clen <= 65536:
                        self.rfile.read(clen)
                except Exception:
                    pass
                self._send_json(401, {"error": "Unauthorized"})
                return False

            def _read_body(self, max_bytes: int) -> Optional[bytes]:
                raw_len = self.headers.get("Content-Length", "0")
                try:
                    length = int(raw_len)
                except ValueError:
                    self._send_json(400, {"error": "Invalid Content-Length"})
                    return None
                if length < 0 or length > max_bytes:
                    self._send_json(413, {"error": "Payload too large"})
                    return None
                if length == 0:
                    return b""
                return self.rfile.read(length)

            def do_GET(self) -> None:  # noqa: N802
                path = urlparse(self.path).path
                if path in ("/", "/index.html"):
                    html = render_deedee_hud_html(owner_server._assistant_name).encode("utf-8")
                    self._send_bytes(200, html, "text/html; charset=utf-8")
                    return

                if path == "/api/status":
                    if not self._require_auth():
                        return
                    try:
                        payload = owner_server._backend.get_hud_status_dict()
                        self._send_json(200, payload)
                    except Exception as exc:
                        owner_server._logger.warning("HUD /api/status error: %s", exc)
                        self._send_json(500, {"error": "Failed to read status"})
                    return

                if path == "/api/screen":
                    if not self._require_auth():
                        return
                    try:
                        qparams = parse_qs(urlparse(self.path).query)
                        fmt = (qparams.get("fmt") or ["png"])[0].strip().lower()
                        frame_fn = getattr(owner_server._backend, "capture_hud_screen_frame", None)
                        if callable(frame_fn):
                            img_bytes, content_type = frame_fn(fmt=fmt)
                        else:
                            img_bytes = owner_server._backend.capture_hud_screen_bytes()
                            content_type = "image/jpeg" if img_bytes.startswith(b"\xff\xd8\xff") else "image/png"
                        etag = f'"{hashlib.blake2b(img_bytes, digest_size=10).hexdigest()}"'
                        if (self.headers.get("If-None-Match", "") or "").strip() == etag:
                            self._send_bytes(304, b"", "", extra_headers={"ETag": etag})
                            return
                        self._send_bytes(200, img_bytes, content_type, extra_headers={"ETag": etag})
                    except ScreenLockedError:
                        self._send_json(423, {"error": "🔒 Screen appears locked or asleep"})
                    except ScreenCaptureError as exc:
                        self._send_json(503, {"error": f"Screen capture error: {exc}"})
                    except Exception as exc:
                        owner_server._logger.warning("HUD /api/screen error: %s", exc)
                        self._send_json(500, {"error": "Unexpected screen capture failure"})
                    return

                self._send_json(404, {"error": "Not found"})

            def do_POST(self) -> None:  # noqa: N802
                path = urlparse(self.path).path
                if path == "/api/command":
                    if not self._require_auth():
                        return
                    body = self._read_body(MAX_COMMAND_BODY_BYTES)
                    if body is None:
                        return
                    try:
                        parsed = json.loads(body.decode("utf-8"))
                    except (UnicodeDecodeError, json.JSONDecodeError):
                        self._send_json(400, {"error": "Invalid JSON body"})
                        return
                    text = parsed.get("text") if isinstance(parsed, dict) else None
                    require_wake = bool(parsed.get("require_wake_word", False)) if isinstance(parsed, dict) else False
                    defer_exec = bool(parsed.get("defer_execution", False)) if isinstance(parsed, dict) else False
                    strict_kw = bool(parsed.get("strict_keywords", False)) if isinstance(parsed, dict) else False
                    multi_prompt = bool(parsed.get("multi_chunk_prompt", False)) if isinstance(parsed, dict) else False
                    if not isinstance(text, str) or not text.strip():
                        self._send_json(400, {"error": "Missing command text"})
                        return
                    try:
                        result = owner_server._backend.handle_hud_command(
                            text.strip(),
                            from_voice=False,
                            require_wake_word=require_wake,
                            defer_execution=defer_exec,
                            strict_keywords=strict_kw,
                            multi_chunk_prompt=multi_prompt,
                        )
                        self._send_json(200, result)
                    except Exception as exc:
                        owner_server._logger.exception("HUD /api/command error: %s", exc)
                        self._send_json(500, {"error": "Failed to execute command"})
                    return

                if path == "/api/warmup":
                    if not self._require_auth():
                        return
                    _ = self._read_body(MAX_COMMAND_BODY_BYTES)
                    warm_fn = getattr(owner_server._backend, "warmup_voice_async", None)
                    if callable(warm_fn):
                        try:
                            warm_fn()
                        except Exception:
                            pass
                    self._send_json(200, {"ok": True})
                    return

                if path == "/api/voice":
                    if not self._require_auth():
                        return
                    body = self._read_body(MAX_VOICE_BYTES)
                    if body is None:
                        return
                    if not body:
                        self._send_json(400, {"error": "Empty audio payload"})
                        return
                    mime_type = self.headers.get("Content-Type", "audio/webm")
                    standby_hdr = (self.headers.get("X-DeeDee-Standby", "") or "").strip().lower()
                    require_wake = standby_hdr in ("1", "true", "yes")
                    defer_hdr = (self.headers.get("X-DeeDee-Defer", "") or "").strip().lower()
                    defer_exec = defer_hdr in ("1", "true", "yes")
                    strict_hdr = (self.headers.get("X-DeeDee-Strict", "") or "").strip().lower()
                    strict_kw = strict_hdr in ("1", "true", "yes")
                    pmode_hdr = (self.headers.get("X-DeeDee-Prompt-Mode", "") or "").strip().lower()
                    multi_prompt = pmode_hdr in ("multi", "1", "true")
                    try:
                        result = owner_server._backend.handle_hud_voice(
                            body,
                            mime_type,
                            require_wake_word=require_wake,
                            defer_execution=defer_exec,
                            strict_keywords=strict_kw,
                            multi_chunk_prompt=multi_prompt,
                        )
                        self._attach_inline_tts(result)
                        self._send_json(200, result)
                    except Exception as exc:
                        owner_server._logger.exception("HUD /api/voice error: %s", exc)
                        self._send_json(500, {"error": "Failed to process voice audio"})
                    return

                if path == "/api/prompt_idle":
                    if not self._require_auth():
                        return
                    # Drain optional empty/small body cleanly
                    _ = self._read_body(MAX_COMMAND_BODY_BYTES)
                    try:
                        result = owner_server._backend.handle_hud_prompt_idle()
                        self._send_json(200, result)
                    except Exception as exc:
                        owner_server._logger.exception("HUD /api/prompt_idle error: %s", exc)
                        self._send_json(500, {"error": "Failed to finalize prompt"})
                    return

                if path == "/api/execute":
                    if not self._require_auth():
                        return
                    body = self._read_body(MAX_COMMAND_BODY_BYTES)
                    if body is None:
                        return
                    try:
                        parsed = json.loads(body.decode("utf-8"))
                    except (UnicodeDecodeError, json.JSONDecodeError):
                        self._send_json(400, {"error": "Invalid JSON body"})
                        return
                    action_id = parsed.get("action_id") if isinstance(parsed, dict) else None
                    if not isinstance(action_id, str) or not action_id.strip():
                        self._send_json(400, {"error": "Missing action_id"})
                        return
                    try:
                        result = owner_server._backend.execute_pending_hud_action(action_id.strip())
                        self._attach_inline_tts(result)
                        self._send_json(200, result)
                    except Exception as exc:
                        owner_server._logger.exception("HUD /api/execute error: %s", exc)
                        self._send_json(500, {"error": "Failed to execute action"})
                    return

                if path == "/api/tts":
                    if not self._require_auth():
                        return
                    body = self._read_body(MAX_TTS_BODY_BYTES)
                    if body is None:
                        return
                    try:
                        parsed = json.loads(body.decode("utf-8"))
                    except (UnicodeDecodeError, json.JSONDecodeError):
                        self._send_json(400, {"error": "Invalid JSON body"})
                        return
                    text = parsed.get("text") if isinstance(parsed, dict) else None
                    if not isinstance(text, str) or not text.strip():
                        self._send_json(400, {"error": "Missing text for speech"})
                        return
                    try:
                        wav_bytes = owner_server._backend.synthesize_hud_tts_bytes(text.strip())
                        self._send_bytes(200, wav_bytes, "audio/wav")
                    except TTSError as exc:
                        owner_server._logger.warning("HUD /api/tts failed: %s", exc)
                        self._send_json(503, {"error": str(exc)})
                    except Exception as exc:
                        owner_server._logger.warning("HUD /api/tts error: %s", exc)
                        self._send_json(500, {"error": "TTS synthesis failed"})
                    return

                self._send_json(404, {"error": "Not found"})

        httpd = ThreadingHTTPServer(("127.0.0.1", self._requested_port), _Handler)
        httpd.daemon_threads = True
        self._httpd = httpd
        self._thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.5}, daemon=True)
        self._thread.start()
        self._logger.info("DeeDee local HUD server listening on http://127.0.0.1:%d", self.port)
        return self.port

    def stop(self) -> None:
        """Shut down the local HTTP server cleanly."""
        httpd = self._httpd
        self._httpd = None
        if httpd is not None:
            try:
                httpd.shutdown()
            except Exception:
                pass
            try:
                httpd.server_close()
            except Exception:
                pass
