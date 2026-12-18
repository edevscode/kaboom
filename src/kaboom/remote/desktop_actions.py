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
import os
from pathlib import Path
import re
import shutil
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
    """Return standard user project root folders dynamically from the current user profile."""
    home = Path.home()
    candidates = [
        home / "Documents",
        home / "Projects",
        home / "projects",
        home / "Dev",
        home / "source" / "repos",
        home / "Desktop",
    ]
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


def _norm_folder_token(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (text or "").lower())


def find_project_folder(
    query: str,
    search_dirs: Optional[list[Path]] = None,
    max_depth: int = 2,
) -> Optional[Path]:
    """Find the best matching project directory for a spoken folder name.

    Ranking priority:
    1. Exact case-insensitive directory name match
    2. Exact alphanumeric-normalized match (`"track qa"` -> `"trackqa"`)
    3. Prefix match (preferring shallowest, then shortest name so `"trackqa"` beats `"TrackQA-backup"`)
    4. Substring match (preferring shallowest, then shortest name)
    """
    q_raw = (query or "").strip().strip('"\'.,!?')
    q_norm = _norm_folder_token(q_raw)
    if not q_norm:
        return None
    q_lower = q_raw.lower()

    roots = search_dirs if search_dirs is not None else get_default_project_search_dirs()
    best: Optional[tuple[int, int, int, Path]] = None

    def _scan(directory: Path, depth: int) -> None:
        nonlocal best
        if depth > max_depth:
            return
        try:
            entries = list(directory.iterdir())
        except OSError:
            return

        for entry in entries:
            try:
                if not entry.is_dir() or entry.is_symlink():
                    continue
            except OSError:
                continue

            name = entry.name
            low = name.lower()
            if name.startswith(".") or low in _IGNORED_DIR_NAMES:
                continue

            n_norm = _norm_folder_token(name)
            rank: Optional[int] = None
            if low == q_lower:
                rank = 0
            elif n_norm == q_norm:
                rank = 1
            elif n_norm.startswith(q_norm):
                rank = 2
            elif len(q_norm) >= 3 and q_norm in n_norm:
                rank = 3

            if rank is not None:
                score = (rank, depth, len(name), entry)
                if best is None or score[:3] < best[:3]:
                    best = score

            if depth < max_depth:
                _scan(entry, depth + 1)

    for root in roots:
        _scan(root, 1)

    return best[3] if best is not None else None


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
        for w in winapi.enumerate_top_level_windows()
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

    fg_hwnd = _user32.GetForegroundWindow()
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
        return ok
    finally:
        if attached_target:
            _user32.AttachThreadInput(my_tid, target_tid, False)
        if attached_fg:
            _user32.AttachThreadInput(my_tid, fg_tid, False)


def open_ai_chat_panel(
    app_name: str = "antigravity",
    project_hint: str = "",
    shortcut: str = "ctrl+l",
    window_finder: Callable[[str, str], Optional[winapi.WindowInfo]] = find_target_app_window,
    focus_fn: Callable[[int], bool] = focus_window,
    key_combo_fn: Callable[[list[int]], bool] = _send_key_combo,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> DesktopActionResult:
    """Focus the target IDE window and open/focus its AI chat panel (one standalone task)."""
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

    focus_fn(win.hwnd)
    sleep_fn(0.25)

    if not key_combo_fn(parse_shortcut_vks(shortcut)):
        return DesktopActionResult(
            ok=False,
            summary="Couldn't open the AI chat panel (is the PC locked?).",
            detail="sendinput shortcut failed",
            app_canonical=key,
        )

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
    """Focus the target IDE window, optionally open AI chat panel, paste prompt text, and press Enter."""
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

    focus_fn(win.hwnd)
    sleep_fn(0.25)

    # Only toggle the AI chat shortcut when explicitly requested so an already-open chat panel is never closed
    if open_panel:
        if not key_combo_fn(parse_shortcut_vks(shortcut)):
            return DesktopActionResult(
                ok=False,
                summary="Couldn't send the AI chat shortcut to the window (is the PC locked?).",
                detail="sendinput shortcut failed",
                app_canonical=key,
            )
        sleep_fn(0.45)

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
