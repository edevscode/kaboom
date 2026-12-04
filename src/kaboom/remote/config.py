"""Secure local-only configuration management for KABOOM - Remote (Telegram Bot).

Stores bot token and authorized user/chat IDs ONLY under %LOCALAPPDATA%\\KABOOM\\remote_config.json
using atomic writes. Never logs or exposes raw bot tokens.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
import re
from typing import Optional
import uuid

from kaboom.shared.paths import get_default_remote_config_path


REMOTE_CONFIG_SCHEMA_VERSION = 1
_BOT_TOKEN_RE = re.compile(r"^\d{5,16}:[A-Za-z0-9_-]{20,128}$")


class RemoteConfigError(Exception):
    """Raised when remote_config.json is malformed or fails validation."""


@dataclass
class RemoteConfig:
    """Validated Telegram remote control configuration (single authorized owner)."""

    bot_token: str
    authorized_user_id: int
    authorized_chat_id: int
    bot_username: str = ""
    notify_on_startup: bool = True
    rest_well_countdown: int = 5
    poll_timeout: int = 25
    schema_version: int = REMOTE_CONFIG_SCHEMA_VERSION

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


def is_valid_bot_token_format(token: str) -> bool:
    """Return True if token matches Telegram BotFather format (<bot_id>:<secret>)."""
    if not isinstance(token, str):
        return False
    return bool(_BOT_TOKEN_RE.match(token.strip()))


def redact_token(text: str, token: str) -> str:
    """Ensure a bot token never appears in logs, exceptions, or console messages."""
    if not text:
        return text
    out = text
    if token:
        out = out.replace(token, "<BOT_TOKEN_REDACTED>")
    # Defensive regex scrub for any Telegram bot URL path segment `/bot<id>:<secret>`
    out = re.sub(r"bot\d{5,16}:[A-Za-z0-9_-]{10,}", "bot<REDACTED>", out)
    return out


def validate_remote_config_dict(data: object) -> RemoteConfig:
    """Validate parsed JSON into a strongly typed RemoteConfig."""
    if not isinstance(data, dict):
        raise RemoteConfigError("Remote config root must be a JSON object.")

    version = data.get("schema_version", REMOTE_CONFIG_SCHEMA_VERSION)
    if not isinstance(version, int) or isinstance(version, bool) or version != REMOTE_CONFIG_SCHEMA_VERSION:
        raise RemoteConfigError(f"Unsupported remote config schema_version: {version!r}.")

    raw_token = data.get("bot_token")
    if not isinstance(raw_token, str) or not is_valid_bot_token_format(raw_token):
        raise RemoteConfigError("Missing or invalid Telegram 'bot_token'.")
    token = raw_token.strip()

    uid = data.get("authorized_user_id")
    if not isinstance(uid, int) or isinstance(uid, bool) or uid <= 0:
        raise RemoteConfigError("Field 'authorized_user_id' must be a positive integer.")

    cid = data.get("authorized_chat_id")
    if not isinstance(cid, int) or isinstance(cid, bool) or cid <= 0:
        raise RemoteConfigError("Field 'authorized_chat_id' must be a positive integer (private chat).")

    raw_username = data.get("bot_username", "")
    bot_username = raw_username.strip().lstrip("@") if isinstance(raw_username, str) else ""

    notify = bool(data.get("notify_on_startup", True))

    raw_cd = data.get("rest_well_countdown", 5)
    countdown = raw_cd if isinstance(raw_cd, int) and not isinstance(raw_cd, bool) and 0 <= raw_cd <= 60 else 5

    raw_poll = data.get("poll_timeout", 25)
    poll_timeout = raw_poll if isinstance(raw_poll, int) and not isinstance(raw_poll, bool) and 5 <= raw_poll <= 50 else 25

    return RemoteConfig(
        bot_token=token,
        authorized_user_id=uid,
        authorized_chat_id=cid,
        bot_username=bot_username,
        notify_on_startup=notify,
        rest_well_countdown=countdown,
        poll_timeout=poll_timeout,
        schema_version=version,
    )


def save_remote_config_atomic(
    config: RemoteConfig,
    config_path: Optional[Path] = None,
) -> Path:
    """Validate and atomically write remote_config.json (temp + fsync + os.replace)."""
    target = Path(config_path) if config_path else get_default_remote_config_path()
    target.parent.mkdir(parents=True, exist_ok=True)

    payload = config.to_dict()
    validate_remote_config_dict(payload)
    encoded = json.dumps(payload, indent=2, ensure_ascii=False).encode("utf-8")

    tmp_path = target.parent / f".{target.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
    try:
        with open(tmp_path, "wb") as f:
            f.write(encoded)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, target)
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise
    return target


def load_remote_config(config_path: Optional[Path] = None) -> tuple[RemoteConfig, Path]:
    """Load and validate remote_config.json."""
    target = Path(config_path) if config_path else get_default_remote_config_path()
    if not target.is_file():
        raise FileNotFoundError(f"KABOOM Remote config not found at: {target}")
    try:
        raw = target.read_text(encoding="utf-8-sig")
        parsed = json.loads(raw)
    except (OSError, json.JSONDecodeError) as exc:
        raise RemoteConfigError(f"Could not read/parse remote config ({exc}).") from exc
    return validate_remote_config_dict(parsed), target
