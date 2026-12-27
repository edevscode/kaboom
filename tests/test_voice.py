"""Unit tests for KABOOM - Remote voice commands ("DeeDee" + Groq Whisper).

100% offline and non-destructive: uses fake Telegram clients, mocked HTTP connections,
and temporary directories. Never performs real network calls, app closures, or shutdowns.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import ssl
import sys
import tempfile
import threading
import time
from typing import Any, Optional
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from kaboom import app_manager  # noqa: E402
from kaboom.remote import (  # noqa: E402
    config as cfg_mod,
    controller as ctrl_mod,
    intents as intent_mod,
    main as remote_main,
    voice as voice_mod,
)
from kaboom.temp_cleaner import TempCleanupReport  # noqa: E402


FAKE_BOT_TOKEN = "123456789:AAFakeTestTokenForKaboomRemote123456"
FAKE_GROQ_KEY = "gsk_FakeGroqApiKeyForKaboomVoiceTests1234567890"
OWNER_UID = 900001
OWNER_CID = 900001


class FakeVoiceTelegramClient:
    """In-memory mock TelegramClient supporting voice get_file/download_file."""

    def __init__(self, voice_bytes: bytes = b"OggS-fake-opus-audio") -> None:
        self.voice_bytes = voice_bytes
        self.sent_messages: list[dict[str, Any]] = []
        self.edited_messages: list[dict[str, Any]] = []
        self.answered_callbacks: list[dict[str, Any]] = []
        self.get_file_calls: list[str] = []
        self.download_calls: list[str] = []
        self._next_msg_id = 500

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

    def get_file(self, file_id: str, timeout: float = 10.0) -> dict[str, Any]:
        self.get_file_calls.append(file_id)
        return {"file_id": file_id, "file_path": "voice/file_42.oga", "file_size": len(self.voice_bytes)}

    def download_file(
        self,
        file_path: str,
        max_bytes: int = 5 * 1024 * 1024,
        timeout: float = 20.0,
    ) -> bytes:
        self.download_calls.append(file_path)
        return self.voice_bytes


class ScriptedTranscriber:
    """Deterministic fake VoiceTranscriber returning scripted transcripts in order."""

    def __init__(self, transcripts: list[str]) -> None:
        self._transcripts = list(transcripts)
        self.calls: list[dict[str, Any]] = []

    def transcribe(
        self,
        audio_bytes: bytes,
        filename: str = "voice.ogg",
        mime_type: str = "audio/ogg",
        prompt_hint: str = "",
    ) -> str:
        self.calls.append(
            {"size": len(audio_bytes), "filename": filename, "mime_type": mime_type, "prompt_hint": prompt_hint}
        )
        return self._transcripts.pop(0) if self._transcripts else ""


def _make_voice_update(
    file_id: str = "voice_1",
    duration: int = 3,
    file_size: int = 2048,
    user_id: int = OWNER_UID,
    chat_id: int = OWNER_CID,
    chat_type: str = "private",
    update_id: int = 1,
) -> dict[str, Any]:
    return {
        "update_id": update_id,
        "message": {
            "message_id": 100 + update_id,
            "from": {"id": user_id, "username": "owner"},
            "chat": {"id": chat_id, "type": chat_type},
            "voice": {
                "file_id": file_id,
                "duration": duration,
                "mime_type": "audio/ogg",
                "file_size": file_size,
            },
        },
    }


def _make_text_update(
    text: str,
    user_id: int = OWNER_UID,
    chat_id: int = OWNER_CID,
    chat_type: str = "private",
    update_id: int = 1,
) -> dict[str, Any]:
    return {
        "update_id": update_id,
        "message": {
            "message_id": 200 + update_id,
            "from": {"id": user_id, "username": "owner"},
            "chat": {"id": chat_id, "type": chat_type},
            "text": text,
        },
    }


class TestVoiceConfigAndGroqClient(unittest.TestCase):
    def test_groq_key_validation_redaction_and_backward_compat_config(self) -> None:
        self.assertTrue(cfg_mod.is_valid_groq_api_key_format(FAKE_GROQ_KEY))
        self.assertFalse(cfg_mod.is_valid_groq_api_key_format("sk-wrong"))
        self.assertFalse(cfg_mod.is_valid_groq_api_key_format("gsk_short"))

        leaked = f"Bearer {FAKE_GROQ_KEY} failed on /bot{FAKE_BOT_TOKEN}/getFile"
        scrubbed = cfg_mod.redact_token(leaked, FAKE_BOT_TOKEN)
        self.assertNotIn(FAKE_GROQ_KEY, scrubbed)
        self.assertNotIn(FAKE_BOT_TOKEN, scrubbed)

        # Legacy remote_config.json without voice fields loads cleanly with defaults
        legacy = {
            "schema_version": 1,
            "bot_token": FAKE_BOT_TOKEN,
            "authorized_user_id": OWNER_UID,
            "authorized_chat_id": OWNER_CID,
        }
        parsed = cfg_mod.validate_remote_config_dict(legacy)
        self.assertEqual(parsed.groq_api_key, "")
        self.assertEqual(parsed.voice_assistant_name, "DeeDee")
        self.assertEqual(parsed.voice_model, "whisper-large-v3-turbo")

    def test_filename_normalization_and_multipart_payload(self) -> None:
        self.assertEqual(voice_mod.normalize_audio_filename("voice/file_12.oga"), "file_12.ogg")
        self.assertEqual(voice_mod.normalize_audio_filename("clip.ogg"), "clip.ogg")
        self.assertEqual(voice_mod.normalize_audio_filename("raw_voice"), "raw_voice.ogg")

        body, ctype = voice_mod.build_multipart_form_data(
            fields={"model": "whisper-large-v3-turbo", "response_format": "json"},
            file_field_name="file",
            filename="voice/file_9.oga",
            file_bytes=b"OGG_DATA",
            content_type="audio/ogg",
            boundary="TESTBND",
        )
        self.assertEqual(ctype, "multipart/form-data; boundary=TESTBND")
        self.assertIn(b'filename="file_9.ogg"', body)
        self.assertIn(b"whisper-large-v3-turbo", body)
        self.assertIn(b"OGG_DATA", body)

    def test_groq_transcriber_success_retry_and_key_scrubbing(self) -> None:
        responses: list[tuple[int, str, dict[str, Any]]] = [
            (503, "Service Unavailable", {"error": {"message": "temporary"}}),
            (200, "OK", {"text": "  DeeDee, rest well na  "}),
        ]
        captured_requests: list[dict[str, Any]] = []

        class _FakeConn:
            def __init__(self, host: str, port: int, timeout: float, ctx: ssl.SSLContext) -> None:
                pass

            def request(self, method: str, path: str, body: Optional[bytes] = None, headers: Optional[dict[str, str]] = None) -> None:
                captured_requests.append({"method": method, "path": path, "body": body, "headers": headers or {}})
                self._status, self._reason, self._payload = responses.pop(0)

            def getresponse(self) -> Any:
                resp = mock.Mock()
                resp.status = self._status
                resp.reason = self._reason
                resp.read.return_value = json.dumps(self._payload).encode("utf-8")
                return resp

            def close(self) -> None:
                pass

        transcriber = voice_mod.GroqWhisperTranscriber(
            api_key=FAKE_GROQ_KEY,
            connection_factory=_FakeConn,
        )
        with mock.patch("time.sleep", return_value=None):
            text = transcriber.transcribe(b"OggS1234", filename="voice/file_1.oga", prompt_hint="DeeDee")
        self.assertEqual(text, "DeeDee, rest well na")
        self.assertEqual(len(captured_requests), 2)
        self.assertIn(b'filename="file_1.ogg"', captured_requests[0]["body"])

        # 401 error must scrub Groq API key
        responses.append((401, "Unauthorized", {"error": {"message": f"Invalid key {FAKE_GROQ_KEY}"}}))
        with self.assertRaises(voice_mod.VoiceTranscriptionError) as ctx:
            transcriber.transcribe(b"OggS1234")
        self.assertEqual(ctx.exception.status_code, 401)
        self.assertNotIn(FAKE_GROQ_KEY, str(ctx.exception))

        # verify_api_key returns True on 200 and scrubs on 401
        responses.append((200, "OK", {"data": []}))
        ok, _ = transcriber.verify_api_key()
        self.assertTrue(ok)
        responses.append((401, "Unauthorized", {"error": {"message": f"Bad {FAKE_GROQ_KEY}"}}))
        ok2, detail2 = transcriber.verify_api_key()
        self.assertFalse(ok2)
        self.assertNotIn(FAKE_GROQ_KEY, detail2)


class TestDeeDeeIntentParser(unittest.TestCase):
    def setUp(self) -> None:
        self.parser = intent_mod.RuleBasedIntentParser(assistant_name="DeeDee")

    def test_wake_name_stripping_and_core_english_taglish_commands(self) -> None:
        cases = [
            ("Hey DeeDee, rest well na", "rest_well", True),
            ("Didi, patayin mo na yung pc", "rest_well", True),
            ("D.D. shut down my laptop please", "rest_well", True),
            ("rest will", "rest_well", False),
            ("DeeDee, wake up", "wake_up", True),
            ("Pre buksan mo na yung mga apps", "wake_up", False),
            ("Hey DeeDee, gising na", "wake_up", True),
            ("DeeDee kamusta", "status", True),
            ("online ka ba?", "status", False),
            ("DeeDee preview rest well", "dry_run_rest_well", True),
            ("silipin snapshot", "dry_run_wake_up", False),
            ("dry run", "dry_run_menu", False),
            ("oo sige", "confirm", False),
            ("confirm", "confirm", False),
            ("Hey DeeDee!", "menu", True),
        ]
        for utterance, expected_action, expected_addressed in cases:
            with self.subTest(utterance=utterance):
                plan = self.parser.parse(utterance)
                self.assertEqual(plan.primary_action, expected_action)
                self.assertEqual(plan.addressed_assistant, expected_addressed)

    def test_safety_precedence_cancel_and_preview_never_trigger_shutdown(self) -> None:
        # Cancel MUST win over rest_well / shutdown words
        for safe_cancel in [
            "DeeDee cancel rest well",
            "cancel shutdown",
            "wag mag rest well",
            "huwag ituloy shutdown",
            "stop shutdown!",
        ]:
            with self.subTest(utterance=safe_cancel):
                self.assertEqual(self.parser.parse(safe_cancel).primary_action, "cancel")

        # Preview MUST win over rest_well
        for safe_preview in [
            "DeeDee preview rest well",
            "dry run shutdown",
            "test rest well",
        ]:
            with self.subTest(utterance=safe_preview):
                self.assertEqual(self.parser.parse(safe_preview).primary_action, "dry_run_rest_well")

        # Unrelated Tagalog/English sentences must NOT false-trigger actions
        for noise in [
            "bukas na lang tayo magkita",
            "kumain ka na ba",
            "salamat pre ang galing",
        ]:
            with self.subTest(utterance=noise):
                self.assertFalse(self.parser.parse(noise).matched)


class TestControllerVoiceAndDictation(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.snapshot_path = self.tmp_dir / "workspace_snapshot.json"
        self.config_path = self.tmp_dir / "remote_config.json"
        self.logger = logging.getLogger(f"kaboom.test.voice.{id(self)}")
        self.logger.handlers.clear()
        self.logger.addHandler(logging.NullHandler())
        self.cfg = cfg_mod.RemoteConfig(
            bot_token=FAKE_BOT_TOKEN,
            authorized_user_id=OWNER_UID,
            authorized_chat_id=OWNER_CID,
            bot_username="mykaboombot",
            notify_on_startup=True,
            rest_well_countdown=0,
            groq_api_key=FAKE_GROQ_KEY,
            voice_assistant_name="DeeDee",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_unauthorized_voice_note_never_downloads_or_transcribes(self) -> None:
        client = FakeVoiceTelegramClient()
        transcriber = ScriptedTranscriber(["DeeDee, rest well"])
        ctrl = ctrl_mod.KaboomRemoteController(
            config=self.cfg,
            client=client,  # type: ignore[arg-type]
            logger=self.logger,
            snapshot_path=self.snapshot_path,
            log_dir=self.tmp_dir,
            use_global_escape=False,
            transcriber=transcriber,
        )
        ctrl.handle_update(_make_voice_update(user_id=777777, chat_id=OWNER_CID))
        ctrl.handle_update(_make_voice_update(user_id=OWNER_UID, chat_id=-100999, chat_type="group"))
        self.assertEqual(client.get_file_calls, [])
        self.assertEqual(transcriber.calls, [])
        self.assertEqual(client.sent_messages, [])

    def test_voice_note_size_and_duration_guards(self) -> None:
        client = FakeVoiceTelegramClient()
        transcriber = ScriptedTranscriber(["status"])
        ctrl = ctrl_mod.KaboomRemoteController(
            config=self.cfg,
            client=client,  # type: ignore[arg-type]
            logger=self.logger,
            snapshot_path=self.snapshot_path,
            log_dir=self.tmp_dir,
            use_global_escape=False,
            transcriber=transcriber,
        )
        ctrl.handle_update(_make_voice_update(duration=300, update_id=1))
        ctrl.handle_update(_make_voice_update(file_size=10 * 1024 * 1024, update_id=2))
        self.assertEqual(client.get_file_calls, [])
        self.assertEqual(transcriber.calls, [])
        self.assertIn("too long", client.sent_messages[0]["text"])
        self.assertIn("too large", client.sent_messages[1]["text"])

    def test_voice_rest_well_requires_confirm_and_accepts_voice_confirm(self) -> None:
        client = FakeVoiceTelegramClient()
        transcriber = ScriptedTranscriber(["Oo", "DeeDee, rest well na", "Oo sige"])
        shutdown_fn = mock.Mock(return_value=(True, "mock"))
        ctrl = ctrl_mod.KaboomRemoteController(
            config=self.cfg,
            client=client,  # type: ignore[arg-type]
            logger=self.logger,
            snapshot_path=self.snapshot_path,
            log_dir=self.tmp_dir,
            shutdown_fn=shutdown_fn,
            use_global_escape=False,
            hostname="TEST-PC",
            transcriber=transcriber,
        )

        # Saying "Oo" without a pending Rest Well prompt does NOTHING dangerous
        ctrl.handle_update(_make_voice_update(update_id=1))
        shutdown_fn.assert_not_called()
        self.assertIn("No pending Rest Well confirmation", client.sent_messages[-1]["text"])

        # Voice "DeeDee, rest well na" opens confirmation prompt without shutting down
        ctrl.handle_update(_make_voice_update(update_id=2))
        shutdown_fn.assert_not_called()
        self.assertIn('Heard: "DeeDee, rest well na"', client.sent_messages[-1]["text"])
        self.assertIn("Confirm KABOOM - Rest Well", client.sent_messages[-1]["text"])

        # Voice "Oo sige" confirms single-use nonce and runs Rest Well cleanly
        with (
            mock.patch.object(ctrl_mod, "discover_user_applications", return_value=([], [], [])),
            mock.patch.object(ctrl_mod, "close_user_applications", return_value=app_manager.AppCleanupReport()),
            mock.patch.object(ctrl_mod, "clean_temp_directories", return_value=TempCleanupReport()),
        ):
            ctrl.handle_update(_make_voice_update(update_id=3))
            ctrl.wait_for_worker(timeout=5.0)

        shutdown_fn.assert_called_once()

    def test_voice_cancel_stops_active_rest_well_countdown(self) -> None:
        client = FakeVoiceTelegramClient()
        transcriber = ScriptedTranscriber(["DeeDee, wag na cancel!"])
        shutdown_fn = mock.Mock(return_value=(True, "mock"))
        self.cfg.rest_well_countdown = 5
        ctrl = ctrl_mod.KaboomRemoteController(
            config=self.cfg,
            client=client,  # type: ignore[arg-type]
            logger=self.logger,
            snapshot_path=self.snapshot_path,
            log_dir=self.tmp_dir,
            shutdown_fn=shutdown_fn,
            use_global_escape=False,
            hostname="TEST-PC",
            transcriber=transcriber,
        )

        countdown_entered = threading.Event()
        orig_edit = client.edit_message_text

        def watch_edit(chat_id: int, message_id: int, text: str, reply_markup: Any = None, timeout: float = 12.0) -> bool:
            res = orig_edit(chat_id, message_id, text, reply_markup=reply_markup, timeout=timeout)
            if "Shutting down TEST-PC in" in text:
                countdown_entered.set()
            return res

        client.edit_message_text = watch_edit  # type: ignore[method-assign]

        with (
            mock.patch.object(ctrl_mod, "discover_user_applications", return_value=([], [], [])),
            mock.patch.object(ctrl_mod, "close_user_applications", return_value=app_manager.AppCleanupReport()),
            mock.patch.object(ctrl_mod, "clean_temp_directories", return_value=TempCleanupReport()),
        ):
            # Trigger via natural text dictation -> confirm via text -> cancel via voice!
            ctrl.handle_update(_make_text_update("DeeDee rest well", update_id=1))
            ctrl.handle_update(_make_text_update("confirm", update_id=2))
            self.assertTrue(countdown_entered.wait(timeout=3.0))
            ctrl.handle_update(_make_voice_update(update_id=3))
            ctrl.wait_for_worker(timeout=5.0)

        shutdown_fn.assert_not_called()
        self.assertIn("Shutdown cancelled", client.edited_messages[-1]["text"])

    def test_text_dictation_and_hot_reload_without_restart(self) -> None:
        # Start with voice notes disabled (no groq key and no local Whisper installed)
        self.cfg.groq_api_key = ""
        cfg_mod.save_remote_config_atomic(self.cfg, config_path=self.config_path)

        client = FakeVoiceTelegramClient()
        with mock.patch.object(ctrl_mod, "is_local_whisper_available", return_value=False):
            ctrl = ctrl_mod.KaboomRemoteController(
                config=self.cfg,
                client=client,  # type: ignore[arg-type]
                logger=self.logger,
                snapshot_path=self.snapshot_path,
                log_dir=self.tmp_dir,
                use_global_escape=False,
                hostname="TEST-PC",
                config_path=self.config_path,
            )

            # Text dictation works immediately even before --setup-voice
            ctrl.handle_update(_make_text_update("DeeDee kamusta", update_id=1))
            self.assertIn("TEST-PC", client.sent_messages[-1]["text"])

            # Voice note before setup gives clear --setup-voice instructions
            ctrl.handle_update(_make_voice_update(update_id=2))
            self.assertIn("--setup-voice", client.sent_messages[-1]["text"])

            # Simulate user running `--setup-voice` while background process stays alive
            updated = cfg_mod.RemoteConfig(
                bot_token=FAKE_BOT_TOKEN,
                authorized_user_id=OWNER_UID,
                authorized_chat_id=OWNER_CID,
                groq_api_key=FAKE_GROQ_KEY,
                voice_assistant_name="Jarvis",
            )
            cfg_mod.save_remote_config_atomic(updated, config_path=self.config_path)
            # Ensure mtime advances deterministically on fast filesystems
            future = time.time() + 2.0
            os.utime(self.config_path, (future, future))

            status = ctrl.build_status_text()
            self.assertIn("Ready (Jarvis / Groq Whisper)", status)

    def test_local_whisper_worker_lazy_reuse_and_auto_enable_without_groq_key(self) -> None:
        spawn_calls: list[list[str]] = []

        class _FakeWorkerProc:
            def __init__(self, responses: list[str]) -> None:
                self._responses = list(responses)
                self._alive = True
                self.written: list[str] = []
                self.stdin = mock.Mock()
                self.stdin.write.side_effect = self._on_write
                self.stdout = mock.Mock()
                self.stdout.readline.side_effect = self._on_readline

            def _on_write(self, data: str) -> int:
                self.written.append(data)
                if '"quit"' in data:
                    self._alive = False
                return len(data)

            def _on_readline(self) -> str:
                return self._responses.pop(0) if self._responses else ""

            def poll(self) -> Optional[int]:
                return None if self._alive else 0

            def terminate(self) -> None:
                self._alive = False

            def wait(self, timeout: float = 1.0) -> int:
                self._alive = False
                return 0

            def kill(self) -> None:
                self._alive = False

        fake_proc = _FakeWorkerProc(
            [
                '{"ready": true, "cpu_threads": 2}\n',
                '{"ok": true, "text": "Hey DeeDee", "metrics": {"audio_sec": 1.2, "dsp_ms": 12.0, "whisper_ms": 480.0, "snr_db": 11.5}}\n',
                '{"ok": true, "text": "Open project folder trackqa", "metrics": {"audio_sec": 2.0, "dsp_ms": 18.0, "whisper_ms": 820.0, "snr_db": 10.2}}\n',
            ]
        )

        def _fake_popen(cmd: list[str], **kwargs: Any) -> Any:
            spawn_calls.append(cmd)
            return fake_proc

        tx = voice_mod.LocalWhisperTranscriber(
            python_exe=r"C:\Python314\python.exe",
            idle_timeout_seconds=60.0,
            popen_factory=_fake_popen,
        )
        # Lazy: worker MUST NOT start until first audio clip arrives
        self.assertEqual(len(spawn_calls), 0)
        self.assertFalse(tx.is_worker_running)

        t1 = tx.transcribe(b"WEBM1", filename="voice.webm", prompt_hint="DeeDee")
        t2 = tx.transcribe(b"WEBM2", filename="voice.webm", prompt_hint="trackqa")
        self.assertEqual(t1, "Hey DeeDee")
        self.assertEqual(t2, "Open project folder trackqa")
        self.assertEqual(tx.last_metrics["snr_db"], 10.2)
        self.assertEqual(voice_mod.DEFAULT_LOCAL_WHISPER_IDLE_SECONDS, 300.0)
        # Warm reuse: spawned ONLY once across both turns
        self.assertEqual(len(spawn_calls), 1)
        self.assertTrue(tx.is_worker_running)

        tx.close()
        self.assertFalse(tx.is_worker_running)
        self.assertTrue(any('"quit"' in line for line in fake_proc.written))

        # Controller automatically selects LocalWhisperTranscriber when groq_api_key == ""
        self.cfg.groq_api_key = ""
        client = FakeVoiceTelegramClient()
        with mock.patch.object(ctrl_mod, "is_local_whisper_available", return_value=True):
            ctrl = ctrl_mod.KaboomRemoteController(
                config=self.cfg,
                client=client,  # type: ignore[arg-type]
                logger=self.logger,
                snapshot_path=self.snapshot_path,
                log_dir=self.tmp_dir,
                use_global_escape=False,
                hostname="TEST-PC",
            )
        self.assertIsInstance(ctrl._transcriber, voice_mod.LocalWhisperTranscriber)
        hud_status = ctrl.get_hud_status_dict()
        self.assertTrue(hud_status["voice_ready"])
        self.assertEqual(hud_status["voice_engine"], "Local Whisper")
        self.assertIn("Ready (DeeDee / Local Whisper)", ctrl.build_status_text())
        ctrl.close_transcriber()

    def test_voice_setup_wizard_saves_verified_key_and_wake_name(self) -> None:
        self.cfg.groq_api_key = ""
        cfg_mod.save_remote_config_atomic(self.cfg, config_path=self.config_path)

        inputs = iter([FAKE_GROQ_KEY, "DeeDee", "Tester"])
        printed: list[str] = []

        class _OkVerifier:
            def __init__(self, key: str) -> None:
                self.key = key

            def verify_api_key(self) -> tuple[bool, str]:
                return True, "Connected to Groq API"

        saved_cfg = remote_main.run_voice_setup_wizard(
            config_path=self.config_path,
            input_fn=lambda _p: next(inputs),
            print_fn=printed.append,
            transcriber_factory=_OkVerifier,  # type: ignore[arg-type]
        )
        self.assertIsNotNone(saved_cfg)
        assert saved_cfg is not None
        self.assertEqual(saved_cfg.groq_api_key, FAKE_GROQ_KEY)
        self.assertEqual(saved_cfg.voice_assistant_name, "DeeDee")
        self.assertEqual(saved_cfg.owner_name, "Tester")
        # Never print raw API key in console output
        self.assertNotIn(FAKE_GROQ_KEY, "\n".join(printed))

        loaded, _ = cfg_mod.load_remote_config(config_path=self.config_path)
        self.assertEqual(loaded.groq_api_key, FAKE_GROQ_KEY)
        self.assertEqual(loaded.voice_assistant_name, "DeeDee")

    def test_near_field_voice_gate_rejects_far_field_and_passes_near_voice(self) -> None:
        script = voice_mod._LOCAL_WHISPER_WORKER_SCRIPT
        self.assertIn("pre_active_rms < 0.015", script)
        self.assertIn("snr_db < 15.8", script)
        self.assertIn("[:500]", script)
        # Extract & exercise _bandpass_speech + _isolate_voice_signal directly when numpy is present
        try:
            import numpy as np  # type: ignore[import-not-found]
        except ImportError:
            return

        ns: dict = {"np": np, "time": __import__("time"), "_HAS_SCIPY_SIGNAL": False}
        start_idx = script.index("def _bandpass_speech(")
        end_idx = script.index("def _decode_audio_16k_mono(")
        exec(script[start_idx:end_idx], ns)  # noqa: S102
        isolate = ns["_isolate_voice_signal"]

        sr = 16000
        rng = np.random.default_rng(42)
        t = np.arange(sr * 2, dtype=np.float32) / float(sr)

        # 1) Far-field quiet background TV/chatter (RMS ~0.010, low SNR ~9 dB) -> REJECTED!
        far_quiet = (0.006 * rng.standard_normal(t.size) + 0.010 * np.sin(2 * np.pi * 420 * t)).astype(np.float32)
        _, m_far1 = isolate(far_quiet, sr=sr)
        self.assertTrue(m_far1["skipped_noise"], f"Expected quiet far-field rejection: {m_far1}")

        # 2) Far-field moderate TV/YouTube (RMS ~0.022, SNR ~10 dB) -> REJECTED!
        env = np.where((t >= 0.4) & (t <= 1.6), 1.0, 0.25).astype(np.float32)
        far_tv = (0.008 * rng.standard_normal(t.size) + 0.025 * env * np.sin(2 * np.pi * 500 * t)).astype(np.float32)
        _, m_far2 = isolate(far_tv, sr=sr)
        self.assertTrue(m_far2["skipped_noise"], f"Expected low-SNR TV far-field rejection: {m_far2}")

        # 3) Near-field close speech (RMS ~0.09, SNR > 20 dB) -> PASSED!
        speech_env = np.where((t >= 0.6) & (t <= 1.4), 1.0, 0.0).astype(np.float32)
        near_voice = (0.002 * rng.standard_normal(t.size) + 0.12 * speech_env * np.sin(2 * np.pi * 350 * t)).astype(np.float32)
        _, m_near = isolate(near_voice, sr=sr)
        self.assertFalse(m_near["skipped_noise"], f"Near-field voice must pass: {m_near}")
        self.assertGreater(m_near["rms"], 0.05)

        # 4) Loud continuous close-to-mic short utterance (no silence tail, RMS ~0.08) -> PASSED!
        loud_short = (0.004 * rng.standard_normal(sr) + 0.10 * np.sin(2 * np.pi * 380 * t[:sr])).astype(np.float32)
        _, m_loud = isolate(loud_short, sr=sr)
        self.assertFalse(m_loud["skipped_noise"], f"Loud close speech must pass even without silence tail: {m_loud}")


if __name__ == "__main__":
    unittest.main()
