"""Safe user application detection, graceful closure, and unsaved-work protection."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
import logging
import os
from pathlib import Path
import re
import time
from typing import Callable, Optional

import psutil

from kaboom import winapi


# --- Layer 1: Protected Windows OS, Shell, Security, and Critical Driver Processes ---
PROTECTED_PROCESS_NAMES: frozenset[str] = frozenset(
    {
        # Core Windows kernel & session infrastructure
        "system",
        "system idle process",
        "registry",
        "memory compression",
        "secure system",
        "smss.exe",
        "csrss.exe",
        "wininit.exe",
        "services.exe",
        "lsass.exe",
        "lsaiso.exe",
        "winlogon.exe",
        "svchost.exe",
        "dwm.exe",
        "fontdrvhost.exe",
        "spoolsv.exe",
        "wudfhost.exe",
        "dashost.exe",
        "audiodg.exe",
        "dllhost.exe",
        "conhost.exe",
        "openconsole.exe",
        "wmiprvse.exe",
        "msiexec.exe",
        "trustedinstaller.exe",
        "tiworker.exe",
        "wuauclt.exe",
        "usocoreworker.exe",
        "mousocoreworker.exe",
        "vmmem",
        "vmmemwsl",
        "wslservice.exe",
        # Windows Shell & Core UI hosts (closing explorer breaks desktop/taskbar)
        "explorer.exe",
        "sihost.exe",
        "taskhostw.exe",
        "ctfmon.exe",
        "runtimebroker.exe",
        "searchindexer.exe",
        "searchhost.exe",
        "searchapp.exe",
        "startmenuexperiencehost.exe",
        "shellexperiencehost.exe",
        "shellhost.exe",
        "textinputhost.exe",
        "lockapp.exe",
        "logonui.exe",
        "smartscreen.exe",
        "applicationframehost.exe",
        "systemsettings.exe",
        "sechealthui.exe",
        "widgets.exe",
        "widgetservice.exe",
        "phoneexperiencehost.exe",
        # Windows Security & Common Antivirus / EDR / Security Services
        "msmpeng.exe",
        "mssense.exe",
        "mpdefendercoreservice.exe",
        "mpcmdrun.exe",
        "nissrv.exe",
        "msseces.exe",
        "securityhealthservice.exe",
        "securityhealthsystray.exe",
        "securityhealthhost.exe",
        "csfalconservice.exe",
        "csfalconcontainer.exe",
        "sentinelagent.exe",
        "sentinelservicehost.exe",
        "cb.exe",
        "repux.exe",
        "mbamservice.exe",
        "mbamtray.exe",
        "avp.exe",
        "avpui.exe",
        "avgsvc.exe",
        "avastsvc.exe",
        "bdagent.exe",
        "vsserv.exe",
        "ekrn.exe",
        "egui.exe",
        "mcshield.exe",
        "nortonsecurity.exe",
        "sophoshealth.exe",
        "sophosui.exe",
        "cylancesvc.exe",
        "taniumclient.exe",
        "sysmon.exe",
        "sysmon64.exe",
        # Critical Hardware / GPU / Audio / Input Driver Hosts
        "nvdisplay.container.exe",
        "nvcontainer.exe",
        "igfxem.exe",
        "igfxcuiservice.exe",
        "igfxtray.exe",
        "oneapp.igcc.winservice.exe",
        "amdrsserv.exe",
        "atiesrxx.exe",
        "atieclxx.exe",
        "rtkauduservice64.exe",
        "ravcpl64.exe",
        "synaptics.exe",
        "syntpenh.exe",
        "vmware-usbarbitrator64.exe",
        "vboxservice.exe",
        # KABOOM Suite executables (never kill or snapshot sibling KABOOM utilities)
        "kaboom-remote.exe",
        "kaboom-restwell.exe",
        "kaboom-restart.exe",
        "kaboom-wakeup.exe",
    }
)

# Prefixes for security/driver services that vary by vendor/version
PROTECTED_NAME_PREFIXES: tuple[str, ...] = (
    "mpdefender",
    "securityhealth",
    "sophos",
    "crowdstrike",
    "csfalcon",
    "sentinel",
    "realtek",
    "rtkaud",
    "igfx",
    "nvdisplay",
    "nvcontainer",
)

# Standard user accessories inside System32/WindowsApps allowed for graceful WM_CLOSE only
SAFE_WINDOWS_ACCESSORIES: frozenset[str] = frozenset(
    {
        "notepad.exe",
        "mspaint.exe",
        "wordpad.exe",
        "calc.exe",
        "calculatorapp.exe",
        "snippingtool.exe",
    }
)

# Browsers get slightly longer graceful shutdown window to flush sessions/profiles cleanly
BROWSER_PROCESS_NAMES: frozenset[str] = frozenset(
    {
        "chrome.exe",
        "msedge.exe",
        "firefox.exe",
        "brave.exe",
        "opera.exe",
        "opera_gx.exe",
        "vivaldi.exe",
        "arc.exe",
        "waterfox.exe",
        "librewolf.exe",
        "tor.exe",
        "iexplore.exe",
    }
)

# Applications that commonly hold unsaved documents, code, or creative work.
# KABOOM sends graceful WM_CLOSE only and NEVER force-terminates these if they stay open.
UNSAVED_SENSITIVE_APPS: frozenset[str] = frozenset(
    {
        # Office & Document Editors
        "winword.exe",
        "excel.exe",
        "powerpnt.exe",
        "onenote.exe",
        "msaccess.exe",
        "mspub.exe",
        "visio.exe",
        "soffice.bin",
        "soffice.exe",
        "swriter.exe",
        "scalc.exe",
        "simpress.exe",
        "wps.exe",
        "et.exe",
        "wpp.exe",
        "acrobat.exe",
        # Text Editors & IDEs
        "notepad.exe",
        "notepad++.exe",
        "wordpad.exe",
        "code.exe",
        "code - insiders.exe",
        "cursor.exe",
        "windsurf.exe",
        "antigravity.exe",
        "antigravity ide.exe",
        "devenv.exe",
        "idea64.exe",
        "pycharm64.exe",
        "webstorm64.exe",
        "clion64.exe",
        "rider64.exe",
        "goland64.exe",
        "phpstorm64.exe",
        "datagrip64.exe",
        "studio64.exe",
        "sublime_text.exe",
        "atom.exe",
        "zed.exe",
        "gvim.exe",
        "nvim-qt.exe",
        # Creative, Design, Audio, Video, CAD
        "photoshop.exe",
        "illustrator.exe",
        "adobe premiere pro.exe",
        "afterfx.exe",
        "indesign.exe",
        "blender.exe",
        "gimp.exe",
        "gimp-2.10.exe",
        "gimp-3.0.exe",
        "inkscape.exe",
        "krita.exe",
        "paintdotnet.exe",
        "mspaint.exe",
        "figma.exe",
        "resolve.exe",
        "audacity.exe",
        "fl64.exe",
        "acad.exe",
        "obs64.exe",
        # Knowledge & Database Tools
        "obsidian.exe",
        "notion.exe",
        "ssms.exe",
        "dbeaver.exe",
        "pgadmin4.exe",
        "postman.exe",
    }
)

# Multi-window Electron/VS Code-based IDEs where closing windows sequentially via WM_CLOSE
# causes the IDE to drop earlier windows from its saved session state. During a planned
# Windows shutdown, deferring multi-window instances to ExitWindowsEx lets Windows send
# app-wide WM_QUERYENDSESSION/WM_ENDSESSION so all open windows are preserved cleanly.
MULTI_WINDOW_SESSION_IDES: frozenset[str] = frozenset(
    {
        "antigravity ide.exe",
        "antigravity.exe",
        "code.exe",
        "code - insiders.exe",
        "cursor.exe",
        "windsurf.exe",
    }
)

# Window title patterns strongly indicating unsaved work in any application
DIRTY_TITLE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^\s*[\*●•]\s*\S"),                    # "*Untitled - Notepad", "● app.py - VS Code"
    re.compile(r"\*\s*[-–—|]"),                        # "file.py* - PyCharm"
    re.compile(r"[\[\(]\s*(modified|unsaved|edited)\s*[\]\)]", re.IGNORECASE),
    re.compile(r"^\s*untitled(\s+\d+)?\s*[-–—]", re.IGNORECASE),
    re.compile(r"\bdocument\d+\s*[-–—]\s*word\b", re.IGNORECASE),
    re.compile(r"\bbook\d+\s*[-–—]\s*excel\b", re.IGNORECASE),
)

# Text clues inside popup/modal dialogs indicating a Save / Confirm Exit prompt
SAVE_DIALOG_KEYWORDS: tuple[str, ...] = (
    "save changes",
    "do you want to save",
    "don't save",
    "do not save",
    "unsaved",
    "discard changes",
    "leave site",
    "changes you made may not be saved",
    "save before closing",
    "save file",
    "are you sure you want to exit",
    "are you sure you want to close",
    "confirm exit",
)

PROTECTED_ACCOUNTS: tuple[str, ...] = (
    "nt authority\\",
    "system",
    "local service",
    "network service",
    "font driver host\\",
    "window manager\\",
)


class CloseOutcome(str, Enum):
    """Explicit classification of a graceful close wait outcome."""

    EXITED = "exited"
    WINDOWS_CLOSED_PROCESS_ALIVE = "windows_closed_process_alive"
    WINDOWS_OPEN = "windows_open"
    INACCESSIBLE = "inaccessible"
    NOT_POSTED = "not_posted"


@dataclass(frozen=True)
class WaitExitResult:
    """Structured result describing window and process exit state after WM_CLOSE."""

    outcome: CloseOutcome
    process_exited: bool
    windows_closed: bool
    remaining_hwnds: list[int] = field(default_factory=list)
    detail: str = ""


@dataclass
class AppTarget:
    """A discovered running user application with its top-level windows."""

    pid: int
    name: str
    exe_path: str
    windows: list[winapi.WindowInfo]
    is_browser: bool = False
    is_unsaved_sensitive: bool = False
    is_uwp_frame: bool = False
    uwp_child_name: str = ""
    dirty_titles: list[str] = field(default_factory=list)
    cmdline: list[str] = field(default_factory=list)
    working_dir: Optional[str] = None
    create_time: Optional[float] = None


@dataclass
class ClosedAppRecord:
    """Record of an application closed (or whose windows closed) by KABOOM."""

    name: str
    pid: int
    titles: list[str]
    method: str  # e.g. "graceful (WM_CLOSE)", "terminated (after graceful timeout)"
    exe_path: str = ""
    process_exited: bool = True
    outcome: str = CloseOutcome.EXITED.value
    windows_targeted: int = 0
    windows_remaining: int = 0


@dataclass
class SkippedProcessRecord:
    """Record of a process/application skipped by safety rules."""

    name: str
    pid: int
    reason: str
    unsaved_work: bool = False
    titles: list[str] = field(default_factory=list)
    exe_path: str = ""
    outcome: str = "skipped"
    windows_targeted: int = 0
    windows_remaining: int = 0


@dataclass
class AppCleanupReport:
    """Aggregated summary of Application Management phase."""

    closed: list[ClosedAppRecord] = field(default_factory=list)
    skipped: list[SkippedProcessRecord] = field(default_factory=list)
    protected_background_count: int = 0

    @property
    def unsaved_skipped(self) -> list[SkippedProcessRecord]:
        return [s for s in self.skipped if s.unsaved_work]


def has_dirty_title(title: str) -> bool:
    """Return True if a window title displays common unsaved/modified markers."""
    if not title:
        return False
    return any(pattern.search(title) for pattern in DIRTY_TITLE_PATTERNS)


def _get_protected_system_dirs() -> tuple[str, ...]:
    """Return normalized lowercase directories containing critical OS/security binaries."""
    sys_root = os.path.normcase(os.path.abspath(os.environ.get("SystemRoot", r"C:\Windows")))
    prog_data = os.path.normcase(os.path.abspath(os.environ.get("ProgramData", r"C:\ProgramData")))
    prog_files = os.path.normcase(os.path.abspath(os.environ.get("ProgramFiles", r"C:\Program Files")))
    return (
        os.path.join(sys_root, "system32"),
        os.path.join(sys_root, "syswow64"),
        os.path.join(sys_root, "winsxs"),
        os.path.join(sys_root, "systemapps"),
        os.path.join(sys_root, "servicing"),
        os.path.join(prog_data, "microsoft", "windows defender"),
        os.path.join(prog_files, "windows defender"),
        os.path.join(prog_files, "windows security"),
    )


def get_self_and_ancestor_pids() -> set[int]:
    """Return KABOOM's PID, all ancestor PIDs, and all console-host PIDs/ancestors."""
    seed_pids: set[int] = {os.getpid()} | winapi.get_console_process_pids()
    pids: set[int] = set(seed_pids)
    for seed in seed_pids:
        try:
            proc = psutil.Process(seed)
            for parent in proc.parents():
                pids.add(parent.pid)
        except (psutil.Error, OSError):
            pass
    return pids


def get_service_pids() -> set[int]:
    """Return all PIDs currently hosting registered Windows Services."""
    service_pids: set[int] = set()
    try:
        for svc in psutil.win_service_iter():
            try:
                pid = svc.pid()
                if pid:
                    service_pids.add(int(pid))
            except (psutil.Error, OSError):
                continue
    except (psutil.Error, OSError):
        pass
    return service_pids


def is_protected_process(
    pid: int,
    name: str,
    exe_path: str,
    username: str,
    session_id: Optional[int],
    current_session_id: Optional[int],
    ancestor_pids: set[int],
    service_pids: set[int],
    protected_dirs: tuple[str, ...],
) -> Optional[str]:
    """Return a non-empty protection reason if the process MUST NOT be terminated."""
    name_l = (name or "").strip().lower()
    exe_l = os.path.normcase(os.path.abspath(exe_path)) if exe_path else ""
    user_l = (username or "").strip().lower()

    if pid in ancestor_pids:
        return "KABOOM self or parent host process"

    if pid <= 4:
        return "Windows kernel/system process"

    if session_id is not None and session_id == 0:
        return "Windows Session 0 service/system process"

    if (
        current_session_id is not None
        and session_id is not None
        and session_id != current_session_id
    ):
        return f"belongs to different Windows session ({session_id})"

    if pid in service_pids:
        return "active Windows Service host"

    if any(user_l.startswith(acct) or user_l == acct for acct in PROTECTED_ACCOUNTS):
        return f"system account ({username})"

    if name_l in PROTECTED_PROCESS_NAMES:
        return "essential Windows, security, or driver process"

    if any(name_l.startswith(prefix) for prefix in PROTECTED_NAME_PREFIXES):
        return "protected security or hardware driver process"

    if exe_l and name_l not in SAFE_WINDOWS_ACCESSORIES:
        for pdir in protected_dirs:
            if exe_l.startswith(pdir + os.sep) or exe_l == pdir:
                return "critical Windows system/security binary path"

    return None


def _get_process_tree_pids(root_pid: int) -> set[int]:
    """Return root_pid plus its live child PIDs (safely handling exit/access errors)."""
    pids: set[int] = {root_pid}
    try:
        proc = psutil.Process(root_pid)
        for child in proc.children(recursive=True):
            pids.add(child.pid)
    except (psutil.Error, OSError):
        pass
    return pids


def detect_unsaved_dialog(
    target: AppTarget,
    initial_hwnds: set[int],
    initially_enabled: dict[int, bool],
) -> Optional[str]:
    """Inspect live windows after WM_CLOSE to detect Save/Confirm modal prompts."""
    tree_pids = _get_process_tree_pids(target.pid)

    # Check 1: Did an originally enabled main window become disabled (classic Win32 modal dialog)?
    for hwnd, was_enabled in initially_enabled.items():
        if was_enabled and winapi.is_window_alive(hwnd) and not winapi.is_window_enabled(hwnd):
            return "modal dialog blocking main window (likely unsaved-work prompt)"

    # Check 2: Enumerate current visible windows in the process tree for new dialogs / save text
    all_windows = winapi.enumerate_windows(include_hidden=False)
    for win in all_windows:
        if win.pid not in tree_pids:
            continue

        is_new_window = win.hwnd not in initial_hwnds
        is_dialog_class = win.class_name in {
            "#32770",
            "NUIDialog",
            "TaskDialog",
            "Xaml_WindowedPopupClass",
            "Popup",
        } or win.owner_hwnd in initial_hwnds

        if is_new_window and is_dialog_class:
            return f"confirmation dialog opened ('{win.title or win.class_name}')"

        # Inspect dialog title and child control texts for save/unsaved prompts
        if is_new_window or is_dialog_class:
            combined_parts = [win.title]
            try:
                combined_parts.extend(winapi.get_child_texts(win.hwnd))
            except Exception:
                pass
            combined_text = " ".join(p for p in combined_parts if p).lower()
            for kw in SAVE_DIALOG_KEYWORDS:
                if kw in combined_text:
                    return f"unsaved-work prompt detected ('{kw}')"

    return None


def discover_user_applications(
    logger: logging.Logger,
    allowed_pids: Optional[set[int]] = None,
) -> tuple[list[AppTarget], list[SkippedProcessRecord], int]:
    """Detect running user applications via visible desktop windows and process safeguards."""
    ancestor_pids = get_self_and_ancestor_pids()
    service_pids = get_service_pids()
    current_session = winapi.get_session_id(os.getpid())
    protected_dirs = _get_protected_system_dirs()
    console_hwnd = winapi.get_console_hwnd()
    conpty_hosted = winapi.is_conpty_hosted()

    visible_windows = [
        w
        for w in winapi.enumerate_windows(include_hidden=False)
        if w.hwnd != console_hwnd and winapi.is_user_app_window(w)
    ]

    # Group visible user windows by owning PID
    windows_by_pid: dict[int, list[winapi.WindowInfo]] = {}
    for win in visible_windows:
        windows_by_pid.setdefault(win.pid, []).append(win)

    targets: list[AppTarget] = []
    skipped: list[SkippedProcessRecord] = []

    for pid, wins in windows_by_pid.items():
        if allowed_pids is not None and pid not in allowed_pids:
            continue

        try:
            proc = psutil.Process(pid)
            name = proc.name()
        except (psutil.NoSuchProcess, psutil.ZombieProcess):
            continue
        except psutil.AccessDenied:
            skipped.append(
                SkippedProcessRecord(
                    name=f"PID {pid}",
                    pid=pid,
                    reason="access denied (protected/elevated process)",
                    titles=[w.title for w in wins],
                )
            )
            continue

        name_l = name.lower()

        # Protect Windows Terminal if it is hosting KABOOM's own console window
        if name_l == "windowsterminal.exe" and (
            conpty_hosted
            or any("kaboom" in w.title.lower() for w in wins)
        ):
            skipped.append(
                SkippedProcessRecord(
                    name=name,
                    pid=pid,
                    reason="Windows Terminal hosting KABOOM console",
                    titles=[w.title for w in wins],
                )
            )
            continue

        # Special handling for Windows 10/11 UWP ApplicationFrameHost windows:
        # We never kill ApplicationFrameHost.exe itself, but we can gracefully WM_CLOSE
        # non-system user UWP windows (like Calculator or Photos).
        if name_l == "applicationframehost.exe":
            for uwp_win in wins:
                child_pids = winapi.get_uwp_child_pids(uwp_win.hwnd, pid)
                child_name = ""
                uwp_protected_reason: Optional[str] = None
                for cpid in child_pids:
                    try:
                        cproc = psutil.Process(cpid)
                        cname = cproc.name()
                        child_name = cname
                        cname_l = cname.lower()
                        if cname_l in PROTECTED_PROCESS_NAMES or any(
                            cname_l.startswith(p) for p in PROTECTED_NAME_PREFIXES
                        ):
                            uwp_protected_reason = f"protected Windows UWP app ({cname})"
                            break
                    except (psutil.Error, OSError):
                        continue

                if uwp_protected_reason:
                    skipped.append(
                        SkippedProcessRecord(
                            name=child_name or name,
                            pid=pid,
                            reason=uwp_protected_reason,
                            titles=[uwp_win.title],
                        )
                    )
                    continue

                dirty = [uwp_win.title] if has_dirty_title(uwp_win.title) else []
                targets.append(
                    AppTarget(
                        pid=pid,
                        name=child_name or uwp_win.title,
                        exe_path="",
                        windows=[uwp_win],
                        is_browser=False,
                        is_unsaved_sensitive=(child_name.lower() in UNSAVED_SENSITIVE_APPS),
                        is_uwp_frame=True,
                        uwp_child_name=child_name,
                        dirty_titles=dirty,
                    )
                )
            continue

        try:
            exe_path = proc.exe()
        except (psutil.Error, OSError):
            exe_path = ""

        try:
            cmdline = proc.cmdline()
        except (psutil.Error, OSError):
            cmdline = []

        try:
            working_dir: Optional[str] = proc.cwd()
        except (psutil.Error, OSError):
            working_dir = None

        try:
            username = proc.username()
        except (psutil.Error, OSError):
            username = ""

        try:
            create_time: Optional[float] = proc.create_time()
        except (psutil.Error, OSError):
            create_time = None

        session_id = winapi.get_session_id(pid)
        prot_reason = is_protected_process(
            pid=pid,
            name=name,
            exe_path=exe_path,
            username=username,
            session_id=session_id,
            current_session_id=current_session,
            ancestor_pids=ancestor_pids,
            service_pids=service_pids,
            protected_dirs=protected_dirs,
        )
        if prot_reason:
            skipped.append(
                SkippedProcessRecord(
                    name=name,
                    pid=pid,
                    reason=prot_reason,
                    titles=[w.title for w in wins],
                    exe_path=exe_path,
                    windows_targeted=len(wins),
                    windows_remaining=len(wins),
                )
            )
            continue

        dirty_titles = [w.title for w in wins if has_dirty_title(w.title)]
        targets.append(
            AppTarget(
                pid=pid,
                name=name,
                exe_path=exe_path,
                windows=wins,
                is_browser=(name_l in BROWSER_PROCESS_NAMES),
                is_unsaved_sensitive=(name_l in UNSAVED_SENSITIVE_APPS),
                dirty_titles=dirty_titles,
                cmdline=cmdline,
                working_dir=working_dir,
                create_time=create_time,
            )
        )

    # Count background OS/service/protected processes for concise summary logging
    protected_bg_count = 0
    if allowed_pids is None:
        targeted_pids = {t.pid for t in targets} | {s.pid for s in skipped}
        for proc in psutil.process_iter(["pid"]):
            if proc.pid not in targeted_pids:
                protected_bg_count += 1

    # Close browsers first so profiles flush cleanly, then regular apps, then sensitive editors
    targets.sort(key=lambda t: (t.is_unsaved_sensitive, not t.is_browser, t.name.lower()))

    for target in targets:
        if target.is_browser:
            vd_count = sum(1 for w in target.windows if w.cloaked_flags == winapi.DWM_CLOAKED_SHELL)
            logger.info(
                "DISCOVERED BROWSER: %s (PID %d) | windows=%d (virtual_desktop=%d) | hwnds=%s",
                target.name,
                target.pid,
                len(target.windows),
                vd_count,
                [hex(w.hwnd) for w in target.windows],
            )

    logger.info(
        "App discovery: %d user app(s) targeted, %d visible process(es) skipped, "
        "%d background/system process(es) untouched.",
        len(targets),
        len(skipped),
        protected_bg_count,
    )
    return targets, skipped, protected_bg_count


def _check_original_process_state(
    pid: int,
    expected_create_time: Optional[float] = None,
) -> str:
    """Return 'exited', 'alive', or 'inaccessible' while guarding against PID reuse."""
    try:
        proc = psutil.Process(pid)
    except psutil.NoSuchProcess:
        return "exited"
    except psutil.AccessDenied:
        return "inaccessible"
    except (psutil.Error, OSError):
        return "exited" if not psutil.pid_exists(pid) else "inaccessible"

    try:
        if proc.status() == psutil.STATUS_ZOMBIE:
            return "exited"
    except psutil.NoSuchProcess:
        return "exited"
    except psutil.AccessDenied:
        return "inaccessible"
    except (psutil.Error, OSError):
        return "inaccessible"

    if expected_create_time is not None:
        try:
            actual_create_time = proc.create_time()
            if abs(actual_create_time - expected_create_time) > 0.5:
                # PID was recycled by the OS after the original process exited
                return "exited"
        except psutil.NoSuchProcess:
            return "exited"
        except psutil.AccessDenied:
            return "inaccessible"
        except (psutil.Error, OSError):
            return "inaccessible"

    return "alive"


def _wait_for_exit(
    target: AppTarget,
    timeout: float,
    poll_interval: float = 0.2,
) -> WaitExitResult:
    """Wait up to timeout seconds for a target process (or UWP window) to exit cleanly.

    Distinguishes full original-process exit from windows closing while a background
    process remains alive, windows remaining open, or inaccessible process state.
    Respects the full configured timeout rather than declaring early process exit
    when browser HWNDs disappear.
    """
    deadline = time.monotonic() + max(0.0, timeout)

    if target.is_uwp_frame:
        while True:
            remaining = [w.hwnd for w in target.windows if winapi.is_window_alive(w.hwnd)]
            if not remaining:
                return WaitExitResult(
                    outcome=CloseOutcome.EXITED,
                    process_exited=False,
                    windows_closed=True,
                    remaining_hwnds=[],
                    detail="UWP window(s) closed",
                )
            if time.monotonic() >= deadline:
                return WaitExitResult(
                    outcome=CloseOutcome.WINDOWS_OPEN,
                    process_exited=False,
                    windows_closed=False,
                    remaining_hwnds=remaining,
                    detail=f"{len(remaining)} UWP window(s) remained open after {timeout:.1f}s",
                )
            time.sleep(min(poll_interval, max(0.0, deadline - time.monotonic())))

    expected_create_time = target.create_time

    while True:
        proc_state = _check_original_process_state(target.pid, expected_create_time)
        remaining = [w.hwnd for w in target.windows if winapi.is_window_alive(w.hwnd)]

        if proc_state == "exited":
            return WaitExitResult(
                outcome=CloseOutcome.EXITED,
                process_exited=True,
                windows_closed=(len(remaining) == 0),
                remaining_hwnds=remaining,
                detail="original process exited cleanly",
            )

        if time.monotonic() >= deadline:
            if proc_state == "inaccessible":
                if not remaining:
                    return WaitExitResult(
                        outcome=CloseOutcome.INACCESSIBLE,
                        process_exited=False,
                        windows_closed=True,
                        remaining_hwnds=[],
                        detail=(
                            f"window(s) closed, but original PID {target.pid} state became "
                            f"inaccessible after {timeout:.1f}s"
                        ),
                    )
                return WaitExitResult(
                    outcome=CloseOutcome.INACCESSIBLE,
                    process_exited=False,
                    windows_closed=False,
                    remaining_hwnds=remaining,
                    detail=(
                        f"{len(remaining)} window(s) remained open and PID {target.pid} "
                        f"is inaccessible after {timeout:.1f}s"
                    ),
                )

            if not remaining:
                return WaitExitResult(
                    outcome=CloseOutcome.WINDOWS_CLOSED_PROCESS_ALIVE,
                    process_exited=False,
                    windows_closed=True,
                    remaining_hwnds=[],
                    detail=(
                        f"all {len(target.windows)} window(s) closed, but original PID "
                        f"{target.pid} remained alive after {timeout:.1f}s"
                    ),
                )

            return WaitExitResult(
                outcome=CloseOutcome.WINDOWS_OPEN,
                process_exited=False,
                windows_closed=False,
                remaining_hwnds=remaining,
                detail=f"{len(remaining)} of {len(target.windows)} window(s) remained open after {timeout:.1f}s",
            )

        time.sleep(min(poll_interval, max(0.0, deadline - time.monotonic())))


def close_user_applications(
    logger: logging.Logger,
    dry_run: bool = False,
    grace_timeout: float = 4.0,
    browser_grace_timeout: float = 5.0,
    allowed_pids: Optional[set[int]] = None,
    progress_cb: Optional[Callable[[str], None]] = None,
    pre_discovered: Optional[tuple[list[AppTarget], list[SkippedProcessRecord], int]] = None,
    defer_multi_window_ides: bool = False,
) -> AppCleanupReport:
    """Gracefully close detected user applications while protecting OS and unsaved work."""
    if pre_discovered is not None:
        targets, skipped, protected_bg_count = pre_discovered
    else:
        targets, skipped, protected_bg_count = discover_user_applications(
            logger=logger,
            allowed_pids=allowed_pids,
        )
    report = AppCleanupReport(
        skipped=list(skipped),
        protected_background_count=protected_bg_count,
    )

    for s in skipped:
        logger.info("SKIPPED process: %s (PID %d) - %s", s.name, s.pid, s.reason)

    for target in targets:
        titles = [w.title for w in target.windows]
        display_title = titles[0] if titles else target.name

        if dry_run:
            if target.dirty_titles:
                reason = (
                    f"[DRY-RUN] unsaved indicator in title ({target.dirty_titles[0]!r}); "
                    "would request graceful close only, never force-close"
                )
                report.skipped.append(
                    SkippedProcessRecord(
                        name=target.name,
                        pid=target.pid,
                        reason=reason,
                        unsaved_work=True,
                        titles=titles,
                        exe_path=target.exe_path,
                        windows_targeted=len(target.windows),
                        windows_remaining=len(target.windows),
                    )
                )
                logger.info("SKIPPED (dry-run unsaved): %s (PID %d) - %s", target.name, target.pid, reason)
                if progress_cb:
                    progress_cb(f"  [SKIP]  {target.name} (PID {target.pid}) - unsaved indicator detected")
            else:
                method = "dry-run graceful WM_CLOSE"
                report.closed.append(
                    ClosedAppRecord(
                        name=target.name,
                        pid=target.pid,
                        titles=titles,
                        method=method,
                        exe_path=target.exe_path,
                        windows_targeted=len(target.windows),
                        windows_remaining=len(target.windows),
                    )
                )
                logger.info("DRY-RUN would close: %s (PID %d) ['%s']", target.name, target.pid, display_title)
                if progress_cb:
                    progress_cb(f"  [PLAN]  {target.name} (PID {target.pid}) - {display_title}")
            continue

        # Multi-window Electron/VS Code IDEs lose earlier windows if closed window-by-window
        # via WM_CLOSE. When shutting down Windows, defer them to ExitWindowsEx (WM_ENDSESSION)
        # so the IDE performs an app-wide quit and restores every open window on next launch.
        if (
            defer_multi_window_ides
            and target.name.lower() in MULTI_WINDOW_SESSION_IDES
            and len(target.windows) > 1
        ):
            reason = (
                f"multi-window IDE ({len(target.windows)} windows) deferred to planned "
                "Windows shutdown to preserve all open windows"
            )
            report.skipped.append(
                SkippedProcessRecord(
                    name=target.name,
                    pid=target.pid,
                    reason=reason,
                    unsaved_work=False,
                    titles=titles,
                    exe_path=target.exe_path,
                    outcome="deferred_to_shutdown",
                    windows_targeted=len(target.windows),
                    windows_remaining=len(target.windows),
                )
            )
            logger.info(
                "DEFERRED (multi-window IDE): %s (PID %d) | windows=%d - %s",
                target.name,
                target.pid,
                len(target.windows),
                reason,
            )
            if progress_cb:
                progress_cb(
                    f"  [KEEP]  {target.name} (PID {target.pid}) - "
                    f"{len(target.windows)} windows preserved for planned Windows shutdown"
                )
            continue

        # Record pre-close window state and process identity BEFORE posting WM_CLOSE
        initial_hwnds = {w.hwnd for w in target.windows}
        initially_enabled = {w.hwnd: winapi.is_window_enabled(w.hwnd) for w in target.windows}
        if target.create_time is None and not target.is_uwp_frame:
            try:
                target.create_time = psutil.Process(target.pid).create_time()
            except (psutil.Error, OSError):
                target.create_time = None

        # Stage 1: Graceful close via non-blocking WM_CLOSE
        if progress_cb:
            progress_cb(f"  [CLOSE] {target.name} (PID {target.pid}) - {display_title}")

        attempted_hwnds: list[int] = []
        for win in target.windows:
            if winapi.post_close(win.hwnd):
                attempted_hwnds.append(win.hwnd)

        if target.is_browser:
            logger.info(
                "CLOSING BROWSER: %s (PID %d) | posted WM_CLOSE to %d/%d window(s): %s",
                target.name,
                target.pid,
                len(attempted_hwnds),
                len(target.windows),
                [hex(h) for h in attempted_hwnds],
            )

        timeout = browser_grace_timeout if target.is_browser else grace_timeout
        if attempted_hwnds:
            wait_res = _wait_for_exit(target, timeout=timeout)
        else:
            wait_res = WaitExitResult(
                outcome=CloseOutcome.NOT_POSTED,
                process_exited=False,
                windows_closed=False,
                remaining_hwnds=[w.hwnd for w in target.windows if winapi.is_window_alive(w.hwnd)],
                detail="WM_CLOSE could not be posted to any target window",
            )

        if wait_res.outcome == CloseOutcome.EXITED:
            method = (
                "graceful (WM_CLOSE, UWP window)"
                if target.is_uwp_frame
                else "graceful (WM_CLOSE)"
            )
            report.closed.append(
                ClosedAppRecord(
                    name=target.name,
                    pid=target.pid,
                    titles=titles,
                    method=method,
                    exe_path=target.exe_path,
                    process_exited=wait_res.process_exited,
                    outcome=wait_res.outcome.value,
                    windows_targeted=len(target.windows),
                    windows_remaining=len(wait_res.remaining_hwnds),
                )
            )
            logger.info(
                "CLOSED: %s (PID %d) via %s | outcome=%s | process_exited=%s | windows=%d->%d",
                target.name,
                target.pid,
                method,
                wait_res.outcome.value,
                wait_res.process_exited,
                len(target.windows),
                len(wait_res.remaining_hwnds),
            )
            continue

        # Honest reporting when all browser windows closed but background process stayed alive
        # (or its state became inaccessible) — NEVER force-kill background browser processes.
        if target.is_browser and wait_res.windows_closed and wait_res.outcome in (
            CloseOutcome.WINDOWS_CLOSED_PROCESS_ALIVE,
            CloseOutcome.INACCESSIBLE,
        ):
            method = (
                "windows closed (WM_CLOSE); background process remained alive"
                if wait_res.outcome == CloseOutcome.WINDOWS_CLOSED_PROCESS_ALIVE
                else "windows closed (WM_CLOSE); process exit unverified (access denied)"
            )
            report.closed.append(
                ClosedAppRecord(
                    name=target.name,
                    pid=target.pid,
                    titles=titles,
                    method=method,
                    exe_path=target.exe_path,
                    process_exited=False,
                    outcome=wait_res.outcome.value,
                    windows_targeted=len(target.windows),
                    windows_remaining=0,
                )
            )
            logger.warning(
                "CLOSED (PROCESS NOT EXITED): %s (PID %d) | outcome=%s | windows=%d->0 | %s (not force-terminated)",
                target.name,
                target.pid,
                wait_res.outcome.value,
                len(target.windows),
                wait_res.detail,
            )
            if progress_cb:
                status_msg = (
                    "process exit unverified (access denied; left untouched)"
                    if wait_res.outcome == CloseOutcome.INACCESSIBLE
                    else "background process remained alive (left untouched)"
                )
                progress_cb(f"  [WARN]  {target.name} (PID {target.pid}) - windows closed, {status_msg}")
            continue

        # Process/window resisted WM_CLOSE -> Run Unsaved-Work Safeguards BEFORE any force action!
        if target.is_uwp_frame:
            reason = "UWP app did not exit gracefully (refused to force-close ApplicationFrameHost)"
            report.skipped.append(
                SkippedProcessRecord(
                    name=target.name,
                    pid=target.pid,
                    reason=reason,
                    unsaved_work=target.is_unsaved_sensitive or bool(target.dirty_titles),
                    titles=titles,
                    exe_path=target.exe_path,
                    outcome=wait_res.outcome.value,
                    windows_targeted=len(target.windows),
                    windows_remaining=len(wait_res.remaining_hwnds),
                )
            )
            logger.warning("SKIPPED: %s (PID %d) - %s", target.name, target.pid, reason)
            if progress_cb:
                progress_cb(f"  [SAFE]  {target.name} stayed open - left untouched")
            continue

        dialog_reason = detect_unsaved_dialog(target, initial_hwnds, initially_enabled)
        if dialog_reason:
            report.skipped.append(
                SkippedProcessRecord(
                    name=target.name,
                    pid=target.pid,
                    reason=dialog_reason,
                    unsaved_work=True,
                    titles=titles,
                    exe_path=target.exe_path,
                    outcome="blocked",
                    windows_targeted=len(target.windows),
                    windows_remaining=len(wait_res.remaining_hwnds),
                )
            )
            logger.warning("SKIPPED (unsaved safeguard): %s (PID %d) - %s", target.name, target.pid, dialog_reason)
            if progress_cb:
                progress_cb(f"  [SAFE]  {target.name} (PID {target.pid}) - {dialog_reason}")
            continue

        if target.is_unsaved_sensitive or target.dirty_titles:
            reason = (
                f"potentially unsaved work ({target.dirty_titles[0]!r}); force-close prevented"
                if target.dirty_titles
                else "editor/document app resisted graceful close; force-close prevented"
            )
            report.skipped.append(
                SkippedProcessRecord(
                    name=target.name,
                    pid=target.pid,
                    reason=reason,
                    unsaved_work=True,
                    titles=titles,
                    exe_path=target.exe_path,
                    outcome=wait_res.outcome.value,
                    windows_targeted=len(target.windows),
                    windows_remaining=len(wait_res.remaining_hwnds),
                )
            )
            logger.warning("SKIPPED (unsaved safeguard): %s (PID %d) - %s", target.name, target.pid, reason)
            if progress_cb:
                progress_cb(f"  [SAFE]  {target.name} (PID {target.pid}) - {reason}")
            continue

        if target.is_browser:
            # Never hard-kill a browser whose window stayed open (e.g., beforeunload prompt
            # or active profile flush) to avoid corrupting browser profiles.
            reason = (
                f"browser did not close cleanly within grace period ({wait_res.detail}); "
                "skipped force-kill to protect profile/tabs"
            )
            report.skipped.append(
                SkippedProcessRecord(
                    name=target.name,
                    pid=target.pid,
                    reason=reason,
                    unsaved_work=True,
                    titles=titles,
                    exe_path=target.exe_path,
                    outcome=wait_res.outcome.value,
                    windows_targeted=len(target.windows),
                    windows_remaining=len(wait_res.remaining_hwnds),
                )
            )
            logger.warning(
                "SKIPPED (browser safeguard): %s (PID %d) | outcome=%s | windows=%d->%d | %s",
                target.name,
                target.pid,
                wait_res.outcome.value,
                len(target.windows),
                len(wait_res.remaining_hwnds),
                reason,
            )
            if progress_cb:
                progress_cb(f"  [SAFE]  {target.name} (PID {target.pid}) - left open to protect tabs/profile")
            continue

        # Stage 2: Force termination ONLY for non-editor, non-browser, non-protected user apps
        # that showed no modal/save prompt after graceful WM_CLOSE timed out.
        try:
            proc = psutil.Process(target.pid)
            # Re-verify process creation time immediately before terminating to guard against PID reuse
            if target.create_time is not None:
                actual_ct = proc.create_time()
                if abs(actual_ct - target.create_time) > 0.5:
                    raise psutil.NoSuchProcess(target.pid)
            proc.terminate()
            try:
                proc.wait(timeout=2.0)
                method = "terminated (after graceful timeout)"
            except psutil.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=2.0)
                method = "force-killed (after terminate timeout)"

            report.closed.append(
                ClosedAppRecord(
                    name=target.name,
                    pid=target.pid,
                    titles=titles,
                    method=method,
                    exe_path=target.exe_path,
                    process_exited=True,
                    outcome=CloseOutcome.EXITED.value,
                    windows_targeted=len(target.windows),
                    windows_remaining=0,
                )
            )
            logger.info("CLOSED: %s (PID %d) via %s", target.name, target.pid, method)
        except psutil.NoSuchProcess:
            report.closed.append(
                ClosedAppRecord(
                    name=target.name,
                    pid=target.pid,
                    titles=titles,
                    method="graceful (exited during cleanup)",
                    exe_path=target.exe_path,
                    process_exited=True,
                    outcome=CloseOutcome.EXITED.value,
                    windows_targeted=len(target.windows),
                    windows_remaining=0,
                )
            )
            logger.info("CLOSED: %s (PID %d) exited before force termination", target.name, target.pid)
        except (psutil.AccessDenied, psutil.Error, OSError) as exc:
            reason = f"termination failed ({exc})"
            report.skipped.append(
                SkippedProcessRecord(
                    name=target.name,
                    pid=target.pid,
                    reason=reason,
                    titles=titles,
                    exe_path=target.exe_path,
                    outcome=CloseOutcome.INACCESSIBLE.value,
                    windows_targeted=len(target.windows),
                    windows_remaining=len(wait_res.remaining_hwnds),
                )
            )
            logger.warning("SKIPPED: %s (PID %d) - %s", target.name, target.pid, reason)

    return report
