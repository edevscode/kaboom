"""Unit tests for KABOOM - Remote (Telegram Bot phone remote control).

100% offline and non-destructive: uses fake Telegram clients, mocked urllib/winreg,
and temporary directories. Never performs real network calls, registry edits, app
closures, or Windows shutdowns.
"""

from __future__ import annotations

import http.client
import io
import json
import logging
from pathlib import Path
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Optional
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from kaboom import app_manager, winapi  # noqa: E402
from kaboom.remote import autostart, config as cfg_mod, controller as ctrl_mod, main as remote_main, telegram as tg_mod  # noqa: E402
from kaboom.shared import snapshot as snap_mod  # noqa: E402
from kaboom.temp_cleaner import TempCleanupReport  # noqa: E402
from kaboom.wakeup import restorer as restorer_mod  # noqa: E402
from kaboom.wakeup.restorer import RestoreItemResult, RestoreReport  # noqa: E402


FAKE_TOKEN = "123456789:AAFakeTestTokenForKaboomRemote123456"
OWNER_UID = 900001
OWNER_CID = 900001


class FakeTelegramClient:
    """In-memory mock TelegramClient capturing all outbound calls cleanly."""

    def __init__(self, queued_updates: Optional[list[list[dict[str, Any]]]] = None) -> None:
        self._queued = list(queued_updates or [])
        self.get_updates_calls: list[dict[str, Any]] = []
        self.sent_messages: list[dict[str, Any]] = []
        self.edited_messages: list[dict[str, Any]] = []
        self.answered_callbacks: list[dict[str, Any]] = []
        self.commands_set: list[list[dict[str, str]]] = []
        self._next_msg_id = 100

    def get_me(self, timeout: float = 10.0) -> dict[str, Any]:
        return {"id": 123456789, "is_bot": True, "username": "kaboom_test_bot"}

    def get_updates(
        self,
        offset: Optional[int] = None,
        timeout: int = 25,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        self.get_updates_calls.append({"offset": offset, "timeout": timeout, "limit": limit})
        if self._queued:
            return self._queued.pop(0)
        return []

    def send_message(
        self,
        chat_id: int,
        text: str,
        reply_markup: Optional[dict[str, Any]] = None,
        timeout: float = 12.0,
    ) -> Optional[int]:
        self._next_msg_id += 1
        self.sent_messages.append(
            {"chat_id": chat_id, "text": text, "reply_markup": reply_markup, "message_id": self._next_msg_id}
        )
        return self._next_msg_id

    def edit_message_text(
        self,
        chat_id: int,
        message_id: int,
        text: str,
        reply_markup: Optional[dict[str, Any]] = None,
        timeout: float = 12.0,
    ) -> bool:
        self.edited_messages.append(
            {"chat_id": chat_id, "message_id": message_id, "text": text, "reply_markup": reply_markup}
        )
        return True

    def answer_callback_query(
        self,
        callback_query_id: str,
        text: str = "",
        show_alert: bool = False,
        timeout: float = 8.0,
    ) -> None:
        self.answered_callbacks.append(
            {"callback_query_id": callback_query_id, "text": text, "show_alert": show_alert}
        )

    def set_my_commands(self, commands: list[dict[str, str]], timeout: float = 10.0) -> None:
        self.commands_set.append(commands)

    def set_chat_menu_button(
        self,
        chat_id: int,
        text: str,
        web_app_url: str,
        timeout: float = 10.0,
    ) -> None:
        if not hasattr(self, "menu_buttons"):
            self.menu_buttons: list[dict[str, Any]] = []
        self.menu_buttons.append({"chat_id": chat_id, "text": text, "web_app_url": web_app_url})

    def clear_chat_menu_button(self, chat_id: int, timeout: float = 10.0) -> None:
        if not hasattr(self, "menu_buttons"):
            self.menu_buttons = []
        self.menu_buttons.append({"chat_id": chat_id, "cleared": True})


class FakeWinReg:
    """In-memory winreg double for deterministic autostart tests."""

    HKEY_CURRENT_USER = 1
    KEY_SET_VALUE = 2
    KEY_READ = 3
    REG_SZ = 1

    def __init__(self) -> None:
        self.store: dict[tuple[int, str], dict[str, str]] = {}

    class _KeyCtx:
        def __init__(self, key_tuple: tuple[int, str]) -> None:
            self.key_tuple = key_tuple

        def __enter__(self) -> tuple[int, str]:
            return self.key_tuple

        def __exit__(self, *args: object) -> None:
            return None

    def CreateKeyEx(self, root: int, subkey: str, reserved: int, access: int) -> _KeyCtx:
        self.store.setdefault((root, subkey), {})
        return self._KeyCtx((root, subkey))

    def OpenKey(self, root: int, subkey: str, reserved: int, access: int) -> _KeyCtx:
        if (root, subkey) not in self.store:
            raise FileNotFoundError(subkey)
        return self._KeyCtx((root, subkey))

    def SetValueEx(self, key: tuple[int, str], name: str, reserved: int, reg_type: int, value: str) -> None:
        self.store.setdefault(key, {})[name] = value

    def QueryValueEx(self, key: tuple[int, str], name: str) -> tuple[str, int]:
        bucket = self.store.get(key, {})
        if name not in bucket:
            raise FileNotFoundError(name)
        return bucket[name], self.REG_SZ

    def DeleteValue(self, key: tuple[int, str], name: str) -> None:
        bucket = self.store.get(key, {})
        if name not in bucket:
            raise FileNotFoundError(name)
        del bucket[name]


def _make_callback_update(
    data: str,
    user_id: int = OWNER_UID,
    chat_id: int = OWNER_CID,
    chat_type: str = "private",
    message_id: int = 55,
    update_id: int = 1,
) -> dict[str, Any]:
    return {
        "update_id": update_id,
        "callback_query": {
            "id": f"cb_{update_id}",
            "from": {"id": user_id, "username": "owner"},
            "data": data,
            "message": {
                "message_id": message_id,
                "chat": {"id": chat_id, "type": chat_type},
            },
        },
    }


def _make_message_update(
    text: str,
    user_id: int = OWNER_UID,
    chat_id: int = OWNER_CID,
    chat_type: str = "private",
    update_id: int = 1,
) -> dict[str, Any]:
    return {
        "update_id": update_id,
        "message": {
            "message_id": 10 + update_id,
            "from": {"id": user_id, "username": "owner"},
            "chat": {"id": chat_id, "type": chat_type},
            "text": text,
        },
    }


class TestRemoteConfigAndClient(unittest.TestCase):
    def test_token_format_and_redaction(self) -> None:
        self.assertTrue(cfg_mod.is_valid_bot_token_format(FAKE_TOKEN))
        self.assertFalse(cfg_mod.is_valid_bot_token_format("not-a-token"))
        self.assertFalse(cfg_mod.is_valid_bot_token_format("123:short"))

        leaked = f"GET https://api.telegram.org/bot{FAKE_TOKEN}/getUpdates failed"
        scrubbed = cfg_mod.redact_token(leaked, FAKE_TOKEN)
        self.assertNotIn(FAKE_TOKEN, scrubbed)
        self.assertIn("REDACTED", scrubbed)

        # Regex fallback catches even unknown tokens in URLs
        other_leaked = "https://api.telegram.org/bot99887766:AAAnotherSecretToken998877/sendMessage"
        self.assertNotIn("AAAnotherSecretToken998877", cfg_mod.redact_token(other_leaked, ""))

    def test_atomic_save_and_load_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "remote_config.json"
            cfg = cfg_mod.RemoteConfig(
                bot_token=FAKE_TOKEN,
                authorized_user_id=OWNER_UID,
                authorized_chat_id=OWNER_CID,
                bot_username="kaboom_test_bot",
                notify_on_startup=True,
                rest_well_countdown=5,
            )
            saved = cfg_mod.save_remote_config_atomic(cfg, config_path=path)
            self.assertEqual(saved, path)
            self.assertEqual([p.name for p in Path(tmp).iterdir()], ["remote_config.json"])

            loaded, loaded_path = cfg_mod.load_remote_config(config_path=path)
            self.assertEqual(loaded_path, path)
            self.assertEqual(loaded.bot_token, FAKE_TOKEN)
            self.assertEqual(loaded.authorized_user_id, OWNER_UID)
            self.assertEqual(loaded.authorized_chat_id, OWNER_CID)
            self.assertEqual(loaded.bot_username, "kaboom_test_bot")

    def test_config_validation_rejects_bad_fields(self) -> None:
        base = {
            "schema_version": 1,
            "bot_token": FAKE_TOKEN,
            "authorized_user_id": OWNER_UID,
            "authorized_chat_id": OWNER_CID,
        }
        for bad_patch in [
            {"schema_version": 99},
            {"bot_token": "bad"},
            {"authorized_user_id": -1},
            {"authorized_user_id": True},
            {"authorized_chat_id": -100123456},  # negative group chat ID rejected
        ]:
            payload = dict(base)
            payload.update(bad_patch)
            with self.assertRaises(cfg_mod.RemoteConfigError):
                cfg_mod.validate_remote_config_dict(payload)

    def test_telegram_client_keep_alive_retry_and_token_redaction(self) -> None:
        created_conns: list[Any] = []

        class _FakeResp:
            def __init__(self, status: int, body: dict[str, Any], reason: str = "OK") -> None:
                self.status = status
                self.reason = reason
                self._raw = json.dumps(body).encode("utf-8")

            def read(self) -> bytes:
                return self._raw

            def getheader(self, name: str, default: Optional[str] = None) -> Optional[str]:
                return "keep-alive" if name.lower() == "connection" else default

        class _FakeSock:
            def setsockopt(self, *args: object) -> None:
                pass

            def settimeout(self, t: float) -> None:
                pass

        # 1) Keep-Alive reuse + auto-reconnect on RemoteDisconnected
        scripted_responses: list[Any] = [
            _FakeResp(200, {"ok": True, "result": {"username": "bot1"}}),
            _FakeResp(200, {"ok": True, "result": {"message_id": 11}}),
            http.client.RemoteDisconnected("stale keep-alive closed"),
            _FakeResp(200, {"ok": True, "result": {"message_id": 12}}),
        ]

        class _FakeConn:
            def __init__(self, host: str, port: int, timeout: float, ctx: ssl.SSLContext) -> None:
                self.sock: Optional[_FakeSock] = None
                self.timeout = timeout
                created_conns.append(self)

            def connect(self) -> None:
                self.sock = _FakeSock()

            def request(self, method: str, path: str, body: bytes, headers: dict[str, str]) -> None:
                self._next = scripted_responses.pop(0)
                if isinstance(self._next, Exception):
                    raise self._next

            def getresponse(self) -> _FakeResp:
                return self._next

            def close(self) -> None:
                self.sock = None

        client = tg_mod.TelegramClient(FAKE_TOKEN, connection_factory=_FakeConn)
        self.assertEqual(client.get_me()["username"], "bot1")
        self.assertEqual(client.send_message(OWNER_CID, "hi"), 11)
        # First two calls reused the SAME persistent Keep-Alive connection!
        self.assertEqual(len(created_conns), 1)
        # Third call hits RemoteDisconnected and transparently reconnects & succeeds
        self.assertEqual(client.send_message(OWNER_CID, "hi2"), 12)
        self.assertEqual(len(created_conns), 2)
        client.close()

        # 2) HTTP 401 error scrubs bot token
        scripted_responses.append(
            _FakeResp(401, {"ok": False, "description": f"Unauthorized for {FAKE_TOKEN}"}, reason="Unauthorized")
        )
        client_err = tg_mod.TelegramClient(FAKE_TOKEN, connection_factory=_FakeConn)
        with self.assertRaises(tg_mod.TelegramAPIError) as ctx:
            client_err.get_me()
        self.assertEqual(ctx.exception.status_code, 401)
        self.assertNotIn(FAKE_TOKEN, str(ctx.exception))

        # 3) Network error scrubs bot token even after retries
        class _FailConn(_FakeConn):
            def connect(self) -> None:
                raise TimeoutError(f"timed out at /bot{FAKE_TOKEN}/getUpdates")

        client_fail = tg_mod.TelegramClient(FAKE_TOKEN, connection_factory=_FailConn)
        with mock.patch("time.sleep", return_value=None):
            with self.assertRaises(tg_mod.TelegramAPIError) as ctx2:
                client_fail.get_updates(timeout=1)
        self.assertNotIn(FAKE_TOKEN, str(ctx2.exception))

    def test_edit_message_not_modified_is_benign(self) -> None:
        class _NotModConn:
            def __init__(self, *args: object) -> None:
                self.sock: Optional[object] = None
                self.timeout = 10.0

            def connect(self) -> None:
                self.sock = mock.Mock()

            def request(self, *args: object, **kwargs: object) -> None:
                pass

            def getresponse(self) -> Any:
                resp = mock.Mock()
                resp.status = 400
                resp.reason = "Bad Request"
                resp.read.return_value = json.dumps(
                    {"ok": False, "description": "Bad Request: message is not modified"}
                ).encode("utf-8")
                resp.getheader.return_value = "keep-alive"
                return resp

            def close(self) -> None:
                self.sock = None

        client = tg_mod.TelegramClient(FAKE_TOKEN, connection_factory=_NotModConn)
        self.assertTrue(client.edit_message_text(OWNER_CID, 1, "same text"))


class TestRemoteController(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.snapshot_path = self.tmp_dir / "workspace_snapshot.json"
        self.logger = logging.getLogger(f"kaboom.test.remote.{id(self)}")
        self.logger.handlers.clear()
        self.logger.addHandler(logging.NullHandler())
        self.cfg = cfg_mod.RemoteConfig(
            bot_token=FAKE_TOKEN,
            authorized_user_id=OWNER_UID,
            authorized_chat_id=OWNER_CID,
            bot_username="kaboom_test_bot",
            notify_on_startup=True,
            rest_well_countdown=0,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_strict_single_owner_private_chat_authorization(self) -> None:
        client = FakeTelegramClient()
        ctrl = ctrl_mod.KaboomRemoteController(
            config=self.cfg,
            client=client,  # type: ignore[arg-type]
            logger=self.logger,
            snapshot_path=self.snapshot_path,
            log_dir=self.tmp_dir,
            use_global_escape=False,
            hostname="TEST-PC",
        )

        # Unauthorized: wrong user, wrong chat, group chat, supergroup
        for bad_upd in [
            _make_message_update("/menu", user_id=999999, chat_id=OWNER_CID, chat_type="private"),
            _make_message_update("/menu", user_id=OWNER_UID, chat_id=999999, chat_type="private"),
            _make_message_update("/menu", user_id=OWNER_UID, chat_id=OWNER_CID, chat_type="group"),
            _make_callback_update("prompt_rest_well", user_id=999999, chat_id=OWNER_CID, chat_type="private"),
            _make_callback_update("run_wake_up", user_id=OWNER_UID, chat_id=-1001, chat_type="supergroup"),
        ]:
            self.assertFalse(ctrl.is_authorized(bad_upd))
            ctrl.handle_update(bad_upd)

        self.assertEqual(client.sent_messages, [])
        self.assertEqual(client.edited_messages, [])
        self.assertEqual(client.answered_callbacks, [])

        # Authorized private DM succeeds
        ok_upd = _make_message_update("/menu", user_id=OWNER_UID, chat_id=OWNER_CID, chat_type="private")
        self.assertTrue(ctrl.is_authorized(ok_upd))
        ctrl.handle_update(ok_upd)
        self.assertEqual(len(client.sent_messages), 1)
        self.assertIn("TEST-PC", client.sent_messages[0]["text"])

    def test_whitespace_only_message_handled_safely(self) -> None:
        client = FakeTelegramClient()
        ctrl = ctrl_mod.KaboomRemoteController(
            config=self.cfg,
            client=client,  # type: ignore[arg-type]
            logger=self.logger,
            snapshot_path=self.snapshot_path,
            log_dir=self.tmp_dir,
            use_global_escape=False,
        )
        ctrl.handle_update(_make_message_update("    "))
        self.assertEqual(client.sent_messages, [])

    def test_flush_stale_offline_updates_on_startup(self) -> None:
        client = FakeTelegramClient(
            queued_updates=[
                [
                    _make_callback_update("confirm_rw:stale", update_id=41),
                    _make_message_update("/status", update_id=42),
                ]
            ]
        )
        ctrl = ctrl_mod.KaboomRemoteController(
            config=self.cfg,
            client=client,  # type: ignore[arg-type]
            logger=self.logger,
            snapshot_path=self.snapshot_path,
            log_dir=self.tmp_dir,
            use_global_escape=False,
            hostname="TEST-PC",
        )
        next_offset = ctrl.flush_pending_updates()
        self.assertEqual(next_offset, 43)
        self.assertEqual(client.get_updates_calls[0]["offset"], -1)
        self.assertEqual(client.get_updates_calls[0]["timeout"], 0)

    def test_rest_well_confirmation_nonce_expiry_and_single_use(self) -> None:
        client = FakeTelegramClient()
        shutdown_called = mock.Mock(return_value=(True, "mock"))
        ctrl = ctrl_mod.KaboomRemoteController(
            config=self.cfg,
            client=client,  # type: ignore[arg-type]
            logger=self.logger,
            snapshot_path=self.snapshot_path,
            log_dir=self.tmp_dir,
            shutdown_fn=shutdown_called,
            use_global_escape=False,
            hostname="TEST-PC",
        )

        # Prompt Rest Well -> emits confirmation button with nonce
        ctrl.handle_update(_make_callback_update("prompt_rest_well", update_id=1))
        self.assertEqual(len(client.edited_messages), 1)
        kb = client.edited_messages[0]["reply_markup"]["inline_keyboard"]
        confirm_cb = kb[0][0]["callback_data"]
        self.assertTrue(confirm_cb.startswith("confirm_rw:"))

        # Wrong nonce is rejected AND invalidates pending nonce
        ctrl.handle_update(_make_callback_update("confirm_rw:wrongnonce", update_id=2))
        shutdown_called.assert_not_called()
        self.assertTrue(client.answered_callbacks[-1]["show_alert"])

        # Replaying original nonce after invalidation also fails
        ctrl.handle_update(_make_callback_update(confirm_cb, update_id=3))
        shutdown_called.assert_not_called()

        # Expired nonce fails cleanly
        ctrl.handle_update(_make_callback_update("prompt_rest_well", update_id=4))
        expired_cb = client.edited_messages[-1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        ctrl._pending_confirm_expires = time.monotonic() - 1.0
        ctrl.handle_update(_make_callback_update(expired_cb, update_id=5))
        shutdown_called.assert_not_called()

    def test_rest_well_live_cancel_prevents_shutdown(self) -> None:
        client = FakeTelegramClient()
        shutdown_called = mock.Mock(return_value=(True, "mock"))
        self.cfg.rest_well_countdown = 5
        ctrl = ctrl_mod.KaboomRemoteController(
            config=self.cfg,
            client=client,  # type: ignore[arg-type]
            logger=self.logger,
            snapshot_path=self.snapshot_path,
            log_dir=self.tmp_dir,
            shutdown_fn=shutdown_called,
            use_global_escape=False,
            hostname="TEST-PC",
        )

        countdown_entered = threading.Event()
        real_edit = client.edit_message_text

        def watching_edit(chat_id: int, message_id: int, text: str, reply_markup: Any = None, timeout: float = 12.0) -> bool:
            res = real_edit(chat_id, message_id, text, reply_markup=reply_markup, timeout=timeout)
            if "Shutting down TEST-PC in" in text:
                countdown_entered.set()
            return res

        client.edit_message_text = watching_edit  # type: ignore[method-assign]

        empty_report = app_manager.AppCleanupReport()
        empty_temp = TempCleanupReport()

        with (
            mock.patch.object(ctrl_mod, "discover_user_applications", return_value=([], [], [])),
            mock.patch.object(ctrl_mod, "close_user_applications", return_value=empty_report),
            mock.patch.object(ctrl_mod, "clean_temp_directories", return_value=empty_temp),
        ):
            ctrl.handle_update(_make_callback_update("prompt_rest_well", update_id=10))
            confirm_cb = client.edited_messages[-1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
            ctrl.handle_update(_make_callback_update(confirm_cb, update_id=11))

            self.assertTrue(countdown_entered.wait(timeout=3.0), "Countdown never started")
            ctrl.handle_update(_make_callback_update("cancel_shutdown", update_id=12))
            ctrl.wait_for_worker(timeout=5.0)

        shutdown_called.assert_not_called()
        final_text = client.edited_messages[-1]["text"]
        self.assertIn("Shutdown cancelled", final_text)
        self.assertIn("TEST-PC stays ON", final_text)

    def test_rest_well_confirmed_completes_and_invokes_shutdown_fn(self) -> None:
        client = FakeTelegramClient()
        shutdown_called = mock.Mock(return_value=(True, "mock shutdown"))
        self.cfg.rest_well_countdown = 0
        ctrl = ctrl_mod.KaboomRemoteController(
            config=self.cfg,
            client=client,  # type: ignore[arg-type]
            logger=self.logger,
            snapshot_path=self.snapshot_path,
            log_dir=self.tmp_dir,
            shutdown_fn=shutdown_called,
            use_global_escape=False,
            hostname="TEST-PC",
        )

        with (
            mock.patch.object(ctrl_mod, "discover_user_applications", return_value=([], [], [])),
            mock.patch.object(ctrl_mod, "close_user_applications", return_value=app_manager.AppCleanupReport()),
            mock.patch.object(ctrl_mod, "clean_temp_directories", return_value=TempCleanupReport()),
        ):
            ctrl.handle_update(_make_callback_update("prompt_rest_well", update_id=14))
            confirm_cb = client.edited_messages[-1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
            ctrl.handle_update(_make_callback_update(confirm_cb, update_id=15))
            ctrl.wait_for_worker(timeout=5.0)

        shutdown_called.assert_called_once()
        self.assertTrue(self.snapshot_path.is_file())
        self.assertIn("Shutting down TEST-PC now", client.edited_messages[-1]["text"])

    def test_run_forever_flushes_notifies_and_stops_cleanly(self) -> None:
        stop_event = threading.Event()
        client = FakeTelegramClient(
            queued_updates=[
                [_make_message_update("/status", update_id=99)],  # stale offline update -> flushed
                [],  # first live poll -> stops cleanly
            ]
        )
        orig_get_updates = client.get_updates

        def stopping_get_updates(offset: Optional[int] = None, timeout: int = 25, limit: int = 20) -> list[dict[str, Any]]:
            res = orig_get_updates(offset=offset, timeout=timeout, limit=limit)
            if len(client.get_updates_calls) >= 2:
                stop_event.set()
            return res

        client.get_updates = stopping_get_updates  # type: ignore[method-assign]

        ctrl = ctrl_mod.KaboomRemoteController(
            config=self.cfg,
            client=client,  # type: ignore[arg-type]
            logger=self.logger,
            snapshot_path=self.snapshot_path,
            log_dir=self.tmp_dir,
            use_global_escape=False,
            hostname="TEST-PC",
        )
        ctrl.run_forever(stop_event=stop_event)

        # First call flushed offline updates with offset=-1; second live call started at 100
        self.assertEqual(client.get_updates_calls[0]["offset"], -1)
        self.assertEqual(client.get_updates_calls[1]["offset"], 100)
        # Startup online ping sent once with inline keyboard
        self.assertEqual(len(client.sent_messages), 1)
        self.assertIn("TEST-PC is online!", client.sent_messages[0]["text"])
        self.assertIsNotNone(client.sent_messages[0]["reply_markup"])

        # When startup_hook fails to provide a WebApp URL, stale Telegram chat menu button is cleared
        stop_ev2 = threading.Event()
        client2 = FakeTelegramClient(queued_updates=[[]])
        orig2 = client2.get_updates
        def stop2(offset: Optional[int] = None, timeout: int = 25, limit: int = 20) -> list[dict[str, Any]]:
            res = orig2(offset=offset, timeout=timeout, limit=limit)
            stop_ev2.set()
            return res
        client2.get_updates = stop2  # type: ignore[method-assign]
        ctrl2 = ctrl_mod.KaboomRemoteController(
            config=self.cfg,
            client=client2,  # type: ignore[arg-type]
            logger=self.logger,
            snapshot_path=self.snapshot_path,
            log_dir=self.tmp_dir,
            use_global_escape=False,
            hostname="TEST-PC",
            startup_hook=lambda: None,
        )
        ctrl2.run_forever(stop_event=stop_ev2)
        self.assertEqual(client2.menu_buttons, [{"chat_id": self.cfg.authorized_chat_id, "cleared": True}])
        self.assertIs(remote_main.threading, threading)

    def test_wake_up_and_dry_run_never_leak_browser_urls(self) -> None:
        secret_url = "https://private.example.com/internal-dashboard"
        snap = snap_mod.WorkspaceSnapshot(
            created_at="2026-12-04T08:00:00+08:00",
            snapshot_id="test-snap-1",
            applications=[
                snap_mod.AppSnapshotEntry(
                    name="chrome.exe",
                    exe_path=r"C:\Program Files\Google\Chrome\Application\chrome.exe",
                    safe_args=["--restore-last-session"],
                    is_browser=True,
                    browser=snap_mod.BrowserSnapshotInfo(
                        family="chromium",
                        mechanism="chromium_restore_flag",
                        captured_windows=[
                            snap_mod.BrowserWindowSession(
                                profile_dir="Default",
                                tabs=[secret_url],
                            )
                        ],
                    ),
                )
            ],
        )
        snap_mod.save_snapshot_atomic(snap, snapshot_path=self.snapshot_path)

        fake_report = RestoreReport(
            snapshot_path=self.snapshot_path,
            snapshot_created_at=snap.created_at,
            items=[
                RestoreItemResult(
                    name="chrome.exe",
                    exe_path=r"C:\Program Files\Google\Chrome\Application\chrome.exe",
                    status="planned",
                    detail="dry-run: hybrid recovery (1 window, 1 tab)",
                )
            ],
        )

        client = FakeTelegramClient()
        ctrl = ctrl_mod.KaboomRemoteController(
            config=self.cfg,
            client=client,  # type: ignore[arg-type]
            logger=self.logger,
            snapshot_path=self.snapshot_path,
            log_dir=self.tmp_dir,
            use_global_escape=False,
            hostname="TEST-PC",
        )

        with mock.patch.object(ctrl_mod, "restore_workspace", return_value=fake_report):
            ctrl.handle_update(_make_callback_update("run_dry_run", update_id=20))
            ctrl.wait_for_worker(timeout=5.0)

        all_outbound = [m["text"] for m in client.sent_messages + client.edited_messages]
        combined = "\n".join(all_outbound)
        self.assertIn("Dry Run Preview", combined)
        self.assertIn("chrome.exe", combined)
        self.assertNotIn("private.example.com", combined)
        self.assertNotIn("http://", combined)
        self.assertNotIn("https://", combined)

        # Status also reports tab count only, never URLs
        status_text = ctrl.build_status_text()
        self.assertIn("1 browser tab(s) captured", status_text)
        self.assertNotIn("private.example.com", status_text)

    def test_dry_run_submenu_and_rest_well_preview_privacy(self) -> None:
        client = FakeTelegramClient()
        ctrl = ctrl_mod.KaboomRemoteController(
            config=self.cfg,
            client=client,  # type: ignore[arg-type]
            logger=self.logger,
            snapshot_path=self.snapshot_path,
            log_dir=self.tmp_dir,
            use_global_escape=False,
            hostname="TEST-PC",
        )

        # Opening Dry Run submenu offers Rest Well, Wake Up, and Restart previews + Back
        ctrl.handle_update(_make_callback_update("prompt_dry_run", update_id=25))
        kb = client.edited_messages[-1]["reply_markup"]["inline_keyboard"]
        self.assertEqual(kb[0][0]["callback_data"], "run_dry_run_rest_well")
        self.assertEqual(kb[0][1]["callback_data"], "run_dry_run_wake_up")
        self.assertEqual(kb[1][0]["callback_data"], "run_dry_run_restart")
        self.assertEqual(kb[2][0]["callback_data"], "back_to_menu")

        # Back returns cleanly to main keyboard
        ctrl.handle_update(_make_callback_update("back_to_menu", update_id=26))
        self.assertEqual(client.edited_messages[-1]["reply_markup"], ctrl_mod.build_main_keyboard())

        # Rest Well preview runs strictly dry_run=True and NEVER leaks raw window titles
        secret_title = "*SecretSalarySheet.xlsx - Excel"
        fake_win = winapi.WindowInfo(
            hwnd=1, pid=4242, title=secret_title, class_name="XLMAIN",
            is_visible=True, is_enabled=True, owner_hwnd=0, is_cloaked=False, ex_style=0,
        )
        fake_target = app_manager.AppTarget(
            pid=4242,
            name="excel.exe",
            exe_path=r"C:\Office\excel.exe",
            windows=[fake_win],
            is_unsaved_sensitive=True,
            dirty_titles=[secret_title],
        )

        with (
            mock.patch.object(ctrl_mod, "discover_user_applications", return_value=([fake_target], [], [])),
            mock.patch.object(ctrl_mod, "close_user_applications", return_value=app_manager.AppCleanupReport()) as mock_close,
            mock.patch.object(ctrl_mod, "clean_temp_directories", return_value=TempCleanupReport()) as mock_temp,
        ):
            ctrl.handle_update(_make_callback_update("run_dry_run_rest_well", update_id=27))
            ctrl.wait_for_worker(timeout=5.0)

        self.assertTrue(mock_close.call_args.kwargs["dry_run"])
        self.assertTrue(mock_temp.call_args.kwargs["dry_run"])
        final_text = client.edited_messages[-1]["text"]
        self.assertIn("Rest Well Dry Run Preview", final_text)
        self.assertIn("excel.exe", final_text)
        self.assertIn("Unsaved-work marker detected", final_text)
        self.assertNotIn("SecretSalarySheet", final_text)

    def test_busy_action_mutual_exclusion(self) -> None:
        client = FakeTelegramClient()
        ctrl = ctrl_mod.KaboomRemoteController(
            config=self.cfg,
            client=client,  # type: ignore[arg-type]
            logger=self.logger,
            snapshot_path=self.snapshot_path,
            log_dir=self.tmp_dir,
            use_global_escape=False,
        )
        ctrl._busy_action = "Wake Up"
        ctrl.handle_update(_make_callback_update("prompt_rest_well", update_id=30))
        self.assertTrue(client.answered_callbacks[-1]["show_alert"])
        self.assertIn("Busy running Wake Up", client.answered_callbacks[-1]["text"])


class TestPairingAutostartAndProtection(unittest.TestCase):
    def test_pairing_rejects_group_and_wrong_code_accepts_private(self) -> None:
        code = "482910"
        client = FakeTelegramClient(
            queued_updates=[
                # Initial flush returns stale update 5
                [_make_message_update(f"/pair {code}", user_id=777, chat_id=777, chat_type="private", update_id=5)],
                # Poll 1: group message with exact code (must ignore!) + private wrong code (must ignore!)
                [
                    _make_message_update(f"/pair {code}", user_id=888, chat_id=-500, chat_type="group", update_id=6),
                    _make_message_update("/pair 000000", user_id=888, chat_id=888, chat_type="private", update_id=7),
                ],
                # Poll 2: genuine private match
                [_make_message_update(f"/pair {code}", user_id=OWNER_UID, chat_id=OWNER_CID, chat_type="private", update_id=8)],
            ]
        )
        result = remote_main.wait_for_pairing_code(
            client=client,  # type: ignore[arg-type]
            pairing_code=code,
            timeout_seconds=30.0,
            poll_timeout=1,
        )
        self.assertIsNotNone(result)
        assert result is not None
        uid, cid, name = result
        self.assertEqual(uid, OWNER_UID)
        self.assertEqual(cid, OWNER_CID)
        self.assertEqual(name, "owner")

    def test_pairing_accepts_bare_code(self) -> None:
        code = "913572"
        client = FakeTelegramClient(
            queued_updates=[
                [],
                [_make_message_update(code, user_id=OWNER_UID, chat_id=OWNER_CID, chat_type="private", update_id=1)],
            ]
        )
        result = remote_main.wait_for_pairing_code(
            client=client,  # type: ignore[arg-type]
            pairing_code=code,
            timeout_seconds=10.0,
            poll_timeout=1,
        )
        self.assertEqual(result, (OWNER_UID, OWNER_CID, "owner"))

    def test_autostart_task_scheduler_xml_install_query_and_uninstall(self) -> None:
        fake_reg = FakeWinReg()
        # Pre-seed legacy HKCU Run entry to verify Task Scheduler install removes duplicate
        fake_reg.SetValueEx(
            (fake_reg.HKEY_CURRENT_USER, autostart.RUN_KEY_PATH),
            autostart.AUTOSTART_VALUE_NAME,
            0,
            fake_reg.REG_SZ,
            '"C:\\Old\\KABOOM-Remote.exe" --background',
        )

        saved_xml: dict[str, str] = {}

        def fake_schtasks(args: list[str]) -> subprocess.CompletedProcess[str]:
            if args[0] == "/Create":
                xml_file = Path(args[args.index("/XML") + 1])
                saved_xml["xml"] = xml_file.read_bytes().decode("utf-16")
                return subprocess.CompletedProcess(args, 0, stdout="SUCCESS", stderr="")
            if args[0] == "/Query":
                if "xml" in saved_xml:
                    return subprocess.CompletedProcess(args, 0, stdout=saved_xml["xml"], stderr="")
                return subprocess.CompletedProcess(args, 1, stdout="", stderr="ERROR: not found")
            if args[0] == "/Delete":
                if saved_xml.pop("xml", None) is not None:
                    return subprocess.CompletedProcess(args, 0, stdout="SUCCESS", stderr="")
                return subprocess.CompletedProcess(args, 1, stdout="", stderr="ERROR: not found")
            return subprocess.CompletedProcess(args, 1, stdout="", stderr="unknown")

        status = autostart.install_autostart(
            executable=Path(r"C:\Tools\KABOOM-Remote.exe"),
            delay_seconds=45,
            runner=fake_schtasks,
            reg_module=fake_reg,
        )
        self.assertTrue(status.enabled)
        self.assertEqual(status.method, "task_scheduler")
        self.assertEqual(status.delay_seconds, 45)
        self.assertIn("--background", status.command)
        # Task Scheduler handles delay natively -> no redundant --startup-delay flag
        self.assertNotIn("--startup-delay", status.command)
        # Verify battery-safe, unlimited-runtime, headless, below-normal priority XML settings
        xml = saved_xml["xml"]
        self.assertIn("conhost.exe", xml.lower())
        self.assertIn("--headless", xml)
        self.assertIn("<Hidden>true</Hidden>", xml)
        self.assertIn("<Delay>PT45S</Delay>", xml)
        self.assertIn("<DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>", xml)
        self.assertIn("<StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>", xml)
        self.assertIn("<ExecutionTimeLimit>PT0S</ExecutionTimeLimit>", xml)
        self.assertIn("<Priority>7</Priority>", xml)
        self.assertIn("<RunLevel>LeastPrivilege</RunLevel>", xml)
        # Legacy registry entry must have been cleaned up automatically
        self.assertIsNone(autostart._get_registry_autostart(reg_module=fake_reg))

        queried = autostart.get_autostart_status(runner=fake_schtasks, reg_module=fake_reg)
        self.assertTrue(queried.enabled)
        self.assertEqual(queried.method, "task_scheduler")
        self.assertEqual(queried.delay_seconds, 45)

        self.assertTrue(autostart.uninstall_autostart(runner=fake_schtasks, reg_module=fake_reg))
        self.assertFalse(autostart.get_autostart_status(runner=fake_schtasks, reg_module=fake_reg).enabled)

    def test_autostart_falls_back_to_registry_with_delay_when_schtasks_denied(self) -> None:
        fake_reg = FakeWinReg()

        def failing_schtasks(args: list[str]) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(args, 1, stdout="", stderr="ERROR: Access is denied.")

        self.assertIsNone(autostart.get_autostart_command(runner=failing_schtasks, reg_module=fake_reg))
        self.assertFalse(autostart.uninstall_autostart(runner=failing_schtasks, reg_module=fake_reg))

        status = autostart.install_autostart(
            executable=Path(r"C:\Tools\KABOOM-Remote.exe"),
            delay_seconds=60,
            runner=failing_schtasks,
            reg_module=fake_reg,
        )
        self.assertTrue(status.enabled)
        self.assertEqual(status.method, "registry")
        self.assertEqual(status.delay_seconds, 60)
        self.assertIn("--background --startup-delay 60", status.command)

        queried = autostart.get_autostart_status(runner=failing_schtasks, reg_module=fake_reg)
        self.assertTrue(queried.enabled)
        self.assertEqual(queried.method, "registry")
        self.assertEqual(queried.delay_seconds, 60)
        self.assertTrue(autostart.uninstall_autostart(runner=failing_schtasks, reg_module=fake_reg))
        self.assertIsNone(autostart.get_autostart_command(runner=failing_schtasks, reg_module=fake_reg))

    def test_efficiency_mode_and_working_set_trim_and_normal_child_priority(self) -> None:
        # Real Win32 toggle must succeed safely and restore Normal priority afterwards
        try:
            self.assertTrue(winapi.set_efficiency_mode(True))
            self.assertTrue(winapi.trim_working_set())
        finally:
            self.assertTrue(winapi.set_efficiency_mode(False))

        # Restored child apps must ALWAYS launch with NORMAL_PRIORITY_CLASS
        with mock.patch.object(restorer_mod.subprocess, "Popen") as mock_popen:
            restorer_mod._default_launch(["notepad.exe"], None)
            mock_popen.assert_called_once()
            flags = mock_popen.call_args.kwargs["creationflags"]
            normal_prio = getattr(subprocess, "NORMAL_PRIORITY_CLASS", 0x00000020)
            self.assertTrue(flags & normal_prio)

    def test_kaboom_executables_are_protected_processes(self) -> None:
        self.assertIn("kaboom-remote.exe", app_manager.PROTECTED_PROCESS_NAMES)
        self.assertIn("kaboom-restwell.exe", app_manager.PROTECTED_PROCESS_NAMES)
        self.assertIn("kaboom-wakeup.exe", app_manager.PROTECTED_PROCESS_NAMES)


if __name__ == "__main__":
    unittest.main()
