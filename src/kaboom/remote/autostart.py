"""Delayed per-user Windows auto-start helpers for KABOOM - Remote.

Primary mechanism: Windows Task Scheduler per-user LogonTrigger with a configurable
delay (default 45s) and Priority=7 (BelowNormal), battery-friendly settings, and zero
Administrator privileges required — so KABOOM-Remote does not even launch until Windows
and Wi-Fi have finished starting up.

Fallback mechanism: HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Run with
`--background --startup-delay <N>` if Task Scheduler is restricted by policy.
"""

from __future__ import annotations

from dataclasses import dataclass
import getpass
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from typing import Any, Callable, Optional
import winreg
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape as xml_escape


RUN_KEY_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
AUTOSTART_VALUE_NAME = "KABOOMRemote"
TASK_NAME = "KABOOMRemote"
DEFAULT_STARTUP_DELAY_SECONDS = 45
MAX_STARTUP_DELAY_SECONDS = 600


@dataclass(frozen=True)
class AutostartStatus:
    """Current per-user auto-start state for KABOOM - Remote."""

    enabled: bool
    method: str = "none"  # "task_scheduler" | "registry" | "none"
    command: str = ""
    delay_seconds: int = 0


def clamp_startup_delay(delay_seconds: int) -> int:
    return max(0, min(MAX_STARTUP_DELAY_SECONDS, int(delay_seconds)))


def get_current_windows_user_id() -> str:
    """Return DOMAIN\\Username (or Username) for per-user LeastPrivilege Task Scheduler XML."""
    username = os.environ.get("USERNAME") or getpass.getuser()
    domain = os.environ.get("USERDOMAIN") or ""
    if domain:
        return f"{domain}\\{username}"
    return username


def _conhost_exe() -> str:
    return os.path.join(
        os.environ.get("SystemRoot", r"C:\Windows"),
        "System32",
        "conhost.exe",
    )


def resolve_autostart_parts(
    executable: Optional[Path] = None,
    config_path: Optional[Path] = None,
    startup_delay: int = 0,
    headless: bool = True,
) -> tuple[str, str]:
    """Return (executable_path, arguments_string) for Task Scheduler or Registry Run.

    When `headless=True` (default), wraps console executables via Windows' built-in
    `conhost.exe --headless` so Windows 11 never opens a visible Windows Terminal tab.
    """
    delay = clamp_startup_delay(startup_delay)
    arg_parts = ["--background"]
    if delay > 0:
        arg_parts.extend(["--startup-delay", str(delay)])
    if config_path is not None:
        arg_parts.extend(["--config", f'"{Path(config_path).resolve()}"'])

    target_exe = ""
    target_args = " ".join(arg_parts)
    is_gui_subsystem = False

    if executable is not None:
        target_exe = str(Path(executable).resolve())
    elif getattr(sys, "frozen", False):
        target_exe = str(Path(sys.executable).resolve())
    else:
        # Prefer built standalone KABOOM-Remote.exe if running from a repo checkout
        repo_root = Path(__file__).resolve().parents[3]
        built_exe = repo_root / "dist" / "KABOOM-Remote.exe"
        if built_exe.is_file():
            target_exe = str(built_exe.resolve())
        else:
            # Fallback to windowless pythonw.exe running remote/main.py directly
            py_exe = Path(sys.executable).resolve()
            pythonw = py_exe.with_name("pythonw.exe")
            if pythonw.is_file():
                target_exe = str(pythonw)
                is_gui_subsystem = True
            else:
                target_exe = str(py_exe)
            entry_script = Path(__file__).resolve().with_name("main.py")
            target_args = f'"{entry_script}" {target_args}'

    if headless and not is_gui_subsystem:
        return _conhost_exe(), f'--headless "{target_exe}" {target_args}'.strip()
    return target_exe, target_args


def resolve_autostart_command(
    executable: Optional[Path] = None,
    config_path: Optional[Path] = None,
    startup_delay: int = 0,
) -> str:
    """Build a single quoted command line string."""
    exe, args = resolve_autostart_parts(
        executable=executable,
        config_path=config_path,
        startup_delay=startup_delay,
    )
    return f'"{exe}" {args}'.strip()


def build_scheduled_task_xml(
    command: str,
    arguments: str,
    user_id: str,
    delay_seconds: int = DEFAULT_STARTUP_DELAY_SECONDS,
) -> str:
    """Generate Windows Task Scheduler v1.2 XML for delayed, battery-safe per-user logon start."""
    delay = clamp_startup_delay(delay_seconds)
    delay_node = f"\n      <Delay>PT{delay}S</Delay>" if delay > 0 else ""
    safe_user = xml_escape(user_id)
    safe_cmd = xml_escape(command)
    safe_args = xml_escape(arguments)
    return (
        '<?xml version="1.0" encoding="UTF-16"?>\n'
        '<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">\n'
        "  <RegistrationInfo>\n"
        "    <Description>KABOOM - Remote (Delayed low-priority Telegram phone remote)</Description>\n"
        "  </RegistrationInfo>\n"
        "  <Triggers>\n"
        "    <LogonTrigger>\n"
        f"      <Enabled>true</Enabled>\n"
        f"      <UserId>{safe_user}</UserId>{delay_node}\n"
        "    </LogonTrigger>\n"
        "  </Triggers>\n"
        "  <Principals>\n"
        '    <Principal id="Author">\n'
        f"      <UserId>{safe_user}</UserId>\n"
        "      <LogonType>InteractiveToken</LogonType>\n"
        "      <RunLevel>LeastPrivilege</RunLevel>\n"
        "    </Principal>\n"
        "  </Principals>\n"
        "  <Settings>\n"
        "    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>\n"
        "    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>\n"
        "    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>\n"
        "    <AllowHardTerminate>true</AllowHardTerminate>\n"
        "    <StartWhenAvailable>true</StartWhenAvailable>\n"
        "    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>\n"
        "    <AllowStartOnDemand>true</AllowStartOnDemand>\n"
        "    <Enabled>true</Enabled>\n"
        "    <Hidden>true</Hidden>\n"
        "    <RunOnlyIfIdle>false</RunOnlyIfIdle>\n"
        "    <WakeToRun>false</WakeToRun>\n"
        "    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>\n"
        "    <Priority>7</Priority>\n"
        "  </Settings>\n"
        '  <Actions Context="Author">\n'
        "    <Exec>\n"
        f"      <Command>{safe_cmd}</Command>\n"
        f"      <Arguments>{safe_args}</Arguments>\n"
        "    </Exec>\n"
        "  </Actions>\n"
        "</Task>\n"
    )


def _schtasks_exe() -> str:
    return os.path.join(
        os.environ.get("SystemRoot", r"C:\Windows"),
        "System32",
        "schtasks.exe",
    )


def _default_run_schtasks(args: list[str]) -> subprocess.CompletedProcess[str]:
    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    return subprocess.run(
        [_schtasks_exe(), *args],
        capture_output=True,
        text=True,
        check=False,
        creationflags=creation_flags,
    )


def _parse_iso_delay_seconds(raw_delay: str) -> int:
    """Parse Task Scheduler ISO-8601 duration like 'PT45S' or 'PT1M30S' into seconds."""
    if not raw_delay:
        return 0
    m = re.match(r"^PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?$", raw_delay.strip().upper())
    if not m:
        return 0
    hours = int(m.group(1) or 0)
    mins = int(m.group(2) or 0)
    secs = int(m.group(3) or 0)
    return hours * 3600 + mins * 60 + secs


def _parse_task_xml_status(xml_text: str) -> Optional[AutostartStatus]:
    """Parse `schtasks /Query /XML` output into an AutostartStatus."""
    try:
        root = ET.fromstring(xml_text.strip())
    except ET.ParseError:
        return None

    cmd = ""
    args = ""
    delay_sec = 0
    for elem in root.iter():
        tag = elem.tag.rsplit("}", 1)[-1]
        text = (elem.text or "").strip()
        if tag == "Command" and text:
            cmd = text
        elif tag == "Arguments" and text:
            args = text
        elif tag == "Delay" and text:
            delay_sec = _parse_iso_delay_seconds(text)

    if not cmd:
        return None
    full_cmd = f'"{cmd}" {args}'.strip() if not cmd.startswith('"') else f"{cmd} {args}".strip()
    return AutostartStatus(
        enabled=True,
        method="task_scheduler",
        command=full_cmd,
        delay_seconds=delay_sec,
    )


def _install_registry_autostart(
    command: str,
    value_name: str = AUTOSTART_VALUE_NAME,
    reg_module: Any = None,
) -> str:
    reg = reg_module if reg_module is not None else winreg
    with reg.CreateKeyEx(reg.HKEY_CURRENT_USER, RUN_KEY_PATH, 0, reg.KEY_SET_VALUE) as key:
        reg.SetValueEx(key, value_name, 0, reg.REG_SZ, command)
    return command


def _uninstall_registry_autostart(
    value_name: str = AUTOSTART_VALUE_NAME,
    reg_module: Any = None,
) -> bool:
    reg = reg_module if reg_module is not None else winreg
    try:
        with reg.OpenKey(reg.HKEY_CURRENT_USER, RUN_KEY_PATH, 0, reg.KEY_SET_VALUE) as key:
            reg.DeleteValue(key, value_name)
        return True
    except FileNotFoundError:
        return False


def _get_registry_autostart(
    value_name: str = AUTOSTART_VALUE_NAME,
    reg_module: Any = None,
) -> Optional[str]:
    reg = reg_module if reg_module is not None else winreg
    try:
        with reg.OpenKey(reg.HKEY_CURRENT_USER, RUN_KEY_PATH, 0, reg.KEY_READ) as key:
            val, _ = reg.QueryValueEx(key, value_name)
            return str(val) if isinstance(val, str) and val.strip() else None
    except FileNotFoundError:
        return None


def install_autostart(
    command: Optional[str] = None,
    value_name: str = AUTOSTART_VALUE_NAME,
    config_path: Optional[Path] = None,
    delay_seconds: int = DEFAULT_STARTUP_DELAY_SECONDS,
    executable: Optional[Path] = None,
    prefer_task_scheduler: bool = True,
    runner: Optional[Callable[[list[str]], subprocess.CompletedProcess[str]]] = None,
    reg_module: Any = None,
) -> AutostartStatus:
    """Register delayed auto-start via Windows Task Scheduler (falling back to HKCU Run)."""
    delay = clamp_startup_delay(delay_seconds)
    run_fn = runner if runner is not None else _default_run_schtasks

    # Explicit custom command string goes straight to registry when caller requests it
    if command is not None and not prefer_task_scheduler:
        stored = _install_registry_autostart(command, value_name=value_name, reg_module=reg_module)
        return AutostartStatus(enabled=True, method="registry", command=stored, delay_seconds=delay)

    if prefer_task_scheduler:
        if command is not None:
            cmd_exe, cmd_args = command, ""
        else:
            # Task Scheduler enforces the logon delay natively -> no runtime sleep arg needed
            cmd_exe, cmd_args = resolve_autostart_parts(
                executable=executable,
                config_path=config_path,
                startup_delay=0,
            )
        xml_content = build_scheduled_task_xml(
            command=cmd_exe,
            arguments=cmd_args,
            user_id=get_current_windows_user_id(),
            delay_seconds=delay,
        )
        tmp_path: Optional[Path] = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb",
                suffix=".xml",
                prefix="kaboom_task_",
                delete=False,
            ) as tmp:
                tmp.write(xml_content.encode("utf-16"))
                tmp_path = Path(tmp.name)

            res = run_fn(["/Create", "/TN", value_name, "/XML", str(tmp_path), "/F"])
            if res.returncode == 0:
                # Remove any legacy HKCU Run entry so KABOOM-Remote never launches twice
                try:
                    _uninstall_registry_autostart(value_name=value_name, reg_module=reg_module)
                except OSError:
                    pass
                full_cmd = f'"{cmd_exe}" {cmd_args}'.strip() if not cmd_exe.startswith('"') else f"{cmd_exe} {cmd_args}".strip()
                return AutostartStatus(
                    enabled=True,
                    method="task_scheduler",
                    command=full_cmd,
                    delay_seconds=delay,
                )
        except OSError:
            pass
        finally:
            if tmp_path is not None:
                try:
                    tmp_path.unlink()
                except OSError:
                    pass

    # Fallback: HKCU\...\Run with --startup-delay so boot stays unblocked
    fallback_cmd = (
        command
        if command is not None
        else resolve_autostart_command(
            executable=executable,
            config_path=config_path,
            startup_delay=delay,
        )
    )
    stored = _install_registry_autostart(fallback_cmd, value_name=value_name, reg_module=reg_module)
    return AutostartStatus(enabled=True, method="registry", command=stored, delay_seconds=delay)


def uninstall_autostart(
    value_name: str = AUTOSTART_VALUE_NAME,
    runner: Optional[Callable[[list[str]], subprocess.CompletedProcess[str]]] = None,
    reg_module: Any = None,
) -> bool:
    """Remove KABOOM Remote from BOTH Task Scheduler and HKCU Run. Returns True if any existed."""
    run_fn = runner if runner is not None else _default_run_schtasks
    removed_task = False
    try:
        res = run_fn(["/Delete", "/TN", value_name, "/F"])
        removed_task = res.returncode == 0
    except OSError:
        removed_task = False

    removed_reg = _uninstall_registry_autostart(value_name=value_name, reg_module=reg_module)
    return removed_task or removed_reg


def get_autostart_status(
    value_name: str = AUTOSTART_VALUE_NAME,
    runner: Optional[Callable[[list[str]], subprocess.CompletedProcess[str]]] = None,
    reg_module: Any = None,
) -> AutostartStatus:
    """Inspect Task Scheduler (preferred) and HKCU Run to report auto-start status."""
    run_fn = runner if runner is not None else _default_run_schtasks
    try:
        res = run_fn(["/Query", "/TN", value_name, "/XML"])
        if res.returncode == 0 and res.stdout:
            parsed = _parse_task_xml_status(res.stdout)
            if parsed is not None:
                return parsed
    except OSError:
        pass

    reg_cmd = _get_registry_autostart(value_name=value_name, reg_module=reg_module)
    if reg_cmd:
        delay = 0
        m = re.search(r"--startup-delay\s+(\d+)", reg_cmd)
        if m:
            delay = clamp_startup_delay(int(m.group(1)))
        return AutostartStatus(enabled=True, method="registry", command=reg_cmd, delay_seconds=delay)

    return AutostartStatus(enabled=False, method="none", command="", delay_seconds=0)


def get_autostart_command(
    value_name: str = AUTOSTART_VALUE_NAME,
    runner: Optional[Callable[[list[str]], subprocess.CompletedProcess[str]]] = None,
    reg_module: Any = None,
) -> Optional[str]:
    """Return the currently registered auto-start command string, or None if disabled."""
    status = get_autostart_status(value_name=value_name, runner=runner, reg_module=reg_module)
    return status.command if status.enabled else None
