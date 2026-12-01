"""Automated verification suite for KABOOM - Ultimate Shutdown."""

from __future__ import annotations

import logging
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from kaboom import app_manager, logger as kaboom_logger, shutdown, temp_cleaner, winapi  # noqa: E402


# Minimal pure-Win32 visible test window script (no external GUI dependencies).
_WIN32_TEST_WINDOW_SCRIPT = textwrap.dedent(
    """
    import ctypes
    from ctypes import wintypes
    import sys

    title = sys.argv[1]
    mode = sys.argv[2]  # "close" | "ignore" | "modal"

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    WM_CLOSE = 0x0010
    WM_DESTROY = 0x0002
    WS_OVERLAPPEDWINDOW = 0x00CF0000
    WS_POPUP = 0x80000000
    WS_CAPTION = 0x00C00000
    WS_VISIBLE = 0x10000000
    SW_SHOWNOACTIVATE = 4

    LRESULT = ctypes.c_ssize_t
    WNDPROCTYPE = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)

    user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.DefWindowProcW.restype = LRESULT

    class WNDCLASSW(ctypes.Structure):
        _fields_ = [
            ("style", wintypes.UINT),
            ("lpfnWndProc", WNDPROCTYPE),
            ("cbClsExtra", ctypes.c_int),
            ("cbWndExtra", ctypes.c_int),
            ("hInstance", wintypes.HINSTANCE),
            ("hIcon", wintypes.HICON),
            ("hCursor", wintypes.HANDLE),
            ("hbrBackground", wintypes.HBRUSH),
            ("lpszMenuName", wintypes.LPCWSTR),
            ("lpszClassName", wintypes.LPCWSTR),
        ]

    hinst = kernel32.GetModuleHandleW(None)
    cls_name = f"KaboomTestWindow_{kernel32.GetCurrentProcessId()}"
    modal_spawned = [False]

    def wnd_proc(hwnd, msg, wparam, lparam):
        if msg == WM_CLOSE:
            if mode == "ignore":
                return 0  # Refuse close
            if mode == "modal":
                if not modal_spawned[0]:
                    modal_spawned[0] = True
                    user32.EnableWindow(hwnd, False)
                    dlg = user32.CreateWindowExW(
                        0,
                        cls_name,
                        "Do you want to save changes?",
                        WS_POPUP | WS_CAPTION | WS_VISIBLE,
                        80, 80, 220, 90,
                        hwnd, 0, hinst, 0,
                    )
                    user32.ShowWindow(dlg, SW_SHOWNOACTIVATE)
                return 0
            user32.DestroyWindow(hwnd)
            return 0
        if msg == WM_DESTROY:
            user32.PostQuitMessage(0)
            return 0
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    proc_cb = WNDPROCTYPE(wnd_proc)

    wc = WNDCLASSW()
    wc.lpfnWndProc = proc_cb
    wc.hInstance = hinst
    wc.lpszClassName = cls_name
    user32.RegisterClassW(ctypes.byref(wc))

    hwnd = user32.CreateWindowExW(
        0,
        cls_name,
        title,
        WS_OVERLAPPEDWINDOW | WS_VISIBLE,
        50, 50, 260, 120,
        0, 0, hinst, 0,
    )
    user32.ShowWindow(hwnd, SW_SHOWNOACTIVATE)
    user32.UpdateWindow(hwnd)
    print(f"READY:{hwnd}", flush=True)

    msg = wintypes.MSG()
    while user32.GetMessageW(ctypes.byref(msg), 0, 0, 0) > 0:
        user32.TranslateMessage(ctypes.byref(msg))
        user32.DispatchMessageW(ctypes.byref(msg))
    """
)


def _spawn_test_window(title: str, mode: str = "close") -> subprocess.Popen[str]:
    proc = subprocess.Popen(
        [sys.executable, "-c", _WIN32_TEST_WINDOW_SCRIPT, title, mode],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        creationflags=subprocess.DETACHED_PROCESS,
    )
    assert proc.stdout is not None
    ready = proc.stdout.readline().strip()
    if not ready.startswith("READY:"):
        err = proc.stderr.read() if proc.stderr else ""
        proc.kill()
        raise RuntimeError(f"Failed to launch Win32 test window: {err}")
    time.sleep(0.15)
    return proc


def _cleanup_proc(proc: subprocess.Popen[str]) -> None:
    try:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=2.0)
    finally:
        if proc.stdout:
            proc.stdout.close()
        if proc.stderr:
            proc.stderr.close()


class TestProcessProtection(unittest.TestCase):
    """Verify critical Windows processes, services, drivers, and security tools are protected."""

    def setUp(self) -> None:
        self.protected_dirs = app_manager._get_protected_system_dirs()
        self.ancestors = {100, 200}
        self.services = {500}

    def test_essential_windows_and_security_processes_protected(self) -> None:
        critical = [
            ("csrss.exe", r"C:\Windows\System32\csrss.exe"),
            ("lsass.exe", r"C:\Windows\System32\lsass.exe"),
            ("svchost.exe", r"C:\Windows\System32\svchost.exe"),
            ("explorer.exe", r"C:\Windows\explorer.exe"),
            ("dwm.exe", r"C:\Windows\System32\dwm.exe"),
            ("MsMpEng.exe", r"C:\ProgramData\Microsoft\Windows Defender\Platform\MsMpEng.exe"),
            ("CSFalconService.exe", r"C:\Program Files\CrowdStrike\CSFalconService.exe"),
            ("NVDisplay.Container.exe", r"C:\Windows\System32\DriverStore\NVDisplay.Container.exe"),
            ("RtkAudUService64.exe", r"C:\Windows\System32\RtkAudUService64.exe"),
        ]
        for proc_name, exe_path in critical:
            reason = app_manager.is_protected_process(
                pid=9999,
                name=proc_name,
                exe_path=exe_path,
                username=r"DESKTOP\user",
                session_id=1,
                current_session_id=1,
                ancestor_pids=self.ancestors,
                service_pids=self.services,
                protected_dirs=self.protected_dirs,
            )
            self.assertIsNotNone(reason, f"{proc_name} MUST be protected!")

    def test_session_zero_and_service_and_ancestor_protected(self) -> None:
        # Session 0
        self.assertIsNotNone(
            app_manager.is_protected_process(
                pid=4000,
                name="custom_daemon.exe",
                exe_path=r"C:\Apps\custom_daemon.exe",
                username=r"DESKTOP\user",
                session_id=0,
                current_session_id=1,
                ancestor_pids=self.ancestors,
                service_pids=self.services,
                protected_dirs=self.protected_dirs,
            )
        )
        # Registered Windows Service PID
        self.assertIsNotNone(
            app_manager.is_protected_process(
                pid=500,
                name="thirdparty_av.exe",
                exe_path=r"C:\Apps\thirdparty_av.exe",
                username=r"DESKTOP\user",
                session_id=1,
                current_session_id=1,
                ancestor_pids=self.ancestors,
                service_pids=self.services,
                protected_dirs=self.protected_dirs,
            )
        )
        # Ancestor PID
        self.assertIsNotNone(
            app_manager.is_protected_process(
                pid=100,
                name="powershell.exe",
                exe_path=r"C:\Program Files\PowerShell\7\pwsh.exe",
                username=r"DESKTOP\user",
                session_id=1,
                current_session_id=1,
                ancestor_pids=self.ancestors,
                service_pids=self.services,
                protected_dirs=self.protected_dirs,
            )
        )
        # SYSTEM account
        self.assertIsNotNone(
            app_manager.is_protected_process(
                pid=7777,
                name="agent.exe",
                exe_path=r"C:\Apps\agent.exe",
                username=r"NT AUTHORITY\SYSTEM",
                session_id=1,
                current_session_id=1,
                ancestor_pids=self.ancestors,
                service_pids=self.services,
                protected_dirs=self.protected_dirs,
            )
        )

    def test_regular_user_app_allowed(self) -> None:
        reason = app_manager.is_protected_process(
            pid=12345,
            name="chrome.exe",
            exe_path=r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            username=r"DESKTOP\user",
            session_id=1,
            current_session_id=1,
            ancestor_pids=self.ancestors,
            service_pids=self.services,
            protected_dirs=self.protected_dirs,
        )
        self.assertIsNone(reason)

    def test_dirty_title_detection(self) -> None:
        dirty_examples = [
            "*Untitled - Notepad",
            "● main.py - Visual Studio Code",
            "• notes.md - Obsidian",
            "app.py* - PyCharm",
            "Budget.xlsx [Modified]",
            "Draft (Unsaved)",
            "Untitled - Paint",
        ]
        clean_examples = [
            "Google Chrome",
            "main.py - Visual Studio Code",
            "Spotify Premium",
            "Discord",
            "KABOOM - Ultimate Shutdown",
        ]
        for title in dirty_examples:
            self.assertTrue(app_manager.has_dirty_title(title), f"Expected dirty: {title}")
        for title in clean_examples:
            self.assertFalse(app_manager.has_dirty_title(title), f"Expected clean: {title}")


class TestRealWin32GracefulAndSafeguard(unittest.TestCase):
    """Live isolated Win32 tests using disposable child windows (touches zero user apps)."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.logger, _ = kaboom_logger.setup_logger(Path(self.tmp.name))

    def tearDown(self) -> None:
        kaboom_logger.close_logger(self.logger)
        self.tmp.cleanup()

    def test_graceful_wm_close_on_real_window(self) -> None:
        proc = _spawn_test_window("KABOOM Clean Test App", mode="close")
        try:
            report = app_manager.close_user_applications(
                logger=self.logger,
                dry_run=False,
                grace_timeout=3.0,
                allowed_pids={proc.pid},
            )
            self.assertEqual(len(report.closed), 1)
            self.assertEqual(report.closed[0].pid, proc.pid)
            self.assertIn("graceful", report.closed[0].method)
            self.assertEqual(len(report.unsaved_skipped), 0)
            self.assertIsNotNone(proc.wait(timeout=2.0))
        finally:
            _cleanup_proc(proc)

    def test_unsaved_dirty_title_refuses_force_kill(self) -> None:
        proc = _spawn_test_window("*Unsaved Draft - TestEditor", mode="ignore")
        try:
            report = app_manager.close_user_applications(
                logger=self.logger,
                dry_run=False,
                grace_timeout=0.6,
                allowed_pids={proc.pid},
            )
            self.assertEqual(len(report.closed), 0)
            self.assertEqual(len(report.unsaved_skipped), 1)
            self.assertEqual(report.unsaved_skipped[0].pid, proc.pid)
            # Process MUST still be alive (never force-killed!)
            self.assertIsNone(proc.poll(), "App with unsaved indicator must NEVER be force-killed!")
        finally:
            _cleanup_proc(proc)

    def test_modal_save_dialog_detected_and_refuses_force_kill(self) -> None:
        proc = _spawn_test_window("KABOOM Generic App", mode="modal")
        try:
            report = app_manager.close_user_applications(
                logger=self.logger,
                dry_run=False,
                grace_timeout=0.6,
                allowed_pids={proc.pid},
            )
            self.assertEqual(len(report.closed), 0)
            self.assertEqual(len(report.unsaved_skipped), 1)
            self.assertEqual(report.unsaved_skipped[0].pid, proc.pid)
            self.assertIsNone(proc.poll(), "App showing modal save prompt must NEVER be force-killed!")
        finally:
            _cleanup_proc(proc)

    def test_non_editor_clean_app_falls_back_to_terminate(self) -> None:
        proc = _spawn_test_window("KABOOM Unresponsive NonEditor", mode="ignore")
        try:
            report = app_manager.close_user_applications(
                logger=self.logger,
                dry_run=False,
                grace_timeout=0.6,
                allowed_pids={proc.pid},
            )
            self.assertEqual(len(report.closed), 1)
            self.assertIn("terminated", report.closed[0].method)
            self.assertIsNotNone(proc.wait(timeout=2.0))
        finally:
            _cleanup_proc(proc)


class TestTempCleanerSafety(unittest.TestCase):
    """Verify temp file cleanup removes safe files, skips locked items, and protects personal/junction data."""

    def setUp(self) -> None:
        self.base = Path(tempfile.mkdtemp(prefix="kaboom_test_temp_"))
        self.log_dir = self.base / "logs"
        self.logger, self.log_path = kaboom_logger.setup_logger(self.log_dir)

    def tearDown(self) -> None:
        kaboom_logger.close_logger(self.logger)
        # Clean up any leftover junctions safely before rmtree
        for root, dirs, files in os.walk(self.base, topdown=False):
            for f in files:
                try:
                    os.unlink(os.path.join(root, f))
                except OSError:
                    pass
            for d in dirs:
                p = os.path.join(root, d)
                try:
                    os.rmdir(p)
                except OSError:
                    pass
        try:
            os.rmdir(self.base)
        except OSError:
            pass

    def test_refuses_personal_and_browser_profile_directories(self) -> None:
        chrome_profile = self.base / "Google" / "Chrome" / "User Data"
        chrome_profile.mkdir(parents=True)
        safe, reason = temp_cleaner.is_safe_temp_directory(chrome_profile, allow_custom_sandbox=True)
        self.assertFalse(safe)
        self.assertIn("browser", reason.lower())

        docs_dir = self.base / "Documents"
        docs_dir.mkdir(parents=True)
        safe2, _ = temp_cleaner.is_safe_temp_directory(docs_dir, allow_custom_sandbox=True)
        self.assertFalse(safe2)

        safe_root, _ = temp_cleaner.is_safe_temp_directory(Path("C:\\"), allow_custom_sandbox=True)
        self.assertFalse(safe_root)

    def test_cleans_temp_skips_locked_and_protects_junction_and_meipass(self) -> None:
        sandbox_temp = self.base / "Temp"
        sandbox_temp.mkdir()

        # Normal files & nested folder
        (sandbox_temp / "a.tmp").write_bytes(b"x" * 1024)
        nested = sandbox_temp / "nested_dir"
        nested.mkdir()
        (nested / "b.tmp").write_bytes(b"y" * 2048)

        # Simulated PyInstaller _MEIPASS directory inside Temp
        fake_mei = sandbox_temp / "_MEI99999"
        fake_mei.mkdir()
        (fake_mei / "python314.dll").write_bytes(b"dll")

        # Personal folder outside Temp + NTFS junction inside Temp pointing to it
        personal_dir = self.base / "personal_vault"
        personal_dir.mkdir()
        precious_file = personal_dir / "taxes.pdf"
        precious_file.write_text("DO NOT DELETE", encoding="utf-8")

        junction_path = sandbox_temp / "link_to_personal"
        res = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(junction_path), str(personal_dir)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res.returncode, 0, f"mklink /J failed: {res.stderr}")

        # Real locked file (open handle without FILE_SHARE_DELETE on Windows)
        locked_file = sandbox_temp / "locked.tmp"
        with open(locked_file, "wb") as locked_handle:
            locked_handle.write(b"busy")
            locked_handle.flush()

            # 1) Verify dry-run deletes nothing
            with mock.patch.object(sys, "_MEIPASS", str(fake_mei), create=True):
                dry_report = temp_cleaner.clean_temp_directories(
                    logger=self.logger,
                    dry_run=True,
                    targets=[("Sandbox Temp", sandbox_temp)],
                    allow_custom_sandbox=True,
                )
            self.assertEqual(dry_report.total_files_deleted, 3)  # a.tmp, b.tmp, locked.tmp (dry-run doesn't unlink)
            self.assertTrue((sandbox_temp / "a.tmp").exists())
            self.assertTrue((nested / "b.tmp").exists())

            # 2) Run real cleanup in sandbox
            with mock.patch.object(sys, "_MEIPASS", str(fake_mei), create=True):
                report = temp_cleaner.clean_temp_directories(
                    logger=self.logger,
                    dry_run=False,
                    targets=[("Sandbox Temp", sandbox_temp)],
                    allow_custom_sandbox=True,
                )

            # Safe temp files & empty folder removed
            self.assertFalse((sandbox_temp / "a.tmp").exists())
            self.assertFalse(nested.exists())
            self.assertEqual(report.total_files_deleted, 2)
            self.assertEqual(report.total_dirs_deleted, 1)
            self.assertEqual(report.total_bytes_freed, 3072)

            # Locked file skipped safely
            self.assertTrue(locked_file.exists())

            # _MEIPASS untouched
            self.assertTrue((fake_mei / "python314.dll").exists())

            # Personal file behind junction 100% untouched!
            self.assertTrue(precious_file.exists())
            self.assertEqual(precious_file.read_text(encoding="utf-8"), "DO NOT DELETE")

            # Skipped items logged
            self.assertGreaterEqual(report.total_skipped, 3)  # locked file + junction + _MEIPASS


class TestCountdownAndShutdown(unittest.TestCase):
    """Verify countdown ESC cancellation and shutdown execution."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.logger, self.log_path = kaboom_logger.setup_logger(Path(self.tmp.name))

    def tearDown(self) -> None:
        kaboom_logger.close_logger(self.logger)
        self.tmp.cleanup()

    def test_esc_cancels_countdown_immediately(self) -> None:
        polls = 0

        def fake_esc() -> str | None:
            nonlocal polls
            polls += 1
            return "ESC pressed" if polls >= 2 else None

        rendered: list[int] = []
        t0 = time.monotonic()
        result = shutdown.run_countdown(
            seconds=5,
            logger=self.logger,
            poll_interval=0.02,
            check_escape_fn=fake_esc,
            use_global_escape=False,
            render_fn=rendered.append,
        )
        elapsed = time.monotonic() - t0
        self.assertTrue(result.cancelled)
        self.assertEqual(result.reason, "ESC pressed")
        self.assertLess(elapsed, 1.0)
        self.assertIn(5, rendered)

    def test_countdown_completes_and_triggers_shutdown_callback(self) -> None:
        rendered: list[int] = []
        cd = shutdown.run_countdown(
            seconds=1,
            logger=self.logger,
            poll_interval=0.02,
            check_escape_fn=lambda: None,
            use_global_escape=False,
            render_fn=rendered.append,
        )
        self.assertFalse(cd.cancelled)
        self.assertEqual(rendered, [1])

        called = {"count": 0}

        def fake_shutdown() -> tuple[bool, str]:
            called["count"] += 1
            return True, "mocked shutdown"

        # Dry-run never triggers shutdown
        ok_dry, _ = shutdown.execute_shutdown(self.logger, dry_run=True, shutdown_fn=fake_shutdown)
        self.assertTrue(ok_dry)
        self.assertEqual(called["count"], 0)

        # No-shutdown never triggers shutdown
        ok_no, _ = shutdown.execute_shutdown(self.logger, no_shutdown=True, shutdown_fn=fake_shutdown)
        self.assertTrue(ok_no)
        self.assertEqual(called["count"], 0)

        # Live mode triggers shutdown
        ok_live, detail = shutdown.execute_shutdown(self.logger, dry_run=False, shutdown_fn=fake_shutdown)
        self.assertTrue(ok_live)
        self.assertEqual(detail, "mocked shutdown")
        self.assertEqual(called["count"], 1)


class TestLightweightLogger(unittest.TestCase):
    """Verify lightweight rotating log creation and entries."""

    def test_logger_writes_and_keeps_rotation_configured(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            log_dir = Path(tmpdir) / "logs"
            log, log_path = kaboom_logger.setup_logger(log_dir)
            try:
                log.info("CLOSED: notepad.exe (PID 1234) via graceful (WM_CLOSE)")
                log.warning("SKIPPED: explorer.exe (PID 1000) - essential Windows process")
                log.info("  CLEANUP SKIPPED: C:\\Temp\\busy.tmp - locked/inaccessible file")
            finally:
                kaboom_logger.close_logger(log)

            self.assertTrue(log_path.exists())
            content = log_path.read_text(encoding="utf-8")
            self.assertIn("CLOSED: notepad.exe", content)
            self.assertIn("SKIPPED: explorer.exe", content)
            self.assertIn("CLEANUP SKIPPED", content)
            self.assertLess(log_path.stat().st_size, kaboom_logger.DEFAULT_MAX_BYTES)


if __name__ == "__main__":
    unittest.main(verbosity=2)
