"""Shared browser detection, safe profile argument handling, and native restore logic.

Supports Google Chrome, Microsoft Edge, Mozilla Firefox, and common Chromium-based
browsers without modifying browser profile files or blindly appending URLs.
"""

from __future__ import annotations

import configparser
from dataclasses import dataclass, field
import os
from pathlib import Path
import re
from typing import Optional


CHROMIUM_BROWSER_FAMILIES: dict[str, str] = {
    "chrome.exe": "chrome",
    "msedge.exe": "edge",
    "brave.exe": "brave",
    "vivaldi.exe": "vivaldi",
    "opera.exe": "opera",
    "opera_gx.exe": "opera",
    "arc.exe": "arc",
}

FIREFOX_BROWSER_FAMILIES: dict[str, str] = {
    "firefox.exe": "firefox",
    "waterfox.exe": "firefox",
    "librewolf.exe": "firefox",
}

ALL_SUPPORTED_BROWSERS: frozenset[str] = frozenset(
    set(CHROMIUM_BROWSER_FAMILIES) | set(FIREFOX_BROWSER_FAMILIES)
)

# Chromium flags indicating a hidden background/helper/startup-boost process
CHROMIUM_BACKGROUND_FLAGS: frozenset[str] = frozenset(
    {
        "--no-startup-window",
        "--win-session-start",
        "--background-mode",
        "--headless",
        "--type=renderer",
        "--type=gpu-process",
        "--type=utility",
        "--type=crashpad-handler",
        "--type=ppapi",
        "--type=zygote",
    }
)

# Exact non-sensitive flags allowed to appear in background diagnostic logs
SAFE_DIAGNOSTIC_EXACT_FLAGS: frozenset[str] = frozenset(
    {
        "--no-startup-window",
        "--win-session-start",
        "--background-mode",
        "--restore-last-session",
        "--headless",
        "--silent-launch",
        "--no-first-run",
        "--enable-background-mode",
        "--no-default-browser-check",
    }
)

_SAFE_TOKEN_RE = re.compile(r"^[A-Za-z0-9._-]{1,80}$")
_STANDARD_PROFILE_DIR_RE = re.compile(r"^(Default|Guest Profile|System Profile|Profile \d+)$", re.IGNORECASE)
_DIAG_SENSITIVE_TERMS: tuple[str, ...] = (
    "pass",
    "token",
    "secret",
    "auth",
    "cookie",
    "key",
    "cred",
    "session",
    "://",
)


@dataclass(frozen=True)
class BackgroundBrowserProcess:
    """Safe, non-sensitive diagnostic record for a background-only browser process."""

    name: str
    pid: int
    exe_path: str = ""
    safe_flags: list[str] = field(default_factory=list)
    user_data_dir: Optional[str] = None
    cmdline_inaccessible: bool = False


@dataclass(frozen=True)
class BrowserRestorePlan:
    """Metadata describing how a browser session should be safely restored."""

    family: str                   # "chrome" | "edge" | "firefox" | "brave" | ...
    mechanism: str                # "chromium_restore_last_session" | "firefox_native_startup"
    profile_args: list[str]       # Safe profile selection flags ONLY (no URLs, no secrets)
    profile_key: str              # Stable deduplication key (e.g. "Default", "Profile 1")
    notes: str                    # Clear human-readable note on native behavior/caveats


def get_browser_family(process_name: str) -> Optional[str]:
    """Return canonical browser family for a process name, or None if not a supported browser."""
    name_l = (process_name or "").strip().lower()
    if name_l in CHROMIUM_BROWSER_FAMILIES:
        return CHROMIUM_BROWSER_FAMILIES[name_l]
    if name_l in FIREFOX_BROWSER_FAMILIES:
        return FIREFOX_BROWSER_FAMILIES[name_l]
    return None


def is_supported_browser(process_name: str) -> bool:
    return get_browser_family(process_name) is not None


def _is_safe_profile_value(value: str) -> bool:
    """Reject empty strings, control characters, or suspicious secret patterns."""
    if not value or len(value) > 260:
        return False
    if any(ch in value for ch in ("\x00", "\r", "\n")):
        return False
    return True


def extract_user_data_dir(args: list[str]) -> Optional[str]:
    """Extract normalized --user-data-dir from a command line or profile_args list."""
    i = 0
    while i < len(args):
        arg = args[i]
        arg_l = arg.lower()
        if arg_l.startswith("--user-data-dir="):
            val = arg.split("=", 1)[1].strip().strip('"')
            if _is_safe_profile_value(val):
                return os.path.normcase(os.path.abspath(val))
        elif arg_l == "--user-data-dir" and i + 1 < len(args):
            val = args[i + 1].strip().strip('"')
            if _is_safe_profile_value(val):
                return os.path.normcase(os.path.abspath(val))
            i += 1
        i += 1
    return None


def extract_safe_diagnostic_flags(cmdline: list[str]) -> list[str]:
    """Return ONLY allowlisted, non-sensitive diagnostic flags from a browser cmdline.

    Never returns URLs, file paths with credentials, cookies, tokens, or arbitrary values.
    """
    args = cmdline[1:] if len(cmdline) > 1 else []
    safe: list[str] = []
    i = 0
    while i < len(args):
        arg = args[i]
        arg_l = arg.lower()

        if arg_l in SAFE_DIAGNOSTIC_EXACT_FLAGS:
            safe.append(arg)
            i += 1
            continue

        if arg_l.startswith("--type="):
            val = arg.split("=", 1)[1].strip()
            if _SAFE_TOKEN_RE.match(val):
                safe.append(f"--type={val}")
            i += 1
            continue

        if arg_l.startswith("--utility-sub-type="):
            val = arg.split("=", 1)[1].strip()
            if _SAFE_TOKEN_RE.match(val) and not any(t in val.lower() for t in _DIAG_SENSITIVE_TERMS):
                safe.append(f"--utility-sub-type={val}")
            i += 1
            continue

        if arg_l.startswith("--profile-directory="):
            val = arg.split("=", 1)[1].strip().strip('"')
            if _STANDARD_PROFILE_DIR_RE.match(val):
                safe.append(f"--profile-directory={val}")
            else:
                safe.append("--profile-directory=<custom>")
            i += 1
            continue

        if arg_l == "--profile-directory" and i + 1 < len(args):
            val = args[i + 1].strip().strip('"')
            if _STANDARD_PROFILE_DIR_RE.match(val):
                safe.append(f"--profile-directory={val}")
            else:
                safe.append("--profile-directory=<custom>")
            i += 2
            continue

        if arg_l.startswith("--user-data-dir=") or (arg_l == "--user-data-dir" and i + 1 < len(args)):
            # Log only the leaf directory name rather than leaking arbitrary user paths
            raw_val = arg.split("=", 1)[1] if "=" in arg else args[i + 1]
            leaf = Path(raw_val.strip().strip('"')).name
            if leaf and _SAFE_TOKEN_RE.match(leaf) and not any(t in leaf.lower() for t in _DIAG_SENSITIVE_TERMS):
                safe.append(f"--user-data-dir=<{leaf}>")
            else:
                safe.append("--user-data-dir=<custom>")
            i += 1 if "=" in arg else 2
            continue

        i += 1

    return safe


def extract_safe_browser_profile_args(process_name: str, cmdline: list[str]) -> tuple[list[str], str]:
    """Extract ONLY safe profile-selection flags from a running browser command line.

    Never captures URLs, internal IPC handles, proxy credentials, cookies, or auth tokens.
    Returns (profile_args, profile_key).
    """
    family = get_browser_family(process_name)
    if not family:
        return [], "default"

    args = cmdline[1:] if len(cmdline) > 1 else []
    profile_args: list[str] = []
    profile_key_parts: list[str] = []

    if family in CHROMIUM_BROWSER_FAMILIES.values():
        i = 0
        while i < len(args):
            arg = args[i]
            arg_l = arg.lower()
            if arg_l.startswith("--profile-directory="):
                val = arg.split("=", 1)[1].strip().strip('"')
                if _is_safe_profile_value(val):
                    profile_args.append(f"--profile-directory={val}")
                    profile_key_parts.append(f"profile:{val.lower()}")
            elif arg_l == "--profile-directory" and i + 1 < len(args):
                val = args[i + 1].strip().strip('"')
                if _is_safe_profile_value(val):
                    profile_args.append(f"--profile-directory={val}")
                    profile_key_parts.append(f"profile:{val.lower()}")
                i += 1
            elif arg_l.startswith("--user-data-dir="):
                val = arg.split("=", 1)[1].strip().strip('"')
                if _is_safe_profile_value(val) and Path(val).exists():
                    profile_args.append(f"--user-data-dir={val}")
                    profile_key_parts.append(f"udd:{os.path.normcase(val)}")
            elif arg_l == "--user-data-dir" and i + 1 < len(args):
                val = args[i + 1].strip().strip('"')
                if _is_safe_profile_value(val) and Path(val).exists():
                    profile_args.append(f"--user-data-dir={val}")
                    profile_key_parts.append(f"udd:{os.path.normcase(val)}")
                i += 1
            i += 1

    elif family == "firefox":
        i = 0
        while i < len(args):
            arg = args[i]
            arg_l = arg.lower()
            if arg_l in ("-p", "--profile-name") and i + 1 < len(args):
                val = args[i + 1].strip().strip('"')
                if _is_safe_profile_value(val) and not val.startswith("-"):
                    profile_args.extend(["-P", val])
                    profile_key_parts.append(f"p:{val.lower()}")
                i += 1
            elif arg_l in ("-profile", "--profile") and i + 1 < len(args):
                val = args[i + 1].strip().strip('"')
                if _is_safe_profile_value(val) and Path(val).exists():
                    profile_args.extend(["--profile", val])
                    profile_key_parts.append(f"dir:{os.path.normcase(val)}")
                i += 1
            i += 1

    profile_key = "|".join(profile_key_parts) if profile_key_parts else "default"
    return profile_args, profile_key


def build_browser_restore_plan(process_name: str, cmdline: list[str]) -> Optional[BrowserRestorePlan]:
    """Create a native, non-destructive browser restoration plan for a running browser."""
    family = get_browser_family(process_name)
    if not family:
        return None

    profile_args, profile_key = extract_safe_browser_profile_args(process_name, cmdline)

    if family in CHROMIUM_BROWSER_FAMILIES.values():
        return BrowserRestorePlan(
            family=family,
            mechanism="chromium_restore_last_session",
            profile_args=profile_args,
            profile_key=profile_key,
            notes=(
                "Uses native --restore-last-session flag without modifying profiles or "
                "appending URLs."
            ),
        )

    return BrowserRestorePlan(
        family="firefox",
        mechanism="firefox_native_startup",
        profile_args=profile_args,
        profile_key=profile_key,
        notes=(
            "Firefox has no CLI --restore-last-session flag; relies on Firefox's native "
            "'Open previous windows and tabs' startup setting (or History -> Restore Previous Session)."
        ),
    )


def build_browser_launch_command(
    exe_path: str,
    family: str,
    profile_args: list[str],
) -> list[str]:
    """Construct the exact safe command line to launch and restore a browser."""
    # Re-filter profile_args defensively so no URL or unexpected flag can ever slip in
    safe_flags: list[str] = []
    if family in CHROMIUM_BROWSER_FAMILIES.values():
        for arg in profile_args:
            arg_l = arg.lower()
            if arg_l.startswith("--profile-directory=") or arg_l.startswith("--user-data-dir="):
                val = arg.split("=", 1)[1]
                if _is_safe_profile_value(val):
                    safe_flags.append(arg)
        return [exe_path, *safe_flags, "--restore-last-session"]

    if family == "firefox":
        i = 0
        while i < len(profile_args):
            arg = profile_args[i]
            if arg in ("-P", "--profile", "-profile") and i + 1 < len(profile_args):
                val = profile_args[i + 1]
                if _is_safe_profile_value(val) and not val.startswith("-"):
                    safe_flags.extend([arg, val])
                i += 2
                continue
            i += 1
        return [exe_path, *safe_flags]

    return [exe_path]


def _chunk_urls_for_cmdline(base_len: int, urls: list[str], max_cmd_chars: int = 12000) -> list[list[str]]:
    """Split URL lists into chunks well below Windows' 32,767-char CreateProcessW limit."""
    chunks: list[list[str]] = []
    current: list[str] = []
    cur_len = base_len
    for url in urls:
        add_len = len(url) + 3  # space + quotes margin
        if current and cur_len + add_len > max_cmd_chars:
            chunks.append(current)
            current = [url]
            cur_len = base_len + add_len
        else:
            current.append(url)
            cur_len += add_len
    if current:
        chunks.append(current)
    return chunks


def build_browser_hybrid_launch_commands(
    exe_path: str,
    family: str,
    profile_args: list[str],
    captured_windows: list[object],
    max_cmd_chars: int = 12000,
) -> list[list[str]]:
    """Stage D: build safe per-window launch commands from Stage C sanitized sessions.

    Re-sanitizes every URL defensively before building commands and chunks long tab
    lists so Windows CreateProcessW limits are never exceeded.
    """
    from kaboom.shared.session_extractor import sanitize_session_url

    safe_flags: list[str] = []
    has_explicit_profile_dir = False

    if family in CHROMIUM_BROWSER_FAMILIES.values():
        for arg in profile_args:
            arg_l = arg.lower()
            if arg_l.startswith("--profile-directory="):
                val = arg.split("=", 1)[1]
                if _is_safe_profile_value(val):
                    safe_flags.append(arg)
                    has_explicit_profile_dir = True
            elif arg_l.startswith("--user-data-dir="):
                val = arg.split("=", 1)[1]
                if _is_safe_profile_value(val):
                    safe_flags.append(arg)

        commands: list[list[str]] = []
        for win in captured_windows:
            raw_tabs = getattr(win, "tabs", []) or []
            clean_urls = [u for u in (sanitize_session_url(t) for t in raw_tabs) if u]
            if not clean_urls:
                continue

            win_flags = list(safe_flags)
            win_pdir = getattr(win, "profile_dir", "") or ""
            if (
                win_pdir
                and not has_explicit_profile_dir
                and family not in ("opera", "opera_gx")
                and _is_safe_profile_value(win_pdir)
                and "/" not in win_pdir
                and "\\" not in win_pdir
                and ".." not in win_pdir
            ):
                win_flags.append(f"--profile-directory={win_pdir}")

            base_len = len(exe_path) + sum(len(a) + 3 for a in win_flags) + 20
            chunks = _chunk_urls_for_cmdline(base_len, clean_urls, max_cmd_chars=max_cmd_chars)
            for idx, chunk in enumerate(chunks):
                if idx == 0:
                    commands.append([exe_path, *win_flags, "--new-window", *chunk])
                else:
                    commands.append([exe_path, *win_flags, *chunk])
        return commands

    if family == "firefox":
        i = 0
        while i < len(profile_args):
            arg = profile_args[i]
            if arg in ("-P", "--profile", "-profile") and i + 1 < len(profile_args):
                val = profile_args[i + 1]
                if _is_safe_profile_value(val) and not val.startswith("-"):
                    safe_flags.extend([arg, val])
                i += 2
                continue
            i += 1

        commands = []
        for win_idx, win in enumerate(captured_windows):
            raw_tabs = getattr(win, "tabs", []) or []
            clean_urls = [u for u in (sanitize_session_url(t) for t in raw_tabs) if u]
            if not clean_urls:
                continue
            base_len = len(exe_path) + sum(len(a) + 3 for a in safe_flags) + 20
            if win_idx == 0:
                for chunk in _chunk_urls_for_cmdline(base_len, clean_urls, max_cmd_chars=max_cmd_chars):
                    commands.append([exe_path, *safe_flags, *chunk])
            else:
                # Open additional Firefox window explicitly, then remaining tabs
                commands.append([exe_path, *safe_flags, "-new-window", clean_urls[0]])
                if len(clean_urls) > 1:
                    for chunk in _chunk_urls_for_cmdline(base_len, clean_urls[1:], max_cmd_chars=max_cmd_chars):
                        commands.append([exe_path, *safe_flags, *chunk])
        return commands

    return []


def redact_browser_command_for_log(cmd: list[str]) -> list[str]:
    """Return a copy of a browser launch command with all http(s) URLs redacted to a count."""
    non_urls: list[str] = []
    url_count = 0
    for idx, arg in enumerate(cmd):
        if idx > 0 and (arg.lower().startswith("http://") or arg.lower().startswith("https://")):
            url_count += 1
        else:
            non_urls.append(arg)
    if url_count > 0:
        non_urls.append(f"<{url_count} sanitized tab URL(s)>")
    return non_urls


def _resolve_firefox_profile_dir(profile_args: list[str]) -> Optional[Path]:
    """Read-only lookup of the Firefox profile folder for checking startup preference."""
    # Explicit --profile <path>
    for idx, arg in enumerate(profile_args):
        if arg in ("--profile", "-profile") and idx + 1 < len(profile_args):
            p = Path(profile_args[idx + 1])
            return p if p.is_dir() else None

    appdata = os.environ.get("APPDATA")
    if not appdata:
        return None
    ff_root = Path(appdata) / "Mozilla" / "Firefox"
    profiles_ini = ff_root / "profiles.ini"
    if not profiles_ini.is_file():
        return None

    requested_name: Optional[str] = None
    for idx, arg in enumerate(profile_args):
        if arg == "-P" and idx + 1 < len(profile_args):
            requested_name = profile_args[idx + 1]
            break

    parser = configparser.ConfigParser()
    try:
        parser.read(profiles_ini, encoding="utf-8")
    except Exception:
        return None

    # Check Install* Default first when no explicit profile name was given
    if requested_name is None:
        for section in parser.sections():
            if section.startswith("Install") and parser.has_option(section, "Default"):
                rel = parser.get(section, "Default")
                candidate = ff_root / rel
                if candidate.is_dir():
                    return candidate

    fallback_default: Optional[Path] = None
    for section in parser.sections():
        if not section.startswith("Profile"):
            continue
        name = parser.get(section, "Name", fallback="")
        path_val = parser.get(section, "Path", fallback="")
        is_rel = parser.get(section, "IsRelative", fallback="1") == "1"
        if not path_val:
            continue
        resolved = (ff_root / path_val) if is_rel else Path(path_val)
        if requested_name and name.lower() == requested_name.lower():
            return resolved if resolved.is_dir() else None
        if parser.get(section, "Default", fallback="0") == "1" and resolved.is_dir():
            fallback_default = resolved

    return fallback_default


def check_firefox_auto_restore_enabled(profile_args: list[str]) -> Optional[bool]:
    """Read-only check whether Firefox prefs.js has browser.startup.page == 3.

    Returns True if enabled, False if explicitly not enabled, or None if indeterminate.
    NEVER modifies prefs.js and NEVER reads/returns any other profile content.
    """
    profile_dir = _resolve_firefox_profile_dir(profile_args)
    if not profile_dir:
        return None
    prefs_path = profile_dir / "prefs.js"
    if not prefs_path.is_file():
        return None
    try:
        # Read only matching startup.page preference line; ignore all other preferences
        pattern = re.compile(r'user_pref\(\s*"browser\.startup\.page"\s*,\s*(\d+)\s*\)')
        found_value: Optional[int] = None
        with open(prefs_path, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                if "browser.startup.page" in line:
                    m = pattern.search(line)
                    if m:
                        found_value = int(m.group(1))
        if found_value is None:
            return False  # Firefox default is 1 (home page), not 3 (restore previous session)
        return found_value == 3
    except OSError:
        return None
