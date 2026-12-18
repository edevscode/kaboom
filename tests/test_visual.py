"""Unit tests for KABOOM - Remote on-demand Live Visual Monitoring.

100% offline and non-destructive: tests pure-stdlib PNG encoding, DPI-scaled dimensions,
locked-screen detection, Telegram multipart photo upload/in-place edit, English/Taglish
visual-monitoring intents ("show while doing it"), and Live Screen controller flows.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
import ssl
import struct
import sys
import tempfile
from typing import Any, Optional
import unittest
from unittest import mock
import zlib

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from kaboom.remote import (  # noqa: E402
    config as cfg_mod,
    controller as ctrl_mod,
    intents as intent_mod,
    screen as screen_mod,
    telegram as tg_mod,
)
from kaboom.shared import snapshot as snap_mod  # noqa: E402
from kaboom.wakeup.restorer import RestoreReport  # noqa: E402


FAKE_BOT_TOKEN = "123456789:AAFakeTestTokenForKaboomVisual123456"
OWNER_UID = 900001
OWNER_CID = 900001


def _fake_frame(tag: int = 1) -> screen_mod.CapturedFrame:
    # Tiny valid 2x2 PNG
    bgra = bytes([10, 20, 30 + tag, 255] * 4)
    png = screen_mod.encode_bgra_to_png(bgra, width=2, height=2)
    return screen_mod.CapturedFrame(png_bytes=png, width=1280, height=720, source_width=1920, source_height=1080)


class FakeVisualTelegramClient:
    def __init__(self) -> None:
        self.sent_messages: list[dict[str, Any]] = []
        self.edited_messages: list[dict[str, Any]] = []
        self.sent_photos: list[dict[str, Any]] = []
        self.edited_photos: list[dict[str, Any]] = []
        self.answered_callbacks: list[dict[str, Any]] = []
        self._next_id = 800

    def send_message(self, chat_id: int, text: str, reply_markup: Any = None, timeout: float = 12.0) -> Optional[int]:
        self._next_id += 1
        self.sent_messages.append({"chat_id": chat_id, "text": text, "reply_markup": reply_markup, "message_id": self._next_id})
        return self._next_id

    def edit_message_text(self, chat_id: int, message_id: int, text: str, reply_markup: Any = None, timeout: float = 12.0) -> bool:
        self.edited_messages.append({"chat_id": chat_id, "message_id": message_id, "text": text, "reply_markup": reply_markup})
        return True

    def answer_callback_query(self, callback_query_id: str, text: str = "", show_alert: bool = False, timeout: float = 8.0) -> None:
        self.answered_callbacks.append({"id": callback_query_id, "text": text, "show_alert": show_alert})

    def send_photo(
        self,
        chat_id: int,
        photo_bytes: bytes,
        caption: str = "",
        reply_markup: Any = None,
        filename: str = "screen.png",
        timeout: float = 20.0,
    ) -> Optional[int]:
        self._next_id += 1
        self.sent_photos.append(
            {"chat_id": chat_id, "bytes": photo_bytes, "caption": caption, "reply_markup": reply_markup, "message_id": self._next_id}
        )
        return self._next_id

    def edit_message_media_photo(
        self,
        chat_id: int,
        message_id: int,
        photo_bytes: bytes,
        caption: str = "",
        reply_markup: Any = None,
        filename: str = "screen.png",
        timeout: float = 20.0,
    ) -> bool:
        self.edited_photos.append(
            {"chat_id": chat_id, "message_id": message_id, "bytes": photo_bytes, "caption": caption, "reply_markup": reply_markup}
        )
        return True


def _make_text_update(text: str, user_id: int = OWNER_UID, chat_id: int = OWNER_CID, update_id: int = 1) -> dict[str, Any]:
    return {
        "update_id": update_id,
        "message": {
            "message_id": 100 + update_id,
            "from": {"id": user_id, "username": "owner"},
            "chat": {"id": chat_id, "type": "private"},
            "text": text,
        },
    }


def _make_cb_update(
    data: str,
    user_id: int = OWNER_UID,
    chat_id: int = OWNER_CID,
    message_id: int = 801,
    has_photo: bool = False,
    update_id: int = 1,
) -> dict[str, Any]:
    msg: dict[str, Any] = {"message_id": message_id, "chat": {"id": chat_id, "type": "private"}}
    if has_photo:
        msg["photo"] = [{"file_id": "abc"}]
    return {
        "update_id": update_id,
        "callback_query": {
            "id": f"cb_{update_id}",
            "from": {"id": user_id, "username": "owner"},
            "data": data,
            "message": msg,
        },
    }


class TestScreenEncoderAndTelegramPhoto(unittest.TestCase):
    def test_png_encoder_produces_valid_rgb_png_and_black_frame_detection(self) -> None:
        # 2x2 BGRA: pixel (0,0) = B=10, G=20, R=30 -> RGB=(30,20,10)
        bgra = bytes([10, 20, 30, 255, 40, 50, 60, 255, 70, 80, 90, 255, 100, 110, 120, 255])
        png = screen_mod.encode_bgra_to_png(bgra, width=2, height=2)
        self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))
        # Verify IHDR width=2, height=2, color_type=2 (RGB)
        ihdr_len = struct.unpack(">I", png[8:12])[0]
        self.assertEqual(png[12:16], b"IHDR")
        w, h, depth, ctype = struct.unpack(">IIBB", png[16 : 16 + 10])
        self.assertEqual((w, h, depth, ctype, ihdr_len), (2, 2, 8, 2, 13))
        # Verify IDAT decompresses to expected RGB bytes with filter 0
        idat_offset = 8 + 4 + 4 + ihdr_len + 4
        idat_len = struct.unpack(">I", png[idat_offset : idat_offset + 4])[0]
        self.assertEqual(png[idat_offset + 4 : idat_offset + 8], b"IDAT")
        raw = zlib.decompress(png[idat_offset + 8 : idat_offset + 8 + idat_len])
        self.assertEqual(raw, bytes([0, 30, 20, 10, 60, 50, 40, 0, 90, 80, 70, 120, 110, 100]))

        self.assertFalse(screen_mod._is_frame_all_black(bgra))
        self.assertTrue(screen_mod._is_frame_all_black(bytes([0, 0, 0, 255] * 100)))

    def test_compute_scaled_dimensions_preserves_aspect_without_upscaling(self) -> None:
        self.assertEqual(screen_mod.compute_scaled_dimensions(1920, 1080, 1280), (1280, 720))
        self.assertEqual(screen_mod.compute_scaled_dimensions(2560, 1600, 1280), (1280, 800))
        self.assertEqual(screen_mod.compute_scaled_dimensions(800, 600, 1280), (800, 600))

    def test_telegram_client_send_photo_and_edit_media_multipart(self) -> None:
        sent_bodies: list[tuple[str, bytes]] = []

        class _FakeConn:
            def __init__(self, host: str, port: int, timeout: float, ctx: ssl.SSLContext) -> None:
                self.sock: Optional[object] = None
                self.timeout = timeout

            def connect(self) -> None:
                self.sock = mock.Mock()

            def request(self, method: str, path: str, body: bytes, headers: dict[str, str]) -> None:
                sent_bodies.append((path, body))

            def getresponse(self) -> Any:
                resp = mock.Mock()
                resp.status = 200
                resp.reason = "OK"
                resp.read.return_value = json.dumps({"ok": True, "result": {"message_id": 777}}).encode("utf-8")
                resp.getheader.return_value = "keep-alive"
                return resp

            def close(self) -> None:
                self.sock = None

        client = tg_mod.TelegramClient(FAKE_BOT_TOKEN, connection_factory=_FakeConn)
        msg_id = client.send_photo(OWNER_CID, b"\x89PNGFAKE", caption="hello")
        self.assertEqual(msg_id, 777)
        self.assertIn("/sendPhoto", sent_bodies[0][0])
        self.assertIn(b"\x89PNGFAKE", sent_bodies[0][1])

        ok = client.edit_message_media_photo(OWNER_CID, 777, b"\x89PNGFRAME2", caption="frame 2")
        self.assertTrue(ok)
        self.assertIn("/editMessageMedia", sent_bodies[1][0])
        self.assertIn(b"attach://photo", sent_bodies[1][1])
        self.assertIn(b"\x89PNGFRAME2", sent_bodies[1][1])
        client.close()


class TestVisualIntentsAndController(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.snapshot_path = self.tmp_dir / "workspace_snapshot.json"
        self.logger = logging.getLogger(f"kaboom.test.visual.{id(self)}")
        self.logger.handlers.clear()
        self.logger.addHandler(logging.NullHandler())
        self.cfg = cfg_mod.RemoteConfig(
            bot_token=FAKE_BOT_TOKEN,
            authorized_user_id=OWNER_UID,
            authorized_chat_id=OWNER_CID,
            bot_username="mykaboombot",
            rest_well_countdown=0,
        )
        self.parser = intent_mod.RuleBasedIntentParser(assistant_name="DeeDee")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_visual_monitoring_intents_and_inline_modifiers(self) -> None:
        # Standalone "show while doing it" / live / screenshot / stop
        p1 = self.parser.parse("DeeDee, can you show while doing it?")
        self.assertEqual(p1.primary_action, "visual_monitor_on")
        self.assertTrue(p1.visual_monitor)

        p2 = self.parser.parse("DeeDee, pakita mo habang ginagawa")
        self.assertEqual(p2.primary_action, "visual_monitor_on")
        self.assertTrue(p2.visual_monitor)

        p3 = self.parser.parse("DeeDee, stop live screen")
        self.assertEqual(p3.primary_action, "visual_monitor_off")
        self.assertFalse(p3.visual_monitor)

        p4 = self.parser.parse("DeeDee, wag na ipakita yung screen")
        self.assertEqual(p4.primary_action, "visual_monitor_off")
        self.assertFalse(p4.visual_monitor)

        self.assertEqual(self.parser.parse("DeeDee, live screen").primary_action, "live_screen")
        self.assertEqual(self.parser.parse("DeeDee, patingin ng screen").primary_action, "screenshot")

        # Combined command + inline "show while doing it" modifier
        p5 = self.parser.parse("DeeDee, wake up and show me while doing it")
        self.assertEqual(p5.primary_action, "wake_up")
        self.assertTrue(p5.visual_monitor)

        p6 = self.parser.parse("DeeDee, rest well, pakita habang ginagawa")
        self.assertEqual(p6.primary_action, "rest_well")
        self.assertTrue(p6.visual_monitor)

        # Combined command + inline "wag ipakita screen" must NOT hijack as cancel!
        p7 = self.parser.parse("DeeDee, wake up, wag mo na ipakita screen")
        self.assertEqual(p7.primary_action, "wake_up")
        self.assertFalse(p7.visual_monitor)

        # Safety check: real cancel still wins!
        self.assertEqual(self.parser.parse("DeeDee, wag mag shutdown").primary_action, "cancel")

    def test_live_screen_updates_single_message_in_place_without_spam(self) -> None:
        client = FakeVisualTelegramClient()
        counter = [0]

        def fake_capture() -> screen_mod.CapturedFrame:
            counter[0] += 1
            return _fake_frame(counter[0])

        ctrl = ctrl_mod.KaboomRemoteController(
            config=self.cfg,
            client=client,  # type: ignore[arg-type]
            logger=self.logger,
            snapshot_path=self.snapshot_path,
            log_dir=self.tmp_dir,
            use_global_escape=False,
            hostname="TEST-PC",
            capture_screen_fn=fake_capture,
            live_interval_seconds=0.05,
            live_max_frames=3,
        )

        ctrl.handle_update(_make_cb_update("start_live_screen", update_id=1))
        ctrl.wait_for_live_screen(timeout=3.0)

        # ONLY 1 photo sent to chat; remaining 2 frames edited IN-PLACE on the same message_id!
        self.assertEqual(len(client.sent_photos), 1)
        self.assertEqual(len(client.edited_photos), 2)
        first_id = client.sent_photos[0]["message_id"]
        self.assertTrue(all(e["message_id"] == first_id for e in client.edited_photos))
        self.assertIn("Live Screen paused", client.edited_photos[-1]["caption"])

    def test_wake_up_with_show_while_doing_it_starts_live_screen(self) -> None:
        snap = snap_mod.WorkspaceSnapshot(created_at="2026-12-18T12:00:00+08:00", snapshot_id="s1", applications=[])
        snap_mod.save_snapshot_atomic(snap, snapshot_path=self.snapshot_path)

        client = FakeVisualTelegramClient()
        ctrl = ctrl_mod.KaboomRemoteController(
            config=self.cfg,
            client=client,  # type: ignore[arg-type]
            logger=self.logger,
            snapshot_path=self.snapshot_path,
            log_dir=self.tmp_dir,
            use_global_escape=False,
            hostname="TEST-PC",
            capture_screen_fn=lambda: _fake_frame(1),
            live_interval_seconds=0.05,
            live_max_frames=2,
        )

        fake_report = RestoreReport(snapshot_path=self.snapshot_path, snapshot_created_at=snap.created_at, items=[])
        with mock.patch.object(ctrl_mod, "restore_workspace", return_value=fake_report):
            ctrl.handle_update(_make_text_update("DeeDee, wake up and show me while doing it", update_id=1))
            ctrl.wait_for_worker(timeout=3.0)
            ctrl.wait_for_live_screen(timeout=3.0)

        self.assertEqual(len(client.sent_photos), 1)
        self.assertIn("Monitoring Wake Up", client.sent_photos[0]["caption"])

    def test_locked_screen_and_unauthorized_screen_requests_handled_safely(self) -> None:
        client = FakeVisualTelegramClient()
        capture_mock = mock.Mock(side_effect=screen_mod.ScreenLockedError("locked"))
        ctrl = ctrl_mod.KaboomRemoteController(
            config=self.cfg,
            client=client,  # type: ignore[arg-type]
            logger=self.logger,
            snapshot_path=self.snapshot_path,
            log_dir=self.tmp_dir,
            use_global_escape=False,
            hostname="TEST-PC",
            capture_screen_fn=capture_mock,
        )

        # Unauthorized user MUST never trigger screen capture!
        ctrl.handle_update(_make_cb_update("snap_screen", user_id=999999, update_id=1))
        capture_mock.assert_not_called()

        # Authorized user gets friendly locked-screen notice
        ctrl.handle_update(_make_cb_update("snap_screen", user_id=OWNER_UID, update_id=2))
        capture_mock.assert_called_once()
        self.assertIn("locked or asleep", client.sent_messages[-1]["text"])


if __name__ == "__main__":
    unittest.main()
