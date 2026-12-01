"""Lightweight rotating file logger shared across KABOOM utilities."""

from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Optional

from kaboom.shared.paths import get_default_log_dir


DEFAULT_MAX_BYTES = 256 * 1024  # 256 KB per log file
DEFAULT_BACKUP_COUNT = 3        # Keep at most ~1 MB total per utility


def setup_logger(
    log_dir: Optional[Path] = None,
    filename: str = "kaboom.log",
    logger_name: str = "kaboom",
) -> tuple[logging.Logger, Path]:
    """Configure and return a lightweight rotating file logger and its log path."""
    target_dir = Path(log_dir) if log_dir else get_default_log_dir()
    target_dir.mkdir(parents=True, exist_ok=True)
    log_path = target_dir / filename

    logger = logging.getLogger(logger_name)
    logger.setLevel(logging.INFO)
    logger.propagate = False

    # Clear existing handlers if re-initialized (e.g., in tests)
    for existing in list(logger.handlers):
        existing.close()
        logger.removeHandler(existing)

    handler = RotatingFileHandler(
        filename=str(log_path),
        maxBytes=DEFAULT_MAX_BYTES,
        backupCount=DEFAULT_BACKUP_COUNT,
        encoding="utf-8",
    )
    formatter = logging.Formatter(
        fmt="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    handler.setFormatter(formatter)
    logger.addHandler(handler)

    return logger, log_path


def close_logger(logger: logging.Logger) -> None:
    """Flush and cleanly close all handlers prior to exit or system shutdown."""
    for handler in list(logger.handlers):
        try:
            handler.flush()
            handler.close()
        except Exception:
            pass
        logger.removeHandler(handler)
