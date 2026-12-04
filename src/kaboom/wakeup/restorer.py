"""Workspace restoration engine for KABOOM - Wake Up."""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
import logging
import os
from pathlib import Path
import subprocess
import time
from typing import Callable, Optional
import uuid

import psutil

from kaboom import winapi
from kaboom.shared.browser import (
    ALL_SUPPORTED_BROWSERS,
    CHROMIUM_BACKGROUND_FLAGS,
    BackgroundBrowserProcess,
    build_browser_hybrid_launch_commands,
    build_browser_launch_command,
    check_firefox_auto_restore_enabled,
    extract_safe_diagnostic_flags,
    extract_user_data_dir,
    get_browser_family,
    redact_browser_command_for_log,
)
from kaboom.shared.snapshot import (
    UNRESTORABLE_EXES,
    AppSnapshotEntry,
    WorkspaceSnapshot,
    _contains_sensitive_text,
)


DEFAULT_LOCK_STALE_SECONDS = 60.0
DEFAULT_CORRUPT_LOCK_GRACE_SECONDS = 2.0
DEFAULT_REPEAT_COOLDOWN_SECONDS = 10.0


@dataclass
class RunningState:
    """Snapshot of currently active user-session applications for duplicate detection."""

    visible_window_names: set[str] = field(default_factory=set)
    visible_window_exes: set[str] = field(default_factory=set)
    running_names: set[str] = field(default_factory=set)
    running_exes: set[str] = field(default_factory=set)
    background_only_browsers: set[str] = field(default_factory=set)
    visible_browser_user_data_dirs: dict[str, set[Optional[str]]] = field(default_factory=dict)
    inaccessible_visible_browsers: set[str] = field(default_factory=set)
    background_browser_details: dict[str, list[BackgroundBrowserProcess]] = field(default_factory=dict)


@dataclass
class RestoreItemResult:
    """Outcome for a single application restoration attempt."""

    name: str
    exe_path: str
    status: str  # "restored" | "skipped" | "failed" | "planned"
    detail: str
    command: list[str] = field(default_factory=list)
    working_dir: Optional[str] = None
    is_browser: bool = False
    note: Optional[str] = None


@dataclass
class RestoreReport:
    """Aggregated summary of a KABOOM Wake Up restoration run."""

    snapshot_path: Path
    snapshot_created_at: str
    items: list[RestoreItemResult] = field(default_factory=list)
    snapshot_id: str = ""
    blocked_by_lock: bool = False
    block_reason: str = ""

    @property
    def restored(self) -> list[RestoreItemResult]:
        return [i for i in self.items if i.status in ("restored", "planned")]

    @property
    def skipped(self) -> list[RestoreItemResult]:
        return [i for i in self.items if i.status == "skipped"]

    @property
    def failed(self) -> list[RestoreItemResult]:
        return [i for i in self.items if i.status == "failed"]


@dataclass
class WakeUpLockHandle:
    """Owned concurrency guard combining a Windows Named Mutex and a token-verified lock file."""

    lock_path: Optional[Path]
    token: str
    mutex_handle: Optional[int] = None


def _get_lock_path(snapshot_path: Path) -> Path:
    return snapshot_path.parent / ".wake_up.lock"


def _get_recent_marker_path(snapshot_path: Path) -> Path:
    return snapshot_path.parent / ".wake_up.last.json"


def _get_wakeup_mutex_name(snapshot_path: Path) -> str:
    dir_norm = os.path.normcase(os.path.abspath(str(snapshot_path.parent)))
    digest = hashlib.sha256(dir_norm.encode("utf-8")).hexdigest()[:32]
    return f"Local\\KABOOM_WakeUp_{digest}"


def _is_real_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _check_lock_holder(lock_pid: int, lock_create_time: Optional[float]) -> str:
    """Classify lock holder state as 'alive_verified', 'alive_unverified', or 'dead'."""
    if lock_pid <= 0:
        return "dead"
    try:
        proc = psutil.Process(lock_pid)
    except psutil.NoSuchProcess:
        return "dead"
    except (psutil.AccessDenied, psutil.Error, OSError):
        return "alive_unverified" if psutil.pid_exists(lock_pid) else "dead"

    try:
        if proc.status() == psutil.STATUS_ZOMBIE:
            return "dead"
    except psutil.NoSuchProcess:
        return "dead"
    except (psutil.AccessDenied, psutil.Error, OSError):
        return "alive_unverified" if psutil.pid_exists(lock_pid) else "dead"

    if lock_create_time is None:
        return "alive_unverified"

    try:
        actual_ct = proc.create_time()
        if abs(actual_ct - lock_create_time) > 0.5:
            return "dead"
        return "alive_verified"
    except psutil.NoSuchProcess:
        return "dead"
    except (psutil.AccessDenied, psutil.Error, OSError):
        return "alive_unverified" if psutil.pid_exists(lock_pid) else "dead"


def _is_lock_holder_alive(lock_pid: int, lock_create_time: Optional[float]) -> bool:
    """Return True if the lock's owning PID is still alive (verified or conservatively unverified)."""
    return _check_lock_holder(lock_pid, lock_create_time) != "dead"


def _describe_active_lock(lock_path: Path, now_ts: float) -> str:
    """Best-effort read-only description of an active lock for user/log diagnostics."""
    try:
        data = json.loads(lock_path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            lock_pid = data.get("pid")
            acquired_at = data.get("acquired_at")
            if isinstance(lock_pid, int) and not isinstance(lock_pid, bool):
                age_str = ""
                if _is_real_number(acquired_at):
                    age_str = f", age={max(0.0, now_ts - float(acquired_at)):.1f}s"
                return f"active Wake Up instance already running (PID {lock_pid}{age_str})"
    except (OSError, ValueError, json.JSONDecodeError):
        pass
    return "active Wake Up instance already running"


def _assess_existing_lock(
    lock_path: Path,
    stale_timeout: float,
    now_ts: float,
) -> tuple[bool, str]:
    """Return (is_stale, reason) for an existing .wake_up.lock file.

    Checks PID liveness and creation time BEFORE timeout so a live active restoration
    exceeding stale_timeout never loses its lock. Only falls back to stale_timeout when
    lock ownership cannot be cryptographically/process-verified (e.g., missing create_time
    or AccessDenied).
    """
    try:
        stat_mtime = lock_path.stat().st_mtime
        file_age = max(0.0, now_ts - stat_mtime)
    except OSError:
        return True, "lock file disappeared"

    try:
        raw = lock_path.read_text(encoding="utf-8")
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("lock payload is not an object")
    except (OSError, ValueError, json.JSONDecodeError):
        if file_age >= DEFAULT_CORRUPT_LOCK_GRACE_SECONDS:
            return True, f"corrupt/unreadable lock file (age={file_age:.1f}s)"
        return False, "another Wake Up process is initializing lock"

    lock_pid = data.get("pid")
    acquired_at = data.get("acquired_at")
    lock_ct = data.get("create_time")

    age = max(0.0, now_ts - float(acquired_at)) if _is_real_number(acquired_at) else file_age

    if isinstance(lock_pid, int) and not isinstance(lock_pid, bool):
        ct_val = float(lock_ct) if _is_real_number(lock_ct) else None
        holder_state = _check_lock_holder(lock_pid, ct_val)
        if holder_state == "dead":
            return True, f"lock owner PID {lock_pid} is no longer running"
        if holder_state == "alive_verified":
            return False, f"active Wake Up instance already running (PID {lock_pid}, age={age:.1f}s)"
        # holder_state == "alive_unverified" (create_time unavailable or AccessDenied)
        if age >= stale_timeout:
            return True, f"stale lock exceeded timeout ({age:.1f}s >= {stale_timeout:.1f}s, pid={lock_pid})"
        return False, f"active Wake Up instance already running (PID {lock_pid}, age={age:.1f}s)"

    if age >= stale_timeout or file_age >= DEFAULT_CORRUPT_LOCK_GRACE_SECONDS:
        return True, f"lock missing valid PID metadata (age={file_age:.1f}s)"
    return False, "another Wake Up process holds lock"


def _acquire_wakeup_lock(
    snapshot_path: Path,
    snapshot_id: str,
    logger: logging.Logger,
    stale_timeout: float = DEFAULT_LOCK_STALE_SECONDS,
) -> tuple[Optional[WakeUpLockHandle], Optional[str]]:
    """Atomically acquire a Windows Named Mutex + token-verified .wake_up.lock.

    The kernel-managed Named Mutex serializes acquisition and stale-lock recovery across
    processes and threads, eliminating stale-lock unlink TOCTOU races and releasing
    automatically if the holder crashes.

    Returns (WakeUpLockHandle, None) on success or (None, block_reason) if another active
    Wake Up instance holds the lock.
    """
    lock_path = _get_lock_path(snapshot_path)
    mutex_name = _get_wakeup_mutex_name(snapshot_path)
    mutex_handle, mutex_status = winapi.acquire_named_mutex(mutex_name)

    if mutex_status == "busy":
        return None, _describe_active_lock(lock_path, now_ts=time.time())

    if mutex_status == "error":
        logger.warning(
            "Could not create Windows Named Mutex '%s'; falling back to file-based lock.",
            mutex_name,
        )

    token = uuid.uuid4().hex
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        if mutex_handle is not None:
            logger.warning(
                "Could not prepare lock directory %s (%s); continuing under Named Mutex protection.",
                lock_path.parent,
                exc,
            )
            return WakeUpLockHandle(lock_path=None, token=token, mutex_handle=mutex_handle), None
        logger.warning("Could not create Wake Up lock dir %s (%s); continuing without lock.", lock_path.parent, exc)
        return None, None

    my_pid = os.getpid()
    try:
        my_create_time: Optional[float] = psutil.Process(my_pid).create_time()
    except (psutil.Error, OSError):
        my_create_time = None

    for attempt in range(2):
        now_ts = time.time()
        payload = json.dumps(
            {
                "pid": my_pid,
                "create_time": my_create_time,
                "lock_token": token,
                "acquired_at": now_ts,
                "snapshot_id": snapshot_id,
            }
        ).encode("utf-8")

        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            write_ok = False
            try:
                os.write(fd, payload)
                os.fsync(fd)
                write_ok = True
            finally:
                os.close(fd)
                if not write_ok:
                    try:
                        lock_path.unlink()
                    except OSError:
                        pass
            return WakeUpLockHandle(lock_path=lock_path, token=token, mutex_handle=mutex_handle), None
        except FileExistsError:
            is_stale, reason = _assess_existing_lock(lock_path, stale_timeout=stale_timeout, now_ts=now_ts)
            if is_stale and attempt == 0:
                logger.warning("Recovering stale Wake Up lock at %s (%s).", lock_path, reason)
                try:
                    lock_path.unlink()
                except FileNotFoundError:
                    pass
                except OSError as exc:
                    winapi.release_named_mutex(mutex_handle)
                    return None, f"could not clear stale lock ({exc})"
                continue
            winapi.release_named_mutex(mutex_handle)
            return None, reason
        except OSError as exc:
            if mutex_handle is not None:
                logger.warning(
                    "Could not create Wake Up lock file at %s (%s); continuing under Named Mutex protection.",
                    lock_path,
                    exc,
                )
                return WakeUpLockHandle(lock_path=None, token=token, mutex_handle=mutex_handle), None
            # Fail safe if neither mutex nor file lock can be created (e.g., read-only snapshot dir)
            logger.warning("Could not create Wake Up lock at %s (%s); continuing without lock.", lock_path, exc)
            return None, None

    winapi.release_named_mutex(mutex_handle)
    return None, "could not acquire Wake Up lock due to concurrent contention"


def _release_wakeup_lock(lock_handle: Optional[WakeUpLockHandle], logger: logging.Logger) -> None:
    if lock_handle is None:
        return
    try:
        lock_path = lock_handle.lock_path
        # Only remove the lock file if it parses cleanly and matches our unique lock_token + PID
        if lock_path is not None and lock_path.is_file():
            try:
                data = json.loads(lock_path.read_text(encoding="utf-8"))
            except (OSError, ValueError, json.JSONDecodeError):
                return
            if (
                isinstance(data, dict)
                and data.get("lock_token") == lock_handle.token
                and data.get("pid") == os.getpid()
            ):
                try:
                    lock_path.unlink()
                except FileNotFoundError:
                    pass
                except OSError as exc:
                    logger.warning("Could not remove Wake Up lock %s: %s", lock_path, exc)
    finally:
        winapi.release_named_mutex(lock_handle.mutex_handle)


def _check_recent_restore_cooldown(
    snapshot_path: Path,
    snapshot_id: str,
    cooldown_seconds: float,
) -> Optional[str]:
    """Return a skip reason if the exact same snapshot_id was restored within cooldown_seconds."""
    if not snapshot_id or cooldown_seconds <= 0:
        return None
    marker_path = _get_recent_marker_path(snapshot_path)
    if not marker_path.is_file():
        return None
    try:
        data = json.loads(marker_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return None
        if data.get("snapshot_id") != snapshot_id:
            return None

        elapsed: Optional[float] = None
        recorded_uptime = data.get("uptime_ms")
        if isinstance(recorded_uptime, int) and not isinstance(recorded_uptime, bool):
            current_uptime = winapi.get_tick_count64()
            if current_uptime is not None:
                if current_uptime < recorded_uptime:
                    # System rebooted since marker was written — allow restoration
                    return None
                elapsed = (current_uptime - recorded_uptime) / 1000.0

        if elapsed is None:
            completed_at = data.get("completed_at")
            if not _is_real_number(completed_at):
                return None
            elapsed = time.time() - float(completed_at)

        if 0.0 <= elapsed < cooldown_seconds:
            return (
                f"snapshot {snapshot_id} was already restored {elapsed:.1f}s ago "
                f"(cooldown {cooldown_seconds:.0f}s to prevent duplicate launches)"
            )
    except (OSError, ValueError, json.JSONDecodeError):
        return None
    return None


def _write_recent_restore_marker(
    snapshot_path: Path,
    snapshot_id: str,
    restored_count: int,
    logger: logging.Logger,
) -> None:
    """Atomically record a completed restore attempt AFTER launches have been attempted."""
    if not snapshot_id:
        return
    marker_path = _get_recent_marker_path(snapshot_path)
    tmp_path = marker_path.parent / f".{marker_path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
    payload_dict: dict[str, object] = {
        "snapshot_id": snapshot_id,
        "completed_at": time.time(),
        "pid": os.getpid(),
        "restored_count": restored_count,
    }
    uptime_ms = winapi.get_tick_count64()
    if uptime_ms is not None:
        payload_dict["uptime_ms"] = uptime_ms
    payload = json.dumps(payload_dict).encode("utf-8")
    try:
        with open(tmp_path, "wb") as f:
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, marker_path)
    except OSError as exc:
        logger.warning("Could not write Wake Up recent-attempt marker: %s", exc)
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass


def inspect_running_state() -> RunningState:
    """Inspect current Windows user session processes and visible windows."""
    state = RunningState()
    current_session = winapi.get_session_id(os.getpid())

    # 1. Identify processes owning visible top-level user windows
    visible_pids: set[int] = set()
    for win in winapi.enumerate_windows(include_hidden=False):
        if winapi.is_user_app_window(win):
            visible_pids.add(win.pid)

    browser_procs_by_name: dict[str, list[BackgroundBrowserProcess]] = {}

    for proc in psutil.process_iter(["pid", "name"]):
        try:
            pid = proc.pid
            if pid <= 4:
                continue
            session_id = winapi.get_session_id(pid)
            if current_session is not None and session_id is not None and session_id != current_session:
                continue

            name_l = (proc.info.get("name") or "").strip().lower()
            if not name_l:
                continue

            try:
                exe_path = proc.exe()
            except (psutil.Error, OSError):
                exe_path = ""
            norm_exe = os.path.normcase(os.path.abspath(exe_path)) if exe_path else ""

            is_visible = pid in visible_pids
            if is_visible:
                state.visible_window_names.add(name_l)
                if norm_exe:
                    state.visible_window_exes.add(norm_exe)

            # For browsers, distinguish visible windows from background startup-boost/tray helpers
            if name_l in ALL_SUPPORTED_BROWSERS:
                cmdline_inaccessible = False
                try:
                    cmd = proc.cmdline()
                except (psutil.AccessDenied, psutil.Error, OSError):
                    cmd = []
                    cmdline_inaccessible = True

                udd = extract_user_data_dir(cmd[1:]) if len(cmd) > 1 else None
                if is_visible:
                    if cmdline_inaccessible:
                        # Do not record a misleading None UDD when cmdline cannot be read
                        state.inaccessible_visible_browsers.add(name_l)
                    else:
                        state.visible_browser_user_data_dirs.setdefault(name_l, set()).add(udd)

                safe_flags = extract_safe_diagnostic_flags(cmd)
                browser_procs_by_name.setdefault(name_l, []).append(
                    BackgroundBrowserProcess(
                        name=name_l,
                        pid=pid,
                        exe_path=exe_path,
                        safe_flags=safe_flags,
                        user_data_dir=udd,
                        cmdline_inaccessible=cmdline_inaccessible,
                    )
                )

                is_bg_helper = any(flag.lower() in CHROMIUM_BACKGROUND_FLAGS for flag in cmd[1:])
                if not is_bg_helper and not cmdline_inaccessible:
                    state.running_names.add(name_l)
                    if norm_exe:
                        state.running_exes.add(norm_exe)
            else:
                state.running_names.add(name_l)
                if norm_exe:
                    state.running_exes.add(norm_exe)
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue

    for bname, proc_list in browser_procs_by_name.items():
        if bname not in state.visible_window_names:
            state.background_only_browsers.add(bname)
            state.background_browser_details[bname] = proc_list

    return state


def is_app_already_running(entry: AppSnapshotEntry, state: RunningState) -> tuple[bool, Optional[str]]:
    """Determine if a snapshot entry is already running to prevent duplicate instances."""
    name_l = entry.name.lower()
    norm_exe = os.path.normcase(os.path.abspath(entry.exe_path)) if entry.exe_path else ""

    if entry.is_browser:
        # When distinct --user-data-dir values are tracked for visible windows, match per user-data-dir
        profile_args = list(entry.browser.profile_args) if entry.browser else list(entry.safe_args)
        entry_udd = extract_user_data_dir(profile_args)
        visible_udds = state.visible_browser_user_data_dirs.get(name_l)
        if visible_udds is not None and entry_udd in visible_udds:
            return True, (
                "browser window already open for matching --user-data-dir"
                if entry_udd
                else "browser window already open"
            )
        if name_l in state.inaccessible_visible_browsers:
            return True, "browser window already open (profile command line inaccessible)"
        if visible_udds is not None:
            return False, None

        # Fallback when visible_browser_user_data_dirs is not populated (e.g., synthetic tests)
        if name_l in state.visible_window_names or (norm_exe and norm_exe in state.visible_window_exes):
            return True, "browser window already open"
        return False, None

    if norm_exe and norm_exe in state.running_exes:
        return True, "application already running"
    if name_l in state.visible_window_names:
        return True, "application window already open"
    return False, None


def _build_clean_child_env() -> dict[str, str]:
    """Build a child process environment stripped of PyInstaller bootloader internals.

    Prevents restored applications (e.g., IDEs or other PyInstaller binaries) from
    inheriting stale `_PYI_*` / `_MEI*` variables that break after Wake Up exits.
    """
    clean_env: dict[str, str] = {}
    for key, val in os.environ.items():
        key_u = key.upper()
        if key_u.startswith("_PYI_") or key_u == "_MEIPASS2":
            continue
        if key_u in ("TCL_LIBRARY", "TK_LIBRARY") and "_mei" in val.lower():
            continue
        clean_env[key] = val
    return clean_env


def _default_launch(cmd: list[str], cwd: Optional[str]) -> None:
    """Launch an application cleanly detached at Normal priority from KABOOM Wake Up."""
    normal_priority = getattr(subprocess, "NORMAL_PRIORITY_CLASS", 0x00000020)
    creation_flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP | normal_priority
    subprocess.Popen(
        cmd,
        cwd=cwd,
        env=_build_clean_child_env(),
        creationflags=creation_flags,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
    )


def _filter_runtime_args(entry: AppSnapshotEntry, logger: logging.Logger) -> list[str]:
    """Defensively validate non-browser arguments right before launch."""
    clean: list[str] = []
    for arg in entry.safe_args:
        if _contains_sensitive_text(arg):
            logger.warning("Dropped sensitive argument while restoring %s.", entry.name)
            continue
        if arg.startswith("-") or arg.startswith("/"):
            clean.append(arg)
            continue
        # Local file/folder path argument: only pass if it still exists on disk
        if Path(arg).exists():
            clean.append(arg)
        else:
            logger.info("Omitted missing path argument for %s: %s", entry.name, arg)
    return clean


def _resolve_runtime_cwd(entry: AppSnapshotEntry) -> Optional[str]:
    """Return an existing working directory, falling back to executable parent directory."""
    if entry.working_dir and Path(entry.working_dir).is_dir():
        return entry.working_dir
    if entry.exe_path:
        parent = Path(entry.exe_path).parent
        if parent.is_dir():
            return str(parent)
    return None


def _log_browser_diagnostics(state: RunningState, logger: logging.Logger) -> None:
    """Log safe, non-sensitive diagnostics for detected browser processes."""
    visible_browsers = sorted(b for b in state.visible_window_names if b in ALL_SUPPORTED_BROWSERS)
    if visible_browsers:
        logger.info("Detected open browser window(s): %s", ", ".join(visible_browsers))

    for bname in sorted(state.background_only_browsers):
        details = state.background_browser_details.get(bname, [])
        if not details:
            logger.info("Detected background-only browser '%s' (no per-PID details available).", bname)
            continue
        # Cap diagnostic summary to at most 12 PIDs to keep logs lightweight
        shown = details[:12]
        parts: list[str] = []
        for proc_info in shown:
            if proc_info.cmdline_inaccessible:
                parts.append(f"PID {proc_info.pid} [cmdline=inaccessible]")
            elif proc_info.safe_flags:
                parts.append(f"PID {proc_info.pid} {proc_info.safe_flags}")
            else:
                parts.append(f"PID {proc_info.pid} [no diagnostic flags]")
        extra = f" (+{len(details) - len(shown)} more)" if len(details) > len(shown) else ""
        logger.info(
            "Detected background-only browser '%s' (%d PID(s)): %s%s",
            bname,
            len(details),
            "; ".join(parts),
            extra,
        )


def restore_workspace(
    snapshot: WorkspaceSnapshot,
    snapshot_path: Path,
    logger: logging.Logger,
    dry_run: bool = False,
    launch_delay: float = 0.35,
    running_state: Optional[RunningState] = None,
    launch_fn: Optional[Callable[[list[str], Optional[str]], None]] = None,
    firefox_pref_checker: Optional[Callable[[list[str]], Optional[bool]]] = None,
    progress_cb: Optional[Callable[[str], None]] = None,
    use_lock: bool = True,
    lock_stale_seconds: float = DEFAULT_LOCK_STALE_SECONDS,
    repeat_cooldown_seconds: float = DEFAULT_REPEAT_COOLDOWN_SECONDS,
) -> RestoreReport:
    """Restore eligible applications and browsers from a validated workspace snapshot."""
    report = RestoreReport(
        snapshot_path=snapshot_path,
        snapshot_created_at=snapshot.created_at,
        snapshot_id=snapshot.snapshot_id,
    )

    lock_handle: Optional[WakeUpLockHandle] = None
    if use_lock and not dry_run:
        lock_handle, block_reason = _acquire_wakeup_lock(
            snapshot_path=snapshot_path,
            snapshot_id=snapshot.snapshot_id,
            logger=logger,
            stale_timeout=lock_stale_seconds,
        )
        if block_reason is not None:
            report.blocked_by_lock = True
            report.block_reason = block_reason
            logger.warning(
                "Restoration blocked by existing lock (snapshot_id=%s): %s",
                snapshot.snapshot_id or "<legacy>",
                block_reason,
            )
            if progress_cb:
                progress_cb(f"  [LOCK]    Restoration skipped: {block_reason}")
            return report

    launches_attempted = 0
    try:
        if use_lock and not dry_run:
            cooldown_reason = _check_recent_restore_cooldown(
                snapshot_path=snapshot_path,
                snapshot_id=snapshot.snapshot_id,
                cooldown_seconds=repeat_cooldown_seconds,
            )
            if cooldown_reason is not None:
                report.blocked_by_lock = True
                report.block_reason = cooldown_reason
                logger.warning(
                    "Restoration blocked by rapid-repeat cooldown (snapshot_id=%s): %s",
                    snapshot.snapshot_id or "<legacy>",
                    cooldown_reason,
                )
                if progress_cb:
                    progress_cb(f"  [SKIP]    {cooldown_reason}")
                return report

        state = running_state if running_state is not None else inspect_running_state()
        _log_browser_diagnostics(state, logger)

        launcher = launch_fn or _default_launch
        ff_check = firefox_pref_checker or check_firefox_auto_restore_enabled

        # Restore browsers first so tabs begin loading right away, then desktop apps
        ordered_apps = sorted(snapshot.applications, key=lambda a: (not a.is_browser, a.name.lower()))
        launched_keys: set[tuple[str, str]] = set()

        for entry in ordered_apps:
            name_l = entry.name.lower()

            # 1. Check restorable eligibility & unsafe executables
            if not entry.restorable:
                reason = entry.unrestorable_reason or "marked non-restorable in snapshot"
                report.items.append(
                    RestoreItemResult(
                        name=entry.name,
                        exe_path=entry.exe_path,
                        status="skipped",
                        detail=reason,
                        is_browser=entry.is_browser,
                    )
                )
                logger.info("SKIPPED (not restorable): %s - %s", entry.name, reason)
                if progress_cb:
                    progress_cb(f"  [SKIP]    {entry.name} - {reason}")
                continue

            if name_l in UNRESTORABLE_EXES:
                reason = "excluded system/interpreter executable"
                report.items.append(
                    RestoreItemResult(
                        name=entry.name,
                        exe_path=entry.exe_path,
                        status="skipped",
                        detail=reason,
                        is_browser=entry.is_browser,
                    )
                )
                logger.info("SKIPPED (excluded): %s - %s", entry.name, reason)
                if progress_cb:
                    progress_cb(f"  [SKIP]    {entry.name} - {reason}")
                continue

            # 2. Check executable still exists on disk
            if not entry.exe_path or not Path(entry.exe_path).is_file():
                reason = f"executable not found ({entry.exe_path or 'empty path'})"
                report.items.append(
                    RestoreItemResult(
                        name=entry.name,
                        exe_path=entry.exe_path,
                        status="failed",
                        detail=reason,
                        is_browser=entry.is_browser,
                    )
                )
                logger.warning("FAILED: %s - %s", entry.name, reason)
                if progress_cb:
                    progress_cb(f"  [FAIL]    {entry.name} - {reason}")
                continue

            # 3. Prevent duplicate launches within this run or against already-running apps
            profile_key = entry.browser.profile_key if entry.browser else "default"
            dedup_key = (os.path.normcase(os.path.abspath(entry.exe_path)), profile_key)
            if dedup_key in launched_keys:
                reason = "duplicate entry in snapshot"
                report.items.append(
                    RestoreItemResult(
                        name=entry.name,
                        exe_path=entry.exe_path,
                        status="skipped",
                        detail=reason,
                        is_browser=entry.is_browser,
                    )
                )
                logger.info("SKIPPED (duplicate entry): %s", entry.name)
                continue

            already_running, running_reason = is_app_already_running(entry, state)
            if already_running:
                reason = running_reason or "already running"
                report.items.append(
                    RestoreItemResult(
                        name=entry.name,
                        exe_path=entry.exe_path,
                        status="skipped",
                        detail=reason,
                        is_browser=entry.is_browser,
                    )
                )
                logger.info("SKIPPED (already running): %s - %s", entry.name, reason)
                if progress_cb:
                    progress_cb(f"  [SKIP]    {entry.name} - {reason}")
                continue

            # 4. Build safe launch command(s): native browser restore, Stage D hybrid fallback, or desktop app
            note: Optional[str] = None
            used_hybrid_restore = False
            launch_cmds: list[list[str]] = []

            if entry.is_browser:
                family = (entry.browser.family if entry.browser else None) or get_browser_family(entry.name) or ""
                profile_args = list(entry.browser.profile_args) if entry.browser else list(entry.safe_args)
                captured_windows = list(entry.browser.captured_windows) if entry.browser else []
                total_captured_tabs = sum(len(w.tabs) for w in captured_windows)

                if family == "firefox":
                    auto_restore = ff_check(profile_args)
                    if auto_restore is False and total_captured_tabs > 0:
                        hybrid_cmds = build_browser_hybrid_launch_commands(
                            entry.exe_path, family, profile_args, captured_windows
                        )
                        if hybrid_cmds:
                            launch_cmds = hybrid_cmds
                            used_hybrid_restore = True
                            note = (
                                f"Firefox auto-restore is disabled; restoring {len(captured_windows)} window(s), "
                                f"{total_captured_tabs} tab(s) via Stage D hybrid recovery."
                            )
                    if not launch_cmds:
                        launch_cmds = [build_browser_launch_command(entry.exe_path, family, profile_args)]
                        if auto_restore is True:
                            note = "Firefox native 'Open previous windows and tabs' is enabled."
                        elif auto_restore is False:
                            note = (
                                "Firefox 'Open previous windows and tabs' is not enabled; "
                                "use History -> Restore Previous Session if tabs do not reopen."
                            )
                        else:
                            note = "Firefox relies on its native startup session-restore preference."
                else:
                    has_bg_helper = name_l in state.background_only_browsers
                    # Use Stage D hybrid recovery when:
                    # (a) a background browser helper (e.g., --no-startup-window / Startup Boost)
                    #     would cause Chromium to ignore --restore-last-session, OR
                    # (b) multiple browser windows were captured (protecting against sequential WM_CLOSE).
                    if total_captured_tabs > 0 and (has_bg_helper or len(captured_windows) > 1):
                        hybrid_cmds = build_browser_hybrid_launch_commands(
                            entry.exe_path, family, profile_args, captured_windows
                        )
                        if hybrid_cmds:
                            launch_cmds = hybrid_cmds
                            used_hybrid_restore = True
                            if has_bg_helper:
                                bg_count = len(state.background_browser_details.get(name_l, []))
                                count_str = f" ({bg_count} background PID(s))" if bg_count else ""
                                note = (
                                    f"Background browser helper was running{count_str}; restoring "
                                    f"{len(captured_windows)} window(s), {total_captured_tabs} tab(s) "
                                    "via Stage D hybrid recovery."
                                )
                            else:
                                note = (
                                    f"Restoring {len(captured_windows)} captured browser window(s), "
                                    f"{total_captured_tabs} tab(s) via Stage D hybrid recovery."
                                )

                    if not launch_cmds:
                        launch_cmds = [build_browser_launch_command(entry.exe_path, family, profile_args)]
                        if has_bg_helper:
                            bg_count = len(state.background_browser_details.get(name_l, []))
                            count_str = f" ({bg_count} background PID(s))" if bg_count else ""
                            note = (
                                f"Background browser helper was running{count_str} (e.g., Startup Boost); "
                                "if tabs do not restore, enable 'Continue where you left off' in browser settings."
                            )
                        else:
                            note = "Native --restore-last-session flag applied."
            else:
                safe_args = _filter_runtime_args(entry, logger)
                launch_cmds = [[entry.exe_path, *safe_args]]

            cmd = launch_cmds[0]
            log_cmd = redact_browser_command_for_log(cmd) if entry.is_browser else cmd
            cwd = _resolve_runtime_cwd(entry)

            # 5. Execute (or simulate in dry-run) with full per-app error isolation
            if dry_run:
                launched_keys.add(dedup_key)
                detail = "dry-run planned launch (hybrid)" if used_hybrid_restore else "dry-run planned launch"
                report.items.append(
                    RestoreItemResult(
                        name=entry.name,
                        exe_path=entry.exe_path,
                        status="planned",
                        detail=detail,
                        command=cmd,
                        working_dir=cwd,
                        is_browser=entry.is_browser,
                        note=note,
                    )
                )
                logger.info(
                    "DRY-RUN would launch %s (%d command(s)): %s (cwd=%s)",
                    entry.name,
                    len(launch_cmds),
                    log_cmd,
                    cwd,
                )
                if progress_cb:
                    progress_cb(f"  [PLAN]    {entry.name} -> {' '.join(log_cmd)}")
                    if note:
                        progress_cb(f"            Note: {note}")
                continue

            launches_attempted += 1
            try:
                for cmd_idx, sub_cmd in enumerate(launch_cmds):
                    launcher(sub_cmd, cwd)
                    if cmd_idx + 1 < len(launch_cmds) and launch_delay > 0:
                        time.sleep(min(0.25, launch_delay))
                launched_keys.add(dedup_key)
                if used_hybrid_restore and entry.browser:
                    total_tabs = sum(len(w.tabs) for w in entry.browser.captured_windows)
                    detail = (
                        f"launched via Stage D hybrid restore "
                        f"({len(entry.browser.captured_windows)} window(s), {total_tabs} tab(s))"
                    )
                elif entry.is_browser and entry.browser:
                    detail = f"launched via native browser restore ({entry.browser.mechanism})"
                else:
                    detail = "launched"
                report.items.append(
                    RestoreItemResult(
                        name=entry.name,
                        exe_path=entry.exe_path,
                        status="restored",
                        detail=detail,
                        command=cmd,
                        working_dir=cwd,
                        is_browser=entry.is_browser,
                        note=note,
                    )
                )
                logger.info(
                    "RESTORED: %s (snapshot_id=%s, mode=%s, cmds=%d) | cmd=%s | cwd=%s",
                    entry.name,
                    snapshot.snapshot_id or "<legacy>",
                    "hybrid" if used_hybrid_restore else "native",
                    len(launch_cmds),
                    log_cmd,
                    cwd,
                )
                if note:
                    logger.info("  NOTE (%s): %s", entry.name, note)
                if progress_cb:
                    progress_cb(f"  [LAUNCH]  {entry.name}")
                    if note:
                        progress_cb(f"            Note: {note}")
                if launch_delay > 0:
                    time.sleep(launch_delay)
            except Exception as exc:
                reason = f"launch error ({exc})"
                report.items.append(
                    RestoreItemResult(
                        name=entry.name,
                        exe_path=entry.exe_path,
                        status="failed",
                        detail=reason,
                        command=cmd,
                        working_dir=cwd,
                        is_browser=entry.is_browser,
                    )
                )
                logger.error("FAILED to restore %s: %s", entry.name, exc)
                if progress_cb:
                    progress_cb(f"  [FAIL]    {entry.name} - {reason}")

        # Only record the recent-restore marker AFTER launches have been attempted and succeeded
        if use_lock and not dry_run and launches_attempted > 0 and len(report.restored) > 0:
            _write_recent_restore_marker(
                snapshot_path=snapshot_path,
                snapshot_id=snapshot.snapshot_id,
                restored_count=len(report.restored),
                logger=logger,
            )

        logger.info(
            "Restoration summary (snapshot_id=%s): %d restored/planned, %d skipped, %d failed.",
            snapshot.snapshot_id or "<legacy>",
            len(report.restored),
            len(report.skipped),
            len(report.failed),
        )
        return report
    finally:
        _release_wakeup_lock(lock_handle, logger)
