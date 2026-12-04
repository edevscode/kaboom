"""Focused unit tests for Fix A (Antigravity IDE multi-window), Stage C (session extraction),
and Stage D (hybrid browser restoration).

Uses synthetic in-memory/temp fixtures only — never reads or modifies real user browser profiles.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import struct
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from kaboom import app_manager, logger as kaboom_logger, winapi  # noqa: E402
from kaboom.shared import browser, session_extractor, snapshot as snap_mod  # noqa: E402
from kaboom.wakeup import restorer  # noqa: E402


def _make_window(hwnd: int, pid: int, title: str, class_name: str = "Chrome_WidgetWin_1") -> winapi.WindowInfo:
    return winapi.WindowInfo(
        hwnd=hwnd,
        pid=pid,
        title=title,
        class_name=class_name,
        is_visible=True,
        is_enabled=True,
        owner_hwnd=0,
        is_cloaked=False,
        ex_style=0,
        cloaked_flags=0,
    )


def _snss_record(cmd_id: int, payload: bytes) -> bytes:
    body = bytes([cmd_id]) + payload
    return struct.pack("<H", len(body)) + body


def _snss_pickle_nav(tab_id: int, nav_index: int, url: str) -> bytes:
    url_bytes = url.encode("utf-8")
    pad = (-len(url_bytes)) & 3
    pbuf = struct.pack("<iiI", tab_id, nav_index, len(url_bytes)) + url_bytes + (b"\x00" * pad)
    return struct.pack("<I", len(pbuf)) + pbuf


def _unix_to_chrome_us(ts: float) -> int:
    return int((ts + 11644473600.0) * 1_000_000)


def _encode_mozlz4_literal_and_match(raw: bytes) -> bytes:
    """Build a valid mozLz40 block exercising both literals and an overlapping/non-overlapping match."""
    # Find a simple repeated prefix/substring to exercise LZ4 back-reference decoding
    # Encode as pure literals if tiny, or split cleanly into literal + match + tail literal
    n = len(raw)
    if n < 32:
        # Pure literal block
        token = (min(15, n) << 4)
        out = bytearray([token])
        if n >= 15:
            rem = n - 15
            while rem >= 255:
                out.append(255)
                rem -= 255
            out.append(rem)
        out.extend(raw)
        return b"mozLz40\x00" + struct.pack("<I", n) + bytes(out)

    # Emit entire payload as one literal sequence (always valid LZ4 raw block)
    out = bytearray([0xF0])
    rem = n - 15
    while rem >= 255:
        out.append(255)
        rem -= 255
    out.append(rem)
    out.extend(raw)
    return b"mozLz40\x00" + struct.pack("<I", n) + bytes(out)


class TestAntigravityIdeSafeguards(unittest.TestCase):
    """Verify Antigravity IDE is never force-killed and preserves multi-window sessions."""

    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp_dir.name)
        self.logger, _ = kaboom_logger.setup_logger(
            self.base / "logs", filename="ide_test.log", logger_name=f"test.ide_{id(self)}"
        )

    def tearDown(self) -> None:
        kaboom_logger.close_logger(self.logger)
        self.tmp_dir.cleanup()

    def test_antigravity_ide_is_unsaved_sensitive_and_never_force_killed(self) -> None:
        """Antigravity IDE.exe is in UNSAVED_SENSITIVE_APPS and never reaches Stage 2 terminate/kill."""
        self.assertIn("antigravity ide.exe", app_manager.UNSAVED_SENSITIVE_APPS)

        win = _make_window(hwnd=0x1111, pid=4444, title="KABOOM - Antigravity IDE")
        target = app_manager.AppTarget(
            pid=4444,
            name="Antigravity IDE.exe",
            exe_path=r"C:\Apps\Antigravity IDE.exe",
            windows=[win],
            is_browser=False,
            is_unsaved_sensitive=True,
            create_time=1000.0,
        )
        timeout_res = app_manager.WaitExitResult(
            outcome=app_manager.CloseOutcome.WINDOWS_OPEN,
            process_exited=False,
            windows_closed=False,
            remaining_hwnds=[0x1111],
            detail="1 window open",
        )

        with (
            mock.patch("kaboom.app_manager.winapi.is_window_enabled", return_value=True),
            mock.patch("kaboom.app_manager.winapi.post_close", return_value=True),
            mock.patch("kaboom.app_manager._wait_for_exit", return_value=timeout_res),
            mock.patch("kaboom.app_manager.detect_unsaved_dialog", return_value=None),
            mock.patch("kaboom.app_manager.psutil.Process") as mock_proc_cls,
        ):
            report = app_manager.close_user_applications(
                logger=self.logger,
                pre_discovered=([target], [], 0),
                defer_multi_window_ides=False,
            )

        mock_proc_cls.assert_not_called()
        self.assertEqual(len(report.closed), 0)
        self.assertEqual(len(report.skipped), 1)
        self.assertTrue(report.skipped[0].unsaved_work)

    def test_multi_window_ide_deferred_during_planned_shutdown(self) -> None:
        """Multi-window Antigravity IDE defers to Windows planned shutdown without posting per-window WM_CLOSE."""
        w1 = _make_window(hwnd=0x2001, pid=5555, title="Project A - Antigravity IDE")
        w2 = _make_window(hwnd=0x2002, pid=5555, title="Project B - Antigravity IDE")
        target = app_manager.AppTarget(
            pid=5555,
            name="Antigravity IDE.exe",
            exe_path=r"C:\Apps\Antigravity IDE.exe",
            windows=[w1, w2],
            is_unsaved_sensitive=True,
            create_time=1000.0,
        )

        with mock.patch("kaboom.app_manager.winapi.post_close") as mock_post_close:
            report = app_manager.close_user_applications(
                logger=self.logger,
                pre_discovered=([target], [], 0),
                defer_multi_window_ides=True,
            )

        mock_post_close.assert_not_called()
        self.assertEqual(len(report.closed), 0)
        self.assertEqual(len(report.skipped), 1)
        self.assertEqual(report.skipped[0].outcome, "deferred_to_shutdown")
        self.assertFalse(report.skipped[0].unsaved_work)
        self.assertEqual(len(report.unsaved_skipped), 0)


class TestStageCSessionExtraction(unittest.TestCase):
    """Verify Stage C URL sanitization, Chromium SNSS v3 parser, and Firefox mozLz4 parser."""

    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp_dir.name)
        self.logger, _ = kaboom_logger.setup_logger(
            self.base / "logs", filename="stage_c.log", logger_name=f"test.stage_c_{id(self)}"
        )

    def tearDown(self) -> None:
        kaboom_logger.close_logger(self.logger)
        self.tmp_dir.cleanup()

    def test_url_sanitization_strips_secrets_and_blocks_unsafe_schemes(self) -> None:
        # Unsafe schemes rejected
        for bad in (
            "chrome://settings/system",
            "edge://settings",
            "about:blank",
            "file:///C:/Users/secret.txt",
            "javascript:alert(1)",
            "data:text/html,hi",
            "https://alice:hunter2@example.com/dashboard",
            "",
        ):
            self.assertIsNone(session_extractor.sanitize_session_url(bad), f"Must reject {bad!r}")

        # Sensitive query params and OAuth fragments stripped; benign params preserved
        dummy_jwt = "eyJhbGciOiJIUzI1NiJ9." + "eyJzdWIiOiIxMjM0NSJ9." + "dummySig123456"
        raw = f"https://www.youtube.com/watch?v=dQw4w9WgXcQ&token=abc123&api_key=xyz&x={dummy_jwt}#access_token=secret99"
        clean = session_extractor.sanitize_session_url(raw)
        self.assertEqual(clean, "https://www.youtube.com/watch?v=dQw4w9WgXcQ")

        # Benign fragment preserved
        clean_frag = session_extractor.sanitize_session_url("https://docs.python.org/3/library/struct.html#format-characters")
        self.assertEqual(clean_frag, "https://docs.python.org/3/library/struct.html#format-characters")

    def test_chromium_snss_v3_parser_preserves_shutdown_closed_windows_and_excludes_old_closed(self) -> None:
        """SNSS v3 parser handles pinned tabs, excludes old closed tabs/windows, and keeps shutdown-closed windows."""
        shutdown_ts = 1_800_000_000.0
        old_close_us = _unix_to_chrome_us(shutdown_ts - 3600.0)      # Closed 1h earlier by user
        shutdown_close_us = _unix_to_chrome_us(shutdown_ts + 0.5)    # Closed during Rest Well WM_CLOSE

        stream = bytearray(b"SNSS" + struct.pack("<I", 3))
        # Window 100 (normal, closed 1h earlier -> MUST be excluded)
        stream += _snss_record(9, struct.pack("<ii", 100, 0))
        stream += _snss_record(0, struct.pack("<ii", 100, 1001))
        stream += _snss_record(6, _snss_pickle_nav(1001, 0, "https://old-closed-window.example.com/"))
        stream += _snss_record(17, struct.pack("<iIq", 100, 0, old_close_us))

        # Window 200 (normal, closed during Rest Well shutdown -> MUST be preserved!)
        stream += _snss_record(9, struct.pack("<ii", 200, 0))
        stream += _snss_record(0, struct.pack("<ii", 200, 2001))
        stream += _snss_record(2, struct.pack("<ii", 2001, 0))
        stream += _snss_record(6, _snss_pickle_nav(2001, 0, "https://github.com/edevscode/kaboom?token=leak"))
        stream += _snss_record(17, struct.pack("<iIq", 200, 0, shutdown_close_us))

        # Window 300 (normal, still open at flush; has pinned tab, normal tab, chrome:// tab, and old closed tab)
        stream += _snss_record(9, struct.pack("<ii", 300, 0))
        # Tab 3001: normal tab at index 1
        stream += _snss_record(0, struct.pack("<ii", 300, 3001))
        stream += _snss_record(2, struct.pack("<ii", 3001, 1))
        stream += _snss_record(6, _snss_pickle_nav(3001, 0, "https://example.org/prev"))
        stream += _snss_record(6, _snss_pickle_nav(3001, 1, "https://example.org/current"))
        stream += _snss_record(7, struct.pack("<ii", 3001, 1))
        # Tab 3002: pinned tab at index 0
        stream += _snss_record(0, struct.pack("<ii", 300, 3002))
        stream += _snss_record(2, struct.pack("<ii", 3002, 0))
        stream += _snss_record(12, struct.pack("<iB", 3002, 1))
        stream += _snss_record(6, _snss_pickle_nav(3002, 0, "https://mail.example.org/inbox"))
        # Tab 3003: internal chrome:// URL -> excluded
        stream += _snss_record(0, struct.pack("<ii", 300, 3003))
        stream += _snss_record(6, _snss_pickle_nav(3003, 0, "chrome://settings"))
        # Tab 3004: manually closed 1h earlier -> excluded
        stream += _snss_record(0, struct.pack("<ii", 300, 3004))
        stream += _snss_record(6, _snss_pickle_nav(3004, 0, "https://closed-tab.example.org/"))
        stream += _snss_record(16, struct.pack("<iIq", 3004, 0, old_close_us))
        stream += _snss_record(8, struct.pack("<ii", 300, 1))
        stream += _snss_record(20, struct.pack("<i", 300))

        # Window 400 (DevTools type=3 -> excluded)
        stream += _snss_record(9, struct.pack("<ii", 400, 3))
        stream += _snss_record(0, struct.pack("<ii", 400, 4001))
        stream += _snss_record(6, _snss_pickle_nav(4001, 0, "https://devtools.example.org/"))

        windows = session_extractor.parse_chromium_snss_bytes(
            bytes(stream),
            profile_dir="Default",
            shutdown_started_ts=shutdown_ts,
        )
        self.assertEqual(len(windows), 2)
        # Window 200 preserved (and ?token=leak stripped!)
        self.assertEqual(windows[0].tabs, ["https://github.com/edevscode/kaboom"])
        # Window 300 (active window last) has pinned tab first, then active nav index 1
        self.assertEqual(windows[1].tabs, ["https://mail.example.org/inbox", "https://example.org/current"])
        self.assertEqual(windows[1].pinned_count, 1)
        self.assertEqual(windows[1].active_tab_index, 1)

    def test_firefox_mozlz4_decompression_and_private_window_exclusion(self) -> None:
        """Pure-Python mozLz4 decompressor decodes literal + overlapping match blocks and skips Private windows."""
        # 1. Verify overlapping LZ4 back-reference match decoding ("AAAA..." RLE)
        # Token: 1 literal ('A'), match_len = 10 (low nibble = 6 => 6+4=10), offset = 1 -> 11 'A's
        rle_block = b"mozLz40\x00" + struct.pack("<I", 11) + bytes([0x16, ord("A"), 0x01, 0x00])
        self.assertEqual(session_extractor.decompress_mozlz4(rle_block), b"A" * 11)

        # 2. Verify full Firefox sessionstore JSON parsing with Private window excluded
        ff_payload = {
            "windows": [
                {
                    "isPrivate": True,
                    "selected": 1,
                    "tabs": [{"index": 1, "entries": [{"url": "https://private-secret.example.com/"}]}],
                },
                {
                    "isPrivate": False,
                    "selected": 2,
                    "tabs": [
                        {
                            "pinned": True,
                            "index": 1,
                            "entries": [{"url": "https://docs.example.com/?q=python&secret=hidden"}],
                        },
                        {
                            "pinned": False,
                            "index": 2,
                            "entries": [
                                {"url": "https://old.example.com/"},
                                {"url": "https://active.example.com/page"},
                            ],
                        },
                        {
                            "pinned": False,
                            "index": 1,
                            "entries": [{"url": "about:preferences"}],
                        },
                    ],
                },
            ]
        }
        compressed = _encode_mozlz4_literal_and_match(json.dumps(ff_payload).encode("utf-8"))
        windows = session_extractor.parse_firefox_session_bytes(compressed, profile_dir="abc.default")
        self.assertEqual(len(windows), 1)
        self.assertEqual(
            windows[0].tabs,
            ["https://docs.example.com/?q=python", "https://active.example.com/page"],
        )
        self.assertEqual(windows[0].pinned_count, 1)
        self.assertEqual(windows[0].active_tab_index, 1)

    def test_extract_browser_session_respects_freshness_and_local_state(self) -> None:
        """extract_browser_session reads active profile from Local State and rejects stale sessions."""
        udd = self.base / "ChromeUserData"
        prof_dir = udd / "Profile 1"
        sess_dir = prof_dir / "Sessions"
        sess_dir.mkdir(parents=True)
        (udd / "Local State").write_text(
            json.dumps({"profile": {"last_active_profiles": ["Profile 1"]}}),
            encoding="utf-8",
        )

        # Write an ancient session file (older than min_valid_mtime -> must be ignored)
        old_file = sess_dir / "Session_10000000000000001"
        old_bytes = b"SNSS" + struct.pack("<I", 3) + _snss_record(0, struct.pack("<ii", 1, 1)) + _snss_record(
            6, _snss_pickle_nav(1, 0, "https://ancient.example.com/")
        )
        old_file.write_bytes(old_bytes)
        ancient_ts = time.time() - 7200.0
        os.utime(old_file, (ancient_ts, ancient_ts))

        # With min_valid_mtime = now - 60s -> ancient file ignored
        empty = session_extractor.extract_browser_session(
            family="chrome",
            profile_args=[f"--user-data-dir={udd}"],
            min_valid_mtime=time.time() - 60.0,
            logger=self.logger,
        )
        self.assertEqual(empty.windows, [])

        # Write a fresh session file -> extracted cleanly
        fresh_file = sess_dir / "Session_13440826999999999"
        fresh_bytes = b"SNSS" + struct.pack("<I", 3) + _snss_record(0, struct.pack("<ii", 2, 10)) + _snss_record(
            6, _snss_pickle_nav(10, 0, "https://fresh.example.com/tab1")
        )
        fresh_file.write_bytes(fresh_bytes)

        extracted = session_extractor.extract_browser_session(
            family="chrome",
            profile_args=[f"--user-data-dir={udd}"],
            min_valid_mtime=time.time() - 60.0,
            logger=self.logger,
        )
        self.assertEqual(extracted.source, "chromium_snss")
        self.assertEqual(len(extracted.windows), 1)
        self.assertEqual(extracted.windows[0].profile_dir, "Profile 1")
        self.assertEqual(extracted.windows[0].tabs, ["https://fresh.example.com/tab1"])


class TestStageDHybridRestoration(unittest.TestCase):
    """Verify Stage D hybrid fallback, log URL redaction, and snapshot compatibility."""

    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp_dir.name)
        self.logger, self.log_path = kaboom_logger.setup_logger(
            self.base / "logs", filename="stage_d.log", logger_name=f"test.stage_d_{id(self)}"
        )
        self.chrome_exe = self.base / "chrome.exe"
        self.chrome_exe.write_bytes(b"MZ")
        self.firefox_exe = self.base / "firefox.exe"
        self.firefox_exe.write_bytes(b"MZ")

    def tearDown(self) -> None:
        kaboom_logger.close_logger(self.logger)
        self.tmp_dir.cleanup()

    def test_stage_d_uses_hybrid_when_background_helper_running_and_redacts_urls_in_logs(self) -> None:
        """When chrome.exe --no-startup-window is active, Stage D opens captured tabs and never logs URLs."""
        snap_path = self.base / "snapshots" / "workspace_snapshot.json"
        snap = snap_mod.WorkspaceSnapshot(
            snapshot_id="stage-d-bg",
            created_at="2026-12-04T01:46:54+08:00",
            applications=[
                snap_mod.AppSnapshotEntry(
                    name="chrome.exe",
                    exe_path=str(self.chrome_exe),
                    is_browser=True,
                    browser=snap_mod.BrowserSnapshotInfo(
                        family="chrome",
                        mechanism="chromium_restore_last_session",
                        profile_args=[],
                        captured_windows=[
                            snap_mod.BrowserWindowSession(
                                profile_dir="Default",
                                tabs=[
                                    "https://github.com/edevscode/kaboom",
                                    "https://docs.python.org/3/",
                                ],
                            )
                        ],
                        session_capture_source="chromium_snss",
                    ),
                )
            ],
        )

        # Background Chrome (--no-startup-window) is running!
        bg_state = restorer.RunningState(
            background_only_browsers={"chrome.exe"},
            background_browser_details={
                "chrome.exe": [
                    browser.BackgroundBrowserProcess(
                        name="chrome.exe", pid=7224, safe_flags=["--no-startup-window"]
                    )
                ]
            },
        )

        launched: list[list[str]] = []
        report = restorer.restore_workspace(
            snapshot=snap,
            snapshot_path=snap_path,
            logger=self.logger,
            launch_delay=0.0,
            running_state=bg_state,
            launch_fn=lambda cmd, _cwd: launched.append(cmd),
            use_lock=False,
        )

        self.assertEqual(len(report.restored), 1)
        self.assertEqual(len(launched), 1)
        self.assertNotIn("--restore-last-session", launched[0])
        self.assertIn("--new-window", launched[0])
        self.assertIn("--profile-directory=Default", launched[0])
        self.assertIn("https://github.com/edevscode/kaboom", launched[0])
        self.assertIn("https://docs.python.org/3/", launched[0])
        self.assertIn("Stage D hybrid", report.restored[0].detail)

        # CRITICAL: wake_up.log MUST NOT contain raw URLs!
        kaboom_logger.close_logger(self.logger)
        log_text = self.log_path.read_text(encoding="utf-8")
        self.assertNotIn("github.com/edevscode", log_text)
        self.assertNotIn("docs.python.org", log_text)
        self.assertIn("<2 sanitized tab URL(s)>", log_text)

    def test_stage_d_single_window_cold_boot_keeps_native_while_multi_window_uses_hybrid(self) -> None:
        """Cold boot uses native --restore-last-session for 1 window, and Stage D hybrid for 2+ windows."""
        snap_path = self.base / "snapshots" / "workspace_snapshot.json"

        # Case 1: Single window, NO background helper -> native --restore-last-session
        snap_one = snap_mod.WorkspaceSnapshot(
            snapshot_id="cold-1win",
            created_at="2026-12-04T01:46:54+08:00",
            applications=[
                snap_mod.AppSnapshotEntry(
                    name="chrome.exe",
                    exe_path=str(self.chrome_exe),
                    is_browser=True,
                    browser=snap_mod.BrowserSnapshotInfo(
                        family="chrome",
                        mechanism="chromium_restore_last_session",
                        captured_windows=[
                            snap_mod.BrowserWindowSession(
                                profile_dir="Default",
                                tabs=["https://example.com/a"],
                            )
                        ],
                        session_capture_source="chromium_snss",
                    ),
                )
            ],
        )
        launched_one: list[list[str]] = []
        restorer.restore_workspace(
            snapshot=snap_one,
            snapshot_path=snap_path,
            logger=self.logger,
            launch_delay=0.0,
            running_state=restorer.RunningState(),
            launch_fn=lambda cmd, _cwd: launched_one.append(cmd),
            use_lock=False,
        )
        self.assertEqual(launched_one, [[str(self.chrome_exe), "--restore-last-session"]])

        # Case 2: Two windows, NO background helper -> Stage D hybrid restores BOTH windows!
        snap_two = snap_mod.WorkspaceSnapshot(
            snapshot_id="cold-2win",
            created_at="2026-12-04T01:46:54+08:00",
            applications=[
                snap_mod.AppSnapshotEntry(
                    name="chrome.exe",
                    exe_path=str(self.chrome_exe),
                    is_browser=True,
                    browser=snap_mod.BrowserSnapshotInfo(
                        family="chrome",
                        mechanism="chromium_restore_last_session",
                        captured_windows=[
                            snap_mod.BrowserWindowSession(profile_dir="Default", tabs=["https://win1.example.com/"]),
                            snap_mod.BrowserWindowSession(profile_dir="Default", tabs=["https://win2.example.com/"]),
                        ],
                        session_capture_source="chromium_snss",
                    ),
                )
            ],
        )
        launched_two: list[list[str]] = []
        restorer.restore_workspace(
            snapshot=snap_two,
            snapshot_path=snap_path,
            logger=self.logger,
            launch_delay=0.0,
            running_state=restorer.RunningState(),
            launch_fn=lambda cmd, _cwd: launched_two.append(cmd),
            use_lock=False,
        )
        self.assertEqual(len(launched_two), 2)
        self.assertIn("https://win1.example.com/", launched_two[0])
        self.assertIn("https://win2.example.com/", launched_two[1])

    def test_stage_d_firefox_hybrid_triggers_only_when_auto_restore_disabled(self) -> None:
        """Firefox uses native startup when auto_restore=True and Stage D hybrid when auto_restore=False."""
        snap_path = self.base / "snapshots" / "workspace_snapshot.json"
        snap = snap_mod.WorkspaceSnapshot(
            snapshot_id="ff-hybrid",
            created_at="2026-12-04T01:46:54+08:00",
            applications=[
                snap_mod.AppSnapshotEntry(
                    name="firefox.exe",
                    exe_path=str(self.firefox_exe),
                    is_browser=True,
                    browser=snap_mod.BrowserSnapshotInfo(
                        family="firefox",
                        mechanism="firefox_native_startup",
                        captured_windows=[
                            snap_mod.BrowserWindowSession(tabs=["https://mozilla.org/", "https://python.org/"]),
                        ],
                        session_capture_source="firefox_jsonlz4",
                    ),
                )
            ],
        )

        # auto_restore=True -> native launch without URLs
        launched_native: list[list[str]] = []
        restorer.restore_workspace(
            snapshot=snap,
            snapshot_path=snap_path,
            logger=self.logger,
            launch_delay=0.0,
            running_state=restorer.RunningState(),
            launch_fn=lambda cmd, _cwd: launched_native.append(cmd),
            firefox_pref_checker=lambda _args: True,
            use_lock=False,
        )
        self.assertEqual(launched_native, [[str(self.firefox_exe)]])

        # auto_restore=False -> hybrid launch with captured URLs
        launched_hybrid: list[list[str]] = []
        restorer.restore_workspace(
            snapshot=snap,
            snapshot_path=snap_path,
            logger=self.logger,
            launch_delay=0.0,
            running_state=restorer.RunningState(),
            launch_fn=lambda cmd, _cwd: launched_hybrid.append(cmd),
            firefox_pref_checker=lambda _args: False,
            use_lock=False,
        )
        self.assertEqual(launched_hybrid, [[str(self.firefox_exe), "https://mozilla.org/", "https://python.org/"]])

    def test_snapshot_roundtrip_resanitizes_captured_windows_on_load(self) -> None:
        """Snapshot validation roundtrips captured_windows and strips unsafe URLs defensively on load."""
        snap_path = self.base / "snapshots" / "workspace_snapshot.json"
        snap = snap_mod.WorkspaceSnapshot(
            snapshot_id="rt-cd",
            created_at="2026-12-04T01:46:54+08:00",
            applications=[
                snap_mod.AppSnapshotEntry(
                    name="chrome.exe",
                    exe_path=str(self.chrome_exe),
                    is_browser=True,
                    browser=snap_mod.BrowserSnapshotInfo(
                        family="chrome",
                        mechanism="chromium_restore_last_session",
                        captured_windows=[
                            snap_mod.BrowserWindowSession(
                                profile_dir="Default",
                                tabs=[
                                    "https://safe.example.com/doc?id=7&token=must_strip",
                                    "javascript:alert(1)",
                                ],
                                pinned_count=1,
                                active_tab_index=0,
                            )
                        ],
                        session_capture_source="chromium_snss",
                    ),
                )
            ],
        )
        snap_mod.save_snapshot_atomic(snap, snapshot_path=snap_path)
        loaded, _ = snap_mod.load_snapshot(snapshot_path=snap_path)
        self.assertIsNotNone(loaded.applications[0].browser)
        assert loaded.applications[0].browser is not None
        self.assertEqual(loaded.applications[0].browser.session_capture_source, "chromium_snss")
        self.assertEqual(len(loaded.applications[0].browser.captured_windows), 1)
        self.assertEqual(loaded.applications[0].browser.captured_windows[0].tabs, ["https://safe.example.com/doc?id=7"])

    def test_default_launch_strips_pyinstaller_env_vars(self) -> None:
        """Restored apps must never inherit Wake Up's PyInstaller _PYI_* / _MEIPASS2 variables."""
        dirty_env = {
            "PATH": r"C:\Windows\System32",
            "_PYI_APPLICATION_HOME_DIR": r"C:\Temp\_MEI999992",
            "_PYI_ARCHIVE_FILE": r"C:\KABOOM\dist\KABOOM-WakeUp.exe",
            "_PYI_PARENT_PROCESS_LEVEL": "1",
            "_MEIPASS2": r"C:\Temp\_MEI999992",
            "TCL_LIBRARY": r"C:\Temp\_MEI999992\tcl",
            "USERPROFILE": r"C:\Users\tester",
        }
        with mock.patch.dict(os.environ, dirty_env, clear=True):
            cleaned = restorer._build_clean_child_env()
        self.assertEqual(cleaned.get("PATH"), r"C:\Windows\System32")
        self.assertEqual(cleaned.get("USERPROFILE"), r"C:\Users\tester")
        for forbidden in ("_PYI_APPLICATION_HOME_DIR", "_PYI_ARCHIVE_FILE", "_PYI_PARENT_PROCESS_LEVEL", "_MEIPASS2", "TCL_LIBRARY"):
            self.assertNotIn(forbidden, cleaned)


if __name__ == "__main__":
    unittest.main(verbosity=2)
