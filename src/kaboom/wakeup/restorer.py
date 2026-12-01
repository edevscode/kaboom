"""Workspace restoration engine for KABOOM - Wake Up."""

from __future__ import annotations

from dataclasses import dataclass, field
import logging
import os
from pathlib import Path
import subprocess
import time
from typing import Callable, Optional

import psutil

from kaboom import winapi
from kaboom.shared.browser import (
    ALL_SUPPORTED_BROWSERS,
    CHROMIUM_BACKGROUND_FLAGS,
    build_browser_launch_command,
    check_firefox_auto_restore_enabled,
    get_browser_family,
)
from kaboom.shared.snapshot import (
    UNRESTORABLE_EXES,
    AppSnapshotEntry,
    WorkspaceSnapshot,
    _contains_sensitive_text,
)


@dataclass
class RunningState:
    """Snapshot of currently active user-session applications for duplicate detection."""

    visible_window_names: set[str] = field(default_factory=set)
    visible_window_exes: set[str] = field(default_factory=set)
    running_names: set[str] = field(default_factory=set)
    running_exes: set[str] = field(default_factory=set)
    background_only_browsers: set[str] = field(default_factory=set)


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

    @property
    def restored(self) -> list[RestoreItemResult]:
        return [i for i in self.items if i.status in ("restored", "planned")]

    @property
    def skipped(self) -> list[RestoreItemResult]:
        return [i for i in self.items if i.status == "skipped"]

    @property
    def failed(self) -> list[RestoreItemResult]:
        return [i for i in self.items if i.status == "failed"]


def inspect_running_state() -> RunningState:
    """Inspect current Windows user session processes and visible windows."""
    state = RunningState()
    current_session = winapi.get_session_id(os.getpid())

    # 1. Identify processes owning visible top-level user windows
    visible_pids: set[int] = set()
    for win in winapi.enumerate_windows(include_hidden=False):
        if winapi.is_user_app_window(win):
            visible_pids.add(win.pid)

    browser_pids_seen: set[str] = set()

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

            if pid in visible_pids:
                state.visible_window_names.add(name_l)
                if norm_exe:
                    state.visible_window_exes.add(norm_exe)

            # For browsers, distinguish real visible windows from background startup-boost helpers
            if name_l in ALL_SUPPORTED_BROWSERS:
                browser_pids_seen.add(name_l)
                try:
                    cmd = proc.cmdline()
                except (psutil.Error, OSError):
                    cmd = []
                is_bg_helper = any(flag in CHROMIUM_BACKGROUND_FLAGS for flag in cmd[1:])
                if not is_bg_helper:
                    state.running_names.add(name_l)
                    if norm_exe:
                        state.running_exes.add(norm_exe)
            else:
                state.running_names.add(name_l)
                if norm_exe:
                    state.running_exes.add(norm_exe)
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue

    for bname in browser_pids_seen:
        if bname not in state.visible_window_names:
            state.background_only_browsers.add(bname)

    return state


def is_app_already_running(entry: AppSnapshotEntry, state: RunningState) -> tuple[bool, Optional[str]]:
    """Determine if a snapshot entry is already running to prevent duplicate instances."""
    name_l = entry.name.lower()
    norm_exe = os.path.normcase(os.path.abspath(entry.exe_path)) if entry.exe_path else ""

    if entry.is_browser:
        # Browsers count as already running when a visible window is already open
        if name_l in state.visible_window_names or (norm_exe and norm_exe in state.visible_window_exes):
            return True, "browser window already open"
        return False, None

    if norm_exe and norm_exe in state.running_exes:
        return True, "application already running"
    if name_l in state.visible_window_names:
        return True, "application window already open"
    return False, None


def _default_launch(cmd: list[str], cwd: Optional[str]) -> None:
    """Launch an application cleanly detached from KABOOM Wake Up's console."""
    creation_flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    subprocess.Popen(
        cmd,
        cwd=cwd,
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
) -> RestoreReport:
    """Restore eligible applications and browsers from a validated workspace snapshot."""
    state = running_state if running_state is not None else inspect_running_state()
    launcher = launch_fn or _default_launch
    ff_check = firefox_pref_checker or check_firefox_auto_restore_enabled

    report = RestoreReport(
        snapshot_path=snapshot_path,
        snapshot_created_at=snapshot.created_at,
    )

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

        # 4. Build safe launch command (native browser session restore vs desktop app)
        note: Optional[str] = None
        if entry.is_browser:
            family = (entry.browser.family if entry.browser else None) or get_browser_family(entry.name) or ""
            profile_args = list(entry.browser.profile_args) if entry.browser else list(entry.safe_args)
            cmd = build_browser_launch_command(entry.exe_path, family, profile_args)

            if family == "firefox":
                auto_restore = ff_check(profile_args)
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
                if name_l in state.background_only_browsers:
                    note = (
                        "Background browser helper was running (e.g., Startup Boost); "
                        "if tabs do not restore, enable 'Continue where you left off' in browser settings."
                    )
                else:
                    note = "Native --restore-last-session flag applied."
        else:
            safe_args = _filter_runtime_args(entry, logger)
            cmd = [entry.exe_path, *safe_args]

        cwd = _resolve_runtime_cwd(entry)

        # 5. Execute (or simulate in dry-run) with full per-app error isolation
        if dry_run:
            launched_keys.add(dedup_key)
            detail = "dry-run planned launch"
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
            logger.info("DRY-RUN would launch %s: %s (cwd=%s)", entry.name, cmd, cwd)
            if progress_cb:
                progress_cb(f"  [PLAN]    {entry.name} -> {' '.join(cmd)}")
                if note:
                    progress_cb(f"            Note: {note}")
            continue

        try:
            launcher(cmd, cwd)
            launched_keys.add(dedup_key)
            detail = (
                f"launched via native browser restore ({entry.browser.mechanism})"
                if entry.is_browser and entry.browser
                else "launched"
            )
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
            logger.info("RESTORED: %s | cmd=%s | cwd=%s", entry.name, cmd, cwd)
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

    logger.info(
        "Restoration summary: %d restored/planned, %d skipped, %d failed.",
        len(report.restored),
        len(report.skipped),
        len(report.failed),
    )
    return report
