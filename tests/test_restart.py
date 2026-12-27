"""Offline unit tests for KABOOM - Restart & automatic post-reboot Wake Up recovery.

100% offline & non-destructive: mocks Win32 reboot calls, HKCU\\RunOnce registry writes,
process closure, temp cleanup, and Telegram API calls so nothing real is touched.
"""

from __future__ import annotations

import logging
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from kaboom import app_manager, main as rest_well_main, shutdown, winapi  # noqa: E402
from kaboom.app_manager import AppCleanupReport, AppTarget  # noqa: E402
from kaboom.remote import (  # noqa: E402
    assistant as asst_mod,
    config as cfg_mod,
    controller as ctrl_mod,
    intents as intent_mod,
)
from kaboom.restart import main as restart_main  # noqa: E402
from kaboom.shared import restart_recovery as rec_mod, snapshot as snap_mod  # noqa: E402
from kaboom.temp_cleaner import TempCleanupReport  # noqa: E402
from kaboom.wakeup import main as wakeup_main  # noqa: E402
from kaboom.wakeup.restorer import RestoreItemResult, RestoreReport  # noqa: E402


FAKE_BOT_TOKEN = "123456789:AAFakeTestTokenForKaboomRestart123456"
OWNER_UID = 900001
OWNER_CID = 900001


class _FakeTelegramClient:
    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.edited: list[dict] = []
        self.answered: list[dict] = []

    def send_message(self, chat_id: int, text: str, reply_markup=None, timeout: float = 12.0) -> int:
        self.sent.append({"chat_id": chat_id, "text": text, "reply_markup": reply_markup})
        return 100 + len(self.sent)

    def edit_message_text(self, chat_id: int, message_id: int, text: str, reply_markup=None, timeout: float = 12.0) -> bool:
        self.edited.append({"chat_id": chat_id, "message_id": message_id, "text": text, "reply_markup": reply_markup})
        return True

    def answer_callback_query(self, callback_query_id: str, text: str = "", show_alert: bool = False) -> bool:
        self.answered.append({"id": callback_query_id, "text": text, "show_alert": show_alert})
        return True


def _make_open_app_target(name: str = "notepad.exe", pid: int = 4321) -> AppTarget:
    win = winapi.WindowInfo(
        hwnd=0x1234,
        pid=pid,
        title="Notes - Notepad",
        class_name="Notepad",
        is_visible=True,
        is_enabled=True,
        owner_hwnd=0,
        is_cloaked=False,
        ex_style=0,
    )
    return AppTarget(
        pid=pid,
        name=name,
        exe_path=r"C:\Windows\System32\notepad.exe",
        windows=[win],
        cmdline=[r"C:\Windows\System32\notepad.exe"],
    )


def _make_cb(data: str, update_id: int = 1, msg_id: int = 10) -> dict:
    return {
        "update_id": update_id,
        "callback_query": {
            "id": f"cb_{update_id}",
            "from": {"id": OWNER_UID},
            "message": {"message_id": msg_id, "chat": {"id": OWNER_CID, "type": "private"}},
            "data": data,
        },
    }


def _make_msg(text: str, update_id: int = 1) -> dict:
    return {
        "update_id": update_id,
        "message": {
            "message_id": update_id,
            "from": {"id": OWNER_UID},
            "chat": {"id": OWNER_CID, "type": "private"},
            "text": text,
        },
    }


class TestWinApiAndShutdownRestart(unittest.TestCase):
    def setUp(self) -> None:
        self.logger = logging.getLogger(f"kaboom.test.restart.winapi.{id(self)}")
        self.logger.handlers.clear()
        self.logger.addHandler(logging.NullHandler())

    def test_kaboom_restart_exe_is_protected(self) -> None:
        self.assertIn("kaboom-restart.exe", app_manager.PROTECTED_PROCESS_NAMES)

    def test_initiate_windows_restart_win32_and_clean_fallback(self) -> None:
        with (
            mock.patch.object(winapi, "_enable_shutdown_privilege", return_value=True),
            mock.patch.object(winapi.user32, "ExitWindowsEx", return_value=1) as mock_exit,
        ):
            ok, detail = winapi.initiate_windows_restart()
        self.assertTrue(ok)
        self.assertIn("EWX_REBOOT", detail)
        args = mock_exit.call_args[0]
        self.assertEqual(args[0], winapi.EWX_REBOOT)

        # Fallback uses `shutdown.exe /r /t 0` and NEVER passes `/f`
        fake_cp = subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")
        with (
            mock.patch.object(winapi, "_enable_shutdown_privilege", return_value=False),
            mock.patch.object(winapi.subprocess, "run", return_value=fake_cp) as mock_run,
        ):
            ok2, detail2 = winapi.initiate_windows_restart()
        self.assertTrue(ok2)
        self.assertIn("/r /t 0", detail2)
        cmd = mock_run.call_args[0][0]
        self.assertIn("/r", cmd)
        self.assertNotIn("/f", cmd)

    def test_execute_restart_modes(self) -> None:
        fake_restart = mock.Mock(return_value=(True, "mock reboot"))
        ok_dry, _ = shutdown.execute_restart(self.logger, dry_run=True, restart_fn=fake_restart)
        self.assertTrue(ok_dry)
        fake_restart.assert_not_called()

        ok_no, _ = shutdown.execute_restart(self.logger, no_restart=True, restart_fn=fake_restart)
        self.assertTrue(ok_no)
        fake_restart.assert_not_called()

        ok_live, detail = shutdown.execute_restart(self.logger, dry_run=False, no_restart=False, restart_fn=fake_restart)
        self.assertTrue(ok_live)
        self.assertEqual(detail, "mock reboot")
        fake_restart.assert_called_once()


class TestPostRestartRecoveryEngine(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.snap_path = self.tmp_dir / "workspace_snapshot.json"
        self.marker_path = self.tmp_dir / "pending_restart_restore.json"
        self.result_path = self.tmp_dir / "restart_recovery_result.json"
        self.logger = logging.getLogger(f"kaboom.test.restart.rec.{id(self)}")
        self.logger.handlers.clear()
        self.logger.addHandler(logging.NullHandler())

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_arm_claim_single_winner_reboot_verification_and_disarm(self) -> None:
        reg_writes: list[tuple[str, str]] = []
        reg_deletes: list[str] = []

        def fake_write(name: str, cmd: str) -> tuple[bool, str]:
            reg_writes.append((name, cmd))
            return True, f"MOCK\\{name}"

        def fake_delete(name: str) -> bool:
            reg_deletes.append(name)
            return True

        m_path, reg_ok, _ = rec_mod.arm_post_restart_recovery(
            snapshot_path=self.snap_path,
            source="restart_cli",
            notify_telegram=True,
            startup_wait_seconds=6,
            marker_path=self.marker_path,
            result_path=self.result_path,
            reg_write_fn=fake_write,
            clock_fn=lambda: 10000.0,
            tick_fn=lambda: 600_000,  # PC was up 600s before restart
            logger=self.logger,
        )
        self.assertEqual(m_path, self.marker_path)
        self.assertTrue(reg_ok)
        self.assertTrue(self.marker_path.is_file())
        self.assertEqual(len(reg_writes), 1)
        self.assertEqual(reg_writes[0][0], rec_mod.RUN_ONCE_VALUE_NAME)
        self.assertIn("--from-restart", reg_writes[0][1])
        self.assertIn("--startup-wait 6", reg_writes[0][1])
        self.assertIn("--no-pause", reg_writes[0][1])

        # Before a reboot actually happens (uptime kept climbing to 620s, same boot), claim refuses!
        not_yet = rec_mod.claim_pending_restart_recovery(
            marker_path=self.marker_path,
            require_reboot=True,
            clock_fn=lambda: 10020.0,
            tick_fn=lambda: 620_000,
            logger=self.logger,
        )
        self.assertIsNone(not_yet)
        self.assertTrue(self.marker_path.is_file())

        # After a real reboot (tick reset to 15s at epoch 10050), claim succeeds ONCE!
        claimed = rec_mod.claim_pending_restart_recovery(
            marker_path=self.marker_path,
            require_reboot=True,
            clock_fn=lambda: 10050.0,
            tick_fn=lambda: 15_000,
            logger=self.logger,
        )
        self.assertIsNotNone(claimed)
        assert claimed is not None
        self.assertEqual(claimed.source, "restart_cli")
        self.assertTrue(claimed.notify_telegram)
        self.assertFalse(self.marker_path.exists())

        # Second claim gets None (single-winner guarantee)
        second = rec_mod.claim_pending_restart_recovery(
            marker_path=self.marker_path,
            require_reboot=False,
            clock_fn=lambda: 10055.0,
            tick_fn=lambda: 20_000,
        )
        self.assertIsNone(second)

        # Disarm cleans both marker and RunOnce entry
        rec_mod.arm_post_restart_recovery(
            snapshot_path=self.snap_path,
            marker_path=self.marker_path,
            result_path=self.result_path,
            reg_write_fn=fake_write,
            clock_fn=lambda: 10000.0,
            tick_fn=lambda: 600_000,
        )
        self.assertTrue(
            rec_mod.disarm_post_restart_recovery(
                marker_path=self.marker_path,
                reg_delete_fn=fake_delete,
                logger=self.logger,
            )
        )
        self.assertFalse(self.marker_path.exists())
        self.assertEqual(reg_deletes, [rec_mod.RUN_ONCE_VALUE_NAME])

    def test_expired_marker_discarded_and_recovery_result_consumed_once(self) -> None:
        rec_mod.arm_post_restart_recovery(
            snapshot_path=self.snap_path,
            marker_path=self.marker_path,
            result_path=self.result_path,
            register_run_once=False,
            clock_fn=lambda: 1000.0,
            tick_fn=lambda: 50_000,
        )
        # 30 hours later -> expired (> 24h) and discarded cleanly
        expired = rec_mod.claim_pending_restart_recovery(
            marker_path=self.marker_path,
            require_reboot=True,
            clock_fn=lambda: 1000.0 + 30 * 3600.0,
            tick_fn=lambda: 10_000,
        )
        self.assertIsNone(expired)
        self.assertFalse(self.marker_path.exists())

        # Recovery result round-trip (single consume)
        rec_mod.save_recovery_result(
            rec_mod.RestartRecoveryResult(
                completed_at="2026-12-26T12:35:00+08:00",
                restored_count=3,
                skipped_count=1,
                failed_count=0,
                summary_items=["✅ chrome.exe — restored"],
                notify_telegram=True,
            ),
            result_path=self.result_path,
        )
        got = rec_mod.consume_recovery_result(result_path=self.result_path)
        self.assertIsNotNone(got)
        assert got is not None
        self.assertEqual(got.restored_count, 3)
        self.assertEqual(got.skipped_count, 1)
        self.assertIsNone(rec_mod.consume_recovery_result(result_path=self.result_path))


class TestRestartCLIAndWakeUpRecovery(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.snap_path = self.tmp_dir / "workspace_snapshot.json"
        self.log_dir = self.tmp_dir / "logs"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_restart_cli_cancelled_does_not_arm_or_reboot(self) -> None:
        with (
            mock.patch.object(restart_main, "discover_user_applications", return_value=([], [], 0)),
            mock.patch.object(restart_main, "close_user_applications", return_value=AppCleanupReport()),
            mock.patch.object(restart_main, "clean_temp_directories", return_value=TempCleanupReport()),
            mock.patch.object(
                restart_main,
                "run_countdown",
                return_value=shutdown.CountdownResult(cancelled=True, reason="ESC pressed"),
            ),
            mock.patch.object(restart_main, "arm_post_restart_recovery") as mock_arm,
            mock.patch.object(restart_main, "execute_restart") as mock_exec,
        ):
            rc = restart_main.main(
                ["--snapshot", str(self.snap_path), "--log-dir", str(self.log_dir), "--countdown", "1", "--no-pause"]
            )
        self.assertEqual(rc, 0)
        mock_arm.assert_not_called()
        mock_exec.assert_not_called()

    def test_restart_cli_live_arms_recovery_and_disarms_on_failure(self) -> None:
        with (
            mock.patch.object(
                restart_main, "discover_user_applications", return_value=([_make_open_app_target()], [], 0)
            ),
            mock.patch.object(restart_main, "close_user_applications", return_value=AppCleanupReport()),
            mock.patch.object(restart_main, "clean_temp_directories", return_value=TempCleanupReport()),
            mock.patch.object(
                restart_main,
                "run_countdown",
                return_value=shutdown.CountdownResult(cancelled=False, reason="done"),
            ),
            mock.patch.object(restart_main, "arm_post_restart_recovery") as mock_arm,
            mock.patch.object(restart_main, "disarm_post_restart_recovery") as mock_disarm,
            mock.patch.object(restart_main, "execute_restart", return_value=(False, "denied")),
        ):
            rc = restart_main.main(
                ["--snapshot", str(self.snap_path), "--log-dir", str(self.log_dir), "--countdown", "0", "--no-pause"]
            )
        self.assertEqual(rc, 1)
        mock_arm.assert_called_once()
        mock_disarm.assert_called_once()

    def test_zero_open_apps_restart_and_rest_well_preserve_previous_snapshot_and_skip_auto_recovery(self) -> None:
        # Seed a real non-empty snapshot saved from a previous Rest Well session
        prior = snap_mod.WorkspaceSnapshot(
            created_at="2026-12-26T22:00:00+08:00",
            snapshot_id="keep-me-for-wakeup",
            applications=[
                snap_mod.AppSnapshotEntry(
                    name="chrome.exe",
                    exe_path=r"C:\Program Files\Google\Chrome\Application\chrome.exe",
                    is_browser=True,
                    restorable=True,
                ),
                snap_mod.AppSnapshotEntry(
                    name="notepad.exe",
                    exe_path=r"C:\Windows\System32\notepad.exe",
                    restorable=True,
                ),
            ],
        )
        snap_mod.save_snapshot_atomic(prior, snapshot_path=self.snap_path)

        # 1) KABOOM - Restart with 0 open apps:
        #    - Preserves `keep-me-for-wakeup` intact for manual Wake Up
        #    - Does NOT arm post-reboot RunOnce auto-recovery
        #    - Still executes restart cleanly
        with (
            mock.patch.object(restart_main, "discover_user_applications", return_value=([], [], 0)),
            mock.patch.object(restart_main, "close_user_applications", return_value=AppCleanupReport()),
            mock.patch.object(restart_main, "clean_temp_directories", return_value=TempCleanupReport()),
            mock.patch.object(
                restart_main,
                "run_countdown",
                return_value=shutdown.CountdownResult(cancelled=False, reason="done"),
            ),
            mock.patch.object(restart_main, "arm_post_restart_recovery") as mock_arm,
            mock.patch.object(restart_main, "execute_restart", return_value=(True, "mock reboot")) as mock_exec,
        ):
            rc = restart_main.main(
                ["--snapshot", str(self.snap_path), "--log-dir", str(self.log_dir), "--countdown", "0", "--no-pause"]
            )
        self.assertEqual(rc, 0)
        mock_arm.assert_not_called()
        mock_exec.assert_called_once()

        loaded_after_restart, _ = snap_mod.load_snapshot(snapshot_path=self.snap_path)
        self.assertEqual(loaded_after_restart.snapshot_id, "keep-me-for-wakeup")
        self.assertEqual(len(loaded_after_restart.applications), 2)

        # 2) KABOOM - Rest Well with 0 open apps also preserves the previous non-empty snapshot
        with (
            mock.patch.object(rest_well_main, "discover_user_applications", return_value=([], [], 0)),
            mock.patch.object(rest_well_main, "close_user_applications", return_value=AppCleanupReport()),
            mock.patch.object(rest_well_main, "clean_temp_directories", return_value=TempCleanupReport()),
            mock.patch.object(
                rest_well_main,
                "run_countdown",
                return_value=shutdown.CountdownResult(cancelled=False, reason="done"),
            ),
            mock.patch.object(rest_well_main, "execute_shutdown", return_value=(True, "mock shutdown")),
        ):
            rc_rw = rest_well_main.main(
                ["--snapshot", str(self.snap_path), "--log-dir", str(self.log_dir), "--countdown", "0", "--no-pause"]
            )
        self.assertEqual(rc_rw, 0)
        loaded_after_rw, _ = snap_mod.load_snapshot(snapshot_path=self.snap_path)
        self.assertEqual(loaded_after_rw.snapshot_id, "keep-me-for-wakeup")
        self.assertEqual(len(loaded_after_rw.applications), 2)

    def test_wakeup_from_restart_claims_restores_and_writes_result(self) -> None:
        snap = snap_mod.WorkspaceSnapshot(
            created_at="2026-12-26T12:00:00+08:00",
            snapshot_id="rs1",
            applications=[
                snap_mod.AppSnapshotEntry(
                    name="notepad.exe",
                    exe_path=r"C:\Windows\System32\notepad.exe",
                    restorable=True,
                )
            ],
        )
        snap_mod.save_snapshot_atomic(snap, snapshot_path=self.snap_path)
        fake_marker = rec_mod.PendingRestartMarker(
            created_at="2026-12-26T12:00:00+08:00",
            created_epoch=1000.0,
            boot_tick_ms=50000,
            snapshot_path=str(self.snap_path),
            source="restart_cli",
            notify_telegram=True,
        )
        fake_report = RestoreReport(
            snapshot_path=self.snap_path,
            snapshot_created_at=snap.created_at,
            items=[
                RestoreItemResult(
                    name="notepad.exe",
                    exe_path=r"C:\Windows\System32\notepad.exe",
                    status="restored",
                    detail="launched",
                )
            ],
        )

        saved_results: list[rec_mod.RestartRecoveryResult] = []
        with (
            mock.patch.object(wakeup_main, "claim_pending_restart_recovery", return_value=fake_marker),
            mock.patch.object(wakeup_main, "restore_workspace", return_value=fake_report) as mock_restore,
            mock.patch.object(wakeup_main, "save_recovery_result", side_effect=lambda r: saved_results.append(r)),
        ):
            rc = wakeup_main.main(
                ["--from-restart", "--startup-wait", "0", "--log-dir", str(self.log_dir), "--no-pause"]
            )
        self.assertEqual(rc, 0)
        mock_restore.assert_called_once()
        self.assertEqual(len(saved_results), 1)
        self.assertEqual(saved_results[0].restored_count, 1)

        # If no marker is pending, --from-restart exits cleanly without restoring
        with (
            mock.patch.object(wakeup_main, "claim_pending_restart_recovery", return_value=None),
            mock.patch.object(wakeup_main, "restore_workspace") as mock_restore2,
        ):
            rc2 = wakeup_main.main(["--from-restart", "--startup-wait", "0", "--log-dir", str(self.log_dir), "--no-pause"])
        self.assertEqual(rc2, 0)
        mock_restore2.assert_not_called()


class TestRemoteAndDeeDeeRestartIntegration(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.snap_path = self.tmp_dir / "workspace_snapshot.json"
        self.logger = logging.getLogger(f"kaboom.test.restart.remote.{id(self)}")
        self.logger.handlers.clear()
        self.logger.addHandler(logging.NullHandler())
        self.cfg = cfg_mod.RemoteConfig(
            bot_token=FAKE_BOT_TOKEN,
            authorized_user_id=OWNER_UID,
            authorized_chat_id=OWNER_CID,
            bot_username="testkaboombot",
            rest_well_countdown=0,
            voice_assistant_name="DeeDee",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_intent_parser_restart_rules_and_app_media_safety_guard(self) -> None:
        parser = intent_mod.RuleBasedIntentParser("DeeDee")
        for phrase in [
            "restart",
            "DeeDee, restart",
            "reboot my laptop",
            "DeeDee please restart the pc",
            "i-restart mo yung laptop",
            "mag restart na",
            "kaboom restart",
        ]:
            plan = parser.parse(phrase)
            self.assertEqual(plan.primary_action, "restart", f"Expected restart for {phrase!r}")
            self.assertTrue(plan.steps[0].requires_confirmation)

        # Inline visual monitor modifier preserved cleanly
        vis_plan = parser.parse("DeeDee, restart and show while doing it")
        self.assertEqual(vis_plan.primary_action, "restart")
        self.assertIs(vis_plan.visual_monitor, True)

        # Dry-run & Cancel ALWAYS take priority over Restart
        self.assertEqual(parser.parse("preview restart").primary_action, "dry_run_restart")
        self.assertEqual(parser.parse("dry run reboot").primary_action, "dry_run_restart")
        self.assertEqual(parser.parse("cancel restart").primary_action, "cancel")
        self.assertEqual(parser.parse("wag mag restart").primary_action, "cancel")
        self.assertEqual(parser.parse("confirm restart").primary_action, "confirm")

        # Safety guard: app/media restart phrases NEVER trigger PC reboot!
        for safe_phrase in [
            "restart spotify",
            "restart the song",
            "restart chrome",
            "restart antigravity",
            "restart music",
        ]:
            self.assertNotEqual(
                parser.parse(safe_phrase).primary_action,
                "restart",
                f"Must NEVER trigger PC restart on {safe_phrase!r}",
            )

    def test_telegram_button_confirm_and_cross_nonce_guard(self) -> None:
        client = _FakeTelegramClient()
        restart_mock = mock.Mock(return_value=(True, "mock reboot"))
        arm_mock = mock.Mock()
        disarm_mock = mock.Mock()
        ctrl = ctrl_mod.KaboomRemoteController(
            config=self.cfg,
            client=client,  # type: ignore[arg-type]
            logger=self.logger,
            snapshot_path=self.snap_path,
            log_dir=self.tmp_dir,
            restart_fn=restart_mock,
            arm_recovery_fn=arm_mock,
            disarm_recovery_fn=disarm_mock,
            use_global_escape=False,
            hostname="TEST-PC",
        )

        # Main keyboard exposes Restart button
        kb = ctrl_mod.build_main_keyboard()
        all_cbs = [btn.get("callback_data") for row in kb["inline_keyboard"] for btn in row]
        self.assertIn("prompt_restart", all_cbs)

        # Tap Restart -> 30s confirmation prompt
        ctrl.handle_update(_make_cb("prompt_restart", update_id=1))
        confirm_cb = client.edited[-1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        self.assertTrue(confirm_cb.startswith("confirm_rs:"))
        nonce = confirm_cb.split(":", 1)[1]

        # Cross-action misuse (`confirm_rw:<restart_nonce>`) is rejected & invalidates nonce
        ctrl.handle_update(_make_cb(f"confirm_rw:{nonce}", update_id=2))
        restart_mock.assert_not_called()

        # Re-prompt and confirm cleanly -> arms recovery and calls restart_fn
        ctrl.handle_update(_make_cb("prompt_restart", update_id=3))
        confirm_cb2 = client.edited[-1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        with (
            mock.patch.object(
                ctrl_mod, "discover_user_applications", return_value=([_make_open_app_target()], [], 0)
            ),
            mock.patch.object(ctrl_mod, "close_user_applications", return_value=AppCleanupReport()),
            mock.patch.object(ctrl_mod, "clean_temp_directories", return_value=TempCleanupReport()),
        ):
            ctrl.handle_update(_make_cb(confirm_cb2, update_id=4))
            ctrl.wait_for_worker(timeout=3.0)

        arm_mock.assert_called_once()
        restart_mock.assert_called_once()
        disarm_mock.assert_not_called()

    def test_remote_zero_open_apps_restart_preserves_snapshot_and_skips_auto_recovery(self) -> None:
        prior = snap_mod.WorkspaceSnapshot(
            created_at="2026-12-26T22:00:00+08:00",
            snapshot_id="saved-night-session",
            applications=[
                snap_mod.AppSnapshotEntry(
                    name="notepad.exe",
                    exe_path=r"C:\Windows\System32\notepad.exe",
                    restorable=True,
                )
            ],
        )
        snap_mod.save_snapshot_atomic(prior, snapshot_path=self.snap_path)

        client = _FakeTelegramClient()
        restart_mock = mock.Mock(return_value=(True, "mock reboot"))
        arm_mock = mock.Mock()
        ctrl = ctrl_mod.KaboomRemoteController(
            config=self.cfg,
            client=client,  # type: ignore[arg-type]
            logger=self.logger,
            snapshot_path=self.snap_path,
            log_dir=self.tmp_dir,
            restart_fn=restart_mock,
            arm_recovery_fn=arm_mock,
            use_global_escape=False,
            hostname="TEST-PC",
        )
        ctrl.handle_update(_make_cb("prompt_restart", update_id=10))
        confirm_cb = client.edited[-1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        with (
            mock.patch.object(ctrl_mod, "discover_user_applications", return_value=([], [], 0)),
            mock.patch.object(ctrl_mod, "close_user_applications", return_value=AppCleanupReport()),
            mock.patch.object(ctrl_mod, "clean_temp_directories", return_value=TempCleanupReport()),
        ):
            ctrl.handle_update(_make_cb(confirm_cb, update_id=11))
            ctrl.wait_for_worker(timeout=3.0)

        arm_mock.assert_not_called()
        restart_mock.assert_called_once()
        loaded, _ = snap_mod.load_snapshot(snapshot_path=self.snap_path)
        self.assertEqual(loaded.snapshot_id, "saved-night-session")
        self.assertEqual(len(loaded.applications), 1)
        self.assertIn("preserved", client.edited[-1]["text"].lower())

    def test_hud_voice_restart_and_confirm_and_startup_recovery_report(self) -> None:
        client = _FakeTelegramClient()
        restart_mock = mock.Mock(return_value=(True, "mock reboot"))
        arm_mock = mock.Mock()
        ctrl = ctrl_mod.KaboomRemoteController(
            config=self.cfg,
            client=client,  # type: ignore[arg-type]
            logger=self.logger,
            snapshot_path=self.snap_path,
            log_dir=self.tmp_dir,
            restart_fn=restart_mock,
            arm_recovery_fn=arm_mock,
            use_global_escape=False,
            hostname="TEST-PC",
        )

        # 1) Voice "DeeDee, restart" asks for confirmation
        r1 = ctrl.handle_hud_command("DeeDee, restart", from_voice=True, defer_execution=True)
        self.assertEqual(r1["action"], "restart")
        self.assertIn("restart", r1["spoken_reply"].lower())

        # 2) Voice "confirm" queues deferred restart & executes via execute_pending_hud_action
        r2 = ctrl.handle_hud_command("confirm", from_voice=True, defer_execution=True)
        self.assertEqual(r2["action"], "confirm")
        self.assertIn("restart", r2["spoken_reply"].lower())
        self.assertTrue(r2["pending_action_id"])

        with (
            mock.patch.object(
                ctrl_mod, "discover_user_applications", return_value=([_make_open_app_target()], [], 0)
            ),
            mock.patch.object(ctrl_mod, "close_user_applications", return_value=AppCleanupReport()),
            mock.patch.object(ctrl_mod, "clean_temp_directories", return_value=TempCleanupReport()),
        ):
            r3 = ctrl.execute_pending_hud_action(r2["pending_action_id"])
            ctrl.wait_for_worker(timeout=3.0)
        self.assertTrue(r3["ok"])
        arm_mock.assert_called_once()
        restart_mock.assert_called_once()

        # 3) Post-restart startup: reports RunOnce recovery result in Telegram online notice
        rec_mod.save_recovery_result(
            rec_mod.RestartRecoveryResult(
                completed_at="2026-12-26T12:40:00+08:00",
                restored_count=4,
                skipped_count=0,
                failed_count=0,
                summary_items=["✅ chrome.exe — restored 5 tab(s)"],
                notify_telegram=True,
            ),
            result_path=ctrl._recovery_result_path,
        )
        banner = ctrl._process_post_restart_recovery_on_startup()
        self.assertIsNotNone(banner)
        assert banner is not None
        self.assertIn("Restored: 4", banner)
        ctrl.send_startup_notification(extra_banner=banner)
        self.assertIn("auto-recovered", client.sent[-1]["text"].lower())

        # 4) Fallback safety net: if RunOnce didn't fire and marker is still unclaimed after reboot
        import time as _time

        snap = snap_mod.WorkspaceSnapshot(created_at="2026-12-26T12:00:00+08:00", snapshot_id="fb1", applications=[])
        snap_mod.save_snapshot_atomic(snap, snapshot_path=self.snap_path)
        rec_mod.arm_post_restart_recovery(
            snapshot_path=self.snap_path,
            marker_path=ctrl._pending_marker_path,
            result_path=ctrl._recovery_result_path,
            register_run_once=False,
            clock_fn=lambda: _time.time() - 60.0,
            tick_fn=lambda: 500_000,
        )
        fake_report = RestoreReport(snapshot_path=self.snap_path, snapshot_created_at=snap.created_at, items=[])
        with (
            mock.patch.object(rec_mod.winapi, "get_tick_count64", return_value=10_000),
            mock.patch.object(ctrl_mod, "restore_workspace", return_value=fake_report) as mock_restore,
        ):
            fb_banner = ctrl._process_post_restart_recovery_on_startup()
            ctrl.wait_for_worker(timeout=3.0)
        self.assertIsNotNone(fb_banner)
        mock_restore.assert_called_once()


if __name__ == "__main__":
    unittest.main()
