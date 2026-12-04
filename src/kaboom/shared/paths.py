"""Shared filesystem locations for KABOOM logs and workspace snapshots."""

from __future__ import annotations

import os
from pathlib import Path


def get_app_data_dir() -> Path:
    """Return KABOOM's user-writable data root (%LOCALAPPDATA%\\KABOOM)."""
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        return Path(local_app_data) / "KABOOM"
    return Path.home() / ".kaboom"


def get_default_log_dir() -> Path:
    """Return the shared logs directory."""
    return get_app_data_dir() / "logs"


def get_default_snapshot_dir() -> Path:
    """Return the shared workspace snapshots directory."""
    return get_app_data_dir() / "snapshots"


def get_default_snapshot_path() -> Path:
    """Return the canonical latest workspace snapshot file path."""
    return get_default_snapshot_dir() / "workspace_snapshot.json"


def get_default_remote_config_path() -> Path:
    """Return the local-only configuration file path for KABOOM - Remote."""
    return get_app_data_dir() / "remote_config.json"
