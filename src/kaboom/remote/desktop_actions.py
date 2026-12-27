"""Safe, allowlisted Windows desktop & IDE automation actions for DeeDee Assistant.

Provides:
- `open_application(app_name, new_window=True)` for allowlisted user apps (Antigravity IDE,
  VS Code, Cursor, Windsurf, Chrome, Edge, Notepad, Terminal, Explorer, etc.).
- `find_project_folder(query, search_dirs)` with deterministic exact/normalized/prefix ranking.
- `open_project_folder(query, app_name="antigravity", new_window=False)` launching the
  matched folder cleanly inside the target IDE.
- `send_prompt_to_ai_chat(prompt_text, ...)` focusing the target Antigravity/VS Code window
  via Win32 `SetForegroundWindow`, opening/focusing the AI chat panel (`Ctrl+L` by default),
  pasting Unicode prompt text cleanly via Windows clipboard + `SendInput`, and submitting.

Security: Strictly allowlisted applications and standard user project directories — never
executes arbitrary shell commands.
"""

from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor, as_completed
import contextlib
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
from datetime import datetime
from difflib import SequenceMatcher
import ipaddress
import os
from pathlib import Path
import re
import shutil
import socket
import string
import subprocess
import threading
import time
from typing import Any, Callable, Iterator, Optional
from urllib.parse import quote, quote_plus
import urllib.request
import json
import uuid
import webbrowser
try:
    import winreg
except ImportError:  # pragma: no cover
    winreg = None  # type: ignore[assignment]

import psutil

from kaboom import winapi
from kaboom.wakeup.restorer import _build_clean_child_env


@dataclass(frozen=True)
class DesktopActionResult:
    """Structured result of a desktop/IDE assistant action."""

    ok: bool
    summary: str
    detail: str = ""
    resolved_path: Optional[str] = None
    app_canonical: str = ""


# Allowlisted apps with executable search hints and IDE multi-window CLI support
_IDE_APPS: frozenset[str] = frozenset({"antigravity", "vscode", "cursor", "windsurf"})

_APP_ALIASES: dict[str, str] = {
    "antigravity": "antigravity",
    "antigravity ide": "antigravity",
    "anti gravity": "antigravity",
    "anti-gravity": "antigravity",
    "entigravity": "antigravity",
    "enti gravity": "antigravity",
    "antigrabity": "antigravity",
    "anti grabity": "antigravity",
    "antigrav": "antigravity",
    "antigra": "antigravity",
    "antigravitee": "antigravity",
    "empty gravity": "antigravity",
    "at gravity": "antigravity",
    "auntie gravity": "antigravity",
    "and gravity": "antigravity",
    "ide": "antigravity",
    "vscode": "vscode",
    "vs code": "vscode",
    "bscode": "vscode",
    "bs code": "vscode",
    "visual studio code": "vscode",
    "code": "vscode",
    "cursor": "cursor",
    "windsurf": "windsurf",
    "chrome": "chrome",
    "google chrome": "chrome",
    "google crome": "chrome",
    "crome": "chrome",
    "crom": "chrome",
    "crowm": "chrome",
    "krome": "chrome",
    "krom": "chrome",
    "prom": "chrome",
    "browser": "chrome",
    "edge": "edge",
    "microsoft edge": "edge",
    "firefox": "firefox",
    "notepad": "notepad",
    "terminal": "terminal",
    "windows terminal": "terminal",
    "explorer": "explorer",
    "file explorer": "explorer",
    "file manager": "explorer",
    "my computer": "explorer",
    "this pc": "explorer",
    "spotify": "spotify",
    "discord": "discord",
}

_BROWSER_PROCESS_NAMES: frozenset[str] = frozenset(
    {"chrome.exe", "msedge.exe", "firefox.exe", "brave.exe", "opera.exe"}
)

_APP_PROCESS_NAMES: dict[str, tuple[str, ...]] = {
    "antigravity": ("antigravity ide.exe", "antigravity.exe"),
    "vscode": ("code.exe", "code - insiders.exe"),
    "cursor": ("cursor.exe",),
    "windsurf": ("windsurf.exe",),
    "chrome": ("chrome.exe",),
    "edge": ("msedge.exe",),
    "firefox": ("firefox.exe",),
    "notepad": ("notepad.exe",),
    "terminal": ("windowsterminal.exe",),
    "explorer": ("explorer.exe",),
    "spotify": ("spotify.exe",),
    "discord": ("discord.exe",),
}

_IGNORED_DIR_NAMES: frozenset[str] = frozenset(
    {
        "node_modules",
        ".git",
        ".venv",
        "venv",
        "__pycache__",
        "dist",
        "build",
        ".idea",
        ".vscode",
        "my music",
        "my pictures",
        "my videos",
        "windows",
        "program files",
        "program files (x86)",
        "programdata",
        "appdata",
        "$recycle.bin",
        "system volume information",
        "perflogs",
        "recovery",
        "msocache",
        "intel",
        "amd",
        "nvidia",
    }
)

_PROTECTED_CLOSE_PROCESSES: frozenset[str] = frozenset(
    {
        "kaboom-remote.exe",
        "kaboom-restwell.exe",
        "kaboom-wakeup.exe",
        "explorer.exe",
        "searchhost.exe",
        "startmenuexperiencehost.exe",
        "shellexperiencehost.exe",
        "lockapp.exe",
        "dwm.exe",
        "csrss.exe",
        "winlogon.exe",
    }
)


def normalize_app_key(raw: str) -> Optional[str]:
    """Normalize a spoken app name into an allowlisted canonical key."""
    cleaned = re.sub(r"[^a-z0-9\s\-]", " ", (raw or "").lower())
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if cleaned in _APP_ALIASES:
        return _APP_ALIASES[cleaned]
    for alias, canon in sorted(_APP_ALIASES.items(), key=lambda kv: len(kv[0]), reverse=True):
        if re.search(rf"\b{re.escape(alias)}\b", cleaned):
            return canon
    return None


def resolve_app_executable(app_key: str) -> Optional[Path]:
    """Locate an allowlisted application executable dynamically on Windows."""
    local = Path(os.environ.get("LOCALAPPDATA", ""))
    pf = Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
    pf86 = Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"))
    sysroot = Path(os.environ.get("SystemRoot", r"C:\Windows"))

    candidates_map: dict[str, list[Path]] = {
        "antigravity": [
            local / "Programs" / "Antigravity IDE" / "Antigravity IDE.exe",
            local / "Programs" / "Antigravity" / "Antigravity.exe",
            pf / "Antigravity IDE" / "Antigravity IDE.exe",
        ],
        "vscode": [
            local / "Programs" / "Microsoft VS Code" / "Code.exe",
            pf / "Microsoft VS Code" / "Code.exe",
        ],
        "cursor": [
            local / "Programs" / "cursor" / "Cursor.exe",
            local / "Programs" / "Cursor" / "Cursor.exe",
        ],
        "windsurf": [
            local / "Programs" / "Windsurf" / "Windsurf.exe",
        ],
        "chrome": [
            pf / "Google" / "Chrome" / "Application" / "chrome.exe",
            pf86 / "Google" / "Chrome" / "Application" / "chrome.exe",
            local / "Google" / "Chrome" / "Application" / "chrome.exe",
        ],
        "edge": [
            pf86 / "Microsoft" / "Edge" / "Application" / "msedge.exe",
            pf / "Microsoft" / "Edge" / "Application" / "msedge.exe",
        ],
        "firefox": [
            pf / "Mozilla Firefox" / "firefox.exe",
            pf86 / "Mozilla Firefox" / "firefox.exe",
        ],
        "notepad": [sysroot / "System32" / "notepad.exe"],
        "terminal": [local / "Microsoft" / "WindowsApps" / "wt.exe"],
        "explorer": [sysroot / "explorer.exe"],
        "spotify": [Path(os.environ.get("APPDATA", "")) / "Spotify" / "Spotify.exe"],
        "discord": [local / "Discord" / "Update.exe"],
    }

    for path in candidates_map.get(app_key, []):
        if path and path.is_file():
            return path

    # Fallback to PATH lookup for CLI-aliased apps (e.g., code, wt, notepad)
    which_names: dict[str, tuple[str, ...]] = {
        "vscode": ("code.exe",),
        "terminal": ("wt.exe",),
        "notepad": ("notepad.exe",),
        "chrome": ("chrome.exe",),
    }
    for name in which_names.get(app_key, ()):
        found = shutil.which(name)
        if found:
            return Path(found)
    return None


def get_default_project_search_dirs() -> list[Path]:
    """Return user project & workspace folders dynamically across this PC."""
    home = Path.home()
    candidates: list[Path] = [
        home / "Documents",
        home / "Projects",
        home / "projects",
        home / "Dev",
        home / "Code",
        home / "Workspace",
        home / "Workspaces",
        home / "Repos",
        home / "GitHub",
        home / "source" / "repos",
        home / "Desktop",
        home / "Downloads",
        home / "OneDrive" / "Documents",
        home / "OneDrive" / "Desktop",
        Path("C:\\Projects"),
        Path("C:\\Dev"),
        Path("C:\\Code"),
        Path("C:\\Workspace"),
    ]
    # Also scan secondary local drives (D:\ .. Z:\) dynamically if present
    for drive_letter in string.ascii_uppercase[3:]:
        drive_root = Path(f"{drive_letter}:\\")
        try:
            if drive_root.is_dir():
                candidates.append(drive_root)
        except OSError:
            continue

    seen: set[str] = set()
    result: list[Path] = []
    for p in candidates:
        try:
            if p.is_dir():
                norm = os.path.normcase(str(p.resolve()))
                if norm not in seen:
                    seen.add(norm)
                    result.append(p)
        except OSError:
            continue
    return result


def list_available_project_folder_names(
    max_names: int = 12,
    search_dirs: Optional[list[Path]] = None,
) -> list[str]:
    """Return top-level real user folder names dynamically (for Whisper vocabulary hints)."""
    roots = search_dirs if search_dirs is not None else get_default_project_search_dirs()
    names: list[str] = []
    seen_low: set[str] = set()
    for root in roots:
        if len(names) >= max_names:
            break
        try:
            entries = sorted(root.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            continue
        for entry in entries:
            if len(names) >= max_names:
                break
            try:
                if not entry.is_dir() or entry.is_symlink():
                    continue
            except OSError:
                continue
            name = entry.name.strip()
            low = name.lower()
            if not name or name.startswith(".") or name.startswith("$") or low in _IGNORED_DIR_NAMES:
                continue
            if len(name) > 28 or low in seen_low:
                continue
            seen_low.add(low)
            names.append(name)
    return names


def _norm_folder_token(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (text or "").lower())


def find_project_folder(
    query: str,
    search_dirs: Optional[list[Path]] = None,
    max_depth: int = 3,
) -> Optional[Path]:
    """Find the best matching project directory dynamically across the user's PC.

    Ranking priority:
    1. Exact case-insensitive directory name match
    2. Exact alphanumeric-normalized match (`"my app"` -> `"my-app"`)
    3. Prefix match (preferring shallowest, then shortest name)
    4. Substring match (preferring shallowest, then shortest name)
    5. Fuzzy phonetic/edit-distance match (`SequenceMatcher >= 0.78`) for minor Whisper slips
    """
    q_raw = (query or "").strip().strip('"\'.,!?')
    q_norm = _norm_folder_token(q_raw)
    if not q_norm:
        return None
    q_lower = q_raw.lower()

    roots = search_dirs if search_dirs is not None else get_default_project_search_dirs()
    best: Optional[tuple[int, int, int, int, Path]] = None
    visited_dirs = 0
    max_dirs_cap = 2500

    def _scan(directory: Path, depth: int, depth_limit: int) -> None:
        nonlocal best, visited_dirs
        if depth > depth_limit or visited_dirs >= max_dirs_cap:
            return
        try:
            entries = list(directory.iterdir())
        except OSError:
            return

        for entry in entries:
            if visited_dirs >= max_dirs_cap:
                return
            try:
                if not entry.is_dir() or entry.is_symlink():
                    continue
            except OSError:
                continue

            name = entry.name
            low = name.lower()
            if name.startswith(".") or name.startswith("$") or low in _IGNORED_DIR_NAMES:
                continue
            visited_dirs += 1

            n_norm = _norm_folder_token(name)
            rank: Optional[int] = None
            sim_penalty = 0
            if low == q_lower:
                rank = 0
            elif n_norm == q_norm:
                rank = 1
            elif n_norm.startswith(q_norm):
                rank = 2
            elif len(q_norm) >= 3 and q_norm in n_norm:
                rank = 3
            elif len(q_norm) >= 4 and n_norm:
                ratio = SequenceMatcher(None, q_norm, n_norm).ratio()
                if ratio >= 0.78:
                    rank = 4
                    sim_penalty = int(round((1.0 - ratio) * 1000))

            if rank is not None:
                score = (rank, sim_penalty, depth, len(name), entry)
                if best is None or score[:4] < best[:4]:
                    best = score

            if depth < depth_limit:
                _scan(entry, depth + 1, depth_limit)

    for root in roots:
        # Keep drive-root scans shallow (depth 2) so scanning D:\ stays fast; user dirs scan up to max_depth
        is_drive_root = len(root.parts) == 1
        _scan(root, 1, min(max_depth, 2) if is_drive_root else max_depth)

    return best[4] if best is not None else None


def _launch_detached_normal(cmd: list[str], cwd: Optional[str] = None) -> None:
    """Launch an application cleanly detached at full Normal priority with clean child env."""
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


def open_application(
    app_name: str,
    new_window: bool = True,
    launch_fn: Callable[[list[str], Optional[str]], None] = _launch_detached_normal,
    startfile_fn: Optional[Callable[[str], None]] = None,
    key_combo_fn: Optional[Callable[[list[int]], bool]] = None,
    catalog: Optional[list["_InstalledAppEntry"]] = None,
) -> DesktopActionResult:
    """Open ANY installed desktop app, Start Menu shortcut, Store app, or Windows panel on this PC."""
    raw_query = (app_name or "").strip().strip('"\'.,!?')
    if not raw_query:
        return DesktopActionResult(
            ok=False,
            summary="Which app would you like me to open?",
            detail="empty app name",
        )

    sf = startfile_fn or _default_startfile
    kc = key_combo_fn or _send_key_combo

    # 1. Special Windows panels & system tools (Search Panel, Settings, File Manager, Task Manager, etc.)
    special = _lookup_special_windows_tool(raw_query)
    if special is not None:
        return _launch_installed_app_entry(special, launch_fn=launch_fn, startfile_fn=sf, key_combo_fn=kc)

    # 2. Core allowlisted IDEs & browsers (preserves --new-window support)
    key = normalize_app_key(raw_query)
    if key:
        if key == "spotify":
            exe_sp = resolve_app_executable("spotify")
            if exe_sp is None:
                return open_website("spotify", launch_fn=launch_fn)
        exe = resolve_app_executable(key)
        if exe is not None:
            cmd = [str(exe)]
            if key in _IDE_APPS and new_window:
                cmd.append("--new-window")
            elif key in ("chrome", "edge", "firefox") and new_window:
                cmd.append("--new-window")
            try:
                launch_fn(cmd, str(exe.parent))
            except OSError as exc:
                return DesktopActionResult(
                    ok=False,
                    summary=f"Couldn't launch {key} ({exc}).",
                    detail=str(exc),
                    app_canonical=key,
                )
            label = "Antigravity" if key == "antigravity" else key.title()
            win_txt = "a new " if new_window else ""
            return DesktopActionResult(
                ok=True,
                summary=f"Opened {win_txt}{label} window.",
                resolved_path=str(exe),
                app_canonical=key,
            )

    # 3. Universal PC App Discovery (Start Menu .lnk + Registry App Paths + Windows Get-StartApps)
    entry = find_installed_pc_app(raw_query, catalog=catalog)
    if entry is not None:
        return _launch_installed_app_entry(entry, launch_fn=launch_fn, startfile_fn=sf, key_combo_fn=kc)

    return DesktopActionResult(
        ok=False,
        summary=f"I couldn't find '{raw_query}' installed on this PC.",
        detail="installed app not found",
        app_canonical=key or "",
    )


@dataclass(frozen=True)
class ForegroundContext:
    """Live foreground hierarchy branch of the Windows desktop (generic -> inner)."""

    branch: str            # "desktop" | "app" | "ide" | "browser"
    sub_branch: str = ""   # For browser: "new_tab" | "page"
    app_canonical: str = ""
    hwnd: int = 0
    title: str = ""
    proc_name: str = ""


_NEW_TAB_TITLE_RE = re.compile(
    r"^(?:new\s+tab|new\s+incognito\s+tab|new\s+inprivate(?:\s+tab)?|start\s+page|about:blank|untitled|"
    r"google\s+chrome|microsoft\s+edge|mozilla\s+firefox|brave)(?:\s*[-–—|].*)?$",
    re.IGNORECASE,
)


def is_browser_new_tab_title(title: str) -> bool:
    """Return True if a browser top-level window title represents a fresh empty New Tab."""
    clean = (title or "").strip()
    if not clean:
        return False
    return bool(_NEW_TAB_TITLE_RE.match(clean))


def get_foreground_hierarchy_context(
    foreground_fn: Optional[Callable[[], Optional[winapi.WindowInfo]]] = None,
    proc_name_fn: Optional[Callable[[int], str]] = None,
) -> ForegroundContext:
    """Inspect the live Windows foreground window and return its hierarchy branch."""
    fg_getter = foreground_fn or _get_foreground_window_info
    pn_getter = proc_name_fn or _default_proc_name_for_pid
    fg = fg_getter()
    if fg is None or not fg.hwnd or fg.pid == os.getpid() or not (fg.title or "").strip():
        return ForegroundContext(branch="desktop")

    cls = fg.class_name or ""
    pname = pn_getter(fg.pid)
    if cls in winapi.SHELL_AND_UWP_CLOAK_EXCLUDED_CLASSES or (
        pname in _PROTECTED_CLOSE_PROCESSES and not (pname == "explorer.exe" and cls == "CabinetWClass")
    ):
        return ForegroundContext(branch="desktop", hwnd=int(fg.hwnd), title=fg.title, proc_name=pname)

    canon = _canonical_app_for_process_name(pname)
    if canon in _IDE_APPS:
        return ForegroundContext(
            branch="ide",
            app_canonical=canon,
            hwnd=int(fg.hwnd),
            title=fg.title,
            proc_name=pname,
        )
    if pname in _BROWSER_PROCESS_NAMES or canon in ("chrome", "edge", "firefox"):
        sub = "new_tab" if is_browser_new_tab_title(fg.title) else "page"
        return ForegroundContext(
            branch="browser",
            sub_branch=sub,
            app_canonical=canon or "chrome",
            hwnd=int(fg.hwnd),
            title=fg.title,
            proc_name=pname,
        )
    return ForegroundContext(
        branch="app",
        app_canonical=canon,
        hwnd=int(fg.hwnd),
        title=fg.title,
        proc_name=pname,
    )


def open_project_folder(
    project_query: str,
    app_name: str = "antigravity",
    new_window: bool = False,
    search_dirs: Optional[list[Path]] = None,
    launch_fn: Callable[[list[str], Optional[str]], None] = _launch_detached_normal,
    require_ide_foreground: bool = False,
    foreground_fn: Optional[Callable[[], Optional[winapi.WindowInfo]]] = None,
    proc_name_fn: Optional[Callable[[int], str]] = None,
) -> DesktopActionResult:
    """Locate a project folder by name and open it in Antigravity IDE (or another IDE/Explorer)."""
    if require_ide_foreground:
        ctx = get_foreground_hierarchy_context(foreground_fn=foreground_fn, proc_name_fn=proc_name_fn)
        if ctx.branch != "ide":
            return DesktopActionResult(
                ok=False,
                summary="Rejected because you are not inside Antigravity. Open or switch to Antigravity first before opening a project folder.",
                detail=f"hierarchy_not_ide branch={ctx.branch}",
            )
        if ctx.app_canonical in _IDE_APPS:
            app_name = ctx.app_canonical

    folder = find_project_folder(project_query, search_dirs=search_dirs)
    if folder is None:
        return DesktopActionResult(
            ok=False,
            summary=f"I couldn't find a project folder matching '{project_query}' in your Documents or project directories.",
            detail="folder not found",
        )

    key = normalize_app_key(app_name) or "antigravity"
    exe = resolve_app_executable(key)
    if exe is None:
        return DesktopActionResult(
            ok=False,
            summary=f"Found folder '{folder.name}', but couldn't locate {key} on this PC.",
            detail="ide executable not found",
            resolved_path=str(folder),
            app_canonical=key,
        )

    if key in _IDE_APPS:
        flag = "--new-window" if new_window else "--reuse-window"
        cmd = [str(exe), flag, str(folder)]
    else:
        cmd = [str(exe), str(folder)]

    try:
        launch_fn(cmd, str(folder))
    except OSError as exc:
        return DesktopActionResult(
            ok=False,
            summary=f"Found '{folder.name}', but failed to open it ({exc}).",
            detail=str(exc),
            resolved_path=str(folder),
            app_canonical=key,
        )

    label = "Antigravity" if key == "antigravity" else key.title()
    return DesktopActionResult(
        ok=True,
        summary=f"Opened project folder '{folder.name}' in {label}.",
        resolved_path=str(folder),
        app_canonical=key,
    )


# --- Win32 Window Focus, Unicode Clipboard, & SendInput Keystrokes ---

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

SW_MAXIMIZE = 3
SW_MINIMIZE = 6
SW_RESTORE = 9
CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002

INPUT_MOUSE = 0
INPUT_KEYBOARD = 1
KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
_MOUSEEVENTF_MOVE = 0x0001
_MOUSEEVENTF_LEFTDOWN = 0x0002
_MOUSEEVENTF_LEFTUP = 0x0004
_MOUSEEVENTF_VIRTUALDESK = 0x4000
_MOUSEEVENTF_ABSOLUTE = 0x8000
_GA_ROOT = 2
_SM_XVIRTUALSCREEN = 76
_SM_YVIRTUALSCREEN = 77
_SM_CXVIRTUALSCREEN = 78
_SM_CYVIRTUALSCREEN = 79

VK_TAB = 0x09
VK_RETURN = 0x0D
VK_SHIFT = 0x10
VK_CONTROL = 0x11
VK_MENU = 0x12  # Alt
VK_PRIOR = 0x21  # PageUp
VK_NEXT = 0x22   # PageDown
VK_LWIN = 0x5B
_EXTENDED_VKS: frozenset[int] = frozenset({VK_PRIOR, VK_NEXT, VK_LWIN})
VK_MEDIA_NEXT_TRACK = 0xB0
VK_MEDIA_PREV_TRACK = 0xB1
VK_MEDIA_STOP = 0xB2
VK_MEDIA_PLAY_PAUSE = 0xB3

_KEY_NAME_TO_VK: dict[str, int] = {
    "ctrl": VK_CONTROL,
    "control": VK_CONTROL,
    "shift": VK_SHIFT,
    "alt": VK_MENU,
    "enter": VK_RETURN,
    "return": VK_RETURN,
    "esc": 0x1B,
    "escape": 0x1B,
    "tab": 0x09,
    "space": 0x20,
    "pageup": VK_PRIOR,
    "pgup": VK_PRIOR,
    "pagedown": VK_NEXT,
    "pgdn": VK_NEXT,
}
for _ch in "abcdefghijklmnopqrstuvwxyz":
    _KEY_NAME_TO_VK[_ch] = ord(_ch.upper())
for _d in "0123456789":
    _KEY_NAME_TO_VK[_d] = ord(_d)


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [("ki", _KEYBDINPUT), ("mi", _MOUSEINPUT)]


class _INPUT(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("union", _INPUT_UNION)]


_user32.GetForegroundWindow.argtypes = []
_user32.GetForegroundWindow.restype = wintypes.HWND
_user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
_user32.GetWindowThreadProcessId.restype = wintypes.DWORD
_user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
_user32.AttachThreadInput.restype = wintypes.BOOL
_user32.SetForegroundWindow.argtypes = [wintypes.HWND]
_user32.SetForegroundWindow.restype = wintypes.BOOL
_user32.BringWindowToTop.argtypes = [wintypes.HWND]
_user32.BringWindowToTop.restype = wintypes.BOOL
_user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
_user32.ShowWindow.restype = wintypes.BOOL
_user32.IsIconic.argtypes = [wintypes.HWND]
_user32.IsIconic.restype = wintypes.BOOL
_user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(_INPUT), ctypes.c_int]
_user32.SendInput.restype = wintypes.UINT
_user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
_user32.GetWindowRect.restype = wintypes.BOOL
_user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
_user32.GetCursorPos.restype = wintypes.BOOL
_user32.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
_user32.SetCursorPos.restype = wintypes.BOOL
_user32.WindowFromPoint.argtypes = [wintypes.POINT]
_user32.WindowFromPoint.restype = wintypes.HWND
_user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
_user32.GetAncestor.restype = wintypes.HWND
_user32.GetSystemMetrics.argtypes = [ctypes.c_int]
_user32.GetSystemMetrics.restype = ctypes.c_int

_user32.OpenClipboard.argtypes = [wintypes.HWND]
_user32.OpenClipboard.restype = wintypes.BOOL
_user32.EmptyClipboard.argtypes = []
_user32.EmptyClipboard.restype = wintypes.BOOL
_user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
_user32.SetClipboardData.restype = wintypes.HANDLE
_user32.CloseClipboard.argtypes = []
_user32.CloseClipboard.restype = wintypes.BOOL

_kernel32.GetCurrentThreadId.argtypes = []
_kernel32.GetCurrentThreadId.restype = wintypes.DWORD
_kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
_kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
_kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
_kernel32.GlobalLock.restype = ctypes.c_void_p
_kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
_kernel32.GlobalUnlock.restype = wintypes.BOOL
_kernel32.GlobalFree.argtypes = [wintypes.HGLOBAL]
_kernel32.GlobalFree.restype = wintypes.HGLOBAL


def parse_shortcut_vks(shortcut: str) -> list[int]:
    """Parse a shortcut string like 'ctrl+l' or 'ctrl+shift+i' into Win32 virtual keys."""
    vks: list[int] = []
    for part in (shortcut or "ctrl+l").lower().split("+"):
        token = part.strip()
        if token in _KEY_NAME_TO_VK:
            vks.append(_KEY_NAME_TO_VK[token])
    return vks or [VK_CONTROL, ord("L")]


def _send_key_combo(vks: list[int]) -> bool:
    """Press all keys in `vks` in order, then release in reverse order via Win32 SendInput."""
    if not vks:
        return False
    events: list[_INPUT] = []
    for vk in vks:
        ext = KEYEVENTF_EXTENDEDKEY if vk in _EXTENDED_VKS else 0
        inp = _INPUT(type=INPUT_KEYBOARD)
        inp.union.ki = _KEYBDINPUT(wVk=vk, wScan=0, dwFlags=ext, time=0, dwExtraInfo=0)
        events.append(inp)
    for vk in reversed(vks):
        ext = KEYEVENTF_EXTENDEDKEY if vk in _EXTENDED_VKS else 0
        inp = _INPUT(type=INPUT_KEYBOARD)
        inp.union.ki = _KEYBDINPUT(wVk=vk, wScan=0, dwFlags=KEYEVENTF_KEYUP | ext, time=0, dwExtraInfo=0)
        events.append(inp)
    arr = (_INPUT * len(events))(*events)
    sent = _user32.SendInput(len(events), arr, ctypes.sizeof(_INPUT))
    return int(sent) == len(events)


def _set_clipboard_unicode_text(text: str) -> bool:
    """Copy Unicode text cleanly onto the Windows clipboard."""
    encoded = (text + "\x00").encode("utf-16-le")
    for _ in range(5):
        if _user32.OpenClipboard(0):
            break
        time.sleep(0.04)
    else:
        return False

    hmem = 0
    try:
        _user32.EmptyClipboard()
        hmem = _kernel32.GlobalAlloc(GMEM_MOVEABLE, len(encoded))
        if not hmem:
            return False
        ptr = _kernel32.GlobalLock(hmem)
        if not ptr:
            _kernel32.GlobalFree(hmem)
            return False
        try:
            ctypes.memmove(ptr, encoded, len(encoded))
        finally:
            _kernel32.GlobalUnlock(hmem)
        if not _user32.SetClipboardData(CF_UNICODETEXT, hmem):
            _kernel32.GlobalFree(hmem)
            return False
        hmem = 0  # Ownership transferred to Windows clipboard
        return True
    finally:
        _user32.CloseClipboard()


def find_target_app_window(
    app_key: str = "antigravity",
    project_hint: str = "",
) -> Optional[winapi.WindowInfo]:
    """Find a visible top-level window for `app_key`, preferring one matching `project_hint`."""
    proc_names = _APP_PROCESS_NAMES.get(app_key, ())
    if not proc_names:
        return None

    matching_pids: set[int] = set()
    for proc in psutil.process_iter(attrs=["pid", "name"]):
        try:
            pname = (proc.info.get("name") or "").lower()
            if pname in proc_names:
                matching_pids.add(int(proc.info["pid"]))
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue

    if not matching_pids:
        return None

    windows = [
        w
        for w in winapi.enumerate_windows()
        if w.pid in matching_pids and w.is_visible and w.title.strip()
    ]
    if not windows:
        return None

    hint_norm = _norm_folder_token(project_hint)
    if hint_norm:
        for w in windows:
            if hint_norm in _norm_folder_token(w.title):
                return w
    return windows[0]


def focus_window(hwnd: int) -> bool:
    """Bring a target Windows HWND cleanly into foreground focus (even from background)."""
    if not hwnd:
        return False
    if _user32.IsIconic(hwnd):
        _user32.ShowWindow(hwnd, SW_RESTORE)

    for attempt in range(2):
        fg_hwnd = _user32.GetForegroundWindow()
        if fg_hwnd == hwnd:
            return True
        my_tid = int(_kernel32.GetCurrentThreadId())
        fg_tid = int(_user32.GetWindowThreadProcessId(fg_hwnd, None)) if fg_hwnd else 0
        target_tid = int(_user32.GetWindowThreadProcessId(hwnd, None))

        attached_fg = False
        attached_target = False
        try:
            if fg_tid and fg_tid != my_tid:
                attached_fg = bool(_user32.AttachThreadInput(my_tid, fg_tid, True))
            if target_tid and target_tid != my_tid and target_tid != fg_tid:
                attached_target = bool(_user32.AttachThreadInput(my_tid, target_tid, True))
            _user32.BringWindowToTop(hwnd)
            ok = bool(_user32.SetForegroundWindow(hwnd))
            if ok or _user32.GetForegroundWindow() == hwnd:
                return True
        finally:
            if attached_target:
                _user32.AttachThreadInput(my_tid, target_tid, False)
            if attached_fg:
                _user32.AttachThreadInput(my_tid, fg_tid, False)
        if attempt == 0:
            time.sleep(0.08)
    return bool(_user32.GetForegroundWindow() == hwnd)


def _get_foreground_window_info() -> Optional[winapi.WindowInfo]:
    """Return WindowInfo for the currently focused foreground window, if valid."""
    hwnd = int(_user32.GetForegroundWindow() or 0)
    if not hwnd:
        return None
    pid = wintypes.DWORD(0)
    _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    if not pid.value:
        return None
    return winapi.WindowInfo(
        hwnd=hwnd,
        pid=int(pid.value),
        title=winapi.get_window_text(hwnd),
        class_name=winapi.get_window_class(hwnd),
        is_visible=True,
        is_enabled=True,
        owner_hwnd=0,
        is_cloaked=False,
        ex_style=0,
    )


def _default_post_close(hwnd: int) -> bool:
    return bool(winapi.user32.PostMessageW(hwnd, winapi.WM_CLOSE, 0, 0))


def _default_proc_name_for_pid(pid: int) -> str:
    try:
        return (psutil.Process(pid).name() or "").lower()
    except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
        return ""


def close_current_window(
    app_name: str = "",
    project_hint: str = "",
    foreground_fn: Callable[[], Optional[winapi.WindowInfo]] = _get_foreground_window_info,
    window_finder: Callable[[str, str], Optional[winapi.WindowInfo]] = find_target_app_window,
    proc_name_fn: Callable[[int], str] = _default_proc_name_for_pid,
    post_close_fn: Callable[[int], bool] = _default_post_close,
) -> DesktopActionResult:
    """Gracefully close the active foreground user window (or named app window) via WM_CLOSE.

    Safety: Never sends WM_CLOSE to Windows Shell/desktop/taskbar, system processes,
    or KABOOM itself. Uses graceful WM_CLOSE so unsaved-work dialogs still protect files.
    """
    target: Optional[winapi.WindowInfo] = None
    explicit_key = normalize_app_key(app_name) if app_name else None
    if explicit_key:
        target = window_finder(explicit_key, project_hint)
        if target is None:
            label = "Antigravity" if explicit_key == "antigravity" else explicit_key.title()
            return DesktopActionResult(
                ok=False,
                summary=f"I couldn't find an open {label} window to close.",
                detail="named window not found",
                app_canonical=explicit_key,
            )
    else:
        fg = foreground_fn()
        if fg is not None and fg.hwnd and fg.pid != os.getpid():
            cls = fg.class_name or ""
            pname = proc_name_fn(fg.pid)
            is_shell_or_protected = (
                cls in winapi.SHELL_AND_UWP_CLOAK_EXCLUDED_CLASSES
                or pname in _PROTECTED_CLOSE_PROCESSES
                or (pname == "explorer.exe" and cls != "CabinetWClass")
            )
            if not is_shell_or_protected and fg.title.strip():
                target = fg

    if target is None:
        return DesktopActionResult(
            ok=False,
            summary="There is no active app window focused to close right now.",
            detail="no closable foreground window",
        )

    if not post_close_fn(target.hwnd):
        return DesktopActionResult(
            ok=False,
            summary="Couldn't send the close request to that window.",
            detail=f"postmessage failed hwnd={target.hwnd}",
        )

    short_title = target.title.strip()
    if len(short_title) > 48:
        short_title = short_title[:45].rsplit(" ", 1)[0] + "..."
    return DesktopActionResult(
        ok=True,
        summary=f"Done! Closed {short_title}.",
        detail=f"wm_close hwnd={target.hwnd} pid={target.pid}",
        app_canonical=explicit_key or "",
    )


def _canonical_app_for_process_name(proc_name: str) -> str:
    low = (proc_name or "").lower()
    for canon, names in _APP_PROCESS_NAMES.items():
        if low in names:
            return canon
    return ""


def _extract_project_hint_from_title(title: str, app_canon: str) -> str:
    """Extract likely project/workspace name from an IDE window title (e.g. 'KABOOM - Antigravity IDE - ...')."""
    if app_canon not in _IDE_APPS:
        return ""
    parts = [p.strip() for p in re.split(r"\s+[\-\u2013\u2014]\s+", title or "") if p.strip()]
    if not parts:
        return ""
    # Skip generic IDE names when picking the workspace segment
    for part in parts:
        low = part.lower()
        if any(tok in low for tok in ("antigravity", "visual studio code", "cursor", "windsurf")):
            continue
        if "." in part and len(part.rsplit(".", 1)[-1]) <= 5 and " " not in part:
            # Skip bare filename segments like "paths.py"
            continue
        return part[:48]
    return ""


def _list_switchable_windows(
    enum_windows_fn: Callable[[], list[winapi.WindowInfo]] = winapi.enumerate_windows,
    proc_name_fn: Callable[[int], str] = _default_proc_name_for_pid,
) -> list[tuple[winapi.WindowInfo, str]]:
    """Return visible top-level user app windows in Windows Z-order (topmost first)."""
    my_pid = os.getpid()
    items: list[tuple[winapi.WindowInfo, str]] = []
    for w in enum_windows_fn():
        if w.pid == my_pid or not w.title.strip():
            continue
        if not winapi.is_user_app_window(w):
            continue
        pname = proc_name_fn(w.pid)
        if pname in _PROTECTED_CLOSE_PROCESSES and not (pname == "explorer.exe" and w.class_name == "CabinetWClass"):
            continue
        items.append((w, pname))
    return items


def _shorten_window_label(title: str, app_canon: str = "") -> str:
    clean = (title or "").strip()
    if app_canon == "antigravity":
        proj = _extract_project_hint_from_title(clean, app_canon)
        if proj:
            return f"{proj} in Antigravity"
        return "Antigravity"
    if len(clean) > 46:
        clean = clean[:43].rsplit(" ", 1)[0] + "..."
    return clean or (app_canon.title() if app_canon else "the window")


def switch_window(
    target: str = "",
    direction: str = "next",
    enum_windows_fn: Callable[[], list[winapi.WindowInfo]] = winapi.enumerate_windows,
    foreground_fn: Callable[[], Optional[winapi.WindowInfo]] = _get_foreground_window_info,
    proc_name_fn: Callable[[int], str] = _default_proc_name_for_pid,
    focus_fn: Callable[[int], bool] = focus_window,
    browser_tab_fn: Optional[Callable[[str], Optional[DesktopActionResult]]] = None,
) -> DesktopActionResult:
    """Switch foreground focus to a named browser tab, app/project window, or cycle next/previous."""
    windows = _list_switchable_windows(enum_windows_fn=enum_windows_fn, proc_name_fn=proc_name_fn)
    fg = foreground_fn()
    fg_hwnd = fg.hwnd if fg is not None else 0
    query = (target or "").strip().strip('"\'.,!?')
    chosen: Optional[tuple[winapi.WindowInfo, str]] = None

    if query:
        q_norm = _norm_folder_token(query)
        target_app_key = normalize_app_key(query)

        # If target is NOT an explicit desktop browser/IDE name (e.g. "youtube", "spotify", "github", "chatgpt"),
        # check open browser tabs across ALL Chrome/Edge/Firefox windows first!
        explicit_app_match = bool(
            target_app_key
            and target_app_key != "spotify"
            and any(_canonical_app_for_process_name(p) == target_app_key for _w, p in windows)
        )
        if not explicit_app_match:
            tab_fn = browser_tab_fn
            if tab_fn is None and enum_windows_fn is winapi.enumerate_windows:
                tab_fn = lambda q: switch_browser_tab_by_name(
                    q,
                    enum_windows_fn=enum_windows_fn,
                    proc_name_fn=proc_name_fn,
                    focus_fn=focus_fn,
                )
            if tab_fn is not None:
                tab_res = tab_fn(query)
                if tab_res is not None and tab_res.ok:
                    return tab_res

    if not windows:
        return DesktopActionResult(
            ok=False,
            summary="I couldn't find any open app windows to switch to.",
            detail="no switchable windows",
        )

    if query:
        q_norm = _norm_folder_token(query)
        target_app_key = normalize_app_key(query)
        scored: list[tuple[int, int, int, winapi.WindowInfo, str]] = []

        for idx, (win, pname) in enumerate(windows):
            canon = _canonical_app_for_process_name(pname)
            title_norm = _norm_folder_token(win.title)
            proc_stem_norm = _norm_folder_token(Path(pname).stem) if pname else ""
            # Prefer a non-foreground window when cycling among multiple windows of the same app
            same_as_fg = 1 if win.hwnd == fg_hwnd else 0

            rank: Optional[int] = None
            sim_pen = 0
            if target_app_key and canon == target_app_key:
                rank = 0
            elif q_norm and (title_norm == q_norm or (proc_stem_norm and proc_stem_norm == q_norm)):
                rank = 0
            elif q_norm and (q_norm in title_norm or (len(q_norm) >= 4 and proc_stem_norm and q_norm in proc_stem_norm)):
                rank = 1
            elif len(q_norm) >= 4:
                # Fuzzy match against title segments (e.g. "truck qa" -> "trackqa - Antigravity IDE")
                tokens = [
                    _norm_folder_token(seg)
                    for seg in re.split(r"[\s\-—–|:/\\]+", win.title)
                    if seg.strip()
                ]
                if proc_stem_norm:
                    tokens.append(proc_stem_norm)
                best_ratio = max((SequenceMatcher(None, q_norm, tok).ratio() for tok in tokens if tok), default=0.0)
                if best_ratio >= 0.72:
                    rank = 2
                    sim_pen = int(round((1.0 - best_ratio) * 1000))

            if rank is not None:
                scored.append((rank, same_as_fg, sim_pen + idx, win, pname))

        if not scored and q_norm in ("pro", "crow", "from", "home"):
            # Common Whisper phonetic slips for "Chrome" when no window title literally matches
            for idx, (win, pname) in enumerate(windows):
                if _canonical_app_for_process_name(pname) == "chrome":
                    same_as_fg = 1 if win.hwnd == fg_hwnd else 0
                    scored.append((2, same_as_fg, idx, win, pname))

        if not scored:
            return DesktopActionResult(
                ok=False,
                summary=f"I couldn't find an open window or browser tab matching '{query}'.",
                detail="target window not found",
            )
        scored.sort(key=lambda item: item[:3])
        chosen = (scored[0][3], scored[0][4])
    else:
        if len(windows) == 1:
            chosen = windows[0]
        else:
            fg_idx = next((i for i, (w, _p) in enumerate(windows) if w.hwnd == fg_hwnd), 0)
            if (direction or "next").lower() == "previous":
                next_idx = (fg_idx - 1) % len(windows)
            else:
                next_idx = (fg_idx + 1) % len(windows)
            chosen = windows[next_idx]

    win, pname = chosen
    focus_fn(win.hwnd)
    canon = _canonical_app_for_process_name(pname)
    proj_hint = _extract_project_hint_from_title(win.title, canon)
    label = _shorten_window_label(win.title, canon)
    return DesktopActionResult(
        ok=True,
        summary=f"Done! Switched to {label}.",
        detail=f"focused hwnd={win.hwnd} pid={win.pid}",
        resolved_path=proj_hint or None,
        app_canonical=canon,
    )


def switch_tab(
    direction: str = "next",
    tab_number: Optional[int] = None,
    fallback_app: str = "antigravity",
    project_hint: str = "",
    foreground_fn: Callable[[], Optional[winapi.WindowInfo]] = _get_foreground_window_info,
    window_finder: Callable[[str, str], Optional[winapi.WindowInfo]] = find_target_app_window,
    proc_name_fn: Callable[[int], str] = _default_proc_name_for_pid,
    focus_fn: Callable[[int], bool] = focus_window,
    key_combo_fn: Callable[[list[int]], bool] = _send_key_combo,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> DesktopActionResult:
    """Switch tabs in the active IDE or browser window (next/previous via Ctrl+PgDn/PgUp, or tab 1-9)."""
    target_win: Optional[winapi.WindowInfo] = None
    target_pname = ""

    fg = foreground_fn()
    if fg is not None and fg.hwnd and fg.pid != os.getpid():
        pname = proc_name_fn(fg.pid)
        is_shell = (
            (fg.class_name or "") in winapi.SHELL_AND_UWP_CLOAK_EXCLUDED_CLASSES
            or (pname in _PROTECTED_CLOSE_PROCESSES and not (pname == "explorer.exe" and fg.class_name == "CabinetWClass"))
        )
        if not is_shell and fg.title.strip():
            target_win = fg
            target_pname = pname

    if target_win is None:
        key = normalize_app_key(fallback_app) or "antigravity"
        target_win = window_finder(key, project_hint)
        if target_win is not None:
            target_pname = proc_name_fn(target_win.pid)
            focus_fn(target_win.hwnd)
            sleep_fn(0.2)

    if target_win is None:
        return DesktopActionResult(
            ok=False,
            summary="There is no active app window focused to switch tabs in.",
            detail="no active window",
        )

    canon = _canonical_app_for_process_name(target_pname)

    if tab_number is not None:
        num = int(tab_number)
        if num < 1 or num > 9:
            return DesktopActionResult(
                ok=False,
                summary="Please pick a tab number between 1 and 9.",
                detail="tab_number out of range",
            )
        # IDEs (Antigravity/VS Code) jump to editor tab N with Alt+N; browsers use Ctrl+N
        mod_vk = VK_MENU if canon in _IDE_APPS else VK_CONTROL
        if not key_combo_fn([mod_vk, ord(str(num))]):
            return DesktopActionResult(
                ok=False,
                summary="Couldn't switch to that tab (is the PC locked?).",
                detail="sendinput failed",
                app_canonical=canon,
            )
        return DesktopActionResult(
            ok=True,
            summary=f"Done! Switched to tab {num}.",
            detail=f"tab={num} hwnd={target_win.hwnd}",
            app_canonical=canon,
        )

    is_prev = (direction or "next").lower() == "previous"
    # Browsers use universal Ctrl+Tab / Ctrl+Shift+Tab (works even on web apps like Spotify/Docs/YouTube
    # that capture PageDown/PageUp!); IDEs (Antigravity/VS Code) use Ctrl+PgDn / Ctrl+PgUp.
    if target_pname in _BROWSER_PROCESS_NAMES:
        combo = [VK_CONTROL, VK_SHIFT, VK_TAB] if is_prev else [VK_CONTROL, VK_TAB]
    else:
        combo = [VK_CONTROL, VK_PRIOR if is_prev else VK_NEXT]
    if not key_combo_fn(combo):
        return DesktopActionResult(
            ok=False,
            summary="Couldn't switch tabs right now (is the PC locked?).",
            detail="sendinput failed",
            app_canonical=canon,
        )
    dir_label = "previous" if is_prev else "next"
    return DesktopActionResult(
        ok=True,
        summary=f"Done! Switched to the {dir_label} tab.",
        detail=f"direction={dir_label} hwnd={target_win.hwnd}",
        app_canonical=canon,
    )


def close_current_tab(
    fallback_app: str = "antigravity",
    project_hint: str = "",
    foreground_fn: Callable[[], Optional[winapi.WindowInfo]] = _get_foreground_window_info,
    window_finder: Callable[[str, str], Optional[winapi.WindowInfo]] = find_target_app_window,
    proc_name_fn: Callable[[int], str] = _default_proc_name_for_pid,
    focus_fn: Callable[[int], bool] = focus_window,
    key_combo_fn: Callable[[list[int]], bool] = _send_key_combo,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> DesktopActionResult:
    """Close the active tab cleanly via Ctrl+W in the currently focused user app window."""
    target_win: Optional[winapi.WindowInfo] = None
    target_pname = ""

    fg = foreground_fn()
    if fg is not None and fg.hwnd and fg.pid != os.getpid():
        pname = proc_name_fn(fg.pid)
        is_shell = (
            (fg.class_name or "") in winapi.SHELL_AND_UWP_CLOAK_EXCLUDED_CLASSES
            or (pname in _PROTECTED_CLOSE_PROCESSES and not (pname == "explorer.exe" and fg.class_name == "CabinetWClass"))
        )
        if not is_shell and fg.title.strip():
            target_win = fg
            target_pname = pname

    if target_win is None:
        key = normalize_app_key(fallback_app) or "antigravity"
        target_win = window_finder(key, project_hint)
        if target_win is not None:
            target_pname = proc_name_fn(target_win.pid)
            focus_fn(target_win.hwnd)
            sleep_fn(0.2)

    if target_win is None:
        return DesktopActionResult(
            ok=False,
            summary="There is no active app window focused to close a tab in.",
            detail="no active window",
        )

    canon = _canonical_app_for_process_name(target_pname)
    if not key_combo_fn([VK_CONTROL, ord("W")]):
        return DesktopActionResult(
            ok=False,
            summary="Couldn't close the current tab (is the PC locked?).",
            detail="sendinput failed",
            app_canonical=canon,
        )
    return DesktopActionResult(
        ok=True,
        summary="Done! Closed the current tab.",
        detail=f"ctrl+w hwnd={target_win.hwnd}",
        app_canonical=canon,
    )


def _focus_ai_chat_input(
    app_key: str,
    shortcut: str,
    key_combo_fn: Callable[[list[int]], bool],
    sleep_fn: Callable[[float], None],
) -> Optional[DesktopActionResult]:
    """Escape editor/terminal focus and idempotently focus the IDE's AI chat input box.

    Sends `Ctrl+1` (skip-shell escape from Integrated Terminal -> Editor Group 1),
    followed by `Ctrl+0` (Focus Primary Side Bar -> blurs code editor or chat box),
    then the AI chat shortcut (`Ctrl+L`) so:
    1. Cursor in a code file never gets pasted into the codebase.
    2. Cursor in the Integrated Terminal never swallows `Ctrl+0` or sends prompt text to shell.
    3. An already-focused AI chat panel is never toggled closed by `Ctrl+L`.
    """
    if app_key in _IDE_APPS:
        if not key_combo_fn([VK_CONTROL, ord("1")]):
            return DesktopActionResult(
                ok=False,
                summary="Couldn't leave the active pane to focus the AI chat panel (is the PC locked?).",
                detail="sendinput editor-group shortcut failed",
                app_canonical=app_key,
            )
        sleep_fn(0.12)
        if not key_combo_fn([VK_CONTROL, ord("0")]):
            return DesktopActionResult(
                ok=False,
                summary="Couldn't leave the code editor to focus the AI chat panel (is the PC locked?).",
                detail="sendinput sidebar shortcut failed",
                app_canonical=app_key,
            )
        sleep_fn(0.2)

    if not key_combo_fn(parse_shortcut_vks(shortcut)):
        return DesktopActionResult(
            ok=False,
            summary="Couldn't open or focus the AI chat panel (is the PC locked?).",
            detail="sendinput shortcut failed",
            app_canonical=app_key,
        )
    sleep_fn(0.5)
    return None


_CANONICAL_APP_LABELS: dict[str, str] = {
    "antigravity": "Antigravity",
    "vscode": "VS Code",
    "cursor": "Cursor",
    "windsurf": "Windsurf",
    "chrome": "Google Chrome",
    "edge": "Microsoft Edge",
    "firefox": "Firefox",
    "notepad": "Notepad",
    "terminal": "Windows Terminal",
    "explorer": "File Explorer",
    "spotify": "Spotify",
    "discord": "Discord",
}

_AI_CHAT_INPUT_NAMES: dict[str, tuple[str, ...]] = {
    "antigravity": ("Message input",),
    "cursor": ("Message input", "Chat Input"),
    "vscode": ("Chat Input", "Message input"),
    "windsurf": ("Chat Input", "Message input"),
}


@dataclass(frozen=True)
class AIChatBoxInfo:
    """Located UIA chat input control within a specific foreground IDE HWND."""

    hwnd: int
    name: str
    rect: tuple[int, int, int, int]
    has_focus: bool = False
    control_type: int = 0


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]


class _VARIANT_VAL(ctypes.Union):
    _fields_ = [
        ("i4_val", ctypes.c_long),
        ("ptr_val", ctypes.c_void_p),
    ]


class _VARIANT(ctypes.Structure):
    _fields_ = [
        ("vt", wintypes.WORD),
        ("wReserved1", wintypes.WORD),
        ("wReserved2", wintypes.WORD),
        ("wReserved3", wintypes.WORD),
        ("val", _VARIANT_VAL),
        ("pad_val", ctypes.c_void_p),
    ]


def _make_guid(guid_str: str) -> _GUID:
    return _GUID.from_buffer_copy(uuid.UUID(guid_str).bytes_le)


_CLSID_CUIAutomation = _make_guid("ff48dba4-60ef-4201-aa87-54103eef594e")
_IID_IUIAutomation = _make_guid("30cbe57d-d9d0-452a-ab13-7ac5ac4825ee")
_UIA_CONTROL_TYPE_PROPERTY_ID = 30003
_UIA_NAME_PROPERTY_ID = 30005
_UIA_VALUE_IS_READ_ONLY_PROPERTY_ID = 30046
_UIA_ARIA_ROLE_PROPERTY_ID = 30101
_UIA_TREESCOPE_DESCENDANTS = 4
_UIA_INVOKE_PATTERN_ID = 10000
_UIA_TOGGLE_PATTERN_ID = 10015
_UIA_CTRL_BUTTON = 50000
_UIA_CTRL_COMBOBOX = 50003
_UIA_CTRL_EDIT = 50004
_UIA_CTRL_TEXT = 50020
_UIA_CTRL_DOCUMENT = 50030
_UIA_CHAT_INPUT_CTRL_TYPES: frozenset[int] = frozenset({_UIA_CTRL_COMBOBOX, _UIA_CTRL_EDIT, _UIA_CTRL_DOCUMENT})
_UIA_PRIMARY_INPUT_CTRL_TYPES: frozenset[int] = frozenset({_UIA_CTRL_COMBOBOX, _UIA_CTRL_EDIT})
_VT_I4 = 3
_VT_BSTR = 8
_VT_BOOL = 11

_ole32 = ctypes.WinDLL("ole32", use_last_error=True)
_oleaut32 = ctypes.WinDLL("oleaut32", use_last_error=True)
_ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, wintypes.DWORD]
_ole32.CoInitializeEx.restype = ctypes.c_long
_ole32.CoUninitialize.argtypes = []
_ole32.CoUninitialize.restype = None
_ole32.CoCreateInstance.argtypes = [
    ctypes.POINTER(_GUID),
    ctypes.c_void_p,
    wintypes.DWORD,
    ctypes.POINTER(_GUID),
    ctypes.POINTER(ctypes.c_void_p),
]
_ole32.CoCreateInstance.restype = ctypes.c_long
_oleaut32.SysAllocString.argtypes = [wintypes.LPCWSTR]
_oleaut32.SysAllocString.restype = ctypes.c_void_p
_oleaut32.SysFreeString.argtypes = [ctypes.c_void_p]
_oleaut32.SysFreeString.restype = None
_oleaut32.VariantClear.argtypes = [ctypes.POINTER(_VARIANT)]
_oleaut32.VariantClear.restype = ctypes.c_long


def _uia_vt(obj: ctypes.c_void_p, idx: int, restype: object, *argtypes: object):
    vtbl = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    return ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)(vtbl[idx])


def _uia_release(obj: ctypes.c_void_p) -> None:
    if obj and obj.value:
        try:
            _uia_vt(obj, 2, wintypes.ULONG)(obj)
        except Exception:
            pass
        obj.value = None


def _uia_read_bstr_prop(elem: ctypes.c_void_p, vt_idx: int) -> str:
    bstr = ctypes.c_void_p()
    hr = int(_uia_vt(elem, vt_idx, ctypes.c_long, ctypes.POINTER(ctypes.c_void_p))(elem, ctypes.byref(bstr)))
    val = ctypes.wstring_at(bstr.value) if (hr >= 0 and bstr.value) else ""
    if bstr.value:
        _oleaut32.SysFreeString(bstr)
    return val


@contextlib.contextmanager
def _uia_session() -> Iterator[Optional[ctypes.c_void_p]]:
    """Open an apartment-threaded COM UIAutomation session and release cleanly."""
    co_hr = int(_ole32.CoInitializeEx(None, 2))
    uia = ctypes.c_void_p()
    try:
        if co_hr not in (0, 1, -2147417850):  # S_OK, S_FALSE, RPC_E_CHANGED_MODE
            yield None
            return
        hr = int(
            _ole32.CoCreateInstance(
                ctypes.byref(_CLSID_CUIAutomation),
                None,
                1,  # CLSCTX_INPROC_SERVER
                ctypes.byref(_IID_IUIAutomation),
                ctypes.byref(uia),
            )
        )
        if hr < 0 or not uia.value:
            yield None
            return
        yield uia
    finally:
        _uia_release(uia)
        if co_hr in (0, 1):
            _ole32.CoUninitialize()


def _inspect_uia_chat_candidate(
    item: ctypes.c_void_p,
    hwnd: int,
    win_rect: wintypes.RECT,
    has_win_rect: bool,
    fallback_name: str,
) -> Optional[AIChatBoxInfo]:
    """Extract AIChatBoxInfo if `item` is a visible, keyboard-focusable input box inside `hwnd`."""
    offscreen = wintypes.BOOL(0)
    _uia_vt(item, 38, ctypes.c_long, ctypes.POINTER(wintypes.BOOL))(item, ctypes.byref(offscreen))
    if offscreen.value:
        return None

    kb_focusable = wintypes.BOOL(0)
    _uia_vt(item, 27, ctypes.c_long, ctypes.POINTER(wintypes.BOOL))(item, ctypes.byref(kb_focusable))
    if not kb_focusable.value:
        return None

    ctrl_type = ctypes.c_int(0)
    _uia_vt(item, 21, ctypes.c_long, ctypes.POINTER(ctypes.c_int))(item, ctypes.byref(ctrl_type))
    if int(ctrl_type.value) not in _UIA_CHAT_INPUT_CTRL_TYPES:
        return None

    rect = wintypes.RECT()
    hr_r = int(_uia_vt(item, 43, ctypes.c_long, ctypes.POINTER(wintypes.RECT))(item, ctypes.byref(rect)))
    if hr_r < 0:
        return None
    width = int(rect.right) - int(rect.left)
    height = int(rect.bottom) - int(rect.top)
    if width < 40 or height < 16:
        return None
    if has_win_rect and (
        rect.left < win_rect.left - 24
        or rect.top < win_rect.top - 24
        or rect.right > win_rect.right + 24
        or rect.bottom > win_rect.bottom + 24
    ):
        return None

    has_focus = wintypes.BOOL(0)
    _uia_vt(item, 26, ctypes.c_long, ctypes.POINTER(wintypes.BOOL))(item, ctypes.byref(has_focus))
    return AIChatBoxInfo(
        hwnd=int(hwnd),
        name=_uia_read_bstr_prop(item, 23) or fallback_name,
        rect=(int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)),
        has_focus=bool(has_focus.value),
        control_type=int(ctrl_type.value),
    )


def _find_visible_uia_element_by_names(
    uia: ctypes.c_void_p,
    hwnd: int,
    candidate_names: tuple[str, ...],
    scope_root: Optional[ctypes.c_void_p] = None,
) -> tuple[ctypes.c_void_p, Optional[AIChatBoxInfo]]:
    """Locate a visible, keyboard-focusable chat input UIA element inside `hwnd` (never static Text nodes)."""
    win_rect = wintypes.RECT()
    has_win_rect = bool(_user32.GetWindowRect(hwnd, ctypes.byref(win_rect)))

    owns_root = scope_root is None
    if scope_root is not None and scope_root.value:
        root = scope_root
    else:
        root = ctypes.c_void_p()
        hr = int(_uia_vt(uia, 6, ctypes.c_long, wintypes.HWND, ctypes.POINTER(ctypes.c_void_p))(uia, hwnd, ctypes.byref(root)))
        if hr < 0 or not root.value:
            return ctypes.c_void_p(), None

    fallback_doc_elem = ctypes.c_void_p()
    fallback_doc_info: Optional[AIChatBoxInfo] = None

    try:
        for cand_name in candidate_names:
            bstr = _oleaut32.SysAllocString(cand_name)
            cond = ctypes.c_void_p()
            arr = ctypes.c_void_p()
            try:
                if not bstr:
                    continue
                var = _VARIANT(vt=_VT_BSTR, val=_VARIANT_VAL(ptr_val=bstr))
                hr_c = int(
                    _uia_vt(uia, 23, ctypes.c_long, ctypes.c_int, _VARIANT, ctypes.POINTER(ctypes.c_void_p))(
                        uia, _UIA_NAME_PROPERTY_ID, var, ctypes.byref(cond)
                    )
                )
                if hr_c < 0 or not cond.value:
                    continue
                hr_f = int(
                    _uia_vt(root, 6, ctypes.c_long, ctypes.c_int, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))(
                        root, _UIA_TREESCOPE_DESCENDANTS, cond, ctypes.byref(arr)
                    )
                )
                if hr_f < 0 or not arr.value:
                    continue
                length = ctypes.c_int(0)
                _uia_vt(arr, 3, ctypes.c_long, ctypes.POINTER(ctypes.c_int))(arr, ctypes.byref(length))
                for idx in range(max(0, int(length.value))):
                    item = ctypes.c_void_p()
                    _uia_vt(arr, 4, ctypes.c_long, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p))(
                        arr, idx, ctypes.byref(item)
                    )
                    if not item.value:
                        continue
                    keep_item = False
                    try:
                        info = _inspect_uia_chat_candidate(item, hwnd, win_rect, has_win_rect, cand_name)
                        if info is None:
                            continue
                        if info.control_type in _UIA_PRIMARY_INPUT_CTRL_TYPES:
                            keep_item = True
                            _uia_release(fallback_doc_elem)
                            return item, info
                        if fallback_doc_info is None:
                            keep_item = True
                            fallback_doc_elem = item
                            fallback_doc_info = info
                    finally:
                        if not keep_item:
                            _uia_release(item)
            finally:
                _uia_release(arr)
                _uia_release(cond)
                if bstr:
                    _oleaut32.SysFreeString(bstr)
    finally:
        if owns_root:
            _uia_release(root)

    if fallback_doc_info is not None:
        return fallback_doc_elem, fallback_doc_info
    _uia_release(fallback_doc_elem)
    return ctypes.c_void_p(), None


def _find_chat_input_inside_agent_pane(
    uia: ctypes.c_void_p,
    hwnd: int,
) -> tuple[ctypes.c_void_p, Optional[AIChatBoxInfo]]:
    """Fallback: scan inside Antigravity's open `'Agent'` pane for any visible focusable ComboBox or Edit."""
    win_rect = wintypes.RECT()
    has_win_rect = bool(_user32.GetWindowRect(hwnd, ctypes.byref(win_rect)))

    root = ctypes.c_void_p()
    hr = int(_uia_vt(uia, 6, ctypes.c_long, wintypes.HWND, ctypes.POINTER(ctypes.c_void_p))(uia, hwnd, ctypes.byref(root)))
    if hr < 0 or not root.value:
        return ctypes.c_void_p(), None

    bstr_agent = _oleaut32.SysAllocString("Agent")
    cond_agent = ctypes.c_void_p()
    pane = ctypes.c_void_p()
    try:
        if not bstr_agent:
            return ctypes.c_void_p(), None
        hr_c = int(
            _uia_vt(uia, 23, ctypes.c_long, ctypes.c_int, _VARIANT, ctypes.POINTER(ctypes.c_void_p))(
                uia,
                _UIA_NAME_PROPERTY_ID,
                _VARIANT(vt=_VT_BSTR, val=_VARIANT_VAL(ptr_val=bstr_agent)),
                ctypes.byref(cond_agent),
            )
        )
        if hr_c < 0 or not cond_agent.value:
            return ctypes.c_void_p(), None
        hr_p = int(
            _uia_vt(root, 5, ctypes.c_long, ctypes.c_int, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))(
                root, _UIA_TREESCOPE_DESCENDANTS, cond_agent, ctypes.byref(pane)
            )
        )
        if hr_p < 0 or not pane.value:
            return ctypes.c_void_p(), None

        for target_ct in (_UIA_CTRL_COMBOBOX, _UIA_CTRL_EDIT):
            cond_ct = ctypes.c_void_p()
            arr = ctypes.c_void_p()
            try:
                hr_ct = int(
                    _uia_vt(uia, 23, ctypes.c_long, ctypes.c_int, _VARIANT, ctypes.POINTER(ctypes.c_void_p))(
                        uia,
                        _UIA_CONTROL_TYPE_PROPERTY_ID,
                        _VARIANT(vt=_VT_I4, val=_VARIANT_VAL(i4_val=target_ct)),
                        ctypes.byref(cond_ct),
                    )
                )
                if hr_ct < 0 or not cond_ct.value:
                    continue
                hr_a = int(
                    _uia_vt(pane, 6, ctypes.c_long, ctypes.c_int, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))(
                        pane, _UIA_TREESCOPE_DESCENDANTS, cond_ct, ctypes.byref(arr)
                    )
                )
                if hr_a < 0 or not arr.value:
                    continue
                length = ctypes.c_int(0)
                _uia_vt(arr, 3, ctypes.c_long, ctypes.POINTER(ctypes.c_int))(arr, ctypes.byref(length))
                # Inspect bottom-most matching input control inside Agent pane (prompt input sits at bottom)
                for idx in range(max(0, int(length.value)) - 1, -1, -1):
                    item = ctypes.c_void_p()
                    _uia_vt(arr, 4, ctypes.c_long, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p))(
                        arr, idx, ctypes.byref(item)
                    )
                    if not item.value:
                        continue
                    keep_item = False
                    try:
                        info = _inspect_uia_chat_candidate(item, hwnd, win_rect, has_win_rect, "Agent input")
                        if info is not None:
                            keep_item = True
                            return item, info
                    finally:
                        if not keep_item:
                            _uia_release(item)
            finally:
                _uia_release(arr)
                _uia_release(cond_ct)
    finally:
        _uia_release(pane)
        _uia_release(cond_agent)
        if bstr_agent:
            _oleaut32.SysFreeString(bstr_agent)
        _uia_release(root)

    return ctypes.c_void_p(), None


def _antigravity_agent_toggle_state(hwnd: int) -> Optional[int]:
    """Read Antigravity titlebar `'Toggle Agent (Ctrl+Alt+B)'` UIA state (0=closed, 1=open)."""
    if not hwnd:
        return None
    with _uia_session() as uia:
        if uia is None:
            return None
        root = ctypes.c_void_p()
        hr = int(_uia_vt(uia, 6, ctypes.c_long, wintypes.HWND, ctypes.POINTER(ctypes.c_void_p))(uia, hwnd, ctypes.byref(root)))
        if hr < 0 or not root.value:
            return None
        try:
            for btn_name in ("Toggle Agent (Ctrl+Alt+B)", "Toggle Agent"):
                bstr = _oleaut32.SysAllocString(btn_name)
                cond = ctypes.c_void_p()
                el = ctypes.c_void_p()
                pat = ctypes.c_void_p()
                try:
                    if not bstr:
                        continue
                    hr_c = int(
                        _uia_vt(uia, 23, ctypes.c_long, ctypes.c_int, _VARIANT, ctypes.POINTER(ctypes.c_void_p))(
                            uia,
                            _UIA_NAME_PROPERTY_ID,
                            _VARIANT(vt=_VT_BSTR, val=_VARIANT_VAL(ptr_val=bstr)),
                            ctypes.byref(cond),
                        )
                    )
                    if hr_c < 0 or not cond.value:
                        continue
                    hr_e = int(
                        _uia_vt(root, 5, ctypes.c_long, ctypes.c_int, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))(
                            root, _UIA_TREESCOPE_DESCENDANTS, cond, ctypes.byref(el)
                        )
                    )
                    if hr_e < 0 or not el.value:
                        continue
                    hr_p = int(
                        _uia_vt(el, 16, ctypes.c_long, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p))(
                            el, _UIA_TOGGLE_PATTERN_ID, ctypes.byref(pat)
                        )
                    )
                    if hr_p >= 0 and pat.value:
                        st = ctypes.c_int(-1)
                        hr_s = int(_uia_vt(pat, 4, ctypes.c_long, ctypes.POINTER(ctypes.c_int))(pat, ctypes.byref(st)))
                        if hr_s >= 0 and st.value in (0, 1):
                            return int(st.value)
                finally:
                    _uia_release(pat)
                    _uia_release(el)
                    _uia_release(cond)
                    if bstr:
                        _oleaut32.SysFreeString(bstr)
        finally:
            _uia_release(root)
    return None


def locate_ai_chat_box(hwnd: int, app_key: str = "antigravity") -> Optional[AIChatBoxInfo]:
    """Locate the visible AI chat input element inside a top-level IDE window via Windows UIA."""
    if not hwnd or app_key not in _IDE_APPS:
        return None
    names = _AI_CHAT_INPUT_NAMES.get(app_key, ("Message input", "Chat Input"))
    with _uia_session() as uia:
        if uia is None:
            return None
        elem, info = _find_visible_uia_element_by_names(uia, hwnd, names)
        _uia_release(elem)
        if info is not None:
            return info
        if app_key == "antigravity":
            pane_el, pane_info = _find_chat_input_inside_agent_pane(uia, hwnd)
            _uia_release(pane_el)
            return pane_info
    return None


def _point_hits_window(x: int, y: int, hwnd: int) -> bool:
    """Confirm screen coordinate (x, y) visually lands on `hwnd` (not covered by another window)."""
    pt_hwnd = int(_user32.WindowFromPoint(wintypes.POINT(int(x), int(y))) or 0)
    if not pt_hwnd:
        return False
    if pt_hwnd == hwnd:
        return True
    root_hwnd = int(_user32.GetAncestor(pt_hwnd, _GA_ROOT) or 0)
    return root_hwnd == hwnd


def _click_screen_point_and_restore(
    x: int,
    y: int,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> bool:
    """Click (x, y) via Win32 SendInput and restore the user's previous cursor after Chrome/Electron handles it."""
    old_pos = wintypes.POINT()
    has_old = bool(_user32.GetCursorPos(ctypes.byref(old_pos)))
    vx = int(_user32.GetSystemMetrics(_SM_XVIRTUALSCREEN))
    vy = int(_user32.GetSystemMetrics(_SM_YVIRTUALSCREEN))
    vw = int(_user32.GetSystemMetrics(_SM_CXVIRTUALSCREEN)) or int(_user32.GetSystemMetrics(0)) or 1920
    vh = int(_user32.GetSystemMetrics(_SM_CYVIRTUALSCREEN)) or int(_user32.GetSystemMetrics(1)) or 1080
    abs_x = max(0, min(65535, int(((x - vx) + 0.5) * 65536.0 / vw)))
    abs_y = max(0, min(65535, int(((y - vy) + 0.5) * 65536.0 / vh)))
    move_flags = _MOUSEEVENTF_MOVE | _MOUSEEVENTF_ABSOLUTE | _MOUSEEVENTF_VIRTUALDESK

    _user32.SetCursorPos(int(x), int(y))
    sleep_fn(0.015)
    events: list[_INPUT] = []
    for dw_flags, dx, dy in (
        (move_flags, abs_x, abs_y),
        (_MOUSEEVENTF_LEFTDOWN, 0, 0),
        (_MOUSEEVENTF_LEFTUP, 0, 0),
    ):
        inp = _INPUT(type=INPUT_MOUSE)
        inp.union.mi = _MOUSEINPUT(dx=dx, dy=dy, mouseData=0, dwFlags=dw_flags, time=0, dwExtraInfo=0)
        events.append(inp)
    arr = (_INPUT * len(events))(*events)
    sent = int(_user32.SendInput(len(events), arr, ctypes.sizeof(_INPUT)))
    if has_old:
        # Let Windows/Electron finish dispatching mouse down+up before warping cursor back
        sleep_fn(0.035)
        _user32.SetCursorPos(old_pos.x, old_pos.y)
    return sent == len(events)


def _uia_element_or_ancestor_matches(
    uia: ctypes.c_void_p,
    elem: ctypes.c_void_p,
    target_pid: int,
    candidate_names: tuple[str, ...],
    max_depth: int = 3,
) -> bool:
    """Return True if `elem` or a direct UIA ControlView ancestor (<= `max_depth`) matches `candidate_names`."""
    if not elem or not elem.value:
        return False

    walker = ctypes.c_void_p()
    hr_w = int(_uia_vt(uia, 14, ctypes.c_long, ctypes.POINTER(ctypes.c_void_p))(uia, ctypes.byref(walker)))
    cur = elem
    owns_cur = False
    try:
        for _ in range(max_depth + 1):
            if not cur or not cur.value:
                break
            c_pid = ctypes.c_int(0)
            _uia_vt(cur, 20, ctypes.c_long, ctypes.POINTER(ctypes.c_int))(cur, ctypes.byref(c_pid))
            c_name = _uia_read_bstr_prop(cur, 23)
            if c_name in candidate_names and (not target_pid or int(c_pid.value) == target_pid):
                return True
            if hr_w < 0 or not walker.value:
                break
            nxt = ctypes.c_void_p()
            hr_p = int(
                _uia_vt(walker, 3, ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))(
                    walker, cur, ctypes.byref(nxt)
                )
            )
            if owns_cur:
                _uia_release(cur)
            if hr_p < 0 or not nxt.value:
                cur = ctypes.c_void_p()
                owns_cur = False
                break
            cur = nxt
            owns_cur = True
    finally:
        if owns_cur:
            _uia_release(cur)
        _uia_release(walker)
    return False


def _rects_overlap(a: tuple[int, int, int, int], b: tuple[int, int, int, int]) -> bool:
    """Return True when two screen rectangles have non-trivial overlap (handles scaled UIA jitter)."""
    left = max(a[0], b[0])
    top = max(a[1], b[1])
    right = min(a[2], b[2])
    bottom = min(a[3], b[3])
    return (right - left) >= 12 and (bottom - top) >= 10


def _uia_confirm_chat_box_focused(
    uia: ctypes.c_void_p,
    hwnd: int,
    target_pid: int,
    candidate_names: tuple[str, ...],
    target_rect: Optional[tuple[int, int, int, int]] = None,
) -> bool:
    """Verify UIA keyboard focus belongs to the AI chat input control inside `target_pid`."""
    focused = ctypes.c_void_p()
    hr = int(_uia_vt(uia, 8, ctypes.c_long, ctypes.POINTER(ctypes.c_void_p))(uia, ctypes.byref(focused)))
    if hr >= 0 and focused.value:
        try:
            if _uia_element_or_ancestor_matches(uia, focused, target_pid, candidate_names, max_depth=5):
                return True
            if target_rect is not None:
                f_pid = ctypes.c_int(0)
                _uia_vt(focused, 20, ctypes.c_long, ctypes.POINTER(ctypes.c_int))(focused, ctypes.byref(f_pid))
                f_ct = ctypes.c_int(0)
                _uia_vt(focused, 21, ctypes.c_long, ctypes.POINTER(ctypes.c_int))(focused, ctypes.byref(f_ct))
                f_rect = wintypes.RECT()
                hr_r = int(
                    _uia_vt(focused, 43, ctypes.c_long, ctypes.POINTER(wintypes.RECT))(focused, ctypes.byref(f_rect))
                )
                if (
                    (not target_pid or int(f_pid.value) == target_pid)
                    and int(f_ct.value) in _UIA_CHAT_INPUT_CTRL_TYPES
                    and hr_r >= 0
                    and _rects_overlap((f_rect.left, f_rect.top, f_rect.right, f_rect.bottom), target_rect)
                ):
                    return True
        finally:
            _uia_release(focused)

    # Fallback check directly against the target box's CurrentHasKeyboardFocus property
    elem, info = _find_visible_uia_element_by_names(uia, hwnd, candidate_names)
    _uia_release(elem)
    if info is not None and info.has_focus:
        return True
    pane_el, pane_info = _find_chat_input_inside_agent_pane(uia, hwnd)
    _uia_release(pane_el)
    return bool(pane_info is not None and pane_info.has_focus)


def focus_ai_chat_box(
    hwnd: int,
    box: AIChatBoxInfo,
    app_key: str = "antigravity",
    sleep_fn: Callable[[float], None] = time.sleep,
) -> bool:
    """Verify the target chat box is unoccluded, click & SetFocus into it, and confirm UIA focus."""
    if not hwnd or not box.rect:
        return False
    fg_hwnd = int(_user32.GetForegroundWindow() or 0)
    if fg_hwnd != hwnd:
        return False

    pid_val = wintypes.DWORD(0)
    _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid_val))
    target_pid = int(pid_val.value or 0)

    left, top, right, bottom = box.rect
    width = max(1, right - left)
    click_y = (top + bottom) // 2
    candidate_xs = [
        left + max(18, width // 3),
        left + max(18, width // 2),
        left + max(18, width // 4),
    ]

    names = _AI_CHAT_INPUT_NAMES.get(app_key, (box.name,) if box.name else ("Message input", "Chat Input"))
    if box.name and box.name not in names:
        names = (box.name,) + names

    with _uia_session() as uia:
        if uia is None:
            return False

        chosen_x: Optional[int] = None
        for cx in candidate_xs:
            if not _point_hits_window(cx, click_y, hwnd):
                continue
            pt_elem = ctypes.c_void_p()
            hr_pt = int(
                _uia_vt(uia, 7, ctypes.c_long, wintypes.POINT, ctypes.POINTER(ctypes.c_void_p))(
                    uia, wintypes.POINT(cx, click_y), ctypes.byref(pt_elem)
                )
            )
            if hr_pt < 0 or not pt_elem.value:
                continue
            ok_pt = False
            try:
                if _uia_element_or_ancestor_matches(uia, pt_elem, target_pid, names, max_depth=5):
                    ok_pt = True
                else:
                    pt_pid = ctypes.c_int(0)
                    _uia_vt(pt_elem, 20, ctypes.c_long, ctypes.POINTER(ctypes.c_int))(pt_elem, ctypes.byref(pt_pid))
                    pt_ct = ctypes.c_int(0)
                    _uia_vt(pt_elem, 21, ctypes.c_long, ctypes.POINTER(ctypes.c_int))(pt_elem, ctypes.byref(pt_ct))
                    pt_name = _uia_read_bstr_prop(pt_elem, 23)
                    pt_rect = wintypes.RECT()
                    hr_pr = int(
                        _uia_vt(pt_elem, 43, ctypes.c_long, ctypes.POINTER(wintypes.RECT))(
                            pt_elem, ctypes.byref(pt_rect)
                        )
                    )
                    if not target_pid or int(pt_pid.value) == target_pid:
                        if int(pt_ct.value) == _UIA_CTRL_TEXT or not pt_name:
                            ok_pt = True
                        elif hr_pr >= 0 and _rects_overlap((pt_rect.left, pt_rect.top, pt_rect.right, pt_rect.bottom), box.rect):
                            ok_pt = True
            finally:
                _uia_release(pt_elem)
            if ok_pt:
                chosen_x = cx
                break

        if chosen_x is None:
            return False

        for attempt in range(2):
            if int(_user32.GetForegroundWindow() or 0) != hwnd:
                return False
            elem, _ = _find_visible_uia_element_by_names(uia, hwnd, names)
            if not elem.value and app_key == "antigravity":
                elem, _ = _find_chat_input_inside_agent_pane(uia, hwnd)
            if elem.value:
                try:
                    _uia_vt(elem, 3, ctypes.c_long)(elem)  # IUIAutomationElement::SetFocus
                finally:
                    _uia_release(elem)
                sleep_fn(0.03)
            if not _click_screen_point_and_restore(chosen_x, click_y, sleep_fn=sleep_fn):
                return False
            sleep_fn(0.14 if attempt == 0 else 0.2)
            if _uia_confirm_chat_box_focused(uia, hwnd, target_pid, names, target_rect=box.rect):
                return True

    return False


def _human_foreground_label(canon: str, pname: str, title: str = "") -> str:
    """Return a clean human/TTS-friendly label describing the currently focused window."""
    if canon and canon in _CANONICAL_APP_LABELS:
        return _CANONICAL_APP_LABELS[canon]
    if pname:
        stem = Path(pname).stem.strip()
        if stem:
            return stem.replace("-", " ").replace("_", " ").title()
    clean_title = (title or "").strip()
    if clean_title:
        return clean_title[:40]
    return "another window"


def _poll_located_ai_chat_box(
    target_hwnd: int,
    app_key: str,
    target_label: str,
    attempts: int,
    interval_sec: float,
    foreground_fn: Callable[[], Optional[winapi.WindowInfo]],
    chat_locator_fn: Callable[[int, str], Optional[AIChatBoxInfo]],
    sleep_fn: Callable[[float], None],
) -> tuple[Optional[DesktopActionResult], Optional[AIChatBoxInfo]]:
    """Poll UIA for the AI chat input box while verifying `target_hwnd` keeps foreground focus."""
    for idx in range(max(1, attempts)):
        fg_cur = foreground_fn()
        if fg_cur is None or int(fg_cur.hwnd) != target_hwnd:
            return (
                DesktopActionResult(
                    ok=False,
                    summary=f"Focus moved away from {target_label}, so I cancelled safely.",
                    detail=f"foreground_changed_during_poll expected={target_hwnd}",
                    app_canonical=app_key,
                ),
                None,
            )
        found = chat_locator_fn(target_hwnd, app_key)
        if found is not None:
            return None, found
        if idx + 1 < attempts:
            sleep_fn(interval_sec)
    return None, None


def _ensure_foreground_ide_chat_focused(
    app_name: str,
    shortcut: str,
    allow_open_shortcut: bool,
    foreground_fn: Callable[[], Optional[winapi.WindowInfo]],
    proc_name_fn: Callable[[int], str],
    key_combo_fn: Callable[[list[int]], bool],
    sleep_fn: Callable[[float], None],
    chat_locator_fn: Callable[[int, str], Optional[AIChatBoxInfo]],
    chat_focus_fn: Callable[[int, AIChatBoxInfo, str], bool],
    panel_toggle_state_fn: Callable[[int], Optional[int]] = _antigravity_agent_toggle_state,
) -> tuple[Optional[DesktopActionResult], Optional[int], Optional[AIChatBoxInfo], str]:
    """Strictly validate foreground IDE ownership and locate + focus its live AI chat input box."""
    key = normalize_app_key(app_name) or "antigravity"
    if key not in _IDE_APPS:
        bad_label = _human_foreground_label(key, "")
        return (
            DesktopActionResult(
                ok=False,
                summary=f"AI chat panel typing is only supported in Antigravity or another code IDE, not {bad_label}.",
                detail="unsupported_chat_app",
                app_canonical=key,
            ),
            None,
            None,
            key,
        )

    target_label = "Antigravity" if key == "antigravity" else _CANONICAL_APP_LABELS.get(key, key.title())
    fg = foreground_fn()
    if fg is None or not fg.hwnd or fg.pid == os.getpid() or not (fg.title or "").strip():
        return (
            DesktopActionResult(
                ok=False,
                summary=f"No {target_label} window is currently focused on your screen. Click your {target_label} window first.",
                detail="no_foreground_ide",
                app_canonical=key,
            ),
            None,
            None,
            key,
        )

    cls = fg.class_name or ""
    pname = proc_name_fn(fg.pid)
    is_shell = (
        cls in winapi.SHELL_AND_UWP_CLOAK_EXCLUDED_CLASSES
        or (pname in _PROTECTED_CLOSE_PROCESSES and not (pname == "explorer.exe" and cls == "CabinetWClass"))
    )
    if is_shell:
        return (
            DesktopActionResult(
                ok=False,
                summary=f"No {target_label} window is currently focused on your screen. Click your {target_label} window first.",
                detail=f"shell_foreground hwnd={fg.hwnd}",
                app_canonical=key,
            ),
            None,
            None,
            key,
        )

    fg_canon = _canonical_app_for_process_name(pname)
    if fg_canon != key:
        fg_label = _human_foreground_label(fg_canon, pname, fg.title)
        return (
            DesktopActionResult(
                ok=False,
                summary=f"Rejected because {fg_label} is currently focused, not {target_label}. Switch to your {target_label} window first.",
                detail=f"foreground_mismatch hwnd={fg.hwnd} proc={pname or '?'} fg_canon={fg_canon or '?'} expected={key}",
                app_canonical=key,
            ),
            None,
            None,
            key,
        )

    target_hwnd = int(fg.hwnd)
    box = chat_locator_fn(target_hwnd, key)
    if box is None:
        if not allow_open_shortcut:
            return (
                DesktopActionResult(
                    ok=False,
                    summary=f"I couldn't find an open AI chat panel in this {target_label} window. Ask me to open the AI chat panel first.",
                    detail=f"chat_box_not_visible hwnd={target_hwnd}",
                    app_canonical=key,
                ),
                None,
                None,
                key,
            )

        # If Antigravity's Agent side panel toggle is explicitly OFF (0), Ctrl+Alt+B opens it
        # reliably regardless of cursor location (editor, terminal, explorer, diff view).
        if key == "antigravity" and panel_toggle_state_fn(target_hwnd) == 0:
            if not key_combo_fn([VK_CONTROL, VK_MENU, ord("B")]):
                return (
                    DesktopActionResult(
                        ok=False,
                        summary=f"Couldn't open the Agent panel in {target_label} (is the PC locked?).",
                        detail="sendinput toggle_agent failed",
                        app_canonical=key,
                    ),
                    None,
                    None,
                    key,
                )
            sleep_fn(0.45)
            poll_err, box = _poll_located_ai_chat_box(
                target_hwnd, key, target_label, 3, 0.35, foreground_fn, chat_locator_fn, sleep_fn
            )
            if poll_err is not None:
                return poll_err, None, None, key

        if box is None:
            focus_err = _focus_ai_chat_input(key, shortcut, key_combo_fn, sleep_fn)
            if focus_err is not None:
                return focus_err, None, None, key

            poll_err, box = _poll_located_ai_chat_box(
                target_hwnd, key, target_label, 3, 0.25, foreground_fn, chat_locator_fn, sleep_fn
            )
            if poll_err is not None:
                return poll_err, None, None, key

    if box is None:
        return (
            DesktopActionResult(
                ok=False,
                summary=f"I couldn't locate the AI chat input box in the current {target_label} window, so I didn't type anything to keep your files safe.",
                detail=f"chat_box_not_found hwnd={target_hwnd}",
                app_canonical=key,
            ),
            None,
            None,
            key,
        )

    fg_now = foreground_fn()
    if fg_now is None or int(fg_now.hwnd) != target_hwnd:
        return (
            DesktopActionResult(
                ok=False,
                summary=f"Focus moved away from {target_label}, so I cancelled safely.",
                detail=f"foreground_lost_before_box_focus expected={target_hwnd}",
                app_canonical=key,
            ),
            None,
            None,
            key,
        )

    if not box.has_focus:
        if not chat_focus_fn(target_hwnd, box, key):
            return (
                DesktopActionResult(
                    ok=False,
                    summary=f"I found {target_label}'s AI chat panel, but couldn't safely focus its input box, so I didn't paste into your files.",
                    detail=f"chat_box_focus_failed hwnd={target_hwnd} box={box.name!r}",
                    app_canonical=key,
                ),
                None,
                None,
                key,
            )

    return None, target_hwnd, box, key


def open_ai_chat_panel(
    app_name: str = "antigravity",
    project_hint: str = "",
    shortcut: str = "ctrl+l",
    window_finder: Callable[[str, str], Optional[winapi.WindowInfo]] = find_target_app_window,
    focus_fn: Callable[[int], bool] = focus_window,
    key_combo_fn: Callable[[list[int]], bool] = _send_key_combo,
    sleep_fn: Callable[[float], None] = time.sleep,
    foreground_fn: Callable[[], Optional[winapi.WindowInfo]] = _get_foreground_window_info,
    proc_name_fn: Callable[[int], str] = _default_proc_name_for_pid,
    chat_locator_fn: Callable[[int, str], Optional[AIChatBoxInfo]] = locate_ai_chat_box,
    chat_focus_fn: Callable[[int, AIChatBoxInfo, str], bool] = focus_ai_chat_box,
    panel_toggle_state_fn: Callable[[int], Optional[int]] = _antigravity_agent_toggle_state,
) -> DesktopActionResult:
    """Strictly verify the active window is the target IDE, then locate and focus its AI chat panel."""
    del project_hint, window_finder, focus_fn
    err, target_hwnd, _box, key = _ensure_foreground_ide_chat_focused(
        app_name=app_name,
        shortcut=shortcut,
        allow_open_shortcut=True,
        foreground_fn=foreground_fn,
        proc_name_fn=proc_name_fn,
        key_combo_fn=key_combo_fn,
        sleep_fn=sleep_fn,
        chat_locator_fn=chat_locator_fn,
        chat_focus_fn=chat_focus_fn,
        panel_toggle_state_fn=panel_toggle_state_fn,
    )
    if err is not None or target_hwnd is None:
        return err  # type: ignore[return-value]

    label = "Antigravity" if key == "antigravity" else _CANONICAL_APP_LABELS.get(key, key.title())
    return DesktopActionResult(
        ok=True,
        summary=f"Done! The chat panel is focused in {label}. Ready for your prompt.",
        detail=f"focused hwnd={target_hwnd}, shortcut={shortcut}",
        app_canonical=key,
    )


def send_prompt_to_ai_chat(
    prompt_text: str,
    app_name: str = "antigravity",
    project_hint: str = "",
    shortcut: str = "ctrl+l",
    submit: bool = True,
    open_panel: bool = True,
    window_finder: Callable[[str, str], Optional[winapi.WindowInfo]] = find_target_app_window,
    focus_fn: Callable[[int], bool] = focus_window,
    clipboard_fn: Callable[[str], bool] = _set_clipboard_unicode_text,
    key_combo_fn: Callable[[list[int]], bool] = _send_key_combo,
    sleep_fn: Callable[[float], None] = time.sleep,
    foreground_fn: Callable[[], Optional[winapi.WindowInfo]] = _get_foreground_window_info,
    proc_name_fn: Callable[[int], str] = _default_proc_name_for_pid,
    chat_locator_fn: Callable[[int, str], Optional[AIChatBoxInfo]] = locate_ai_chat_box,
    chat_focus_fn: Callable[[int, AIChatBoxInfo, str], bool] = focus_ai_chat_box,
    panel_toggle_state_fn: Callable[[int], Optional[int]] = _antigravity_agent_toggle_state,
) -> DesktopActionResult:
    """Strictly validate foreground IDE, locate and focus its AI chat input box, paste prompt, and submit."""
    clean_prompt = (prompt_text or "").strip()
    if not clean_prompt:
        return DesktopActionResult(ok=False, summary="You didn't give me a prompt to type yet.")

    del project_hint, window_finder, focus_fn
    err, target_hwnd, _box, key = _ensure_foreground_ide_chat_focused(
        app_name=app_name,
        shortcut=shortcut,
        allow_open_shortcut=open_panel,
        foreground_fn=foreground_fn,
        proc_name_fn=proc_name_fn,
        key_combo_fn=key_combo_fn,
        sleep_fn=sleep_fn,
        chat_locator_fn=chat_locator_fn,
        chat_focus_fn=chat_focus_fn,
        panel_toggle_state_fn=panel_toggle_state_fn,
    )
    if err is not None or target_hwnd is None:
        return err  # type: ignore[return-value]

    label = "Antigravity" if key == "antigravity" else _CANONICAL_APP_LABELS.get(key, key.title())

    fg_pre = foreground_fn()
    if fg_pre is None or int(fg_pre.hwnd) != target_hwnd:
        return DesktopActionResult(
            ok=False,
            summary=f"Your active window switched away from {label} before I copied your prompt, so I cancelled safely.",
            detail=f"foreground_changed_pre_clipboard expected={target_hwnd}",
            app_canonical=key,
        )

    if not clipboard_fn(clean_prompt):
        return DesktopActionResult(
            ok=False,
            summary="Couldn't copy your prompt to the Windows clipboard.",
            detail="clipboard failed",
            app_canonical=key,
        )

    fg_paste = foreground_fn()
    if fg_paste is None or int(fg_paste.hwnd) != target_hwnd:
        return DesktopActionResult(
            ok=False,
            summary=f"Your active window switched away from {label} before pasting, so I cancelled safely.",
            detail=f"foreground_changed_pre_paste expected={target_hwnd}",
            app_canonical=key,
        )

    if not key_combo_fn([VK_CONTROL, ord("V")]):
        return DesktopActionResult(
            ok=False,
            summary="Couldn't paste your prompt into the AI chat box.",
            detail="paste failed",
            app_canonical=key,
        )

    if submit:
        sleep_fn(0.2)
        fg_submit = foreground_fn()
        if fg_submit is None or int(fg_submit.hwnd) != target_hwnd:
            return DesktopActionResult(
                ok=False,
                summary=f"Pasted your prompt, then stopped before pressing Enter because focus left {label}.",
                detail=f"foreground_changed_pre_submit expected={target_hwnd}",
                app_canonical=key,
            )
        key_combo_fn([VK_RETURN])

    return DesktopActionResult(
        ok=True,
        summary=f"Done! I sent your prompt to {label}'s chat panel.",
        detail=f"focused hwnd={target_hwnd}, chars={len(clean_prompt)}, open_panel={open_panel}",
        app_canonical=key,
    )


# --- Unlimited Website Launcher (Explicit URL / Shortcuts / Multi-TLD DNS / Google Search Fallback) ---

_KNOWN_WEBSITE_URLS: dict[str, tuple[str, str]] = {
    "youtube": ("https://www.youtube.com", "YouTube"),
    "yt": ("https://www.youtube.com", "YouTube"),
    "youtube music": ("https://music.youtube.com", "YouTube Music"),
    "spotify": ("https://open.spotify.com", "Spotify"),
    "tiktok": ("https://www.tiktok.com", "TikTok"),
    "tik tok": ("https://www.tiktok.com", "TikTok"),
    "github": ("https://github.com", "GitHub"),
    "git hub": ("https://github.com", "GitHub"),
    "onlinejobs": ("https://www.onlinejobs.ph", "OnlineJobs.ph"),
    "online jobs": ("https://www.onlinejobs.ph", "OnlineJobs.ph"),
    "onlinejobs.ph": ("https://www.onlinejobs.ph", "OnlineJobs.ph"),
    "olj": ("https://www.onlinejobs.ph", "OnlineJobs.ph"),
    "facebook": ("https://www.facebook.com", "Facebook"),
    "fb": ("https://www.facebook.com", "Facebook"),
    "messenger": ("https://www.messenger.com", "Messenger"),
    "instagram": ("https://www.instagram.com", "Instagram"),
    "ig": ("https://www.instagram.com", "Instagram"),
    "twitter": ("https://x.com", "X"),
    "x": ("https://x.com", "X"),
    "gmail": ("https://mail.google.com", "Gmail"),
    "google": ("https://www.google.com", "Google"),
    "google drive": ("https://drive.google.com", "Google Drive"),
    "drive": ("https://drive.google.com", "Google Drive"),
    "google docs": ("https://docs.google.com", "Google Docs"),
    "google sheets": ("https://sheets.google.com", "Google Sheets"),
    "google calendar": ("https://calendar.google.com", "Google Calendar"),
    "google maps": ("https://maps.google.com", "Google Maps"),
    "google translate": ("https://translate.google.com", "Google Translate"),
    "chatgpt": ("https://chatgpt.com", "ChatGPT"),
    "chat gpt": ("https://chatgpt.com", "ChatGPT"),
    "claude": ("https://claude.ai", "Claude"),
    "gemini": ("https://gemini.google.com", "Gemini"),
    "netflix": ("https://www.netflix.com", "Netflix"),
    "reddit": ("https://www.reddit.com", "Reddit"),
    "linkedin": ("https://www.linkedin.com", "LinkedIn"),
    "linked in": ("https://www.linkedin.com", "LinkedIn"),
    "shopee": ("https://shopee.ph", "Shopee"),
    "lazada": ("https://www.lazada.com.ph", "Lazada"),
    "jobstreet": ("https://ph.jobstreet.com", "JobStreet"),
    "job street": ("https://ph.jobstreet.com", "JobStreet"),
    "indeed": ("https://ph.indeed.com", "Indeed"),
    "upwork": ("https://www.upwork.com", "Upwork"),
    "fiverr": ("https://www.fiverr.com", "Fiverr"),
    "canva": ("https://www.canva.com", "Canva"),
    "figma": ("https://www.figma.com", "Figma"),
    "notion": ("https://www.notion.so", "Notion"),
    "twitch": ("https://www.twitch.tv", "Twitch"),
    "wikipedia": ("https://www.wikipedia.org", "Wikipedia"),
    "stackoverflow": ("https://stackoverflow.com", "Stack Overflow"),
    "stack overflow": ("https://stackoverflow.com", "Stack Overflow"),
    "vercel": ("https://vercel.com", "Vercel"),
    "supabase": ("https://supabase.com", "Supabase"),
    "cloudflare": ("https://dash.cloudflare.com", "Cloudflare"),
    "amazon": ("https://www.amazon.com", "Amazon"),
    "w3schools": ("https://www.w3schools.com", "W3Schools"),
    "soundcloud": ("https://soundcloud.com", "SoundCloud"),
    "whatsapp": ("https://web.whatsapp.com", "WhatsApp Web"),
    "pinterest": ("https://www.pinterest.com", "Pinterest"),
    "quora": ("https://www.quora.com", "Quora"),
    "medium": ("https://medium.com", "Medium"),
    "udemy": ("https://www.udemy.com", "Udemy"),
    "coursera": ("https://www.coursera.org", "Coursera"),
    "bilibili": ("https://www.bilibili.tv", "Bilibili"),
    "crunchyroll": ("https://www.crunchyroll.com", "Crunchyroll"),
    "imdb": ("https://www.imdb.com", "IMDb"),
    "discord web": ("https://discord.com/app", "Discord"),
    "perplexity": ("https://www.perplexity.ai", "Perplexity"),
    "deepseek": ("https://chat.deepseek.com", "DeepSeek"),
    "devdocs": ("https://devdocs.io", "DevDocs"),
    "pypi": ("https://pypi.org", "PyPI"),
    "npm": ("https://www.npmjs.com", "npm"),
    "npmjs": ("https://www.npmjs.com", "npm"),
    "huggingface": ("https://huggingface.co", "Hugging Face"),
    "gcash": ("https://www.gcash.com", "GCash"),
}

_PROBE_TLDS: tuple[str, ...] = (
    ".com",
    ".org",
    ".io",
    ".ai",
    ".net",
    ".app",
    ".dev",
    ".tv",
    ".co",
    ".gg",
    ".ph",
    ".com.ph",
)

# Well-known wildcard & domain-for-sale parking IPs (dotPH, Afternic/GoDaddy, Namecheap)
# so blind multi-TLD probing never opens a parked "buy this domain" page instead of the real site/search.
_KNOWN_PARKING_IPS: frozenset[str] = frozenset(
    {
        "162.4.84.242",
        "15.197.148.33",
        "3.33.130.190",
        "15.197.142.173",
        "3.33.152.147",
        "192.64.119.183",
        "166.117.53.61",
        "99.83.224.181",
    }
)

_COMMON_SPOKEN_TLDS: frozenset[str] = frozenset(
    {
        "com", "ph", "org", "net", "io", "ai", "app", "dev", "tv", "co", "gg", "me",
        "edu", "gov", "xyz", "site", "online", "store", "tech", "live", "info", "biz",
        "to", "cc", "sh", "so", "ly", "us", "uk", "jp", "kr", "si", "pro",
    }
)

_HOSTNAME_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$", re.IGNORECASE)
_DOMAIN_WITH_PATH_RE = re.compile(
    r"^(?:https?://)?([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+)(/[^\s\"'<>]*)?$",
    re.IGNORECASE,
)
_SPOKEN_DOT_RE = re.compile(r"\s+\bdot\b\s+", re.IGNORECASE)


def is_known_website_name(raw: str) -> bool:
    """Return True if `raw` matches a known website shortcut or explicit dotted domain."""
    cleaned = _normalize_spoken_website_text(raw)
    if not cleaned:
        return False
    if cleaned in _KNOWN_WEBSITE_URLS or cleaned.replace(" ", "") in _KNOWN_WEBSITE_URLS:
        return True
    m = _DOMAIN_WITH_PATH_RE.match(cleaned.replace(" ", ""))
    if m and _is_safe_public_hostname(m.group(1)):
        tld = m.group(1).rsplit(".", 1)[-1].lower()
        return len(tld) >= 2 and tld.isalpha()
    return False


def _normalize_spoken_website_text(raw: str) -> str:
    """Normalize spoken phrases like 'online jobs dot ph' or 'www.github.com' cleanly."""
    text = (raw or "").strip().strip("\"'`.,!? ")
    text = re.sub(r"^(?:https?://)?(?:www\.)?", "", text, flags=re.IGNORECASE)
    text = re.sub(r"\s+(?:website|site|page|web\s*app|on\s+chrome|in\s+chrome|sa\s+chrome)$", "", text, flags=re.IGNORECASE)
    text = text.strip(" .,:;!?")
    if not text:
        return ""
    if _SPOKEN_DOT_RE.search(text):
        # Convert "online jobs dot ph" -> "onlinejobs.ph" when right side starts with a TLD/label
        parts = _SPOKEN_DOT_RE.split(text)
        if len(parts) >= 2:
            tail_words = parts[-1].strip().split()
            if tail_words and tail_words[0].lower() in _COMMON_SPOKEN_TLDS:
                joined = ".".join(re.sub(r"\s+", "", p.strip()) for p in parts if p.strip())
                return joined.lower()
    return re.sub(r"\s+", " ", text).strip().lower()


def _is_safe_public_hostname(host: str) -> bool:
    """Verify `host` is a valid public RFC hostname (blocks localhost, IPs, control chars)."""
    clean = (host or "").strip().lower().rstrip(".")
    if not clean or len(clean) > 253 or "." not in clean:
        return False
    if clean in ("localhost", "localhost.localdomain") or clean.endswith(".local"):
        return False
    try:
        ipaddress.ip_address(clean)
        return False
    except ValueError:
        pass
    labels = clean.split(".")
    if len(labels) < 2:
        return False
    tld = labels[-1]
    if len(tld) < 2 or not tld.isalpha():
        return False
    return all(bool(_HOSTNAME_LABEL_RE.match(lbl)) for lbl in labels)


def _default_dns_resolves(host: str) -> bool:
    """Return True if `host` resolves in DNS to a live (non-parked) public address."""
    if not _is_safe_public_hostname(host):
        return False
    try:
        infos = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
        ips = {str(info[4][0]) for info in infos if info and info[4]}
        if not ips or ips.issubset(_KNOWN_PARKING_IPS):
            return False
        return True
    except OSError:
        return False


def _probe_existing_domain(
    slug: str,
    dns_check_fn: Callable[[str], bool],
) -> Optional[str]:
    """Probe common TLDs in parallel for `slug` and return the highest-priority existing domain."""
    clean_slug = re.sub(r"[^a-z0-9-]", "", (slug or "").lower()).strip("-")
    if len(clean_slug) < 2 or len(clean_slug) > 48:
        return None
    candidates = [f"{clean_slug}{tld}" for tld in _PROBE_TLDS]

    # Sequential fast path when a custom/mocked dns_check_fn is injected (deterministic in tests)
    if dns_check_fn is not _default_dns_resolves:
        for host in candidates:
            if dns_check_fn(host):
                return host
        return None

    hits: dict[int, str] = {}
    pool = ThreadPoolExecutor(max_workers=8)
    try:
        fut_to_idx = {pool.submit(dns_check_fn, host): (idx, host) for idx, host in enumerate(candidates)}
        try:
            for fut in as_completed(fut_to_idx, timeout=1.4):
                idx, host = fut_to_idx[fut]
                try:
                    if fut.result():
                        hits[idx] = host
                        if idx == 0:
                            break
                except Exception:
                    continue
        except TimeoutError:
            pass
    finally:
        pool.shutdown(wait=False, cancel_futures=True)

    if not hits:
        return None
    return hits[min(hits.keys())]


def resolve_website_url(
    query: str,
    dns_check_fn: Callable[[str], bool] = _default_dns_resolves,
    force_search: bool = False,
) -> tuple[str, str, str]:
    """Resolve ANY spoken website name or domain into a safe `https://` URL.

    Returns `(url, display_label, mode)` where `mode` is one of:
    - `"shortcut"` (0ms popular site map, e.g., Spotify -> https://open.spotify.com)
    - `"direct"` (explicit domain verified via DNS, e.g., onlinejobs.ph)
    - `"dns_resolved"` (unlimited multi-TLD DNS probe, e.g., w3schools -> w3schools.com)
    - `"google_search"` (safe Google Search fallback when no exact domain matches)
    """
    raw_clean = (query or "").strip().strip("\"'`.,!? ")
    if not raw_clean:
        return "https://www.google.com", "Google", "shortcut"

    # Reject dangerous schemes, localhost, and raw IP literals immediately
    if re.match(r"^(?:javascript|file|data|vbscript|about|chrome):", raw_clean, re.IGNORECASE):
        safe_q = re.sub(r"^[a-z]+:", "", raw_clean, flags=re.IGNORECASE).strip() or "search"
        return f"https://www.google.com/search?q={quote_plus(safe_q)}", safe_q, "google_search"
    host_only = re.sub(r"^https?://", "", raw_clean, flags=re.IGNORECASE).split("/", 1)[0].split(":", 1)[0].strip().lower()
    if host_only in ("localhost", "localhost.localdomain") or host_only.endswith(".local"):
        return f"https://www.google.com/search?q={quote_plus(raw_clean)}", raw_clean, "google_search"
    try:
        ipaddress.ip_address(host_only)
        return f"https://www.google.com/search?q={quote_plus(raw_clean)}", raw_clean, "google_search"
    except ValueError:
        pass

    if force_search:
        return f"https://www.google.com/search?q={quote_plus(raw_clean)}", raw_clean, "google_search"

    norm = _normalize_spoken_website_text(raw_clean)
    if not norm:
        return f"https://www.google.com/search?q={quote_plus(raw_clean)}", raw_clean, "google_search"

    # 1. Fast-path known popular shortcuts (0 ms)
    compact = norm.replace(" ", "")
    if norm in _KNOWN_WEBSITE_URLS:
        url, label = _KNOWN_WEBSITE_URLS[norm]
        return url, label, "shortcut"
    if compact in _KNOWN_WEBSITE_URLS:
        url, label = _KNOWN_WEBSITE_URLS[compact]
        return url, label, "shortcut"

    # 2. Explicit domain with optional path (e.g. onlinejobs.ph, github.com/edevscode, vercel.app)
    m_dom = _DOMAIN_WITH_PATH_RE.match(compact)
    if m_dom:
        host = m_dom.group(1).lower()
        path = m_dom.group(2) or ""
        if _is_safe_public_hostname(host) and dns_check_fn(host):
            return f"https://{host}{path}", host, "direct"

    # 3. Unlimited multi-TLD DNS probe for any 1-2 word site name (e.g. "w3schools", "animepahe", "job street")
    words = norm.split()
    if 1 <= len(words) <= 2 and all(re.match(r"^[a-z0-9-]+$", w) for w in words):
        slug = "".join(words)
        found_host = _probe_existing_domain(slug, dns_check_fn=dns_check_fn)
        if found_host:
            return f"https://{found_host}", found_host, "dns_resolved"

    # 4. Safe Google Search fallback for multi-word or unresolvable queries
    return f"https://www.google.com/search?q={quote_plus(raw_clean)}", raw_clean, "google_search"


def open_website(
    query: str,
    force_search: bool = False,
    browser_resolver: Optional[Callable[[str], Optional[Path]]] = None,
    launch_fn: Callable[[list[str], Optional[str]], None] = _launch_detached_normal,
    dns_check_fn: Callable[[str], bool] = _default_dns_resolves,
    webbrowser_open_fn: Callable[[str], bool] = webbrowser.open_new_tab,
    require_new_tab: bool = False,
    foreground_fn: Optional[Callable[[], Optional[winapi.WindowInfo]]] = None,
    proc_name_fn: Optional[Callable[[int], str]] = None,
    navigate_url_fn: Optional[Callable[[int, str], bool]] = None,
) -> DesktopActionResult:
    """Open ANY existing website (or Google Search fallback) in Google Chrome.

    When `require_new_tab=True` (hierarchy mode): requires the active foreground window to be a
    browser currently sitting on a fresh New Tab, and navigates THAT exact tab directly via Ctrl+L.
    """
    clean_q = (query or "").strip()
    if not clean_q:
        return DesktopActionResult(ok=False, summary="Which website would you like me to open?")

    url, label, mode = resolve_website_url(
        clean_q,
        dns_check_fn=dns_check_fn,
        force_search=force_search,
    )

    if require_new_tab:
        ctx = get_foreground_hierarchy_context(foreground_fn=foreground_fn, proc_name_fn=proc_name_fn)
        if ctx.branch != "browser":
            return DesktopActionResult(
                ok=False,
                summary="Rejected because you are not inside Chrome. Open or switch to Chrome first, then open a new tab.",
                detail=f"hierarchy_not_browser branch={ctx.branch}",
            )
        if ctx.sub_branch != "new_tab":
            return DesktopActionResult(
                ok=False,
                summary=f"Rejected because you are not on a new tab. Say new tab first before opening {label}.",
                detail=f"hierarchy_not_new_tab title={ctx.title!r}",
                app_canonical=ctx.app_canonical,
            )
        nav = navigate_url_fn or (
            lambda h, u: _navigate_browser_tab_url(
                h,
                u,
                foreground_fn=foreground_fn or _get_foreground_window_info,
            )
        )
        if not nav(ctx.hwnd, url):
            return DesktopActionResult(
                ok=False,
                summary=f"Couldn't open {label} in your active new tab (is focus still on Chrome?).",
                detail=f"hierarchy_nav_failed hwnd={ctx.hwnd}",
                resolved_path=url,
                app_canonical=ctx.app_canonical,
            )
        summary = (
            f"Done! I searched Google for {label} in your new tab."
            if mode == "google_search"
            else f"Done! Opened {label} in your new tab."
        )
        return DesktopActionResult(
            ok=True,
            summary=summary,
            detail=f"hierarchy_new_tab mode={mode} hwnd={ctx.hwnd} url={url}",
            resolved_path=url,
            app_canonical=ctx.app_canonical or "chrome",
        )

    resolver = browser_resolver or resolve_app_executable
    browser_exe: Optional[Path] = None
    browser_key = "chrome"
    for cand in ("chrome", "edge", "firefox"):
        exe = resolver(cand)
        if exe is not None:
            browser_exe = exe
            browser_key = cand
            break

    if browser_exe is not None:
        try:
            # No --new-window flag so Chrome opens the URL cleanly as a new tab in the active window
            launch_fn([str(browser_exe), url], str(browser_exe.parent))
        except OSError as exc:
            return DesktopActionResult(
                ok=False,
                summary=f"Couldn't open {label} in your browser ({exc}).",
                detail=str(exc),
                resolved_path=url,
                app_canonical=browser_key,
            )
    else:
        try:
            webbrowser_open_fn(url)
        except Exception as exc:
            return DesktopActionResult(
                ok=False,
                summary=f"Couldn't open {label} ({exc}).",
                detail=str(exc),
                resolved_path=url,
                app_canonical="chrome",
            )

    if mode == "google_search":
        summary = f"Done! I searched Google for {label} in Chrome."
    else:
        summary = f"Done! Opened {label} in Chrome."
    return DesktopActionResult(
        ok=True,
        summary=summary,
        detail=f"mode={mode} browser={browser_key} url={url}",
        resolved_path=url,
        app_canonical=browser_key,
    )


# --- Universal 3-Layer Media Play/Pause Recognition (UIA Buttons -> Windows SMTC -> Media Keys) ---

_MEDIA_PLAY_EXACT: frozenset[str] = frozenset(
    {"play", "play (k)", "play video", "play audio", "play track", "resume", "resume video", "play/pause"}
)
_MEDIA_PAUSE_EXACT: frozenset[str] = frozenset(
    {"pause", "pause (k)", "pause video", "pause audio", "pause track"}
)
_MEDIA_NEXT_EXACT: frozenset[str] = frozenset(
    {"next", "next track", "next song", "next video", "next (shift+n)", "skip forward"}
)
_MEDIA_PREV_EXACT: frozenset[str] = frozenset(
    {"previous", "previous track", "previous song", "previous video", "previous (shift+p)", "skip back"}
)
_MEDIA_IGNORE_TOKENS: tuple[str, ...] = (
    "autoplay",
    "playlist",
    "play store",
    "display",
    "replay",
    "play next",
    "add to",
    "queue",
    "settings",
    "mute",
    "caption",
    "subtitle",
)


def _classify_media_button_name(name: str) -> Optional[str]:
    """Classify a UIA Button's accessible name into 'play'|'pause'|'next'|'previous' or None."""
    low = re.sub(r"\s+", " ", (name or "").strip().lower())
    if not low or len(low) > 48:
        return None
    if any(bad in low for bad in _MEDIA_IGNORE_TOKENS):
        return None
    if low in _MEDIA_PLAY_EXACT or re.match(r"^(?:play|resume)\b(?:\s*\([^)]*\))?$", low):
        return "play"
    if low in _MEDIA_PAUSE_EXACT or re.match(r"^pause\b(?:\s*\([^)]*\))?$", low):
        return "pause"
    if low in _MEDIA_NEXT_EXACT or re.match(r"^next\s+(?:track|song|video)\b", low):
        return "next"
    if low in _MEDIA_PREV_EXACT or re.match(r"^previous\s+(?:track|song|video)\b", low):
        return "previous"
    return None


def _invoke_uia_button(elem: ctypes.c_void_p, hwnd: int, rect: tuple[int, int, int, int]) -> bool:
    """Trigger a visible UIA Button via InvokePattern (zero mouse movement) or safe click fallback."""
    pat = ctypes.c_void_p()
    hr = int(
        _uia_vt(elem, 16, ctypes.c_long, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p))(
            elem, _UIA_INVOKE_PATTERN_ID, ctypes.byref(pat)
        )
    )
    if hr >= 0 and pat.value:
        try:
            # IUIAutomationInvokePattern::Invoke = vt[3]
            hr_inv = int(_uia_vt(pat, 3, ctypes.c_long)(pat))
            if hr_inv >= 0:
                return True
        finally:
            _uia_release(pat)

    left, top, right, bottom = rect
    cx = (left + right) // 2
    cy = (top + bottom) // 2
    if int(_user32.GetForegroundWindow() or 0) == hwnd and _point_hits_window(cx, cy, hwnd):
        return _click_screen_point_and_restore(cx, cy)
    return False


def locate_and_invoke_media_button(hwnd: int, desired_action: str = "play") -> tuple[bool, str]:
    """Layer 1: Scan `hwnd` via Windows UIA for a visible Play/Pause/Next/Previous Button and invoke it."""
    if not hwnd:
        return False, "no_hwnd"
    act = (desired_action or "play").strip().lower()
    win_rect = wintypes.RECT()
    has_win_rect = bool(_user32.GetWindowRect(hwnd, ctypes.byref(win_rect)))

    with _uia_session() as uia:
        if uia is None:
            return False, "uia_unavailable"
        root = ctypes.c_void_p()
        hr = int(_uia_vt(uia, 6, ctypes.c_long, wintypes.HWND, ctypes.POINTER(ctypes.c_void_p))(uia, hwnd, ctypes.byref(root)))
        if hr < 0 or not root.value:
            return False, "uia_root_failed"

        cond = ctypes.c_void_p()
        arr = ctypes.c_void_p()
        found_by_kind: dict[str, tuple[ctypes.c_void_p, str, tuple[int, int, int, int]]] = {}
        try:
            hr_c = int(
                _uia_vt(uia, 23, ctypes.c_long, ctypes.c_int, _VARIANT, ctypes.POINTER(ctypes.c_void_p))(
                    uia,
                    _UIA_CONTROL_TYPE_PROPERTY_ID,
                    _VARIANT(vt=_VT_I4, val=_VARIANT_VAL(i4_val=_UIA_CTRL_BUTTON)),
                    ctypes.byref(cond),
                )
            )
            if hr_c < 0 or not cond.value:
                return False, "uia_cond_failed"
            hr_a = int(
                _uia_vt(root, 6, ctypes.c_long, ctypes.c_int, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))(
                    root, _UIA_TREESCOPE_DESCENDANTS, cond, ctypes.byref(arr)
                )
            )
            if hr_a < 0 or not arr.value:
                return False, "uia_findall_failed"

            length = ctypes.c_int(0)
            _uia_vt(arr, 3, ctypes.c_long, ctypes.POINTER(ctypes.c_int))(arr, ctypes.byref(length))
            for idx in range(min(300, max(0, int(length.value)))):
                item = ctypes.c_void_p()
                _uia_vt(arr, 4, ctypes.c_long, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p))(
                    arr, idx, ctypes.byref(item)
                )
                if not item.value:
                    continue
                keep = False
                try:
                    offscreen = wintypes.BOOL(0)
                    _uia_vt(item, 38, ctypes.c_long, ctypes.POINTER(wintypes.BOOL))(item, ctypes.byref(offscreen))
                    if offscreen.value:
                        continue
                    nm = _uia_read_bstr_prop(item, 23)
                    kind = _classify_media_button_name(nm)
                    if not kind or kind in found_by_kind:
                        continue
                    rect = wintypes.RECT()
                    hr_r = int(_uia_vt(item, 43, ctypes.c_long, ctypes.POINTER(wintypes.RECT))(item, ctypes.byref(rect)))
                    if hr_r < 0:
                        continue
                    w = int(rect.right) - int(rect.left)
                    h = int(rect.bottom) - int(rect.top)
                    if w < 12 or h < 12:
                        continue
                    if has_win_rect and (
                        rect.left < win_rect.left - 16
                        or rect.top < win_rect.top - 16
                        or rect.right > win_rect.right + 16
                        or rect.bottom > win_rect.bottom + 16
                    ):
                        continue
                    found_by_kind[kind] = (item, nm, (int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)))
                    keep = True
                finally:
                    if not keep:
                        _uia_release(item)

            # State-aware handling: never accidentally pause when user asked to Play (or vice versa!)
            if act == "play":
                if "play" in found_by_kind:
                    el, nm, rc = found_by_kind["play"]
                    return (_invoke_uia_button(el, hwnd, rc), f"uia_play:{nm}")
                if "pause" in found_by_kind:
                    return True, "already_playing"
            elif act == "pause":
                if "pause" in found_by_kind:
                    el, nm, rc = found_by_kind["pause"]
                    return (_invoke_uia_button(el, hwnd, rc), f"uia_pause:{nm}")
                if "play" in found_by_kind:
                    return True, "already_paused"
            elif act == "toggle":
                for k in ("play", "pause"):
                    if k in found_by_kind:
                        el, nm, rc = found_by_kind[k]
                        return (_invoke_uia_button(el, hwnd, rc), f"uia_{k}:{nm}")
            elif act in ("next", "previous") and act in found_by_kind:
                el, nm, rc = found_by_kind[act]
                return (_invoke_uia_button(el, hwnd, rc), f"uia_{act}:{nm}")
            return False, "not_found"
        finally:
            for el, _nm, _rc in found_by_kind.values():
                _uia_release(el)
            _uia_release(arr)
            _uia_release(cond)
            _uia_release(root)


def _default_smtc_control(action: str = "play") -> tuple[bool, str, str]:
    """Layer 2: State-aware Windows SMTC media control (works on Spotify Web, YouTube, TikTok, VLC even in background)."""
    act = (action or "play").strip().lower()
    if act not in ("play", "pause", "toggle", "next", "previous"):
        act = "toggle"

    ps_script = (
        "Add-Type -AssemblyName System.Runtime.WindowsRuntime; "
        "[Windows.Media.Control.GlobalSystemMediaTransportControlsSessionManager,Windows.Media.Control,ContentType=WindowsRuntime] | Out-Null; "
        "$asTask = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object { $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0]; "
        "function Await($op, $type) { $asTask.MakeGenericMethod($type).Invoke($null, @($op)).GetAwaiter().GetResult() }; "
        "$mgr = Await ([Windows.Media.Control.GlobalSystemMediaTransportControlsSessionManager]::RequestAsync()) ([Windows.Media.Control.GlobalSystemMediaTransportControlsSessionManager]); "
        "$cur = $mgr.GetCurrentSession(); "
        "if (-not $cur) { $sessions = $mgr.GetSessions(); if ($sessions.Count -gt 0) { $cur = $sessions[0] } }; "
        "if (-not $cur) { Write-Output 'NONE||'; exit 0 }; "
        "$status = [string]$cur.GetPlaybackInfo().PlaybackStatus; "
        "$title = ''; "
        "try { $props = Await ($cur.TryGetMediaPropertiesAsync()) ([Windows.Media.Control.GlobalSystemMediaTransportControlsSessionMediaProperties]); $title = ($props.Title -replace '[\\r\\n|]+', ' ').Trim() } catch {}; "
        f"$act = '{act}'; "
        "if ($act -eq 'play') { "
        "  if ($status -eq 'Playing') { Write-Output ('ALREADY_PLAYING|' + $title); exit 0 }; "
        "  $ok = Await ($cur.TryPlayAsync()) ([bool]); "
        "  if (-not $ok) { $ok = Await ($cur.TryTogglePlayPauseAsync()) ([bool]) }; "
        "  $tag = if ($ok) { 'PLAYING|' } else { 'FAIL|' }; Write-Output ($tag + $title); exit 0 "
        "}; "
        "if ($act -eq 'pause') { "
        "  if ($status -eq 'Paused') { Write-Output ('ALREADY_PAUSED|' + $title); exit 0 }; "
        "  $ok = Await ($cur.TryPauseAsync()) ([bool]); "
        "  if (-not $ok) { $ok = Await ($cur.TryTogglePlayPauseAsync()) ([bool]) }; "
        "  $tag = if ($ok) { 'PAUSED|' } else { 'FAIL|' }; Write-Output ($tag + $title); exit 0 "
        "}; "
        "if ($act -eq 'next') { $ok = Await ($cur.TrySkipNextAsync()) ([bool]); $tag = if ($ok) { 'NEXT|' } else { 'FAIL|' }; Write-Output ($tag + $title); exit 0 }; "
        "if ($act -eq 'previous') { $ok = Await ($cur.TrySkipPreviousAsync()) ([bool]); $tag = if ($ok) { 'PREVIOUS|' } else { 'FAIL|' }; Write-Output ($tag + $title); exit 0 }; "
        "$ok = Await ($cur.TryTogglePlayPauseAsync()) ([bool]); "
        "$tag = if ($ok) { 'TOGGLED|' } else { 'FAIL|' }; Write-Output ($tag + $title)"
    )

    ps_exe = os.path.join(
        os.environ.get("SystemRoot", r"C:\Windows"),
        "System32",
        "WindowsPowerShell",
        "v1.0",
        "powershell.exe",
    )
    b64 = base64.b64encode(ps_script.encode("utf-16-le")).decode("ascii")
    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) | getattr(
        subprocess, "NORMAL_PRIORITY_CLASS", 0x00000020
    )
    try:
        res = subprocess.run(
            [ps_exe, "-NoProfile", "-NonInteractive", "-EncodedCommand", b64],
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
            creationflags=creation_flags,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False, "smtc_error", ""

    line = (res.stdout or "").strip().splitlines()
    if not line:
        return False, "smtc_empty", ""
    parts = line[-1].split("|", 1)
    code = parts[0].strip().upper()
    title = parts[1].strip()[:60] if len(parts) > 1 else ""
    if code in ("PLAYING", "ALREADY_PLAYING", "PAUSED", "ALREADY_PAUSED", "NEXT", "PREVIOUS", "TOGGLED"):
        return True, code.lower(), title
    return False, code.lower() or "no_session", title


def control_media(
    action: str = "play",
    target_hint: str = "",
    foreground_fn: Callable[[], Optional[winapi.WindowInfo]] = _get_foreground_window_info,
    proc_name_fn: Callable[[int], str] = _default_proc_name_for_pid,
    uia_media_fn: Callable[[int, str], tuple[bool, str]] = locate_and_invoke_media_button,
    smtc_fn: Callable[[str], tuple[bool, str, str]] = _default_smtc_control,
    key_combo_fn: Callable[[list[int]], bool] = _send_key_combo,
) -> DesktopActionResult:
    """Universal 3-layer Play/Pause/Next/Previous control across Spotify, YouTube, TikTok, and any player.

    1. Layer 1: Foreground UIA Play/Pause button recognition (state-aware, works on embedded players/TikTok).
    2. Layer 2: Windows SMTC (`GlobalSystemMediaTransportControls`) exact state control (foreground OR background).
    3. Layer 3: Foreground YouTube `k` shortcut or hardware Win32 `VK_MEDIA_*` fallback.
    """
    act = (action or "play").strip().lower()
    if act not in ("play", "pause", "toggle", "next", "previous"):
        act = "toggle"

    fg = foreground_fn()
    fg_title = (fg.title or "") if fg is not None else ""
    fg_pname = proc_name_fn(fg.pid) if (fg is not None and fg.pid) else ""
    fg_canon = _canonical_app_for_process_name(fg_pname)
    hint_low = (target_hint or "").strip().lower()

    # Layer 1: Foreground UIA visual Play/Pause button recognition
    if fg is not None and fg.hwnd and fg.pid != os.getpid() and fg_title.strip():
        # Skip foreground UIA scan when user is coding in an IDE (let SMTC handle background music!)
        if fg_canon not in _IDE_APPS:
            ok_uia, detail_uia = uia_media_fn(int(fg.hwnd), act)
            if ok_uia:
                if detail_uia == "already_playing":
                    return DesktopActionResult(ok=True, summary="It's already playing!", detail=detail_uia, app_canonical=fg_canon)
                if detail_uia == "already_paused":
                    return DesktopActionResult(ok=True, summary="It's already paused.", detail=detail_uia, app_canonical=fg_canon)
                verb_map = {
                    "play": "Playing now!",
                    "pause": "Paused.",
                    "toggle": "Toggled playback.",
                    "next": "Skipped to the next track.",
                    "previous": "Went back to the previous track.",
                }
                return DesktopActionResult(
                    ok=True,
                    summary=f"Done! {verb_map.get(act, 'Updated playback.')}",
                    detail=f"layer1_uia {detail_uia} hwnd={fg.hwnd}",
                    app_canonical=fg_canon,
                )

    # Layer 2: Windows SMTC exact playback session control (foreground OR background)
    ok_smtc, smtc_state, title = smtc_fn(act)
    if ok_smtc:
        quoted = f" {title}" if title else ""
        if smtc_state == "already_playing":
            summary = f"Already playing{quoted}."
        elif smtc_state == "already_paused":
            summary = f"Already paused{quoted}."
        elif smtc_state == "playing":
            summary = f"Done! Playing{quoted}."
        elif smtc_state == "paused":
            summary = f"Done! Paused{quoted}."
        elif smtc_state == "next":
            summary = "Done! Skipped to the next track."
        elif smtc_state == "previous":
            summary = "Done! Went back to the previous track."
        else:
            summary = f"Done! Toggled playback{quoted}."
        return DesktopActionResult(
            ok=True,
            summary=summary,
            detail=f"layer2_smtc state={smtc_state} title={title!r} hint={hint_low!r}",
            app_canonical="chrome",
        )

    # Layer 3: Foreground YouTube 'k' shortcut (when tab hasn't registered SMTC yet) or hardware VK_MEDIA_*
    if fg_canon in ("chrome", "edge", "firefox") and "youtube" in fg_title.lower() and act in ("play", "pause", "toggle"):
        if key_combo_fn([ord("K")]):
            msg = "Paused YouTube." if act == "pause" else "Playing YouTube now!"
            return DesktopActionResult(
                ok=True,
                summary=f"Done! {msg}",
                detail=f"layer3_youtube_k hwnd={fg.hwnd if fg else 0}",
                app_canonical=fg_canon,
            )

    vk_map = {
        "play": VK_MEDIA_PLAY_PAUSE,
        "pause": VK_MEDIA_PLAY_PAUSE,
        "toggle": VK_MEDIA_PLAY_PAUSE,
        "next": VK_MEDIA_NEXT_TRACK,
        "previous": VK_MEDIA_PREV_TRACK,
    }
    vk = vk_map[act]
    if not key_combo_fn([vk]):
        return DesktopActionResult(
            ok=False,
            summary="Couldn't send the media control right now (is the PC locked?).",
            detail="layer3_media_key_failed",
        )
    fallback_msg = {
        "play": "Sent the play command.",
        "pause": "Sent the pause command.",
        "toggle": "Toggled play and pause.",
        "next": "Skipped to the next track.",
        "previous": "Went back to the previous track.",
    }
    return DesktopActionResult(
        ok=True,
        summary=f"Done! {fallback_msg[act]}",
        detail=f"layer3_vk_media vk={hex(vk)} hint={hint_low!r}",
    )


# --- Universal PC App / Tool Discovery (Start Menu .lnk + App Paths + Windows Get-StartApps) ---

_UIA_CTRL_TABITEM = 50019
_UIA_SELECTIONITEM_PATTERN_ID = 10010


@dataclass(frozen=True)
class _InstalledAppEntry:
    """One launchable application or Windows tool discovered on this PC."""

    name: str
    launch_kind: str  # "lnk" | "exe" | "app_id" | "uri" | "key_combo"
    target: str
    vks: tuple[int, ...] = ()


_SPECIAL_WINDOWS_TOOLS: dict[str, _InstalledAppEntry] = {
    "search panel": _InstalledAppEntry("Windows Search", "key_combo", "win+s", (VK_LWIN, ord("S"))),
    "windows search": _InstalledAppEntry("Windows Search", "key_combo", "win+s", (VK_LWIN, ord("S"))),
    "start search": _InstalledAppEntry("Windows Search", "key_combo", "win+s", (VK_LWIN, ord("S"))),
    "search bar": _InstalledAppEntry("Windows Search", "key_combo", "win+s", (VK_LWIN, ord("S"))),
    "search": _InstalledAppEntry("Windows Search", "key_combo", "win+s", (VK_LWIN, ord("S"))),
    "run dialog": _InstalledAppEntry("Run dialog", "key_combo", "win+r", (VK_LWIN, ord("R"))),
    "settings": _InstalledAppEntry("Settings", "uri", "ms-settings:"),
    "windows settings": _InstalledAppEntry("Settings", "uri", "ms-settings:"),
    "pc settings": _InstalledAppEntry("Settings", "uri", "ms-settings:"),
    "system settings": _InstalledAppEntry("Settings", "uri", "ms-settings:"),
    "snipping tool": _InstalledAppEntry("Snipping Tool", "uri", "ms-screenclip:"),
    "screen snip": _InstalledAppEntry("Snipping Tool", "uri", "ms-screenclip:"),
    "camera": _InstalledAppEntry("Camera", "uri", "microsoft.windows.camera:"),
    "clock": _InstalledAppEntry("Clock", "uri", "ms-clock:"),
    "alarm": _InstalledAppEntry("Clock", "uri", "ms-clock:"),
    "microsoft store": _InstalledAppEntry("Microsoft Store", "uri", "ms-windows-store:"),
    "windows store": _InstalledAppEntry("Microsoft Store", "uri", "ms-windows-store:"),
    "store": _InstalledAppEntry("Microsoft Store", "uri", "ms-windows-store:"),
    "file explorer": _InstalledAppEntry("File Explorer", "exe", "explorer.exe"),
    "file manager": _InstalledAppEntry("File Explorer", "exe", "explorer.exe"),
    "explorer": _InstalledAppEntry("File Explorer", "exe", "explorer.exe"),
    "my computer": _InstalledAppEntry("File Explorer", "exe", "explorer.exe"),
    "this pc": _InstalledAppEntry("File Explorer", "exe", "explorer.exe"),
    "task manager": _InstalledAppEntry("Task Manager", "exe", "taskmgr.exe"),
    "control panel": _InstalledAppEntry("Control Panel", "exe", "control.exe"),
    "calculator": _InstalledAppEntry("Calculator", "exe", "calc.exe"),
    "calc": _InstalledAppEntry("Calculator", "exe", "calc.exe"),
    "paint": _InstalledAppEntry("Paint", "exe", "mspaint.exe"),
    "ms paint": _InstalledAppEntry("Paint", "exe", "mspaint.exe"),
    "notepad": _InstalledAppEntry("Notepad", "exe", "notepad.exe"),
    "command prompt": _InstalledAppEntry("Command Prompt", "exe", "cmd.exe"),
    "cmd": _InstalledAppEntry("Command Prompt", "exe", "cmd.exe"),
    "powershell": _InstalledAppEntry("PowerShell", "exe", "powershell.exe"),
    "power shell": _InstalledAppEntry("PowerShell", "exe", "powershell.exe"),
    "device manager": _InstalledAppEntry("Device Manager", "uri", "devmgmt.msc"),
}

_APP_QUERY_ALIASES: dict[str, tuple[str, ...]] = {
    "workbench": ("mysql workbench", "workbench"),
    "work bench": ("mysql workbench", "workbench"),
    "mysql": ("mysql workbench",),
    "mysql workbench": ("mysql workbench",),
    "uipath": ("uipath studio", "uipath"),
    "ui path": ("uipath studio", "uipath"),
    "youpath": ("uipath studio", "uipath"),
    "you path": ("uipath studio", "uipath"),
    "u path": ("uipath studio", "uipath"),
    "word": ("word", "microsoft word", "winword"),
    "ms word": ("word", "microsoft word", "winword"),
    "microsoft word": ("word", "microsoft word", "winword"),
    "excel": ("excel", "microsoft excel"),
    "ex cell": ("excel", "microsoft excel"),
    "ms excel": ("excel", "microsoft excel"),
    "microsoft excel": ("excel", "microsoft excel"),
    "powerpoint": ("powerpoint", "microsoft powerpoint", "powerpnt"),
    "power point": ("powerpoint", "microsoft powerpoint", "powerpnt"),
    "ms powerpoint": ("powerpoint", "microsoft powerpoint", "powerpnt"),
    "ppt": ("powerpoint", "microsoft powerpoint", "powerpnt"),
    "teams": ("microsoft teams", "teams"),
    "telegram": ("telegram", "telegram desktop"),
    "tell gram": ("telegram", "telegram desktop"),
    "discord": ("discord",),
    "dis cord": ("discord",),
    "obs": ("obs studio", "obs"),
    "postman": ("postman",),
    "vlc": ("vlc media player", "vlc"),
    "steam": ("steam",),
    "capcut": ("capcut",),
    "docker": ("docker desktop", "docker"),
    "xampp": ("xampp control panel", "xampp"),
    "photoshop": ("adobe photoshop", "photoshop"),
    "premiere": ("adobe premiere", "premiere"),
    "blender": ("blender",),
    "vscode": ("visual studio code", "code"),
    "vs code": ("visual studio code", "code"),
    "bscode": ("visual studio code", "code"),
    "bs code": ("visual studio code", "code"),
    "edge": ("microsoft edge", "edge"),
    "chrome": ("google chrome", "chrome"),
}

_BLOCKED_APP_TOKENS: tuple[str, ...] = (
    "uninstall",
    "unins0",
    "uninst",
    "remove ",
    "repair ",
    "readme",
    "license",
    "release notes",
    "documentation",
    "manual",
    "changelog",
    "visit website",
    "setup wizard",
)

_SECONDARY_APP_PENALTY_TOKENS: tuple[str, ...] = (
    "diagnostic",
    "cartographer",
    "delegate",
    "updater",
    "helper",
    "crash",
    "reporter",
    "command line",
    "shell",
)

_INSTALLED_APPS_LOCK = threading.Lock()
_INSTALLED_APPS_FAST_CACHE: tuple[float, list[_InstalledAppEntry]] = (0.0, [])
_INSTALLED_APPS_FULL_CACHE: tuple[float, list[_InstalledAppEntry]] = (0.0, [])
_INSTALLED_APPS_TTL_SEC = 120.0


def _is_blocked_app_entry(name: str, target: str = "") -> bool:
    low_n = (name or "").strip().lower()
    low_t = (target or "").strip().lower()
    if not low_n:
        return True
    if any(tok in low_n for tok in _BLOCKED_APP_TOKENS):
        return True
    if "unins" in Path(low_t).name if low_t else False:
        return True
    return False


def _lookup_special_windows_tool(query: str) -> Optional[_InstalledAppEntry]:
    low = re.sub(r"\s+", " ", (query or "").strip().lower()).strip(" .,:;!?")
    return _SPECIAL_WINDOWS_TOOLS.get(low)


def is_special_windows_tool(query: str) -> bool:
    """Return True if `query` matches a built-in Windows panel or system tool (Settings, Search Panel, etc.)."""
    return _lookup_special_windows_tool(query) is not None


def _scan_start_menu_shortcuts() -> list[_InstalledAppEntry]:
    roots = [
        Path(os.environ.get("ProgramData", r"C:\ProgramData")) / "Microsoft" / "Windows" / "Start Menu" / "Programs",
        Path(os.environ.get("APPDATA", "")) / "Microsoft" / "Windows" / "Start Menu" / "Programs",
        Path(os.environ.get("USERPROFILE", "")) / "Desktop",
    ]
    entries: list[_InstalledAppEntry] = []
    seen: set[str] = set()
    for root in roots:
        if not root or not root.exists():
            continue
        iterator = root.rglob("*.lnk") if root.name != "Desktop" else root.glob("*.lnk")
        try:
            for lnk in iterator:
                stem = lnk.stem.strip()
                if _is_blocked_app_entry(stem, str(lnk)):
                    continue
                k = stem.lower()
                if k not in seen:
                    seen.add(k)
                    entries.append(_InstalledAppEntry(name=stem, launch_kind="lnk", target=str(lnk)))
        except OSError:
            continue
    return entries


def _scan_registry_app_paths() -> list[_InstalledAppEntry]:
    if winreg is None:
        return []
    entries: list[_InstalledAppEntry] = []
    seen: set[str] = set()
    subkey_path = r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths"
    for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        try:
            with winreg.OpenKey(hive, subkey_path) as root_key:
                idx = 0
                while True:
                    try:
                        exe_name = winreg.EnumKey(root_key, idx)
                    except OSError:
                        break
                    idx += 1
                    try:
                        with winreg.OpenKey(root_key, exe_name) as app_key:
                            val, _ = winreg.QueryValueEx(app_key, "")
                        exe_path = str(val or "").strip().strip('"')
                        if not exe_path:
                            continue
                        stem = Path(exe_name).stem.strip()
                        if _is_blocked_app_entry(stem, exe_path):
                            continue
                        if not Path(exe_path).is_file():
                            continue
                        k = stem.lower()
                        if k not in seen:
                            seen.add(k)
                            entries.append(_InstalledAppEntry(name=stem, launch_kind="exe", target=exe_path))
                    except OSError:
                        continue
        except OSError:
            continue
    return entries


def _scan_windows_start_apps() -> list[_InstalledAppEntry]:
    ps_exe = os.path.join(
        os.environ.get("SystemRoot", r"C:\Windows"),
        "System32",
        "WindowsPowerShell",
        "v1.0",
        "powershell.exe",
    )
    script = "Get-StartApps | ForEach-Object { ($_.Name -replace '[\\r\\n|]+',' ').Trim() + '|' + $_.AppID }"
    b64 = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) | getattr(
        subprocess, "NORMAL_PRIORITY_CLASS", 0x00000020
    )
    try:
        res = subprocess.run(
            [ps_exe, "-NoProfile", "-NonInteractive", "-EncodedCommand", b64],
            capture_output=True,
            text=True,
            timeout=6.0,
            check=False,
            creationflags=creation_flags,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    entries: list[_InstalledAppEntry] = []
    seen: set[str] = set()
    for line in (res.stdout or "").splitlines():
        if "|" not in line:
            continue
        name, app_id = line.split("|", 1)
        name = name.strip()
        app_id = app_id.strip()
        if not name or not app_id or _is_blocked_app_entry(name, app_id):
            continue
        k = name.lower()
        if k not in seen:
            seen.add(k)
            entries.append(_InstalledAppEntry(name=name, launch_kind="app_id", target=app_id))
    return entries


def list_installed_pc_apps(include_start_apps: bool = True, force_refresh: bool = False) -> list[_InstalledAppEntry]:
    """Return cached list of installed PC applications (Start Menu .lnk + App Paths + optional Get-StartApps)."""
    global _INSTALLED_APPS_FAST_CACHE, _INSTALLED_APPS_FULL_CACHE
    now = time.monotonic()
    with _INSTALLED_APPS_LOCK:
        if include_start_apps and not force_refresh and _INSTALLED_APPS_FULL_CACHE[1] and (now - _INSTALLED_APPS_FULL_CACHE[0]) < _INSTALLED_APPS_TTL_SEC:
            return list(_INSTALLED_APPS_FULL_CACHE[1])
        if not include_start_apps and not force_refresh and _INSTALLED_APPS_FAST_CACHE[1] and (now - _INSTALLED_APPS_FAST_CACHE[0]) < _INSTALLED_APPS_TTL_SEC:
            return list(_INSTALLED_APPS_FAST_CACHE[1])

    fast_list = _scan_start_menu_shortcuts() + _scan_registry_app_paths()
    with _INSTALLED_APPS_LOCK:
        _INSTALLED_APPS_FAST_CACHE = (now, fast_list)
    if not include_start_apps:
        return list(fast_list)

    full_list = list(fast_list)
    seen = {e.name.lower() for e in full_list}
    for entry in _scan_windows_start_apps():
        if entry.name.lower() not in seen:
            seen.add(entry.name.lower())
            full_list.append(entry)
    with _INSTALLED_APPS_LOCK:
        _INSTALLED_APPS_FULL_CACHE = (time.monotonic(), full_list)
    return list(full_list)


def _score_installed_app_candidate(query: str, entry: _InstalledAppEntry) -> Optional[tuple[int, int]]:
    """Return `(rank, penalty)` if `entry` matches `query`, else None. Lower is better."""
    q_low = re.sub(r"\s+", " ", (query or "").strip().lower())
    n_low = re.sub(r"\s+", " ", (entry.name or "").strip().lower())
    if not q_low or not n_low or _is_blocked_app_entry(entry.name, entry.target):
        return None

    queries = [q_low]
    if q_low in _APP_QUERY_ALIASES:
        for alt in _APP_QUERY_ALIASES[q_low]:
            if alt not in queries:
                queries.append(alt)

    q_compact = _norm_folder_token(q_low)
    n_compact = _norm_folder_token(n_low)
    n_words = re.findall(r"[a-z0-9]+", n_low)

    sec_penalty = 0
    if any(tok in n_low for tok in _SECONDARY_APP_PENALTY_TOKENS) and not any(tok in q_low for tok in _SECONDARY_APP_PENALTY_TOKENS):
        sec_penalty += 500
    if "studio" in n_low:
        sec_penalty -= 40  # Prefer main Studio app (e.g. UiPath Studio / OBS Studio) over helpers

    for q_idx, cand_q in enumerate(queries):
        cand_compact = _norm_folder_token(cand_q)
        cand_words = re.findall(r"[a-z0-9]+", cand_q)
        if not cand_compact:
            continue
        if n_low == cand_q or n_compact == cand_compact:
            return (0, q_idx * 10 + sec_penalty)
        if (len(cand_q) >= 4 or cand_q in _APP_QUERY_ALIASES) and re.search(rf"\b{re.escape(cand_q)}\b", n_low):
            return (1, q_idx * 10 + len(n_low) + sec_penalty)
        if len(cand_words) >= 2 and all(any(nw == cw or (len(cw) >= 4 and nw.startswith(cw)) for nw in n_words) for cw in cand_words):
            return (2, q_idx * 10 + len(n_low) + sec_penalty)
        if len(cand_words) == 1 and len(cand_q) >= 4 and any(nw.startswith(cand_q) for nw in n_words):
            return (2, q_idx * 10 + len(n_low) + sec_penalty)
        if len(cand_compact) >= 4 and cand_compact in n_compact:
            return (3, q_idx * 10 + len(n_low) + sec_penalty)

    if len(q_compact) >= 4:
        ratio = SequenceMatcher(None, q_compact, n_compact).ratio()
        if ratio >= 0.78:
            return (4, int((1.0 - ratio) * 1000) + sec_penalty)
        q_skel = _consonant_skeleton(q_low)
        for nw in n_words:
            if len(nw) >= 4 and SequenceMatcher(None, q_compact, nw).ratio() >= 0.80:
                return (4, 150 + len(n_low) + sec_penalty)
            if (
                len(q_skel) >= 3
                and len(nw) >= 4
                and _consonant_skeleton(nw) == q_skel
                and SequenceMatcher(None, q_compact, nw).ratio() >= 0.65
            ):
                return (4, 220 + len(n_low) + sec_penalty)
    return None


def find_installed_pc_app(
    query: str,
    catalog: Optional[list[_InstalledAppEntry]] = None,
) -> Optional[_InstalledAppEntry]:
    """Find ANY installed Windows app or system tool matching `query` (Start Menu, App Paths, StartApps)."""
    raw = (query or "").strip().strip('"\'.,!?')
    if not raw:
        return None
    special = _lookup_special_windows_tool(raw)
    if special is not None:
        return special

    def _pick_best(entries: list[_InstalledAppEntry]) -> Optional[_InstalledAppEntry]:
        best_score: Optional[tuple[int, int]] = None
        best_entry: Optional[_InstalledAppEntry] = None
        for entry in entries:
            sc = _score_installed_app_candidate(raw, entry)
            if sc is not None and (best_score is None or sc < best_score):
                best_score = sc
                best_entry = entry
        return best_entry

    if catalog is not None:
        return _pick_best(catalog)

    # Fast path (~15ms): Start Menu .lnk + Registry App Paths
    fast_hit = _pick_best(list_installed_pc_apps(include_start_apps=False))
    if fast_hit is not None:
        return fast_hit

    # Full path (cached 120s): includes all UWP / MSIX / Store StartApps
    return _pick_best(list_installed_pc_apps(include_start_apps=True))


def _default_startfile(target: str) -> None:
    os.startfile(target)  # type: ignore[attr-defined]


def _launch_installed_app_entry(
    entry: _InstalledAppEntry,
    launch_fn: Callable[[list[str], Optional[str]], None] = _launch_detached_normal,
    startfile_fn: Callable[[str], None] = _default_startfile,
    key_combo_fn: Callable[[list[int]], bool] = _send_key_combo,
) -> DesktopActionResult:
    try:
        if entry.launch_kind == "key_combo":
            ok = key_combo_fn(list(entry.vks))
            if not ok:
                return DesktopActionResult(
                    ok=False,
                    summary=f"Couldn't open {entry.name} right now (is the PC locked?).",
                    detail=f"key_combo failed target={entry.target}",
                )
        elif entry.launch_kind in ("uri", "lnk"):
            startfile_fn(entry.target)
        elif entry.launch_kind == "app_id":
            launch_fn(["explorer.exe", f"shell:AppsFolder\\{entry.target}"], None)
        else:
            p = Path(entry.target)
            cwd = str(p.parent) if p.is_absolute() and p.parent.exists() else None
            launch_fn([entry.target], cwd)
    except OSError as exc:
        return DesktopActionResult(
            ok=False,
            summary=f"Couldn't open {entry.name} ({exc}).",
            detail=str(exc),
            resolved_path=entry.target,
        )

    canon = normalize_app_key(entry.name) or re.sub(r"[^a-z0-9]+", "_", entry.name.lower()).strip("_")
    return DesktopActionResult(
        ok=True,
        summary=f"Done! Opened {entry.name}.",
        detail=f"kind={entry.launch_kind} target={entry.target}",
        resolved_path=entry.target,
        app_canonical=canon,
    )


# --- Universal Smart Close ("close") & Maximize / Minimize / Restore Window ---

def smart_close_active(
    foreground_fn: Callable[[], Optional[winapi.WindowInfo]] = _get_foreground_window_info,
    proc_name_fn: Callable[[int], str] = _default_proc_name_for_pid,
    key_combo_fn: Callable[[list[int]], bool] = _send_key_combo,
    post_close_fn: Callable[[int], bool] = _default_post_close,
) -> DesktopActionResult:
    """Universal 'close' command: closes active browser tab (or window if last tab) or active desktop app."""
    fg = foreground_fn()
    if fg is None or not fg.hwnd or fg.pid == os.getpid() or not (fg.title or "").strip():
        return DesktopActionResult(
            ok=False,
            summary="There is no active window open to close right now.",
            detail="no foreground window",
        )

    pname = proc_name_fn(fg.pid)
    cls = fg.class_name or ""
    if cls in winapi.SHELL_AND_UWP_CLOAK_EXCLUDED_CLASSES or (
        pname in _PROTECTED_CLOSE_PROCESSES and not (pname == "explorer.exe" and cls == "CabinetWClass")
    ):
        return DesktopActionResult(
            ok=False,
            summary="I won't close the Windows desktop or taskbar.",
            detail=f"protected shell hwnd={fg.hwnd}",
        )

    canon = _canonical_app_for_process_name(pname)
    label = _human_foreground_label(canon, pname, fg.title)

    # For browsers (Chrome, Edge, Firefox, Brave, Opera): Ctrl+W closes the active tab
    # AND automatically closes the browser window when it's the last tab!
    if pname in _BROWSER_PROCESS_NAMES:
        if not key_combo_fn([VK_CONTROL, ord("W")]):
            return DesktopActionResult(
                ok=False,
                summary=f"Couldn't close the active {label} tab (is the PC locked?).",
                detail="sendinput ctrl+w failed",
                app_canonical=canon,
            )
        return DesktopActionResult(
            ok=True,
            summary=f"Done! Closed the active {label} tab.",
            detail=f"smart_close_tab hwnd={fg.hwnd} proc={pname}",
            app_canonical=canon,
        )

    # For all desktop apps (Antigravity, Word, Excel, Notepad, File Explorer, Settings, Telegram, etc.):
    # send graceful WM_CLOSE so unsaved-work prompts still protect open files.
    if not post_close_fn(fg.hwnd):
        return DesktopActionResult(
            ok=False,
            summary=f"Couldn't send a close request to {label}.",
            detail=f"wm_close failed hwnd={fg.hwnd}",
            app_canonical=canon,
        )
    return DesktopActionResult(
        ok=True,
        summary=f"Done! Closed {label}.",
        detail=f"smart_close_window hwnd={fg.hwnd} proc={pname}",
        app_canonical=canon,
    )


def _default_show_window(hwnd: int, cmd: int) -> bool:
    return bool(_user32.ShowWindow(hwnd, int(cmd)))


def control_window_state(
    state: str = "maximize",
    target: str = "",
    enum_windows_fn: Callable[[], list[winapi.WindowInfo]] = winapi.enumerate_windows,
    foreground_fn: Callable[[], Optional[winapi.WindowInfo]] = _get_foreground_window_info,
    proc_name_fn: Callable[[int], str] = _default_proc_name_for_pid,
    show_window_fn: Callable[[int, int], bool] = _default_show_window,
    focus_fn: Callable[[int], bool] = focus_window,
) -> DesktopActionResult:
    """Maximize, minimize, or restore the active foreground window (or a named open app window)."""
    mode = (state or "maximize").strip().lower()
    if mode not in ("maximize", "minimize", "restore"):
        mode = "maximize"

    sw_cmd = {
        "maximize": SW_MAXIMIZE,
        "minimize": SW_MINIMIZE,
        "restore": SW_RESTORE,
    }[mode]

    target_win: Optional[winapi.WindowInfo] = None
    target_pname = ""
    clean_target = (target or "").strip().strip('"\'.,!?')

    if clean_target:
        windows = _list_switchable_windows(enum_windows_fn=enum_windows_fn, proc_name_fn=proc_name_fn)
        q_norm = _norm_folder_token(clean_target)
        app_key = normalize_app_key(clean_target)
        for win, pname in windows:
            canon = _canonical_app_for_process_name(pname)
            stem_norm = _norm_folder_token(Path(pname).stem) if pname else ""
            if (
                (app_key and canon == app_key)
                or (q_norm and q_norm in _norm_folder_token(win.title))
                or (len(q_norm) >= 3 and stem_norm and q_norm in stem_norm)
            ):
                target_win = win
                target_pname = pname
                break
        if target_win is None:
            return DesktopActionResult(
                ok=False,
                summary=f"I couldn't find an open '{clean_target}' window to {mode}.",
                detail="window_state target not found",
            )
    else:
        fg = foreground_fn()
        if fg is None or not fg.hwnd or fg.pid == os.getpid() or not (fg.title or "").strip():
            return DesktopActionResult(
                ok=False,
                summary=f"There is no active window focused to {mode}.",
                detail="no foreground window",
            )
        pname = proc_name_fn(fg.pid)
        cls = fg.class_name or ""
        if cls in winapi.SHELL_AND_UWP_CLOAK_EXCLUDED_CLASSES or (
            pname in _PROTECTED_CLOSE_PROCESSES and not (pname == "explorer.exe" and cls == "CabinetWClass")
        ):
            return DesktopActionResult(
                ok=False,
                summary=f"I won't {mode} the Windows desktop or taskbar.",
                detail=f"protected shell hwnd={fg.hwnd}",
            )
        target_win = fg
        target_pname = pname

    canon = _canonical_app_for_process_name(target_pname)
    label = _human_foreground_label(canon, target_pname, target_win.title)

    show_window_fn(target_win.hwnd, sw_cmd)
    if mode in ("maximize", "restore") and clean_target:
        focus_fn(target_win.hwnd)

    past = {"maximize": "Maximized", "minimize": "Minimized", "restore": "Restored"}[mode]
    return DesktopActionResult(
        ok=True,
        summary=f"Done! {past} {label}.",
        detail=f"window_state={mode} hwnd={target_win.hwnd} proc={target_pname}",
        app_canonical=canon,
    )


# --- Smart Browser Tab Switching by Name (UIA Top Tab Strip + SelectionItemPattern) ---

_BROWSER_TAB_SITE_CLUES: dict[str, tuple[str, ...]] = {
    "spotify": ("spotify", " • ", "audio playing"),
    "github": ("github", "your repositories", "pull requests"),
    "onlinejobs": ("onlinejobs", "olj"),
    "onlinejobs.ph": ("onlinejobs", "olj"),
    "online jobs": ("onlinejobs", "olj"),
    "olj": ("onlinejobs", "olj"),
    "youtube": ("youtube",),
    "yt": ("youtube",),
    "tiktok": ("tiktok",),
    "tik tok": ("tiktok",),
    "facebook": ("facebook",),
    "fb": ("facebook",),
    "gmail": ("gmail", "inbox"),
    "chatgpt": ("chatgpt",),
    "chat gpt": ("chatgpt",),
    "jobstreet": ("jobstreet",),
    "shopee": ("shopee",),
    "lazada": ("lazada",),
}


def _score_browser_tab_match(target: str, tab_name: str) -> Optional[int]:
    """Score how well a browser tab title matches `target` (lower is better; None = no match)."""
    q_low = re.sub(r"\s+", " ", (target or "").strip().lower()).strip(" .,:;!?")
    t_low = re.sub(r"\s+", " ", (tab_name or "").strip().lower())
    if not q_low or not t_low:
        return None
    q_norm = _norm_folder_token(q_low)
    t_norm = _norm_folder_token(t_low)

    if t_low == q_low or (q_norm and t_norm == q_norm):
        return 0
    if len(q_low) >= 2 and re.search(rf"\b{re.escape(q_low)}\b", t_low):
        return 10
    if len(q_norm) >= 3 and q_norm in t_norm:
        return 20

    # Dynamic-title site clues (e.g. Spotify shows "Song • Artist - Audio playing"; GitHub shows "Your Repositories")
    clues = _BROWSER_TAB_SITE_CLUES.get(q_low) or _BROWSER_TAB_SITE_CLUES.get(q_norm)
    if clues:
        for idx, clue in enumerate(clues):
            if clue in t_low:
                return 30 + idx * 10

    if len(q_norm) >= 4:
        tokens = [_norm_folder_token(seg) for seg in re.split(r"[\s\-—–|:/\\.•]+", tab_name) if seg.strip()]
        best = max((SequenceMatcher(None, q_norm, tok).ratio() for tok in tokens if tok), default=0.0)
        if best >= 0.78:
            return 60 + int((1.0 - best) * 100)
    return None


def _select_uia_tab_item(elem: ctypes.c_void_p, hwnd: int, rect: tuple[int, int, int, int]) -> bool:
    """Activate a Chrome/Edge UIA TabItem via SelectionItemPattern::Select (vt[3]) or Invoke/click fallback."""
    pat = ctypes.c_void_p()
    hr = int(
        _uia_vt(elem, 16, ctypes.c_long, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p))(
            elem, _UIA_SELECTIONITEM_PATTERN_ID, ctypes.byref(pat)
        )
    )
    if hr >= 0 and pat.value:
        try:
            # IUIAutomationSelectionItemPattern::Select = vt[3]
            hr_sel = int(_uia_vt(pat, 3, ctypes.c_long)(pat))
            if hr_sel >= 0:
                return True
        finally:
            _uia_release(pat)

    return _invoke_uia_button(elem, hwnd, rect)


def _list_browser_top_strip_tabs_uia(hwnd: int) -> list[tuple[str, tuple[int, int, int, int]]]:
    """Enumerate visible top-strip browser TabItems inside `hwnd` via UIA (excludes page content role=tab)."""
    if not hwnd:
        return []
    win_rect = wintypes.RECT()
    has_win_rect = bool(_user32.GetWindowRect(hwnd, ctypes.byref(win_rect)))
    tabs: list[tuple[str, tuple[int, int, int, int]]] = []
    with _uia_session() as uia:
        if uia is None:
            return []
        root = ctypes.c_void_p()
        hr = int(_uia_vt(uia, 6, ctypes.c_long, wintypes.HWND, ctypes.POINTER(ctypes.c_void_p))(uia, hwnd, ctypes.byref(root)))
        if hr < 0 or not root.value:
            return []
        cond = ctypes.c_void_p()
        arr = ctypes.c_void_p()
        try:
            hr_c = int(
                _uia_vt(uia, 23, ctypes.c_long, ctypes.c_int, _VARIANT, ctypes.POINTER(ctypes.c_void_p))(
                    uia,
                    _UIA_CONTROL_TYPE_PROPERTY_ID,
                    _VARIANT(vt=_VT_I4, val=_VARIANT_VAL(i4_val=_UIA_CTRL_TABITEM)),
                    ctypes.byref(cond),
                )
            )
            if hr_c < 0 or not cond.value:
                return []
            hr_a = int(
                _uia_vt(root, 6, ctypes.c_long, ctypes.c_int, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))(
                    root, _UIA_TREESCOPE_DESCENDANTS, cond, ctypes.byref(arr)
                )
            )
            if hr_a < 0 or not arr.value:
                return []
            length = ctypes.c_int(0)
            _uia_vt(arr, 3, ctypes.c_long, ctypes.POINTER(ctypes.c_int))(arr, ctypes.byref(length))
            for idx in range(min(120, max(0, int(length.value)))):
                item = ctypes.c_void_p()
                _uia_vt(arr, 4, ctypes.c_long, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p))(
                    arr, idx, ctypes.byref(item)
                )
                if not item.value:
                    continue
                try:
                    nm = _uia_read_bstr_prop(item, 23)
                    if not nm:
                        continue
                    rect = wintypes.RECT()
                    hr_r = int(_uia_vt(item, 43, ctypes.c_long, ctypes.POINTER(wintypes.RECT))(item, ctypes.byref(rect)))
                    if hr_r < 0:
                        continue
                    if (int(rect.right) - int(rect.left)) < 10:
                        continue
                    # Strict top tab-strip filter: exclude in-page web <div role="tab"> chips!
                    if has_win_rect and int(rect.top) > int(win_rect.top) + 95:
                        continue
                    tabs.append((nm, (int(rect.left), int(rect.top), int(rect.right), int(rect.bottom))))
                finally:
                    _uia_release(item)
        finally:
            _uia_release(arr)
            _uia_release(cond)
            _uia_release(root)
    return tabs


def _select_browser_tab_by_index_uia(hwnd: int, target_tab_name: str) -> bool:
    """Locate and activate the top-strip TabItem matching `target_tab_name` inside `hwnd`."""
    if not hwnd or not target_tab_name:
        return False
    win_rect = wintypes.RECT()
    has_win_rect = bool(_user32.GetWindowRect(hwnd, ctypes.byref(win_rect)))
    with _uia_session() as uia:
        if uia is None:
            return False
        root = ctypes.c_void_p()
        hr = int(_uia_vt(uia, 6, ctypes.c_long, wintypes.HWND, ctypes.POINTER(ctypes.c_void_p))(uia, hwnd, ctypes.byref(root)))
        if hr < 0 or not root.value:
            return False
        cond = ctypes.c_void_p()
        arr = ctypes.c_void_p()
        try:
            hr_c = int(
                _uia_vt(uia, 23, ctypes.c_long, ctypes.c_int, _VARIANT, ctypes.POINTER(ctypes.c_void_p))(
                    uia,
                    _UIA_CONTROL_TYPE_PROPERTY_ID,
                    _VARIANT(vt=_VT_I4, val=_VARIANT_VAL(i4_val=_UIA_CTRL_TABITEM)),
                    ctypes.byref(cond),
                )
            )
            if hr_c < 0 or not cond.value:
                return False
            hr_a = int(
                _uia_vt(root, 6, ctypes.c_long, ctypes.c_int, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))(
                    root, _UIA_TREESCOPE_DESCENDANTS, cond, ctypes.byref(arr)
                )
            )
            if hr_a < 0 or not arr.value:
                return False
            length = ctypes.c_int(0)
            _uia_vt(arr, 3, ctypes.c_long, ctypes.POINTER(ctypes.c_int))(arr, ctypes.byref(length))
            for idx in range(min(120, max(0, int(length.value)))):
                item = ctypes.c_void_p()
                _uia_vt(arr, 4, ctypes.c_long, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p))(
                    arr, idx, ctypes.byref(item)
                )
                if not item.value:
                    continue
                try:
                    nm = _uia_read_bstr_prop(item, 23)
                    if nm != target_tab_name:
                        continue
                    rect = wintypes.RECT()
                    hr_r = int(_uia_vt(item, 43, ctypes.c_long, ctypes.POINTER(wintypes.RECT))(item, ctypes.byref(rect)))
                    if hr_r < 0:
                        continue
                    if has_win_rect and int(rect.top) > int(win_rect.top) + 95:
                        continue
                    return _select_uia_tab_item(
                        item, hwnd, (int(rect.left), int(rect.top), int(rect.right), int(rect.bottom))
                    )
                finally:
                    _uia_release(item)
        finally:
            _uia_release(arr)
            _uia_release(cond)
            _uia_release(root)
    return False


def switch_browser_tab_by_name(
    target: str,
    enum_windows_fn: Callable[[], list[winapi.WindowInfo]] = winapi.enumerate_windows,
    proc_name_fn: Callable[[int], str] = _default_proc_name_for_pid,
    focus_fn: Callable[[int], bool] = focus_window,
    list_tabs_fn: Callable[[int], list[tuple[str, tuple[int, int, int, int]]]] = _list_browser_top_strip_tabs_uia,
    select_tab_fn: Callable[[int, str], bool] = _select_browser_tab_by_index_uia,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Optional[DesktopActionResult]:
    """Find and switch directly to any open browser tab matching `target` (no tab counting needed!)."""
    query = (target or "").strip().strip('"\'.,!?')
    if not query:
        return None

    my_pid = os.getpid()
    browser_wins: list[tuple[winapi.WindowInfo, str]] = []
    for w in enum_windows_fn():
        if w.pid == my_pid or not w.is_visible or not (w.title or "").strip():
            continue
        pname = proc_name_fn(w.pid)
        if pname in _BROWSER_PROCESS_NAMES:
            browser_wins.append((w, pname))

    if not browser_wins:
        return None

    best_score: Optional[tuple[int, int]] = None
    best_pick: Optional[tuple[winapi.WindowInfo, str, str]] = None
    order = 0
    for win, pname in browser_wins:
        for tab_name, _rect in list_tabs_fn(win.hwnd):
            sc = _score_browser_tab_match(query, tab_name)
            if sc is not None:
                cand_key = (sc, order)
                if best_score is None or cand_key < best_score:
                    best_score = cand_key
                    best_pick = (win, pname, tab_name)
            order += 1

    if best_pick is None:
        return None

    win, pname, tab_name = best_pick
    focus_fn(win.hwnd)
    sleep_fn(0.08)
    ok_sel = select_tab_fn(win.hwnd, tab_name)
    canon = _canonical_app_for_process_name(pname) or "chrome"
    short_tab = tab_name[:42].rstrip() + ("..." if len(tab_name) > 42 else "")
    if not ok_sel:
        return DesktopActionResult(
            ok=False,
            summary=f"I found the {short_tab} tab, but couldn't switch to it.",
            detail=f"browser_tab_select_failed hwnd={win.hwnd} tab={tab_name!r}",
            app_canonical=canon,
        )
    return DesktopActionResult(
        ok=True,
        summary=f"Done! Switched to {short_tab}.",
        detail=f"browser_tab hwnd={win.hwnd} tab={tab_name!r}",
        app_canonical=canon,
    )


# --- Custom Spotify Web Control (Play Liked Songs + Exact Verified Song-by-Artist Search & Play) ---

_SPOTIFY_LIKED_SONGS_URL = "https://open.spotify.com/collection/tracks"
_SPOTIFY_PLAY_BY_RE = re.compile(r"^(play|pause)\s+(.+?)\s+by\s+(.+)$", re.IGNORECASE)
_SPOTIFY_UNWANTED_VERSION_TOKENS: tuple[str, ...] = (
    "karaoke",
    "tribute",
    "cover",
    "instrumental",
    "lullaby",
    "slowed",
    "sped up",
    "8d audio",
    "piano version",
    "music box",
    "ringtone",
    "remix",
)


_SPOTIFY_SONG_HOMOPHONES: dict[str, str] = {
    "u": "you",
    "ur": "your",
    "r": "are",
    "2": "two",
    "4": "for",
    "8": "eight",
    "n": "and",
    "cuz": "because",
    "wanna": "want to",
    "gonna": "going to",
}

_SPOTIFY_ARTIST_PHONETIC_FIXES: dict[str, str] = {
    "laney": "LANY",
    "lanie": "LANY",
    "lanny": "LANY",
    "layna": "LANY",
    "lenny": "LANY",
    "bruno marz": "Bruno Mars",
    "taylor swif": "Taylor Swift",
    "ed sheer": "Ed Sheeran",
    "the weekend": "The Weeknd",
    "weekend": "The Weeknd",
}


def _norm_spotify_text(text: str) -> str:
    """Normalize a song or artist string cleanly for strict comparison (strips punctuation, extra spaces)."""
    clean = (text or "").strip().lower()
    clean = clean.replace("&", " and ")
    clean = re.sub(r"['’`\".,!?;:/\\()\[\]\-–—•]+", " ", clean)
    clean = re.sub(r"\s+", " ", clean).strip()
    return clean


def _fold_spotify_homophones(norm_text: str) -> str:
    """Fold spoken music homophones ('u' -> 'you', '8' -> 'eight', 'n' -> 'and') cleanly."""
    words = [_SPOTIFY_SONG_HOMOPHONES.get(w, w) for w in (norm_text or "").split()]
    return " ".join(words)


def _consonant_skeleton(norm_text: str) -> str:
    """Return collapsed consonant skeleton (e.g. 'layna' -> 'ln', 'lany' -> 'ln', 'league' -> 'lg')."""
    compact = re.sub(r"[^a-z0-9]", "", (norm_text or "").lower())
    compact = compact.replace("ph", "f").replace("ck", "k").replace("qu", "k").replace("x", "ks")
    if not compact:
        return ""
    first = compact[0]
    rest = re.sub(r"[aeiouyh]+", "", compact[1:])
    skel = first + rest
    return re.sub(r"([a-z0-9])\1+", r"\1", skel)


def _strip_track_edition_suffix(title: str) -> str:
    """Strip parenthetical / dash edition suffixes like '(Remastered)' or '- Bonus Track' for base title comparison."""
    base = re.sub(r"\s*[\(\[].*?[\)\]]\s*", " ", (title or "").strip())
    base = re.split(r"\s+-\s+", base, maxsplit=1)[0]
    return _norm_spotify_text(base)


def _phonetic_spotify_artist(norm_text: str) -> str:
    """Light phonetic fold for Whisper artist spellings (e.g. 'lanie'/'laney'/'lanny'/'layna' -> 'lany', 'marz' -> 'mars')."""
    compact = (norm_text or "").replace(" ", "")
    compact = re.sub(r"([a-z])\1+", r"\1", compact)  # collapse double letters (lanny -> lany)
    compact = compact.replace("ph", "f")
    compact = re.sub(r"(?:ie|ey|ee|i)$", "y", compact)
    compact = re.sub(r"z$", "s", compact)
    return compact


def _score_spotify_artist_match(req_artist: str, cand_artist: str) -> Optional[int]:
    """Return match score (lower is better) if `cand_artist` matches `req_artist`, else None."""
    req_norm = _norm_spotify_text(req_artist)
    cand_norm = _norm_spotify_text(cand_artist)
    if not req_norm or not cand_norm:
        return None
    parts = [
        _norm_spotify_text(p)
        for p in re.split(r"\s*,\s*|\s+feat\.?\s+|\s+ft\.?\s+", cand_artist, flags=re.IGNORECASE)
        if p.strip()
    ] or [cand_norm]

    req_compact = req_norm.replace(" ", "")
    req_phon = _phonetic_spotify_artist(req_norm)
    req_skel = _consonant_skeleton(req_norm)

    for idx, part in enumerate(parts):
        part_compact = part.replace(" ", "")
        if part == req_norm or (len(req_compact) >= 3 and part_compact == req_compact):
            return 0 if idx == 0 else 5
        if len(req_phon) >= 3 and _phonetic_spotify_artist(part) == req_phon:
            return 8 if idx == 0 else 12
        # Consonant-skeleton match for short/vowel-shifted Whisper spellings (e.g. "Layna" -> "LANY" -> "ln")
        if (
            len(req_skel) >= 2
            and _consonant_skeleton(part) == req_skel
            and req_compact[:1] == part_compact[:1]
            and abs(len(req_compact) - len(part_compact)) <= 2
            and SequenceMatcher(None, req_compact, part_compact).ratio() >= 0.60
        ):
            return 14 if idx == 0 else 18

    req_words = req_norm.split()
    if len(req_words) >= 2 and len(req_norm) >= 5 and re.search(rf"\b{re.escape(req_norm)}\b", cand_norm):
        return 16

    best_ratio = max(
        (SequenceMatcher(None, req_compact, p.replace(" ", "")).ratio() for p in parts if p),
        default=0.0,
    )
    if len(req_compact) >= 4 and best_ratio >= 0.82:
        return 24 + int((1.0 - best_ratio) * 100)
    if len(req_compact) >= 3 and best_ratio >= 0.78 and req_compact[:1] == parts[0].replace(" ", "")[:1]:
        return 32 + int((1.0 - best_ratio) * 100)
    return None


def _score_spotify_song_match(req_song: str, cand_song: str, artist_exact: bool = False) -> Optional[int]:
    """Return match score (lower is better) if `cand_song` matches `req_song`, else None."""
    req_norm = _norm_spotify_text(req_song)
    cand_norm = _norm_spotify_text(cand_song)
    cand_base = _strip_track_edition_suffix(cand_song)
    if not req_norm or not cand_norm:
        return None

    req_fold = _fold_spotify_homophones(req_norm)
    cand_fold = _fold_spotify_homophones(cand_norm)
    cand_base_fold = _fold_spotify_homophones(cand_base)

    req_compact = req_fold.replace(" ", "")
    req_words = req_fold.split()
    cand_words = cand_fold.split()
    cand_base_words = cand_base_fold.split()

    if cand_fold == req_fold or (len(req_compact) >= 2 and cand_fold.replace(" ", "") == req_compact):
        return 0
    if cand_base_fold == req_fold or (len(req_compact) >= 2 and cand_base_fold.replace(" ", "") == req_compact):
        return 6
    if len(req_words) >= 2 and all(w in cand_base_words for w in req_words):
        extra = abs(len(cand_base_words) - len(req_words))
        if extra <= 3:
            return 12 + extra * 4
    if len(req_fold) >= 3 and re.search(rf"\b{re.escape(req_fold)}\b", cand_base_fold):
        extra = max(0, len(cand_base_words) - len(req_words))
        if extra <= 3:
            return 16 + extra * 4

    # High word-overlap tolerance when artist is verified (e.g. "Out of My Week" vs "Out Of My League" -> 3/4 words exact!)
    if len(req_words) >= 3 and len(cand_base_words) >= 3:
        req_set = set(req_words)
        cand_set = set(cand_base_words)
        overlap = len(req_set & cand_set)
        denom = max(len(req_set), len(cand_set))
        if overlap / float(denom) >= 0.72:
            return 22 + int((1.0 - overlap / float(denom)) * 40)

    ratio_full = SequenceMatcher(None, req_fold, cand_fold).ratio()
    ratio_base = SequenceMatcher(None, req_fold, cand_base_fold).ratio()
    best_ratio = max(ratio_full, ratio_base)
    if len(req_compact) >= 4 and best_ratio >= 0.78:
        return 26 + int((1.0 - best_ratio) * 100)

    # Short 3-char song-title tolerance when artist is verified (e.g. "XSL" -> "XXL" by LANY!)
    if artist_exact and len(req_compact) == 3 and len(cand_base_fold.replace(" ", "")) == 3:
        cb = cand_base_fold.replace(" ", "")
        same_pos = sum(1 for a, b in zip(req_compact, cb) if a == b)
        if same_pos >= 2:
            return 24

    # Single-word acoustic/consonant tolerance when artist is verified (e.g. "Start" -> "Stuck" by LANY!)
    if artist_exact and len(req_words) == 1 and len(cand_base_words) == 1 and len(req_compact) >= 4:
        cb = cand_base_words[0]
        if best_ratio >= 0.58 and req_compact[:2] == cb[:2] and abs(len(req_compact) - len(cb)) <= 2:
            return 34 + int((1.0 - best_ratio) * 60)

    return None


def _score_spotify_song_artist_button(
    button_name: str,
    requested_song: str,
    requested_artist: str,
) -> Optional[tuple[int, str, str, str]]:
    """Verify a Spotify Web `'Play/Pause <Song> by <Artist>'` UIA button strictly matches BOTH song & artist.

    Returns `(score, verb, matched_song, matched_artist)` (lower score is better) or None if not a verified match.
    Rejects covers/karaoke/tributes/wrong artists so only the real track by the requested artist plays!
    """
    m = _SPOTIFY_PLAY_BY_RE.match((button_name or "").strip())
    if not m:
        return None
    verb = m.group(1).lower()
    raw_song = m.group(2).strip()
    raw_artist = m.group(3).strip()

    req_song_norm = _norm_spotify_text(requested_song)
    req_artist_norm = _norm_spotify_text(requested_artist)
    if not req_song_norm or not req_artist_norm:
        return None

    req_combined = f"{req_song_norm} {req_artist_norm}"
    cand_combined = f"{raw_song.lower()} {raw_artist.lower()}"

    # Reject karaoke/tribute/cover/instrumental/slowed/remix UNLESS the user explicitly requested that keyword
    for bad in _SPOTIFY_UNWANTED_VERSION_TOKENS:
        if bad in cand_combined and bad not in req_combined:
            return None

    artist_score = _score_spotify_artist_match(requested_artist, raw_artist)
    if artist_score is None:
        return None

    song_score = _score_spotify_song_match(requested_song, raw_song, artist_exact=(artist_score <= 18))
    if song_score is None:
        return None

    # Slight penalty for Live / Acoustic versions unless the user explicitly asked for them
    edition_pen = 0
    for ed in ("live", "acoustic", "demo", "commentary", "radio edit"):
        if ed in raw_song.lower() and ed not in req_song_norm:
            edition_pen += 15

    cand_song_words = _norm_spotify_text(raw_song).split()
    req_song_words = req_song_norm.split()
    total_score = song_score * 2 + artist_score * 2 + edition_pen + min(20, max(0, len(cand_song_words) - len(req_song_words)))
    return (total_score, verb, raw_song, raw_artist)


def _extract_visible_spotify_artists(buttons: list[tuple[str, tuple[int, int, int, int]]]) -> list[str]:
    """Extract real artist names visible in the user's Spotify sidebar/rows (e.g. 'Play LANY', 'Play XXL by LANY')."""
    artists: list[str] = []
    seen: set[str] = set()
    for nm, _rc in buttons:
        m_by = _SPOTIFY_PLAY_BY_RE.match((nm or "").strip())
        if m_by:
            art = m_by.group(3).strip()
            for part in re.split(r"\s*,\s*", art):
                p = part.strip()
                if p and p.lower() not in seen:
                    seen.add(p.lower())
                    artists.append(p)
        elif nm.lower().startswith("play ") and "liked songs" not in nm.lower() and "playlist" not in nm.lower():
            cand = nm[5:].strip()
            if 2 <= len(cand) <= 32 and cand.lower() not in seen:
                seen.add(cand.lower())
                artists.append(cand)
    return artists


def resolve_spotify_song_artist_via_catalog(
    song: str,
    artist: str,
    visible_artists: Optional[list[str]] = None,
    itunes_fetch_fn: Optional[Callable[[str, str, int], list[tuple[str, str]]]] = None,
) -> tuple[str, str]:
    """Self-correct noisy Whisper `(song, artist)` against visible Spotify artists & Apple iTunes discography.

    Example: ('XSL', 'LANY') -> ('XXL', 'LANY'); ('Out of My Week', 'Layna') -> ('Out Of My League', 'LANY').
    Returns `(canonical_song, canonical_artist)` (falls back cleanly to original inputs if offline/unmatched).
    """
    clean_song = (song or "").strip()
    clean_artist = (artist or "").strip()
    if not clean_song or not clean_artist:
        return clean_song, clean_artist

    # 1. Snap known Whisper phonetic artist spellings (e.g. "Layna"/"Laney" -> "LANY")
    art_low = _norm_spotify_text(clean_artist)
    snapped_artist = _SPOTIFY_ARTIST_PHONETIC_FIXES.get(art_low, clean_artist)

    # 2. Also snap against real artists visible in the user's own Spotify Library/screen!
    if visible_artists and snapped_artist == clean_artist:
        best_vis: Optional[tuple[int, str]] = None
        for v_art in visible_artists:
            sc = _score_spotify_artist_match(clean_artist, v_art)
            if sc is not None and sc <= 24 and (best_vis is None or sc < best_vis[0]):
                best_vis = (sc, v_art)
        if best_vis is not None:
            snapped_artist = best_vis[1]

    def _default_itunes_fetch(term: str, attribute: str, limit: int) -> list[tuple[str, str]]:
        params = f"term={quote_plus(term)}&entity=song&limit={limit}"
        if attribute:
            params += f"&attribute={quote_plus(attribute)}"
        url = f"https://itunes.apple.com/search?{params}"
        req = urllib.request.Request(url, headers={"User-Agent": "KABOOM-Remote/1.5"})
        try:
            with urllib.request.urlopen(req, timeout=2.5) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
        except Exception:
            return []
        out: list[tuple[str, str]] = []
        for item in data.get("results", []):
            tn = str(item.get("trackName") or "").strip()
            an = str(item.get("artistName") or "").strip()
            if tn and an:
                out.append((tn, an))
        return out

    fetcher = itunes_fetch_fn or _default_itunes_fetch

    # 3. Fast combined lookup (~40ms) first; only fetch full artist discography if fast lookup didn't find a strong match!
    def _pick_best(cands: list[tuple[str, str]]) -> Optional[tuple[int, str, str]]:
        best: Optional[tuple[int, str, str]] = None
        for cand_song, cand_artist in cands:
            scored = _score_spotify_song_artist_button(f"Play {cand_song} by {cand_artist}", clean_song, snapped_artist)
            if scored is not None:
                sc, _verb, m_song, m_artist = scored
                if best is None or sc < best[0]:
                    best = (sc, m_song, m_artist)
        return best

    fast_hit = _pick_best(fetcher(f"{clean_song} {snapped_artist}", "", 10))
    if fast_hit is not None and fast_hit[0] <= 24:
        return fast_hit[1], fast_hit[2]

    discog_hit = _pick_best(fetcher(snapped_artist, "artistTerm", 80))
    best_match = fast_hit
    if discog_hit is not None and (best_match is None or discog_hit[0] < best_match[0]):
        best_match = discog_hit

    if best_match is not None:
        return best_match[1], best_match[2]
    return clean_song, snapped_artist


def _list_spotify_uia_buttons(hwnd: int) -> list[tuple[str, tuple[int, int, int, int]]]:
    """Enumerate accessible UIA Buttons inside a browser window hosting Spotify Web."""
    if not hwnd:
        return []
    buttons: list[tuple[str, tuple[int, int, int, int]]] = []
    with _uia_session() as uia:
        if uia is None:
            return []
        root = ctypes.c_void_p()
        hr = int(_uia_vt(uia, 6, ctypes.c_long, wintypes.HWND, ctypes.POINTER(ctypes.c_void_p))(uia, hwnd, ctypes.byref(root)))
        if hr < 0 or not root.value:
            return []
        cond = ctypes.c_void_p()
        arr = ctypes.c_void_p()
        try:
            hr_c = int(
                _uia_vt(uia, 23, ctypes.c_long, ctypes.c_int, _VARIANT, ctypes.POINTER(ctypes.c_void_p))(
                    uia,
                    _UIA_CONTROL_TYPE_PROPERTY_ID,
                    _VARIANT(vt=_VT_I4, val=_VARIANT_VAL(i4_val=_UIA_CTRL_BUTTON)),
                    ctypes.byref(cond),
                )
            )
            if hr_c < 0 or not cond.value:
                return []
            hr_a = int(
                _uia_vt(root, 6, ctypes.c_long, ctypes.c_int, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))(
                    root, _UIA_TREESCOPE_DESCENDANTS, cond, ctypes.byref(arr)
                )
            )
            if hr_a < 0 or not arr.value:
                return []
            length = ctypes.c_int(0)
            _uia_vt(arr, 3, ctypes.c_long, ctypes.POINTER(ctypes.c_int))(arr, ctypes.byref(length))
            for idx in range(min(320, max(0, int(length.value)))):
                item = ctypes.c_void_p()
                _uia_vt(arr, 4, ctypes.c_long, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p))(
                    arr, idx, ctypes.byref(item)
                )
                if not item.value:
                    continue
                try:
                    nm = _uia_read_bstr_prop(item, 23)
                    if not nm:
                        continue
                    rect = wintypes.RECT()
                    hr_r = int(_uia_vt(item, 43, ctypes.c_long, ctypes.POINTER(wintypes.RECT))(item, ctypes.byref(rect)))
                    if hr_r < 0:
                        continue
                    buttons.append((nm, (int(rect.left), int(rect.top), int(rect.right), int(rect.bottom))))
                finally:
                    _uia_release(item)
        finally:
            _uia_release(arr)
            _uia_release(cond)
            _uia_release(root)
    return buttons


def _invoke_spotify_uia_button_by_name(
    hwnd: int,
    target_name: str,
    prefer_main_pane: bool = True,
) -> bool:
    """Locate a UIA Button matching `target_name` inside `hwnd` and invoke it via InvokePattern."""
    if not hwnd or not target_name:
        return False
    win_rect = wintypes.RECT()
    has_win_rect = bool(_user32.GetWindowRect(hwnd, ctypes.byref(win_rect)))
    with _uia_session() as uia:
        if uia is None:
            return False
        root = ctypes.c_void_p()
        hr = int(_uia_vt(uia, 6, ctypes.c_long, wintypes.HWND, ctypes.POINTER(ctypes.c_void_p))(uia, hwnd, ctypes.byref(root)))
        if hr < 0 or not root.value:
            return False
        cond = ctypes.c_void_p()
        arr = ctypes.c_void_p()
        matches: list[tuple[int, ctypes.c_void_p, tuple[int, int, int, int]]] = []
        try:
            hr_c = int(
                _uia_vt(uia, 23, ctypes.c_long, ctypes.c_int, _VARIANT, ctypes.POINTER(ctypes.c_void_p))(
                    uia,
                    _UIA_CONTROL_TYPE_PROPERTY_ID,
                    _VARIANT(vt=_VT_I4, val=_VARIANT_VAL(i4_val=_UIA_CTRL_BUTTON)),
                    ctypes.byref(cond),
                )
            )
            if hr_c < 0 or not cond.value:
                return False
            hr_a = int(
                _uia_vt(root, 6, ctypes.c_long, ctypes.c_int, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))(
                    root, _UIA_TREESCOPE_DESCENDANTS, cond, ctypes.byref(arr)
                )
            )
            if hr_a < 0 or not arr.value:
                return False
            length = ctypes.c_int(0)
            _uia_vt(arr, 3, ctypes.c_long, ctypes.POINTER(ctypes.c_int))(arr, ctypes.byref(length))
            for idx in range(min(320, max(0, int(length.value)))):
                item = ctypes.c_void_p()
                _uia_vt(arr, 4, ctypes.c_long, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p))(
                    arr, idx, ctypes.byref(item)
                )
                if not item.value:
                    continue
                keep = False
                try:
                    nm = _uia_read_bstr_prop(item, 23)
                    if nm != target_name:
                        continue
                    rect = wintypes.RECT()
                    hr_r = int(_uia_vt(item, 43, ctypes.c_long, ctypes.POINTER(wintypes.RECT))(item, ctypes.byref(rect)))
                    if hr_r < 0:
                        continue
                    rc = (int(rect.left), int(rect.top), int(rect.right), int(rect.bottom))
                    w = rc[2] - rc[0]
                    h = rc[3] - rc[1]
                    if w <= 0 or h <= 0:
                        continue
                    # Rank: prefer visible main-pane button (x > win_left + 260) and larger primary Play button
                    in_main = 0 if (prefer_main_pane and (not has_win_rect or rc[0] > int(win_rect.left) + 260)) else 1
                    on_screen = 0 if (not has_win_rect or (rc[1] >= int(win_rect.top) and rc[3] <= int(win_rect.bottom))) else 1
                    rank = on_screen * 1000 + in_main * 100 - min(80, w)
                    matches.append((rank, item, rc))
                    keep = True
                finally:
                    if not keep:
                        _uia_release(item)
            if not matches:
                return False
            matches.sort(key=lambda t: t[0])
            for _rank, el, rc in matches:
                if _invoke_uia_button(el, hwnd, rc):
                    return True
            return False
        finally:
            for _rank, el, _rc in matches:
                _uia_release(el)
            _uia_release(arr)
            _uia_release(cond)
            _uia_release(root)


def _navigate_browser_tab_url(
    hwnd: int,
    url: str,
    foreground_fn: Callable[[], Optional[winapi.WindowInfo]] = _get_foreground_window_info,
    focus_fn: Callable[[int], bool] = focus_window,
    clipboard_fn: Callable[[str], bool] = _set_clipboard_unicode_text,
    key_combo_fn: Callable[[list[int]], bool] = _send_key_combo,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> bool:
    """Safely navigate an already-focused browser window's active tab to `url` via Ctrl+L -> paste -> Enter."""
    if not hwnd or not url.startswith("https://"):
        return False
    focus_fn(hwnd)
    sleep_fn(0.10)
    fg = foreground_fn()
    if fg is None or int(fg.hwnd) != int(hwnd):
        return False
    if not clipboard_fn(url):
        return False
    if not key_combo_fn([VK_CONTROL, ord("L")]):
        return False
    sleep_fn(0.10)
    fg2 = foreground_fn()
    if fg2 is None or int(fg2.hwnd) != int(hwnd):
        return False
    if not key_combo_fn([VK_CONTROL, ord("V")]):
        return False
    sleep_fn(0.08)
    return bool(key_combo_fn([VK_RETURN]))


def _find_active_browser_hwnd(
    foreground_fn: Callable[[], Optional[winapi.WindowInfo]],
    enum_windows_fn: Callable[[], list[winapi.WindowInfo]],
    proc_name_fn: Callable[[int], str],
) -> Optional[int]:
    fg = foreground_fn()
    if fg is not None and fg.hwnd and proc_name_fn(fg.pid) in _BROWSER_PROCESS_NAMES:
        return int(fg.hwnd)
    for w in enum_windows_fn():
        if w.is_visible and (w.title or "").strip() and proc_name_fn(w.pid) in _BROWSER_PROCESS_NAMES:
            return int(w.hwnd)
    return None


def spotify_play_liked_songs(
    shuffle: bool = False,
    foreground_fn: Callable[[], Optional[winapi.WindowInfo]] = _get_foreground_window_info,
    enum_windows_fn: Callable[[], list[winapi.WindowInfo]] = winapi.enumerate_windows,
    proc_name_fn: Callable[[int], str] = _default_proc_name_for_pid,
    focus_fn: Callable[[int], bool] = focus_window,
    switch_tab_fn: Optional[Callable[[str], Optional[DesktopActionResult]]] = None,
    open_url_fn: Optional[Callable[[str], DesktopActionResult]] = None,
    list_buttons_fn: Callable[[int], list[tuple[str, tuple[int, int, int, int]]]] = _list_spotify_uia_buttons,
    invoke_button_fn: Callable[[int, str, bool], bool] = _invoke_spotify_uia_button_by_name,
    navigate_url_fn: Optional[Callable[[int, str], bool]] = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> DesktopActionResult:
    """Play all Liked Songs on Spotify Web in Chrome (reuses existing Spotify tab or opens Liked Songs)."""
    tab_switcher = switch_tab_fn or (
        lambda q: switch_browser_tab_by_name(
            q, enum_windows_fn=enum_windows_fn, proc_name_fn=proc_name_fn, focus_fn=focus_fn
        )
    )
    url_opener = open_url_fn or (lambda u: open_website(u))
    url_nav = navigate_url_fn or (
        lambda h, u: _navigate_browser_tab_url(h, u, foreground_fn=foreground_fn, focus_fn=focus_fn, sleep_fn=sleep_fn)
    )

    tab_res = tab_switcher("spotify")
    chrome_hwnd: Optional[int] = None
    had_spotify_tab = bool(tab_res is not None and tab_res.ok)

    if had_spotify_tab:
        sleep_fn(0.18)
        chrome_hwnd = _find_active_browser_hwnd(foreground_fn, enum_windows_fn, proc_name_fn)
        if chrome_hwnd:
            buttons = list_buttons_fn(chrome_hwnd)
            btn_names = {nm for nm, _rc in buttons}
            if shuffle and "Enable Shuffle for Liked Songs" in btn_names:
                invoke_button_fn(chrome_hwnd, "Enable Shuffle for Liked Songs", True)
                sleep_fn(0.15)
            if "Play Liked Songs" in btn_names:
                if invoke_button_fn(chrome_hwnd, "Play Liked Songs", True):
                    return DesktopActionResult(
                        ok=True,
                        summary="Done! Playing your Liked Songs on Spotify.",
                        detail=f"spotify_liked_instant hwnd={chrome_hwnd} shuffle={shuffle}",
                        app_canonical="chrome",
                    )
            if "Pause Liked Songs" in btn_names:
                return DesktopActionResult(
                    ok=True,
                    summary="Your Liked Songs are already playing on Spotify!",
                    detail=f"spotify_liked_already_playing hwnd={chrome_hwnd}",
                    app_canonical="chrome",
                )
            # Liked Songs button wasn't visible yet on current Spotify view -> navigate same tab to Liked Songs
            url_nav(chrome_hwnd, _SPOTIFY_LIKED_SONGS_URL)
    else:
        open_res = url_opener(_SPOTIFY_LIKED_SONGS_URL)
        if not open_res.ok:
            return DesktopActionResult(
                ok=False,
                summary=f"Couldn't open Spotify Liked Songs ({open_res.summary}).",
                detail="spotify_liked_open_failed",
                app_canonical="chrome",
            )

    # Poll UIA until Spotify Web finishes rendering 'Play Liked Songs' (returns immediately once ready!)
    sleep_fn(0.9)
    for _ in range(18):
        if not chrome_hwnd:
            chrome_hwnd = _find_active_browser_hwnd(foreground_fn, enum_windows_fn, proc_name_fn)
        if chrome_hwnd:
            buttons = list_buttons_fn(chrome_hwnd)
            btn_names = {nm for nm, _rc in buttons}
            if shuffle and "Enable Shuffle for Liked Songs" in btn_names:
                invoke_button_fn(chrome_hwnd, "Enable Shuffle for Liked Songs", True)
                sleep_fn(0.15)
            if "Play Liked Songs" in btn_names:
                if invoke_button_fn(chrome_hwnd, "Play Liked Songs", True):
                    return DesktopActionResult(
                        ok=True,
                        summary="Done! Playing your Liked Songs on Spotify.",
                        detail=f"spotify_liked_loaded hwnd={chrome_hwnd} shuffle={shuffle}",
                        app_canonical="chrome",
                    )
            if "Pause Liked Songs" in btn_names:
                return DesktopActionResult(
                    ok=True,
                    summary="Your Liked Songs are already playing on Spotify!",
                    detail=f"spotify_liked_already_playing hwnd={chrome_hwnd}",
                    app_canonical="chrome",
                )
        sleep_fn(0.4)

    return DesktopActionResult(
        ok=False,
        summary="I opened your Liked Songs on Spotify, but couldn't click the Play button automatically. Make sure you're logged into Spotify in Chrome.",
        detail=f"spotify_liked_button_timeout hwnd={chrome_hwnd or 0}",
        app_canonical="chrome",
    )


def spotify_play_song_by_artist(
    song: str,
    artist: str,
    foreground_fn: Callable[[], Optional[winapi.WindowInfo]] = _get_foreground_window_info,
    enum_windows_fn: Callable[[], list[winapi.WindowInfo]] = winapi.enumerate_windows,
    proc_name_fn: Callable[[int], str] = _default_proc_name_for_pid,
    focus_fn: Callable[[int], bool] = focus_window,
    switch_tab_fn: Optional[Callable[[str], Optional[DesktopActionResult]]] = None,
    open_url_fn: Optional[Callable[[str], DesktopActionResult]] = None,
    list_buttons_fn: Callable[[int], list[tuple[str, tuple[int, int, int, int]]]] = _list_spotify_uia_buttons,
    invoke_button_fn: Callable[[int, str, bool], bool] = _invoke_spotify_uia_button_by_name,
    navigate_url_fn: Optional[Callable[[int, str], bool]] = None,
    catalog_resolver_fn: Optional[Callable[[str, str, list[str]], tuple[str, str]]] = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> DesktopActionResult:
    """Search Spotify Web for an exact `<Song> by <Artist>` track and play ONLY a verified artist+song match."""
    clean_song = (song or "").strip().strip('"\'.,!?')
    clean_artist = (artist or "").strip().strip('"\'.,!?')
    if not clean_song or not clean_artist:
        return DesktopActionResult(
            ok=False,
            summary="Please tell me both the song title and the artist, like Play XXL by LANY.",
            detail="missing song or artist",
        )

    tab_switcher = switch_tab_fn or (
        lambda q: switch_browser_tab_by_name(
            q, enum_windows_fn=enum_windows_fn, proc_name_fn=proc_name_fn, focus_fn=focus_fn
        )
    )
    url_opener = open_url_fn or (lambda u: open_website(u))
    url_nav = navigate_url_fn or (
        lambda h, u: _navigate_browser_tab_url(h, u, foreground_fn=foreground_fn, focus_fn=focus_fn, sleep_fn=sleep_fn)
    )
    # Only call live iTunes API when no mock list_buttons_fn is injected (unless catalog_resolver_fn is explicitly injected)
    use_default_catalog = catalog_resolver_fn is None and list_buttons_fn is _list_spotify_uia_buttons

    def _find_best_verified_match(
        buttons: list[tuple[str, tuple[int, int, int, int]]],
        query_pairs: list[tuple[str, str]],
    ) -> Optional[tuple[int, str, str, str, str]]:
        best: Optional[tuple[int, str, str, str, str]] = None
        for nm, _rc in buttons:
            for q_s, q_a in query_pairs:
                scored = _score_spotify_song_artist_button(nm, q_s, q_a)
                if scored is not None:
                    sc, verb, m_song, m_artist = scored
                    cand = (sc, verb, m_song, m_artist, nm)
                    if best is None or cand[0] < best[0]:
                        best = cand
        return best

    search_song = clean_song
    search_artist = _SPOTIFY_ARTIST_PHONETIC_FIXES.get(_norm_spotify_text(clean_artist), clean_artist)
    query_pairs: list[tuple[str, str]] = [(clean_song, clean_artist)]
    if search_artist != clean_artist:
        query_pairs.append((clean_song, search_artist))

    tab_res = tab_switcher("spotify")
    chrome_hwnd: Optional[int] = None
    had_spotify_tab = bool(tab_res is not None and tab_res.ok)
    visible_artists: list[str] = []

    if had_spotify_tab:
        sleep_fn(0.18)
        chrome_hwnd = _find_active_browser_hwnd(foreground_fn, enum_windows_fn, proc_name_fn)
        if chrome_hwnd:
            initial_buttons = list_buttons_fn(chrome_hwnd)
            visible_artists = _extract_visible_spotify_artists(initial_buttons)
            # Fast path (0 navigation!): check if exact verified song+artist is ALREADY visible on Spotify!
            instant_hit = _find_best_verified_match(initial_buttons, query_pairs)
            if instant_hit is not None:
                _sc, verb, m_song, m_artist, btn_name = instant_hit
                if verb == "pause":
                    return DesktopActionResult(
                        ok=True,
                        summary=f"{m_song} by {m_artist} is already playing on Spotify!",
                        detail=f"spotify_song_already_playing hwnd={chrome_hwnd} btn={btn_name!r}",
                        app_canonical="chrome",
                    )
                if invoke_button_fn(chrome_hwnd, btn_name, True):
                    return DesktopActionResult(
                        ok=True,
                        summary=f"Done! Playing {m_song} by {m_artist} on Spotify.",
                        detail=f"spotify_song_instant hwnd={chrome_hwnd} btn={btn_name!r}",
                        app_canonical="chrome",
                    )

    # Self-correct noisy Whisper song/artist via visible Spotify library + free Apple iTunes discography BEFORE searching!
    if catalog_resolver_fn is not None:
        search_song, search_artist = catalog_resolver_fn(search_song, search_artist, visible_artists)
    elif use_default_catalog:
        search_song, search_artist = resolve_spotify_song_artist_via_catalog(
            search_song, search_artist, visible_artists=visible_artists
        )
    if (search_song, search_artist) not in query_pairs:
        query_pairs.insert(0, (search_song, search_artist))

    # Re-check current Spotify page with the self-corrected official title/artist before even navigating!
    if had_spotify_tab and chrome_hwnd and (search_song != clean_song or search_artist != clean_artist):
        recheck_hit = _find_best_verified_match(list_buttons_fn(chrome_hwnd), query_pairs)
        if recheck_hit is not None:
            _sc, verb, m_song, m_artist, btn_name = recheck_hit
            if verb == "pause":
                return DesktopActionResult(
                    ok=True,
                    summary=f"{m_song} by {m_artist} is already playing on Spotify!",
                    detail=f"spotify_song_already_playing hwnd={chrome_hwnd} btn={btn_name!r}",
                    app_canonical="chrome",
                )
            if invoke_button_fn(chrome_hwnd, btn_name, True):
                return DesktopActionResult(
                    ok=True,
                    summary=f"Done! Playing {m_song} by {m_artist} on Spotify.",
                    detail=f"spotify_song_corrected_instant hwnd={chrome_hwnd} btn={btn_name!r}",
                    app_canonical="chrome",
                )

    encoded_query = quote(f"{search_song} {search_artist}", safe="")
    search_url = f"https://open.spotify.com/search/{encoded_query}/tracks"

    if had_spotify_tab and chrome_hwnd:
        url_nav(chrome_hwnd, search_url)
    else:
        open_res = url_opener(search_url)
        if not open_res.ok:
            return DesktopActionResult(
                ok=False,
                summary=f"Couldn't open Spotify search ({open_res.summary}).",
                detail="spotify_search_open_failed",
                app_canonical="chrome",
            )

    # Poll Spotify Web Songs search results for a verified 'Play <Song> by <Artist>' button
    sleep_fn(0.95)
    for _ in range(18):
        if not chrome_hwnd:
            chrome_hwnd = _find_active_browser_hwnd(foreground_fn, enum_windows_fn, proc_name_fn)
        if chrome_hwnd:
            hit = _find_best_verified_match(list_buttons_fn(chrome_hwnd), query_pairs)
            if hit is not None:
                _sc, verb, m_song, m_artist, btn_name = hit
                if verb == "pause":
                    return DesktopActionResult(
                        ok=True,
                        summary=f"{m_song} by {m_artist} is already playing on Spotify!",
                        detail=f"spotify_song_already_playing hwnd={chrome_hwnd} btn={btn_name!r}",
                        app_canonical="chrome",
                    )
                if invoke_button_fn(chrome_hwnd, btn_name, True):
                    return DesktopActionResult(
                        ok=True,
                        summary=f"Done! Playing {m_song} by {m_artist} on Spotify.",
                        detail=f"spotify_song_searched hwnd={chrome_hwnd} q=({search_song!r},{search_artist!r}) btn={btn_name!r}",
                        app_canonical="chrome",
                    )
        sleep_fn(0.4)

    return DesktopActionResult(
        ok=False,
        summary=f"I searched Spotify for {search_song} by {search_artist}, but couldn't find an exact match by {search_artist} on screen.",
        detail=f"spotify_song_no_verified_match song={search_song!r} artist={search_artist!r} hwnd={chrome_hwnd or 0}",
        app_canonical="chrome",
    )


# --- Browser-Only Inner Branch Commands ("new tab", "open incognito") ---

def browser_new_tab(
    foreground_fn: Callable[[], Optional[winapi.WindowInfo]] = _get_foreground_window_info,
    proc_name_fn: Callable[[int], str] = _default_proc_name_for_pid,
    key_combo_fn: Callable[[list[int]], bool] = _send_key_combo,
) -> DesktopActionResult:
    """Open a fresh New Tab (Ctrl+T) ONLY when a browser window is currently focused."""
    ctx = get_foreground_hierarchy_context(foreground_fn=foreground_fn, proc_name_fn=proc_name_fn)
    if ctx.branch != "browser":
        return DesktopActionResult(
            ok=False,
            summary="Rejected because you are not inside a browser. Open or switch to Chrome first before opening a new tab.",
            detail=f"hierarchy_not_browser branch={ctx.branch}",
        )
    if not key_combo_fn([VK_CONTROL, ord("T")]):
        return DesktopActionResult(
            ok=False,
            summary="Couldn't open a new tab right now (is the PC locked?).",
            detail="sendinput ctrl+t failed",
            app_canonical=ctx.app_canonical,
        )
    return DesktopActionResult(
        ok=True,
        summary="Done! Opened a new tab.",
        detail=f"browser_new_tab hwnd={ctx.hwnd}",
        app_canonical=ctx.app_canonical,
    )


def browser_incognito(
    foreground_fn: Callable[[], Optional[winapi.WindowInfo]] = _get_foreground_window_info,
    proc_name_fn: Callable[[int], str] = _default_proc_name_for_pid,
    key_combo_fn: Callable[[list[int]], bool] = _send_key_combo,
) -> DesktopActionResult:
    """Open an Incognito / Private browser window ONLY when a browser window is currently focused."""
    ctx = get_foreground_hierarchy_context(foreground_fn=foreground_fn, proc_name_fn=proc_name_fn)
    if ctx.branch != "browser":
        return DesktopActionResult(
            ok=False,
            summary="Rejected because Incognito belongs to your browser. Open or switch to Chrome first.",
            detail=f"hierarchy_not_browser branch={ctx.branch}",
        )
    combo = [VK_CONTROL, VK_SHIFT, ord("P")] if ctx.app_canonical == "firefox" else [VK_CONTROL, VK_SHIFT, ord("N")]
    if not key_combo_fn(combo):
        return DesktopActionResult(
            ok=False,
            summary="Couldn't open an Incognito window right now (is the PC locked?).",
            detail="sendinput incognito failed",
            app_canonical=ctx.app_canonical,
        )
    label = "Private window" if ctx.app_canonical == "firefox" else "Incognito window"
    return DesktopActionResult(
        ok=True,
        summary=f"Done! Opened a new {label}.",
        detail=f"browser_incognito hwnd={ctx.hwnd}",
        app_canonical=ctx.app_canonical,
    )


# --- PC Hardware Controls: Brightness (WMI), Master Volume (Core Audio COM), & Take SS ---

def _default_windows_brightness_backend(
    mode: str,
    target_level: Optional[int],
    delta: int,
) -> tuple[bool, Optional[int], str]:
    """Read or set laptop display brightness (0-100) via native Windows WMI (`root/WMI`)."""
    mode_l = (mode or "set").strip().lower()
    lvl_arg = -1 if target_level is None else max(0, min(100, int(target_level)))
    delta_arg = max(1, min(100, int(delta)))

    ps_script = (
        "$ErrorActionPreference='Stop'; "
        "$b = Get-CimInstance -Namespace root/WMI -ClassName WmiMonitorBrightness | Select-Object -First 1; "
        "if (-not $b) { Write-Output 'NO_WMI'; exit 0 }; "
        "$cur = [int]$b.CurrentBrightness; "
        f"$mode = '{mode_l}'; $lvl = {lvl_arg}; $delta = {delta_arg}; "
        "if ($mode -eq 'get') { Write-Output \"OK:$cur\"; exit 0 }; "
        "if ($mode -eq 'up') { $new = [Math]::Min(100, $cur + $delta) } "
        "elseif ($mode -eq 'down') { $new = [Math]::Max(0, $cur - $delta) } "
        "else { $new = [Math]::Max(0, [Math]::Min(100, $lvl)) }; "
        "$m = Get-CimInstance -Namespace root/WMI -ClassName WmiMonitorBrightnessMethods | Select-Object -First 1; "
        "if (-not $m) { Write-Output 'NO_WMI'; exit 0 }; "
        "$null = Invoke-CimMethod -InputObject $m -MethodName WmiSetBrightness -Arguments @{ Brightness = [byte]$new; Timeout = [uint32]1 }; "
        "Write-Output \"OK:$new\""
    )
    ps_exe = os.path.join(
        os.environ.get("SystemRoot", r"C:\Windows"),
        "System32",
        "WindowsPowerShell",
        "v1.0",
        "powershell.exe",
    )
    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    try:
        cp = subprocess.run(
            [ps_exe, "-NoProfile", "-NonInteractive", "-Command", ps_script],
            capture_output=True,
            text=True,
            timeout=6.0,
            check=False,
            creationflags=creation_flags,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, None, f"wmi brightness error: {exc}"

    out = (cp.stdout or "").strip()
    if out.startswith("OK:"):
        try:
            val = int(out.split(":", 1)[1].strip())
            return True, max(0, min(100, val)), f"wmi_brightness={val}"
        except ValueError:
            pass
    if "NO_WMI" in out:
        return False, None, "no_wmi_display"
    err = (cp.stderr or out or f"rc={cp.returncode}").strip()[:140]
    return False, None, f"wmi_failed: {err}"


def control_brightness(
    mode: str = "set",
    level: Optional[int] = None,
    delta: int = 15,
    brightness_backend_fn: Optional[
        Callable[[str, Optional[int], int], tuple[bool, Optional[int], str]]
    ] = None,
) -> DesktopActionResult:
    """Adjust or inspect Windows laptop display brightness (0-100%)."""
    m = (mode or "set").strip().lower()
    if m not in ("set", "up", "down", "get"):
        m = "set"
    if m == "set":
        if level is None:
            return DesktopActionResult(
                ok=False,
                summary="Please tell me a brightness level from 0 to 100.",
                detail="missing_brightness_level",
            )
        level = max(0, min(100, int(level)))

    backend = brightness_backend_fn or _default_windows_brightness_backend
    ok, final_lvl, detail = backend(m, level, max(1, min(100, int(delta))))
    if not ok or final_lvl is None:
        if "no_wmi" in detail:
            return DesktopActionResult(
                ok=False,
                summary="This monitor doesn't expose Windows brightness control (works on laptop screens).",
                detail=detail,
            )
        return DesktopActionResult(
            ok=False,
            summary="Sorry, I couldn't adjust screen brightness right now.",
            detail=detail,
        )

    if m == "get":
        summary = f"Screen brightness is currently at {final_lvl} percent."
    elif m == "up":
        summary = f"Done! Increased brightness to {final_lvl} percent."
    elif m == "down":
        summary = f"Done! Lowered brightness to {final_lvl} percent."
    else:
        summary = f"Done! Screen brightness is now at {final_lvl} percent."
    return DesktopActionResult(ok=True, summary=summary, detail=detail)


def _release_com_ptr(ptr: ctypes.c_void_p) -> None:
    if not ptr or not ptr.value:
        return
    try:
        vtbl = ctypes.cast(ctypes.cast(ptr, ctypes.POINTER(ctypes.c_void_p))[0], ctypes.POINTER(ctypes.c_void_p))
        ctypes.WINFUNCTYPE(wintypes.ULONG, ctypes.c_void_p)(vtbl[2])(ptr)
    except Exception:
        pass


def _default_windows_volume_backend(
    mode: str,
    target_level: Optional[int],
    delta: int,
) -> tuple[bool, Optional[int], Optional[bool], str]:
    """Pure-ctypes Windows Core Audio COM (`IAudioEndpointVolume`) master volume control (~2ms)."""
    ole32 = ctypes.WinDLL("ole32", use_last_error=True)
    coinit_hr = int(ole32.CoInitializeEx(None, 0x2))  # COINIT_APARTMENTTHREADED
    need_uninit = coinit_hr in (0, 1)  # S_OK or S_FALSE

    enum_ptr = ctypes.c_void_p()
    dev_ptr = ctypes.c_void_p()
    vol_ptr = ctypes.c_void_p()
    try:
        clsid_enum = (ctypes.c_byte * 16).from_buffer_copy(
            uuid.UUID("{BCDE0395-E52F-467C-8E3D-C4579291692E}").bytes_le
        )
        iid_enum = (ctypes.c_byte * 16).from_buffer_copy(
            uuid.UUID("{A95664D2-9614-4F35-A746-DE8DB63617E6}").bytes_le
        )
        iid_vol = (ctypes.c_byte * 16).from_buffer_copy(
            uuid.UUID("{5CDF2C82-841E-4546-9722-0CF74078229A}").bytes_le
        )
        hr = int(
            ole32.CoCreateInstance(
                ctypes.byref(clsid_enum),
                None,
                23,  # CLSCTX_ALL
                ctypes.byref(iid_enum),
                ctypes.byref(enum_ptr),
            )
        )
        if hr < 0 or not enum_ptr.value:
            return False, None, None, f"CoCreateInstance failed hr=0x{hr & 0xFFFFFFFF:08x}"

        vt_enum = ctypes.cast(ctypes.cast(enum_ptr, ctypes.POINTER(ctypes.c_void_p))[0], ctypes.POINTER(ctypes.c_void_p))
        get_default = ctypes.WINFUNCTYPE(
            ctypes.c_long, ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)
        )(vt_enum[4])
        hr = int(get_default(enum_ptr, 0, 1, ctypes.byref(dev_ptr)))  # eRender=0, eMultimedia=1
        if hr < 0 or not dev_ptr.value:
            return False, None, None, f"GetDefaultAudioEndpoint failed hr=0x{hr & 0xFFFFFFFF:08x}"

        vt_dev = ctypes.cast(ctypes.cast(dev_ptr, ctypes.POINTER(ctypes.c_void_p))[0], ctypes.POINTER(ctypes.c_void_p))
        activate = ctypes.WINFUNCTYPE(
            ctypes.c_long, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)
        )(vt_dev[3])
        hr = int(activate(dev_ptr, ctypes.byref(iid_vol), 23, None, ctypes.byref(vol_ptr)))
        if hr < 0 or not vol_ptr.value:
            return False, None, None, f"Activate IAudioEndpointVolume failed hr=0x{hr & 0xFFFFFFFF:08x}"

        vt_vol = ctypes.cast(ctypes.cast(vol_ptr, ctypes.POINTER(ctypes.c_void_p))[0], ctypes.POINTER(ctypes.c_void_p))
        set_scalar = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.c_float, ctypes.c_void_p)(vt_vol[7])
        get_scalar = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(ctypes.c_float))(vt_vol[9])
        set_mute = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p)(vt_vol[14])
        get_mute = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(ctypes.c_int))(vt_vol[15])

        cur_f = ctypes.c_float(0.0)
        cur_m = ctypes.c_int(0)
        get_scalar(vol_ptr, ctypes.byref(cur_f))
        get_mute(vol_ptr, ctypes.byref(cur_m))
        cur_pct = max(0, min(100, int(round(cur_f.value * 100.0))))
        muted_bool = bool(cur_m.value)

        mode_l = (mode or "set").strip().lower()
        if mode_l == "get":
            return True, cur_pct, muted_bool, f"coreaudio_vol={cur_pct} muted={muted_bool}"

        if mode_l == "mute":
            hr = int(set_mute(vol_ptr, 1, None))
            if hr < 0:
                return False, None, None, f"SetMute(1) failed hr=0x{hr & 0xFFFFFFFF:08x}"
            return True, cur_pct, True, f"coreaudio_muted vol={cur_pct}"

        if mode_l == "unmute":
            hr = int(set_mute(vol_ptr, 0, None))
            if hr < 0:
                return False, None, None, f"SetMute(0) failed hr=0x{hr & 0xFFFFFFFF:08x}"
            return True, cur_pct, False, f"coreaudio_unmuted vol={cur_pct}"

        if mode_l == "up":
            new_pct = min(100, cur_pct + max(1, int(delta)))
        elif mode_l == "down":
            new_pct = max(0, cur_pct - max(1, int(delta)))
        else:
            new_pct = max(0, min(100, int(target_level if target_level is not None else cur_pct)))

        hr = int(set_scalar(vol_ptr, ctypes.c_float(new_pct / 100.0), None))
        if hr < 0:
            return False, None, None, f"SetMasterVolumeLevelScalar failed hr=0x{hr & 0xFFFFFFFF:08x}"
        if new_pct > 0 and muted_bool:
            set_mute(vol_ptr, 0, None)
            muted_bool = False
        return True, new_pct, muted_bool, f"coreaudio_vol={new_pct} muted={muted_bool}"
    except Exception as exc:
        return False, None, None, f"coreaudio_error: {exc}"
    finally:
        _release_com_ptr(vol_ptr)
        _release_com_ptr(dev_ptr)
        _release_com_ptr(enum_ptr)
        if need_uninit:
            try:
                ole32.CoUninitialize()
            except Exception:
                pass


def control_volume(
    mode: str = "set",
    level: Optional[int] = None,
    delta: int = 10,
    volume_backend_fn: Optional[
        Callable[[str, Optional[int], int], tuple[bool, Optional[int], Optional[bool], str]]
    ] = None,
) -> DesktopActionResult:
    """Adjust, mute/unmute, or inspect Windows system master volume (0-100%)."""
    m = (mode or "set").strip().lower()
    if m not in ("set", "up", "down", "mute", "unmute", "get"):
        m = "set"
    if m == "set":
        if level is None:
            return DesktopActionResult(
                ok=False,
                summary="Please tell me a volume level from 0 to 100.",
                detail="missing_volume_level",
            )
        level = max(0, min(100, int(level)))

    backend = volume_backend_fn or _default_windows_volume_backend
    ok, final_lvl, is_muted, detail = backend(m, level, max(1, min(100, int(delta))))
    if not ok:
        return DesktopActionResult(
            ok=False,
            summary="Sorry, I couldn't adjust system volume right now.",
            detail=detail,
        )

    pct = 0 if final_lvl is None else final_lvl
    if m == "mute":
        summary = "Done! Volume is muted."
    elif m == "unmute":
        summary = f"Done! Volume is unmuted at {pct} percent."
    elif m == "get":
        summary = f"Volume is muted (level {pct} percent)." if is_muted else f"Volume is currently at {pct} percent."
    elif m == "up":
        summary = f"Done! Increased volume to {pct} percent."
    elif m == "down":
        summary = f"Done! Lowered volume to {pct} percent."
    else:
        summary = f"Done! Volume is now at {pct} percent."
    return DesktopActionResult(ok=True, summary=summary, detail=detail)


def get_default_screenshots_dir() -> Path:
    """Resolve Windows's native Screenshots folder (e.g., OneDrive\\Pictures\\Screenshots or Pictures\\Screenshots)."""
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    ole32 = ctypes.WinDLL("ole32", use_last_error=True)
    shell32.SHGetKnownFolderPath.argtypes = [
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.LPWSTR),
    ]
    shell32.SHGetKnownFolderPath.restype = ctypes.c_long
    ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
    ole32.CoTaskMemFree.restype = None

    for guid_str, append_sub in (
        ("{B7BEDE81-DF94-4682-A7D8-57A52620B86F}", False),  # FOLDERID_Screenshots
        ("{33E28130-4E1E-4676-835A-98395C3BC3BB}", True),   # FOLDERID_Pictures
    ):
        try:
            gb = (ctypes.c_byte * 16).from_buffer_copy(uuid.UUID(guid_str).bytes_le)
            out_p = wintypes.LPWSTR()
            hr = int(shell32.SHGetKnownFolderPath(ctypes.byref(gb), 0, 0, ctypes.byref(out_p)))
            if hr == 0 and out_p.value:
                path_str = out_p.value
                ole32.CoTaskMemFree(out_p)
                base_p = Path(path_str)
                return (base_p / "Screenshots") if append_sub else base_p
        except Exception:
            continue
    return Path.home() / "Pictures" / "Screenshots"


def _sanitize_screenshot_label(title: str) -> str:
    """Derive a compact, filename-safe label from the focused window title."""
    raw = (title or "").strip()
    if not raw:
        return ""
    # Prefer the short trailing app segment (e.g., "Page - Google Chrome" -> "Google Chrome")
    parts = [p.strip() for p in re.split(r"\s+[-—–|]\s+", raw) if p.strip()]
    pick = parts[-1] if parts else raw
    safe = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "", pick)
    safe = re.sub(r"\s+", " ", safe).strip(" .")
    return safe[:28].strip()


def take_screenshot(
    save_dir: Optional[Path] = None,
    copy_to_clipboard: bool = True,
    capture_fn: Optional[Callable[[], Any]] = None,
) -> DesktopActionResult:
    """Capture the currently focused open window (or full screen), save PNG to Screenshots, and copy to clipboard."""
    from kaboom.remote import screen as screen_mod

    cap_caller = capture_fn or (
        lambda: screen_mod.capture_active_window_png(copy_to_clipboard=copy_to_clipboard)
    )
    try:
        captured = cap_caller()
    except screen_mod.ScreenLockedError:
        return DesktopActionResult(
            ok=False,
            summary="I couldn't take a screenshot because your PC screen appears locked or asleep.",
            detail="screen_locked",
        )
    except Exception as exc:
        return DesktopActionResult(
            ok=False,
            summary="Sorry, I couldn't capture a screenshot right now.",
            detail=f"capture_failed: {exc}",
        )

    out_dir = Path(save_dir) if save_dir is not None else get_default_screenshots_dir()
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y-%m-%d %H%M%S")
        label = "" if captured.is_full_screen else _sanitize_screenshot_label(captured.window_title)
        base_name = f"Screenshot {stamp} - {label}" if label else f"Screenshot {stamp}"
        out_path = out_dir / f"{base_name}.png"
        idx = 1
        while out_path.exists():
            out_path = out_dir / f"{base_name} ({idx}).png"
            idx += 1

        tmp_path = out_dir / f".{out_path.name}.{os.getpid()}.tmp"
        try:
            tmp_path.write_bytes(captured.frame.png_bytes)
            os.replace(tmp_path, out_path)
        finally:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass
    except OSError as exc:
        return DesktopActionResult(
            ok=False,
            summary="I captured the screenshot, but couldn't save it to the Screenshots folder.",
            detail=f"save_failed: {exc}",
        )

    target_desc = "your screen" if captured.is_full_screen else (label or "the current window")
    clip_note = " and copied to clipboard" if captured.clipboard_copied else ""
    return DesktopActionResult(
        ok=True,
        summary=f"Done! Screenshot of {target_desc} saved to Screenshots{clip_note}.",
        detail=(
            f"take_screenshot {captured.frame.width}x{captured.frame.height} "
            f"full={captured.is_full_screen} clip={captured.clipboard_copied}"
        ),
        resolved_path=str(out_path),
    )


# --- Universal Active-Screen Text Field vs. Search Bar Detection & Voice Typing ---

@dataclass(frozen=True)
class DetectedInputField:
    """An accessible editable Text Field or Search Bar discovered on the active foreground screen."""

    hwnd: int
    kind: str  # "text_field" | "search_bar"
    name: str
    automation_id: str = ""
    class_name: str = ""
    help_text: str = ""
    aria_role: str = ""
    rect: tuple[int, int, int, int] = (0, 0, 0, 0)
    has_focus: bool = False
    control_type: int = 0
    is_omnibox: bool = False


@dataclass(frozen=True)
class ScreenInputInspection:
    """Snapshot of visible editable text fields vs. search bars in the current foreground window."""

    hwnd: int = 0
    app_canonical: str = ""
    process_name: str = ""
    title: str = ""
    branch: str = "desktop"
    sub_branch: str = ""
    text_fields: tuple[DetectedInputField, ...] = ()
    search_bars: tuple[DetectedInputField, ...] = ()
    focused_field: Optional[DetectedInputField] = None

    @property
    def has_text_field(self) -> bool:
        return bool(self.text_fields)

    @property
    def has_search_bar(self) -> bool:
        return bool(self.search_bars)


_DOCUMENT_EDITOR_PROCESSES: frozenset[str] = frozenset(
    {
        "notepad.exe",
        "winword.exe",
        "wordpad.exe",
        "onenote.exe",
        "soffice.bin",
        "wps.exe",
        "sublime_text.exe",
        "notepad++.exe",
    }
)
_RICH_TEXT_EDITOR_CLASSES: frozenset[str] = frozenset(
    {
        "richeditd2dpt",
        "richedit50w",
        "richedit20w",
        "edit",
        "_wwg",
        "worddocument",
        "scintilla",
    }
)
_CHROMIUM_BROWSER_PROCESSES: frozenset[str] = frozenset(
    {
        "chrome.exe",
        "msedge.exe",
        "brave.exe",
        "opera.exe",
        "vivaldi.exe",
    }
)

_OMNIBOX_HINT_RE = re.compile(
    r"(?:address\s+and\s+search\s+bar|search\s+google\s+or\s+type\s+a\s+url|"
    r"ask\s+google\s+or\s+type\s+a\s+url|search\s+or\s+enter\s+web\s+address|"
    r"search\s+with\s+google\s+or\s+enter\s+address|urlbar[\-_]input)",
    re.IGNORECASE,
)
_SEARCH_BAR_SIGNAL_RE = re.compile(
    r"(?:\b(?:search|find|filter|lookup|look\s+up|query|hanapin|maghanap)\b|"
    r"what\s+do\s+you\s+want\s+to\s+play|type\s+here\s+to\s+search|"
    r"search[\-_]?box|search[\-_]?bar|search[\-_]?input|search[\-_]?query|"
    r"find[\-_]?box|quick[\-_]?search|global[\-_]?search)",
    re.IGNORECASE,
)
_TEXT_FIELD_OVERRIDE_RE = re.compile(
    r"(?:\b(?:message\s+input|chat\s+input|write\s+a\s+message|send\s+a\s+message|"
    r"write\s+a\s+comment|add\s+a\s+comment|leave\s+a\s+comment|write\s+a\s+reply|"
    r"ask\s+anything|enter\s+a\s+prompt|what'?s\s+on\s+your\s+mind|compose|text\s+editor)\b)",
    re.IGNORECASE,
)
_TEXT_FIELD_PREFERRED_RE = re.compile(
    r"(?:\b(?:message|chat|prompt|comment|reply|compose|post|body|note|notes|"
    r"editor|document|text\s+editor|description|bio|email|username|password|"
    r"name|title|subject|input|ask\s+anything|textbox)\b)",
    re.IGNORECASE,
)
_SEARCH_ENGINE_TITLE_RE = re.compile(
    r"(?:^\s*(?:google|bing|duckduckgo|yahoo|brave\s+search|new\s+tab|start\s+page)\s*(?:[-—–|]|$)|"
    r"[-—–|]\s*google\s+search\b)",
    re.IGNORECASE,
)


def classify_uia_input_kind(
    control_type: int,
    name: str = "",
    automation_id: str = "",
    class_name: str = "",
    help_text: str = "",
    aria_role: str = "",
    process_name: str = "",
    rect: tuple[int, int, int, int] = (0, 0, 0, 0),
    win_rect: Optional[tuple[int, int, int, int]] = None,
    is_read_only: Optional[bool] = None,
    offscreen: bool = False,
    is_enabled: bool = True,
    kb_focusable: bool = True,
    has_focus: bool = False,
) -> Optional[tuple[str, bool]]:
    """Classify a UIA control as `('search_bar', is_omnibox)`, `('text_field', False)`, or `None`.

    Strictly distinguishes editable text fields from search bars & browser address bars,
    while rejecting hidden/1px/offscreen/read-only container nodes (like Antigravity's
    `RootWebArea` Documents or 1px `native-edit-context` placeholder).
    """
    if offscreen or not is_enabled:
        return None
    if not kb_focusable and not has_focus:
        return None
    if int(control_type) not in (_UIA_CTRL_EDIT, _UIA_CTRL_COMBOBOX, _UIA_CTRL_DOCUMENT):
        return None
    if is_read_only is True:
        return None

    left, top, right, bottom = rect
    width = int(right) - int(left)
    height = int(bottom) - int(top)
    if width < 40 or height < 14:
        return None
    if win_rect is not None:
        w_left, w_top, w_right, w_bottom = win_rect
        if (
            left < w_left - 24
            or top < w_top - 24
            or right > w_right + 24
            or bottom > w_bottom + 24
        ):
            return None

    nm = (name or "").strip()
    aid = (automation_id or "").strip()
    cls = (class_name or "").strip()
    ht = (help_text or "").strip()
    aria = (aria_role or "").strip().lower()
    pname = (process_name or "").strip().lower()
    nm_l = nm.lower()
    aid_l = aid.lower()
    cls_l = cls.lower()
    combined = " ".join(part for part in (nm, aid, ht) if part)

    # Reject non-editable container Documents (web RootWebArea, Electron frames, read-only views)
    if int(control_type) == _UIA_CTRL_DOCUMENT:
        if aid_l in ("rootwebarea", "active-frame") or cls_l == "vscode-dark":
            return None
        is_known_doc_editor = (
            is_read_only is False
            or aria in ("textbox", "searchbox")
            or pname in _DOCUMENT_EDITOR_PROCESSES
            or cls_l in _RICH_TEXT_EDITOR_CLASSES
        )
        if not is_known_doc_editor:
            return None

    # Browser address / omnibox bar -> ALWAYS classified as search_bar with is_omnibox=True (NEVER text_field!)
    if (
        cls_l == "omniboxviewviews"
        or aid_l in ("addresseditbox", "urlbar-input")
        or bool(_OMNIBOX_HINT_RE.search(combined))
    ):
        return ("search_bar", True)

    # Ignore File Explorer's path/address bar (Explorer has a dedicated Search Box instead)
    if pname == "explorer.exe" and (
        nm_l.startswith("address:")
        or nm_l == "address"
        or "breadcrumb" in cls_l
        or aid_l in ("addressbandroot", "1001")
    ):
        return None

    # Reject non-editable dropdown ComboBoxes (<select>, sort/language pickers)
    if int(control_type) == _UIA_CTRL_COMBOBOX:
        is_editable_combo = (
            is_read_only is False
            or aria in ("searchbox", "textbox")
            or has_focus
            or bool(_SEARCH_BAR_SIGNAL_RE.search(combined))
            or bool(_TEXT_FIELD_OVERRIDE_RE.search(combined))
        )
        if not is_editable_combo:
            return None

    # Explicit HTML ARIA searchbox ALWAYS classifies as in-page/in-app search_bar
    if aria == "searchbox":
        return ("search_bar", False)

    # Explicit text/chat/comment/prompt boxes win over incidental words in help text
    if _TEXT_FIELD_OVERRIDE_RE.search(nm) or _TEXT_FIELD_OVERRIDE_RE.search(ht):
        return ("text_field", False)

    # In-page / in-app Search Bar signals (YouTube, Spotify, GitHub, Facebook, Explorer, Settings, etc.)
    if _SEARCH_BAR_SIGNAL_RE.search(combined) or "search" in cls_l:
        return ("search_bar", False)

    return ("text_field", False)


def _uia_read_aria_role(elem: ctypes.c_void_p) -> str:
    var = _VARIANT()
    hr = int(
        _uia_vt(elem, 10, ctypes.c_long, ctypes.c_int, ctypes.POINTER(_VARIANT))(
            elem, _UIA_ARIA_ROLE_PROPERTY_ID, ctypes.byref(var)
        )
    )
    try:
        if hr >= 0 and var.vt == _VT_BSTR and var.val.ptr_val:
            return ctypes.wstring_at(var.val.ptr_val).strip().lower()
        return ""
    finally:
        try:
            _oleaut32.VariantClear(ctypes.byref(var))
        except Exception:
            pass


def _uia_read_is_read_only(elem: ctypes.c_void_p) -> Optional[bool]:
    var = _VARIANT()
    hr = int(
        _uia_vt(elem, 10, ctypes.c_long, ctypes.c_int, ctypes.POINTER(_VARIANT))(
            elem, _UIA_VALUE_IS_READ_ONLY_PROPERTY_ID, ctypes.byref(var)
        )
    )
    try:
        if hr >= 0 and var.vt == _VT_BOOL:
            return bool((int(var.val.i4_val) & 0xFFFF) != 0)
        return None
    finally:
        try:
            _oleaut32.VariantClear(ctypes.byref(var))
        except Exception:
            pass


def _extract_detected_input_field(
    elem: ctypes.c_void_p,
    hwnd: int,
    process_name: str,
    win_rect: Optional[tuple[int, int, int, int]],
    force_focused: bool = False,
) -> Optional[DetectedInputField]:
    """Read UIA properties from `elem` and classify it as a Text Field or Search Bar."""
    offscreen = wintypes.BOOL(0)
    _uia_vt(elem, 38, ctypes.c_long, ctypes.POINTER(wintypes.BOOL))(elem, ctypes.byref(offscreen))
    if offscreen.value:
        return None

    enabled = wintypes.BOOL(1)
    _uia_vt(elem, 28, ctypes.c_long, ctypes.POINTER(wintypes.BOOL))(elem, ctypes.byref(enabled))
    if not enabled.value:
        return None

    ctrl_type = ctypes.c_int(0)
    _uia_vt(elem, 21, ctypes.c_long, ctypes.POINTER(ctypes.c_int))(elem, ctypes.byref(ctrl_type))
    ct_val = int(ctrl_type.value)
    if ct_val not in (_UIA_CTRL_EDIT, _UIA_CTRL_COMBOBOX, _UIA_CTRL_DOCUMENT):
        return None

    kb_focusable = wintypes.BOOL(0)
    _uia_vt(elem, 27, ctypes.c_long, ctypes.POINTER(wintypes.BOOL))(elem, ctypes.byref(kb_focusable))
    has_focus = wintypes.BOOL(0)
    _uia_vt(elem, 26, ctypes.c_long, ctypes.POINTER(wintypes.BOOL))(elem, ctypes.byref(has_focus))
    focused_bool = bool(force_focused or has_focus.value)

    rect = wintypes.RECT()
    hr_r = int(_uia_vt(elem, 43, ctypes.c_long, ctypes.POINTER(wintypes.RECT))(elem, ctypes.byref(rect)))
    if hr_r < 0:
        return None
    rc = (int(rect.left), int(rect.top), int(rect.right), int(rect.bottom))

    nm = _uia_read_bstr_prop(elem, 23)
    aid = _uia_read_bstr_prop(elem, 29)
    cls = _uia_read_bstr_prop(elem, 30)
    ht = _uia_read_bstr_prop(elem, 31)
    aria = _uia_read_aria_role(elem)
    is_ro = _uia_read_is_read_only(elem)

    classified = classify_uia_input_kind(
        control_type=ct_val,
        name=nm,
        automation_id=aid,
        class_name=cls,
        help_text=ht,
        aria_role=aria,
        process_name=process_name,
        rect=rc,
        win_rect=win_rect,
        is_read_only=is_ro,
        offscreen=bool(offscreen.value),
        is_enabled=bool(enabled.value),
        kb_focusable=bool(kb_focusable.value),
        has_focus=focused_bool,
    )
    if classified is None:
        return None
    kind, is_omnibox = classified
    return DetectedInputField(
        hwnd=int(hwnd),
        kind=kind,
        name=nm,
        automation_id=aid,
        class_name=cls,
        help_text=ht,
        aria_role=aria,
        rect=rc,
        has_focus=focused_bool,
        control_type=ct_val,
        is_omnibox=is_omnibox,
    )


def _uia_root_has_web_document(uia: ctypes.c_void_p, root: ctypes.c_void_p) -> bool:
    """Return True if a Chromium browser UIA root already exposes a web Document (`RootWebArea`)."""
    cond = ctypes.c_void_p()
    found = ctypes.c_void_p()
    try:
        hr_c = int(
            _uia_vt(uia, 23, ctypes.c_long, ctypes.c_int, _VARIANT, ctypes.POINTER(ctypes.c_void_p))(
                uia,
                _UIA_CONTROL_TYPE_PROPERTY_ID,
                _VARIANT(vt=_VT_I4, val=_VARIANT_VAL(i4_val=_UIA_CTRL_DOCUMENT)),
                ctypes.byref(cond),
            )
        )
        if hr_c < 0 or not cond.value:
            return False
        hr_f = int(
            _uia_vt(root, 5, ctypes.c_long, ctypes.c_int, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))(
                root, _UIA_TREESCOPE_DESCENDANTS, cond, ctypes.byref(found)
            )
        )
        return bool(hr_f >= 0 and found.value)
    finally:
        _uia_release(found)
        _uia_release(cond)


def _wake_chromium_web_accessibility(
    uia: ctypes.c_void_p,
    root: ctypes.c_void_p,
    hwnd: int,
    win_rect: Optional[tuple[int, int, int, int]],
    sleep_fn: Callable[[float], None] = time.sleep,
) -> None:
    """Gently wake Chromium's lazy renderer web-DOM UIA tree when a browser is in the foreground."""
    if _uia_root_has_web_document(uia, root):
        return

    # 1. Probe UIA ElementFromPoint inside the visible foreground browser viewport
    if win_rect is not None:
        left, top, right, bottom = win_rect
        w = right - left
        h = bottom - top
        if w > 240 and h > 220:
            probe_pts = (
                (left + w // 2, top + min(180, h // 3)),
                (left + w // 2, top + h // 2),
                (left + w // 3, top + min(150, h // 3)),
            )
            for px, py in probe_pts:
                if not _point_hits_window(px, py, hwnd):
                    continue
                pt_el = ctypes.c_void_p()
                try:
                    _uia_vt(uia, 7, ctypes.c_long, wintypes.POINT, ctypes.POINTER(ctypes.c_void_p))(
                        uia, wintypes.POINT(int(px), int(py)), ctypes.byref(pt_el)
                    )
                finally:
                    _uia_release(pt_el)

    # 2. Send non-blocking WM_GETOBJECT(UiaRootObjectId=-25) to RenderWidgetHostHWND children
    enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    renders: list[int] = []

    def _child_cb(ch: int, _lp: int) -> bool:
        buf = ctypes.create_unicode_buffer(64)
        _user32.GetClassNameW(ch, buf, 64)
        if "RenderWidget" in buf.value:
            renders.append(int(ch))
        return True

    try:
        _user32.EnumChildWindows(hwnd, enum_proc(_child_cb), 0)
        for ch in renders[:6]:
            out = ctypes.c_size_t(0)
            _user32.SendMessageTimeoutW(
                wintypes.HWND(ch), 0x003D, 0, ctypes.c_long(-25), 0x0002, 250, ctypes.byref(out)
            )
    except Exception:
        pass

    for delay in (0.14, 0.22):
        sleep_fn(delay)
        if _uia_root_has_web_document(uia, root):
            return


def _build_screen_input_inspection(
    ctx: ForegroundContext,
    raw_fields: list[DetectedInputField],
    focused_field: Optional[DetectedInputField] = None,
) -> ScreenInputInspection:
    """Deduplicate raw detected fields and apply strict in-page vs. browser-omnibox rules."""
    seen_keys: set[tuple[str, tuple[int, int, int, int], str]] = set()
    text_fields: list[DetectedInputField] = []
    in_app_search: list[DetectedInputField] = []
    omniboxes: list[DetectedInputField] = []

    def _add(item: DetectedInputField) -> None:
        key = (item.kind, item.rect, item.name.lower())
        if key in seen_keys:
            return
        seen_keys.add(key)
        if item.kind == "text_field":
            text_fields.append(item)
        elif item.is_omnibox:
            omniboxes.append(item)
        else:
            in_app_search.append(item)

    if focused_field is not None:
        _add(focused_field)
    for field in raw_fields:
        _add(field)

    effective_search: list[DetectedInputField] = list(in_app_search)
    is_search_home = ctx.sub_branch == "new_tab" or bool(_SEARCH_ENGINE_TITLE_RE.search(ctx.title or ""))
    omnibox_focused = any(f.has_focus for f in omniboxes)
    # Include browser Omnibox as an effective search bar ONLY when:
    #   (1) user explicitly focused it, OR
    #   (2) tab is a New Tab / Search Engine homepage, OR
    #   (3) no in-page text fields or in-page search bars exist on the current page.
    # This preserves the strict Text Field vs. Search Bar distinction on pages like ChatGPT / forms!
    if omniboxes and (omnibox_focused or is_search_home or (not text_fields and not in_app_search)):
        for ob in omniboxes:
            if ob not in effective_search:
                effective_search.append(ob)

    return ScreenInputInspection(
        hwnd=ctx.hwnd,
        app_canonical=ctx.app_canonical,
        process_name=ctx.proc_name,
        title=ctx.title,
        branch=ctx.branch,
        sub_branch=ctx.sub_branch,
        text_fields=tuple(text_fields),
        search_bars=tuple(effective_search),
        focused_field=focused_field,
    )


def inspect_foreground_input_fields(
    foreground_fn: Callable[[], Optional[winapi.WindowInfo]] = _get_foreground_window_info,
    proc_name_fn: Callable[[int], str] = _default_proc_name_for_pid,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> ScreenInputInspection:
    """Inspect the active foreground window via Windows UIA for Text Fields vs. Search Bars."""
    ctx = get_foreground_hierarchy_context(foreground_fn=foreground_fn, proc_name_fn=proc_name_fn)
    if not ctx.hwnd:
        return ScreenInputInspection()

    win_rect_obj = wintypes.RECT()
    win_rect: Optional[tuple[int, int, int, int]] = None
    if _user32.GetWindowRect(ctx.hwnd, ctypes.byref(win_rect_obj)):
        win_rect = (
            int(win_rect_obj.left),
            int(win_rect_obj.top),
            int(win_rect_obj.right),
            int(win_rect_obj.bottom),
        )

    pid_val = wintypes.DWORD(0)
    _user32.GetWindowThreadProcessId(ctx.hwnd, ctypes.byref(pid_val))
    target_pid = int(pid_val.value or 0)

    raw_fields: list[DetectedInputField] = []
    focused_field: Optional[DetectedInputField] = None

    with _uia_session() as uia:
        if uia is None:
            return ScreenInputInspection(
                hwnd=ctx.hwnd,
                app_canonical=ctx.app_canonical,
                process_name=ctx.proc_name,
                title=ctx.title,
                branch=ctx.branch,
                sub_branch=ctx.sub_branch,
            )

        root = ctypes.c_void_p()
        hr_root = int(
            _uia_vt(uia, 6, ctypes.c_long, wintypes.HWND, ctypes.POINTER(ctypes.c_void_p))(
                uia, ctx.hwnd, ctypes.byref(root)
            )
        )
        if hr_root < 0 or not root.value:
            return ScreenInputInspection(
                hwnd=ctx.hwnd,
                app_canonical=ctx.app_canonical,
                process_name=ctx.proc_name,
                title=ctx.title,
                branch=ctx.branch,
                sub_branch=ctx.sub_branch,
            )

        try:
            # Wake lazy Chromium renderer accessibility if a browser is in the foreground
            if ctx.proc_name in _CHROMIUM_BROWSER_PROCESSES:
                _wake_chromium_web_accessibility(uia, root, ctx.hwnd, win_rect, sleep_fn=sleep_fn)

            # 1. Inspect currently focused UIA element FIRST (instant + highest priority!)
            foc_el = ctypes.c_void_p()
            hr_foc = int(_uia_vt(uia, 8, ctypes.c_long, ctypes.POINTER(ctypes.c_void_p))(uia, ctypes.byref(foc_el)))
            if hr_foc >= 0 and foc_el.value:
                try:
                    f_pid = ctypes.c_int(0)
                    _uia_vt(foc_el, 20, ctypes.c_long, ctypes.POINTER(ctypes.c_int))(foc_el, ctypes.byref(f_pid))
                    if not target_pid or int(f_pid.value) == target_pid:
                        focused_field = _extract_detected_input_field(
                            foc_el, ctx.hwnd, ctx.proc_name, win_rect, force_focused=True
                        )
                finally:
                    _uia_release(foc_el)

            # 2. Scan visible Edit, ComboBox, and Document descendants inside the foreground window
            for target_ct in (_UIA_CTRL_EDIT, _UIA_CTRL_COMBOBOX, _UIA_CTRL_DOCUMENT):
                cond = ctypes.c_void_p()
                arr = ctypes.c_void_p()
                try:
                    hr_c = int(
                        _uia_vt(uia, 23, ctypes.c_long, ctypes.c_int, _VARIANT, ctypes.POINTER(ctypes.c_void_p))(
                            uia,
                            _UIA_CONTROL_TYPE_PROPERTY_ID,
                            _VARIANT(vt=_VT_I4, val=_VARIANT_VAL(i4_val=target_ct)),
                            ctypes.byref(cond),
                        )
                    )
                    if hr_c < 0 or not cond.value:
                        continue
                    hr_a = int(
                        _uia_vt(root, 6, ctypes.c_long, ctypes.c_int, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))(
                            root, _UIA_TREESCOPE_DESCENDANTS, cond, ctypes.byref(arr)
                        )
                    )
                    if hr_a < 0 or not arr.value:
                        continue
                    length = ctypes.c_int(0)
                    _uia_vt(arr, 3, ctypes.c_long, ctypes.POINTER(ctypes.c_int))(arr, ctypes.byref(length))
                    for idx in range(min(180, max(0, int(length.value)))):
                        item = ctypes.c_void_p()
                        _uia_vt(arr, 4, ctypes.c_long, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p))(
                            arr, idx, ctypes.byref(item)
                        )
                        if not item.value:
                            continue
                        try:
                            det = _extract_detected_input_field(item, ctx.hwnd, ctx.proc_name, win_rect)
                            if det is not None:
                                raw_fields.append(det)
                                if det.has_focus and focused_field is None:
                                    focused_field = det
                        finally:
                            _uia_release(item)
                finally:
                    _uia_release(arr)
                    _uia_release(cond)
        finally:
            _uia_release(root)

    return _build_screen_input_inspection(ctx, raw_fields, focused_field=focused_field)


def _pick_best_input_field(fields: tuple[DetectedInputField, ...], kind: str) -> DetectedInputField:
    """Select the single best candidate field (focused first, then semantic/layout priority)."""

    def _rank(f: DetectedInputField) -> tuple[int, int, int, int]:
        w = max(1, int(f.rect[2]) - int(f.rect[0]))
        h = max(1, int(f.rect[3]) - int(f.rect[1]))
        area = w * h
        focus_rank = 0 if f.has_focus else 1
        if kind == "search_bar":
            omni_rank = 1 if f.is_omnibox else 0
            aria_rank = 0 if f.aria_role == "searchbox" else 1
            # Prefer wider search bars nearer the top of the screen
            return (focus_rank, omni_rank, aria_rank, int(f.rect[1]) - min(800, w))
        # Text field: prefer focused -> named message/chat/editor/comment field -> larger area
        label_blob = f"{f.name} {f.help_text} {f.automation_id}"
        named_rank = 0 if _TEXT_FIELD_PREFERRED_RE.search(label_blob) else 1
        ctrl_rank = 0 if f.control_type in (_UIA_CTRL_EDIT, _UIA_CTRL_COMBOBOX) else 1
        return (focus_rank, named_rank, ctrl_rank, -min(400000, area))

    return min(fields, key=_rank)


def _focus_detected_input_field(
    field: DetectedInputField,
    foreground_fn: Callable[[], Optional[winapi.WindowInfo]] = _get_foreground_window_info,
    key_combo_fn: Callable[[list[int]], bool] = _send_key_combo,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> bool:
    """Safely focus `field` inside its foreground window without clicking through another window."""
    fg = foreground_fn()
    if fg is None or int(fg.hwnd) != int(field.hwnd):
        return False
    if field.has_focus:
        return True
    if field.is_omnibox:
        if not key_combo_fn([VK_CONTROL, ord("L")]):
            return False
        sleep_fn(0.08)
        fg2 = foreground_fn()
        return bool(fg2 is not None and int(fg2.hwnd) == int(field.hwnd))

    left, top, right, bottom = field.rect
    width = max(1, right - left)
    height = max(1, bottom - top)
    click_y = top + min(height // 2, 48)
    candidate_xs = (
        left + min(max(18, width // 3), 160),
        left + max(18, width // 2),
        left + max(18, width // 4),
    )

    chosen_pt: Optional[tuple[int, int]] = None
    for cx in candidate_xs:
        if _point_hits_window(cx, click_y, field.hwnd):
            chosen_pt = (cx, click_y)
            break
    if chosen_pt is None:
        return False

    # Best-effort UIA SetFocus on the element at the target point before clicking
    with _uia_session() as uia:
        if uia is not None:
            pt_el = ctypes.c_void_p()
            try:
                hr = int(
                    _uia_vt(uia, 7, ctypes.c_long, wintypes.POINT, ctypes.POINTER(ctypes.c_void_p))(
                        uia, wintypes.POINT(chosen_pt[0], chosen_pt[1]), ctypes.byref(pt_el)
                    )
                )
                if hr >= 0 and pt_el.value:
                    _uia_vt(pt_el, 3, ctypes.c_long)(pt_el)
            except Exception:
                pass
            finally:
                _uia_release(pt_el)

    if not _click_screen_point_and_restore(chosen_pt[0], chosen_pt[1], sleep_fn=sleep_fn):
        return False
    sleep_fn(0.11)
    fg_after = foreground_fn()
    return bool(fg_after is not None and int(fg_after.hwnd) == int(field.hwnd))


def type_into_text_field(
    text: str,
    expected_hwnd: int = 0,
    press_enter: bool = False,
    inspect_fn: Callable[[], ScreenInputInspection] = inspect_foreground_input_fields,
    focus_field_fn: Optional[Callable[[DetectedInputField], bool]] = None,
    foreground_fn: Callable[[], Optional[winapi.WindowInfo]] = _get_foreground_window_info,
    clipboard_fn: Callable[[str], bool] = _set_clipboard_unicode_text,
    key_combo_fn: Callable[[list[int]], bool] = _send_key_combo,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> DesktopActionResult:
    """Detect and type `text` strictly into an editable Text Field (never a Search Bar)."""
    clean_text = (text or "").strip()
    if not clean_text:
        return DesktopActionResult(
            ok=False,
            summary="Please tell me what you would like me to type.",
            detail="empty_text",
        )

    inspection = inspect_fn()
    if not inspection.hwnd:
        return DesktopActionResult(
            ok=False,
            summary="I couldn't detect an active window on your PC right now.",
            detail="no_foreground_window",
        )
    if expected_hwnd and int(inspection.hwnd) != int(expected_hwnd):
        return DesktopActionResult(
            ok=False,
            summary="Your active window changed before I could type. Focus that window and say please type again.",
            detail=f"window_changed expected={expected_hwnd} got={inspection.hwnd}",
            app_canonical=inspection.app_canonical,
        )
    if not inspection.has_text_field:
        if inspection.has_search_bar:
            return DesktopActionResult(
                ok=False,
                summary="I only see a search bar here, not a text field. Say search or please search instead.",
                detail=f"only_search_bar hwnd={inspection.hwnd}",
                app_canonical=inspection.app_canonical,
            )
        return DesktopActionResult(
            ok=False,
            summary="I couldn't find any text field on the current screen.",
            detail=f"no_text_field hwnd={inspection.hwnd}",
            app_canonical=inspection.app_canonical,
        )

    target = _pick_best_input_field(inspection.text_fields, kind="text_field")
    focuser = focus_field_fn or (
        lambda fld: _focus_detected_input_field(
            fld, foreground_fn=foreground_fn, key_combo_fn=key_combo_fn, sleep_fn=sleep_fn
        )
    )
    if not focuser(target):
        return DesktopActionResult(
            ok=False,
            summary="I found the text field, but couldn't safely focus it on your screen.",
            detail=f"text_field_focus_failed hwnd={target.hwnd} name={target.name!r}",
            app_canonical=inspection.app_canonical,
        )

    fg_now = foreground_fn()
    if focus_field_fn is None and (fg_now is None or int(fg_now.hwnd) != int(target.hwnd)):
        return DesktopActionResult(
            ok=False,
            summary="Focus moved away before typing, so I cancelled safely.",
            detail=f"focus_lost_before_paste hwnd={target.hwnd}",
            app_canonical=inspection.app_canonical,
        )

    if not clipboard_fn(clean_text):
        return DesktopActionResult(
            ok=False,
            summary="Couldn't prepare your text on the clipboard.",
            detail="clipboard_failed",
            app_canonical=inspection.app_canonical,
        )
    if not key_combo_fn([VK_CONTROL, ord("V")]):
        return DesktopActionResult(
            ok=False,
            summary="Couldn't type into the text field right now (is the PC locked?).",
            detail="ctrl_v_failed",
            app_canonical=inspection.app_canonical,
        )
    if press_enter:
        sleep_fn(0.08)
        key_combo_fn([VK_RETURN])

    return DesktopActionResult(
        ok=True,
        summary="Done! Typed it into the text field.",
        detail=f"type_text_field hwnd={target.hwnd} name={target.name!r} len={len(clean_text)}",
        app_canonical=inspection.app_canonical,
    )


def search_in_search_bar(
    query: str,
    expected_hwnd: int = 0,
    inspect_fn: Callable[[], ScreenInputInspection] = inspect_foreground_input_fields,
    focus_field_fn: Optional[Callable[[DetectedInputField], bool]] = None,
    foreground_fn: Callable[[], Optional[winapi.WindowInfo]] = _get_foreground_window_info,
    clipboard_fn: Callable[[str], bool] = _set_clipboard_unicode_text,
    key_combo_fn: Callable[[list[int]], bool] = _send_key_combo,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> DesktopActionResult:
    """Detect a Search Bar on the active screen, replace its query, and press Enter to search."""
    clean_query = (query or "").strip()
    if not clean_query:
        return DesktopActionResult(
            ok=False,
            summary="Please tell me what you would like me to search.",
            detail="empty_search_query",
        )

    inspection = inspect_fn()
    if not inspection.hwnd:
        return DesktopActionResult(
            ok=False,
            summary="I couldn't detect an active window on your PC right now.",
            detail="no_foreground_window",
        )
    if expected_hwnd and int(inspection.hwnd) != int(expected_hwnd):
        return DesktopActionResult(
            ok=False,
            summary="Your active window changed before I could search. Focus that window and say please search again.",
            detail=f"window_changed expected={expected_hwnd} got={inspection.hwnd}",
            app_canonical=inspection.app_canonical,
        )
    if not inspection.has_search_bar:
        if inspection.has_text_field:
            return DesktopActionResult(
                ok=False,
                summary="I only see a text field here, not a search bar. Say type or please type instead.",
                detail=f"only_text_field hwnd={inspection.hwnd}",
                app_canonical=inspection.app_canonical,
            )
        return DesktopActionResult(
            ok=False,
            summary="I couldn't find a search bar on the current screen.",
            detail=f"no_search_bar hwnd={inspection.hwnd}",
            app_canonical=inspection.app_canonical,
        )

    target = _pick_best_input_field(inspection.search_bars, kind="search_bar")
    focuser = focus_field_fn or (
        lambda fld: _focus_detected_input_field(
            fld, foreground_fn=foreground_fn, key_combo_fn=key_combo_fn, sleep_fn=sleep_fn
        )
    )
    if not focuser(target):
        return DesktopActionResult(
            ok=False,
            summary="I found the search bar, but couldn't safely focus it on your screen.",
            detail=f"search_bar_focus_failed hwnd={target.hwnd} name={target.name!r}",
            app_canonical=inspection.app_canonical,
        )

    fg_now = foreground_fn()
    if focus_field_fn is None and (fg_now is None or int(fg_now.hwnd) != int(target.hwnd)):
        return DesktopActionResult(
            ok=False,
            summary="Focus moved away before searching, so I cancelled safely.",
            detail=f"focus_lost_before_search hwnd={target.hwnd}",
            app_canonical=inspection.app_canonical,
        )

    if not clipboard_fn(clean_query):
        return DesktopActionResult(
            ok=False,
            summary="Couldn't prepare your search query on the clipboard.",
            detail="clipboard_failed",
            app_canonical=inspection.app_canonical,
        )
    key_combo_fn([VK_CONTROL, ord("A")])
    sleep_fn(0.04)
    if not key_combo_fn([VK_CONTROL, ord("V")]):
        return DesktopActionResult(
            ok=False,
            summary="Couldn't type into the search bar right now (is the PC locked?).",
            detail="ctrl_v_failed",
            app_canonical=inspection.app_canonical,
        )
    sleep_fn(0.08)
    if not key_combo_fn([VK_RETURN]):
        return DesktopActionResult(
            ok=False,
            summary="I typed your query into the search bar, but couldn't submit it.",
            detail="enter_failed",
            app_canonical=inspection.app_canonical,
        )

    return DesktopActionResult(
        ok=True,
        summary=f"Done! Searched for {clean_query}.",
        detail=f"search_field hwnd={target.hwnd} omnibox={target.is_omnibox} name={target.name!r} len={len(clean_query)}",
        app_canonical=inspection.app_canonical,
    )


_ENTER_BLOCKED_DESKTOP_CLASSES: frozenset[str] = frozenset(
    {"Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd"}
)


def press_enter_active(
    foreground_fn: Callable[[], Optional[winapi.WindowInfo]] = _get_foreground_window_info,
    proc_name_fn: Callable[[int], str] = _default_proc_name_for_pid,
    key_combo_fn: Callable[[list[int]], bool] = _send_key_combo,
) -> DesktopActionResult:
    """Press Enter (VK_RETURN) on the active foreground window to submit typed text or a search query."""
    fg = foreground_fn()
    if fg is None or not fg.hwnd or fg.pid == os.getpid():
        return DesktopActionResult(
            ok=False,
            summary="There is no active window open to submit right now.",
            detail="no_foreground_window",
        )

    pname = proc_name_fn(fg.pid)
    cls = fg.class_name or ""
    if cls in _ENTER_BLOCKED_DESKTOP_CLASSES:
        return DesktopActionResult(
            ok=False,
            summary="Focus a window with a text field or search bar first before pressing Enter.",
            detail=f"protected_desktop_shell hwnd={fg.hwnd} cls={cls}",
        )

    canon = _canonical_app_for_process_name(pname)
    if not key_combo_fn([VK_RETURN]):
        return DesktopActionResult(
            ok=False,
            summary="Couldn't press Enter right now (is the PC locked?).",
            detail="sendinput_enter_failed",
            app_canonical=canon,
        )
    return DesktopActionResult(
        ok=True,
        summary="Done! Submitted.",
        detail=f"press_enter hwnd={fg.hwnd} proc={pname}",
        app_canonical=canon,
    )


# --- Antigravity / IDE File-Edit Review Controls ("Accept" / "Reject" with Confirmation) ---

@dataclass(frozen=True)
class IDEReviewButton:
    """An accessible Accept or Reject file-review button detected inside Antigravity / IDE."""

    hwnd: int
    decision: str  # "accept" | "reject"
    name: str
    rect: tuple[int, int, int, int] = (0, 0, 0, 0)
    is_all: bool = False
    rank: int = 10


_IDE_SHORTCUT_SUFFIX_RE = re.compile(
    r"\s*(?:\([^)]{0,32}\)|\b(?:alt|ctrl|shift|cmd|meta)\s*\+\s*[a-z0-9+]+)\s*$",
    re.IGNORECASE,
)
_IDE_ACCEPT_ALL_PATTERNS: tuple[tuple[re.Pattern[str], int], ...] = (
    (re.compile(r"^accept\s+all$", re.IGNORECASE), 0),
    (re.compile(r"^accept\s+all\s+(?:changes|edits|files|hunks|diffs?)$", re.IGNORECASE), 1),
    (re.compile(r"^keep\s+all(?:\s+(?:changes|edits|files))?$", re.IGNORECASE), 2),
)
_IDE_ACCEPT_SINGLE_PATTERNS: tuple[tuple[re.Pattern[str], int], ...] = (
    (re.compile(r"^accept$", re.IGNORECASE), 10),
    (re.compile(r"^accept\s+(?:file|this\s+file|change|changes|edit|edits|hunk|block|diff)$", re.IGNORECASE), 11),
    (re.compile(r"^keep(?:\s+(?:file|this\s+file|change|changes|edit|edits))?$", re.IGNORECASE), 12),
)
_IDE_REJECT_ALL_PATTERNS: tuple[tuple[re.Pattern[str], int], ...] = (
    (re.compile(r"^reject\s+all$", re.IGNORECASE), 0),
    (re.compile(r"^reject\s+all\s+(?:changes|edits|files|hunks|diffs?)$", re.IGNORECASE), 1),
)
_IDE_REJECT_SINGLE_PATTERNS: tuple[tuple[re.Pattern[str], int], ...] = (
    (re.compile(r"^reject$", re.IGNORECASE), 10),
    (re.compile(r"^reject\s+(?:file|this\s+file|change|changes|edit|edits|hunk|block|diff)$", re.IGNORECASE), 11),
)


def classify_ide_review_button(
    name: str,
    offscreen: bool = False,
    is_enabled: bool = True,
    rect: tuple[int, int, int, int] = (0, 0, 0, 0),
    win_rect: Optional[tuple[int, int, int, int]] = None,
) -> Optional[tuple[str, bool, int]]:
    """Classify a UIA Button inside Antigravity/IDE as `('accept'|'reject', is_all, rank)` or `None`.

    Strictly matches Antigravity's file-edit review buttons (`Accept`, `Accept all`, `Reject`,
    `Reject all`, etc.) and NEVER matches Git Source Control `Discard Changes`, `Undo to this point`,
    `Cancel (Ctrl+D)`, `Open Changes`, or `Synchronize Changes`.
    """
    if offscreen or not is_enabled:
        return None
    left, top, right, bottom = rect
    if (int(right) - int(left)) < 14 or (int(bottom) - int(top)) < 12:
        return None
    if win_rect is not None:
        w_left, w_top, w_right, w_bottom = win_rect
        if (
            left < w_left - 24
            or top < w_top - 24
            or right > w_right + 24
            or bottom > w_bottom + 24
        ):
            return None

    clean = (name or "").strip()
    if not clean or len(clean) > 64:
        return None
    base = clean
    for _ in range(2):
        nxt = _IDE_SHORTCUT_SUFFIX_RE.sub("", base).strip()
        if nxt == base:
            break
        base = nxt
    base = re.sub(r"\s+", " ", base).strip()
    if not base:
        return None

    for pat, rk in _IDE_ACCEPT_ALL_PATTERNS:
        if pat.match(base):
            return ("accept", True, rk)
    for pat, rk in _IDE_ACCEPT_SINGLE_PATTERNS:
        if pat.match(base):
            return ("accept", False, rk)
    for pat, rk in _IDE_REJECT_ALL_PATTERNS:
        if pat.match(base):
            return ("reject", True, rk)
    for pat, rk in _IDE_REJECT_SINGLE_PATTERNS:
        if pat.match(base):
            return ("reject", False, rk)
    return None


def _pick_best_ide_review_button(
    candidates: list[IDEReviewButton],
    decision: str,
    scope: str = "auto",
    preferred_name: str = "",
) -> Optional[IDEReviewButton]:
    """Select the highest-priority Accept or Reject button for `scope` ('auto' | 'all' | 'file')."""
    dec = (decision or "accept").strip().lower()
    sc = (scope or "auto").strip().lower()
    matching = [c for c in candidates if c.decision == dec]
    if not matching:
        return None
    if preferred_name:
        exact = [c for c in matching if c.name == preferred_name]
        if exact:
            return exact[0]

    def _key(c: IDEReviewButton) -> tuple[int, int, int, int]:
        if sc == "file":
            scope_pen = 0 if not c.is_all else 1
        else:
            scope_pen = 0 if c.is_all else 1
        # Prefer buttons further down/right in the Agent panel review bar as tie-breaker
        return (scope_pen, c.rank, -int(c.rect[1]), -int(c.rect[0]))

    return min(matching, key=_key)


def _scan_ide_review_buttons_uia(hwnd: int) -> list[IDEReviewButton]:
    """Enumerate visible Accept / Reject file-edit review buttons inside `hwnd` via UIA."""
    if not hwnd:
        return []
    win_rect_obj = wintypes.RECT()
    win_rect: Optional[tuple[int, int, int, int]] = None
    if _user32.GetWindowRect(hwnd, ctypes.byref(win_rect_obj)):
        win_rect = (
            int(win_rect_obj.left),
            int(win_rect_obj.top),
            int(win_rect_obj.right),
            int(win_rect_obj.bottom),
        )

    found: list[IDEReviewButton] = []
    with _uia_session() as uia:
        if uia is None:
            return []
        root = ctypes.c_void_p()
        hr = int(_uia_vt(uia, 6, ctypes.c_long, wintypes.HWND, ctypes.POINTER(ctypes.c_void_p))(uia, hwnd, ctypes.byref(root)))
        if hr < 0 or not root.value:
            return []
        cond = ctypes.c_void_p()
        arr = ctypes.c_void_p()
        try:
            hr_c = int(
                _uia_vt(uia, 23, ctypes.c_long, ctypes.c_int, _VARIANT, ctypes.POINTER(ctypes.c_void_p))(
                    uia,
                    _UIA_CONTROL_TYPE_PROPERTY_ID,
                    _VARIANT(vt=_VT_I4, val=_VARIANT_VAL(i4_val=_UIA_CTRL_BUTTON)),
                    ctypes.byref(cond),
                )
            )
            if hr_c < 0 or not cond.value:
                return []
            hr_a = int(
                _uia_vt(root, 6, ctypes.c_long, ctypes.c_int, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))(
                    root, _UIA_TREESCOPE_DESCENDANTS, cond, ctypes.byref(arr)
                )
            )
            if hr_a < 0 or not arr.value:
                return []
            length = ctypes.c_int(0)
            _uia_vt(arr, 3, ctypes.c_long, ctypes.POINTER(ctypes.c_int))(arr, ctypes.byref(length))
            for idx in range(min(400, max(0, int(length.value)))):
                item = ctypes.c_void_p()
                _uia_vt(arr, 4, ctypes.c_long, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p))(
                    arr, idx, ctypes.byref(item)
                )
                if not item.value:
                    continue
                try:
                    offscreen = wintypes.BOOL(0)
                    _uia_vt(item, 38, ctypes.c_long, ctypes.POINTER(wintypes.BOOL))(item, ctypes.byref(offscreen))
                    if offscreen.value:
                        continue
                    enabled = wintypes.BOOL(1)
                    _uia_vt(item, 28, ctypes.c_long, ctypes.POINTER(wintypes.BOOL))(item, ctypes.byref(enabled))
                    if not enabled.value:
                        continue
                    nm = _uia_read_bstr_prop(item, 23)
                    rect = wintypes.RECT()
                    hr_r = int(_uia_vt(item, 43, ctypes.c_long, ctypes.POINTER(wintypes.RECT))(item, ctypes.byref(rect)))
                    if hr_r < 0:
                        continue
                    rc = (int(rect.left), int(rect.top), int(rect.right), int(rect.bottom))
                    cls_res = classify_ide_review_button(
                        nm,
                        offscreen=bool(offscreen.value),
                        is_enabled=bool(enabled.value),
                        rect=rc,
                        win_rect=win_rect,
                    )
                    if cls_res is None:
                        continue
                    dec, is_all, rk = cls_res
                    found.append(
                        IDEReviewButton(
                            hwnd=int(hwnd),
                            decision=dec,
                            name=nm.strip(),
                            rect=rc,
                            is_all=is_all,
                            rank=rk,
                        )
                    )
                finally:
                    _uia_release(item)
        finally:
            _uia_release(arr)
            _uia_release(cond)
            _uia_release(root)
    return found


def _invoke_ide_review_button_uia(
    hwnd: int,
    decision: str,
    scope: str = "auto",
    preferred_name: str = "",
) -> tuple[bool, str]:
    """Re-locate the live Accept/Reject UIA Button inside `hwnd` and invoke it safely."""
    if not hwnd:
        return False, ""
    win_rect_obj = wintypes.RECT()
    win_rect: Optional[tuple[int, int, int, int]] = None
    if _user32.GetWindowRect(hwnd, ctypes.byref(win_rect_obj)):
        win_rect = (
            int(win_rect_obj.left),
            int(win_rect_obj.top),
            int(win_rect_obj.right),
            int(win_rect_obj.bottom),
        )

    with _uia_session() as uia:
        if uia is None:
            return False, ""
        root = ctypes.c_void_p()
        hr = int(_uia_vt(uia, 6, ctypes.c_long, wintypes.HWND, ctypes.POINTER(ctypes.c_void_p))(uia, hwnd, ctypes.byref(root)))
        if hr < 0 or not root.value:
            return False, ""
        cond = ctypes.c_void_p()
        arr = ctypes.c_void_p()
        matched_items: list[tuple[IDEReviewButton, ctypes.c_void_p]] = []
        try:
            hr_c = int(
                _uia_vt(uia, 23, ctypes.c_long, ctypes.c_int, _VARIANT, ctypes.POINTER(ctypes.c_void_p))(
                    uia,
                    _UIA_CONTROL_TYPE_PROPERTY_ID,
                    _VARIANT(vt=_VT_I4, val=_VARIANT_VAL(i4_val=_UIA_CTRL_BUTTON)),
                    ctypes.byref(cond),
                )
            )
            if hr_c < 0 or not cond.value:
                return False, ""
            hr_a = int(
                _uia_vt(root, 6, ctypes.c_long, ctypes.c_int, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))(
                    root, _UIA_TREESCOPE_DESCENDANTS, cond, ctypes.byref(arr)
                )
            )
            if hr_a < 0 or not arr.value:
                return False, ""
            length = ctypes.c_int(0)
            _uia_vt(arr, 3, ctypes.c_long, ctypes.POINTER(ctypes.c_int))(arr, ctypes.byref(length))
            for idx in range(min(400, max(0, int(length.value)))):
                item = ctypes.c_void_p()
                _uia_vt(arr, 4, ctypes.c_long, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p))(
                    arr, idx, ctypes.byref(item)
                )
                if not item.value:
                    continue
                keep = False
                try:
                    offscreen = wintypes.BOOL(0)
                    _uia_vt(item, 38, ctypes.c_long, ctypes.POINTER(wintypes.BOOL))(item, ctypes.byref(offscreen))
                    if offscreen.value:
                        continue
                    enabled = wintypes.BOOL(1)
                    _uia_vt(item, 28, ctypes.c_long, ctypes.POINTER(wintypes.BOOL))(item, ctypes.byref(enabled))
                    if not enabled.value:
                        continue
                    nm = _uia_read_bstr_prop(item, 23)
                    rect = wintypes.RECT()
                    hr_r = int(_uia_vt(item, 43, ctypes.c_long, ctypes.POINTER(wintypes.RECT))(item, ctypes.byref(rect)))
                    if hr_r < 0:
                        continue
                    rc = (int(rect.left), int(rect.top), int(rect.right), int(rect.bottom))
                    cls_res = classify_ide_review_button(
                        nm,
                        offscreen=bool(offscreen.value),
                        is_enabled=bool(enabled.value),
                        rect=rc,
                        win_rect=win_rect,
                    )
                    if cls_res is None:
                        continue
                    dec, is_all, rk = cls_res
                    if dec != decision:
                        continue
                    btn = IDEReviewButton(
                        hwnd=int(hwnd),
                        decision=dec,
                        name=nm.strip(),
                        rect=rc,
                        is_all=is_all,
                        rank=rk,
                    )
                    matched_items.append((btn, item))
                    keep = True
                finally:
                    if not keep:
                        _uia_release(item)

            best = _pick_best_ide_review_button(
                [b for b, _el in matched_items],
                decision=decision,
                scope=scope,
                preferred_name=preferred_name,
            )
            if best is None:
                return False, ""
            for btn, el in matched_items:
                if btn is best:
                    ok = _invoke_uia_button(el, hwnd, btn.rect)
                    return ok, btn.name
            return False, ""
        finally:
            for _btn, el in matched_items:
                _uia_release(el)
            _uia_release(arr)
            _uia_release(cond)
            _uia_release(root)


def inspect_ide_review_button(
    decision: str = "accept",
    scope: str = "auto",
    foreground_fn: Callable[[], Optional[winapi.WindowInfo]] = _get_foreground_window_info,
    proc_name_fn: Callable[[int], str] = _default_proc_name_for_pid,
    scan_buttons_fn: Callable[[int], list[IDEReviewButton]] = _scan_ide_review_buttons_uia,
) -> Optional[IDEReviewButton]:
    """Return the best visible Accept or Reject review button in the foreground Antigravity/IDE window."""
    dec = (decision or "accept").strip().lower()
    if dec not in ("accept", "reject"):
        return None
    ctx = get_foreground_hierarchy_context(foreground_fn=foreground_fn, proc_name_fn=proc_name_fn)
    if ctx.branch != "ide" or not ctx.hwnd:
        return None
    buttons = scan_buttons_fn(ctx.hwnd)
    return _pick_best_ide_review_button(buttons, decision=dec, scope=scope)


def execute_ide_review_action(
    decision: str = "accept",
    scope: str = "auto",
    expected_hwnd: int = 0,
    expected_button_name: str = "",
    foreground_fn: Callable[[], Optional[winapi.WindowInfo]] = _get_foreground_window_info,
    proc_name_fn: Callable[[int], str] = _default_proc_name_for_pid,
    invoke_button_fn: Callable[[int, str, str, str], tuple[bool, str]] = _invoke_ide_review_button_uia,
) -> DesktopActionResult:
    """Click a verified Accept or Reject file-edit review button inside the foreground IDE window."""
    dec = (decision or "accept").strip().lower()
    if dec not in ("accept", "reject"):
        return DesktopActionResult(
            ok=False,
            summary="Unsupported IDE review action.",
            detail=f"invalid_decision={dec!r}",
        )

    ctx = get_foreground_hierarchy_context(foreground_fn=foreground_fn, proc_name_fn=proc_name_fn)
    if ctx.branch != "ide" or not ctx.hwnd:
        return DesktopActionResult(
            ok=False,
            summary="Rejected because you are not inside Antigravity. Focus Antigravity first.",
            detail=f"hierarchy_not_ide branch={ctx.branch}",
        )
    if expected_hwnd and int(ctx.hwnd) != int(expected_hwnd):
        return DesktopActionResult(
            ok=False,
            summary="Your active Antigravity window changed before I could proceed, so I cancelled safely.",
            detail=f"ide_window_changed expected={expected_hwnd} got={ctx.hwnd}",
            app_canonical=ctx.app_canonical,
        )

    ide_label = "Antigravity" if ctx.app_canonical == "antigravity" else (ctx.app_canonical.title() or "Antigravity")
    ok, clicked_name = invoke_button_fn(ctx.hwnd, dec, scope, expected_button_name)
    if not ok:
        if not clicked_name:
            return DesktopActionResult(
                ok=False,
                summary=f"I couldn't find a {dec.title()} button in {ide_label} right now.",
                detail=f"ide_review_not_found decision={dec} hwnd={ctx.hwnd}",
                app_canonical=ctx.app_canonical,
            )
        return DesktopActionResult(
            ok=False,
            summary=f"I found {clicked_name} in {ide_label}, but couldn't click it right now.",
            detail=f"ide_review_invoke_failed decision={dec} btn={clicked_name!r} hwnd={ctx.hwnd}",
            app_canonical=ctx.app_canonical,
        )

    return DesktopActionResult(
        ok=True,
        summary=f"Done! Clicked {clicked_name} in {ide_label}.",
        detail=f"ide_review_ok decision={dec} btn={clicked_name!r} hwnd={ctx.hwnd}",
        app_canonical=ctx.app_canonical,
    )
