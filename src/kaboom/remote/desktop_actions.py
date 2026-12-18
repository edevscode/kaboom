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

import ctypes
from ctypes import wintypes
from dataclasses import dataclass
from difflib import SequenceMatcher
import os
from pathlib import Path
import re
import shutil
import string
import subprocess
import time
from typing import Callable, Optional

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
    "auntie gravity": "antigravity",
    "and gravity": "antigravity",
    "ide": "antigravity",
    "vscode": "vscode",
    "vs code": "vscode",
    "visual studio code": "vscode",
    "code": "vscode",
    "cursor": "cursor",
    "windsurf": "windsurf",
    "chrome": "chrome",
    "google chrome": "chrome",
    "browser": "chrome",
    "edge": "edge",
    "microsoft edge": "edge",
    "firefox": "firefox",
    "notepad": "notepad",
    "terminal": "terminal",
    "windows terminal": "terminal",
    "explorer": "explorer",
    "file explorer": "explorer",
    "spotify": "spotify",
    "discord": "discord",
}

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
) -> DesktopActionResult:
    """Open an allowlisted desktop application (with `--new-window` for IDEs when requested)."""
    key = normalize_app_key(app_name)
    if not key:
        return DesktopActionResult(
            ok=False,
            summary=f"I don't have '{app_name}' in my safe app list yet.",
            detail="unrecognized app",
        )
    exe = resolve_app_executable(key)
    if exe is None:
        return DesktopActionResult(
            ok=False,
            summary=f"I couldn't find {key} installed on this PC.",
            detail="executable not found",
            app_canonical=key,
        )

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


def open_project_folder(
    project_query: str,
    app_name: str = "antigravity",
    new_window: bool = False,
    search_dirs: Optional[list[Path]] = None,
    launch_fn: Callable[[list[str], Optional[str]], None] = _launch_detached_normal,
) -> DesktopActionResult:
    """Locate a project folder by name and open it in Antigravity IDE (or another IDE/Explorer)."""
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

SW_RESTORE = 9
CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002

INPUT_KEYBOARD = 1
KEYEVENTF_KEYUP = 0x0002

VK_RETURN = 0x0D
VK_SHIFT = 0x10
VK_CONTROL = 0x11
VK_MENU = 0x12  # Alt
VK_PRIOR = 0x21  # PageUp
VK_NEXT = 0x22   # PageDown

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
        inp = _INPUT(type=INPUT_KEYBOARD)
        inp.union.ki = _KEYBDINPUT(wVk=vk, wScan=0, dwFlags=0, time=0, dwExtraInfo=0)
        events.append(inp)
    for vk in reversed(vks):
        inp = _INPUT(type=INPUT_KEYBOARD)
        inp.union.ki = _KEYBDINPUT(wVk=vk, wScan=0, dwFlags=KEYEVENTF_KEYUP, time=0, dwExtraInfo=0)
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
) -> DesktopActionResult:
    """Switch foreground focus to a named app/project window or cycle to next/previous window."""
    windows = _list_switchable_windows(enum_windows_fn=enum_windows_fn, proc_name_fn=proc_name_fn)
    if not windows:
        return DesktopActionResult(
            ok=False,
            summary="I couldn't find any open app windows to switch to.",
            detail="no switchable windows",
        )

    fg = foreground_fn()
    fg_hwnd = fg.hwnd if fg is not None else 0
    query = (target or "").strip().strip('"\'.,!?')
    chosen: Optional[tuple[winapi.WindowInfo, str]] = None

    if query:
        q_norm = _norm_folder_token(query)
        target_app_key = normalize_app_key(query)
        scored: list[tuple[int, int, int, winapi.WindowInfo, str]] = []

        for idx, (win, pname) in enumerate(windows):
            canon = _canonical_app_for_process_name(pname)
            title_norm = _norm_folder_token(win.title)
            # Prefer a non-foreground window when cycling among multiple windows of the same app
            same_as_fg = 1 if win.hwnd == fg_hwnd else 0

            rank: Optional[int] = None
            sim_pen = 0
            if target_app_key and canon == target_app_key:
                rank = 0
            elif q_norm and title_norm == q_norm:
                rank = 0
            elif q_norm and q_norm in title_norm:
                rank = 1
            elif len(q_norm) >= 4:
                # Fuzzy match against title segments (e.g. "truck qa" -> "trackqa - Antigravity IDE")
                tokens = [
                    _norm_folder_token(seg)
                    for seg in re.split(r"[\s\-—–|:/\\]+", win.title)
                    if seg.strip()
                ]
                best_ratio = max((SequenceMatcher(None, q_norm, tok).ratio() for tok in tokens if tok), default=0.0)
                if best_ratio >= 0.72:
                    rank = 2
                    sim_pen = int(round((1.0 - best_ratio) * 1000))

            if rank is not None:
                scored.append((rank, same_as_fg, sim_pen + idx, win, pname))

        if not scored:
            return DesktopActionResult(
                ok=False,
                summary=f"I couldn't find an open window matching '{query}'.",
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


def open_ai_chat_panel(
    app_name: str = "antigravity",
    project_hint: str = "",
    shortcut: str = "ctrl+l",
    window_finder: Callable[[str, str], Optional[winapi.WindowInfo]] = find_target_app_window,
    focus_fn: Callable[[int], bool] = focus_window,
    key_combo_fn: Callable[[list[int]], bool] = _send_key_combo,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> DesktopActionResult:
    """Focus the target IDE window and idempotently open/focus its AI chat panel."""
    key = normalize_app_key(app_name) or "antigravity"
    win = window_finder(key, project_hint)
    if win is None:
        label = "Antigravity" if key == "antigravity" else key.title()
        return DesktopActionResult(
            ok=False,
            summary=f"I couldn't find an open {label} window right now. Ask me to open {label} first!",
            detail="window not found",
            app_canonical=key,
        )

    if not focus_fn(win.hwnd):
        label = "Antigravity" if key == "antigravity" else key.title()
        return DesktopActionResult(
            ok=False,
            summary=f"Couldn't bring {label} into focus (is the PC locked?).",
            detail="focus_window failed",
            app_canonical=key,
        )
    sleep_fn(0.25)

    focus_err = _focus_ai_chat_input(key, shortcut, key_combo_fn, sleep_fn)
    if focus_err is not None:
        return focus_err

    label = "Antigravity" if key == "antigravity" else key.title()
    return DesktopActionResult(
        ok=True,
        summary=f"Done! The chat panel is open in {label}. Ready for your prompt.",
        detail=f"focused hwnd={win.hwnd}, shortcut={shortcut}",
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
) -> DesktopActionResult:
    """Focus the IDE window, force focus into the AI chat box, paste prompt text, and press Enter."""
    clean_prompt = (prompt_text or "").strip()
    if not clean_prompt:
        return DesktopActionResult(ok=False, summary="You didn't give me a prompt to type yet.")

    key = normalize_app_key(app_name) or "antigravity"
    win = window_finder(key, project_hint)
    if win is None:
        label = "Antigravity" if key == "antigravity" else key.title()
        return DesktopActionResult(
            ok=False,
            summary=f"I couldn't find an open {label} window right now. Ask me to open {label} first!",
            detail="window not found",
            app_canonical=key,
        )

    if not focus_fn(win.hwnd):
        label = "Antigravity" if key == "antigravity" else key.title()
        return DesktopActionResult(
            ok=False,
            summary=f"Couldn't bring {label} into focus before pasting (is the PC locked?).",
            detail="focus_window failed",
            app_canonical=key,
        )
    sleep_fn(0.25)

    # Always focus the AI chat panel safely before pasting when open_panel=True (idempotent via Ctrl+0 -> Ctrl+L)
    if open_panel:
        focus_err = _focus_ai_chat_input(key, shortcut, key_combo_fn, sleep_fn)
        if focus_err is not None:
            return focus_err

    if not clipboard_fn(clean_prompt):
        return DesktopActionResult(
            ok=False,
            summary="Couldn't copy your prompt to the Windows clipboard.",
            detail="clipboard failed",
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
        key_combo_fn([VK_RETURN])

    label = "Antigravity" if key == "antigravity" else key.title()
    return DesktopActionResult(
        ok=True,
        summary=f"Done! I sent your prompt to {label}'s chat panel.",
        detail=f"focused hwnd={win.hwnd}, chars={len(clean_prompt)}, open_panel={open_panel}",
        app_canonical=key,
    )
