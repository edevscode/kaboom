"""Unit tests for the DeeDee Mini App / Phone Web HUD server, HMAC auth, and tunnel helpers.

100% offline and loopback-only: starts `DeeDeeWebAppServer` on `127.0.0.1:0`, exercises
real HTTP requests over localhost, verifies Telegram HMAC-SHA256 `initData` and Bearer
authentication, and never launches real `cloudflared`, apps, or Windows shutdowns.
"""

from __future__ import annotations

import hashlib
import hmac
import http.client
import json
import logging
from pathlib import Path
import sys
import tempfile
import time
from typing import Any, Optional
import unittest
from unittest import mock
from urllib.parse import urlencode

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from kaboom import app_manager  # noqa: E402
from kaboom.remote import (  # noqa: E402
    config as cfg_mod,
    controller as ctrl_mod,
    screen as screen_mod,
    tunnel as tunnel_mod,
    webapp as webapp_mod,
)
from kaboom.shared import snapshot as snap_mod  # noqa: E402
from kaboom.temp_cleaner import TempCleanupReport  # noqa: E402
from kaboom.wakeup.restorer import RestoreReport  # noqa: E402


FAKE_BOT_TOKEN = "123456789:AAFakeTestTokenForKaboomWebApp123456"
OWNER_UID = 900001
OWNER_CID = 900001


def _build_signed_init_data(
    bot_token: str,
    user_id: int,
    auth_date: Optional[int] = None,
) -> str:
    ts = int(auth_date if auth_date is not None else time.time())
    pairs = [
        ("auth_date", str(ts)),
        ("query_id", "AAHdF6IQAAAAAN0XohDhrOrc"),
        ("user", json.dumps({"id": user_id, "first_name": "Owner"}, separators=(",", ":"))),
    ]
    data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(pairs))
    secret_key = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
    sig = hmac.new(secret_key, data_check_string.encode("utf-8"), hashlib.sha256).hexdigest()
    pairs.append(("hash", sig))
    return urlencode(pairs)


def _fake_frame() -> screen_mod.CapturedFrame:
    bgra = bytes([10, 20, 30, 255] * 4)
    png = screen_mod.encode_bgra_to_png(bgra, width=2, height=2)
    return screen_mod.CapturedFrame(png_bytes=png, width=1280, height=720, source_width=1920, source_height=1080)


class _DummyTgClient:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.edited: list[dict[str, Any]] = []

    def send_message(self, chat_id: int, text: str, reply_markup: Any = None, timeout: float = 12.0) -> int:
        self.sent.append({"chat_id": chat_id, "text": text, "reply_markup": reply_markup})
        return 100 + len(self.sent)

    def edit_message_text(self, chat_id: int, message_id: int, text: str, reply_markup: Any = None, timeout: float = 12.0) -> bool:
        self.edited.append({"chat_id": chat_id, "message_id": message_id, "text": text, "reply_markup": reply_markup})
        return True


class _ScriptedTranscriber:
    def __init__(self, text: str) -> None:
        self.text = text
        self.seen_filenames: list[str] = []

    def transcribe(
        self,
        audio_bytes: bytes,
        filename: str = "voice.ogg",
        mime_type: str = "audio/ogg",
        prompt_hint: str = "",
    ) -> str:
        self.seen_filenames.append(filename)
        return self.text


class TestWebAppAuthAndTunnelHelpers(unittest.TestCase):
    def test_telegram_init_data_hmac_verification(self) -> None:
        now = time.time()
        valid = _build_signed_init_data(FAKE_BOT_TOKEN, OWNER_UID, auth_date=int(now))
        self.assertTrue(
            webapp_mod.verify_telegram_init_data(valid, FAKE_BOT_TOKEN, OWNER_UID, now_ts=now)
        )
        # Wrong owner user_id rejected even with valid Telegram signature
        other_user = _build_signed_init_data(FAKE_BOT_TOKEN, 777777, auth_date=int(now))
        self.assertFalse(
            webapp_mod.verify_telegram_init_data(other_user, FAKE_BOT_TOKEN, OWNER_UID, now_ts=now)
        )
        # Tampered signature rejected (swap last hex byte away from whatever HMAC ended with)
        bad_tail = "00" if valid.endswith("ff") else "ff"
        self.assertFalse(
            webapp_mod.verify_telegram_init_data(valid[:-2] + bad_tail, FAKE_BOT_TOKEN, OWNER_UID, now_ts=now)
        )
        # Expired auth_date (>24h old) rejected
        stale = _build_signed_init_data(FAKE_BOT_TOKEN, OWNER_UID, auth_date=int(now - 90000))
        self.assertFalse(
            webapp_mod.verify_telegram_init_data(stale, FAKE_BOT_TOKEN, OWNER_UID, now_ts=now)
        )

    def test_bearer_token_and_tunnel_url_parser_and_webapp_button(self) -> None:
        self.assertTrue(webapp_mod.verify_bearer_token("Bearer secret123", "secret123"))
        self.assertFalse(webapp_mod.verify_bearer_token("Bearer wrong", "secret123"))
        self.assertFalse(webapp_mod.verify_bearer_token("Basic secret123", "secret123"))

        log_line = "2026-12-18 INF |  https://warm-sky-cloud-99.trycloudflare.com  |"
        self.assertEqual(
            tunnel_mod.extract_tunnel_url(log_line),
            "https://warm-sky-cloud-99.trycloudflare.com",
        )
        # Must ignore cloudflared's internal API error/request URLs
        self.assertIsNone(
            tunnel_mod.extract_tunnel_url('ERR Post "https://api.trycloudflare.com/tunnel": timeout')
        )
        self.assertIsNone(tunnel_mod.extract_tunnel_url("unrelated info line"))

        kb = ctrl_mod.build_main_keyboard(
            web_app_url="https://warm-sky-cloud-99.trycloudflare.com/#token=abc",
            assistant_name="DeeDee",
        )
        self.assertEqual(kb["inline_keyboard"][0][0]["text"], "🎤 Open DeeDee HUD")
        self.assertIn("web_app", kb["inline_keyboard"][0][0])

        # CloudflareQuickTunnel tries QUIC twice before HTTP2 when recovering flaky networks
        seen_protos: list[str] = []
        tunnel = tunnel_mod.CloudflareQuickTunnel(
            local_port=18999,
            logger=logging.getLogger("kaboom.test.tunnel"),
            cloudflared_exe=Path(__file__),
        )
        def fake_start_once(timeout_seconds: float = 26.0, protocol: str = "quic") -> Optional[str]:
            seen_protos.append(protocol)
            return "https://good-quic.trycloudflare.com" if len(seen_protos) == 2 else None
        tunnel._start_once = fake_start_once  # type: ignore[method-assign]
        with mock.patch.object(tunnel_mod.time, "sleep"):
            got = tunnel.start(timeout_seconds=10.0, max_attempts=3)
        self.assertEqual(got, "https://good-quic.trycloudflare.com")
        self.assertEqual(seen_protos, ["quic", "quic"])


class TestDeeDeeWebAppLoopbackServer(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.snapshot_path = self.tmp_dir / "workspace_snapshot.json"
        self.logger = logging.getLogger(f"kaboom.test.webapp.{id(self)}")
        self.logger.handlers.clear()
        self.logger.addHandler(logging.NullHandler())

        self.cfg = cfg_mod.RemoteConfig(
            bot_token=FAKE_BOT_TOKEN,
            authorized_user_id=OWNER_UID,
            authorized_chat_id=OWNER_CID,
            bot_username="mykaboombot",
            rest_well_countdown=0,
            voice_assistant_name="DeeDee",
        )
        self.tg = _DummyTgClient()
        self.transcriber = _ScriptedTranscriber("DeeDee, wake up and show while doing it")
        self.shutdown_fn = mock.Mock(return_value=(True, "mock"))
        self.capture_fn = mock.Mock(side_effect=_fake_frame)
        self.tts_fn = mock.Mock(return_value=b"RIFF" + b"\x00" * 44)

        self.ctrl = ctrl_mod.KaboomRemoteController(
            config=self.cfg,
            client=self.tg,  # type: ignore[arg-type]
            logger=self.logger,
            snapshot_path=self.snapshot_path,
            log_dir=self.tmp_dir,
            shutdown_fn=self.shutdown_fn,
            use_global_escape=False,
            hostname="TEST-PC",
            transcriber=self.transcriber,
            capture_screen_fn=self.capture_fn,
            tts_fn=self.tts_fn,
        )
        self.server = webapp_mod.DeeDeeWebAppServer(
            backend=self.ctrl,
            bot_token=FAKE_BOT_TOKEN,
            authorized_user_id=OWNER_UID,
            logger=self.logger,
            assistant_name="DeeDee",
            session_token="test-session-token-xyz",
        )
        self.port = self.server.start()

    def tearDown(self) -> None:
        self.server.stop()
        self._tmp.cleanup()

    def _req(
        self,
        method: str,
        path: str,
        body: Optional[bytes] = None,
        headers: Optional[dict[str, str]] = None,
    ) -> tuple[int, bytes, dict[str, str]]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5.0)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            resp = conn.getresponse()
            raw = resp.read()
            hdrs = {k.lower(): v for k, v in resp.getheaders()}
            return resp.status, raw, hdrs
        finally:
            conn.close()

    def test_root_html_contains_zero_secrets_and_api_enforces_strict_auth(self) -> None:
        status, html_bytes, hdrs = self._req("GET", "/")
        self.assertEqual(status, 200)
        html = html_bytes.decode("utf-8")
        self.assertIn("DeeDee", html)
        self.assertNotIn(FAKE_BOT_TOKEN, html)
        self.assertNotIn("test-session-token-xyz", html)
        # Pure voice-first UI: no typing input box or chat log wall
        self.assertNotIn("<input", html)
        # Mobile WebView regressions: single persistent mic stream + loud Web Audio + Speak-First + 15s prompt idle
        self.assertIn("ensurePersistentMicStream", html)
        self.assertIn("t.enabled = !muted", html)
        self.assertIn("echoCancellation: false", html)
        self.assertIn("noiseSuppression: false", html)
        self.assertIn("autoGainControl: false", html)
        self.assertNotIn("voiceIsolation", html)
        self.assertIn("decodeAudioData", html)
        self.assertIn("createBufferSource", html)
        self.assertIn("createDynamicsCompressor", html)
        self.assertNotIn("createWaveShaper", html)
        self.assertIn("minNearPeakRms", html)
        self.assertIn("activeTurnPeakRms", html)
        self.assertIn("X-DeeDee-Defer", html)
        self.assertIn("X-DeeDee-Strict", html)
        self.assertIn("/api/execute", html)
        self.assertIn("/api/prompt_idle", html)
        # Never auto-request microphone on status load before user's first orb tap
        self.assertNotIn("startListening(true)", html)
        # Verify inline <script> has valid JavaScript syntax (catches Python f-string quote bugs!)
        import re as _re
        import shutil as _shutil
        import subprocess as _sp

        scripts = _re.findall(r"<script>(.*?)</script>", html, flags=_re.DOTALL)
        self.assertEqual(len(scripts), 1)
        node_bin = _shutil.which("node")
        if node_bin:
            check = _sp.run(
                [node_bin, "--check", "-"],
                input=scripts[0],
                text=True,
                capture_output=True,
                timeout=10,
                check=False,
            )
            self.assertEqual(check.returncode, 0, f"Inline HUD JS syntax error: {check.stderr}")
        self.assertEqual(hdrs.get("x-content-type-options"), "nosniff")

        # Unauthenticated API calls strictly rejected (401)
        for method, path in [
            ("GET", "/api/status"),
            ("GET", "/api/screen"),
            ("POST", "/api/command"),
            ("POST", "/api/voice"),
            ("POST", "/api/tts"),
            ("POST", "/api/execute"),
            ("POST", "/api/prompt_idle"),
            ("POST", "/api/warmup"),
        ]:
            st, _, _ = self._req(method, path, body=b"{}")
            self.assertEqual(st, 401, f"{method} {path} must require auth")

        # Authenticated /api/warmup succeeds immediately
        st_w, raw_w, _ = self._req(
            "POST",
            "/api/warmup",
            body=b"{}",
            headers={"Authorization": "Bearer test-session-token-xyz", "Content-Type": "application/json"},
        )
        self.assertEqual(st_w, 200)
        self.assertTrue(json.loads(raw_w.decode("utf-8"))["ok"])

        # Authenticated /api/tts returns audio/wav bytes
        st_tts, wav_bytes, tts_hdrs = self._req(
            "POST",
            "/api/tts",
            body=json.dumps({"text": "How are you?"}).encode("utf-8"),
            headers={"Authorization": "Bearer test-session-token-xyz", "Content-Type": "application/json"},
        )
        self.assertEqual(st_tts, 200)
        self.assertEqual(tts_hdrs.get("content-type"), "audio/wav")
        self.assertTrue(wav_bytes.startswith(b"RIFF"))

        # Bearer token succeeds
        st, raw, _ = self._req("GET", "/api/status", headers={"Authorization": "Bearer test-session-token-xyz"})
        self.assertEqual(st, 200)
        data = json.loads(raw.decode("utf-8"))
        self.assertEqual(data["hostname"], "TEST-PC")
        self.assertTrue(data["voice_ready"])

        # Valid Telegram HMAC initData also succeeds; wrong user rejected
        valid_init = _build_signed_init_data(FAKE_BOT_TOKEN, OWNER_UID)
        st2, _, _ = self._req("GET", "/api/status", headers={"X-Telegram-Init-Data": valid_init})
        self.assertEqual(st2, 200)

        wrong_init = _build_signed_init_data(FAKE_BOT_TOKEN, 555555)
        st3, _, _ = self._req("GET", "/api/status", headers={"X-Telegram-Init-Data": wrong_init})
        self.assertEqual(st3, 401)

    def test_screen_endpoint_returns_png_and_423_when_locked(self) -> None:
        auth = {"Authorization": "Bearer test-session-token-xyz"}
        st, png, hdrs = self._req("GET", "/api/screen", headers=auth)
        self.assertEqual(st, 200)
        self.assertEqual(hdrs.get("content-type"), "image/png")
        self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))
        etag = hdrs.get("etag", "")
        self.assertTrue(etag)

        # Unchanged screen returns 304 Not Modified with 0 bytes (saves mobile data!)
        st_304, body_304, _ = self._req("GET", "/api/screen", headers={**auth, "If-None-Match": etag})
        self.assertEqual(st_304, 304)
        self.assertEqual(body_304, b"")

        self.capture_fn.side_effect = screen_mod.ScreenLockedError("locked")
        st_lock, raw_lock, _ = self._req("GET", "/api/screen", headers=auth)
        self.assertEqual(st_lock, 423)
        self.assertIn("locked", json.loads(raw_lock.decode("utf-8"))["error"].lower())

    def test_voice_and_command_endpoints_execute_with_show_live_and_confirm(self) -> None:
        auth = {"Authorization": "Bearer test-session-token-xyz"}
        snap = snap_mod.WorkspaceSnapshot(created_at="2026-12-18T12:00:00+08:00", snapshot_id="w1", applications=[])
        snap_mod.save_snapshot_atomic(snap, snapshot_path=self.snapshot_path)

        # POST /api/voice with browser audio/webm triggers wake_up + show_live=True
        fake_report = RestoreReport(snapshot_path=self.snapshot_path, snapshot_created_at=snap.created_at, items=[])
        with mock.patch.object(ctrl_mod, "restore_workspace", return_value=fake_report):
            st, raw, _ = self._req(
                "POST",
                "/api/voice",
                body=b"WEBM_FAKE_AUDIO_BYTES",
                headers={**auth, "Content-Type": "audio/webm;codecs=opus", "X-DeeDee-Inline-TTS": "1"},
            )
            self.ctrl.wait_for_worker(timeout=3.0)

        self.assertEqual(st, 200)
        res = json.loads(raw.decode("utf-8"))
        self.assertEqual(res["transcript"], "DeeDee, wake up and show while doing it")
        self.assertTrue(res["show_live"])
        self.assertEqual(self.transcriber.seen_filenames[-1], "voice.webm")
        self.assertTrue(res.get("tts_b64"))
        import base64 as _b64
        self.assertTrue(_b64.b64decode(res["tts_b64"]).startswith(b"RIFF"))

        # POST /api/command Rest Well -> requires confirm -> confirm executes shutdown_fn
        st_rw, raw_rw, _ = self._req(
            "POST",
            "/api/command",
            body=json.dumps({"text": "DeeDee rest well"}).encode("utf-8"),
            headers={**auth, "Content-Type": "application/json"},
        )
        self.assertEqual(st_rw, 200)
        self.assertTrue(json.loads(raw_rw.decode("utf-8"))["status"]["confirm_pending"])
        self.shutdown_fn.assert_not_called()

        with (
            mock.patch.object(ctrl_mod, "discover_user_applications", return_value=([], [], [])),
            mock.patch.object(ctrl_mod, "close_user_applications", return_value=app_manager.AppCleanupReport()),
            mock.patch.object(ctrl_mod, "clean_temp_directories", return_value=TempCleanupReport()),
        ):
            st_ok, _, _ = self._req(
                "POST",
                "/api/command",
                body=json.dumps({"text": "confirm"}).encode("utf-8"),
                headers={**auth, "Content-Type": "application/json"},
            )
            self.ctrl.wait_for_worker(timeout=3.0)

        self.assertEqual(st_ok, 200)
        self.shutdown_fn.assert_called_once()

    def test_speak_first_deferred_execute_http_roundtrip(self) -> None:
        auth = {"Authorization": "Bearer test-session-token-xyz", "Content-Type": "application/json"}
        snap = snap_mod.WorkspaceSnapshot(created_at="2026-12-18T12:00:00+08:00", snapshot_id="w2", applications=[])
        snap_mod.save_snapshot_atomic(snap, snapshot_path=self.snapshot_path)

        st1, raw1, _ = self._req(
            "POST",
            "/api/command",
            body=json.dumps({"text": "preview wake up", "defer_execution": True}).encode("utf-8"),
            headers=auth,
        )
        self.assertEqual(st1, 200)
        d1 = json.loads(raw1.decode("utf-8"))
        self.assertTrue(d1["pending_action_id"])
        self.assertIn("previewing", d1["spoken_reply"].lower())

        st2, raw2, _ = self._req(
            "POST",
            "/api/execute",
            body=json.dumps({"action_id": d1["pending_action_id"]}).encode("utf-8"),
            headers=auth,
        )
        self.assertEqual(st2, 200)
        d2 = json.loads(raw2.decode("utf-8"))
        self.assertTrue(d2["ok"])
        self.assertIn("wake up preview", d2["spoken_reply"].lower())

    def test_tts_normalize_wav_loudness_is_loud_and_distortion_free(self) -> None:
        import io
        import math
        import struct
        import wave
        from kaboom.remote import tts as tts_mod

        # Synthesize a realistic clean speech-like sine tone (moderate RMS ~0.07, peak ~0.10)
        buf = io.BytesIO()
        sr = 16000
        with wave.open(buf, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(sr)
            pcm = bytearray()
            for i in range(sr // 4):
                val = int(round(3200 * math.sin(2.0 * math.pi * 440.0 * i / sr)))
                pcm.extend(struct.pack("<h", val))
            w.writeframes(bytes(pcm))
        raw_wav = buf.getvalue()

        boosted = tts_mod.normalize_wav_loudness(raw_wav)
        with wave.open(io.BytesIO(boosted), "rb") as r:
            self.assertEqual(r.getframerate(), sr)
            frames = r.readframes(r.getnframes())
        samples = struct.unpack("<" + str(len(frames) // 2) + "h", frames)
        peak = max(abs(s) for s in samples) / 32768.0
        rms = math.sqrt(sum((s / 32768.0) ** 2 for s in samples) / len(samples))
        clipped = sum(1 for s in samples if abs(s) >= 32760)
        # Cleanly louder than original (~0.07 RMS -> ~0.27 RMS), with zero hard clipping
        self.assertGreater(rms, 0.22)
        self.assertLessEqual(peak, 0.97)
        self.assertEqual(clipped, 0)


if __name__ == "__main__":
    unittest.main()
