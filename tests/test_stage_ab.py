"""Focused Stage A & Stage B unit tests (synthetic fixtures and mocks only).

Does not touch real user applications, browser profiles, or system processes.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
import uuid

import psutil

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from kaboom import app_manager, logger as kaboom_logger, main as rest_well_main, winapi  # noqa: E402
from kaboom.shared import browser, snapshot as snap_mod  # noqa: E402
from kaboom.wakeup import restorer  # noqa: E402


def _make_window(
    hwnd: int = 0x1001,
    pid: int = 5000,
    title: str = "Example Page - Google Chrome",
    class_name: str = "Chrome_WidgetWin_1",
    is_visible: bool = True,
    is_enabled: bool = True,
    owner_hwnd: int = 0,
    is_cloaked: bool = False,
    ex_style: int = 0,
    cloaked_flags: int = 0,
) -> winapi.WindowInfo:
    return winapi.WindowInfo(
        hwnd=hwnd,
        pid=pid,
        title=title,
        class_name=class_name,
        is_visible=is_visible,
        is_enabled=is_enabled,
        owner_hwnd=owner_hwnd,
        is_cloaked=is_cloaked,
        ex_style=ex_style,
        cloaked_flags=cloaked_flags,
    )


class TestStageABrowserLifecycle(unittest.TestCase):
    """Stage A.1–A.3: process-exit detection, DWM cloaking, and background diagnostics."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.logger, self.log_path = kaboom_logger.setup_logger(
            self.base / "logs",
            filename="stage_a.log",
            logger_name="test.stage_a",
        )

    def tearDown(self) -> None:
        kaboom_logger.close_logger(self.logger)
        self.tmp.cleanup()

    def _make_browser_target(self, pid: int = 44444, hwnds: list[int] | None = None) -> app_manager.AppTarget:
        win_hwnds = hwnds or [0x2001, 0x2002]
        windows = [_make_window(hwnd=h, pid=pid) for h in win_hwnds]
        return app_manager.AppTarget(
            pid=pid,
            name="chrome.exe",
            exe_path=r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            windows=windows,
            is_browser=True,
            create_time=1000.0,
        )

    def test_a1_browser_hwnds_disappear_but_pid_remains_alive(self) -> None:
        """Browser windows close cleanly, but original PID stays alive until full timeout."""
        target = self._make_browser_target()
        fake_proc = mock.MagicMock()
        fake_proc.status.return_value = psutil.STATUS_RUNNING
        fake_proc.create_time.return_value = 1000.0

        with (
            mock.patch.object(winapi, "post_close", return_value=True),
            mock.patch.object(winapi, "is_window_alive", return_value=False),
            mock.patch.object(winapi, "is_window_enabled", return_value=True),
            mock.patch.object(psutil, "Process", return_value=fake_proc),
        ):
            t0 = time.monotonic()
            report = app_manager.close_user_applications(
                logger=self.logger,
                dry_run=False,
                browser_grace_timeout=0.35,
                pre_discovered=([target], [], 0),
            )
            elapsed = time.monotonic() - t0

        # Must wait the configured grace timeout instead of prematurely claiming process exit
        self.assertGreaterEqual(elapsed, 0.30)
        # Never force-terminate background browser process
        fake_proc.terminate.assert_not_called()
        fake_proc.kill.assert_not_called()
        # Reported honestly as windows closed with process_exited=False
        self.assertEqual(len(report.closed), 1)
        self.assertEqual(len(report.skipped), 0)
        rec = report.closed[0]
        self.assertFalse(rec.process_exited)
        self.assertEqual(rec.outcome, app_manager.CloseOutcome.WINDOWS_CLOSED_PROCESS_ALIVE.value)
        self.assertIn("background process remained alive", rec.method)
        self.assertEqual(rec.windows_targeted, 2)
        self.assertEqual(rec.windows_remaining, 0)

    def test_a1_browser_process_exits_successfully(self) -> None:
        """Browser windows close and original PID exits cleanly."""
        target = self._make_browser_target()

        with (
            mock.patch.object(winapi, "post_close", return_value=True),
            mock.patch.object(winapi, "is_window_alive", return_value=False),
            mock.patch.object(winapi, "is_window_enabled", return_value=True),
            mock.patch.object(psutil, "Process", side_effect=psutil.NoSuchProcess(target.pid)),
        ):
            report = app_manager.close_user_applications(
                logger=self.logger,
                dry_run=False,
                browser_grace_timeout=1.0,
                pre_discovered=([target], [], 0),
            )

        self.assertEqual(len(report.closed), 1)
        rec = report.closed[0]
        self.assertTrue(rec.process_exited)
        self.assertEqual(rec.outcome, app_manager.CloseOutcome.EXITED.value)
        self.assertEqual(rec.method, "graceful (WM_CLOSE)")

    def test_a1_pid_reuse_detected_as_original_process_exited(self) -> None:
        """If OS recycles the PID with a different create_time, original process exited."""
        target = self._make_browser_target()
        recycled_proc = mock.MagicMock()
        recycled_proc.status.return_value = psutil.STATUS_RUNNING
        recycled_proc.create_time.return_value = 9999.0  # Different create_time

        with (
            mock.patch.object(winapi, "is_window_alive", return_value=False),
            mock.patch.object(psutil, "Process", return_value=recycled_proc),
        ):
            res = app_manager._wait_for_exit(target, timeout=0.5, poll_interval=0.05)

        self.assertEqual(res.outcome, app_manager.CloseOutcome.EXITED)
        self.assertTrue(res.process_exited)

    def test_a1_browser_windows_remain_open_until_timeout_and_never_force_killed(self) -> None:
        """Browser resists WM_CLOSE until timeout; safely skipped without terminate/kill."""
        target = self._make_browser_target()
        fake_proc = mock.MagicMock()
        fake_proc.status.return_value = psutil.STATUS_RUNNING
        fake_proc.create_time.return_value = 1000.0

        with (
            mock.patch.object(winapi, "post_close", return_value=True),
            mock.patch.object(winapi, "is_window_alive", return_value=True),
            mock.patch.object(winapi, "is_window_enabled", return_value=True),
            mock.patch.object(winapi, "enumerate_windows", return_value=[]),
            mock.patch.object(psutil, "Process", return_value=fake_proc),
        ):
            report = app_manager.close_user_applications(
                logger=self.logger,
                dry_run=False,
                browser_grace_timeout=0.25,
                pre_discovered=([target], [], 0),
            )

        fake_proc.terminate.assert_not_called()
        fake_proc.kill.assert_not_called()
        self.assertEqual(len(report.closed), 0)
        self.assertEqual(len(report.skipped), 1)
        self.assertEqual(report.skipped[0].outcome, app_manager.CloseOutcome.WINDOWS_OPEN.value)
        self.assertEqual(report.skipped[0].windows_remaining, 2)
        self.assertTrue(report.skipped[0].unsaved_work)

    def test_a1_process_becomes_inaccessible_handled_safely(self) -> None:
        """AccessDenied during exit polling does not crash and never force-kills browsers."""
        target = self._make_browser_target()

        with (
            mock.patch.object(winapi, "post_close", return_value=True),
            mock.patch.object(winapi, "is_window_alive", return_value=False),
            mock.patch.object(winapi, "is_window_enabled", return_value=True),
            mock.patch.object(psutil, "Process", side_effect=psutil.AccessDenied(target.pid)),
        ):
            report = app_manager.close_user_applications(
                logger=self.logger,
                dry_run=False,
                browser_grace_timeout=0.2,
                pre_discovered=([target], [], 0),
            )

        self.assertEqual(len(report.closed), 1)
        rec = report.closed[0]
        self.assertFalse(rec.process_exited)
        self.assertEqual(rec.outcome, app_manager.CloseOutcome.INACCESSIBLE.value)
        self.assertIn("access denied", rec.method.lower())

    def test_a2_virtual_desktop_shell_cloaked_window_classification(self) -> None:
        """Legitimate desktop/browser windows with exact DWM_CLOAKED_SHELL (0x2) are included."""
        vd_chrome = _make_window(
            title="Docs - Google Chrome",
            class_name="Chrome_WidgetWin_1",
            is_cloaked=True,
            cloaked_flags=winapi.DWM_CLOAKED_SHELL,
        )
        vd_firefox = _make_window(
            title="Mozilla Firefox",
            class_name="MozillaWindowClass",
            is_cloaked=True,
            cloaked_flags=winapi.DWM_CLOAKED_SHELL,
        )
        self.assertTrue(winapi.is_virtual_desktop_cloaked_window(vd_chrome))
        self.assertTrue(winapi.is_user_app_window(vd_chrome))
        self.assertTrue(winapi.is_user_app_window(vd_firefox))

    def test_a2_other_cloaked_windows_remain_filtered(self) -> None:
        """App-cloaked, inherited-cloaked, combined masks, and shell/UWP cloaked hosts stay filtered."""
        cases = [
            # App-cloaked (0x1)
            _make_window(is_cloaked=True, cloaked_flags=winapi.DWM_CLOAKED_APP),
            # Inherited cloak (0x4)
            _make_window(is_cloaked=True, cloaked_flags=winapi.DWM_CLOAKED_INHERITED),
            # Combined APP | SHELL (0x3)
            _make_window(is_cloaked=True, cloaked_flags=winapi.DWM_CLOAKED_APP | winapi.DWM_CLOAKED_SHELL),
            # Combined SHELL | INHERITED (0x6)
            _make_window(is_cloaked=True, cloaked_flags=winapi.DWM_CLOAKED_SHELL | winapi.DWM_CLOAKED_INHERITED),
            # Legacy is_cloaked=True without bitmask
            _make_window(is_cloaked=True, cloaked_flags=0),
            # Suspended UWP ApplicationFrameWindow even when DWM_CLOAKED_SHELL (0x2)
            _make_window(
                title="Settings",
                class_name="ApplicationFrameWindow",
                is_cloaked=True,
                cloaked_flags=winapi.DWM_CLOAKED_SHELL,
            ),
            # Shell CoreWindow with DWM_CLOAKED_SHELL (0x2)
            _make_window(
                title="Search",
                class_name="Windows.UI.Core.CoreWindow",
                is_cloaked=True,
                cloaked_flags=winapi.DWM_CLOAKED_SHELL,
            ),
        ]
        for win in cases:
            self.assertFalse(winapi.is_user_app_window(win), f"Window should remain filtered: {win}")

    def test_a3_background_diagnostics_handle_inaccessible_cmdline_and_redact_secrets(self) -> None:
        """inspect_running_state and diagnostic logging never crash on AccessDenied or leak URLs/tokens."""
        proc_ok = mock.MagicMock()
        proc_ok.pid = 7001
        proc_ok.info = {"pid": 7001, "name": "chrome.exe"}
        proc_ok.exe.return_value = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
        proc_ok.cmdline.return_value = [
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            "--no-startup-window",
            "--type=utility",
            "--utility-sub-type=network.mojom.NetworkService",
            "--profile-directory=Default",
            "--token=supersecret",
            "https://private.example.com/page?auth=xyz",
        ]

        proc_denied = mock.MagicMock()
        proc_denied.pid = 7002
        proc_denied.info = {"pid": 7002, "name": "chrome.exe"}
        proc_denied.exe.side_effect = psutil.AccessDenied(7002)
        proc_denied.cmdline.side_effect = psutil.AccessDenied(7002)

        with (
            mock.patch.object(winapi, "enumerate_windows", return_value=[]),
            mock.patch.object(winapi, "get_session_id", return_value=1),
            mock.patch.object(psutil, "process_iter", return_value=[proc_ok, proc_denied]),
        ):
            state = restorer.inspect_running_state()

        self.assertIn("chrome.exe", state.background_only_browsers)
        details = state.background_browser_details["chrome.exe"]
        self.assertEqual(len(details), 2)
        by_pid = {d.pid: d for d in details}

        self.assertFalse(by_pid[7001].cmdline_inaccessible)
        self.assertIn("--no-startup-window", by_pid[7001].safe_flags)
        self.assertIn("--type=utility", by_pid[7001].safe_flags)
        self.assertIn("--profile-directory=Default", by_pid[7001].safe_flags)
        joined = " ".join(by_pid[7001].safe_flags)
        self.assertNotIn("supersecret", joined)
        self.assertNotIn("private.example.com", joined)
        self.assertNotIn("auth=xyz", joined)

        self.assertTrue(by_pid[7002].cmdline_inaccessible)
        self.assertEqual(by_pid[7002].safe_flags, [])

        # Logging diagnostics succeeds cleanly and includes both PIDs without leaking secrets
        restorer._log_browser_diagnostics(state, self.logger)
        kaboom_logger.close_logger(self.logger)
        log_text = self.log_path.read_text(encoding="utf-8")
        self.assertIn("PID 7001", log_text)
        self.assertIn("PID 7002 [cmdline=inaccessible]", log_text)
        self.assertNotIn("supersecret", log_text)
        self.assertNotIn("private.example.com", log_text)

    def test_a3_distinct_user_data_dir_matching_prevents_false_skip(self) -> None:
        """An open Chrome in UserDataA does not skip restoring a distinct UserDataB instance."""
        udd_a = os.path.normcase(os.path.abspath(str(self.base / "UserDataA")))
        udd_b = os.path.normcase(os.path.abspath(str(self.base / "UserDataB")))

        state = restorer.RunningState(
            visible_window_names={"chrome.exe"},
            visible_window_exes={os.path.normcase(r"C:\Program Files\Google\Chrome\Application\chrome.exe")},
            visible_browser_user_data_dirs={"chrome.exe": {udd_a}},
        )

        entry_a = snap_mod.AppSnapshotEntry(
            name="chrome.exe",
            exe_path=r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            is_browser=True,
            browser=snap_mod.BrowserSnapshotInfo(
                family="chrome",
                mechanism="chromium_restore_last_session",
                profile_args=[f"--user-data-dir={udd_a}"],
                profile_key=f"udd:{udd_a}",
            ),
        )
        entry_b = snap_mod.AppSnapshotEntry(
            name="chrome.exe",
            exe_path=r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            is_browser=True,
            browser=snap_mod.BrowserSnapshotInfo(
                family="chrome",
                mechanism="chromium_restore_last_session",
                profile_args=[f"--user-data-dir={udd_b}"],
                profile_key=f"udd:{udd_b}",
            ),
        )

        running_a, _ = restorer.is_app_already_running(entry_a, state)
        running_b, _ = restorer.is_app_already_running(entry_b, state)
        self.assertTrue(running_a)
        self.assertFalse(running_b)


class TestStageBSnapshotAndWakeUpLock(unittest.TestCase):
    """Stage B.1–B.4: snapshot UUID, backup preservation, closure correlation, and Wake Up locks."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.logger, _ = kaboom_logger.setup_logger(
            self.base / "logs",
            filename="stage_b.log",
            logger_name="test.stage_b",
        )
        self.dummy_exe = self.base / "app.exe"
        self.dummy_exe.write_bytes(b"MZ")

    def tearDown(self) -> None:
        kaboom_logger.close_logger(self.logger)
        self.tmp.cleanup()

    def test_b1_new_snapshot_receives_stable_uuid_across_pre_and_post_close(self) -> None:
        """Rest Well generates a valid UUID4 snapshot_id and keeps it identical across both saves."""
        snap_path = self.base / "snapshots" / "workspace_snapshot.json"
        observed_pre_id: list[str] = []

        target = app_manager.AppTarget(
            pid=3001,
            name="app.exe",
            exe_path=str(self.dummy_exe),
            windows=[_make_window(pid=3001)],
        )

        def fake_close(*_args, **_kwargs) -> app_manager.AppCleanupReport:
            pre_snap, _ = snap_mod.load_snapshot(snap_path)
            # Valid UUID4
            parsed_uuid = uuid.UUID(pre_snap.snapshot_id)
            self.assertEqual(parsed_uuid.version, 4)
            observed_pre_id.append(pre_snap.snapshot_id)
            return app_manager.AppCleanupReport(
                closed=[
                    app_manager.ClosedAppRecord(
                        name="app.exe",
                        pid=3001,
                        titles=["App"],
                        method="graceful (WM_CLOSE)",
                        exe_path=str(self.dummy_exe),
                        process_exited=True,
                    )
                ]
            )

        with (
            mock.patch.object(rest_well_main, "discover_user_applications", return_value=([target], [], 10)),
            mock.patch.object(rest_well_main, "close_user_applications", side_effect=fake_close),
            mock.patch.object(
                rest_well_main,
                "clean_temp_directories",
                return_value=mock.MagicMock(total_bytes_freed=0, total_files_deleted=0, total_dirs_deleted=0, total_skipped=0),
            ),
        ):
            rc = rest_well_main.main(
                [
                    "--no-shutdown",
                    "--countdown",
                    "0",
                    "--snapshot",
                    str(snap_path),
                    "--log-dir",
                    str(self.base / "logs"),
                    "--no-pause",
                ]
            )

        self.assertEqual(rc, 0)
        final_snap, _ = snap_mod.load_snapshot(snap_path)
        self.assertEqual(final_snap.schema_version, 1)
        self.assertEqual(len(observed_pre_id), 1)
        self.assertEqual(final_snap.snapshot_id, observed_pre_id[0])

    def test_b1_existing_v1_snapshot_without_snapshot_id_loads_cleanly(self) -> None:
        """Legacy schema_version=1 snapshots lacking snapshot_id/captured_pids still load."""
        legacy_path = self.base / "legacy_v1.json"
        legacy_payload = {
            "schema_version": 1,
            "created_at": "2026-12-01T18:00:00+08:00",
            "updated_at": "2026-12-01T18:00:05+08:00",
            "source": "KABOOM - Rest Well",
            "hostname": "OLD-PC",
            "username": "user",
            "applications": [
                {
                    "name": "chrome.exe",
                    "exe_path": r"C:\Program Files\Google\Chrome\Application\chrome.exe",
                    "safe_args": [],
                    "working_dir": None,
                    "is_browser": True,
                    "browser": {
                        "family": "chrome",
                        "mechanism": "chromium_restore_last_session",
                        "profile_args": [],
                        "profile_key": "default",
                        "notes": "",
                    },
                    "restorable": True,
                    "unrestorable_reason": None,
                    "window_count": 1,
                    "close_status": "closed",
                    "close_detail": "graceful (WM_CLOSE)",
                }
            ],
            "closed_apps": [{"name": "chrome.exe", "pid": 1234, "exe_path": "", "detail": "graceful", "unsaved_work": False}],
            "skipped_apps": [],
        }
        legacy_path.write_text(json.dumps(legacy_payload), encoding="utf-8")

        loaded, _ = snap_mod.load_snapshot(legacy_path, logger=self.logger)
        self.assertEqual(loaded.schema_version, 1)
        self.assertEqual(loaded.snapshot_id, "")
        self.assertEqual(loaded.applications[0].captured_pids, [])
        self.assertIsNone(loaded.applications[0].process_exited)

    def test_b2_pre_and_post_close_writes_preserve_previous_completed_snapshot(self) -> None:
        """Run 2's post-close write must NOT clobber `.prev.json` (which must keep Run 1)."""
        snap_path = self.base / "snapshots" / "workspace_snapshot.json"
        backup_path = snap_path.with_suffix(".prev.json")

        # Simulate completed Run 1 already on disk
        run1 = snap_mod.WorkspaceSnapshot(
            snapshot_id="run-1-completed-id",
            created_at="2026-12-02T09:00:00+08:00",
            updated_at="2026-12-02T09:00:05+08:00",
            applications=[
                snap_mod.AppSnapshotEntry(name="chrome.exe", exe_path=str(self.dummy_exe), close_status="closed")
            ],
        )
        snap_mod.save_snapshot_atomic(run1, snapshot_path=snap_path, logger=self.logger)

        # Now execute Run 2 through rest_well_main.main (performs pre-close + post-close saves)
        target_run2 = app_manager.AppTarget(
            pid=8888,
            name="app.exe",
            exe_path=str(self.dummy_exe),
            windows=[_make_window(pid=8888)],
        )
        with (
            mock.patch.object(rest_well_main, "discover_user_applications", return_value=([target_run2], [], 5)),
            mock.patch.object(
                rest_well_main,
                "close_user_applications",
                return_value=app_manager.AppCleanupReport(
                    closed=[
                        app_manager.ClosedAppRecord(
                            name="app.exe",
                            pid=8888,
                            titles=["App"],
                            method="graceful (WM_CLOSE)",
                            exe_path=str(self.dummy_exe),
                            process_exited=True,
                        )
                    ]
                ),
            ),
            mock.patch.object(
                rest_well_main,
                "clean_temp_directories",
                return_value=mock.MagicMock(total_bytes_freed=0, total_files_deleted=0, total_dirs_deleted=0, total_skipped=0),
            ),
        ):
            rc = rest_well_main.main(
                [
                    "--no-shutdown",
                    "--countdown",
                    "0",
                    "--snapshot",
                    str(snap_path),
                    "--log-dir",
                    str(self.base / "logs"),
                    "--no-pause",
                ]
            )

        self.assertEqual(rc, 0)
        current, _ = snap_mod.load_snapshot(snap_path)
        backup, _ = snap_mod.load_snapshot(backup_path)
        self.assertNotEqual(current.snapshot_id, "run-1-completed-id")
        self.assertEqual(current.applications[0].close_status, "closed")
        # CRITICAL: .prev.json MUST still hold Run 1, NOT Run 2's pre-close state!
        self.assertEqual(backup.snapshot_id, "run-1-completed-id")

    def test_b2_failed_snapshot_writes_preserve_last_valid_backup(self) -> None:
        """Validation failure, write error, or replace error must never destroy primary or `.prev.json`."""
        snap_path = self.base / "snapshots" / "workspace_snapshot.json"
        backup_path = snap_path.with_suffix(".prev.json")

        v1 = snap_mod.WorkspaceSnapshot(snapshot_id="backup-v1", created_at="2026-12-01T10:00:00+08:00")
        v2 = snap_mod.WorkspaceSnapshot(snapshot_id="current-v2", created_at="2026-12-02T10:00:00+08:00")
        snap_mod.save_snapshot_atomic(v1, snapshot_path=snap_path)
        snap_mod.save_snapshot_atomic(v2, snapshot_path=snap_path)

        # 1. Validation failure (invalid timestamp)
        bad = snap_mod.WorkspaceSnapshot(snapshot_id="bad-v3", created_at="not-a-timestamp")
        with self.assertRaises(snap_mod.SnapshotValidationError):
            snap_mod.save_snapshot_atomic(bad, snapshot_path=snap_path)

        self.assertEqual(snap_mod.load_snapshot(snap_path)[0].snapshot_id, "current-v2")
        self.assertEqual(snap_mod.load_snapshot(backup_path)[0].snapshot_id, "backup-v1")

        # 2. Failure during os.replace(tmp_path, target)
        v3 = snap_mod.WorkspaceSnapshot(snapshot_id="failed-v3", created_at="2026-12-03T10:00:00+08:00")
        with mock.patch.object(os, "replace", side_effect=PermissionError("disk locked")):
            with self.assertRaises(PermissionError):
                snap_mod.save_snapshot_atomic(v3, snapshot_path=snap_path)

        self.assertEqual(snap_mod.load_snapshot(snap_path)[0].snapshot_id, "current-v2")
        self.assertEqual(snap_mod.load_snapshot(backup_path)[0].snapshot_id, "backup-v1")
        # No stray .tmp files left behind
        self.assertFalse(any(p.name.endswith(".tmp") for p in snap_path.parent.iterdir()))

        # 3. Corrupted primary file must NOT overwrite valid `.prev.json` backup on next save
        snap_path.write_text("{corrupt", encoding="utf-8")
        v4 = snap_mod.WorkspaceSnapshot(snapshot_id="fresh-v4", created_at="2026-12-03T12:00:00+08:00")
        snap_mod.save_snapshot_atomic(v4, snapshot_path=snap_path, preserve_backup=True)
        self.assertEqual(snap_mod.load_snapshot(snap_path)[0].snapshot_id, "fresh-v4")
        self.assertEqual(snap_mod.load_snapshot(backup_path)[0].snapshot_id, "backup-v1")

    def test_b3_closure_correlation_disambiguates_same_name_by_pid_and_exe_path(self) -> None:
        """Two distinct apps with identical process name correlate accurately by PID and by exe_path."""
        exe_a = self.base / "dir_a" / "tool.exe"
        exe_b = self.base / "dir_b" / "tool.exe"
        exe_a.parent.mkdir()
        exe_b.parent.mkdir()
        exe_a.write_bytes(b"MZ")
        exe_b.write_bytes(b"MZ")

        # Case 1: PID correlation
        snap_pid = snap_mod.WorkspaceSnapshot(
            snapshot_id="pid-corr",
            created_at="2026-12-03T10:00:00+08:00",
            applications=[
                snap_mod.AppSnapshotEntry(name="tool.exe", exe_path=str(exe_a), captured_pids=[1001]),
                snap_mod.AppSnapshotEntry(name="tool.exe", exe_path=str(exe_b), captured_pids=[1002]),
            ],
        )
        report_pid = app_manager.AppCleanupReport(
            closed=[
                app_manager.ClosedAppRecord(
                    name="tool.exe",
                    pid=1001,
                    titles=["A"],
                    method="graceful (WM_CLOSE)",
                    exe_path=str(exe_a),
                    process_exited=True,
                )
            ],
            skipped=[
                app_manager.SkippedProcessRecord(
                    name="tool.exe",
                    pid=1002,
                    reason="unsaved work",
                    unsaved_work=True,
                    exe_path=str(exe_b),
                )
            ],
        )
        snap_mod.update_snapshot_with_closure_report(snap_pid, report_pid, logger=self.logger)
        self.assertEqual(snap_pid.applications[0].close_status, "closed")
        self.assertTrue(snap_pid.applications[0].process_exited)
        self.assertEqual(snap_pid.applications[1].close_status, "skipped")
        self.assertFalse(snap_pid.applications[1].process_exited)

        # Case 2: No PIDs available, disambiguated by distinct exe_path
        snap_exe = snap_mod.WorkspaceSnapshot(
            snapshot_id="exe-corr",
            created_at="2026-12-03T10:00:00+08:00",
            applications=[
                snap_mod.AppSnapshotEntry(name="tool.exe", exe_path=str(exe_a), captured_pids=[]),
                snap_mod.AppSnapshotEntry(name="tool.exe", exe_path=str(exe_b), captured_pids=[]),
            ],
        )
        report_exe = app_manager.AppCleanupReport(
            closed=[app_manager.ClosedAppRecord(name="tool.exe", pid=0, titles=["A"], method="graceful", exe_path=str(exe_a))],
            skipped=[app_manager.SkippedProcessRecord(name="tool.exe", pid=0, reason="unsaved", exe_path=str(exe_b))],
        )
        snap_mod.update_snapshot_with_closure_report(snap_exe, report_exe, logger=self.logger)
        self.assertEqual(snap_exe.applications[0].close_status, "closed")
        self.assertEqual(snap_exe.applications[1].close_status, "skipped")

    def test_b3_ambiguous_closure_records_not_incorrectly_assigned(self) -> None:
        """Multiple instances sharing the same exe_path/name without PIDs are marked ambiguous, never guessed."""
        snap = snap_mod.WorkspaceSnapshot(
            snapshot_id="ambig-test",
            created_at="2026-12-03T10:00:00+08:00",
            applications=[
                snap_mod.AppSnapshotEntry(name="chrome.exe", exe_path=str(self.dummy_exe), captured_pids=[]),
                snap_mod.AppSnapshotEntry(name="chrome.exe", exe_path=str(self.dummy_exe), captured_pids=[]),
            ],
        )
        report = app_manager.AppCleanupReport(
            closed=[app_manager.ClosedAppRecord(name="chrome.exe", pid=0, titles=["W1"], method="graceful", exe_path=str(self.dummy_exe))],
            skipped=[app_manager.SkippedProcessRecord(name="chrome.exe", pid=0, reason="blocked", exe_path=str(self.dummy_exe))],
        )
        snap_mod.update_snapshot_with_closure_report(snap, report, logger=self.logger)
        self.assertEqual(snap.applications[0].close_status, "ambiguous")
        self.assertEqual(snap.applications[1].close_status, "ambiguous")

    def test_b4_concurrent_and_rapid_repeat_wakeup_prevent_duplicate_launches(self) -> None:
        """Two simultaneous Wake Up runs and an immediate repeat do not launch apps twice."""
        snap_path = self.base / "snapshots" / "workspace_snapshot.json"
        snap_path.parent.mkdir(parents=True, exist_ok=True)

        snap = snap_mod.WorkspaceSnapshot(
            snapshot_id="concurrent-snap-id",
            created_at="2026-12-03T10:00:00+08:00",
            applications=[
                snap_mod.AppSnapshotEntry(name="app.exe", exe_path=str(self.dummy_exe), restorable=True),
            ],
        )

        launched: list[list[str]] = []
        entered_launch = threading.Event()
        release_launch = threading.Event()

        def slow_launcher(cmd: list[str], _cwd: str | None) -> None:
            entered_launch.set()
            release_launch.wait(timeout=2.0)
            launched.append(cmd)

        reports: list[restorer.RestoreReport] = []

        def worker1() -> None:
            rep = restorer.restore_workspace(
                snapshot=snap,
                snapshot_path=snap_path,
                logger=self.logger,
                launch_delay=0.0,
                running_state=restorer.RunningState(),
                launch_fn=slow_launcher,
                repeat_cooldown_seconds=10.0,
            )
            reports.append(rep)

        t1 = threading.Thread(target=worker1)
        t1.start()
        self.assertTrue(entered_launch.wait(timeout=2.0))

        # Second concurrent Wake Up while Worker 1 holds .wake_up.lock -> MUST BE BLOCKED!
        rep2 = restorer.restore_workspace(
            snapshot=snap,
            snapshot_path=snap_path,
            logger=self.logger,
            launch_delay=0.0,
            running_state=restorer.RunningState(),
            launch_fn=lambda cmd, _cwd: launched.append(cmd),
            repeat_cooldown_seconds=10.0,
        )
        self.assertTrue(rep2.blocked_by_lock)
        self.assertEqual(len(rep2.restored), 0)

        # Let Worker 1 finish
        release_launch.set()
        t1.join(timeout=2.0)
        self.assertEqual(len(reports), 1)
        self.assertFalse(reports[0].blocked_by_lock)
        self.assertEqual(len(launched), 1)

        # Lock file released cleanly after Worker 1 finished
        self.assertFalse((snap_path.parent / ".wake_up.lock").exists())

        # Immediate sequential repeat for SAME snapshot_id within cooldown -> blocked!
        rep3 = restorer.restore_workspace(
            snapshot=snap,
            snapshot_path=snap_path,
            logger=self.logger,
            launch_delay=0.0,
            running_state=restorer.RunningState(),
            launch_fn=lambda cmd, _cwd: launched.append(cmd),
            repeat_cooldown_seconds=10.0,
        )
        self.assertTrue(rep3.blocked_by_lock)
        self.assertEqual(len(launched), 1)

    def test_b4_stale_lock_recovery_works_safely_and_preserves_unrelated_files(self) -> None:
        """Dead-PID, expired, and corrupt stale locks recover automatically without touching other files."""
        snap_dir = self.base / "snapshots"
        snap_dir.mkdir(parents=True, exist_ok=True)
        snap_path = snap_dir / "workspace_snapshot.json"
        lock_path = snap_dir / ".wake_up.lock"
        unrelated = snap_dir / "keep_me.txt"
        unrelated.write_text("important", encoding="utf-8")

        snap = snap_mod.WorkspaceSnapshot(
            snapshot_id="stale-recovery-1",
            created_at="2026-12-03T10:00:00+08:00",
            applications=[snap_mod.AppSnapshotEntry(name="app.exe", exe_path=str(self.dummy_exe))],
        )

        # 1. Stale lock from dead PID (99999999)
        lock_path.write_text(
            json.dumps({"pid": 99999999, "create_time": 123.0, "acquired_at": time.time(), "snapshot_id": "old"}),
            encoding="utf-8",
        )
        launched: list[list[str]] = []
        rep = restorer.restore_workspace(
            snapshot=snap,
            snapshot_path=snap_path,
            logger=self.logger,
            launch_delay=0.0,
            running_state=restorer.RunningState(),
            launch_fn=lambda cmd, _cwd: launched.append(cmd),
            repeat_cooldown_seconds=0.0,
        )
        self.assertFalse(rep.blocked_by_lock)
        self.assertEqual(len(launched), 1)
        self.assertFalse(lock_path.exists())
        self.assertEqual(unrelated.read_text(encoding="utf-8"), "important")

        # 2. Stale lock whose acquired_at exceeded stale_timeout even if PID is current process
        lock_path.write_text(
            json.dumps({"pid": os.getpid(), "create_time": None, "acquired_at": time.time() - 120.0, "snapshot_id": "old"}),
            encoding="utf-8",
        )
        snap2 = snap_mod.WorkspaceSnapshot(
            snapshot_id="stale-recovery-2",
            created_at="2026-12-03T10:05:00+08:00",
            applications=[snap_mod.AppSnapshotEntry(name="app.exe", exe_path=str(self.dummy_exe))],
        )
        rep2 = restorer.restore_workspace(
            snapshot=snap2,
            snapshot_path=snap_path,
            logger=self.logger,
            launch_delay=0.0,
            running_state=restorer.RunningState(),
            launch_fn=lambda cmd, _cwd: launched.append(cmd),
            lock_stale_seconds=30.0,
            repeat_cooldown_seconds=0.0,
        )
        self.assertFalse(rep2.blocked_by_lock)
        self.assertEqual(len(launched), 2)

        # 3. Corrupt stale lock older than grace period
        lock_path.write_text("{corrupted lock", encoding="utf-8")
        old_mtime = time.time() - 10.0
        os.utime(lock_path, (old_mtime, old_mtime))
        snap3 = snap_mod.WorkspaceSnapshot(
            snapshot_id="stale-recovery-3",
            created_at="2026-12-03T10:10:00+08:00",
            applications=[snap_mod.AppSnapshotEntry(name="app.exe", exe_path=str(self.dummy_exe))],
        )
        rep3 = restorer.restore_workspace(
            snapshot=snap3,
            snapshot_path=snap_path,
            logger=self.logger,
            launch_delay=0.0,
            running_state=restorer.RunningState(),
            launch_fn=lambda cmd, _cwd: launched.append(cmd),
            repeat_cooldown_seconds=0.0,
        )
        self.assertFalse(rep3.blocked_by_lock)
        self.assertEqual(len(launched), 3)
        self.assertEqual(unrelated.read_text(encoding="utf-8"), "important")

    def test_b4_recent_marker_not_written_when_all_launches_fail(self) -> None:
        """If all launches fail, Wake Up does not mark restoration complete (user can retry immediately)."""
        snap_path = self.base / "snapshots" / "workspace_snapshot.json"
        snap_path.parent.mkdir(parents=True, exist_ok=True)
        snap = snap_mod.WorkspaceSnapshot(
            snapshot_id="retryable-snap",
            created_at="2026-12-03T10:00:00+08:00",
            applications=[snap_mod.AppSnapshotEntry(name="app.exe", exe_path=str(self.dummy_exe))],
        )

        def fail_launch(_cmd: list[str], _cwd: str | None) -> None:
            raise OSError("temporary launch error")

        rep1 = restorer.restore_workspace(
            snapshot=snap,
            snapshot_path=snap_path,
            logger=self.logger,
            launch_delay=0.0,
            running_state=restorer.RunningState(),
            launch_fn=fail_launch,
            repeat_cooldown_seconds=10.0,
        )
        self.assertEqual(len(rep1.failed), 1)
        self.assertFalse((snap_path.parent / ".wake_up.last.json").exists())

        # Immediate retry succeeds cleanly (not blocked by cooldown!)
        launched: list[list[str]] = []
        rep2 = restorer.restore_workspace(
            snapshot=snap,
            snapshot_path=snap_path,
            logger=self.logger,
            launch_delay=0.0,
            running_state=restorer.RunningState(),
            launch_fn=lambda cmd, _cwd: launched.append(cmd),
            repeat_cooldown_seconds=10.0,
        )
        self.assertFalse(rep2.blocked_by_lock)
        self.assertEqual(len(launched), 1)


class TestStageABReviewHardening(unittest.TestCase):
    """Regression tests for Stage A/B final source review findings."""

    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp_dir.name)
        self.logger, self.log_path = kaboom_logger.setup_logger(
            self.base / "logs",
            filename="review_hardening.log",
            logger_name=f"test.review_{id(self)}",
        )
        self.dummy_exe = self.base / "app.exe"
        self.dummy_exe.write_bytes(b"MZ")

    def tearDown(self) -> None:
        kaboom_logger.close_logger(self.logger)
        self.tmp_dir.cleanup()

    def test_r1_simultaneous_stale_lock_recovery_prevents_double_acquire(self) -> None:
        """Two concurrent Wake Up threads recovering the same stale lock cannot both run."""
        snap_dir = self.base / "snapshots"
        snap_dir.mkdir(parents=True, exist_ok=True)
        snap_path = snap_dir / "workspace_snapshot.json"
        lock_path = snap_dir / ".wake_up.lock"
        lock_path.write_text(
            json.dumps({"pid": 99999999, "create_time": 100.0, "acquired_at": time.time() - 500.0, "snapshot_id": "old"}),
            encoding="utf-8",
        )

        snap = snap_mod.WorkspaceSnapshot(
            snapshot_id="stale-race-snap",
            created_at="2026-12-03T10:00:00+08:00",
            applications=[snap_mod.AppSnapshotEntry(name="app.exe", exe_path=str(self.dummy_exe))],
        )

        barrier = threading.Barrier(2)
        entered_launch = threading.Event()
        release_launch = threading.Event()
        launched: list[list[str]] = []
        reports: list[restorer.RestoreReport] = []
        reports_lock = threading.Lock()

        def guarded_launcher(cmd: list[str], _cwd: str | None) -> None:
            entered_launch.set()
            release_launch.wait(timeout=2.0)
            launched.append(cmd)

        def worker() -> None:
            barrier.wait(timeout=2.0)
            rep = restorer.restore_workspace(
                snapshot=snap,
                snapshot_path=snap_path,
                logger=self.logger,
                launch_delay=0.0,
                running_state=restorer.RunningState(),
                launch_fn=guarded_launcher,
                repeat_cooldown_seconds=10.0,
            )
            with reports_lock:
                reports.append(rep)

        t1 = threading.Thread(target=worker)
        t2 = threading.Thread(target=worker)
        t1.start()
        t2.start()

        self.assertTrue(entered_launch.wait(timeout=2.0))
        # Give the losing thread time to hit the mutex while the winner is still launching
        time.sleep(0.15)
        self.assertTrue(lock_path.exists())
        release_launch.set()

        t1.join(timeout=3.0)
        t2.join(timeout=3.0)

        self.assertEqual(len(reports), 2)
        blocked = [r for r in reports if r.blocked_by_lock]
        succeeded = [r for r in reports if not r.blocked_by_lock]
        self.assertEqual(len(succeeded), 1)
        self.assertEqual(len(blocked), 1)
        self.assertEqual(len(launched), 1)
        self.assertFalse(lock_path.exists())

    def test_r2_active_verified_lock_exceeding_timeout_is_not_stolen(self) -> None:
        """A lock whose PID + create_time are verified alive is never treated as stale after 60s."""
        snap_dir = self.base / "snapshots"
        snap_dir.mkdir(parents=True, exist_ok=True)
        snap_path = snap_dir / "workspace_snapshot.json"
        lock_path = snap_dir / ".wake_up.lock"

        my_pid = os.getpid()
        my_ct = psutil.Process(my_pid).create_time()
        lock_path.write_text(
            json.dumps(
                {
                    "pid": my_pid,
                    "create_time": my_ct,
                    "lock_token": "live-active-token",
                    "acquired_at": time.time() - 300.0,
                    "snapshot_id": "long-running",
                }
            ),
            encoding="utf-8",
        )

        snap = snap_mod.WorkspaceSnapshot(
            snapshot_id="long-running",
            created_at="2026-12-03T10:00:00+08:00",
            applications=[snap_mod.AppSnapshotEntry(name="app.exe", exe_path=str(self.dummy_exe))],
        )

        launched: list[list[str]] = []
        rep = restorer.restore_workspace(
            snapshot=snap,
            snapshot_path=snap_path,
            logger=self.logger,
            launch_delay=0.0,
            running_state=restorer.RunningState(),
            launch_fn=lambda cmd, _cwd: launched.append(cmd),
            lock_stale_seconds=5.0,
            repeat_cooldown_seconds=0.0,
        )
        self.assertTrue(rep.blocked_by_lock)
        self.assertEqual(len(launched), 0)
        self.assertTrue(lock_path.exists())

    def test_r3_release_lock_never_unlinks_foreign_or_unreadable_lock(self) -> None:
        """_release_wakeup_lock refuses to unlink corrupt/initializing or mismatched-token locks."""
        snap_dir = self.base / "snapshots"
        snap_dir.mkdir(parents=True, exist_ok=True)
        lock_path = snap_dir / ".wake_up.lock"

        # Case 1: 0-byte / mid-write lock file (JSONDecodeError)
        lock_path.write_bytes(b"")
        handle_a = restorer.WakeUpLockHandle(lock_path=lock_path, token="token-A", mutex_handle=None)
        restorer._release_wakeup_lock(handle_a, self.logger)
        self.assertTrue(lock_path.exists())

        # Case 2: Same PID but different lock_token
        lock_path.write_text(
            json.dumps({"pid": os.getpid(), "lock_token": "token-B", "acquired_at": time.time()}),
            encoding="utf-8",
        )
        restorer._release_wakeup_lock(handle_a, self.logger)
        self.assertTrue(lock_path.exists())

        # Case 3: Exact token + PID match removes it cleanly
        handle_b = restorer.WakeUpLockHandle(lock_path=lock_path, token="token-B", mutex_handle=None)
        restorer._release_wakeup_lock(handle_b, self.logger)
        self.assertFalse(lock_path.exists())

    def test_r4_partial_lock_write_failure_cleans_up_empty_lock_file(self) -> None:
        """If os.write fails after O_CREAT|O_EXCL, no empty .wake_up.lock leaks on disk."""
        snap_dir = self.base / "snapshots"
        snap_dir.mkdir(parents=True, exist_ok=True)
        snap_path = snap_dir / "workspace_snapshot.json"
        lock_path = snap_dir / ".wake_up.lock"

        with mock.patch("kaboom.wakeup.restorer.os.write", side_effect=OSError("disk full")):
            handle, reason = restorer._acquire_wakeup_lock(snap_path, "snap-id", self.logger)
        try:
            self.assertIsNone(reason)
            self.assertFalse(lock_path.exists())
            # Named mutex still protects the run even though lock file could not be written
            self.assertIsNotNone(handle)
            assert handle is not None
            self.assertIsNotNone(handle.mutex_handle)
        finally:
            restorer._release_wakeup_lock(handle, self.logger)

    def test_r5_cooldown_survives_backward_wall_clock_ntp_jump(self) -> None:
        """Monotonic uptime_ms keeps rapid-repeat cooldown accurate across backward NTP jumps and reboots."""
        snap_dir = self.base / "snapshots"
        snap_dir.mkdir(parents=True, exist_ok=True)
        snap_path = snap_dir / "workspace_snapshot.json"

        with mock.patch("kaboom.wakeup.restorer.winapi.get_tick_count64", return_value=500_000):
            restorer._write_recent_restore_marker(snap_path, "ntp-snap", 2, self.logger)

        # Simulate backward wall-clock jump of -120s, while monotonic uptime only moved +2s
        with (
            mock.patch("kaboom.wakeup.restorer.winapi.get_tick_count64", return_value=502_000),
            mock.patch("kaboom.wakeup.restorer.time.time", return_value=time.time() - 120.0),
        ):
            reason = restorer._check_recent_restore_cooldown(snap_path, "ntp-snap", cooldown_seconds=10.0)
        self.assertIsNotNone(reason)

        # Simulate system reboot (uptime_ms reset below recorded uptime) -> cooldown cleared
        with mock.patch("kaboom.wakeup.restorer.winapi.get_tick_count64", return_value=15_000):
            reason_after_reboot = restorer._check_recent_restore_cooldown(snap_path, "ntp-snap", cooldown_seconds=10.0)
        self.assertIsNone(reason_after_reboot)

    def test_r6_backup_replace_failure_logs_warning_and_cleans_temp(self) -> None:
        """If backup rotation fails after primary commit, warning is logged, backup_rotated=False, no temp leak."""
        snap_path = self.base / "snapshots" / "workspace_snapshot.json"
        snap1 = snap_mod.WorkspaceSnapshot(
            snapshot_id="run-1-id",
            created_at="2026-12-03T10:00:00+08:00",
            applications=[snap_mod.AppSnapshotEntry(name="app.exe", exe_path=str(self.dummy_exe))],
        )
        snap_mod.save_snapshot_atomic(snap1, snapshot_path=snap_path, logger=self.logger, preserve_backup=True)

        snap2 = snap_mod.WorkspaceSnapshot(
            snapshot_id="run-2-id",
            created_at="2026-12-03T10:05:00+08:00",
            applications=[snap_mod.AppSnapshotEntry(name="app.exe", exe_path=str(self.dummy_exe))],
        )

        real_replace = os.replace

        def fail_backup_replace(src: Path | str, dst: Path | str) -> None:
            if str(dst).endswith(".prev.json"):
                raise PermissionError("simulated AV lock on .prev.json")
            real_replace(src, dst)

        with (
            mock.patch("kaboom.shared.snapshot.os.replace", side_effect=fail_backup_replace),
            mock.patch("kaboom.shared.snapshot.time.sleep", return_value=None),
        ):
            snap_mod.save_snapshot_atomic(snap2, snapshot_path=snap_path, logger=self.logger, preserve_backup=True)

        loaded, _ = snap_mod.load_snapshot(snapshot_path=snap_path)
        self.assertEqual(loaded.snapshot_id, "run-2-id")
        self.assertEqual(list(snap_path.parent.glob("*.tmp")), [])

        kaboom_logger.close_logger(self.logger)
        log_text = self.log_path.read_text(encoding="utf-8")
        self.assertIn("failed to rotate backup", log_text)
        self.assertIn("backup_rotated=False", log_text)

    def test_r7_post_close_preserves_run1_backup_when_pre_close_save_failed(self) -> None:
        """If pre-close snapshot save fails, post-close update still rotates Run 1 into .prev.json."""
        snap_path = self.base / "snapshots" / "workspace_snapshot.json"
        backup_path = snap_path.with_suffix(".prev.json")
        run1 = snap_mod.WorkspaceSnapshot(
            snapshot_id="run-1-original",
            created_at="2026-12-03T09:00:00+08:00",
            applications=[snap_mod.AppSnapshotEntry(name="app.exe", exe_path=str(self.dummy_exe))],
        )
        snap_mod.save_snapshot_atomic(run1, snapshot_path=snap_path, preserve_backup=True)

        target = app_manager.AppTarget(
            pid=4242,
            name="app.exe",
            exe_path=str(self.dummy_exe),
            windows=[_make_window(hwnd=0x4242, pid=4242, title="App")],
            cmdline=[str(self.dummy_exe)],
        )
        fake_report = app_manager.AppCleanupReport(
            closed=[
                app_manager.ClosedAppRecord(
                    name="app.exe",
                    pid=4242,
                    titles=["App"],
                    method="graceful (WM_CLOSE)",
                    exe_path=str(self.dummy_exe),
                    process_exited=True,
                )
            ]
        )

        real_save = snap_mod.save_snapshot_atomic
        call_count = {"n": 0}

        def fail_first_save(*args, **kwargs):
            call_count["n"] += 1
            if call_count["n"] == 1:
                raise OSError("transient pre-close lock")
            return real_save(*args, **kwargs)

        with (
            mock.patch.object(rest_well_main, "discover_user_applications", return_value=([target], [], 0)),
            mock.patch.object(rest_well_main, "close_user_applications", return_value=fake_report),
            mock.patch.object(rest_well_main, "save_snapshot_atomic", side_effect=fail_first_save),
            mock.patch.object(
                rest_well_main,
                "clean_temp_directories",
                return_value=mock.MagicMock(total_files_deleted=0, total_dirs_deleted=0, total_bytes_freed=0, total_skipped=0),
            ),
        ):
            rc = rest_well_main.main(
                [
                    "--no-shutdown",
                    "--no-pause",
                    "--countdown",
                    "0",
                    "--snapshot",
                    str(snap_path),
                    "--log-dir",
                    str(self.base / "logs"),
                ]
            )

        self.assertEqual(rc, 0)
        self.assertEqual(call_count["n"], 2)
        self.assertTrue(backup_path.is_file())
        loaded_prev, _ = snap_mod.load_snapshot(snapshot_path=backup_path)
        self.assertEqual(loaded_prev.snapshot_id, "run-1-original")

    def test_r8_stage2_terminate_refuses_to_kill_recycled_pid(self) -> None:
        """Stage 2 termination re-verifies create_time and never terminates a recycled PID."""
        win = _make_window(hwnd=0x8888, pid=8888, title="Calculator", class_name="CalcFrame")
        target = app_manager.AppTarget(
            pid=8888,
            name="calc_dummy.exe",
            exe_path=str(self.dummy_exe),
            windows=[win],
            is_browser=False,
            is_unsaved_sensitive=False,
            create_time=1000.0,
        )

        recycled_proc = mock.MagicMock()
        recycled_proc.create_time.return_value = 2500.0  # Different process now owns PID 8888!

        wait_open = app_manager.WaitExitResult(
            outcome=app_manager.CloseOutcome.WINDOWS_OPEN,
            process_exited=False,
            windows_closed=False,
            remaining_hwnds=[0x8888],
            detail="timed out",
        )

        with (
            mock.patch("kaboom.app_manager.winapi.is_window_enabled", return_value=True),
            mock.patch("kaboom.app_manager.winapi.post_close", return_value=True),
            mock.patch("kaboom.app_manager._wait_for_exit", return_value=wait_open),
            mock.patch("kaboom.app_manager.detect_unsaved_dialog", return_value=None),
            mock.patch("kaboom.app_manager.psutil.Process", return_value=recycled_proc),
        ):
            report = app_manager.close_user_applications(
                logger=self.logger,
                grace_timeout=0.05,
                pre_discovered=([target], [], 0),
            )

        recycled_proc.terminate.assert_not_called()
        recycled_proc.kill.assert_not_called()
        self.assertEqual(len(report.closed), 1)
        self.assertEqual(report.closed[0].method, "graceful (exited during cleanup)")

    def test_r9_browser_inaccessible_progress_message_is_accurate(self) -> None:
        """When browser PID is inaccessible after windows close, progress_cb reports unverified (not alive)."""
        win = _make_window(hwnd=0x9001, pid=9001, title="Docs - Edge")
        target = app_manager.AppTarget(
            pid=9001,
            name="msedge.exe",
            exe_path=str(self.dummy_exe),
            windows=[win],
            is_browser=True,
            create_time=1000.0,
        )
        wait_inacc = app_manager.WaitExitResult(
            outcome=app_manager.CloseOutcome.INACCESSIBLE,
            process_exited=False,
            windows_closed=True,
            remaining_hwnds=[],
            detail="PID 9001 inaccessible",
        )
        messages: list[str] = []

        with (
            mock.patch("kaboom.app_manager.winapi.is_window_enabled", return_value=True),
            mock.patch("kaboom.app_manager.winapi.post_close", return_value=True),
            mock.patch("kaboom.app_manager._wait_for_exit", return_value=wait_inacc),
        ):
            report = app_manager.close_user_applications(
                logger=self.logger,
                progress_cb=messages.append,
                pre_discovered=([target], [], 0),
            )

        self.assertEqual(len(report.closed), 1)
        self.assertEqual(report.closed[0].outcome, "inaccessible")
        warn_lines = [m for m in messages if "[WARN]" in m]
        self.assertEqual(len(warn_lines), 1)
        self.assertIn("access denied", warn_lines[0].lower())
        self.assertNotIn("background process remained alive", warn_lines[0].lower())

    def test_r10_closure_correlation_pass2_remaining_count_and_pass3_guard(self) -> None:
        """Pass 2 counts only remaining unmatched entries; Pass 3 never cross-attributes onto known-exe apps."""
        exe_a = self.base / "dir_a" / "tool.exe"
        exe_a.parent.mkdir()
        exe_a.write_bytes(b"MZ")

        # (a) Entry 1 matched in Pass 1 by PID; Entry 2 is the sole remaining unmatched entry for exe_a -> matches!
        snap_rem = snap_mod.WorkspaceSnapshot(
            snapshot_id="rem-count",
            created_at="2026-12-03T10:00:00+08:00",
            applications=[
                snap_mod.AppSnapshotEntry(name="tool.exe", exe_path=str(exe_a), captured_pids=[1001]),
                snap_mod.AppSnapshotEntry(name="tool.exe", exe_path=str(exe_a), captured_pids=[]),
            ],
        )
        rep_rem = app_manager.AppCleanupReport(
            closed=[app_manager.ClosedAppRecord(name="tool.exe", pid=1001, titles=["A"], method="graceful", exe_path=str(exe_a))],
            skipped=[app_manager.SkippedProcessRecord(name="tool.exe", pid=0, reason="blocked", exe_path=str(exe_a))],
        )
        snap_mod.update_snapshot_with_closure_report(snap_rem, rep_rem, logger=self.logger)
        self.assertEqual(snap_rem.applications[0].close_status, "closed")
        self.assertEqual(snap_rem.applications[1].close_status, "skipped")

        # (b) Entry has known captured_pids & exe_path -> Pass 3 must NOT match an unrelated pid=0, exe_path="" outcome
        snap_guard = snap_mod.WorkspaceSnapshot(
            snapshot_id="pass3-guard",
            created_at="2026-12-03T10:00:00+08:00",
            applications=[
                snap_mod.AppSnapshotEntry(name="tool.exe", exe_path=str(exe_a), captured_pids=[1001]),
            ],
        )
        rep_guard = app_manager.AppCleanupReport(
            skipped=[app_manager.SkippedProcessRecord(name="tool.exe", pid=0, reason="other copy", exe_path="")],
        )
        snap_mod.update_snapshot_with_closure_report(snap_guard, rep_guard, logger=self.logger)
        self.assertEqual(snap_guard.applications[0].close_status, "captured")

        # (c) Single entry without captured_pids facing two distinct non-zero outcome PIDs -> marked ambiguous
        snap_multi = snap_mod.WorkspaceSnapshot(
            snapshot_id="multi-pid-ambig",
            created_at="2026-12-03T10:00:00+08:00",
            applications=[
                snap_mod.AppSnapshotEntry(name="tool.exe", exe_path=str(exe_a), captured_pids=[]),
            ],
        )
        rep_multi = app_manager.AppCleanupReport(
            closed=[app_manager.ClosedAppRecord(name="tool.exe", pid=2001, titles=["A"], method="graceful", exe_path=str(exe_a))],
            skipped=[app_manager.SkippedProcessRecord(name="tool.exe", pid=2002, reason="unsaved", exe_path=str(exe_a))],
        )
        snap_mod.update_snapshot_with_closure_report(snap_multi, rep_multi, logger=self.logger)
        self.assertEqual(snap_multi.applications[0].close_status, "ambiguous")

    def test_r11_inaccessible_visible_browser_prevents_duplicate_custom_udd_launch(self) -> None:
        """An already-open browser with AccessDenied on cmdline still blocks duplicate custom-UDD launch."""
        chrome_exe = self.base / "chrome.exe"
        chrome_exe.write_bytes(b"MZ")
        win = _make_window(hwnd=0x7777, pid=7777, title="Work - Google Chrome")

        proc_vis = mock.MagicMock()
        proc_vis.pid = 7777
        proc_vis.info = {"pid": 7777, "name": "chrome.exe"}
        proc_vis.exe.return_value = str(chrome_exe)
        proc_vis.cmdline.side_effect = psutil.AccessDenied(pid=7777)

        with (
            mock.patch("kaboom.wakeup.restorer.winapi.get_session_id", return_value=1),
            mock.patch("kaboom.wakeup.restorer.winapi.enumerate_windows", return_value=[win]),
            mock.patch("kaboom.wakeup.restorer.psutil.process_iter", return_value=[proc_vis]),
        ):
            state = restorer.inspect_running_state()

        self.assertIn("chrome.exe", state.inaccessible_visible_browsers)
        self.assertNotIn("chrome.exe", state.visible_browser_user_data_dirs)

        custom_entry = snap_mod.AppSnapshotEntry(
            name="chrome.exe",
            exe_path=str(chrome_exe),
            is_browser=True,
            browser=snap_mod.BrowserSnapshotInfo(
                family="chrome",
                mechanism="chromium_restore_last_session",
                profile_key="udd:c:\\profiles\\work",
                profile_args=[f"--user-data-dir={self.base / 'work_udd'}"],
            ),
        )
        running, reason = restorer.is_app_already_running(custom_entry, state)
        self.assertTrue(running)
        self.assertIn("inaccessible", (reason or "").lower())

    def test_r12_diagnostic_flags_redact_custom_profile_directory_names(self) -> None:
        """Standard Chromium profile directories are kept; custom names are redacted to <custom>."""
        cmd = [
            "chrome.exe",
            "--profile-directory=Default",
            "--profile-directory",
            "Profile 2",
            "--profile-directory=JaneDoePrivateCorp",
        ]
        safe = browser.extract_safe_diagnostic_flags(cmd)
        self.assertIn("--profile-directory=Default", safe)
        self.assertIn("--profile-directory=Profile 2", safe)
        self.assertIn("--profile-directory=<custom>", safe)
        self.assertNotIn("JaneDoePrivateCorp", " ".join(safe))


if __name__ == "__main__":
    unittest.main(verbosity=2)
