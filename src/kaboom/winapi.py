"""Win32 API bindings via ctypes for safe window, process, console, and shutdown control."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import os
import subprocess
from typing import Optional


# --- Win32 Constants ---
WM_CLOSE = 0x0010

GWL_STYLE = -16
GWL_EXSTYLE = -20

WS_EX_TOOLWINDOW = 0x00000080
WS_EX_APPWINDOW = 0x00040000

GW_OWNER = 4

DWMWA_CLOAKED = 14
DWM_CLOAKED_APP = 0x00000001
DWM_CLOAKED_SHELL = 0x00000002
DWM_CLOAKED_INHERITED = 0x00000004

# Windows Shell window classes always excluded from user-app discovery
SHELL_WINDOW_EXCLUDED_CLASSES: frozenset[str] = frozenset(
    {
        "Progman",
        "WorkerW",
        "Shell_TrayWnd",
        "Shell_SecondaryTrayWnd",
        "Windows.UI.Core.CoreWindow",
        "ForegroundStaging",
    }
)

# Window classes that are Windows Shell/UWP hosts and MUST remain filtered
# even when cloaked exclusively with DWM_CLOAKED_SHELL (0x2).
SHELL_AND_UWP_CLOAK_EXCLUDED_CLASSES: frozenset[str] = SHELL_WINDOW_EXCLUDED_CLASSES | frozenset(
    {
        "ApplicationFrameWindow",
        "TaskListThumbnailWnd",
        "XamlExplorerHostIslandWindow",
        "TopLevelWindowForOverflowXamlIsland",
        "NotifyIconOverflowWindow",
    }
)

WAIT_OBJECT_0 = 0x00000000
WAIT_ABANDONED = 0x00000080
WAIT_TIMEOUT = 0x00000102
WAIT_FAILED = 0xFFFFFFFF

VK_ESCAPE = 0x1B

STD_OUTPUT_HANDLE = -11
ENABLE_VIRTUAL_TERMINAL_PROCESSING = 0x0004

FILE_ATTRIBUTE_REPARSE_POINT = 0x00000400

TOKEN_ADJUST_PRIVILEGES = 0x0020
TOKEN_QUERY = 0x0008
SE_PRIVILEGE_ENABLED = 0x00000002
SE_SHUTDOWN_NAME = "SeShutdownPrivilege"

EWX_SHUTDOWN = 0x00000001
EWX_REBOOT = 0x00000002
EWX_POWEROFF = 0x00000008
SHTDN_REASON_MAJOR_OTHER = 0x00000000
SHTDN_REASON_MINOR_OTHER = 0x00000000
SHTDN_REASON_FLAG_PLANNED = 0x80000000

NORMAL_PRIORITY_CLASS = 0x00000020
BELOW_NORMAL_PRIORITY_CLASS = 0x00004000
PROCESS_INFO_POWER_THROTTLING = 4
PROCESS_POWER_THROTTLING_CURRENT_VERSION = 1
PROCESS_POWER_THROTTLING_EXECUTION_SPEED = 0x1


# --- Win32 Structures ---
class PROCESS_POWER_THROTTLING_STATE(ctypes.Structure):
    _fields_ = [
        ("Version", wintypes.ULONG),
        ("ControlMask", wintypes.ULONG),
        ("StateMask", wintypes.ULONG),
    ]
class LUID(ctypes.Structure):
    _fields_ = [("LowPart", wintypes.DWORD), ("HighPart", wintypes.LONG)]


class LUID_AND_ATTRIBUTES(ctypes.Structure):
    _fields_ = [("Luid", LUID), ("Attributes", wintypes.DWORD)]


class TOKEN_PRIVILEGES(ctypes.Structure):
    _fields_ = [
        ("PrivilegeCount", wintypes.DWORD),
        ("Privileges", LUID_AND_ATTRIBUTES * 1),
    ]


@dataclass(frozen=True)
class WindowInfo:
    """Metadata describing a Win32 window."""

    hwnd: int
    pid: int
    title: str
    class_name: str
    is_visible: bool
    is_enabled: bool
    owner_hwnd: int
    is_cloaked: bool
    ex_style: int
    cloaked_flags: int = 0


# --- DLL Bindings ---
user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)

try:
    dwmapi: Optional[ctypes.WinDLL] = ctypes.WinDLL("dwmapi", use_last_error=True)
except OSError:
    dwmapi = None

WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

# Configure key function signatures for 64-bit Windows safety
user32.EnumWindows.argtypes = [WNDENUMPROC, wintypes.LPARAM]
user32.EnumWindows.restype = wintypes.BOOL

user32.EnumChildWindows.argtypes = [wintypes.HWND, WNDENUMPROC, wintypes.LPARAM]
user32.EnumChildWindows.restype = wintypes.BOOL

user32.IsWindowVisible.argtypes = [wintypes.HWND]
user32.IsWindowVisible.restype = wintypes.BOOL

user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
user32.ShowWindow.restype = wintypes.BOOL

user32.IsWindowEnabled.argtypes = [wintypes.HWND]
user32.IsWindowEnabled.restype = wintypes.BOOL

user32.IsWindow.argtypes = [wintypes.HWND]
user32.IsWindow.restype = wintypes.BOOL

user32.IsHungAppWindow.argtypes = [wintypes.HWND]
user32.IsHungAppWindow.restype = wintypes.BOOL

user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
user32.GetWindowTextLengthW.restype = ctypes.c_int

user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetWindowTextW.restype = ctypes.c_int

user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetClassNameW.restype = ctypes.c_int

user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
user32.GetWindowThreadProcessId.restype = wintypes.DWORD

user32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
user32.GetWindow.restype = wintypes.HWND

# Use GetWindowLongPtrW on 64-bit Windows, fallback to GetWindowLongW on 32-bit
if hasattr(user32, "GetWindowLongPtrW"):
    _get_window_long_ptr = user32.GetWindowLongPtrW
    _get_window_long_ptr.argtypes = [wintypes.HWND, ctypes.c_int]
    _get_window_long_ptr.restype = ctypes.c_ssize_t
else:
    _get_window_long_ptr = user32.GetWindowLongW
    _get_window_long_ptr.argtypes = [wintypes.HWND, ctypes.c_int]
    _get_window_long_ptr.restype = ctypes.c_long

user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.PostMessageW.restype = wintypes.BOOL

user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
user32.GetAsyncKeyState.restype = ctypes.c_short

user32.ExitWindowsEx.argtypes = [wintypes.UINT, wintypes.DWORD]
user32.ExitWindowsEx.restype = wintypes.BOOL

kernel32.GetConsoleWindow.argtypes = []
kernel32.GetConsoleWindow.restype = wintypes.HWND

kernel32.GetConsoleProcessList.argtypes = [ctypes.POINTER(wintypes.DWORD), wintypes.DWORD]
kernel32.GetConsoleProcessList.restype = wintypes.DWORD

kernel32.SetConsoleTitleW.argtypes = [wintypes.LPCWSTR]
kernel32.SetConsoleTitleW.restype = wintypes.BOOL

kernel32.GetStdHandle.argtypes = [wintypes.DWORD]
kernel32.GetStdHandle.restype = wintypes.HANDLE

kernel32.GetConsoleMode.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
kernel32.GetConsoleMode.restype = wintypes.BOOL

kernel32.SetConsoleMode.argtypes = [wintypes.HANDLE, wintypes.DWORD]
kernel32.SetConsoleMode.restype = wintypes.BOOL

kernel32.ProcessIdToSessionId.argtypes = [wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
kernel32.ProcessIdToSessionId.restype = wintypes.BOOL

kernel32.GetCurrentProcess.argtypes = []
kernel32.GetCurrentProcess.restype = wintypes.HANDLE

kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
kernel32.CloseHandle.restype = wintypes.BOOL

kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
kernel32.CreateMutexW.restype = wintypes.HANDLE

kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
kernel32.WaitForSingleObject.restype = wintypes.DWORD

kernel32.ReleaseMutex.argtypes = [wintypes.HANDLE]
kernel32.ReleaseMutex.restype = wintypes.BOOL

kernel32.GetTickCount64.argtypes = []
kernel32.GetTickCount64.restype = ctypes.c_uint64

kernel32.SetPriorityClass.argtypes = [wintypes.HANDLE, wintypes.DWORD]
kernel32.SetPriorityClass.restype = wintypes.BOOL

kernel32.SetProcessWorkingSetSize.argtypes = [wintypes.HANDLE, ctypes.c_size_t, ctypes.c_size_t]
kernel32.SetProcessWorkingSetSize.restype = wintypes.BOOL

if hasattr(kernel32, "SetProcessInformation"):
    kernel32.SetProcessInformation.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    kernel32.SetProcessInformation.restype = wintypes.BOOL

advapi32.OpenProcessToken.argtypes = [
    wintypes.HANDLE,
    wintypes.DWORD,
    ctypes.POINTER(wintypes.HANDLE),
]
advapi32.OpenProcessToken.restype = wintypes.BOOL

advapi32.LookupPrivilegeValueW.argtypes = [
    wintypes.LPCWSTR,
    wintypes.LPCWSTR,
    ctypes.POINTER(LUID),
]
advapi32.LookupPrivilegeValueW.restype = wintypes.BOOL

advapi32.AdjustTokenPrivileges.argtypes = [
    wintypes.HANDLE,
    wintypes.BOOL,
    ctypes.POINTER(TOKEN_PRIVILEGES),
    wintypes.DWORD,
    ctypes.c_void_p,
    ctypes.c_void_p,
]
advapi32.AdjustTokenPrivileges.restype = wintypes.BOOL

if dwmapi is not None:
    dwmapi.DwmGetWindowAttribute.argtypes = [
        wintypes.HWND,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    dwmapi.DwmGetWindowAttribute.restype = ctypes.c_long


# --- Helper Functions ---
def enable_ansi_console() -> bool:
    """Enable ANSI escape sequences in the Windows console."""
    handle = kernel32.GetStdHandle(STD_OUTPUT_HANDLE)
    if not handle or handle == wintypes.HANDLE(-1).value:
        return False
    mode = wintypes.DWORD()
    if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
        return False
    new_mode = mode.value | ENABLE_VIRTUAL_TERMINAL_PROCESSING
    return bool(kernel32.SetConsoleMode(handle, new_mode))


def set_console_title(title: str) -> None:
    """Set the Windows console window title."""
    try:
        kernel32.SetConsoleTitleW(title)
    except Exception:
        pass


def get_console_hwnd() -> int:
    """Return the HWND of our own console window, or 0 if none."""
    return int(kernel32.GetConsoleWindow() or 0)


def get_console_process_pids() -> set[int]:
    """Return all PIDs attached to the current console session."""
    capacity = 64
    buf = (wintypes.DWORD * capacity)()
    count = int(kernel32.GetConsoleProcessList(buf, capacity))
    if count > capacity:
        buf = (wintypes.DWORD * count)()
        count = int(kernel32.GetConsoleProcessList(buf, count))
    return {int(buf[i]) for i in range(min(count, len(buf))) if buf[i]}


def is_conpty_hosted() -> bool:
    """Return True if our console is hosted inside a ConPTY terminal (e.g., Windows Terminal)."""
    if os.environ.get("WT_SESSION"):
        return True
    hwnd = get_console_hwnd()
    if hwnd and get_window_class(hwnd) == "PseudoConsoleWindow":
        return True
    return False


def get_session_id(pid: int) -> Optional[int]:
    """Return the Windows session ID for a PID, or None if unavailable."""
    session_id = wintypes.DWORD()
    if kernel32.ProcessIdToSessionId(pid, ctypes.byref(session_id)):
        return int(session_id.value)
    return None


def get_window_text(hwnd: int) -> str:
    """Return a window's title text safely."""
    length = user32.GetWindowTextLengthW(hwnd)
    if length <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(length + 1)
    user32.GetWindowTextW(hwnd, buf, length + 1)
    return buf.value.strip()


def get_window_class(hwnd: int) -> str:
    """Return a window's Win32 class name safely."""
    buf = ctypes.create_unicode_buffer(256)
    length = user32.GetClassNameW(hwnd, buf, 256)
    return buf.value[:length] if length > 0 else ""


def get_window_cloaked_flags(hwnd: int) -> int:
    """Return the raw DWMWA_CLOAKED bitmask for a window (0 if uncloaked or unavailable)."""
    if dwmapi is None:
        return 0
    cloaked = wintypes.DWORD(0)
    hr = dwmapi.DwmGetWindowAttribute(
        hwnd,
        DWMWA_CLOAKED,
        ctypes.byref(cloaked),
        ctypes.sizeof(cloaked),
    )
    return int(cloaked.value) if hr == 0 else 0


def is_window_cloaked(hwnd: int) -> bool:
    """Return True if a window has any DWMWA_CLOAKED bit set."""
    return get_window_cloaked_flags(hwnd) != 0


def enumerate_windows(include_hidden: bool = False) -> list[WindowInfo]:
    """Enumerate top-level Windows desktop windows with full metadata."""
    windows: list[WindowInfo] = []

    def _callback(hwnd: int, _lparam: int) -> bool:
        visible = bool(user32.IsWindowVisible(hwnd))
        if not include_hidden and not visible:
            return True

        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value == 0:
            return True

        title = get_window_text(hwnd)
        class_name = get_window_class(hwnd)
        enabled = bool(user32.IsWindowEnabled(hwnd))
        owner = int(user32.GetWindow(hwnd, GW_OWNER) or 0)
        ex_style = int(_get_window_long_ptr(hwnd, GWL_EXSTYLE))
        cloaked_flags = get_window_cloaked_flags(hwnd) if visible else 0
        cloaked = cloaked_flags != 0

        windows.append(
            WindowInfo(
                hwnd=int(hwnd),
                pid=int(pid.value),
                title=title,
                class_name=class_name,
                is_visible=visible,
                is_enabled=enabled,
                owner_hwnd=owner,
                is_cloaked=cloaked,
                ex_style=ex_style,
                cloaked_flags=cloaked_flags,
            )
        )
        return True

    callback_ptr = WNDENUMPROC(_callback)
    user32.EnumWindows(callback_ptr, 0)
    return windows


def get_uwp_child_pids(frame_hwnd: int, frame_pid: int) -> set[int]:
    """Find real UWP child process PIDs hosted inside ApplicationFrameHost."""
    child_pids: set[int] = set()

    def _child_cb(child_hwnd: int, _lparam: int) -> bool:
        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(child_hwnd, ctypes.byref(pid))
        if pid.value and int(pid.value) != frame_pid:
            child_pids.add(int(pid.value))
        return True

    callback_ptr = WNDENUMPROC(_child_cb)
    user32.EnumChildWindows(frame_hwnd, callback_ptr, 0)
    return child_pids


def is_virtual_desktop_cloaked_window(win: WindowInfo) -> bool:
    """Return True if a cloaked window matches a Win32/desktop app on another Virtual Desktop.

    Windows 10/11 applies DWM_CLOAKED_SHELL (0x2) to windows on inactive Virtual Desktops,
    but also occasionally to suspended UWP ApplicationFrameWindow/CoreWindow hosts.
    We therefore accept ONLY an exact DWM_CLOAKED_SHELL bitmask (rejecting DWM_CLOAKED_APP,
    DWM_CLOAKED_INHERITED, and combined masks) and conservatively exclude Shell/UWP host classes.
    """
    if win.cloaked_flags != DWM_CLOAKED_SHELL:
        return False
    if win.class_name in SHELL_AND_UWP_CLOAK_EXCLUDED_CLASSES:
        return False
    return True


def is_user_app_window(win: WindowInfo) -> bool:
    """Return True if a top-level window represents a normal user application window."""
    if not win.is_visible:
        return False
    if win.is_cloaked or win.cloaked_flags != 0:
        if not is_virtual_desktop_cloaked_window(win):
            return False
    if not win.title:
        return False
    # Ignore tool windows unless explicitly marked as an app window
    is_tool = bool(win.ex_style & WS_EX_TOOLWINDOW)
    is_app = bool(win.ex_style & WS_EX_APPWINDOW)
    if is_tool and not is_app:
        return False
    # Ignore owned popups/dialogs when building the primary app window list
    if win.owner_hwnd != 0 and not is_app:
        return False
    # Ignore Windows shell desktop/taskbar classes
    if win.class_name in SHELL_WINDOW_EXCLUDED_CLASSES:
        return False
    return True


def post_close(hwnd: int) -> bool:
    """Send a non-blocking WM_CLOSE message to a window."""
    if not user32.IsWindow(hwnd):
        return False
    return bool(user32.PostMessageW(hwnd, WM_CLOSE, 0, 0))


def is_window_alive(hwnd: int) -> bool:
    """Check if an HWND still exists."""
    return bool(user32.IsWindow(hwnd))


def is_window_enabled(hwnd: int) -> bool:
    """Check if an HWND is enabled (False often indicates an active modal dialog)."""
    if not user32.IsWindow(hwnd):
        return True
    return bool(user32.IsWindowEnabled(hwnd))


def is_window_hung(hwnd: int) -> bool:
    """Return True if Windows considers the application window unresponsive."""
    if not user32.IsWindow(hwnd):
        return False
    return bool(user32.IsHungAppWindow(hwnd))


def get_child_texts(hwnd: int) -> list[str]:
    """Collect visible text from child controls (useful for inspecting save dialogs)."""
    texts: list[str] = []

    def _child_cb(child_hwnd: int, _lparam: int) -> bool:
        text = get_window_text(child_hwnd)
        if text:
            texts.append(text)
        return True

    callback_ptr = WNDENUMPROC(_child_cb)
    user32.EnumChildWindows(hwnd, callback_ptr, 0)
    return texts


def clear_escape_key_state() -> None:
    """Flush stale VK_ESCAPE state prior to starting countdown polling."""
    user32.GetAsyncKeyState(VK_ESCAPE)


def is_escape_key_pressed() -> bool:
    """Return True if the ESC key is currently held down."""
    return bool(user32.GetAsyncKeyState(VK_ESCAPE) & 0x8000)


def _enable_shutdown_privilege() -> bool:
    """Enable SeShutdownPrivilege on the current process token."""
    token = wintypes.HANDLE()
    current_proc = kernel32.GetCurrentProcess()
    if not advapi32.OpenProcessToken(
        current_proc,
        TOKEN_ADJUST_PRIVILEGES | TOKEN_QUERY,
        ctypes.byref(token),
    ):
        return False

    try:
        luid = LUID()
        if not advapi32.LookupPrivilegeValueW(None, SE_SHUTDOWN_NAME, ctypes.byref(luid)):
            return False

        tp = TOKEN_PRIVILEGES()
        tp.PrivilegeCount = 1
        tp.Privileges[0].Luid = luid
        tp.Privileges[0].Attributes = SE_PRIVILEGE_ENABLED

        ctypes.set_last_error(0)
        if not advapi32.AdjustTokenPrivileges(token, False, ctypes.byref(tp), 0, None, None):
            return False
        return ctypes.get_last_error() == 0
    finally:
        kernel32.CloseHandle(token)


def initiate_windows_shutdown() -> tuple[bool, str]:
    """Initiate a clean, planned Windows shutdown without force-killing unsaved apps.

    Uses Win32 ExitWindowsEx with SeShutdownPrivilege first, then falls back to
    `shutdown.exe /s /t 0` (without `/f`) so Windows still respects unsaved prompts.
    """
    if _enable_shutdown_privilege():
        flags = EWX_SHUTDOWN | EWX_POWEROFF
        reason = (
            SHTDN_REASON_MAJOR_OTHER
            | SHTDN_REASON_MINOR_OTHER
            | SHTDN_REASON_FLAG_PLANNED
        )
        if user32.ExitWindowsEx(flags, reason):
            return True, "Win32 ExitWindowsEx(EWX_SHUTDOWN | EWX_POWEROFF)"

    # Fallback to Windows shutdown.exe without /f (/t 0 does NOT imply /f)
    shutdown_exe = os.path.join(
        os.environ.get("SystemRoot", r"C:\Windows"),
        "System32",
        "shutdown.exe",
    )
    try:
        result = subprocess.run(
            [
                shutdown_exe,
                "/s",
                "/t",
                "0",
                "/d",
                "p:0:0",
                "/c",
                "KABOOM - Ultimate Shutdown",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode == 0:
            return True, "shutdown.exe /s /t 0"
        err = (result.stderr or result.stdout or f"exit code {result.returncode}").strip()
        return False, f"shutdown.exe failed: {err}"
    except Exception as exc:
        return False, f"shutdown invocation failed: {exc}"


def initiate_windows_restart() -> tuple[bool, str]:
    """Initiate a clean, planned Windows restart without force-killing unsaved apps.

    Uses Win32 ExitWindowsEx(EWX_REBOOT) with SeShutdownPrivilege first, then falls back
    to `shutdown.exe /r /t 0` (without `/f`) so Windows still respects unsaved prompts.
    """
    if _enable_shutdown_privilege():
        flags = EWX_REBOOT
        reason = (
            SHTDN_REASON_MAJOR_OTHER
            | SHTDN_REASON_MINOR_OTHER
            | SHTDN_REASON_FLAG_PLANNED
        )
        if user32.ExitWindowsEx(flags, reason):
            return True, "Win32 ExitWindowsEx(EWX_REBOOT)"

    # Fallback to Windows shutdown.exe /r without /f
    shutdown_exe = os.path.join(
        os.environ.get("SystemRoot", r"C:\Windows"),
        "System32",
        "shutdown.exe",
    )
    try:
        result = subprocess.run(
            [
                shutdown_exe,
                "/r",
                "/t",
                "0",
                "/d",
                "p:0:0",
                "/c",
                "KABOOM - Restart",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode == 0:
            return True, "shutdown.exe /r /t 0"
        err = (result.stderr or result.stdout or f"exit code {result.returncode}").strip()
        return False, f"shutdown.exe /r failed: {err}"
    except Exception as exc:
        return False, f"restart invocation failed: {exc}"


def acquire_named_mutex(name: str) -> tuple[Optional[int], str]:
    """Non-blocking acquisition of a Windows Named Mutex.

    Returns (handle, status) where status is:
    - "acquired": mutex is owned by the calling thread/process (must release via release_named_mutex)
    - "busy": another thread/process currently owns the mutex
    - "error": mutex could not be created/queried
    """
    ctypes.set_last_error(0)
    handle = kernel32.CreateMutexW(None, False, name)
    if not handle:
        return None, "error"
    rc = int(kernel32.WaitForSingleObject(handle, 0))
    if rc in (WAIT_OBJECT_0, WAIT_ABANDONED):
        return int(handle), "acquired"
    kernel32.CloseHandle(handle)
    if rc == WAIT_TIMEOUT:
        return None, "busy"
    return None, "error"


def release_named_mutex(handle: Optional[int]) -> None:
    """Release and close a Windows Named Mutex handle acquired via acquire_named_mutex."""
    if not handle:
        return
    try:
        kernel32.ReleaseMutex(wintypes.HANDLE(handle))
    finally:
        kernel32.CloseHandle(wintypes.HANDLE(handle))


def hide_console_window() -> bool:
    """Hide the process's own console window (used for silent --background mode)."""
    hwnd = get_console_hwnd()
    if not hwnd:
        return False
    return bool(user32.ShowWindow(hwnd, 0))  # SW_HIDE = 0


def get_tick_count64() -> int:
    """Return monotonic milliseconds since Windows startup (immune to wall-clock/NTP jumps)."""
    return int(kernel32.GetTickCount64())


def set_efficiency_mode(enabled: bool = True) -> bool:
    """Toggle Windows EcoQoS Efficiency Mode + Below-Normal priority for the current process.

    Routes idle background work onto efficiency cores / low-power states so active apps
    and games keep 100% full CPU priority.
    """
    proc = kernel32.GetCurrentProcess()
    prio = BELOW_NORMAL_PRIORITY_CLASS if enabled else NORMAL_PRIORITY_CLASS
    prio_ok = bool(kernel32.SetPriorityClass(proc, prio))

    eco_ok = True
    if hasattr(kernel32, "SetProcessInformation"):
        state = PROCESS_POWER_THROTTLING_STATE(
            Version=PROCESS_POWER_THROTTLING_CURRENT_VERSION,
            ControlMask=PROCESS_POWER_THROTTLING_EXECUTION_SPEED,
            StateMask=PROCESS_POWER_THROTTLING_EXECUTION_SPEED if enabled else 0,
        )
        try:
            eco_ok = bool(
                kernel32.SetProcessInformation(
                    proc,
                    PROCESS_INFO_POWER_THROTTLING,
                    ctypes.byref(state),
                    ctypes.sizeof(state),
                )
            )
        except Exception:
            eco_ok = False
    return prio_ok or eco_ok


def trim_working_set() -> bool:
    """Hint to Windows Memory Manager to trim unused startup pages from physical RAM."""
    try:
        proc = kernel32.GetCurrentProcess()
        sentinel = ctypes.c_size_t(-1)
        return bool(kernel32.SetProcessWorkingSetSize(proc, sentinel, sentinel))
    except Exception:
        return False
