"""Windows per-user login auto-start helpers for KABOOM - Remote.

Uses HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Run (no admin privileges
required) so KABOOM-Remote starts silently in the background when you sign in.
"""

from __future__ import annotations

from pathlib import Path
import sys
from typing import Any, Optional
import winreg


RUN_KEY_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
AUTOSTART_VALUE_NAME = "KABOOMRemote"


def resolve_autostart_command(
    executable: Optional[Path] = None,
    config_path: Optional[Path] = None,
) -> str:
    """Build the command line stored in the Windows Run registry key."""
    extra = f' --config "{Path(config_path).resolve()}"' if config_path else ""

    if executable is not None:
        return f'"{Path(executable).resolve()}" --background{extra}'

    if getattr(sys, "frozen", False):
        return f'"{Path(sys.executable).resolve()}" --background{extra}'

    # Prefer built standalone KABOOM-Remote.exe if running from a repo checkout
    repo_root = Path(__file__).resolve().parents[3]
    built_exe = repo_root / "dist" / "KABOOM-Remote.exe"
    if built_exe.is_file():
        return f'"{built_exe.resolve()}" --background{extra}'

    # Fallback to windowless pythonw.exe running the entry script directly
    py_exe = Path(sys.executable).resolve()
    pythonw = py_exe.with_name("pythonw.exe")
    interpreter = pythonw if pythonw.is_file() else py_exe
    entry_script = Path(__file__).resolve().with_name("main.py")
    return f'"{interpreter}" "{entry_script}" --background{extra}'


def install_autostart(
    command: Optional[str] = None,
    value_name: str = AUTOSTART_VALUE_NAME,
    config_path: Optional[Path] = None,
    reg_module: Any = None,
) -> str:
    """Register KABOOM Remote under HKCU\\...\\Run and return the stored command."""
    reg = reg_module if reg_module is not None else winreg
    cmd = command if command is not None else resolve_autostart_command(config_path=config_path)
    with reg.CreateKeyEx(reg.HKEY_CURRENT_USER, RUN_KEY_PATH, 0, reg.KEY_SET_VALUE) as key:
        reg.SetValueEx(key, value_name, 0, reg.REG_SZ, cmd)
    return cmd


def uninstall_autostart(
    value_name: str = AUTOSTART_VALUE_NAME,
    reg_module: Any = None,
) -> bool:
    """Remove KABOOM Remote from HKCU\\...\\Run. Returns True if removed, False if absent."""
    reg = reg_module if reg_module is not None else winreg
    try:
        with reg.OpenKey(reg.HKEY_CURRENT_USER, RUN_KEY_PATH, 0, reg.KEY_SET_VALUE) as key:
            reg.DeleteValue(key, value_name)
        return True
    except FileNotFoundError:
        return False


def get_autostart_command(
    value_name: str = AUTOSTART_VALUE_NAME,
    reg_module: Any = None,
) -> Optional[str]:
    """Return the currently registered auto-start command, or None if not installed."""
    reg = reg_module if reg_module is not None else winreg
    try:
        with reg.OpenKey(reg.HKEY_CURRENT_USER, RUN_KEY_PATH, 0, reg.KEY_READ) as key:
            val, _ = reg.QueryValueEx(key, value_name)
            return str(val) if isinstance(val, str) and val.strip() else None
    except FileNotFoundError:
        return None
