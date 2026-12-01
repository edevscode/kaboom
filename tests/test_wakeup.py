"""Comprehensive tests for Workspace Snapshots, Browser Restoration, and KABOOM Wake Up."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from kaboom import app_manager, logger as kaboom_logger, main as rest_well_main  # noqa: E402
from kaboom.shared import browser, snapshot as snap_mod  # noqa: E402
from kaboom.wakeup import main as wakeup_main, restorer  # noqa: E402


class TestSnapshotAndSanitization(unittest.TestCase):
    """Test snapshot creation, strict argument sanitization, validation, and atomic writes."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.logger, _ = kaboom_logger.setup_logger(self.base / "logs", filename="test_snap.log", logger_name="test.snap")

    def tearDown(self) -> None:
        kaboom_logger.close_logger(self.logger)
        self.tmp.cleanup()

    def test_sanitize_launch_args_strips_secrets_and_keeps_safe_non_temp_paths(self) -> None:
        # Real non-temp file inside project workspace (safe)
        safe_doc = str((ROOT / "README.md").resolve())
        # Temp file inside %TEMP% (must be excluded because Temp Cleaner deletes %TEMP%)
        temp_file = self.base / "ephemeral.txt"
        temp_file.write_text("temp", encoding="utf-8")
        # Sensitive filename outside temp (even if named .env, must be excluded)
        fake_env = str((ROOT / ".env").resolve())

        # Dynamically construct dummy secret-shaped tokens so static secret scanners do not false-positive
        dummy_gh_token = "ghp_" + "0" * 26
        dummy_api_key = "sk-" + "a" * 24
        dummy_jwt = "eyJhbGciOiJIUzI1NiJ9." + "eyJzdWIiOiJ0ZXN0In0." + "dummySig1234567890"
        dummy_cred_url = "https://" + "alice" + ":" + "dummy_pass" + "@internal.example.com/app"

        cmdline = [
            r"C:\Program Files\Microsoft VS Code\Code.exe",
            "--new-window",
            safe_doc,
            str(temp_file),
            fake_env,
            "--token",
            dummy_gh_token,
            "--password=DummyTestValue123",
            f"--api-key={dummy_api_key}",
            dummy_cred_url,
            "--unknown-internal-flag=42",
            dummy_jwt,
        ]

        safe = snap_mod.sanitize_launch_args("code.exe", cmdline, working_dir=str(ROOT))
        self.assertEqual(safe, ["--new-window", safe_doc])

        # Verify zero secret tokens leaked
        joined = " ".join(safe)
        for secret in ("ghp_", "DummyTestValue123", "sk-", "dummy_pass", "eyJhbG", "ephemeral.txt", ".env"):
            self.assertNotIn(secret, joined)

    def test_snapshot_atomic_write_backup_and_roundtrip(self) -> None:
        snap_path = self.base / "snapshots" / "workspace_snapshot.json"
        fake_exe = self.base / "myapp.exe"
        fake_exe.write_bytes(b"MZ")

        snap = snap_mod.WorkspaceSnapshot(
            schema_version=snap_mod.SNAPSHOT_SCHEMA_VERSION,
            created_at="2026-12-01T18:00:00+08:00",
            updated_at="2026-12-01T18:00:05+08:00",
            hostname="TEST-PC",
            username="tester",
            applications=[
                snap_mod.AppSnapshotEntry(
                    name="myapp.exe",
                    exe_path=str(fake_exe),
                    safe_args=[],
                    working_dir=str(ROOT),
                    is_browser=False,
                    restorable=True,
                    close_status="closed",
                    close_detail="graceful (WM_CLOSE)",
                )
            ],
            closed_apps=[snap_mod.ClosureOutcomeEntry(name="myapp.exe", pid=1111, detail="graceful (WM_CLOSE)")],
            skipped_apps=[
                snap_mod.ClosureOutcomeEntry(
                    name="notepad.exe",
                    pid=2222,
                    detail="unsaved work detected",
                    unsaved_work=True,
                )
            ],
        )

        # First write creates file atomically with no lingering .tmp file
        saved = snap_mod.save_snapshot_atomic(snap, snapshot_path=snap_path, logger=self.logger)
        self.assertEqual(saved, snap_path)
        self.assertTrue(snap_path.is_file())
        self.assertFalse(any(p.name.endswith(".tmp") for p in snap_path.parent.iterdir()))

        # Second write rotates previous snapshot to .prev.json
        snap.updated_at = "2026-12-01T18:01:00+08:00"
        snap_mod.save_snapshot_atomic(snap, snapshot_path=snap_path, logger=self.logger)
        self.assertTrue(snap_path.with_suffix(".prev.json").is_file())

        # Reload and validate
        loaded, loaded_path = snap_mod.load_snapshot(snapshot_path=snap_path, logger=self.logger)
        self.assertEqual(loaded_path, snap_path)
        self.assertEqual(loaded.schema_version, 1)
        self.assertEqual(len(loaded.applications), 1)
        self.assertEqual(loaded.applications[0].close_status, "closed")
        self.assertEqual(len(loaded.closed_apps), 1)
        self.assertEqual(len(loaded.skipped_apps), 1)
        self.assertTrue(loaded.skipped_apps[0].unsaved_work)

    def test_missing_and_corrupted_snapshots_handled_safely(self) -> None:
        # 1. Missing file
        missing = self.base / "does_not_exist.json"
        with self.assertRaises(FileNotFoundError):
            snap_mod.load_snapshot(missing)

        # 2. Empty file
        empty = self.base / "empty.json"
        empty.write_text("", encoding="utf-8")
        with self.assertRaises(snap_mod.SnapshotValidationError):
            snap_mod.load_snapshot(empty)

        # 3. Corrupted JSON
        corrupt = self.base / "corrupt.json"
        corrupt.write_text("{not valid json!!!", encoding="utf-8")
        with self.assertRaises(snap_mod.SnapshotValidationError):
            snap_mod.load_snapshot(corrupt)

        # 4. Wrong schema version
        bad_ver = self.base / "bad_ver.json"
        bad_ver.write_text(json.dumps({"schema_version": 999, "created_at": "2026-12-01T18:00:00", "applications": []}), encoding="utf-8")
        with self.assertRaises(snap_mod.SnapshotValidationError):
            snap_mod.load_snapshot(bad_ver)

        # 5. Malformed timestamp
        bad_ts = self.base / "bad_ts.json"
        bad_ts.write_text(json.dumps({"schema_version": 1, "created_at": "not-a-date", "applications": []}), encoding="utf-8")
        with self.assertRaises(snap_mod.SnapshotValidationError):
            snap_mod.load_snapshot(bad_ts)

        # 6. CLI returns cleanly with exit code 1 (no traceback) on corrupted snapshot
        rc_missing = wakeup_main.main(["--snapshot", str(missing), "--log-dir", str(self.base / "logs"), "--no-pause"])
        rc_corrupt = wakeup_main.main(["--snapshot", str(corrupt), "--log-dir", str(self.base / "logs"), "--no-pause"])
        self.assertEqual(rc_missing, 1)
        self.assertEqual(rc_corrupt, 1)

    def test_rest_well_closure_report_updates_snapshot(self) -> None:
        fake_exe = ROOT / "README.md"  # Exists outside temp; used only to simulate path
        dummy_target = app_manager.AppTarget(
            pid=101,
            name="editor.exe",
            exe_path=str(fake_exe),
            windows=[],
            cmdline=[str(fake_exe)],
            working_dir=str(ROOT),
        )
        snap = snap_mod.build_snapshot_from_targets([dummy_target])
        self.assertEqual(len(snap.applications), 1)
        self.assertEqual(snap.applications[0].close_status, "captured")

        report = app_manager.AppCleanupReport(
            closed=[app_manager.ClosedAppRecord(name="editor.exe", pid=101, titles=["Doc"], method="graceful (WM_CLOSE)")],
            skipped=[app_manager.SkippedProcessRecord(name="notepad.exe", pid=202, reason="unsaved work", unsaved_work=True)],
        )
        snap_mod.update_snapshot_with_closure_report(snap, report)
        self.assertEqual(snap.applications[0].close_status, "closed")
        self.assertEqual(len(snap.closed_apps), 1)
        self.assertEqual(len(snap.skipped_apps), 1)


class TestBrowserRestorationLogic(unittest.TestCase):
    """Verify native Chrome, Edge, and Firefox restoration without URL spam or profile edits."""

    def test_chrome_and_edge_extract_profile_only_and_never_append_urls(self) -> None:
        chrome_cmd = [
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            "--profile-directory=Profile 1",
            "--flag-switches-begin",
            "--type=renderer",
            "https://mail.google.com/?token=secret123",
            "https://docs.google.com/document/d/123",
        ]
        plan = browser.build_browser_restore_plan("chrome.exe", chrome_cmd)
        self.assertIsNotNone(plan)
        assert plan is not None
        self.assertEqual(plan.family, "chrome")
        self.assertEqual(plan.mechanism, "chromium_restore_last_session")
        self.assertEqual(plan.profile_args, ["--profile-directory=Profile 1"])

        launch_cmd = browser.build_browser_launch_command(
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            plan.family,
            plan.profile_args,
        )
        self.assertEqual(
            launch_cmd,
            [
                r"C:\Program Files\Google\Chrome\Application\chrome.exe",
                "--profile-directory=Profile 1",
                "--restore-last-session",
            ],
        )
        self.assertFalse(any("http" in a for a in launch_cmd))

        # Edge with default profile
        edge_plan = browser.build_browser_restore_plan("msedge.exe", [r"C:\Edge\msedge.exe", "https://example.com"])
        assert edge_plan is not None
        edge_cmd = browser.build_browser_launch_command(r"C:\Edge\msedge.exe", edge_plan.family, edge_plan.profile_args)
        self.assertEqual(edge_cmd, [r"C:\Edge\msedge.exe", "--restore-last-session"])

    def test_firefox_preserves_profile_and_checks_prefs_readonly(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            profile_dir = Path(tmpdir) / "abc.default-release"
            profile_dir.mkdir()
            prefs_file = profile_dir / "prefs.js"
            original_content = 'user_pref("browser.startup.page", 3);\nuser_pref("other.pref", true);\n'
            prefs_file.write_text(original_content, encoding="utf-8")

            ff_cmd = [
                r"C:\Program Files\Mozilla Firefox\firefox.exe",
                "--profile",
                str(profile_dir),
                "https://example.org/private?auth=abc",
            ]
            plan = browser.build_browser_restore_plan("firefox.exe", ff_cmd)
            assert plan is not None
            self.assertEqual(plan.family, "firefox")
            self.assertEqual(plan.mechanism, "firefox_native_startup")
            self.assertEqual(plan.profile_args, ["--profile", str(profile_dir)])

            launch_cmd = browser.build_browser_launch_command(
                r"C:\Program Files\Mozilla Firefox\firefox.exe",
                plan.family,
                plan.profile_args,
            )
            self.assertEqual(
                launch_cmd,
                [r"C:\Program Files\Mozilla Firefox\firefox.exe", "--profile", str(profile_dir)],
            )
            self.assertNotIn("--restore-last-session", launch_cmd)
            self.assertFalse(any("http" in a for a in launch_cmd))

            # Read-only check detects enabled auto-restore and leaves prefs.js 100% untouched
            self.assertTrue(browser.check_firefox_auto_restore_enabled(plan.profile_args))
            self.assertEqual(prefs_file.read_text(encoding="utf-8"), original_content)

            # When browser.startup.page is 1 (homepage), read-only check returns False
            prefs_file.write_text('user_pref("browser.startup.page", 1);\n', encoding="utf-8")
            self.assertFalse(browser.check_firefox_auto_restore_enabled(plan.profile_args))


class TestWakeUpRestorationEngine(unittest.TestCase):
    """Test duplicate detection, safe launches, browser behavior, and partial-failure resilience."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.logger, _ = kaboom_logger.setup_logger(self.base / "logs", filename="wake_up.log", logger_name="test.wakeup")

        # Create realistic dummy executable files for testing launch paths
        self.chrome_exe = self.base / "chrome.exe"
        self.edge_exe = self.base / "msedge.exe"
        self.firefox_exe = self.base / "firefox.exe"
        self.code_exe = self.base / "code.exe"
        self.spotify_exe = self.base / "spotify.exe"
        self.broken_exe = self.base / "broken.exe"
        for exe in (self.chrome_exe, self.edge_exe, self.firefox_exe, self.code_exe, self.spotify_exe, self.broken_exe):
            exe.write_bytes(b"MZ")

    def tearDown(self) -> None:
        kaboom_logger.close_logger(self.logger)
        self.tmp.cleanup()

    def test_duplicate_detection_and_browser_background_helper_handling(self) -> None:
        running = restorer.RunningState(
            visible_window_names={"chrome.exe"},
            visible_window_exes={os.path.normcase(str(self.chrome_exe))},
            running_names={"chrome.exe", "spotify.exe"},
            running_exes={
                os.path.normcase(str(self.chrome_exe)),
                os.path.normcase(str(self.spotify_exe)),
            },
            background_only_browsers={"msedge.exe"},
        )

        snap = snap_mod.WorkspaceSnapshot(
            created_at="2026-12-01T18:00:00+08:00",
            applications=[
                # Already open Chrome -> MUST SKIP (no duplicate!)
                snap_mod.AppSnapshotEntry(
                    name="chrome.exe",
                    exe_path=str(self.chrome_exe),
                    is_browser=True,
                    browser=snap_mod.BrowserSnapshotInfo(family="chrome", mechanism="chromium_restore_last_session"),
                ),
                # Background-only Edge (e.g. Startup Boost, no visible window) -> MUST LAUNCH with note
                snap_mod.AppSnapshotEntry(
                    name="msedge.exe",
                    exe_path=str(self.edge_exe),
                    is_browser=True,
                    browser=snap_mod.BrowserSnapshotInfo(family="edge", mechanism="chromium_restore_last_session"),
                ),
                # Already running Spotify (e.g. tray) -> MUST SKIP
                snap_mod.AppSnapshotEntry(
                    name="spotify.exe",
                    exe_path=str(self.spotify_exe),
                    is_browser=False,
                ),
                # Not running VS Code with valid workspace file + missing file -> MUST LAUNCH with valid file only
                snap_mod.AppSnapshotEntry(
                    name="code.exe",
                    exe_path=str(self.code_exe),
                    safe_args=["--new-window", str((ROOT / "README.md").resolve()), str(self.base / "deleted_file.py")],
                    working_dir=str(ROOT),
                    is_browser=False,
                ),
            ],
        )

        launched: list[tuple[list[str], str | None]] = []
        report = restorer.restore_workspace(
            snapshot=snap,
            snapshot_path=self.base / "snapshot.json",
            logger=self.logger,
            dry_run=False,
            launch_delay=0.0,
            running_state=running,
            launch_fn=lambda cmd, cwd: launched.append((cmd, cwd)),
        )

        # Chrome & Spotify skipped; Edge & VS Code launched
        self.assertEqual(len(report.skipped), 2)
        self.assertEqual({s.name for s in report.skipped}, {"chrome.exe", "spotify.exe"})
        self.assertEqual(len(report.restored), 2)
        self.assertEqual(len(report.failed), 0)

        # Verify exact commands
        by_exe = {os.path.basename(cmd[0]).lower(): (cmd, cwd) for cmd, cwd in launched}
        self.assertEqual(by_exe["msedge.exe"][0], [str(self.edge_exe), "--restore-last-session"])
        self.assertEqual(
            by_exe["code.exe"][0],
            [str(self.code_exe), "--new-window", str((ROOT / "README.md").resolve())],
        )
        self.assertEqual(by_exe["code.exe"][1], str(ROOT))

        # Edge item carries transparent background-helper note
        edge_item = next(i for i in report.restored if i.name == "msedge.exe")
        self.assertIsNotNone(edge_item.note)
        self.assertIn("Startup Boost", edge_item.note or "")

    def test_partial_restoration_failures_do_not_abort_remaining_apps(self) -> None:
        missing_exe = self.base / "uninstalled_app.exe"
        snap = snap_mod.WorkspaceSnapshot(
            created_at="2026-12-01T18:00:00+08:00",
            applications=[
                # 1. Firefox succeeds (and triggers helpful note when auto-restore disabled)
                snap_mod.AppSnapshotEntry(
                    name="firefox.exe",
                    exe_path=str(self.firefox_exe),
                    is_browser=True,
                    browser=snap_mod.BrowserSnapshotInfo(family="firefox", mechanism="firefox_native_startup"),
                ),
                # 2. Missing executable -> fails gracefully
                snap_mod.AppSnapshotEntry(
                    name="uninstalled_app.exe",
                    exe_path=str(missing_exe),
                    is_browser=False,
                ),
                # 3. Launcher raises PermissionError -> fails gracefully
                snap_mod.AppSnapshotEntry(
                    name="broken.exe",
                    exe_path=str(self.broken_exe),
                    is_browser=False,
                ),
                # 4. Non-restorable Store app -> skipped cleanly
                snap_mod.AppSnapshotEntry(
                    name="storeapp.exe",
                    exe_path="",
                    restorable=False,
                    unrestorable_reason="packaged Windows Store binary",
                ),
                # 5. Healthy desktop app AFTER failures -> MUST STILL BE RESTORED!
                snap_mod.AppSnapshotEntry(
                    name="code.exe",
                    exe_path=str(self.code_exe),
                    working_dir=str(self.base / "deleted_cwd"),  # Missing cwd falls back cleanly
                    is_browser=False,
                ),
            ],
        )

        launched: list[tuple[list[str], str | None]] = []

        def flaky_launcher(cmd: list[str], cwd: str | None) -> None:
            if Path(cmd[0]) == self.broken_exe:
                raise PermissionError("Simulated elevation error")
            launched.append((cmd, cwd))

        report = restorer.restore_workspace(
            snapshot=snap,
            snapshot_path=self.base / "snapshot.json",
            logger=self.logger,
            dry_run=False,
            launch_delay=0.0,
            running_state=restorer.RunningState(),
            launch_fn=flaky_launcher,
            firefox_pref_checker=lambda _args: False,
        )

        self.assertEqual(len(report.restored), 2)
        self.assertEqual({r.name for r in report.restored}, {"firefox.exe", "code.exe"})
        self.assertEqual(len(report.failed), 2)
        self.assertEqual({f.name for f in report.failed}, {"uninstalled_app.exe", "broken.exe"})
        self.assertEqual(len(report.skipped), 1)
        self.assertEqual(report.skipped[0].name, "storeapp.exe")

        # Verify missing working_dir fell back to exe parent directory
        code_launch = next((cmd, cwd) for cmd, cwd in launched if Path(cmd[0]) == self.code_exe)
        self.assertEqual(code_launch[1], str(self.base))

        # Verify Firefox note warns honestly when auto-restore is not enabled
        ff_item = next(r for r in report.restored if r.name == "firefox.exe")
        self.assertIn("History -> Restore Previous Session", ff_item.note or "")

    def test_rest_well_dry_run_preserves_existing_snapshot(self) -> None:
        snap_path = self.base / "workspace_snapshot.json"
        snap_path.write_text('{"sentinel": true}', encoding="utf-8")

        rc = rest_well_main.main(
            [
                "--dry-run",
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
        # Dry-run MUST NOT overwrite an existing snapshot
        self.assertEqual(snap_path.read_text(encoding="utf-8"), '{"sentinel": true}')

    def test_rest_well_writes_snapshot_before_closing_and_updates_after(self) -> None:
        snap_path = self.base / "workspace_snapshot.json"
        call_order: list[str] = []

        target = app_manager.AppTarget(
            pid=4242,
            name="chrome.exe",
            exe_path=str(self.chrome_exe),
            windows=[],
            is_browser=True,
            cmdline=[str(self.chrome_exe), "--profile-directory=Default", "https://secret.local/?token=abc"],
            working_dir=str(ROOT),
        )

        def fake_close(*_args, **_kwargs) -> app_manager.AppCleanupReport:
            # Snapshot MUST ALREADY EXIST on disk before closing begins!
            self.assertTrue(snap_path.is_file(), "Snapshot must be written BEFORE closing apps!")
            pre_loaded, _ = snap_mod.load_snapshot(snap_path)
            self.assertEqual(len(pre_loaded.applications), 1)
            self.assertEqual(pre_loaded.applications[0].close_status, "captured")
            call_order.append("closed_after_snapshot")
            return app_manager.AppCleanupReport(
                closed=[app_manager.ClosedAppRecord(name="chrome.exe", pid=4242, titles=["Tabs"], method="graceful (WM_CLOSE)")],
                skipped=[app_manager.SkippedProcessRecord(name="notepad.exe", pid=5151, reason="unsaved work", unsaved_work=True)],
            )

        with (
            mock.patch.object(rest_well_main, "discover_user_applications", return_value=([target], [], 50)),
            mock.patch.object(rest_well_main, "close_user_applications", side_effect=fake_close),
            mock.patch.object(rest_well_main, "clean_temp_directories", return_value=mock.MagicMock(total_bytes_freed=0, total_files_deleted=0, total_dirs_deleted=0, total_skipped=0)),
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
        self.assertEqual(call_order, ["closed_after_snapshot"])

        # After closing finishes, snapshot reflects closed vs skipped accurately
        final_snap, _ = snap_mod.load_snapshot(snap_path)
        self.assertEqual(final_snap.applications[0].close_status, "closed")
        self.assertEqual(len(final_snap.closed_apps), 1)
        self.assertEqual(len(final_snap.skipped_apps), 1)
        self.assertTrue(final_snap.skipped_apps[0].unsaved_work)
        # Ensure secret URL was NEVER stored in snapshot JSON
        raw_text = snap_path.read_text(encoding="utf-8")
        self.assertNotIn("secret.local", raw_text)
        self.assertNotIn("token=abc", raw_text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
