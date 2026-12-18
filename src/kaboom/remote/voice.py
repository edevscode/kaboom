"""Pluggable Speech-to-Text (STT) module for KABOOM - Remote voice commands.

Uses pure Python stdlib HTTPS multipart upload (zero extra dependencies, zero idle RAM
overhead) with Groq Whisper (`whisper-large-v3-turbo`) for fast, accurate English +
Taglish voice note transcription. Designed around a clean `VoiceTranscriber` protocol so
additional STT engines (e.g., Gemini or local whisper.cpp) can be plugged in cleanly.
"""

from __future__ import annotations

import http.client
import json
import secrets
import ssl
import time
from typing import Any, Callable, Optional, Protocol
from urllib.parse import urlparse

from kaboom.remote.config import DEFAULT_VOICE_MODEL, redact_token


GROQ_API_BASE = "https://api.groq.com/openai/v1"
MAX_VOICE_BYTES = 5 * 1024 * 1024  # 5 MB safety cap
MAX_VOICE_DURATION_SECONDS = 120   # 2 min safety cap


class VoiceTranscriptionError(Exception):
    """Raised when voice audio cannot be transcribed (API keys always redacted)."""

    def __init__(self, message: str, status_code: Optional[int] = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class VoiceTranscriber(Protocol):
    """Protocol for pluggable voice-to-text backends."""

    def transcribe(
        self,
        audio_bytes: bytes,
        filename: str = "voice.ogg",
        mime_type: str = "audio/ogg",
        prompt_hint: str = "",
    ) -> str:
        """Return transcribed text from raw audio bytes."""
        ...


_MIME_TO_EXT: dict[str, str] = {
    "audio/ogg": ".ogg",
    "audio/opus": ".ogg",
    "audio/webm": ".webm",
    "video/webm": ".webm",
    "audio/mp4": ".m4a",
    "audio/x-m4a": ".m4a",
    "audio/m4a": ".m4a",
    "audio/mpeg": ".mp3",
    "audio/mp3": ".mp3",
    "audio/wav": ".wav",
    "audio/x-wav": ".wav",
}


def filename_for_mime_type(mime_type: str, fallback: str = "voice.ogg") -> str:
    """Return a Groq Whisper-compatible filename matching a browser/Telegram MIME type."""
    base_mime = (mime_type or "").split(";", 1)[0].strip().lower()
    ext = _MIME_TO_EXT.get(base_mime)
    if ext:
        return f"voice{ext}"
    return normalize_audio_filename(fallback)


def normalize_audio_filename(filename: str) -> str:
    """Normalize Telegram `.oga` filenames to `.ogg` for OpenAI/Groq Whisper compatibility."""
    clean = (filename or "voice.ogg").strip().replace("\\", "/").rsplit("/", 1)[-1]
    if not clean:
        return "voice.ogg"
    low = clean.lower()
    if low.endswith(".oga"):
        return clean[:-4] + ".ogg"
    if "." not in clean:
        return clean + ".ogg"
    return clean


def build_multipart_form_data(
    fields: dict[str, str],
    file_field_name: str,
    filename: str,
    file_bytes: bytes,
    content_type: str = "audio/ogg",
    boundary: Optional[str] = None,
) -> tuple[bytes, str]:
    """Encode an RFC-7578 `multipart/form-data` payload using pure stdlib."""
    bnd = boundary or f"----KaboomVoice{secrets.token_hex(12)}"
    safe_filename = normalize_audio_filename(filename).replace('"', "").replace("\r", "").replace("\n", "")
    safe_mime = (content_type or "audio/ogg").replace("\r", "").replace("\n", "")

    chunks: list[bytes] = []
    for key, val in fields.items():
        chunks.append(f"--{bnd}\r\n".encode("ascii"))
        chunks.append(f'Content-Disposition: form-data; name="{key}"\r\n\r\n'.encode("utf-8"))
        chunks.append(f"{val}\r\n".encode("utf-8"))

    chunks.append(f"--{bnd}\r\n".encode("ascii"))
    chunks.append(
        (
            f'Content-Disposition: form-data; name="{file_field_name}"; '
            f'filename="{safe_filename}"\r\n'
            f"Content-Type: {safe_mime}\r\n\r\n"
        ).encode("utf-8")
    )
    chunks.append(file_bytes)
    chunks.append(f"\r\n--{bnd}--\r\n".encode("ascii"))

    return b"".join(chunks), f"multipart/form-data; boundary={bnd}"


class GroqWhisperTranscriber:
    """Zero-dependency Groq Whisper HTTPS client (`whisper-large-v3-turbo`)."""

    def __init__(
        self,
        api_key: str,
        model: str = DEFAULT_VOICE_MODEL,
        api_base: str = GROQ_API_BASE,
        ssl_context: Optional[ssl.SSLContext] = None,
        timeout: float = 20.0,
        connection_factory: Optional[Callable[[str, int, float, ssl.SSLContext], http.client.HTTPConnection]] = None,
    ) -> None:
        self._api_key = api_key.strip()
        self._model = (model or DEFAULT_VOICE_MODEL).strip()
        parsed = urlparse(api_base.rstrip("/"))
        self._scheme = (parsed.scheme or "https").lower()
        self._host = parsed.hostname or "api.groq.com"
        self._port = parsed.port or (443 if self._scheme == "https" else 80)
        self._base_path = parsed.path.rstrip("/")
        self._ssl_ctx = ssl_context or ssl.create_default_context()
        self._timeout = max(5.0, float(timeout))
        self._factory = connection_factory

    def _open_connection(self) -> http.client.HTTPConnection:
        if self._factory is not None:
            return self._factory(self._host, self._port, self._timeout, self._ssl_ctx)
        if self._scheme == "http":
            return http.client.HTTPConnection(self._host, self._port, timeout=self._timeout)
        return http.client.HTTPSConnection(
            self._host,
            self._port,
            timeout=self._timeout,
            context=self._ssl_ctx,
        )

    def _scrub(self, message: str) -> str:
        return redact_token(message, extra_secrets=(self._api_key,))

    def verify_api_key(self) -> tuple[bool, str]:
        """Verify that the Groq API key authenticates cleanly via GET /models."""
        if not self._api_key:
            return False, "Missing Groq API key."
        path = f"{self._base_path}/models"
        conn: Optional[http.client.HTTPConnection] = None
        try:
            conn = self._open_connection()
            conn.request(
                "GET",
                path,
                headers={
                    "Authorization": f"Bearer {self._api_key}",
                    "User-Agent": "KABOOM-Remote/1.4",
                },
            )
            resp = conn.getresponse()
            raw = resp.read().decode("utf-8", errors="replace")
            if resp.status == 200:
                return True, f"Connected to Groq API (model: {self._model})."
            detail = resp.reason
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict) and isinstance(parsed.get("error"), dict):
                    detail = str(parsed["error"].get("message") or detail)
            except Exception:
                pass
            return False, self._scrub(f"Groq API HTTP {resp.status}: {detail}")
        except (http.client.HTTPException, OSError, TimeoutError, ssl.SSLError) as exc:
            return False, self._scrub(f"Groq network error: {exc}")
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    def transcribe(
        self,
        audio_bytes: bytes,
        filename: str = "voice.ogg",
        mime_type: str = "audio/ogg",
        prompt_hint: str = "",
    ) -> str:
        """Transcribe audio bytes via Groq Whisper API with fast retry on transient drops."""
        if not self._api_key:
            raise VoiceTranscriptionError("Groq API key is not configured.")
        if not audio_bytes:
            raise VoiceTranscriptionError("Voice message is empty.")
        if len(audio_bytes) > MAX_VOICE_BYTES:
            raise VoiceTranscriptionError("Voice message exceeds maximum supported size (5 MB).")

        fields: dict[str, str] = {
            "model": self._model,
            "response_format": "json",
            "temperature": "0",
        }
        if prompt_hint:
            # Guides Whisper on custom wake name ("DeeDee") and KABOOM terms in English/Taglish
            fields["prompt"] = prompt_hint[:240]

        body, content_type = build_multipart_form_data(
            fields=fields,
            file_field_name="file",
            filename=filename,
            file_bytes=audio_bytes,
            content_type=mime_type or "audio/ogg",
        )
        path = f"{self._base_path}/audio/transcriptions"
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": content_type,
            "Content-Length": str(len(body)),
            "User-Agent": "KABOOM-Remote/1.4",
        }

        last_err: Optional[Exception] = None
        for attempt in range(2):
            conn: Optional[http.client.HTTPConnection] = None
            try:
                conn = self._open_connection()
                conn.request("POST", path, body=body, headers=headers)
                resp = conn.getresponse()
                raw = resp.read().decode("utf-8", errors="replace")
                status = int(resp.status)
                reason = str(resp.reason or "")

                if status >= 500 and attempt == 0:
                    time.sleep(0.5)
                    continue

                if status >= 400:
                    detail = reason
                    try:
                        parsed_err = json.loads(raw)
                        if isinstance(parsed_err, dict) and isinstance(parsed_err.get("error"), dict):
                            detail = str(parsed_err["error"].get("message") or detail)
                    except Exception:
                        pass
                    raise VoiceTranscriptionError(
                        self._scrub(f"Groq transcription HTTP {status}: {detail}"),
                        status_code=status,
                    )

                try:
                    parsed = json.loads(raw)
                except json.JSONDecodeError as exc:
                    raise VoiceTranscriptionError(f"Groq returned invalid JSON ({exc}).") from None

                text = parsed.get("text") if isinstance(parsed, dict) else None
                if not isinstance(text, str):
                    raise VoiceTranscriptionError("Groq transcription response missing 'text'.")
                return text.strip()
            except VoiceTranscriptionError:
                raise
            except (http.client.HTTPException, OSError, TimeoutError, ssl.SSLError) as exc:
                last_err = exc
                if attempt == 0:
                    time.sleep(0.5)
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass

        raise VoiceTranscriptionError(self._scrub(f"Groq transcription network error: {last_err}"))
