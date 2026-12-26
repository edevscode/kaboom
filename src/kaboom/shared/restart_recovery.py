"""Post-restart automatic workspace recovery coordination (RunOnce + persistent marker).

Design:
- Right before Windows reboots (AFTER countdown completes uncancelled), KABOOM - Restart
  writes an atomic marker (`pending_restart_restore.json`) and registers a one-shot
  per-user `HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\RunOnce` entry pointing
  to `KABOOM-WakeUp.exe --from-restart --startup-wait 8 --no-pause` (zero admin required).
- When the user logs back in after restart:
  1. Primary path (~8s after login): Windows RunOnce launches `KABOOM-WakeUp --from-restart`,
     atomically claims the pending marker, waits briefly for desktop/Wi-Fi to settle,
     restores the workspace, and writes a one-shot `restart_recovery_result.json`.
  2. Safety-net path: When `KABOOM-Remote` starts up, it either reports the completed
     `restart_recovery_result.json` to Telegram OR, if RunOnce didn't fire and the
     marker is still unclaimed after a verified reboot, automatically runs Wake Up itself.
- If countdown is cancelled or Windows restart fails, `disarm_post_restart_recovery()`
  clears both the marker and the RunOnce registry value cleanly.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime
import json
import logging
import os
from pathlib import Path
import sys
import tempfile
import time
from typing import Any, Callable, Optional
import winreg

from kaboom import winapi
from kaboom.shared.paths import (
    get_default_snapshot_path,
    get_pending_restart_marker_path,
    get_restart_recovery_result_path,
)


RUN_ONCE_KEY_PATH = r"Software\Microsoft\Windows\CurrentVersion\RunOnce"
RUN_ONCE_VALUE_NAME = "KABOOMRestartRecovery"
DEFAULT_RECOVERY_STARTUP_WAIT_SECONDS = 8
MAX_PENDING_AGE_SECONDS = 24 * 3600  # 24 hours safety expiry


@dataclass(frozen=True)
class PendingRestartMarker:
    """Persistent state saved right before Windows restart so next boot auto-recovers."""

    schema_version: int = 1
    created_at: str = ""
    created_epoch: float = 0.0
    boot_tick_ms: int = 0
    snapshot_path: str = ""
    source: str = "restart_cli"
    notify_telegram: bool = False
    startup_wait_seconds: int = DEFAULT_RECOVERY_STARTUP_WAIT_SECONDS

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "PendingRestartMarker":
        return cls(
            schema_version=int(data.get("schema_version", 1)),
            created_at=str(data.get("created_at") or ""),
            created_epoch=float(data.get("created_epoch") or 0.0),
            boot_tick_ms=int(data.get("boot_tick_ms") or 0),
            snapshot_path=str(data.get("snapshot_path") or ""),
            source=str(data.get("source") or "restart_cli"),
            notify_telegram=bool(data.get("notify_telegram", False)),
            startup_wait_seconds=max(
                0, int(data.get("startup_wait_seconds", DEFAULT_RECOVERY_STARTUP_WAIT_SECONDS))
            ),
        )


@dataclass(frozen=True)
class RestartRecoveryResult:
    """One-shot summary written by `KABOOM-WakeUp --from-restart` for Telegram reporting."""

    completed_at: str = ""
    restored_count: int = 0
    skipped_count: int = 0
    failed_count: int = 0
    blocked_by_lock: bool = False
    block_reason: str = ""
    summary_items: list[str] = field(default_factory=list)
    notify_telegram: bool = True

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "RestartRecoveryResult":
        raw_items = data.get("summary_items")
        items = [str(x) for x in raw_items[:12]] if isinstance(raw_items, list) else []
        return cls(
            completed_at=str(data.get("completed_at") or ""),
            restored_count=int(data.get("restored_count") or 0),
            skipped_count=int(data.get("skipped_count") or 0),
            failed_count=int(data.get("failed_count") or 0),
            blocked_by_lock=bool(data.get("blocked_by_lock", False)),
            block_reason=str(data.get("block_reason") or ""),
            summary_items=items,
            notify_telegram=bool(data.get("notify_telegram", True)),
        )


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, ensure_ascii=False)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise


def _default_write_run_once(value_name: str, command: str) -> tuple[bool, str]:
    try:
        with winreg.CreateKeyEx(
            winreg.HKEY_CURRENT_USER,
            RUN_ONCE_KEY_PATH,
            0,
            winreg.KEY_SET_VALUE,
        ) as key:
            winreg.SetValueEx(key, value_name, 0, winreg.REG_SZ, command)
        return True, f"HKCU\\{RUN_ONCE_KEY_PATH}\\{value_name}"
    except OSError as exc:
        return False, str(exc)


def _default_delete_run_once(value_name: str) -> bool:
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            RUN_ONCE_KEY_PATH,
            0,
            winreg.KEY_SET_VALUE,
        ) as key:
            winreg.DeleteValue(key, value_name)
        return True
    except FileNotFoundError:
        return False
    except OSError:
        return False


def resolve_wakeup_recovery_command(
    snapshot_path: Optional[Path] = None,
    startup_wait_seconds: int = DEFAULT_RECOVERY_STARTUP_WAIT_SECONDS,
    executable: Optional[Path] = None,
) -> str:
    """Build the command line that Windows RunOnce executes after reboot."""
    wait_sec = max(0, min(120, int(startup_wait_seconds)))
    extra_args = ["--from-restart", "--startup-wait", str(wait_sec), "--no-pause"]
    if snapshot_path is not None:
        resolved_snap = Path(snapshot_path).resolve()
        if resolved_snap != get_default_snapshot_path().resolve():
            extra_args.extend(["--snapshot", f'"{resolved_snap}"'])
    args_str = " ".join(extra_args)

    if executable is not None:
        return f'"{Path(executable).resolve()}" {args_str}'

    if getattr(sys, "frozen", False):
        sibling = Path(sys.executable).resolve().with_name("KABOOM-WakeUp.exe")
        if sibling.is_file():
            return f'"{sibling}" {args_str}'

    repo_root = Path(__file__).resolve().parents[3]
    built_exe = repo_root / "dist" / "KABOOM-WakeUp.exe"
    if built_exe.is_file():
        return f'"{built_exe.resolve()}" {args_str}'

    # Source-mode fallback (no compiled EXE yet)
    py_exe = Path(sys.executable).resolve()
    return f'"{py_exe}" -m kaboom.wakeup {args_str}'


def has_system_rebooted_since(
    marker: PendingRestartMarker,
    now_epoch: Optional[float] = None,
    current_tick_ms: Optional[int] = None,
) -> bool:
    """Return True if Windows has actually rebooted since `marker` was written."""
    now = time.time() if now_epoch is None else float(now_epoch)
    cur_tick = winapi.get_tick_count64() if current_tick_ms is None else int(current_tick_ms)

    # GetTickCount64() resets to 0 on every Windows reboot.
    if marker.boot_tick_ms > 0 and cur_tick < marker.boot_tick_ms:
        return True

    # Also handles quick reboots followed by a long stay on the Windows lock/PIN screen.
    if marker.created_epoch > 0.0:
        boot_epoch = now - (max(0, cur_tick) / 1000.0)
        if boot_epoch > (marker.created_epoch - 5.0):
            return True

    return False


def is_marker_expired(
    marker: PendingRestartMarker,
    now_epoch: Optional[float] = None,
    max_age_seconds: float = MAX_PENDING_AGE_SECONDS,
) -> bool:
    """Return True if the marker is too old to safely auto-restore."""
    if marker.created_epoch <= 0.0:
        return True
    now = time.time() if now_epoch is None else float(now_epoch)
    return (now - marker.created_epoch) > max(60.0, float(max_age_seconds))


def arm_post_restart_recovery(
    snapshot_path: Optional[Path] = None,
    source: str = "restart_cli",
    notify_telegram: bool = False,
    startup_wait_seconds: int = DEFAULT_RECOVERY_STARTUP_WAIT_SECONDS,
    marker_path: Optional[Path] = None,
    result_path: Optional[Path] = None,
    register_run_once: bool = True,
    wakeup_executable: Optional[Path] = None,
    reg_write_fn: Optional[Callable[[str, str], tuple[bool, str]]] = None,
    clock_fn: Optional[Callable[[], float]] = None,
    tick_fn: Optional[Callable[[], int]] = None,
    logger: Optional[logging.Logger] = None,
) -> tuple[Path, bool, str]:
    """Arm automatic post-restart Wake Up recovery right before initiating reboot.

    Returns `(marker_path, run_once_registered, detail)`.
    """
    resolved_snap = Path(snapshot_path).resolve() if snapshot_path else get_default_snapshot_path().resolve()
    m_path = Path(marker_path) if marker_path else get_pending_restart_marker_path()
    r_path = Path(result_path) if result_path else get_restart_recovery_result_path()

    # Clear any old recovery result before writing a fresh pending marker
    try:
        if r_path.exists():
            r_path.unlink()
    except OSError:
        pass

    now_ep = float(clock_fn() if clock_fn is not None else time.time())
    cur_tick = int(tick_fn() if tick_fn is not None else winapi.get_tick_count64())
    marker = PendingRestartMarker(
        schema_version=1,
        created_at=datetime.now().astimezone().isoformat(timespec="seconds"),
        created_epoch=now_ep,
        boot_tick_ms=max(0, cur_tick),
        snapshot_path=str(resolved_snap),
        source=source,
        notify_telegram=bool(notify_telegram),
        startup_wait_seconds=max(0, int(startup_wait_seconds)),
    )
    _atomic_write_json(m_path, marker.to_dict())

    if not register_run_once:
        if logger:
            logger.info("Armed post-restart recovery marker only: %s", m_path)
        return m_path, False, "marker armed (RunOnce disabled)"

    cmd = resolve_wakeup_recovery_command(
        snapshot_path=resolved_snap,
        startup_wait_seconds=startup_wait_seconds,
        executable=wakeup_executable,
    )
    writer = reg_write_fn or _default_write_run_once
    ok, detail = writer(RUN_ONCE_VALUE_NAME, cmd)
    if logger:
        if ok:
            logger.info("Armed post-restart auto-recovery (RunOnce=%s -> %s).", detail, cmd)
        else:
            logger.warning(
                "Saved recovery marker (%s) but RunOnce registration failed (%s); KABOOM-Remote fallback remains active.",
                m_path,
                detail,
            )
    return m_path, ok, detail


def disarm_post_restart_recovery(
    marker_path: Optional[Path] = None,
    reg_delete_fn: Optional[Callable[[str], bool]] = None,
    logger: Optional[logging.Logger] = None,
) -> bool:
    """Remove pending restart recovery marker and RunOnce entry cleanly."""
    m_path = Path(marker_path) if marker_path else get_pending_restart_marker_path()
    removed_any = False
    try:
        if m_path.exists():
            m_path.unlink()
            removed_any = True
    except OSError:
        pass

    deleter = reg_delete_fn or _default_delete_run_once
    if deleter(RUN_ONCE_VALUE_NAME):
        removed_any = True

    if removed_any and logger:
        logger.info("Disarmed post-restart auto-recovery.")
    return removed_any


def peek_pending_restart_recovery(
    marker_path: Optional[Path] = None,
) -> Optional[PendingRestartMarker]:
    """Read `pending_restart_restore.json` without consuming it."""
    m_path = Path(marker_path) if marker_path else get_pending_restart_marker_path()
    if not m_path.is_file():
        return None
    try:
        raw = json.loads(m_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return None
        return PendingRestartMarker.from_dict(raw)
    except Exception:
        return None


def claim_pending_restart_recovery(
    marker_path: Optional[Path] = None,
    require_reboot: bool = True,
    max_age_seconds: float = MAX_PENDING_AGE_SECONDS,
    clock_fn: Optional[Callable[[], float]] = None,
    tick_fn: Optional[Callable[[], int]] = None,
    logger: Optional[logging.Logger] = None,
) -> Optional[PendingRestartMarker]:
    """Atomically claim and consume a valid pending post-restart marker (single-winner).

    Returns the claimed `PendingRestartMarker` if eligible, otherwise `None`.
    """
    m_path = Path(marker_path) if marker_path else get_pending_restart_marker_path()
    if not m_path.is_file():
        return None

    marker = peek_pending_restart_recovery(marker_path=m_path)
    if marker is None:
        # Clean up corrupted marker
        try:
            m_path.unlink()
        except OSError:
            pass
        return None

    now_ep = float(clock_fn() if clock_fn is not None else time.time())
    if is_marker_expired(marker, now_epoch=now_ep, max_age_seconds=max_age_seconds):
        if logger:
            logger.info("Discarding expired post-restart recovery marker (created=%s).", marker.created_at)
        try:
            m_path.unlink()
        except OSError:
            pass
        return None

    cur_tick = int(tick_fn() if tick_fn is not None else winapi.get_tick_count64())
    if require_reboot and not has_system_rebooted_since(
        marker,
        now_epoch=now_ep,
        current_tick_ms=cur_tick,
    ):
        if logger:
            logger.info("Pending restart marker found, but system has not rebooted yet; leaving untouched.")
        return None

    # Atomic rename guarantees at most one process (RunOnce vs KABOOM-Remote) claims recovery
    claim_path = m_path.with_name(f".{m_path.name}.claim.{os.getpid()}.{time.time_ns()}")
    try:
        os.replace(m_path, claim_path)
    except FileNotFoundError:
        return None
    except OSError:
        return None

    try:
        raw = json.loads(claim_path.read_text(encoding="utf-8"))
        claimed = PendingRestartMarker.from_dict(raw) if isinstance(raw, dict) else marker
    except Exception:
        claimed = marker
    finally:
        try:
            claim_path.unlink()
        except OSError:
            pass

    if logger:
        logger.info("Claimed post-restart recovery marker (source=%s, created=%s).", claimed.source, claimed.created_at)
    return claimed


def save_recovery_result(
    result: RestartRecoveryResult,
    result_path: Optional[Path] = None,
) -> Path:
    """Persist one-shot recovery summary so KABOOM-Remote can notify Telegram."""
    r_path = Path(result_path) if result_path else get_restart_recovery_result_path()
    _atomic_write_json(r_path, result.to_dict())
    return r_path


def consume_recovery_result(
    result_path: Optional[Path] = None,
) -> Optional[RestartRecoveryResult]:
    """Atomically claim and consume `restart_recovery_result.json` once."""
    r_path = Path(result_path) if result_path else get_restart_recovery_result_path()
    if not r_path.is_file():
        return None
    claim_path = r_path.with_name(f".{r_path.name}.claim.{os.getpid()}.{time.time_ns()}")
    try:
        os.replace(r_path, claim_path)
    except OSError:
        return None
    try:
        raw = json.loads(claim_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return None
        return RestartRecoveryResult.from_dict(raw)
    except Exception:
        return None
    finally:
        try:
            claim_path.unlink()
        except OSError:
            pass
