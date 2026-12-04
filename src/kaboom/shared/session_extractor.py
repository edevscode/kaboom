"""Read-only browser session extraction (Stage C) for Chromium SNSS and Firefox jsonlz4.

Strictly read-only: NEVER modifies, creates, deletes, or locks any browser profile file.
Excludes private/incognito browsing windows, internal browser/file schemes, embedded
credentials, and sensitive query parameters/fragments. Never logs URLs.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import logging
import os
from pathlib import Path
import re
import struct
import tempfile
from typing import Optional
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from kaboom.shared.browser import (
    CHROMIUM_BROWSER_FAMILIES,
    _is_safe_profile_value,
    _resolve_firefox_profile_dir,
    extract_user_data_dir,
)


# Safety caps to keep snapshots small and immune to malformed/huge session files
MAX_SESSION_FILE_BYTES = 16 * 1024 * 1024        # 16 MB max input file read
MAX_MOZLZ4_OUTPUT_BYTES = 32 * 1024 * 1024       # 32 MB max decompressed Firefox JSON
MAX_URL_LENGTH = 2048
MAX_CAPTURED_WINDOWS = 20
MAX_CAPTURED_TABS_PER_BROWSER = 100

# Chromium WebKit/FILETIME epoch offset from Unix epoch (1601-01-01 to 1970-01-01 in seconds)
_CHROME_EPOCH_OFFSET_SECONDS = 11644473600.0

# Chromium SNSS command IDs (components/sessions/core/session_service_commands.cc)
_SNSS_CMD_SET_TAB_WINDOW = 0
_SNSS_CMD_SET_TAB_INDEX_IN_WINDOW = 2
_SNSS_CMD_UPDATE_TAB_NAVIGATION = 6
_SNSS_CMD_SET_SELECTED_NAV_INDEX = 7
_SNSS_CMD_SET_SELECTED_TAB_IN_INDEX = 8
_SNSS_CMD_SET_WINDOW_TYPE = 9
_SNSS_CMD_SET_PINNED_STATE = 12
_SNSS_CMD_TAB_CLOSED = 16
_SNSS_CMD_WINDOW_CLOSED = 17
_SNSS_CMD_SET_ACTIVE_WINDOW = 20

# Query-parameter names (or substrings) that may carry authentication or secrets
_SENSITIVE_QUERY_EXACT: frozenset[str] = frozenset(
    {
        "code",
        "state",
        "sig",
        "sid",
        "key",
        "pwd",
        "pass",
        "auth",
        "jwt",
        "nonce",
        "ticket",
        "assertion",
        "oauth",
    }
)
_SENSITIVE_QUERY_SUBSTRINGS: tuple[str, ...] = (
    "token",
    "secret",
    "password",
    "passwd",
    "apikey",
    "api_key",
    "api-key",
    "access_key",
    "private_key",
    "signature",
    "session",
    "cookie",
    "credential",
    "auth_",
    "_auth",
    "bearer",
    "saml",
    "oauth",
)
_SENSITIVE_VALUE_RE = re.compile(
    r"(^eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{4,}$"
    r"|^gh[pousr]_[A-Za-z0-9]{20,}$"
    r"|^sk-[A-Za-z0-9_-]{16,}$"
    r"|^AIza[0-9A-Za-z_-]{20,}$"
    r"|^AKIA[0-9A-Z]{16}$)"
)
_SENSITIVE_FRAGMENT_TERMS: tuple[str, ...] = (
    "token",
    "secret",
    "password",
    "passwd",
    "auth=",
    "code=",
    "key=",
    "sig=",
    "session=",
    "jwt",
    "bearer",
)
_ALLOWED_WEB_SCHEMES: frozenset[str] = frozenset({"http", "https"})


@dataclass
class ExtractedBrowserWindow:
    """One sanitized browser window captured read-only from native session storage."""

    profile_dir: str = ""
    tabs: list[str] = field(default_factory=list)
    pinned_count: int = 0
    active_tab_index: int = 0


@dataclass
class ExtractedBrowserSession:
    """Read-only extracted windows/tabs for a single browser instance."""

    windows: list[ExtractedBrowserWindow] = field(default_factory=list)
    source: str = ""  # "chromium_snss" | "firefox_jsonlz4" | ""

    @property
    def total_tabs(self) -> int:
        return sum(len(w.tabs) for w in self.windows)


def sanitize_session_url(raw_url: str) -> Optional[str]:
    """Validate and sanitize a browser tab URL before saving or launching.

    - Allows ONLY http:// and https:// URLs with a non-empty host.
    - Rejects embedded userinfo credentials (user:pass@host) and control chars.
    - Strips sensitive query parameters (tokens, auth codes, secrets, signatures, JWTs)
      and sensitive URL fragments while preserving clean navigation URLs.
    """
    if not isinstance(raw_url, str):
        return None
    url = raw_url.strip()
    if not url or len(url) > MAX_URL_LENGTH:
        return None
    if any(ch in url for ch in ("\r", "\n", "\x00")):
        return None

    try:
        parts = urlsplit(url)
    except ValueError:
        return None

    scheme = (parts.scheme or "").lower()
    if scheme not in _ALLOWED_WEB_SCHEMES:
        return None
    if not parts.netloc:
        return None
    # Reject URLs carrying embedded username/password credentials
    if parts.username is not None or parts.password is not None:
        return None

    # Strip sensitive query parameters while preserving benign ones (e.g., ?v=..., ?q=...)
    clean_query = ""
    if parts.query:
        kept_pairs: list[tuple[str, str]] = []
        for k, v in parse_qsl(parts.query, keep_blank_values=True):
            kl = k.strip().lower()
            if kl in _SENSITIVE_QUERY_EXACT:
                continue
            if any(sub in kl for sub in _SENSITIVE_QUERY_SUBSTRINGS):
                continue
            if v and _SENSITIVE_VALUE_RE.match(v.strip()):
                continue
            kept_pairs.append((k, v))
        if kept_pairs:
            clean_query = urlencode(kept_pairs, doseq=True)

    # Strip fragment if it contains token/auth/secret-like parameters (e.g., OAuth implicit flow)
    clean_fragment = parts.fragment
    if clean_fragment:
        frag_l = clean_fragment.lower()
        if any(term in frag_l for term in _SENSITIVE_FRAGMENT_TERMS) or _SENSITIVE_VALUE_RE.match(clean_fragment):
            clean_fragment = ""

    cleaned = urlunsplit((scheme, parts.netloc, parts.path, clean_query, clean_fragment))
    if len(cleaned) > MAX_URL_LENGTH:
        return None
    return cleaned


def _read_pickle_int32(buf: bytes, offset: int) -> tuple[Optional[int], int]:
    if offset + 4 > len(buf):
        return None, len(buf)
    return struct.unpack("<i", buf[offset : offset + 4])[0], offset + 4


def _read_pickle_string(buf: bytes, offset: int) -> tuple[Optional[str], int]:
    if offset + 4 > len(buf):
        return None, len(buf)
    slen = struct.unpack("<I", buf[offset : offset + 4])[0]
    offset += 4
    if slen > len(buf) - offset:
        return None, len(buf)
    raw = buf[offset : offset + slen]
    aligned = (slen + 3) & ~3
    next_off = min(len(buf), offset + aligned)
    return raw.decode("utf-8", errors="replace"), next_off


def _unix_to_chrome_us(unix_ts: float) -> int:
    return int((unix_ts + _CHROME_EPOCH_OFFSET_SECONDS) * 1_000_000)


def parse_chromium_snss_bytes(
    data: bytes,
    profile_dir: str = "",
    shutdown_started_ts: Optional[float] = None,
) -> list[ExtractedBrowserWindow]:
    """Parse a Chromium SNSS v1-v4 session file in memory into sanitized windows/tabs.

    When shutdown_started_ts is supplied, windows/tabs closed by KABOOM during the
    shutdown window (>= shutdown_started_ts - 2s) are preserved so multi-window
    sequential WM_CLOSE does not drop earlier windows. Tabs/windows closed manually
    by the user before shutdown remain excluded.
    """
    if len(data) < 8 or data[:4] != b"SNSS":
        return []
    version = struct.unpack("<I", data[4:8])[0]
    if version not in (1, 2, 3, 4):
        return []

    cutoff_chrome_us: Optional[int] = (
        _unix_to_chrome_us(shutdown_started_ts - 2.0) if shutdown_started_ts is not None else None
    )

    tab_window: dict[int, int] = {}
    tab_index: dict[int, int] = {}
    tab_navs: dict[int, dict[int, str]] = {}
    tab_sel_nav: dict[int, int] = {}
    tab_pinned: dict[int, bool] = {}
    win_type: dict[int, int] = {}
    win_sel_tab: dict[int, int] = {}
    closed_tabs: dict[int, int] = {}      # tab_id -> close_time_us (0 if absent)
    closed_windows: dict[int, int] = {}   # window_id -> close_time_us (0 if absent)
    active_window_id: Optional[int] = None

    off = 8
    total_len = len(data)
    while off + 2 <= total_len:
        rec_size = struct.unpack("<H", data[off : off + 2])[0]
        off += 2
        if rec_size == 0 or off + rec_size > total_len:
            break
        cmd_id = data[off]
        payload = data[off + 1 : off + rec_size]
        off += rec_size

        if cmd_id == _SNSS_CMD_SET_TAB_WINDOW and len(payload) >= 8:
            wid, tid = struct.unpack("<ii", payload[:8])
            tab_window[tid] = wid
            # Re-associating a tab cancels any prior close record
            closed_tabs.pop(tid, None)
        elif cmd_id == _SNSS_CMD_SET_TAB_INDEX_IN_WINDOW and len(payload) >= 8:
            tid, idx = struct.unpack("<ii", payload[:8])
            tab_index[tid] = idx
        elif cmd_id == _SNSS_CMD_UPDATE_TAB_NAVIGATION and len(payload) >= 12:
            psize = struct.unpack("<I", payload[:4])[0]
            pbuf = payload[4 : min(len(payload), 4 + psize)]
            poff = 0
            tid, poff = _read_pickle_int32(pbuf, poff)
            nidx, poff = _read_pickle_int32(pbuf, poff)
            url, poff = _read_pickle_string(pbuf, poff)
            if tid is not None and nidx is not None and url is not None:
                tab_navs.setdefault(tid, {})[nidx] = url
        elif cmd_id == _SNSS_CMD_SET_SELECTED_NAV_INDEX and len(payload) >= 8:
            tid, nidx = struct.unpack("<ii", payload[:8])
            tab_sel_nav[tid] = nidx
        elif cmd_id == _SNSS_CMD_SET_SELECTED_TAB_IN_INDEX and len(payload) >= 8:
            wid, idx = struct.unpack("<ii", payload[:8])
            win_sel_tab[wid] = idx
        elif cmd_id == _SNSS_CMD_SET_WINDOW_TYPE and len(payload) >= 8:
            wid, wtype = struct.unpack("<ii", payload[:8])
            win_type[wid] = wtype
        elif cmd_id == _SNSS_CMD_SET_PINNED_STATE and len(payload) >= 5:
            tid = struct.unpack("<i", payload[:4])[0]
            tab_pinned[tid] = bool(payload[4])
        elif cmd_id == _SNSS_CMD_TAB_CLOSED and len(payload) >= 4:
            tid = struct.unpack("<i", payload[:4])[0]
            close_us = struct.unpack("<q", payload[8:16])[0] if len(payload) >= 16 else 0
            closed_tabs[tid] = close_us
        elif cmd_id == _SNSS_CMD_WINDOW_CLOSED and len(payload) >= 4:
            wid = struct.unpack("<i", payload[:4])[0]
            close_us = struct.unpack("<q", payload[8:16])[0] if len(payload) >= 16 else 0
            closed_windows[wid] = close_us
        elif cmd_id == _SNSS_CMD_SET_ACTIVE_WINDOW and len(payload) >= 4:
            active_window_id = struct.unpack("<i", payload[:4])[0]

    def _was_closed_before_shutdown(closed_map: dict[int, int], item_id: int) -> bool:
        if item_id not in closed_map:
            return False
        close_us = closed_map[item_id]
        if cutoff_chrome_us is not None and close_us >= cutoff_chrome_us:
            # Closed during KABOOM's own shutdown sequence — preserve!
            return False
        return True

    # Group live/shutdown-closed tabs by window
    tabs_by_win: dict[int, list[tuple[bool, int, int, str]]] = {}
    for tid, wid in tab_window.items():
        if _was_closed_before_shutdown(closed_windows, wid):
            continue
        if _was_closed_before_shutdown(closed_tabs, tid):
            continue
        # Only include normal browser windows (type 0 or unspecified)
        if win_type.get(wid, 0) != 0:
            continue
        navs = tab_navs.get(tid)
        if not navs:
            continue
        sel_idx = tab_sel_nav.get(tid)
        raw_url = navs[sel_idx] if sel_idx in navs else navs[max(navs.keys())]
        safe_url = sanitize_session_url(raw_url)
        if not safe_url:
            continue
        pinned = bool(tab_pinned.get(tid, False))
        t_idx = tab_index.get(tid, 1_000_000)
        tabs_by_win.setdefault(wid, []).append((not pinned, t_idx, tid, safe_url))

    # Order windows deterministically (active window last so it gains focus on restore,
    # or sorted by window ID for stability)
    ordered_wids = sorted(
        tabs_by_win.keys(),
        key=lambda wid: (wid == active_window_id, wid),
    )

    windows: list[ExtractedBrowserWindow] = []
    total_tabs = 0
    for wid in ordered_wids:
        if len(windows) >= MAX_CAPTURED_WINDOWS or total_tabs >= MAX_CAPTURED_TABS_PER_BROWSER:
            break
        entries = sorted(tabs_by_win[wid], key=lambda row: (row[0], row[1], row[2]))
        remaining_budget = MAX_CAPTURED_TABS_PER_BROWSER - total_tabs
        entries = entries[:remaining_budget]
        if not entries:
            continue

        urls = [row[3] for row in entries]
        pinned_count = sum(1 for row in entries if not row[0])
        raw_sel = win_sel_tab.get(wid, 0)
        active_idx = raw_sel if 0 <= raw_sel < len(urls) else 0
        windows.append(
            ExtractedBrowserWindow(
                profile_dir=profile_dir,
                tabs=urls,
                pinned_count=pinned_count,
                active_tab_index=active_idx,
            )
        )
        total_tabs += len(urls)

    return windows


def decompress_mozlz4(data: bytes) -> bytes:
    """Decompress a Mozilla mozLz40\\0 file using pure Python (zero external dependencies)."""
    if len(data) < 12 or data[:8] != b"mozLz40\x00":
        raise ValueError("Invalid mozLz40 header.")
    expected_size = struct.unpack("<I", data[8:12])[0]
    if expected_size > MAX_MOZLZ4_OUTPUT_BYTES:
        raise ValueError(f"mozLz4 uncompressed size exceeds safety limit ({expected_size} bytes).")

    src = data
    src_len = len(src)
    pos = 12
    out = bytearray()

    while pos < src_len:
        token = src[pos]
        pos += 1

        lit_len = token >> 4
        if lit_len == 15:
            while pos < src_len:
                extra = src[pos]
                pos += 1
                lit_len += extra
                if extra != 255:
                    break

        if pos + lit_len > src_len:
            raise ValueError("Truncated mozLz4 literal stream.")
        out.extend(src[pos : pos + lit_len])
        pos += lit_len

        if len(out) > expected_size:
            raise ValueError("mozLz4 output exceeded declared size.")
        if pos >= src_len:
            break

        if pos + 2 > src_len:
            raise ValueError("Truncated mozLz4 match offset.")
        offset = src[pos] | (src[pos + 1] << 8)
        pos += 2
        if offset == 0 or offset > len(out):
            raise ValueError("Invalid mozLz4 match offset.")

        match_len = (token & 0x0F) + 4
        if (token & 0x0F) == 15:
            while pos < src_len:
                extra = src[pos]
                pos += 1
                match_len += extra
                if extra != 255:
                    break

        if len(out) + match_len > expected_size:
            raise ValueError("mozLz4 match exceeded declared size.")

        start = len(out) - offset
        if offset >= match_len:
            out.extend(out[start : start + match_len])
        else:
            # Overlapping RLE-style match copy
            for i in range(match_len):
                out.append(out[start + i])

    if len(out) != expected_size:
        raise ValueError(f"mozLz4 size mismatch: got {len(out)}, expected {expected_size}.")
    return bytes(out)


def parse_firefox_session_bytes(
    data: bytes,
    profile_dir: str = "",
) -> list[ExtractedBrowserWindow]:
    """Parse Firefox recovery.jsonlz4 / sessionstore.jsonlz4 (or plain JSON) read-only.

    Explicitly excludes private browsing windows (isPrivate=True) and sanitizes all URLs.
    """
    try:
        raw_json = decompress_mozlz4(data) if data[:8] == b"mozLz40\x00" else data
        parsed = json.loads(raw_json.decode("utf-8"))
    except (ValueError, UnicodeDecodeError, json.JSONDecodeError):
        return []

    if not isinstance(parsed, dict):
        return []
    raw_windows = parsed.get("windows", [])
    if not isinstance(raw_windows, list):
        return []

    windows: list[ExtractedBrowserWindow] = []
    total_tabs = 0

    for win in raw_windows:
        if len(windows) >= MAX_CAPTURED_WINDOWS or total_tabs >= MAX_CAPTURED_TABS_PER_BROWSER:
            break
        if not isinstance(win, dict):
            continue
        # NEVER capture private browsing windows
        if win.get("isPrivate") is True:
            continue
        win_type = win.get("type")
        if win_type is not None and win_type != "navigator:browser":
            continue

        raw_tabs = win.get("tabs", [])
        if not isinstance(raw_tabs, list):
            continue

        urls: list[str] = []
        pinned_count = 0
        raw_selected = win.get("selected", 1)
        selected_0based = (raw_selected - 1) if isinstance(raw_selected, int) and raw_selected >= 1 else 0
        mapped_active = 0

        for idx, tab in enumerate(raw_tabs):
            if total_tabs + len(urls) >= MAX_CAPTURED_TABS_PER_BROWSER:
                break
            if not isinstance(tab, dict):
                continue
            entries = tab.get("entries", [])
            if not isinstance(entries, list) or not entries:
                continue
            raw_entry_idx = tab.get("index", len(entries))
            e_idx = (
                raw_entry_idx - 1
                if isinstance(raw_entry_idx, int) and 1 <= raw_entry_idx <= len(entries)
                else len(entries) - 1
            )
            entry_obj = entries[e_idx]
            if not isinstance(entry_obj, dict):
                continue
            safe_url = sanitize_session_url(str(entry_obj.get("url", "")))
            if not safe_url:
                continue
            if idx == selected_0based:
                mapped_active = len(urls)
            if tab.get("pinned") is True:
                pinned_count += 1
            urls.append(safe_url)

        if urls:
            windows.append(
                ExtractedBrowserWindow(
                    profile_dir=profile_dir,
                    tabs=urls,
                    pinned_count=pinned_count,
                    active_tab_index=mapped_active,
                )
            )
            total_tabs += len(urls)

    return windows


def _extract_profile_directory_arg(profile_args: list[str]) -> Optional[str]:
    """Extract safe --profile-directory value from browser profile_args if present."""
    i = 0
    while i < len(profile_args):
        arg = profile_args[i]
        arg_l = arg.lower()
        val: Optional[str] = None
        if arg_l.startswith("--profile-directory="):
            val = arg.split("=", 1)[1].strip().strip('"')
        elif arg_l == "--profile-directory" and i + 1 < len(profile_args):
            val = profile_args[i + 1].strip().strip('"')
            i += 1
        if val and _is_safe_profile_value(val) and "/" not in val and "\\" not in val and ".." not in val:
            return val
        i += 1
    return None


def _get_default_chromium_user_data_dir(family: str) -> Optional[Path]:
    local_app = os.environ.get("LOCALAPPDATA")
    roaming_app = os.environ.get("APPDATA")

    if family == "chrome" and local_app:
        return Path(local_app) / "Google" / "Chrome" / "User Data"
    if family == "edge" and local_app:
        return Path(local_app) / "Microsoft" / "Edge" / "User Data"
    if family == "brave" and local_app:
        return Path(local_app) / "BraveSoftware" / "Brave-Browser" / "User Data"
    if family == "vivaldi" and local_app:
        return Path(local_app) / "Vivaldi" / "User Data"
    if family == "opera" and roaming_app:
        return Path(roaming_app) / "Opera Software" / "Opera Stable"
    if family == "opera_gx" and roaming_app:
        return Path(roaming_app) / "Opera Software" / "Opera GX Stable"
    return None


def _resolve_chromium_profile_dirs(user_data_dir: Path, family: str, profile_args: list[str]) -> list[str]:
    """Return active Chromium profile directory names inside user_data_dir (read-only)."""
    explicit = _extract_profile_directory_arg(profile_args)
    if explicit:
        return [explicit]

    # Opera stores Sessions directly under its root profile directory
    if family in ("opera", "opera_gx") and (user_data_dir / "Sessions").is_dir():
        return [""]

    local_state = user_data_dir / "Local State"
    if local_state.is_file():
        try:
            if local_state.stat().st_size <= MAX_SESSION_FILE_BYTES:
                data = json.loads(local_state.read_text(encoding="utf-8", errors="ignore"))
                prof = data.get("profile", {}) if isinstance(data, dict) else {}
                if isinstance(prof, dict):
                    active = prof.get("last_active_profiles")
                    if isinstance(active, list):
                        clean = [
                            p
                            for p in active
                            if isinstance(p, str)
                            and p
                            and "/" not in p
                            and "\\" not in p
                            and ".." not in p
                            and (user_data_dir / p).is_dir()
                        ]
                        if clean:
                            return clean[:8]
                    last_used = prof.get("last_used")
                    if (
                        isinstance(last_used, str)
                        and last_used
                        and "/" not in last_used
                        and "\\" not in last_used
                        and ".." not in last_used
                        and (user_data_dir / last_used).is_dir()
                    ):
                        return [last_used]
        except (OSError, ValueError, json.JSONDecodeError):
            pass

    if (user_data_dir / "Default").is_dir():
        return ["Default"]
    return []


def _read_file_readonly_bounded(path: Path) -> Optional[bytes]:
    """Read a browser session file strictly read-only, skipping locked/oversized files."""
    try:
        st = path.stat()
        if st.st_size == 0 or st.st_size > MAX_SESSION_FILE_BYTES:
            return None
        with open(path, "rb") as f:
            return f.read(MAX_SESSION_FILE_BYTES)
    except OSError:
        return None


def _is_under_temp_dir(path_str: str) -> bool:
    if not path_str:
        return False
    try:
        p_norm = os.path.normcase(os.path.abspath(path_str))
        t_norm = os.path.normcase(os.path.abspath(tempfile.gettempdir()))
        return p_norm == t_norm or p_norm.startswith(t_norm + os.sep)
    except OSError:
        return False


def extract_browser_session(
    family: str,
    profile_args: list[str],
    exe_path: str = "",
    shutdown_started_ts: Optional[float] = None,
    min_valid_mtime: Optional[float] = None,
    logger: Optional[logging.Logger] = None,
) -> ExtractedBrowserSession:
    """Read-only extraction of open windows/tabs for a Chromium or Firefox browser.

    Never writes to browser profiles and never logs URLs.
    Returns an empty ExtractedBrowserSession on any unsupported/locked/missing profile.
    """
    family_l = (family or "").strip().lower()
    explicit_udd = extract_user_data_dir(profile_args)

    # Guard: synthetic/test executables placed inside %TEMP% without an explicit profile dir
    # must never read the host user's live browser profile directories.
    has_explicit_ff_profile = any(a in ("--profile", "-profile") for a in profile_args)
    if _is_under_temp_dir(exe_path) and not explicit_udd and not has_explicit_ff_profile:
        return ExtractedBrowserSession()

    if family_l in CHROMIUM_BROWSER_FAMILIES.values():
        udd_path = Path(explicit_udd) if explicit_udd else _get_default_chromium_user_data_dir(family_l)
        if not udd_path or not udd_path.is_dir():
            return ExtractedBrowserSession()

        profile_dirs = _resolve_chromium_profile_dirs(udd_path, family_l, profile_args)
        all_windows: list[ExtractedBrowserWindow] = []
        total_tabs = 0

        for pdir in profile_dirs:
            if len(all_windows) >= MAX_CAPTURED_WINDOWS or total_tabs >= MAX_CAPTURED_TABS_PER_BROWSER:
                break
            profile_root = (udd_path / pdir) if pdir else udd_path
            sess_dir = profile_root / "Sessions"
            if not sess_dir.is_dir():
                continue

            try:
                candidates = sorted(
                    sess_dir.glob("Session_*"),
                    key=lambda p: p.stat().st_mtime,
                    reverse=True,
                )
            except OSError:
                continue

            for candidate in candidates[:4]:
                try:
                    mtime = candidate.stat().st_mtime
                except OSError:
                    continue
                if min_valid_mtime is not None and mtime < min_valid_mtime:
                    continue

                raw_bytes = _read_file_readonly_bounded(candidate)
                if raw_bytes is None:
                    # Active file may still be exclusively locked if browser stayed open
                    continue

                parsed_wins = parse_chromium_snss_bytes(
                    raw_bytes,
                    profile_dir=pdir,
                    shutdown_started_ts=shutdown_started_ts,
                )
                if parsed_wins:
                    for w in parsed_wins:
                        if len(all_windows) >= MAX_CAPTURED_WINDOWS:
                            break
                        budget = MAX_CAPTURED_TABS_PER_BROWSER - total_tabs
                        if budget <= 0:
                            break
                        if len(w.tabs) > budget:
                            w.tabs = w.tabs[:budget]
                            w.active_tab_index = min(w.active_tab_index, len(w.tabs) - 1)
                            w.pinned_count = min(w.pinned_count, len(w.tabs))
                        all_windows.append(w)
                        total_tabs += len(w.tabs)
                    break  # Use the newest readable non-empty session file for this profile

        if all_windows:
            if logger:
                logger.info(
                    "Stage C: captured %d window(s), %d sanitized tab(s) for %s via chromium_snss.",
                    len(all_windows),
                    total_tabs,
                    family_l,
                )
            return ExtractedBrowserSession(windows=all_windows, source="chromium_snss")
        return ExtractedBrowserSession()

    if family_l == "firefox":
        profile_root = _resolve_firefox_profile_dir(profile_args)
        if not profile_root or not profile_root.is_dir():
            return ExtractedBrowserSession()

        for rel in (Path("sessionstore-backups") / "recovery.jsonlz4", Path("sessionstore.jsonlz4")):
            candidate = profile_root / rel
            if not candidate.is_file():
                continue
            try:
                if min_valid_mtime is not None and candidate.stat().st_mtime < min_valid_mtime:
                    continue
            except OSError:
                continue
            raw_bytes = _read_file_readonly_bounded(candidate)
            if raw_bytes is None:
                continue
            parsed_wins = parse_firefox_session_bytes(raw_bytes, profile_dir=profile_root.name)
            if parsed_wins:
                total_tabs = sum(len(w.tabs) for w in parsed_wins)
                if logger:
                    logger.info(
                        "Stage C: captured %d window(s), %d sanitized tab(s) for firefox via firefox_jsonlz4.",
                        len(parsed_wins),
                        total_tabs,
                    )
                return ExtractedBrowserSession(windows=parsed_wins, source="firefox_jsonlz4")

    return ExtractedBrowserSession()
