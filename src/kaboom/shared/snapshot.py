"""Workspace snapshot schema, argument sanitization, validation, and atomic I/O."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import getpass
import json
import logging
import os
from pathlib import Path
import re
import shutil
import socket
import tempfile
import time
from typing import Any, Optional
import uuid

from kaboom.shared.browser import (
    ALL_SUPPORTED_BROWSERS,
    build_browser_restore_plan,
    get_browser_family,
)
from kaboom.shared.paths import get_default_snapshot_path
from kaboom.shared.session_extractor import (
    MAX_CAPTURED_TABS_PER_BROWSER,
    MAX_CAPTURED_WINDOWS,
    extract_browser_session,
    sanitize_session_url,
)


SNAPSHOT_SCHEMA_VERSION = 1
MAX_SNAPSHOT_BYTES = 10 * 1024 * 1024  # 10 MB upper safety bound

# Executables that are transient script runners, system tools, or installers and
# should NEVER be blindly re-launched automatically on Wake Up.
UNRESTORABLE_EXES: frozenset[str] = frozenset(
    {
        "cmd.exe",
        "powershell.exe",
        "pwsh.exe",
        "wscript.exe",
        "cscript.exe",
        "mshta.exe",
        "rundll32.exe",
        "regsvr32.exe",
        "msiexec.exe",
        "setup.exe",
        "install.exe",
        "installer.exe",
        "regedit.exe",
        "taskmgr.exe",
        "mmc.exe",
        "control.exe",
        "applicationframehost.exe",
        "python.exe",
        "pythonw.exe",
        "node.exe",
        "java.exe",
        "javaw.exe",
    }
)

# Known Windows Store accessories that have reliable App Execution Aliases
WINDOWSAPPS_SAFE_ALIASES: dict[str, str] = {
    "notepad.exe": "notepad.exe",
    "mspaint.exe": "mspaint.exe",
    "calculatorapp.exe": "calc.exe",
    "windowsterminal.exe": "wt.exe",
}

# Keywords indicating sensitive arguments that MUST NEVER be stored in snapshots
SENSITIVE_ARG_KEYWORDS: tuple[str, ...] = (
    "password",
    "passwd",
    "pwd",
    "secret",
    "token",
    "apikey",
    "api-key",
    "api_key",
    "auth",
    "bearer",
    "cookie",
    "session-id",
    "session_id",
    "credential",
    "private-key",
    "private_key",
    "access-key",
    "access_key",
    "jwt",
    "oauth",
    "proxy-auth",
    "connection-string",
    "connstr",
)

# Sensitive filename patterns never captured as launch arguments
SENSITIVE_FILENAME_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(^|[\\/])\.env(\.|$)", re.IGNORECASE),
    re.compile(r"\.(pem|key|pfx|p12|ppk|kdbx|jks)$", re.IGNORECASE),
    re.compile(r"(^|[\\/])(id_rsa|id_ed25519|credentials|secrets|login data|cookies|key4\.db|logins\.json)$", re.IGNORECASE),
)

# Secret token formats (JWTs, GitHub/OpenAI/Google/AWS tokens, inline URL credentials)
SECRET_VALUE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}$"),  # JWT
    re.compile(r"^(ghp|gho|ghu|ghs|ghr|github_pat)_[A-Za-z0-9_]{16,}$"),
    re.compile(r"^sk-[A-Za-z0-9_-]{16,}$"),
    re.compile(r"^AIza[0-9A-Za-z_-]{20,}$"),
    re.compile(r"^AKIA[0-9A-Z]{16}$"),
    re.compile(r"https?://[^/\s:@]+:[^/\s@]+@", re.IGNORECASE),
)

# Safe non-path switches permitted for specific desktop apps (never shell exec flags!)
ALLOWED_SAFE_APP_FLAGS: dict[str, frozenset[str]] = {
    "code.exe": frozenset({"--new-window", "--reuse-window"}),
    "code - insiders.exe": frozenset({"--new-window", "--reuse-window"}),
    "cursor.exe": frozenset({"--new-window", "--reuse-window"}),
    "windsurf.exe": frozenset({"--new-window", "--reuse-window"}),
    "antigravity.exe": frozenset({"--new-window", "--reuse-window"}),
    "sublime_text.exe": frozenset({"-n", "--new-window"}),
    "notepad++.exe": frozenset({"-multiInst"}),
}

# Flags whose next argument must be skipped together when sanitizing
SENSITIVE_PAIR_FLAGS: frozenset[str] = frozenset(
    {
        "-p",
        "--pass",
        "--password",
        "--passwd",
        "--token",
        "--secret",
        "--api-key",
        "--apikey",
        "--auth",
        "--bearer",
        "--cookie",
        "--cookies",
        "--credentials",
    }
)


class SnapshotError(Exception):
    """Base error for workspace snapshot operations."""


class SnapshotValidationError(SnapshotError):
    """Raised when a snapshot file is malformed or fails schema validation."""


@dataclass
class BrowserWindowSession:
    """Sanitized tabs for a single browser window captured read-only for hybrid fallback."""

    profile_dir: str = ""
    tabs: list[str] = field(default_factory=list)
    pinned_count: int = 0
    active_tab_index: int = 0


@dataclass
class BrowserSnapshotInfo:
    """Browser-specific restoration metadata (zero cookies, passwords, or auth tokens)."""

    family: str
    mechanism: str
    profile_args: list[str] = field(default_factory=list)
    profile_key: str = "default"
    notes: str = ""
    captured_windows: list[BrowserWindowSession] = field(default_factory=list)
    session_capture_source: str = ""


@dataclass
class AppSnapshotEntry:
    """One captured user application in a workspace snapshot."""

    name: str
    exe_path: str
    safe_args: list[str] = field(default_factory=list)
    working_dir: Optional[str] = None
    is_browser: bool = False
    browser: Optional[BrowserSnapshotInfo] = None
    restorable: bool = True
    unrestorable_reason: Optional[str] = None
    window_count: int = 1
    close_status: str = "captured"  # "captured" | "closed" | "skipped" | "ambiguous"
    close_detail: str = ""
    captured_pids: list[int] = field(default_factory=list)
    process_exited: Optional[bool] = None


@dataclass
class ClosureOutcomeEntry:
    """Summary entry for an app closed or skipped during Rest Well."""

    name: str
    pid: int
    exe_path: str = ""
    detail: str = ""
    unsaved_work: bool = False
    process_exited: Optional[bool] = None
    outcome: str = ""


@dataclass
class WorkspaceSnapshot:
    """Full validated workspace snapshot written by Rest Well and read by Wake Up."""

    schema_version: int = SNAPSHOT_SCHEMA_VERSION
    snapshot_id: str = ""
    created_at: str = ""
    updated_at: str = ""
    source: str = "KABOOM - Rest Well"
    hostname: str = ""
    username: str = ""
    applications: list[AppSnapshotEntry] = field(default_factory=list)
    closed_apps: list[ClosureOutcomeEntry] = field(default_factory=list)
    skipped_apps: list[ClosureOutcomeEntry] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _contains_sensitive_text(text: str) -> bool:
    """Return True if an argument contains credential/token/cookie indicators."""
    if not text:
        return False
    if any(ch in text for ch in ("\x00", "\r", "\n")):
        return True
    low = text.lower()

    # Check key=value or flag names against sensitive keywords
    key_part = low.split("=", 1)[0]
    if any(kw in key_part for kw in SENSITIVE_ARG_KEYWORDS):
        return True

    # Check query parameters in URLs (we also drop URLs generally, this is defense in depth)
    if "?" in low and any(kw in low.split("?", 1)[1] for kw in SENSITIVE_ARG_KEYWORDS):
        return True

    # Check known secret token formats
    for pat in SECRET_VALUE_PATTERNS:
        if pat.search(text):
            return True

    # Check sensitive filenames
    for pat in SENSITIVE_FILENAME_PATTERNS:
        if pat.search(text):
            return True

    return False


def _is_inside_temp_dir(path: Path) -> bool:
    """Return True if path resides inside User Temp or Windows Temp."""
    try:
        norm = os.path.normcase(os.path.abspath(str(path)))
        temp_roots = {
            os.path.normcase(os.path.abspath(tempfile.gettempdir())),
            os.path.normcase(os.path.abspath(os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "Temp"))),
        }
        return any(norm == root or norm.startswith(root + os.sep) for root in temp_roots)
    except OSError:
        return True


def _is_safe_existing_local_path(arg: str, working_dir: Optional[str] = None) -> Optional[str]:
    """Return canonical path string if arg is a safe, existing, non-temp, non-sensitive local path."""
    if not arg or arg.startswith("-") or arg.startswith("/"):
        return None
    if "://" in arg:
        return None
    if _contains_sensitive_text(arg):
        return None

    try:
        p = Path(arg)
        if not p.is_absolute():
            if working_dir:
                p = Path(working_dir) / p
            else:
                return None
        if not p.exists():
            return None
        resolved = p.resolve()
        if _is_inside_temp_dir(resolved):
            return None
        resolved_str = str(resolved)
        if _contains_sensitive_text(resolved_str):
            return None
        return resolved_str
    except OSError:
        return None


def sanitize_launch_args(
    process_name: str,
    cmdline: list[str],
    working_dir: Optional[str] = None,
) -> list[str]:
    """Return a strict, safe list of launch arguments (excluding argv[0]).

    - For browsers: returns ONLY safe profile flags (never URLs, never internal Chromium/Firefox flags).
    - For desktop apps: keeps ONLY verified existing non-temp non-sensitive local file/folder paths
      and explicitly allowlisted harmless switches. Drops all tokens, passwords, URLs, and scripts.
    """
    name_l = (process_name or "").strip().lower()

    # Browsers use native profile/session restoration only — NEVER capture URLs or internal flags
    if name_l in ALL_SUPPORTED_BROWSERS:
        plan = build_browser_restore_plan(process_name, cmdline)
        return list(plan.profile_args) if plan else []

    if name_l in UNRESTORABLE_EXES:
        return []

    raw_args = cmdline[1:] if len(cmdline) > 1 else []
    allowed_flags = ALLOWED_SAFE_APP_FLAGS.get(name_l, frozenset())
    safe: list[str] = []

    i = 0
    while i < len(raw_args):
        arg = raw_args[i]
        arg_l = arg.lower()

        # Skip sensitive flag + its following value together
        if arg_l in SENSITIVE_PAIR_FLAGS:
            i += 2
            continue

        if _contains_sensitive_text(arg):
            i += 1
            continue

        # Allow explicitly allowlisted harmless flags
        if arg_l in allowed_flags:
            safe.append(arg)
            i += 1
            continue

        # Allow safe existing non-temp local file/workspace paths (e.g., documents or project folders)
        if not arg.startswith("-") and not arg.startswith("/"):
            safe_path = _is_safe_existing_local_path(arg, working_dir=working_dir)
            if safe_path:
                safe.append(safe_path)
            i += 1
            continue

        # Drop all unknown/internal flags by default (fail-safe)
        i += 1

    return safe


def _resolve_launchable_exe(name: str, exe_path: str) -> tuple[str, bool, Optional[str]]:
    """Verify whether an executable can be safely and reliably relaunched later."""
    name_l = (name or "").strip().lower()

    if name_l in UNRESTORABLE_EXES:
        return exe_path, False, f"transient/interpreter/system tool ({name}) is excluded from auto-restore"

    if not exe_path:
        # Check if a safe WindowsApps alias exists (e.g., UWP Calculator/Notepad)
        alias = WINDOWSAPPS_SAFE_ALIASES.get(name_l)
        if alias:
            resolved = shutil.which(alias)
            if resolved:
                return resolved, True, None
        return "", False, "executable path unavailable"

    norm_exe = os.path.normcase(os.path.abspath(exe_path))

    # WindowsApps direct paths often fail with Access Denied when spawned directly;
    # map known safe accessories to their App Execution Alias, otherwise mark non-restorable honestly.
    windowsapps_marker = os.path.normcase(r"\program files\windowsapps") + os.sep
    if windowsapps_marker in norm_exe:
        alias = WINDOWSAPPS_SAFE_ALIASES.get(name_l)
        if alias:
            resolved = shutil.which(alias)
            if resolved:
                return resolved, True, None
        return exe_path, False, "packaged Windows Store (WindowsApps) binary cannot be directly relaunched by path"

    if _is_inside_temp_dir(Path(exe_path)):
        return exe_path, False, "temporary executable inside Temp directory is excluded"

    if not Path(exe_path).is_file():
        return exe_path, False, "executable file not found on disk"

    return exe_path, True, None


def _sanitize_working_dir(working_dir: Optional[str]) -> Optional[str]:
    """Return a clean existing working directory, or None if unsafe/temp/missing."""
    if not working_dir:
        return None
    if _contains_sensitive_text(working_dir):
        return None
    try:
        p = Path(working_dir)
        if not p.is_dir():
            return None
        resolved = p.resolve()
        if _is_inside_temp_dir(resolved):
            return None
        return str(resolved)
    except OSError:
        return None


def build_snapshot_from_targets(
    targets: list[Any],
    initial_skipped: Optional[list[Any]] = None,
) -> WorkspaceSnapshot:
    """Build a sanitized, deduplicated WorkspaceSnapshot from discovered AppTargets."""
    now_iso = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
    snapshot = WorkspaceSnapshot(
        schema_version=SNAPSHOT_SCHEMA_VERSION,
        snapshot_id=str(uuid.uuid4()),
        created_at=now_iso,
        updated_at=now_iso,
        source="KABOOM - Rest Well",
        hostname=socket.gethostname(),
        username=getpass.getuser(),
    )

    seen_keys: dict[tuple[str, str], AppSnapshotEntry] = {}

    for target in targets:
        pid = int(getattr(target, "pid", 0) or 0)
        name = getattr(target, "name", "") or ""
        raw_exe = getattr(target, "exe_path", "") or ""
        raw_cmd = list(getattr(target, "cmdline", []) or [])
        raw_cwd = getattr(target, "working_dir", None)
        win_count = len(getattr(target, "windows", []) or []) or 1

        # UWP hosted windows have is_uwp_frame=True and empty exe_path
        effective_name = getattr(target, "uwp_child_name", "") or name
        exe_path, restorable, reason = _resolve_launchable_exe(effective_name, raw_exe)
        safe_cwd = _sanitize_working_dir(raw_cwd)

        browser_plan = build_browser_restore_plan(effective_name, raw_cmd)
        is_browser = browser_plan is not None
        browser_info: Optional[BrowserSnapshotInfo] = None
        dedup_profile = "default"

        if browser_plan is not None:
            browser_info = BrowserSnapshotInfo(
                family=browser_plan.family,
                mechanism=browser_plan.mechanism,
                profile_args=list(browser_plan.profile_args),
                profile_key=browser_plan.profile_key,
                notes=browser_plan.notes,
            )
            safe_args = list(browser_plan.profile_args)
            dedup_profile = browser_plan.profile_key
        else:
            safe_args = sanitize_launch_args(effective_name, raw_cmd, working_dir=safe_cwd)

        dedup_exe = os.path.normcase(exe_path) if exe_path else effective_name.lower()
        key = (dedup_exe, dedup_profile)

        if key in seen_keys:
            existing = seen_keys[key]
            existing.window_count += win_count
            if pid > 0 and pid not in existing.captured_pids:
                existing.captured_pids.append(pid)
            # Merge any additional unique safe file/folder args for non-browsers
            if not is_browser:
                for arg in safe_args:
                    if arg not in existing.safe_args:
                        existing.safe_args.append(arg)
            continue

        entry = AppSnapshotEntry(
            name=effective_name,
            exe_path=exe_path,
            safe_args=safe_args,
            working_dir=safe_cwd,
            is_browser=is_browser,
            browser=browser_info,
            restorable=restorable,
            unrestorable_reason=reason,
            window_count=win_count,
            close_status="captured",
            captured_pids=[pid] if pid > 0 else [],
        )
        seen_keys[key] = entry
        snapshot.applications.append(entry)

    if initial_skipped:
        for rec in initial_skipped:
            snapshot.skipped_apps.append(
                ClosureOutcomeEntry(
                    name=rec.name,
                    pid=rec.pid,
                    exe_path=str(getattr(rec, "exe_path", "") or ""),
                    detail=rec.reason,
                    unsaved_work=bool(getattr(rec, "unsaved_work", False)),
                    outcome=str(getattr(rec, "outcome", "skipped") or "skipped"),
                )
            )

    return snapshot


def _norm_exe_key(exe_path: str) -> str:
    if not exe_path:
        return ""
    try:
        return os.path.normcase(os.path.abspath(exe_path))
    except OSError:
        return os.path.normcase(exe_path)


def _apply_matched_outcomes(
    app: AppSnapshotEntry,
    matches: list[tuple[str, ClosureOutcomeEntry]],
) -> None:
    """Apply unambiguous matched closure records onto an AppSnapshotEntry."""
    statuses = {kind for kind, _ in matches}
    if len(statuses) == 1:
        kind = next(iter(statuses))
        app.close_status = kind
        details = [entry.detail for _, entry in matches if entry.detail]
        app.close_detail = "; ".join(dict.fromkeys(details))
        exited_vals = [entry.process_exited for _, entry in matches if entry.process_exited is not None]
        if exited_vals:
            app.process_exited = all(exited_vals)
    else:
        app.close_status = "partial"
        parts = [f"{kind} (PID {entry.pid}: {entry.detail})" for kind, entry in matches]
        app.close_detail = "; ".join(parts)
        app.process_exited = False


def update_snapshot_with_closure_report(
    snapshot: WorkspaceSnapshot,
    app_report: Any,
    logger: Optional[logging.Logger] = None,
) -> WorkspaceSnapshot:
    """Record closed vs skipped application outcomes onto an existing snapshot.

    Correlates outcomes using:
    1. Exact PID match against app.captured_pids (highest reliability).
    2. Unambiguous normalized executable path match when PID is unavailable.
    3. Unambiguous name fallback ONLY when both PID and exe_path are unavailable.

    Refuses to guess when multiple snapshot instances or records are ambiguous.
    """
    snapshot.updated_at = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")

    outcomes: list[tuple[str, ClosureOutcomeEntry]] = []
    snapshot.closed_apps = []
    for rec in getattr(app_report, "closed", []):
        entry = ClosureOutcomeEntry(
            name=rec.name,
            pid=int(getattr(rec, "pid", 0) or 0),
            exe_path=str(getattr(rec, "exe_path", "") or ""),
            detail=rec.method,
            unsaved_work=False,
            process_exited=getattr(rec, "process_exited", True),
            outcome=str(getattr(rec, "outcome", "exited") or "exited"),
        )
        snapshot.closed_apps.append(entry)
        outcomes.append(("closed", entry))

    snapshot.skipped_apps = []
    for rec in getattr(app_report, "skipped", []):
        entry = ClosureOutcomeEntry(
            name=rec.name,
            pid=int(getattr(rec, "pid", 0) or 0),
            exe_path=str(getattr(rec, "exe_path", "") or ""),
            detail=rec.reason,
            unsaved_work=bool(rec.unsaved_work),
            process_exited=False,
            outcome=str(getattr(rec, "outcome", "skipped") or "skipped"),
        )
        snapshot.skipped_apps.append(entry)
        outcomes.append(("skipped", entry))

    outcomes_by_pid: dict[int, list[tuple[str, ClosureOutcomeEntry]]] = {}
    outcomes_by_exe: dict[str, list[tuple[str, ClosureOutcomeEntry]]] = {}
    outcomes_by_name: dict[str, list[tuple[str, ClosureOutcomeEntry]]] = {}
    for kind, entry in outcomes:
        if entry.pid > 0:
            outcomes_by_pid.setdefault(entry.pid, []).append((kind, entry))
        ek = _norm_exe_key(entry.exe_path)
        if ek:
            outcomes_by_exe.setdefault(ek, []).append((kind, entry))
        outcomes_by_name.setdefault(entry.name.lower(), []).append((kind, entry))

    claimed_outcome_ids: set[int] = set()

    # Pass 1: Exact PID correlation
    unmatched_apps: list[AppSnapshotEntry] = []
    for app in snapshot.applications:
        pid_matches: list[tuple[str, ClosureOutcomeEntry]] = []
        for pid in app.captured_pids:
            for item in outcomes_by_pid.get(pid, []):
                pid_matches.append(item)
                claimed_outcome_ids.add(id(item[1]))
        if pid_matches:
            _apply_matched_outcomes(app, pid_matches)
        else:
            unmatched_apps.append(app)

    # Pass 2: Unambiguous executable path correlation (only for apps/outcomes without PID match)
    remaining_by_exe: dict[str, int] = {}
    for app in unmatched_apps:
        ek = _norm_exe_key(app.exe_path)
        if ek:
            remaining_by_exe[ek] = remaining_by_exe.get(ek, 0) + 1

    still_unmatched: list[AppSnapshotEntry] = []
    for app in unmatched_apps:
        ek = _norm_exe_key(app.exe_path)
        if not ek:
            still_unmatched.append(app)
            continue

        # If this entry had explicit captured_pids that didn't match any outcome record,
        # avoid wrongly assigning an outcome belonging to a different PID.
        unclaimed_exe_matches = [
            item
            for item in outcomes_by_exe.get(ek, [])
            if id(item[1]) not in claimed_outcome_ids
            and (not app.captured_pids or item[1].pid == 0)
        ]

        if not unclaimed_exe_matches:
            still_unmatched.append(app)
            continue

        distinct_pids = {entry.pid for _, entry in unclaimed_exe_matches if entry.pid > 0}
        if remaining_by_exe.get(ek, 0) == 1 and len(distinct_pids) <= 1:
            _apply_matched_outcomes(app, unclaimed_exe_matches)
            for _, entry in unclaimed_exe_matches:
                claimed_outcome_ids.add(id(entry))
        else:
            # Multiple unmatched apps or distinct outcome PIDs share exe_path without disambiguation
            app.close_status = "ambiguous"
            app.close_detail = "ambiguous closure correlation (multiple instances with same executable path)"
            if logger:
                logger.warning(
                    "Ambiguous closure correlation for %s (%s); refused heuristic match.",
                    app.name,
                    app.exe_path,
                )

    # Pass 3: Unambiguous name-only fallback ONLY for entries lacking both PID and exe_path
    remaining_by_name: dict[str, int] = {}
    for app in still_unmatched:
        if not app.captured_pids and not _norm_exe_key(app.exe_path):
            nk = app.name.lower()
            remaining_by_name[nk] = remaining_by_name.get(nk, 0) + 1

    for app in still_unmatched:
        if app.captured_pids or _norm_exe_key(app.exe_path):
            continue
        nk = app.name.lower()
        unclaimed_name_matches = [
            item
            for item in outcomes_by_name.get(nk, [])
            if id(item[1]) not in claimed_outcome_ids
            and not _norm_exe_key(item[1].exe_path)
        ]
        if not unclaimed_name_matches:
            continue

        distinct_pids = {entry.pid for _, entry in unclaimed_name_matches if entry.pid > 0}
        if remaining_by_name.get(nk, 0) == 1 and len(distinct_pids) <= 1:
            _apply_matched_outcomes(app, unclaimed_name_matches)
            for _, entry in unclaimed_name_matches:
                claimed_outcome_ids.add(id(entry))
        else:
            app.close_status = "ambiguous"
            app.close_detail = "ambiguous closure correlation (multiple instances with same name)"
            if logger:
                logger.warning(
                    "Ambiguous closure correlation for %s; refused name-only heuristic match.",
                    app.name,
                )

    return snapshot


def enrich_snapshot_with_browser_sessions(
    snapshot: WorkspaceSnapshot,
    targets: list[Any],
    shutdown_started_ts: float,
    logger: Optional[logging.Logger] = None,
) -> WorkspaceSnapshot:
    """Stage C: read-only browser session extraction run right after browsers flush/close.

    Attaches sanitized window/tab lists onto BrowserSnapshotInfo so Stage D hybrid
    restoration can recover tabs reliably even when background browser helpers
    (e.g., Chrome --no-startup-window or Edge Startup Boost) ignore --restore-last-session.
    """
    create_time_by_pid: dict[int, float] = {}
    for target in targets:
        pid = int(getattr(target, "pid", 0) or 0)
        ct = getattr(target, "create_time", None)
        if pid > 0 and isinstance(ct, (int, float)) and not isinstance(ct, bool):
            create_time_by_pid[pid] = float(ct)

    for app in snapshot.applications:
        if not app.is_browser or app.browser is None:
            continue
        # Use process creation time as freshness floor so ancient session files are never picked
        proc_cts = [create_time_by_pid[p] for p in app.captured_pids if p in create_time_by_pid]
        min_valid_mtime = (min(proc_cts) - 60.0) if proc_cts else (shutdown_started_ts - 86400.0)
        try:
            extracted = extract_browser_session(
                family=app.browser.family,
                profile_args=list(app.browser.profile_args),
                exe_path=app.exe_path,
                shutdown_started_ts=shutdown_started_ts,
                min_valid_mtime=min_valid_mtime,
                logger=logger,
            )
            if extracted.windows:
                app.browser.captured_windows = [
                    BrowserWindowSession(
                        profile_dir=w.profile_dir,
                        tabs=list(w.tabs),
                        pinned_count=w.pinned_count,
                        active_tab_index=w.active_tab_index,
                    )
                    for w in extracted.windows
                ]
                app.browser.session_capture_source = extracted.source
        except Exception as exc:
            if logger:
                logger.warning("Stage C session extraction skipped for %s (%s).", app.name, exc)

    return snapshot


def validate_snapshot_dict(data: Any) -> WorkspaceSnapshot:
    """Validate raw parsed JSON into a strongly typed WorkspaceSnapshot.

    Raises SnapshotValidationError on any schema or type violation.
    """
    if not isinstance(data, dict):
        raise SnapshotValidationError("Snapshot root must be a JSON object.")

    version = data.get("schema_version")
    if not isinstance(version, int) or version != SNAPSHOT_SCHEMA_VERSION:
        raise SnapshotValidationError(
            f"Unsupported or invalid schema_version: {version!r} (expected {SNAPSHOT_SCHEMA_VERSION})."
        )

    raw_snapshot_id = data.get("snapshot_id", "")
    if raw_snapshot_id is None:
        snapshot_id = ""
    elif isinstance(raw_snapshot_id, str):
        snapshot_id = raw_snapshot_id.strip()
    else:
        raise SnapshotValidationError("Field 'snapshot_id' must be a string when present.")

    created_at = data.get("created_at")
    if not isinstance(created_at, str) or not created_at.strip():
        raise SnapshotValidationError("Missing or invalid 'created_at' timestamp.")
    try:
        datetime.fromisoformat(created_at)
    except ValueError as exc:
        raise SnapshotValidationError(f"Malformed ISO timestamp in 'created_at': {created_at!r}") from exc

    updated_at = data.get("updated_at") or created_at
    if not isinstance(updated_at, str):
        raise SnapshotValidationError("Invalid 'updated_at' field.")

    raw_apps = data.get("applications")
    if not isinstance(raw_apps, list):
        raise SnapshotValidationError("Field 'applications' must be a list.")

    applications: list[AppSnapshotEntry] = []
    for idx, item in enumerate(raw_apps):
        if not isinstance(item, dict):
            raise SnapshotValidationError(f"applications[{idx}] must be an object.")

        name = item.get("name")
        exe_path = item.get("exe_path")
        if not isinstance(name, str) or not name.strip():
            raise SnapshotValidationError(f"applications[{idx}].name must be a non-empty string.")
        if not isinstance(exe_path, str):
            raise SnapshotValidationError(f"applications[{idx}].exe_path must be a string.")

        raw_args = item.get("safe_args", [])
        if not isinstance(raw_args, list) or not all(isinstance(a, str) for a in raw_args):
            raise SnapshotValidationError(f"applications[{idx}].safe_args must be a list of strings.")

        # Defense-in-depth: drop any sensitive arg that might have been manually injected
        clean_args = [a for a in raw_args if not _contains_sensitive_text(a)]

        working_dir = item.get("working_dir")
        if working_dir is not None and not isinstance(working_dir, str):
            raise SnapshotValidationError(f"applications[{idx}].working_dir must be a string or null.")

        is_browser = bool(item.get("is_browser", False))
        restorable = bool(item.get("restorable", True))
        unrestorable_reason = item.get("unrestorable_reason")
        if unrestorable_reason is not None and not isinstance(unrestorable_reason, str):
            unrestorable_reason = str(unrestorable_reason)

        window_count = item.get("window_count", 1)
        if not isinstance(window_count, int) or window_count < 1:
            window_count = 1

        close_status = str(item.get("close_status", "captured"))
        close_detail = str(item.get("close_detail", ""))

        raw_pids = item.get("captured_pids", [])
        if not isinstance(raw_pids, list) or not all(isinstance(p, int) and not isinstance(p, bool) for p in raw_pids):
            raise SnapshotValidationError(f"applications[{idx}].captured_pids must be a list of integers.")
        captured_pids = [p for p in raw_pids if p > 0]

        raw_proc_exited = item.get("process_exited")
        if raw_proc_exited is not None and not isinstance(raw_proc_exited, bool):
            raise SnapshotValidationError(f"applications[{idx}].process_exited must be a boolean or null.")

        browser_obj: Optional[BrowserSnapshotInfo] = None
        raw_browser = item.get("browser")
        if raw_browser is not None:
            if not isinstance(raw_browser, dict):
                raise SnapshotValidationError(f"applications[{idx}].browser must be an object or null.")
            family = raw_browser.get("family") or get_browser_family(name) or ""
            mechanism = raw_browser.get("mechanism") or ""
            p_args = raw_browser.get("profile_args", [])
            if not isinstance(family, str) or not isinstance(mechanism, str):
                raise SnapshotValidationError(f"applications[{idx}].browser has invalid family/mechanism.")
            if not isinstance(p_args, list) or not all(isinstance(a, str) for a in p_args):
                raise SnapshotValidationError(f"applications[{idx}].browser.profile_args must be strings.")

            captured_windows: list[BrowserWindowSession] = []
            raw_captured = raw_browser.get("captured_windows", [])
            if raw_captured is None:
                raw_captured = []
            if not isinstance(raw_captured, list):
                raise SnapshotValidationError(f"applications[{idx}].browser.captured_windows must be a list.")
            total_tabs_seen = 0
            for w_item in raw_captured[:MAX_CAPTURED_WINDOWS]:
                if not isinstance(w_item, dict):
                    continue
                raw_tabs = w_item.get("tabs", [])
                if not isinstance(raw_tabs, list):
                    continue
                clean_tabs: list[str] = []
                for raw_u in raw_tabs:
                    if total_tabs_seen >= MAX_CAPTURED_TABS_PER_BROWSER:
                        break
                    if not isinstance(raw_u, str):
                        continue
                    safe_u = sanitize_session_url(raw_u)
                    if safe_u:
                        clean_tabs.append(safe_u)
                        total_tabs_seen += 1
                if not clean_tabs:
                    continue
                raw_pdir = w_item.get("profile_dir", "")
                pdir = raw_pdir.strip() if isinstance(raw_pdir, str) else ""
                if "/" in pdir or "\\" in pdir or ".." in pdir:
                    pdir = ""
                raw_pinned = w_item.get("pinned_count", 0)
                pinned_cnt = raw_pinned if isinstance(raw_pinned, int) and not isinstance(raw_pinned, bool) and raw_pinned >= 0 else 0
                raw_active = w_item.get("active_tab_index", 0)
                active_idx = raw_active if isinstance(raw_active, int) and not isinstance(raw_active, bool) and 0 <= raw_active < len(clean_tabs) else 0
                captured_windows.append(
                    BrowserWindowSession(
                        profile_dir=pdir,
                        tabs=clean_tabs,
                        pinned_count=min(pinned_cnt, len(clean_tabs)),
                        active_tab_index=active_idx,
                    )
                )

            raw_src = raw_browser.get("session_capture_source", "")
            capture_src = raw_src.strip() if isinstance(raw_src, str) else ""

            browser_obj = BrowserSnapshotInfo(
                family=family,
                mechanism=mechanism,
                profile_args=[a for a in p_args if not _contains_sensitive_text(a)],
                profile_key=str(raw_browser.get("profile_key", "default")),
                notes=str(raw_browser.get("notes", "")),
                captured_windows=captured_windows,
                session_capture_source=capture_src,
            )

        applications.append(
            AppSnapshotEntry(
                name=name.strip(),
                exe_path=exe_path,
                safe_args=clean_args,
                working_dir=working_dir,
                is_browser=is_browser,
                browser=browser_obj,
                restorable=restorable,
                unrestorable_reason=unrestorable_reason,
                window_count=window_count,
                close_status=close_status,
                close_detail=close_detail,
                captured_pids=captured_pids,
                process_exited=raw_proc_exited,
            )
        )

    def _parse_outcomes(field_name: str) -> list[ClosureOutcomeEntry]:
        raw = data.get(field_name, [])
        if not isinstance(raw, list):
            raise SnapshotValidationError(f"Field '{field_name}' must be a list.")
        out: list[ClosureOutcomeEntry] = []
        for entry in raw:
            if not isinstance(entry, dict):
                continue
            raw_exited = entry.get("process_exited")
            proc_exited = raw_exited if isinstance(raw_exited, bool) else None
            out.append(
                ClosureOutcomeEntry(
                    name=str(entry.get("name", "")),
                    pid=int(entry.get("pid", 0)) if isinstance(entry.get("pid", 0), int) else 0,
                    exe_path=str(entry.get("exe_path", "")),
                    detail=str(entry.get("detail", "")),
                    unsaved_work=bool(entry.get("unsaved_work", False)),
                    process_exited=proc_exited,
                    outcome=str(entry.get("outcome", "")),
                )
            )
        return out

    return WorkspaceSnapshot(
        schema_version=version,
        snapshot_id=snapshot_id,
        created_at=created_at,
        updated_at=updated_at,
        source=str(data.get("source", "KABOOM - Rest Well")),
        hostname=str(data.get("hostname", "")),
        username=str(data.get("username", "")),
        applications=applications,
        closed_apps=_parse_outcomes("closed_apps"),
        skipped_apps=_parse_outcomes("skipped_apps"),
    )


def _is_valid_snapshot_file(path: Path) -> bool:
    """Return True if path currently holds a readable, schema-valid snapshot."""
    try:
        load_snapshot(snapshot_path=path)
        return True
    except (FileNotFoundError, SnapshotValidationError, OSError):
        return False


def get_existing_non_empty_snapshot(
    snapshot_path: Optional[Path] = None,
) -> Optional[WorkspaceSnapshot]:
    """Return the existing valid snapshot at `snapshot_path` if it has >= 1 app, else None.

    Used by Rest Well and Restart so a 0-app run never wipes out a user's previously
    captured workspace needed for manual `KABOOM - Wake Up`.
    """
    try:
        existing, _ = load_snapshot(snapshot_path=snapshot_path)
    except (FileNotFoundError, SnapshotValidationError, OSError):
        return None
    return existing if existing.applications else None


def save_snapshot_atomic(
    snapshot: WorkspaceSnapshot,
    snapshot_path: Optional[Path] = None,
    logger: Optional[logging.Logger] = None,
    preserve_backup: bool = True,
) -> Path:
    """Validate and atomically write a workspace snapshot to disk.

    When preserve_backup=True (default, used for pre-close writes), an existing valid
    primary snapshot is backed up atomically to `.prev.json` ONLY AFTER the new temp
    file has been validated, written, and fsynced — ensuring failed writes or corrupted
    primary files never destroy the last valid backup.

    Pass preserve_backup=False for post-close updates within the same run so `.prev.json`
    continues pointing to the previous completed run.
    """
    target = Path(snapshot_path) if snapshot_path else get_default_snapshot_path()
    target.parent.mkdir(parents=True, exist_ok=True)

    payload = snapshot.to_dict()
    # Self-validate before writing to guarantee only valid snapshots hit disk
    validate_snapshot_dict(payload)
    encoded = json.dumps(payload, indent=2, ensure_ascii=False).encode("utf-8")

    nonce = uuid.uuid4().hex[:8]
    tmp_path = target.parent / f".{target.name}.{os.getpid()}.{nonce}.tmp"
    backup_tmp_path: Optional[Path] = None
    backup_rotated = False
    try:
        with open(tmp_path, "wb") as f:
            f.write(encoded)
            f.flush()
            os.fsync(f.fileno())

        # Stage valid backup copy into a durable fsynced temp file BEFORE replacing target,
        # and only commit `.prev.json` AFTER `os.replace(tmp_path, target)` succeeds.
        backup_path = target.with_suffix(".prev.json")
        if preserve_backup and target.is_file() and _is_valid_snapshot_file(target):
            backup_tmp_path = target.parent / f".{backup_path.name}.{os.getpid()}.{nonce}.tmp"
            try:
                prev_bytes = target.read_bytes()
                with open(backup_tmp_path, "wb") as bf:
                    bf.write(prev_bytes)
                    bf.flush()
                    os.fsync(bf.fileno())
            except OSError as exc:
                if logger:
                    logger.warning(
                        "Could not stage previous snapshot backup for %s: %s",
                        backup_path,
                        exc,
                    )
                if backup_tmp_path.exists():
                    try:
                        backup_tmp_path.unlink()
                    except OSError:
                        pass
                backup_tmp_path = None

        os.replace(tmp_path, target)

        if backup_tmp_path is not None:
            for retry_idx in range(2):
                try:
                    os.replace(backup_tmp_path, backup_path)
                    backup_rotated = True
                    break
                except PermissionError as exc:
                    if retry_idx == 0:
                        time.sleep(0.05)
                        continue
                    if logger:
                        logger.warning(
                            "Primary snapshot saved, but failed to rotate backup %s: %s",
                            backup_path,
                            exc,
                        )
                except OSError as exc:
                    if logger:
                        logger.warning(
                            "Primary snapshot saved, but failed to rotate backup %s: %s",
                            backup_path,
                            exc,
                        )
                    break
            if not backup_rotated:
                try:
                    if backup_tmp_path.exists():
                        backup_tmp_path.unlink()
                except OSError:
                    pass
            backup_tmp_path = None
    except Exception:
        for leftover in (tmp_path, backup_tmp_path):
            if leftover is not None:
                try:
                    if leftover.exists():
                        leftover.unlink()
                except OSError:
                    pass
        raise

    if logger:
        logger.info(
            "Workspace snapshot saved atomically to %s (snapshot_id=%s, backup_rotated=%s, "
            "%d app(s), %d closed, %d skipped).",
            target,
            snapshot.snapshot_id or "<legacy>",
            backup_rotated,
            len(snapshot.applications),
            len(snapshot.closed_apps),
            len(snapshot.skipped_apps),
        )
    return target


def load_snapshot(
    snapshot_path: Optional[Path] = None,
    logger: Optional[logging.Logger] = None,
) -> tuple[WorkspaceSnapshot, Path]:
    """Load and validate a workspace snapshot.

    Raises FileNotFoundError if missing, or SnapshotValidationError if corrupted/invalid.
    """
    target = Path(snapshot_path) if snapshot_path else get_default_snapshot_path()
    if not target.is_file():
        raise FileNotFoundError(f"Workspace snapshot not found at: {target}")

    size = target.stat().st_size
    if size == 0:
        raise SnapshotValidationError(f"Workspace snapshot file is empty: {target}")
    if size > MAX_SNAPSHOT_BYTES:
        raise SnapshotValidationError(
            f"Workspace snapshot exceeds maximum safe size ({size} bytes): {target}"
        )

    try:
        raw_text = target.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        raise SnapshotValidationError(f"Could not read snapshot as UTF-8: {exc}") from exc

    try:
        parsed = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise SnapshotValidationError(f"Corrupted JSON in snapshot ({target}): {exc}") from exc

    snapshot = validate_snapshot_dict(parsed)
    if logger:
        logger.info(
            "Loaded valid workspace snapshot from %s (snapshot_id=%s, created %s, %d app(s)).",
            target,
            snapshot.snapshot_id or "<legacy>",
            snapshot.created_at,
            len(snapshot.applications),
        )
    return snapshot, target
