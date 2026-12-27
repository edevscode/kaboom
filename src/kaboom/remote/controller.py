"""Core Telegram remote-control engine for KABOOM - Remote.

Enforces strict single-owner authorization (private chat only), flushes stale offline
updates on startup, requires single-use expiring confirmation for Rest Well, supports
live cancellation from both Telegram and laptop ESC, and never sends URLs or secrets.
"""

from __future__ import annotations

from datetime import datetime
import logging
from pathlib import Path
import secrets
import socket
import threading
import time
from typing import Any, Callable, Optional

from kaboom import __version__, winapi
from kaboom.app_manager import close_user_applications, discover_user_applications
from kaboom.remote.assistant import DeeDeeAssistant
from kaboom.remote.config import RemoteConfig, RemoteConfigError, load_remote_config, redact_token
from kaboom.remote.desktop_actions import (
    DesktopActionResult,
    ForegroundContext,
    IDEReviewButton,
    ScreenInputInspection,
    browser_incognito,
    browser_new_tab,
    close_current_tab,
    close_current_window,
    control_brightness,
    control_media,
    control_volume,
    control_window_state,
    execute_ide_review_action,
    get_foreground_hierarchy_context,
    inspect_foreground_input_fields,
    inspect_ide_review_button,
    list_available_project_folder_names,
    open_ai_chat_panel,
    open_application,
    open_project_folder,
    open_website,
    press_enter_active,
    search_in_search_bar,
    send_prompt_to_ai_chat,
    smart_close_active,
    spotify_play_liked_songs,
    spotify_play_song_by_artist,
    switch_tab,
    switch_window,
    take_screenshot,
    type_into_text_field,
)
from kaboom.remote.intents import IntentParser, RuleBasedIntentParser
from kaboom.remote.screen import (
    CapturedFrame,
    ScreenCaptureError,
    ScreenLockedError,
    capture_screen_jpeg,
    capture_screen_png,
)
from kaboom.remote.telegram import TelegramAPIError, TelegramClient
from kaboom.remote.tts import synthesize_wav_bytes, warmup_tts_worker
from kaboom.remote.voice import (
    GroqWhisperTranscriber,
    LocalWhisperTranscriber,
    MAX_VOICE_BYTES,
    MAX_VOICE_DURATION_SECONDS,
    VoiceTranscriber,
    VoiceTranscriptionError,
    filename_for_mime_type,
    is_local_whisper_available,
)
from kaboom.shared.paths import get_default_log_dir, get_default_snapshot_path
from kaboom.shared.restart_recovery import (
    arm_post_restart_recovery,
    claim_pending_restart_recovery,
    consume_recovery_result,
    disarm_post_restart_recovery,
)
from kaboom.shared.snapshot import (
    SnapshotValidationError,
    build_snapshot_from_targets,
    enrich_snapshot_with_browser_sessions,
    get_existing_non_empty_snapshot,
    load_snapshot,
    save_snapshot_atomic,
    update_snapshot_with_closure_report,
)
from kaboom.shutdown import execute_restart, execute_shutdown, run_countdown
from kaboom.temp_cleaner import clean_temp_directories, format_bytes
from kaboom.wakeup.restorer import restore_workspace


CONFIRM_EXPIRY_SECONDS = 30.0
REMOTE_MUTEX_NAME = "Local\\KABOOM_Remote_Singleton"
LIVE_SCREEN_INTERVAL_SECONDS = 2.5
LIVE_SCREEN_MAX_FRAMES = 24  # ~60s auto-stop safety cap


def build_main_keyboard(
    web_app_url: Optional[str] = None,
    assistant_name: str = "DeeDee",
) -> dict[str, Any]:
    rows: list[list[dict[str, Any]]] = []
    if web_app_url:
        rows.append(
            [{"text": f"🎤 Open {assistant_name} HUD", "web_app": {"url": web_app_url}}]
        )
    rows.extend(
        [
            [
                {"text": "🔴 Rest Well", "callback_data": "prompt_rest_well"},
                {"text": "🟢 Wake Up", "callback_data": "run_wake_up"},
            ],
            [
                {"text": "🔄 Restart", "callback_data": "prompt_restart"},
                {"text": "📊 Status", "callback_data": "show_status"},
            ],
            [
                {"text": "🧪 Dry Run", "callback_data": "prompt_dry_run"},
                {"text": "📸 Screen", "callback_data": "snap_screen"},
            ],
            [
                {"text": "👁️ Live View", "callback_data": "start_live_screen"},
            ],
        ]
    )
    return {"inline_keyboard": rows}


def build_screen_snapshot_keyboard() -> dict[str, Any]:
    return {
        "inline_keyboard": [
            [
                {"text": "🔄 Refresh", "callback_data": "snap_screen_refresh"},
                {"text": "👁️ Start Live View", "callback_data": "start_live_screen"},
            ],
            [
                {"text": "⬅️ Menu", "callback_data": "send_menu_new"},
            ],
        ]
    }


def build_live_screen_keyboard() -> dict[str, Any]:
    return {
        "inline_keyboard": [
            [
                {"text": "🔄 Snap Now", "callback_data": "snap_screen_refresh"},
                {"text": "⏹️ Stop Live View", "callback_data": "stop_live_screen"},
            ],
        ]
    }


def build_dry_run_menu_keyboard() -> dict[str, Any]:
    return {
        "inline_keyboard": [
            [
                {"text": "🌙 Preview Rest Well", "callback_data": "run_dry_run_rest_well"},
                {"text": "☀️ Preview Wake Up", "callback_data": "run_dry_run_wake_up"},
            ],
            [
                {"text": "🔄 Preview Restart", "callback_data": "run_dry_run_restart"},
            ],
            [
                {"text": "⬅️ Back", "callback_data": "back_to_menu"},
            ],
        ]
    }


def build_confirm_rest_well_keyboard(nonce: str) -> dict[str, Any]:
    return {
        "inline_keyboard": [
            [
                {"text": "✅ Confirm Rest Well", "callback_data": f"confirm_rw:{nonce}"},
                {"text": "❌ Cancel", "callback_data": "cancel_prompt"},
            ]
        ]
    }


def build_confirm_restart_keyboard(nonce: str) -> dict[str, Any]:
    return {
        "inline_keyboard": [
            [
                {"text": "✅ Confirm Restart", "callback_data": f"confirm_rs:{nonce}"},
                {"text": "❌ Cancel", "callback_data": "cancel_prompt"},
            ]
        ]
    }


def build_cancel_shutdown_keyboard() -> dict[str, Any]:
    return {
        "inline_keyboard": [
            [{"text": "🛑 Cancel Shutdown", "callback_data": "cancel_shutdown"}]
        ]
    }


def build_cancel_restart_keyboard() -> dict[str, Any]:
    return {
        "inline_keyboard": [
            [{"text": "🛑 Cancel Restart", "callback_data": "cancel_shutdown"}]
        ]
    }


def _format_uptime() -> str:
    ms = winapi.get_tick_count64()
    total_sec = max(0, ms // 1000)
    hours, rem = divmod(total_sec, 3600)
    mins, _ = divmod(rem, 60)
    if hours > 0:
        return f"{hours}h {mins}m"
    return f"{mins}m"


class KaboomRemoteController:
    """Authorized single-owner Telegram controller for Rest Well and Wake Up."""

    def __init__(
        self,
        config: RemoteConfig,
        client: TelegramClient,
        logger: logging.Logger,
        snapshot_path: Optional[Path] = None,
        log_dir: Optional[Path] = None,
        shutdown_fn: Optional[Callable[[], tuple[bool, str]]] = None,
        restart_fn: Optional[Callable[[], tuple[bool, str]]] = None,
        arm_recovery_fn: Optional[Callable[..., Any]] = None,
        disarm_recovery_fn: Optional[Callable[..., Any]] = None,
        pending_marker_path: Optional[Path] = None,
        recovery_result_path: Optional[Path] = None,
        use_global_escape: bool = True,
        hostname: Optional[str] = None,
        background_mode: bool = False,
        transcriber: Optional[VoiceTranscriber] = None,
        intent_parser: Optional[IntentParser] = None,
        config_path: Optional[Path] = None,
        capture_screen_fn: Optional[Callable[[], CapturedFrame]] = None,
        live_interval_seconds: float = LIVE_SCREEN_INTERVAL_SECONDS,
        live_max_frames: int = LIVE_SCREEN_MAX_FRAMES,
        startup_hook: Optional[Callable[[], Optional[str]]] = None,
        before_shutdown_hook: Optional[Callable[[], None]] = None,
        assistant: Optional[DeeDeeAssistant] = None,
        open_app_fn: Optional[Callable[..., DesktopActionResult]] = None,
        open_website_fn: Optional[Callable[..., DesktopActionResult]] = None,
        browser_new_tab_fn: Optional[Callable[..., DesktopActionResult]] = None,
        browser_incognito_fn: Optional[Callable[..., DesktopActionResult]] = None,
        control_media_fn: Optional[Callable[..., DesktopActionResult]] = None,
        control_brightness_fn: Optional[Callable[..., DesktopActionResult]] = None,
        control_volume_fn: Optional[Callable[..., DesktopActionResult]] = None,
        take_screenshot_fn: Optional[Callable[..., DesktopActionResult]] = None,
        spotify_liked_fn: Optional[Callable[..., DesktopActionResult]] = None,
        spotify_song_fn: Optional[Callable[..., DesktopActionResult]] = None,
        smart_close_fn: Optional[Callable[..., DesktopActionResult]] = None,
        window_state_fn: Optional[Callable[..., DesktopActionResult]] = None,
        open_project_fn: Optional[Callable[..., DesktopActionResult]] = None,
        open_chat_fn: Optional[Callable[..., DesktopActionResult]] = None,
        close_window_fn: Optional[Callable[..., DesktopActionResult]] = None,
        switch_window_fn: Optional[Callable[..., DesktopActionResult]] = None,
        switch_tab_fn: Optional[Callable[..., DesktopActionResult]] = None,
        close_tab_fn: Optional[Callable[..., DesktopActionResult]] = None,
        send_ai_prompt_fn: Optional[Callable[..., DesktopActionResult]] = None,
        inspect_fields_fn: Optional[Callable[[], ScreenInputInspection]] = None,
        type_text_field_fn: Optional[Callable[..., DesktopActionResult]] = None,
        search_field_fn: Optional[Callable[..., DesktopActionResult]] = None,
        press_enter_fn: Optional[Callable[..., DesktopActionResult]] = None,
        inspect_ide_review_fn: Optional[Callable[[str, str], Optional[IDEReviewButton]]] = None,
        ide_review_action_fn: Optional[Callable[..., DesktopActionResult]] = None,
        foreground_ctx_fn: Optional[Callable[[], ForegroundContext]] = None,
        enforce_hierarchy: Optional[bool] = None,
        tts_fn: Optional[Callable[[str], bytes]] = None,
    ) -> None:
        self.config = config
        self.client = client
        self.logger = logger
        self.snapshot_path = Path(snapshot_path) if snapshot_path else get_default_snapshot_path()
        self.log_dir = Path(log_dir) if log_dir else get_default_log_dir()
        self._shutdown_fn = shutdown_fn
        self._restart_fn = restart_fn
        self._arm_recovery_fn = arm_recovery_fn
        self._disarm_recovery_fn = disarm_recovery_fn
        self._pending_marker_path = (
            Path(pending_marker_path)
            if pending_marker_path
            else self.snapshot_path.parent / "pending_restart_restore.json"
        )
        self._recovery_result_path = (
            Path(recovery_result_path)
            if recovery_result_path
            else self.snapshot_path.parent / "restart_recovery_result.json"
        )
        self._use_global_escape = use_global_escape
        self.hostname = hostname or socket.gethostname()
        self._background_mode = background_mode
        self._config_path = Path(config_path) if config_path else None
        self._config_mtime: float = self._read_config_mtime()
        self._custom_transcriber = transcriber is not None
        self._custom_intent_parser = intent_parser is not None
        self._custom_assistant = assistant is not None
        self._capture_screen_fn: Callable[[], CapturedFrame] = capture_screen_fn or capture_screen_png
        self._open_app_fn: Callable[..., DesktopActionResult] = open_app_fn or open_application
        self._open_website_fn: Callable[..., DesktopActionResult] = open_website_fn or open_website
        self._browser_new_tab_fn: Callable[..., DesktopActionResult] = browser_new_tab_fn or browser_new_tab
        self._browser_incognito_fn: Callable[..., DesktopActionResult] = browser_incognito_fn or browser_incognito
        self._control_media_fn: Callable[..., DesktopActionResult] = control_media_fn or control_media
        self._control_brightness_fn: Callable[..., DesktopActionResult] = control_brightness_fn or control_brightness
        self._control_volume_fn: Callable[..., DesktopActionResult] = control_volume_fn or control_volume
        self._take_screenshot_fn: Callable[..., DesktopActionResult] = take_screenshot_fn or take_screenshot
        self._spotify_liked_fn: Callable[..., DesktopActionResult] = spotify_liked_fn or spotify_play_liked_songs
        self._spotify_song_fn: Callable[..., DesktopActionResult] = spotify_song_fn or spotify_play_song_by_artist
        self._smart_close_fn: Callable[..., DesktopActionResult] = smart_close_fn or smart_close_active
        self._window_state_fn: Callable[..., DesktopActionResult] = window_state_fn or control_window_state
        self._open_project_fn: Callable[..., DesktopActionResult] = open_project_fn or open_project_folder
        self._open_chat_fn: Callable[..., DesktopActionResult] = open_chat_fn or open_ai_chat_panel
        self._close_window_fn: Callable[..., DesktopActionResult] = close_window_fn or close_current_window
        self._switch_window_fn: Callable[..., DesktopActionResult] = switch_window_fn or switch_window
        self._switch_tab_fn: Callable[..., DesktopActionResult] = switch_tab_fn or switch_tab
        self._close_tab_fn: Callable[..., DesktopActionResult] = close_tab_fn or close_current_tab
        self._send_ai_prompt_fn: Callable[..., DesktopActionResult] = send_ai_prompt_fn or send_prompt_to_ai_chat
        self._inspect_fields_fn: Callable[[], ScreenInputInspection] = (
            inspect_fields_fn or inspect_foreground_input_fields
        )
        self._type_text_field_fn: Callable[..., DesktopActionResult] = type_text_field_fn or type_into_text_field
        self._search_field_fn: Callable[..., DesktopActionResult] = search_field_fn or search_in_search_bar
        self._press_enter_fn: Callable[..., DesktopActionResult] = press_enter_fn or press_enter_active
        self._inspect_ide_review_fn: Callable[[str, str], Optional[IDEReviewButton]] = (
            inspect_ide_review_fn or inspect_ide_review_button
        )
        self._ide_review_action_fn: Callable[..., DesktopActionResult] = (
            ide_review_action_fn or execute_ide_review_action
        )
        self._foreground_ctx_fn: Callable[[], ForegroundContext] = foreground_ctx_fn or get_foreground_hierarchy_context
        if enforce_hierarchy is not None:
            self._enforce_hierarchy = bool(enforce_hierarchy)
        elif foreground_ctx_fn is not None:
            self._enforce_hierarchy = True
        else:
            # Always enforce strict live hierarchy in production (no injected action mocks)
            self._enforce_hierarchy = (
                open_website_fn is None and open_project_fn is None and open_chat_fn is None and send_ai_prompt_fn is None
            )
        self._tts_fn: Callable[[str], bytes] = tts_fn or synthesize_wav_bytes
        self._live_interval_seconds = max(0.05, float(live_interval_seconds))
        self._live_max_frames = max(1, int(live_max_frames))
        self._startup_hook = startup_hook
        self._before_shutdown_hook = before_shutdown_hook
        self._web_app_url: Optional[str] = None
        if transcriber is not None:
            self._transcriber: Optional[VoiceTranscriber] = transcriber
        else:
            self._transcriber = self._build_default_transcriber(
                groq_api_key=config.groq_api_key,
                voice_model=config.voice_model,
            )
        self.logger.info("Voice engine initialized: %s", self._voice_engine_label() or "none")
        self._intent_parser: IntentParser = intent_parser or RuleBasedIntentParser(
            assistant_name=config.voice_assistant_name
        )
        self._assistant: DeeDeeAssistant = assistant or DeeDeeAssistant(
            assistant_name=config.voice_assistant_name,
            owner_name=config.owner_name,
            groq_api_key=config.groq_api_key,
            llm_model=config.llm_model,
            hostname=self.hostname,
        )

        self._state_lock = threading.Lock()
        self._busy_action: Optional[str] = None
        self._warmup_in_progress: bool = False
        self._pending_confirm_nonce: Optional[str] = None
        self._pending_confirm_action: str = "rest_well"  # "rest_well" | "restart"
        self._pending_confirm_expires: float = 0.0
        self._pending_confirm_visual: Optional[bool] = None
        self._hud_last_reply: str = ""
        self._hud_live_requested: Optional[bool] = None
        self._pending_hud_action: Optional[dict[str, Any]] = None
        self._cancel_shutdown_event = threading.Event()
        self._worker_thread: Optional[threading.Thread] = None

        # On-demand live visual monitoring state (0% idle overhead when inactive)
        self._live_lock = threading.Lock()
        self._live_stop_event: Optional[threading.Event] = None
        self._live_thread: Optional[threading.Thread] = None
        self._live_message_id: Optional[int] = None
        self._visual_monitor_enabled: bool = False

    @staticmethod
    def _build_default_transcriber(groq_api_key: str, voice_model: str) -> Optional[VoiceTranscriber]:
        """Select optional Groq Whisper if configured, otherwise zero-API-key Local Whisper."""
        if groq_api_key:
            return GroqWhisperTranscriber(api_key=groq_api_key, model=voice_model)
        if is_local_whisper_available():
            return LocalWhisperTranscriber()
        return None

    def close_transcriber(self) -> None:
        """Cleanly terminate any owned lazy local Whisper worker process."""
        if self._custom_transcriber:
            return
        tx = self._transcriber
        close_fn = getattr(tx, "close", None)
        if callable(close_fn):
            try:
                close_fn()
            except Exception:
                pass

    def _voice_engine_label(self) -> str:
        if isinstance(self._transcriber, LocalWhisperTranscriber):
            return "Local Whisper"
        if isinstance(self._transcriber, GroqWhisperTranscriber):
            return "Groq Whisper"
        if self._transcriber is not None:
            return "Voice Ready"
        return ""

    def set_web_app_url(self, url: Optional[str]) -> None:
        """Register the live HTTPS Mini App URL shown on Telegram buttons."""
        with self._state_lock:
            self._web_app_url = url.strip() if isinstance(url, str) and url.strip() else None

    def _main_keyboard(self) -> dict[str, Any]:
        with self._state_lock:
            url = self._web_app_url
        return build_main_keyboard(
            web_app_url=url,
            assistant_name=self.config.voice_assistant_name,
        )

    def _set_hud_reply(self, text: str) -> None:
        with self._state_lock:
            self._hud_last_reply = text

    # --- DeeDee Web HUD Backend API ---

    def get_hud_status_dict(self) -> dict[str, Any]:
        """Return safe, zero-URL status JSON for the authenticated DeeDee Web HUD."""
        self._maybe_reload_voice_config()
        now = time.monotonic()
        with self._state_lock:
            busy = self._busy_action
            confirm_rem = max(0.0, self._pending_confirm_expires - now) if self._pending_confirm_nonce else 0.0
            confirm_pending = bool(self._pending_confirm_nonce and confirm_rem > 0.0)
            last_reply = self._hud_last_reply
            hud_live = self._hud_live_requested
        with self._live_lock:
            visual_on = self._visual_monitor_enabled
        return {
            "version": __version__,
            "hostname": self.hostname,
            "uptime": _format_uptime(),
            "busy_action": busy,
            "voice_ready": self._transcriber is not None,
            "voice_engine": self._voice_engine_label(),
            "assistant_name": self.config.voice_assistant_name,
            "owner_name": self.config.owner_name,
            "greeting": self._assistant.build_greeting(),
            "last_project": self._assistant.memory.last_project_name,
            "confirm_pending": confirm_pending,
            "confirm_remaining_sec": round(confirm_rem, 1),
            "visual_monitor_enabled": visual_on,
            "last_reply": last_reply,
            "hud_live_requested": hud_live,
        }

    def capture_hud_screen_bytes(self) -> bytes:
        """Capture one in-memory PNG frame for the authenticated Web HUD."""
        data, _ctype = self.capture_hud_screen_frame(fmt="png")
        return data

    def capture_hud_screen_frame(self, fmt: str = "png") -> tuple[bytes, str]:
        """Capture one in-memory screenshot (compact JPEG for Live Screen or PNG default)."""
        try:
            if (fmt or "").lower() in ("jpeg", "jpg") and self._capture_screen_fn is capture_screen_png:
                frame = capture_screen_jpeg()
            else:
                frame = self._capture_screen_fn()
            ctype = getattr(frame, "content_type", "") or (
                "image/jpeg" if frame.png_bytes.startswith(b"\xff\xd8\xff") else "image/png"
            )
            return frame.png_bytes, ctype
        finally:
            if self._background_mode:
                winapi.trim_working_set()

    def warmup_voice_async(self) -> None:
        """Non-blocking background pre-warm of local Whisper and Windows TTS workers."""
        with self._state_lock:
            if self._warmup_in_progress:
                return
            self._warmup_in_progress = True

        def _worker() -> None:
            try:
                tx = self._transcriber
                warm_tx = getattr(tx, "warmup", None)
                if callable(warm_tx):
                    warm_tx()
                if self._tts_fn is synthesize_wav_bytes:
                    warmup_tts_worker()
            except Exception:
                pass
            finally:
                with self._state_lock:
                    self._warmup_in_progress = False

        threading.Thread(target=_worker, name="kaboom-voice-warmup", daemon=True).start()

    def synthesize_hud_tts_bytes(self, text: str) -> bytes:
        """Synthesize spoken WAV bytes for DeeDee's audible phone voice."""
        return self._tts_fn(text)

    def handle_hud_voice(
        self,
        audio_bytes: bytes,
        mime_type: str,
        require_wake_word: bool = False,
        defer_execution: bool = False,
        strict_keywords: bool = False,
        multi_chunk_prompt: bool = False,
    ) -> dict[str, Any]:
        """Transcribe voice audio uploaded from the Web HUD and execute via DeeDee."""
        self._maybe_reload_voice_config()
        if self._transcriber is None:
            reply = (
                "Local voice recognition isn't installed on this PC yet. "
                "Install faster-whisper in Python on your PC — no API key needed — and I will hear you right away."
            )
            self._set_hud_reply(reply)
            return {
                "transcript": "",
                "spoken_reply": reply,
                "reply": reply,
                "action": "none",
                "awake": not require_wake_word,
                "ignored": False,
                "show_live": None,
                "continue_listening": False,
                "expecting_long_speech": False,
                "prompt_mode": "idle",
                "prompt_has_text": False,
                "pending_action_id": "",
                "status": self.get_hud_status_dict(),
            }

        prompt_hint = ""
        if isinstance(self._intent_parser, RuleBasedIntentParser):
            try:
                folder_hints = list_available_project_folder_names(max_names=10)
            except Exception:
                folder_hints = []
            prompt_hint = self._intent_parser.build_whisper_prompt_hint(extra_folder_names=folder_hints)
        filename = filename_for_mime_type(mime_type)
        t_tx_start = time.monotonic()
        try:
            transcript = self._transcriber.transcribe(
                audio_bytes=audio_bytes,
                filename=filename,
                mime_type=mime_type or "audio/webm",
                prompt_hint=prompt_hint,
            )
        except VoiceTranscriptionError as exc:
            safe_err = redact_token(str(exc), self.config.bot_token, (self.config.groq_api_key,))
            self.logger.warning("HUD voice transcription failed: %s", safe_err)
            if require_wake_word or strict_keywords:
                return {
                    "transcript": "",
                    "spoken_reply": "",
                    "reply": "",
                    "action": "none",
                    "awake": False,
                    "ignored": True,
                    "show_live": None,
                    "continue_listening": True,
                    "expecting_long_speech": False,
                    "prompt_mode": self._assistant.memory.prompt_stage,
                    "prompt_has_text": bool(self._assistant.memory.prompt_chunks),
                    "pending_action_id": "",
                    "status": self.get_hud_status_dict(),
                }
            reply = "Sorry, I had trouble hearing that. Could you say it again?"
            self._set_hud_reply(reply)
            return {
                "transcript": "",
                "spoken_reply": reply,
                "reply": reply,
                "action": "none",
                "awake": True,
                "ignored": False,
                "show_live": None,
                "continue_listening": True,
                "expecting_long_speech": False,
                "prompt_mode": self._assistant.memory.prompt_stage,
                "prompt_has_text": bool(self._assistant.memory.prompt_chunks),
                "pending_action_id": "",
                "status": self.get_hud_status_dict(),
            }

        tx_total_ms = (time.monotonic() - t_tx_start) * 1000.0
        tx_metrics = getattr(self._transcriber, "last_metrics", None)
        if not isinstance(tx_metrics, dict):
            tx_metrics = {}
        metrics_str = (
            f"tx={tx_total_ms:.0f}ms"
            + (f" audio={tx_metrics.get('audio_sec')}s" if tx_metrics.get("audio_sec") is not None else "")
            + (f" dsp={tx_metrics.get('dsp_ms')}ms" if tx_metrics.get("dsp_ms") is not None else "")
            + (f" whisper={tx_metrics.get('whisper_ms')}ms" if tx_metrics.get("whisper_ms") is not None else "")
            + (f" rms={tx_metrics.get('rms')}" if tx_metrics.get("rms") is not None else "")
            + (f" snr={tx_metrics.get('snr_db')}dB" if tx_metrics.get("snr_db") is not None else "")
            + (" skipped_noise=True" if tx_metrics.get("skipped_noise") else "")
        )

        if not transcript.strip():
            if tx_metrics.get("skipped_noise"):
                self.logger.info("HUD voice skipped far-field/ambient noise: %s", metrics_str)
            return {
                "transcript": "",
                "spoken_reply": "",
                "reply": "",
                "action": "none",
                "awake": not (require_wake_word or strict_keywords),
                "ignored": True,
                "show_live": None,
                "continue_listening": True,
                "expecting_long_speech": False,
                "prompt_mode": self._assistant.memory.prompt_stage,
                "prompt_has_text": bool(self._assistant.memory.prompt_chunks),
                "pending_action_id": "",
                "status": self.get_hud_status_dict(),
            }

        result = self.handle_hud_command(
            transcript.strip(),
            from_voice=True,
            require_wake_word=require_wake_word,
            defer_execution=defer_execution,
            strict_keywords=strict_keywords,
            multi_chunk_prompt=multi_chunk_prompt,
        )
        result["transcript"] = transcript.strip()
        preview = redact_token(transcript.strip()[:80], self.config.bot_token, (self.config.groq_api_key,))
        self.logger.info(
            "HUD voice turn: strict=%s, pmode=%s, heard=%r, action=%s, deferred=%s, ignored=%s, %s",
            strict_keywords,
            result.get("prompt_mode", "idle"),
            preview,
            result.get("action"),
            bool(result.get("pending_action_id")),
            bool(result.get("ignored")),
            metrics_str,
        )
        return result

    def handle_hud_prompt_idle(self) -> dict[str, Any]:
        """Finalize buffered prompt after 15s idle and ask user if they want to add anything else."""
        turn = self._assistant.finalize_prompt_after_idle()
        self.logger.info(
            "HUD prompt 15s idle finalized: action=%s, pmode=%s, ignored=%s",
            turn.action,
            turn.prompt_mode,
            turn.ignored,
        )
        return {
            "transcript": "",
            "spoken_reply": turn.spoken_reply,
            "reply": turn.spoken_reply,
            "action": turn.action,
            "awake": turn.awake,
            "ignored": turn.ignored,
            "show_live": None,
            "continue_listening": True,
            "expecting_long_speech": False,
            "prompt_mode": turn.prompt_mode,
            "prompt_has_text": turn.prompt_has_text,
            "pending_action_id": "",
            "status": self.get_hud_status_dict(),
        }

    def _execute_desktop_assistant_action(
        self,
        action: str,
        params: dict[str, Any],
    ) -> DesktopActionResult:
        """Run an allowlisted desktop/IDE action and update DeeDee's working memory."""
        if action == "open_app":
            app_name = str(params.get("app") or "antigravity")
            new_win = bool(params.get("new_window", True))
            res = self._open_app_fn(app_name, new_window=new_win)
            if res.ok and res.app_canonical:
                self._assistant.note_action_context(app=res.app_canonical, chat_panel_open=False)
            return res

        if action == "open_project":
            proj = str(params.get("project") or "").strip()
            app_name = str(params.get("app") or self._assistant.memory.last_app or "antigravity")
            new_win = bool(params.get("new_window", False))
            if self._enforce_hierarchy and self._open_project_fn is open_project_folder:
                res = self._open_project_fn(proj, app_name=app_name, new_window=new_win, require_ide_foreground=True)
            else:
                res = self._open_project_fn(proj, app_name=app_name, new_window=new_win)
            if res.ok:
                folder_name = Path(res.resolved_path).name if res.resolved_path else proj
                self._assistant.note_action_context(
                    app=res.app_canonical or app_name,
                    project_name=folder_name,
                    project_path=res.resolved_path or "",
                    chat_panel_open=False,
                )
            return res

        if action == "open_chat_panel":
            raw_app = str(params.get("app") or self._assistant.memory.last_app or "antigravity").lower()
            app_name = raw_app if raw_app in {"antigravity", "vscode", "cursor", "windsurf"} else "antigravity"
            res = self._open_chat_fn(
                app_name=app_name,
                project_hint=self._assistant.memory.last_project_name,
                shortcut=self.config.ai_chat_shortcut,
            )
            self.logger.info(
                "HUD desktop action open_chat_panel: ok=%s, app=%s, detail=%s, summary=%s",
                res.ok,
                app_name,
                res.detail,
                res.summary,
            )
            if res.ok:
                self._assistant.note_action_context(
                    app=res.app_canonical or app_name,
                    chat_panel_open=True,
                )
            return res

        if action == "close_window":
            app_name = str(params.get("app") or "")
            res = self._close_window_fn(
                app_name=app_name,
                project_hint=self._assistant.memory.last_project_name,
            )
            if res.ok:
                self._assistant.note_action_context(chat_panel_open=False)
            return res

        if action == "switch_window":
            target = str(params.get("target") or "")
            direction = str(params.get("direction") or "next")
            res = self._switch_window_fn(target=target, direction=direction)
            if res.ok:
                self._assistant.note_action_context(
                    app=res.app_canonical or "",
                    project_name=res.resolved_path or "",
                    chat_panel_open=False,
                )
            return res

        if action == "switch_tab":
            direction = str(params.get("direction") or "next")
            tab_num = params.get("tab_number")
            return self._switch_tab_fn(
                direction=direction,
                tab_number=int(tab_num) if tab_num is not None else None,
                fallback_app=self._assistant.memory.last_app or "antigravity",
                project_hint=self._assistant.memory.last_project_name,
            )

        if action == "open_website":
            query = str(params.get("query") or params.get("url") or "").strip()
            force_search = bool(params.get("force_search", False))
            if self._enforce_hierarchy and self._open_website_fn is open_website:
                res = self._open_website_fn(query, force_search=force_search, require_new_tab=True)
            else:
                res = self._open_website_fn(query, force_search=force_search)
            self.logger.info(
                "HUD desktop action open_website: ok=%s, query=%r, detail=%s, summary=%s",
                res.ok,
                query,
                res.detail,
                res.summary,
            )
            if res.ok:
                self._assistant.note_action_context(
                    app=res.app_canonical or "chrome",
                    chat_panel_open=False,
                )
            return res

        if action == "browser_new_tab":
            res = self._browser_new_tab_fn()
            self.logger.info(
                "HUD desktop action browser_new_tab: ok=%s, detail=%s, summary=%s",
                res.ok,
                res.detail,
                res.summary,
            )
            return res

        if action == "browser_incognito":
            res = self._browser_incognito_fn()
            self.logger.info(
                "HUD desktop action browser_incognito: ok=%s, detail=%s, summary=%s",
                res.ok,
                res.detail,
                res.summary,
            )
            return res

        if action == "spotify_control":
            mode = str(params.get("mode") or "liked_songs").strip().lower()
            if mode == "song":
                song = str(params.get("song") or "").strip()
                artist = str(params.get("artist") or "").strip()
                res = self._spotify_song_fn(song=song, artist=artist)
                self.logger.info(
                    "HUD desktop action spotify_control(song): ok=%s, song=%r, artist=%r, detail=%s, summary=%s",
                    res.ok,
                    song,
                    artist,
                    res.detail,
                    res.summary,
                )
            else:
                shuffle = bool(params.get("shuffle", False))
                res = self._spotify_liked_fn(shuffle=shuffle)
                self.logger.info(
                    "HUD desktop action spotify_control(liked_songs): ok=%s, shuffle=%s, detail=%s, summary=%s",
                    res.ok,
                    shuffle,
                    res.detail,
                    res.summary,
                )
            if res.ok:
                self._assistant.note_action_context(app="chrome", chat_panel_open=False)
            return res

        if action == "media_control":
            m_act = str(params.get("action") or params.get("media_action") or "play").strip().lower()
            target_hint = str(params.get("target") or "").strip()
            res = self._control_media_fn(action=m_act, target_hint=target_hint)
            self.logger.info(
                "HUD desktop action media_control: ok=%s, media_action=%s, detail=%s, summary=%s",
                res.ok,
                m_act,
                res.detail,
                res.summary,
            )
            return res

        if action == "control_brightness":
            b_mode = str(params.get("mode") or "set").strip().lower()
            b_level = params.get("level")
            b_delta = int(params.get("delta") or 15)
            res = self._control_brightness_fn(mode=b_mode, level=b_level, delta=b_delta)
            self.logger.info(
                "HUD desktop action control_brightness: ok=%s, mode=%s, level=%s, detail=%s, summary=%s",
                res.ok,
                b_mode,
                b_level,
                res.detail,
                res.summary,
            )
            return res

        if action == "control_volume":
            v_mode = str(params.get("mode") or "set").strip().lower()
            v_level = params.get("level")
            v_delta = int(params.get("delta") or 10)
            res = self._control_volume_fn(mode=v_mode, level=v_level, delta=v_delta)
            self.logger.info(
                "HUD desktop action control_volume: ok=%s, mode=%s, level=%s, detail=%s, summary=%s",
                res.ok,
                v_mode,
                v_level,
                res.detail,
                res.summary,
            )
            return res

        if action == "take_screenshot":
            res = self._take_screenshot_fn()
            self.logger.info(
                "HUD desktop action take_screenshot: ok=%s, path=%s, detail=%s, summary=%s",
                res.ok,
                res.resolved_path,
                res.detail,
                res.summary,
            )
            if res.ok and res.resolved_path:
                try:
                    ss_path = Path(res.resolved_path)
                    if ss_path.is_file() and hasattr(self.client, "send_photo"):
                        self.client.send_photo(
                            chat_id=self.config.authorized_chat_id,
                            photo_bytes=ss_path.read_bytes(),
                            caption=f"📸 Screenshot saved: {ss_path.name}",
                            reply_markup=self._main_keyboard(),
                        )
                except Exception as exc:
                    self.logger.debug("Optional Telegram screenshot upload skipped: %s", exc)
            return res

        if action == "smart_close":
            res = self._smart_close_fn()
            self.logger.info(
                "HUD desktop action smart_close: ok=%s, detail=%s, summary=%s",
                res.ok,
                res.detail,
                res.summary,
            )
            if res.ok:
                self._assistant.note_action_context(chat_panel_open=False)
            return res

        if action == "window_state":
            st = str(params.get("state") or "maximize").strip().lower()
            tgt = str(params.get("target") or "").strip()
            res = self._window_state_fn(state=st, target=tgt)
            self.logger.info(
                "HUD desktop action window_state: ok=%s, state=%s, target=%r, detail=%s, summary=%s",
                res.ok,
                st,
                tgt,
                res.detail,
                res.summary,
            )
            return res

        if action == "close_tab":
            return self._close_tab_fn(
                fallback_app=self._assistant.memory.last_app or "antigravity",
                project_hint=self._assistant.memory.last_project_name,
            )

        if action == "send_ai_prompt":
            prompt_txt = str(params.get("prompt") or "").strip()
            raw_app = str(params.get("app") or self._assistant.memory.last_app or "antigravity").lower()
            app_name = raw_app if raw_app in {"antigravity", "vscode", "cursor", "windsurf"} else "antigravity"
            submit = bool(params.get("submit", True))
            open_panel = bool(params.get("open_panel", True))
            kwargs: dict[str, Any] = {
                "app_name": app_name,
                "project_hint": self._assistant.memory.last_project_name,
                "shortcut": self.config.ai_chat_shortcut,
                "submit": submit,
            }
            if self._send_ai_prompt_fn is send_prompt_to_ai_chat or "open_panel" in params:
                kwargs["open_panel"] = open_panel
            res = self._send_ai_prompt_fn(prompt_txt, **kwargs)
            self.logger.info(
                "HUD desktop action send_ai_prompt: ok=%s, app=%s, detail=%s, summary=%s",
                res.ok,
                app_name,
                res.detail,
                res.summary,
            )
            if res.ok:
                self._assistant.note_action_context(
                    app=res.app_canonical or app_name,
                    chat_panel_open=True,
                )
            return res

        if action == "type_text_field":
            text_val = str(params.get("text") or "").strip()
            exp_hwnd = int(params.get("expected_hwnd") or 0)
            res = self._type_text_field_fn(text_val, expected_hwnd=exp_hwnd)
            self.logger.info(
                "HUD desktop action type_text_field: ok=%s, detail=%s, summary=%s",
                res.ok,
                res.detail,
                res.summary,
            )
            return res

        if action == "search_field":
            query_val = str(params.get("query") or "").strip()
            exp_hwnd = int(params.get("expected_hwnd") or 0)
            res = self._search_field_fn(query_val, expected_hwnd=exp_hwnd)
            self.logger.info(
                "HUD desktop action search_field: ok=%s, detail=%s, summary=%s",
                res.ok,
                res.detail,
                res.summary,
            )
            return res

        if action == "press_enter":
            res = self._press_enter_fn()
            self.logger.info(
                "HUD desktop action press_enter: ok=%s, detail=%s, summary=%s",
                res.ok,
                res.detail,
                res.summary,
            )
            return res

        if action == "ide_review_action":
            dec = str(params.get("decision") or "accept").strip().lower()
            sc = str(params.get("scope") or "auto").strip().lower()
            exp_hwnd = int(params.get("expected_hwnd") or 0)
            btn_name = str(params.get("button_name") or "").strip()
            res = self._ide_review_action_fn(
                decision=dec,
                scope=sc,
                expected_hwnd=exp_hwnd,
                expected_button_name=btn_name,
            )
            self.logger.info(
                "HUD desktop action ide_review_action: ok=%s, decision=%s, detail=%s, summary=%s",
                res.ok,
                dec,
                res.detail,
                res.summary,
            )
            return res

        return DesktopActionResult(ok=False, summary="Unsupported desktop action.")

    def _build_desktop_done_reply(
        self,
        action: str,
        params: dict[str, Any],
        res: DesktopActionResult,
    ) -> str:
        """Return a crisp spoken confirmation after executing one desktop/IDE task."""
        if not res.ok:
            return res.summary
        if action == "open_app":
            if res.summary and res.summary.lower().startswith("done!"):
                return res.summary
            app_key = res.app_canonical or str(params.get("app") or "antigravity")
            label = "Antigravity" if app_key == "antigravity" else app_key.title()
            return f"Done! {label} is open. What's next?"
        if action == "open_project":
            proj = Path(res.resolved_path).name if res.resolved_path else str(params.get("project") or "the project")
            ide_key = res.app_canonical or str(params.get("app") or "antigravity")
            ide_label = "Antigravity" if ide_key == "antigravity" else ide_key.title()
            return f"Done! Opened {proj} in {ide_label}. What's next?"
        if action in (
            "open_chat_panel",
            "close_window",
            "smart_close",
            "window_state",
            "switch_window",
            "switch_tab",
            "close_tab",
            "open_website",
            "browser_new_tab",
            "browser_incognito",
            "media_control",
            "spotify_control",
            "control_brightness",
            "control_volume",
            "take_screenshot",
            "type_text_field",
            "search_field",
            "press_enter",
            "ide_review_action",
        ):
            return res.summary
        if action == "send_ai_prompt":
            return "Done! Your prompt has been sent."
        return res.summary or "Done!"

    def _build_spoken_status_summary(self) -> str:
        """Build a concise, natural spoken status report for voice-first playback."""
        with self._state_lock:
            busy = self._busy_action
        state_str = f"currently running {busy}" if busy else "online and ready"
        snap_part = "No workspace snapshot saved yet."
        try:
            snap, _ = load_snapshot(snapshot_path=self.snapshot_path)
            app_count = len(snap.applications)
            snap_part = f"Your latest snapshot has {app_count} {'app' if app_count == 1 else 'apps'}."
        except (FileNotFoundError, SnapshotValidationError):
            pass
        return f"Your PC is {state_str}, uptime {_format_uptime()}. {snap_part}"

    def _run_hud_dry_run_spoken(self, kind: str) -> str:
        """Run a safe read-only Rest Well, Restart, or Wake Up preview and return a spoken summary."""
        if kind in ("dry_run_rest_well", "dry_run_restart"):
            is_restart = kind == "dry_run_restart"
            try:
                user_apps, _, _ = discover_user_applications(logger=self.logger)
                temp_report = clean_temp_directories(dry_run=True, logger=self.logger)
                n_apps = len(user_apps)
                freed = format_bytes(temp_report.total_bytes_freed)
                if is_restart:
                    return (
                        f"Restart preview: {n_apps} open {'app' if n_apps == 1 else 'apps'} would be saved and closed, "
                        f"about {freed} of temporary files would be cleaned, and your workspace would auto-recover after reboot. "
                        "Nothing was touched."
                    )
                return (
                    f"Rest Well preview: {n_apps} open {'app' if n_apps == 1 else 'apps'} would be saved and closed, "
                    f"and about {freed} of temporary files would be cleaned. Nothing was touched."
                )
            except Exception as exc:
                self.logger.warning("HUD %s failed: %s", kind, exc)
                return f"Sorry, I couldn't complete the {'Restart' if is_restart else 'Rest Well'} preview right now."

        try:
            snap, _ = load_snapshot(snapshot_path=self.snapshot_path, logger=self.logger)
            n_apps = len(snap.applications)
            return f"Wake Up preview: your latest snapshot has {n_apps} {'app' if n_apps == 1 else 'apps'} ready to restore."
        except FileNotFoundError:
            return "No workspace snapshot found yet. Run Rest Well first."
        except SnapshotValidationError:
            return "Your saved workspace snapshot looks invalid. Run Rest Well to create a fresh one."

    def _queue_pending_hud_action(
        self,
        action: str,
        params: dict[str, Any],
        show_live: Optional[bool],
    ) -> str:
        """Store one deferred action so DeeDee speaks her reply BEFORE running it on the PC."""
        action_id = secrets.token_hex(8)
        with self._state_lock:
            self._pending_hud_action = {
                "id": action_id,
                "action": action,
                "params": dict(params),
                "show_live": show_live,
                "expires": time.monotonic() + 30.0,
            }
        return action_id

    def execute_pending_hud_action(self, action_id: str) -> dict[str, Any]:
        """Execute a previously announced single task right after DeeDee finishes speaking."""
        now = time.monotonic()
        pending: Optional[dict[str, Any]] = None
        with self._state_lock:
            item = self._pending_hud_action
            if item is not None and item.get("id") == action_id and now <= float(item.get("expires", 0.0)):
                pending = item
                self._pending_hud_action = None

        if pending is None:
            return {
                "ok": False,
                "spoken_reply": "",
                "action": "none",
                "awake": True,
                "continue_listening": True,
                "show_live": None,
                "status": self.get_hud_status_dict(),
            }

        action = str(pending["action"])
        params = dict(pending.get("params") or {})
        live_flag: Optional[bool] = pending.get("show_live")

        if action in (
            "open_app",
            "open_website",
            "browser_new_tab",
            "browser_incognito",
            "media_control",
            "spotify_control",
            "control_brightness",
            "control_volume",
            "take_screenshot",
            "smart_close",
            "window_state",
            "open_project",
            "open_chat_panel",
            "close_window",
            "switch_window",
            "switch_tab",
            "close_tab",
            "send_ai_prompt",
            "type_text_field",
            "search_field",
            "press_enter",
            "ide_review_action",
        ):
            res = self._execute_desktop_assistant_action(action, params)
            done_spoken = self._build_desktop_done_reply(action, params, res)
            self._set_hud_reply(done_spoken)
            return {
                "ok": res.ok,
                "spoken_reply": done_spoken,
                "action": action,
                "awake": True,
                "continue_listening": True,
                "show_live": live_flag,
                "status": self.get_hud_status_dict(),
            }

        if action == "wake_up":
            busy_name: Optional[str] = None
            with self._state_lock:
                if self._busy_action is not None:
                    busy_name = self._busy_action
                else:
                    self._busy_action = "Wake Up"
            if busy_name is not None:
                msg = f"I'm currently busy running {busy_name}."
                return {
                    "ok": False,
                    "spoken_reply": msg,
                    "action": action,
                    "awake": True,
                    "continue_listening": True,
                    "show_live": live_flag,
                    "status": self.get_hud_status_dict(),
                }
            msg_id = self._safe_send(f"🔄 Running KABOOM Wake Up on {self.hostname}...", reply_markup=None)
            self._start_worker(target=self._run_wake_up_worker, args=(msg_id, False, False))
            return {
                "ok": True,
                "spoken_reply": "",
                "action": action,
                "awake": True,
                "continue_listening": True,
                "show_live": live_flag,
                "status": self.get_hud_status_dict(),
            }

        if action in ("dry_run_rest_well", "dry_run_restart", "dry_run_wake_up"):
            summary = self._run_hud_dry_run_spoken(action)
            self._set_hud_reply(summary)
            return {
                "ok": True,
                "spoken_reply": summary,
                "action": action,
                "awake": True,
                "continue_listening": True,
                "show_live": live_flag,
                "status": self.get_hud_status_dict(),
            }

        if action == "confirm":
            expired = False
            busy_name = None
            confirm_kind = "rest_well"
            with self._state_lock:
                expected = self._pending_confirm_nonce
                expires = self._pending_confirm_expires
                confirm_kind = self._pending_confirm_action
                self._pending_confirm_nonce = None
                self._pending_confirm_action = "rest_well"
                self._pending_confirm_expires = 0.0
                self._pending_confirm_visual = None
                if not expected or now > expires:
                    expired = True
                elif self._busy_action is not None:
                    busy_name = self._busy_action
                else:
                    self._busy_action = "Restart" if confirm_kind == "restart" else "Rest Well"
                    self._cancel_shutdown_event.clear()
            if expired:
                msg = "That confirmation expired. Say Rest Well or Restart again if you want to proceed."
                return {
                    "ok": False,
                    "spoken_reply": msg,
                    "action": action,
                    "awake": True,
                    "continue_listening": True,
                    "show_live": live_flag,
                    "status": self.get_hud_status_dict(),
                }
            if busy_name is not None:
                msg = f"I'm currently busy running {busy_name}."
                return {
                    "ok": False,
                    "spoken_reply": msg,
                    "action": action,
                    "awake": True,
                    "continue_listening": True,
                    "show_live": live_flag,
                    "status": self.get_hud_status_dict(),
                }
            if confirm_kind == "restart":
                msg_id = self._safe_send(
                    f"🔄 Starting KABOOM - Restart on {self.hostname}...",
                    reply_markup=build_cancel_restart_keyboard(),
                )
                self._start_worker(target=self._run_restart_worker, args=(msg_id, False))
            else:
                msg_id = self._safe_send(
                    f"🔄 Starting KABOOM - Rest Well on {self.hostname}...",
                    reply_markup=build_cancel_shutdown_keyboard(),
                )
                self._start_worker(target=self._run_rest_well_worker, args=(msg_id, False))
            return {
                "ok": True,
                "spoken_reply": "",
                "action": action,
                "awake": True,
                "continue_listening": True,
                "show_live": live_flag,
                "status": self.get_hud_status_dict(),
            }

        return {
            "ok": False,
            "spoken_reply": "",
            "action": action,
            "awake": True,
            "continue_listening": True,
            "show_live": live_flag,
            "status": self.get_hud_status_dict(),
        }

    def handle_hud_command(
        self,
        text: str,
        from_voice: bool = False,
        require_wake_word: bool = False,
        defer_execution: bool = False,
        strict_keywords: bool = False,
        multi_chunk_prompt: bool = False,
    ) -> dict[str, Any]:
        """Process a two-way conversational turn from the DeeDee Voice HUD."""
        self._maybe_reload_voice_config()
        now = time.monotonic()
        with self._state_lock:
            confirm_pending = bool(self._pending_confirm_nonce and now <= self._pending_confirm_expires)
            confirm_action = self._pending_confirm_action
            busy_action = self._busy_action

        fg_ctx = self._foreground_ctx_fn() if self._enforce_hierarchy else None
        turn = self._assistant.respond(
            user_text=text,
            confirm_pending=confirm_pending,
            busy_action=busy_action,
            require_wake_word=require_wake_word,
            strict_keywords=strict_keywords,
            multi_chunk_prompt=multi_chunk_prompt,
            foreground_ctx=fg_ctx,
            confirm_action=confirm_action,
            inspect_fields_fn=self._inspect_fields_fn,
            inspect_ide_review_fn=self._inspect_ide_review_fn,
        )
        action = turn.action
        spoken = turn.spoken_reply
        prefix = f'🎤 "{text}"\n' if from_voice else ""
        show_live_out: Optional[bool] = turn.show_live

        if turn.ignored:
            return {
                "transcript": text if from_voice else "",
                "spoken_reply": "",
                "reply": "",
                "action": "none",
                "awake": turn.awake,
                "ignored": True,
                "show_live": None,
                "continue_listening": True,
                "expecting_long_speech": False,
                "prompt_mode": turn.prompt_mode,
                "prompt_has_text": turn.prompt_has_text,
                "pending_action_id": "",
                "status": self.get_hud_status_dict(),
            }

        def _finish(
            reply_text: str,
            spoken_text: Optional[str] = None,
            live_flag: Optional[bool] = show_live_out,
            keep_listening: bool = turn.continue_listening,
            awake_flag: bool = turn.awake,
            pending_action_id: str = "",
        ) -> dict[str, Any]:
            final_spoken = spoken_text if spoken_text is not None else spoken
            self._set_hud_reply(reply_text)
            return {
                "transcript": text if from_voice else "",
                "spoken_reply": final_spoken,
                "reply": reply_text,
                "action": action,
                "awake": awake_flag,
                "ignored": False,
                "show_live": live_flag,
                "continue_listening": keep_listening,
                "expecting_long_speech": bool(turn.expecting_long_speech),
                "prompt_mode": turn.prompt_mode,
                "prompt_has_text": bool(turn.prompt_has_text),
                "pending_action_id": pending_action_id,
                "status": self.get_hud_status_dict(),
            }

        # Pure conversation / greeting / prompt, folder, level, field & IDE review confirmation / standby
        if action in (
            "none",
            "stop_conversation",
            "await_prompt",
            "await_folder",
            "await_brightness",
            "await_volume",
            "await_field_type",
            "await_field_search",
            "await_ide_review_confirm",
            "prompt_append",
            "prompt_confirm",
        ):
            return _finish(f"{prefix}{spoken}", spoken_text=spoken)

        # Program Assistant Actions (One Task At A Time)
        if action in (
            "open_app",
            "open_website",
            "browser_new_tab",
            "browser_incognito",
            "media_control",
            "spotify_control",
            "control_brightness",
            "control_volume",
            "take_screenshot",
            "smart_close",
            "window_state",
            "open_project",
            "open_chat_panel",
            "close_window",
            "switch_window",
            "switch_tab",
            "close_tab",
            "send_ai_prompt",
            "type_text_field",
            "search_field",
            "press_enter",
            "ide_review_action",
        ):
            live_flag = True if self._should_show_live_for_action(turn.show_live) else turn.show_live
            if live_flag:
                with self._state_lock:
                    self._hud_live_requested = True
            if defer_execution:
                action_id = self._queue_pending_hud_action(action, turn.params, live_flag)
                return _finish(f"{prefix}{spoken}", spoken_text=spoken, live_flag=live_flag, pending_action_id=action_id)
            res = self._execute_desktop_assistant_action(action, turn.params)
            if res.ok:
                return _finish(f"{prefix}✅ {spoken}", spoken_text=spoken, live_flag=live_flag)
            err_spoken = res.summary
            return _finish(f"{prefix}⚠️ {err_spoken}", spoken_text=err_spoken, live_flag=live_flag)

        if action == "cancel":
            with self._state_lock:
                active = self._busy_action
                had_pending = self._pending_confirm_nonce is not None
                self._pending_confirm_nonce = None
                self._pending_confirm_action = "rest_well"
                self._pending_confirm_expires = 0.0
                self._pending_confirm_visual = None
                self._pending_hud_action = None
            if active in ("Rest Well", "Restart"):
                self._cancel_shutdown_event.set()
                return _finish(f"{prefix}🛑 {spoken}")
            if had_pending:
                return _finish(f"{prefix}✅ {spoken}")
            return _finish(f"{prefix}{spoken}")

        if action == "confirm":
            if defer_execution:
                with self._state_lock:
                    expected = self._pending_confirm_nonce
                    expires = self._pending_confirm_expires
                    confirm_visual = self._pending_confirm_visual
                    busy_name = self._busy_action
                if not expected or now > expires:
                    msg = "There's no pending confirmation right now, or it expired. Say Rest Well or Restart first."
                    return _finish(f"{prefix}{msg}", spoken_text=msg)
                if busy_name is not None:
                    msg = f"I'm currently busy running {busy_name}."
                    return _finish(f"{prefix}⏳ {msg}", spoken_text=msg)
                live_flag = True if self._should_show_live_for_action(confirm_visual) else None
                if live_flag:
                    with self._state_lock:
                        self._hud_live_requested = True
                action_id = self._queue_pending_hud_action("confirm", {}, live_flag)
                return _finish(f"{prefix}🔄 {spoken}", live_flag=live_flag, pending_action_id=action_id)

            expired = False
            busy_name = None
            confirm_visual = None
            confirm_kind = "rest_well"
            with self._state_lock:
                expected = self._pending_confirm_nonce
                expires = self._pending_confirm_expires
                confirm_visual = self._pending_confirm_visual
                confirm_kind = self._pending_confirm_action
                self._pending_confirm_nonce = None
                self._pending_confirm_action = "rest_well"
                self._pending_confirm_expires = 0.0
                self._pending_confirm_visual = None
                if not expected or now > expires:
                    expired = True
                elif self._busy_action is not None:
                    busy_name = self._busy_action
                else:
                    self._busy_action = "Restart" if confirm_kind == "restart" else "Rest Well"
                    self._cancel_shutdown_event.clear()

            if expired:
                msg = "There's no pending confirmation right now, or it expired. Say Rest Well or Restart first."
                return _finish(f"{prefix}{msg}", spoken_text=msg)
            if busy_name is not None:
                msg = f"I'm currently busy running {busy_name}."
                return _finish(f"{prefix}⏳ {msg}", spoken_text=msg)

            live_flag = True if self._should_show_live_for_action(confirm_visual) else None
            if live_flag:
                with self._state_lock:
                    self._hud_live_requested = True
            if confirm_kind == "restart":
                msg_id = self._safe_send(f"🔄 Starting KABOOM - Restart on {self.hostname}...", reply_markup=build_cancel_restart_keyboard())
                self._start_worker(target=self._run_restart_worker, args=(msg_id, False))
            else:
                msg_id = self._safe_send(f"🔄 Starting KABOOM - Rest Well on {self.hostname}...", reply_markup=build_cancel_shutdown_keyboard())
                self._start_worker(target=self._run_rest_well_worker, args=(msg_id, False))
            return _finish(f"{prefix}🔄 {spoken}", live_flag=live_flag)

        if action in ("rest_well", "restart"):
            busy_name = None
            nonce = ""
            with self._state_lock:
                if self._busy_action is not None:
                    busy_name = self._busy_action
                else:
                    nonce = secrets.token_hex(8)
                    self._pending_confirm_nonce = nonce
                    self._pending_confirm_action = action
                    self._pending_confirm_expires = time.monotonic() + CONFIRM_EXPIRY_SECONDS
                    self._pending_confirm_visual = turn.show_live
            if busy_name is not None:
                msg = f"I'm currently busy running {busy_name}."
                return _finish(f"{prefix}⏳ {msg}", spoken_text=msg)

            live_flag = True if turn.show_live is True else None
            return _finish(f"{prefix}⚠️ {spoken}", live_flag=live_flag)

        if action == "wake_up":
            live_flag = True if self._should_show_live_for_action(turn.show_live) else None
            if defer_execution:
                with self._state_lock:
                    busy_name = self._busy_action
                if busy_name is not None:
                    msg = f"I'm currently busy running {busy_name}."
                    return _finish(f"{prefix}⏳ {msg}", spoken_text=msg)
                if live_flag:
                    with self._state_lock:
                        self._hud_live_requested = True
                action_id = self._queue_pending_hud_action("wake_up", {}, live_flag)
                return _finish(f"{prefix}🔄 {spoken}", live_flag=live_flag, pending_action_id=action_id)

            busy_name = None
            with self._state_lock:
                if self._busy_action is not None:
                    busy_name = self._busy_action
                else:
                    self._busy_action = "Wake Up"
            if busy_name is not None:
                msg = f"I'm currently busy running {busy_name}."
                return _finish(f"{prefix}⏳ {msg}", spoken_text=msg)
            if live_flag:
                with self._state_lock:
                    self._hud_live_requested = True
            msg_id = self._safe_send(f"🔄 Running KABOOM Wake Up on {self.hostname}...", reply_markup=None)
            self._start_worker(target=self._run_wake_up_worker, args=(msg_id, False, False))
            return _finish(f"{prefix}🔄 {spoken}", live_flag=live_flag)

        if action in ("dry_run_rest_well", "dry_run_restart"):
            if defer_execution:
                action_id = self._queue_pending_hud_action(action, {}, None)
                return _finish(f"{prefix}🔄 {spoken}", pending_action_id=action_id)
            busy_name = None
            is_restart = action == "dry_run_restart"
            with self._state_lock:
                if self._busy_action is not None:
                    busy_name = self._busy_action
                else:
                    self._busy_action = "Restart Dry Run" if is_restart else "Rest Well Dry Run"
            if busy_name is not None:
                msg = f"I'm currently busy running {busy_name}."
                return _finish(f"{prefix}⏳ {msg}", spoken_text=msg)
            worker = self._run_restart_dry_run_worker if is_restart else self._run_rest_well_dry_run_worker
            self._start_worker(target=worker, args=(None,))
            return _finish(f"{prefix}🔄 {spoken}")

        if action == "dry_run_wake_up":
            if defer_execution:
                action_id = self._queue_pending_hud_action("dry_run_wake_up", {}, None)
                return _finish(f"{prefix}🔄 {spoken}", pending_action_id=action_id)
            busy_name = None
            with self._state_lock:
                if self._busy_action is not None:
                    busy_name = self._busy_action
                else:
                    self._busy_action = "Wake Up Dry Run"
            if busy_name is not None:
                msg = f"I'm currently busy running {busy_name}."
                return _finish(f"{prefix}⏳ {msg}", spoken_text=msg)
            self._start_worker(target=self._run_wake_up_worker, args=(None, True, False))
            return _finish(f"{prefix}🔄 {spoken}")

        if action in ("visual_monitor_on", "live_screen", "screenshot"):
            if action == "visual_monitor_on":
                with self._live_lock:
                    self._visual_monitor_enabled = True
            with self._state_lock:
                self._hud_live_requested = True
            return _finish(f"{prefix}👁️ {spoken}", live_flag=True)

        if action == "visual_monitor_off":
            with self._live_lock:
                self._visual_monitor_enabled = False
            self.stop_live_screen(wait=False)
            with self._state_lock:
                self._hud_live_requested = False
            return _finish(f"{prefix}🙈 {spoken}", live_flag=False)

        if action == "status":
            spoken_status = self._build_spoken_status_summary()
            return _finish(f"{prefix}{self.build_status_text()}", spoken_text=spoken_status)

        if action in ("menu", "dry_run_menu"):
            return _finish(f"{prefix}{self.build_status_text()}", spoken_text=spoken)

        return _finish(f"{prefix}{spoken}")

    def _read_config_mtime(self) -> float:
        if self._config_path is None:
            return 0.0
        try:
            return self._config_path.stat().st_mtime
        except OSError:
            return 0.0

    def _maybe_reload_voice_config(self) -> None:
        """Hot-reload Groq API key & wake-name if the user runs `--setup-voice` while running."""
        if self._config_path is None:
            return
        mtime = self._read_config_mtime()
        if mtime <= 0.0 or mtime == self._config_mtime:
            return
        try:
            fresh, _ = load_remote_config(config_path=self._config_path)
        except (FileNotFoundError, RemoteConfigError):
            return
        self._config_mtime = mtime
        self.config.groq_api_key = fresh.groq_api_key
        self.config.voice_assistant_name = fresh.voice_assistant_name
        self.config.voice_model = fresh.voice_model
        self.config.owner_name = fresh.owner_name
        self.config.llm_model = fresh.llm_model
        self.config.ai_chat_shortcut = fresh.ai_chat_shortcut
        if not self._custom_transcriber:
            self.close_transcriber()
            self._transcriber = self._build_default_transcriber(
                groq_api_key=fresh.groq_api_key,
                voice_model=fresh.voice_model,
            )
        if not self._custom_intent_parser:
            self._intent_parser = RuleBasedIntentParser(assistant_name=fresh.voice_assistant_name)
        if not self._custom_assistant:
            self._assistant.update_profile(
                assistant_name=fresh.voice_assistant_name,
                owner_name=fresh.owner_name,
                groq_api_key=fresh.groq_api_key,
                llm_model=fresh.llm_model,
            )
        self.logger.info(
            "Hot-reloaded voice configuration (assistant=%s, voice_notes=%s).",
            self.config.voice_assistant_name,
            "enabled" if self._transcriber is not None else "disabled",
        )

    # --- Security / Authorization ---

    def _extract_event_meta(self, update: dict[str, Any]) -> tuple[Optional[int], Optional[int], str]:
        """Return (from_user_id, chat_id, chat_type) for a message or callback_query."""
        if "callback_query" in update and isinstance(update["callback_query"], dict):
            cb = update["callback_query"]
            sender = cb.get("from") if isinstance(cb.get("from"), dict) else {}
            msg = cb.get("message") if isinstance(cb.get("message"), dict) else {}
            chat = msg.get("chat") if isinstance(msg.get("chat"), dict) else {}
            return sender.get("id"), chat.get("id"), str(chat.get("type", ""))
        if "message" in update and isinstance(update["message"], dict):
            msg = update["message"]
            sender = msg.get("from") if isinstance(msg.get("from"), dict) else {}
            chat = msg.get("chat") if isinstance(msg.get("chat"), dict) else {}
            return sender.get("id"), chat.get("id"), str(chat.get("type", ""))
        return None, None, ""

    def is_authorized(self, update: dict[str, Any]) -> bool:
        """Strictly verify private DM from the single configured Telegram owner."""
        uid, cid, chat_type = self._extract_event_meta(update)
        if chat_type != "private":
            return False
        return uid == self.config.authorized_user_id and cid == self.config.authorized_chat_id

    # --- Safe Status Builders (Zero URLs or Secrets) ---

    def build_status_text(self) -> str:
        self._maybe_reload_voice_config()
        with self._state_lock:
            busy = self._busy_action

        with self._live_lock:
            visual_on = self._visual_monitor_enabled
            live_active = self._live_thread is not None and self._live_thread.is_alive()

        engine = self._voice_engine_label()
        voice_state = (
            f"Ready ({self.config.voice_assistant_name} / {engine})"
            if self._transcriber is not None and engine
            else f"Text ready (install faster-whisper or run --setup-voice for {self.config.voice_assistant_name} voice)"
        )
        monitor_state = (
            "LIVE NOW"
            if live_active
            else ("ON (auto-show while operating)" if visual_on else "OFF (on-demand)")
        )
        lines = [
            f"💻 KABOOM Remote v{__version__}",
            f"Host: {self.hostname}",
            f"Uptime: {_format_uptime()}",
            f"State: {f'Running {busy}' if busy else 'Ready'}",
            f"Voice: {voice_state}",
            f"Visual Monitor: {monitor_state}",
        ]
        try:
            snap, _ = load_snapshot(snapshot_path=self.snapshot_path)
            total_tabs = sum(
                len(w.tabs)
                for app in snap.applications
                if app.is_browser and app.browser
                for w in app.browser.captured_windows
            )
            tab_info = f", {total_tabs} browser tab(s) captured" if total_tabs else ""
            lines.append(
                f"Latest snapshot: {snap.created_at} ({len(snap.applications)} app(s){tab_info})"
            )
        except FileNotFoundError:
            lines.append("Latest snapshot: none yet (run Rest Well first)")
        except SnapshotValidationError:
            lines.append("Latest snapshot: invalid/corrupted")
        return "\n".join(lines)

    def _safe_send(self, text: str, reply_markup: Optional[dict[str, Any]] = None) -> Optional[int]:
        try:
            return self.client.send_message(
                chat_id=self.config.authorized_chat_id,
                text=text,
                reply_markup=reply_markup,
            )
        except TelegramAPIError as exc:
            self.logger.warning("Failed to send Telegram message: %s", redact_token(str(exc), self.config.bot_token))
            return None

    def _safe_edit(
        self,
        message_id: Optional[int],
        text: str,
        reply_markup: Optional[dict[str, Any]] = None,
    ) -> None:
        if message_id is None:
            self._safe_send(text, reply_markup=reply_markup)
            return
        try:
            self.client.edit_message_text(
                chat_id=self.config.authorized_chat_id,
                message_id=message_id,
                text=text,
                reply_markup=reply_markup,
            )
        except TelegramAPIError as exc:
            self.logger.warning("Edit failed (%s); falling back to sendMessage.", redact_token(str(exc), self.config.bot_token))
            self._safe_send(text, reply_markup=reply_markup)

    def _safe_answer_cb(self, cb_id: str, text: str = "", show_alert: bool = False) -> None:
        try:
            self.client.answer_callback_query(cb_id, text=text, show_alert=show_alert)
        except TelegramAPIError as exc:
            self.logger.debug("answerCallbackQuery failed: %s", redact_token(str(exc), self.config.bot_token))

    # --- On-Demand Visual Monitoring (In-Memory Screen Capture + Live Card) ---

    def _should_show_live_for_action(self, modifier: Optional[bool]) -> bool:
        if modifier is not None:
            return bool(modifier)
        with self._live_lock:
            return self._visual_monitor_enabled

    def _send_single_screenshot(
        self,
        edit_message_id: Optional[int] = None,
        caption_prefix: str = "",
    ) -> Optional[int]:
        try:
            frame = self._capture_screen_fn()
        except ScreenLockedError:
            self._safe_send(
                f"{caption_prefix}🔒 Screen on {self.hostname} appears locked or asleep — unlock Windows first to view screen.",
                reply_markup=self._main_keyboard(),
            )
            return None
        except ScreenCaptureError as exc:
            self.logger.warning("Screen capture failed: %s", exc)
            self._safe_send(
                f"{caption_prefix}❌ Could not capture screen ({exc}).",
                reply_markup=self._main_keyboard(),
            )
            return None

        ts = datetime.now().strftime("%H:%M:%S")
        caption = f"{caption_prefix}📸 Screen ({self.hostname}) • {ts} ({frame.width}×{frame.height})"
        try:
            if edit_message_id is not None:
                self.client.edit_message_media_photo(
                    chat_id=self.config.authorized_chat_id,
                    message_id=edit_message_id,
                    photo_bytes=frame.png_bytes,
                    caption=caption,
                    reply_markup=build_screen_snapshot_keyboard(),
                )
                return edit_message_id
            return self.client.send_photo(
                chat_id=self.config.authorized_chat_id,
                photo_bytes=frame.png_bytes,
                caption=caption,
                reply_markup=build_screen_snapshot_keyboard(),
            )
        except TelegramAPIError as exc:
            self.logger.warning(
                "Failed sending screenshot: %s",
                redact_token(str(exc), self.config.bot_token, (self.config.groq_api_key,)),
            )
            self._safe_send("❌ Failed uploading screenshot to Telegram.", reply_markup=self._main_keyboard())
            return None
        finally:
            if self._background_mode:
                winapi.trim_working_set()

    def stop_live_screen(self, wait: bool = False) -> bool:
        """Stop any active live-screen updater thread cleanly."""
        with self._live_lock:
            ev = self._live_stop_event
            th = self._live_thread
            self._live_stop_event = None
        if ev is not None:
            ev.set()
        if wait and th is not None and th.is_alive() and th is not threading.current_thread():
            th.join(timeout=3.0)
        return ev is not None

    def start_live_screen(
        self,
        edit_message_id: Optional[int] = None,
        label: str = "",
        max_frames: Optional[int] = None,
        caption_prefix: str = "",
    ) -> Optional[int]:
        """Start spam-free in-place live screen monitoring on a single Telegram photo card."""
        self.stop_live_screen(wait=True)
        total_frames = max(1, int(max_frames if max_frames is not None else self._live_max_frames))

        try:
            first_frame = self._capture_screen_fn()
        except ScreenLockedError:
            self._safe_send(
                f"{caption_prefix}🔒 Screen on {self.hostname} appears locked or asleep — unlock Windows first for live view.",
                reply_markup=self._main_keyboard(),
            )
            return None
        except ScreenCaptureError as exc:
            self.logger.warning("Live screen initial capture failed: %s", exc)
            self._safe_send(
                f"{caption_prefix}❌ Could not start live screen ({exc}).",
                reply_markup=self._main_keyboard(),
            )
            return None

        ts = datetime.now().strftime("%H:%M:%S")
        label_part = f"\n{label}" if label else ""
        first_caption = f"{caption_prefix}👁️ Live Screen ({self.hostname}) • {ts} • Frame 1/{total_frames}{label_part}"
        first_markup = build_live_screen_keyboard() if total_frames > 1 else build_screen_snapshot_keyboard()

        try:
            if edit_message_id is not None:
                self.client.edit_message_media_photo(
                    chat_id=self.config.authorized_chat_id,
                    message_id=edit_message_id,
                    photo_bytes=first_frame.png_bytes,
                    caption=first_caption,
                    reply_markup=first_markup,
                )
                msg_id: Optional[int] = edit_message_id
            else:
                msg_id = self.client.send_photo(
                    chat_id=self.config.authorized_chat_id,
                    photo_bytes=first_frame.png_bytes,
                    caption=first_caption,
                    reply_markup=first_markup,
                )
        except TelegramAPIError as exc:
            self.logger.warning(
                "Failed sending initial live screen frame: %s",
                redact_token(str(exc), self.config.bot_token, (self.config.groq_api_key,)),
            )
            return None

        if msg_id is None or total_frames <= 1:
            if self._background_mode:
                winapi.trim_working_set()
            return msg_id

        stop_ev = threading.Event()
        thread = threading.Thread(
            target=self._live_screen_loop,
            args=(msg_id, stop_ev, total_frames, label, first_frame.png_bytes),
            daemon=True,
        )
        with self._live_lock:
            self._live_stop_event = stop_ev
            self._live_thread = thread
            self._live_message_id = msg_id
        thread.start()
        return msg_id

    def _live_screen_loop(
        self,
        message_id: int,
        stop_ev: threading.Event,
        total_frames: int,
        label: str,
        initial_frame_bytes: Optional[bytes] = None,
    ) -> None:
        last_frame_bytes: Optional[bytes] = initial_frame_bytes
        try:
            for idx in range(2, total_frames + 1):
                if stop_ev.wait(self._live_interval_seconds):
                    break
                try:
                    frame = self._capture_screen_fn()
                except ScreenLockedError:
                    self._safe_send(
                        f"🔒 Live view stopped — {self.hostname} screen is locked or asleep.",
                        reply_markup=self._main_keyboard(),
                    )
                    break
                except ScreenCaptureError as exc:
                    self.logger.warning("Live screen capture error on frame %d: %s", idx, exc)
                    break

                last_frame_bytes = frame.png_bytes
                ts = datetime.now().strftime("%H:%M:%S")
                is_last = idx == total_frames
                label_part = f"\n{label}" if label else ""
                if is_last:
                    caption = f"📸 Live Screen paused ({self.hostname}) • {ts} (tap Start Live View to continue){label_part}"
                    markup = build_screen_snapshot_keyboard()
                else:
                    caption = f"👁️ Live Screen ({self.hostname}) • {ts} • Frame {idx}/{total_frames}{label_part}"
                    markup = build_live_screen_keyboard()

                try:
                    self.client.edit_message_media_photo(
                        chat_id=self.config.authorized_chat_id,
                        message_id=message_id,
                        photo_bytes=frame.png_bytes,
                        caption=caption,
                        reply_markup=markup,
                    )
                except TelegramAPIError as exc:
                    if exc.status_code == 429:
                        # Respect Telegram flood-control gracefully
                        if stop_ev.wait(2.5):
                            break
                        continue
                    self.logger.warning(
                        "Live screen edit failed: %s",
                        redact_token(str(exc), self.config.bot_token, (self.config.groq_api_key,)),
                    )
                    break
            else:
                return

            # If stopped early by user, swap buttons cleanly back to snapshot controls
            if stop_ev.is_set() and last_frame_bytes is not None:
                ts = datetime.now().strftime("%H:%M:%S")
                try:
                    self.client.edit_message_media_photo(
                        chat_id=self.config.authorized_chat_id,
                        message_id=message_id,
                        photo_bytes=last_frame_bytes,
                        caption=f"📸 Live Screen stopped ({self.hostname}) • {ts}",
                        reply_markup=build_screen_snapshot_keyboard(),
                    )
                except TelegramAPIError:
                    pass
        finally:
            with self._live_lock:
                if self._live_stop_event is stop_ev:
                    self._live_stop_event = None
                    self._live_thread = None
            if self._background_mode:
                winapi.trim_working_set()

    def wait_for_live_screen(self, timeout: float = 5.0) -> None:
        """Wait for an active live-screen thread to finish (used by tests & shutdown)."""
        with self._live_lock:
            th = self._live_thread
        if th is not None and th.is_alive():
            th.join(timeout=timeout)

    # --- Action Workers ---

    def _run_wake_up_worker(self, message_id: Optional[int], dry_run: bool, show_live: bool = False) -> None:
        label = "Dry Run (Wake Up preview)" if dry_run else "Wake Up"
        if self._background_mode:
            winapi.set_efficiency_mode(False)
        if show_live and not dry_run:
            self.start_live_screen(label="🟢 Monitoring Wake Up...", max_frames=min(10, self._live_max_frames))
        try:
            try:
                snap, resolved_path = load_snapshot(snapshot_path=self.snapshot_path, logger=self.logger)
            except FileNotFoundError:
                self._safe_edit(
                    message_id,
                    f"⚠️ {label}: No workspace snapshot found yet.\nRun Rest Well first to capture your workspace.",
                    reply_markup=self._main_keyboard(),
                )
                return
            except SnapshotValidationError as exc:
                self._safe_edit(
                    message_id,
                    f"❌ {label}: Snapshot is invalid or corrupted ({exc}).",
                    reply_markup=self._main_keyboard(),
                )
                return

            report = restore_workspace(
                snapshot=snap,
                snapshot_path=resolved_path,
                logger=self.logger,
                dry_run=dry_run,
            )

            if report.blocked_by_lock:
                self._safe_edit(
                    message_id,
                    f"⏳ {label} skipped:\n{report.block_reason}",
                    reply_markup=self._main_keyboard(),
                )
                return

            header = "☀️ KABOOM Wake Up Dry Run Preview" if dry_run else "🟢 KABOOM - Wake Up complete!"
            verb = "Planned" if dry_run else "Restored"
            lines = [
                header,
                f"• {verb}: {len(report.restored)} | Skipped: {len(report.skipped)} | Failed: {len(report.failed)}",
            ]
            # Item summaries contain only app name + status/detail (zero URLs!)
            for item in report.items[:10]:
                icon = "✅" if item.status in ("restored", "planned") else ("⏭️" if item.status == "skipped" else "❌")
                lines.append(f"{icon} {item.name} — {item.detail}")
            if len(report.items) > 10:
                lines.append(f"… and {len(report.items) - 10} more app(s).")

            summary_text = "\n".join(lines)
            self._set_hud_reply(summary_text)
            if message_id is not None:
                self._safe_edit(message_id, summary_text, reply_markup=self._main_keyboard())
        except Exception as exc:
            self.logger.exception("Unhandled error in remote %s worker: %s", label, exc)
            err_txt = f"❌ {label} encountered an unexpected error ({exc}). Check remote.log."
            self._set_hud_reply(err_txt)
            if message_id is not None:
                self._safe_edit(message_id, err_txt, reply_markup=self._main_keyboard())
        finally:
            with self._state_lock:
                self._busy_action = None
            if self._background_mode:
                winapi.set_efficiency_mode(True)
                winapi.trim_working_set()

    def _run_rest_well_dry_run_worker(self, message_id: Optional[int], is_restart: bool = False) -> None:
        if self._background_mode:
            winapi.set_efficiency_mode(False)
        try:
            discovered = discover_user_applications(logger=self.logger)
            targets, _, _ = discovered
            app_report = close_user_applications(
                logger=self.logger,
                dry_run=True,
                pre_discovered=discovered,
                defer_multi_window_ides=True,
            )
            temp_report = clean_temp_directories(
                logger=self.logger,
                dry_run=True,
                extra_protected=[self.log_dir, self.snapshot_path.parent],
            )

            header = (
                f"🔄 KABOOM Restart Dry Run Preview ({self.hostname})"
                if is_restart
                else f"🌙 KABOOM Rest Well Dry Run Preview ({self.hostname})"
            )
            lines = [
                header,
                f"• Would close: {len(app_report.closed)} | Deferred/Protected: {len(app_report.skipped)}",
                f"• Temp would free: {format_bytes(temp_report.total_bytes_freed)} "
                f"({temp_report.total_files_deleted} file(s), {temp_report.total_dirs_deleted} folder(s))",
            ]
            if is_restart:
                lines.append("• Post-reboot: KABOOM - Wake Up would auto-recover your workspace on next login.")

            dirty_names = [t.name for t in targets if t.dirty_titles]
            if dirty_names:
                lines.append(f"⚠️ Unsaved-work marker detected: {', '.join(dirty_names[:5])}")

            if targets:
                lines.append("Open user apps detected:")
                for t in targets[:10]:
                    win_n = len(t.windows)
                    win_txt = f"{win_n} window" if win_n == 1 else f"{win_n} windows"
                    tags: list[str] = [win_txt]
                    if t.is_browser:
                        tags.append("browser")
                    if t.dirty_titles:
                        tags.append("unsaved marker")
                    elif t.is_unsaved_sensitive:
                        tags.append("editor/IDE safeguard")
                    lines.append(f"🔹 {t.name} ({', '.join(tags)})")
                if len(targets) > 10:
                    lines.append(f"… and {len(targets) - 10} more app(s).")
            else:
                lines.append("• No open user applications detected.")

            tail_action = "restart" if is_restart else "shutdown"
            lines.append(f"\nNo apps closed, no files deleted, no {tail_action} triggered.")
            summary_text = "\n".join(lines)
            self._set_hud_reply(summary_text)
            if message_id is not None:
                self._safe_edit(message_id, summary_text, reply_markup=self._main_keyboard())
        except Exception as exc:
            label = "Restart" if is_restart else "Rest Well"
            self.logger.exception("Unhandled error in remote %s dry-run worker: %s", label, exc)
            err_txt = f"❌ {label} Dry Run encountered an unexpected error ({exc}). Check remote.log."
            self._set_hud_reply(err_txt)
            if message_id is not None:
                self._safe_edit(message_id, err_txt, reply_markup=self._main_keyboard())
        finally:
            with self._state_lock:
                self._busy_action = None
            if self._background_mode:
                winapi.set_efficiency_mode(True)
                winapi.trim_working_set()

    def _run_restart_dry_run_worker(self, message_id: Optional[int]) -> None:
        self._run_rest_well_dry_run_worker(message_id, is_restart=True)

    def _run_rest_well_worker(self, message_id: Optional[int], show_live: bool = False) -> None:
        self._run_power_worker(message_id=message_id, show_live=show_live, is_restart=False)

    def _run_restart_worker(self, message_id: Optional[int], show_live: bool = False) -> None:
        self._run_power_worker(message_id=message_id, show_live=show_live, is_restart=True)

    def _run_power_worker(
        self,
        message_id: Optional[int],
        show_live: bool = False,
        is_restart: bool = False,
    ) -> None:
        title = "KABOOM - Restart" if is_restart else "KABOOM - Rest Well"
        noun = "Restart" if is_restart else "Shutdown"
        noun_lower = noun.lower()
        cancel_kb = build_cancel_restart_keyboard() if is_restart else build_cancel_shutdown_keyboard()
        if self._background_mode:
            winapi.set_efficiency_mode(False)
        if show_live:
            live_lbl = "🔄 Monitoring Restart..." if is_restart else "🔴 Monitoring Rest Well..."
            self.start_live_screen(label=live_lbl, max_frames=min(12, self._live_max_frames))
        try:
            self._safe_edit(
                message_id,
                f"🔄 Running {title} on {self.hostname}...\n"
                "1/4 Capturing workspace snapshot & closing apps...",
                reply_markup=cancel_kb,
            )

            discovered = discover_user_applications(logger=self.logger)
            targets, initial_skipped, _ = discovered
            snapshot = build_snapshot_from_targets(targets, initial_skipped=initial_skipped)
            has_open_apps = len(snapshot.applications) > 0
            prev_non_empty = (
                get_existing_non_empty_snapshot(snapshot_path=self.snapshot_path)
                if not has_open_apps
                else None
            )
            preserve_existing_snapshot = prev_non_empty is not None

            pre_close_saved = False
            if preserve_existing_snapshot:
                assert prev_non_empty is not None
                self.logger.info(
                    "Remote %s: 0 open apps — preserving existing workspace snapshot (%d app(s)) for Wake Up.",
                    title,
                    len(prev_non_empty.applications),
                )
            else:
                try:
                    save_snapshot_atomic(
                        snapshot,
                        snapshot_path=self.snapshot_path,
                        logger=self.logger,
                        preserve_backup=True,
                    )
                    pre_close_saved = True
                except Exception as exc:
                    self.logger.error("Remote %s: failed pre-close snapshot save: %s", title, exc)

            close_started_ts = time.time()
            app_report = close_user_applications(
                logger=self.logger,
                dry_run=False,
                grace_timeout=4.0,
                browser_grace_timeout=5.0,
                pre_discovered=discovered,
                defer_multi_window_ides=True,
            )

            if not preserve_existing_snapshot:
                try:
                    update_snapshot_with_closure_report(snapshot, app_report, logger=self.logger)
                    enrich_snapshot_with_browser_sessions(
                        snapshot,
                        targets=targets,
                        shutdown_started_ts=close_started_ts,
                        logger=self.logger,
                    )
                    save_snapshot_atomic(
                        snapshot,
                        snapshot_path=self.snapshot_path,
                        logger=self.logger,
                        preserve_backup=(not pre_close_saved),
                    )
                except Exception as exc:
                    self.logger.error("Remote %s: failed post-close snapshot update: %s", title, exc)

            temp_report = clean_temp_directories(
                logger=self.logger,
                dry_run=False,
                extra_protected=[self.log_dir, self.snapshot_path.parent],
            )

            total_tabs = sum(
                len(w.tabs)
                for app in snapshot.applications
                if app.is_browser and app.browser
                for w in app.browser.captured_windows
            )
            summary_lines = [
                f"• Closed: {len(app_report.closed)} | Skipped/Preserved: {len(app_report.skipped)}",
                f"• Temp freed: {format_bytes(temp_report.total_bytes_freed)}",
            ]
            if preserve_existing_snapshot and prev_non_empty is not None:
                summary_lines.append(
                    f"• Saved snapshot preserved ({len(prev_non_empty.applications)} app(s) ready for Wake Up)"
                )
            if total_tabs:
                summary_lines.append(f"• Browser tabs captured: {total_tabs}")
            if app_report.unsaved_skipped:
                unsaved_names = ", ".join(r.name for r in app_report.unsaved_skipped[:5])
                summary_lines.append(f"⚠️ Unsaved-work safeguard kept open: {unsaved_names}")

            if self._cancel_shutdown_event.is_set():
                self._safe_edit(
                    message_id,
                    f"✅ {noun} cancelled from Telegram!\n"
                    "Snapshot & cleanup finished safely; laptop stayed ON.\n"
                    + "\n".join(summary_lines),
                    reply_markup=self._main_keyboard(),
                )
                return

            countdown_sec = max(0, int(self.config.rest_well_countdown))
            if countdown_sec > 0:
                verb_ing = "Restarting" if is_restart else "Shutting down"
                self._safe_edit(
                    message_id,
                    f"⏳ {verb_ing} {self.hostname} in {countdown_sec}s...\n"
                    + "\n".join(summary_lines)
                    + "\n\nTap Cancel below (or press ESC on laptop) to abort.",
                    reply_markup=cancel_kb,
                )

            cd_result = run_countdown(
                seconds=countdown_sec,
                logger=self.logger,
                check_escape_fn=lambda: "Cancelled from Telegram" if self._cancel_shutdown_event.is_set() else None,
                use_global_escape=self._use_global_escape,
                render_fn=lambda _rem: None,
                action_label="Restarting Windows" if is_restart else "Shutting down Windows",
            )

            if cd_result.cancelled:
                cancel_txt = (
                    f"✅ {noun} cancelled ({cd_result.reason})!\n"
                    f"{self.hostname} stays ON.\n" + "\n".join(summary_lines)
                )
                self._set_hud_reply(cancel_txt)
                self._safe_edit(message_id, cancel_txt, reply_markup=self._main_keyboard())
                return

            recovery_armed = False
            if is_restart and has_open_apps:
                try:
                    arm_fn = self._arm_recovery_fn or arm_post_restart_recovery
                    arm_fn(
                        snapshot_path=self.snapshot_path,
                        source="remote_telegram",
                        notify_telegram=True,
                        marker_path=self._pending_marker_path,
                        result_path=self._recovery_result_path,
                        logger=self.logger,
                    )
                    recovery_armed = True
                except Exception as arm_exc:
                    self.logger.error("Remote Restart: failed arming post-restart auto-recovery: %s", arm_exc)
            elif is_restart and not has_open_apps:
                self.logger.info("Remote Restart: 0 open apps — skipping post-reboot auto-recovery.")

            self.stop_live_screen(wait=False)
            if is_restart:
                if has_open_apps:
                    action_txt = (
                        f"🔄 Restarting {self.hostname} now… Your workspace will auto-recover after login!\n"
                        + "\n".join(summary_lines)
                    )
                else:
                    action_txt = (
                        f"🔄 Restarting {self.hostname} now… (0 open apps — no auto-recovery popup on boot; "
                        "run Wake Up anytime to recover your saved workspace!)\n"
                        + "\n".join(summary_lines)
                    )
            else:
                action_txt = f"🔴 Shutting down {self.hostname} now… Rest well!\n" + "\n".join(summary_lines)
            self._set_hud_reply(action_txt)
            self._safe_edit(message_id, action_txt, reply_markup=None)
            if self._before_shutdown_hook is not None:
                try:
                    self._before_shutdown_hook()
                except Exception:
                    pass

            if is_restart:
                ok, detail = execute_restart(
                    logger=self.logger,
                    dry_run=False,
                    no_restart=False,
                    restart_fn=self._restart_fn,
                )
                if not ok:
                    if recovery_armed:
                        disarm_fn = self._disarm_recovery_fn or disarm_post_restart_recovery
                        try:
                            disarm_fn(marker_path=self._pending_marker_path, logger=self.logger)
                        except Exception:
                            pass
                    self._safe_send(
                        f"❌ Windows restart failed: {detail}",
                        reply_markup=self._main_keyboard(),
                    )
            else:
                ok, detail = execute_shutdown(
                    logger=self.logger,
                    dry_run=False,
                    no_shutdown=False,
                    shutdown_fn=self._shutdown_fn,
                )
                if not ok:
                    self._safe_send(
                        f"❌ Windows shutdown failed: {detail}",
                        reply_markup=self._main_keyboard(),
                    )
        except Exception as exc:
            self.logger.exception("Unhandled error in remote %s worker: %s", title, exc)
            self._safe_edit(
                message_id,
                f"❌ {noun_lower.title()} encountered an unexpected error ({exc}). Check remote.log.",
                reply_markup=self._main_keyboard(),
            )
        finally:
            self._cancel_shutdown_event.clear()
            with self._state_lock:
                self._busy_action = None
            if self._background_mode:
                winapi.set_efficiency_mode(True)
                winapi.trim_working_set()

    # --- Update Dispatch ---

    def handle_update(self, update: dict[str, Any]) -> None:
        """Process a single Telegram update after strict owner authorization."""
        if not self.is_authorized(update):
            uid, cid, chat_type = self._extract_event_meta(update)
            self.logger.warning(
                "Ignored unauthorized Telegram event (user_id=%s, chat_id=%s, type=%s).",
                uid,
                cid,
                chat_type,
            )
            return

        if "callback_query" in update and isinstance(update["callback_query"], dict):
            self._handle_callback(update["callback_query"])
        elif "message" in update and isinstance(update["message"], dict):
            self._handle_message(update["message"])

    def _handle_message(self, message: dict[str, Any]) -> None:
        self._maybe_reload_voice_config()
        if isinstance(message.get("voice"), dict):
            self._handle_voice_message(message["voice"])
            return

        raw_text = message.get("text")
        if not isinstance(raw_text, str):
            return
        parts = raw_text.strip().split()
        if not parts:
            return
        cmd = parts[0].lower().split("@")[0]

        if cmd in ("/start", "/menu", "/help"):
            self._safe_send(
                self.build_status_text() + "\n\nChoose an action (or send a voice/text command):",
                reply_markup=self._main_keyboard(),
            )
        elif cmd == "/status":
            self._safe_send(self.build_status_text(), reply_markup=self._main_keyboard())
        elif cmd == "/screen":
            self._send_single_screenshot()
        elif cmd == "/live":
            self.start_live_screen()
        elif cmd == "/cancel":
            self._cancel_pending_or_active_shutdown(prefix="")
        elif cmd.startswith("/"):
            self._safe_send(
                "Use the buttons below (or /menu, /status, /cancel, or send a voice/text command):",
                reply_markup=self._main_keyboard(),
            )
        else:
            self._dispatch_natural_command(raw_text.strip(), source="text")

    def _cancel_pending_or_active_shutdown(self, prefix: str = "") -> None:
        with self._state_lock:
            active = self._busy_action
            had_pending = self._pending_confirm_nonce is not None
            pending_act = self._pending_confirm_action
            self._pending_confirm_nonce = None
            self._pending_confirm_action = "rest_well"
            self._pending_confirm_expires = 0.0

        if active in ("Rest Well", "Restart"):
            self._cancel_shutdown_event.set()
            self._safe_send(f"{prefix}🛑 Cancel signal sent to {active} countdown.")
        elif had_pending:
            label = "Restart" if pending_act == "restart" else "Rest Well"
            self._safe_send(
                f"{prefix}✅ Cancelled pending {label} confirmation.",
                reply_markup=self._main_keyboard(),
            )
        else:
            self._safe_send(
                f"{prefix}No active shutdown or restart to cancel.",
                reply_markup=self._main_keyboard(),
            )

    def _handle_voice_message(self, voice: dict[str, Any]) -> None:
        if self._transcriber is None:
            self._safe_send(
                f"🎤 Voice notes for {self.config.voice_assistant_name} aren't configured yet.\n"
                "Run `.\\dist\\KABOOM-Remote.exe --setup-voice` on your PC to connect free Groq Whisper (~30s).\n\n"
                "Tip: You can already type or use phone keyboard dictation (e.g., \"DeeDee, status\" or \"wake up\")!",
                reply_markup=self._main_keyboard(),
            )
            return

        file_id = voice.get("file_id")
        if not isinstance(file_id, str) or not file_id.strip():
            self._safe_send("🎤 Received an invalid voice message.", reply_markup=self._main_keyboard())
            return

        duration = voice.get("duration", 0)
        if isinstance(duration, int) and duration > MAX_VOICE_DURATION_SECONDS:
            self._safe_send(
                f"🎤 Voice note is too long ({duration}s; max {MAX_VOICE_DURATION_SECONDS}s).",
                reply_markup=self._main_keyboard(),
            )
            return

        file_size = voice.get("file_size", 0)
        if isinstance(file_size, int) and file_size > MAX_VOICE_BYTES:
            self._safe_send(
                "🎤 Voice note is too large (max 5 MB).",
                reply_markup=self._main_keyboard(),
            )
            return

        try:
            meta = self.client.get_file(file_id)
            file_path = str(meta.get("file_path") or "").strip()
            if not file_path:
                raise TelegramAPIError("Telegram getFile returned no file_path.")
            audio_bytes = self.client.download_file(file_path, max_bytes=MAX_VOICE_BYTES)
        except TelegramAPIError as exc:
            self.logger.warning(
                "Failed downloading Telegram voice note: %s",
                redact_token(str(exc), self.config.bot_token, (self.config.groq_api_key,)),
            )
            self._safe_send(
                "❌ Couldn't download your voice note from Telegram. Please try again.",
                reply_markup=self._main_keyboard(),
            )
            return

        prompt_hint = ""
        if isinstance(self._intent_parser, RuleBasedIntentParser):
            prompt_hint = self._intent_parser.build_whisper_prompt_hint()

        try:
            transcript = self._transcriber.transcribe(
                audio_bytes=audio_bytes,
                filename=file_path,
                mime_type=str(voice.get("mime_type") or "audio/ogg"),
                prompt_hint=prompt_hint,
            )
        except VoiceTranscriptionError as exc:
            self.logger.warning(
                "Voice transcription failed: %s",
                redact_token(str(exc), self.config.bot_token, (self.config.groq_api_key,)),
            )
            self._safe_send(
                f"❌ Voice transcription failed ({redact_token(str(exc), self.config.bot_token, (self.config.groq_api_key,))}).",
                reply_markup=self._main_keyboard(),
            )
            return

        if not transcript.strip():
            self._safe_send(
                "🎤 Couldn't hear any speech in that voice note. Try again or use the buttons below:",
                reply_markup=self._main_keyboard(),
            )
            return

        self._dispatch_natural_command(transcript.strip(), source="voice")

    def _dispatch_natural_command(self, text: str, source: str = "text") -> None:
        plan = self._intent_parser.parse(text)
        heard_prefix = f'🎤 Heard: "{text}"\n' if source == "voice" else ""
        action = plan.primary_action

        # If an Antigravity Accept/Reject confirmation is active (and no Rest Well/Restart confirm/countdown is active),
        # let DeeDee's confirmation handler resolve "yes" / "confirm" / "cancel" directly!
        if action in ("confirm", "cancel") and self._assistant.has_pending_ide_review_confirm():
            now_chk = time.monotonic()
            with self._state_lock:
                power_active = bool(
                    (self._pending_confirm_nonce and now_chk <= self._pending_confirm_expires)
                    or self._busy_action in ("Rest Well", "Restart")
                )
            if not power_active:
                action = None

        if action == "cancel":
            self._cancel_pending_or_active_shutdown(prefix=heard_prefix)
            return

        if action == "confirm":
            now = time.monotonic()
            expired = False
            busy_name: Optional[str] = None
            confirm_visual: Optional[bool] = None
            confirm_kind = "rest_well"
            with self._state_lock:
                expected = self._pending_confirm_nonce
                expires = self._pending_confirm_expires
                confirm_visual = self._pending_confirm_visual
                confirm_kind = self._pending_confirm_action
                self._pending_confirm_nonce = None
                self._pending_confirm_action = "rest_well"
                self._pending_confirm_expires = 0.0
                self._pending_confirm_visual = None
                if not expected or now > expires:
                    expired = True
                elif self._busy_action is not None:
                    busy_name = self._busy_action
                else:
                    self._busy_action = "Restart" if confirm_kind == "restart" else "Rest Well"
                    self._cancel_shutdown_event.clear()

            if expired:
                self._safe_send(
                    f"{heard_prefix}No pending Rest Well confirmation (or Restart confirmation expired). Say \"Rest Well\" or \"Restart\" first.",
                    reply_markup=self._main_keyboard(),
                )
                return
            if busy_name is not None:
                self._safe_send(
                    f"{heard_prefix}⏳ Busy running {busy_name}.",
                    reply_markup=self._main_keyboard(),
                )
                return

            show_live = self._should_show_live_for_action(confirm_visual)
            if confirm_kind == "restart":
                msg_id = self._safe_send(
                    f"{heard_prefix}🔄 Starting KABOOM - Restart on {self.hostname}...",
                    reply_markup=build_cancel_restart_keyboard(),
                )
                self._start_worker(target=self._run_restart_worker, args=(msg_id, show_live))
            else:
                msg_id = self._safe_send(
                    f"{heard_prefix}🔄 Starting KABOOM - Rest Well on {self.hostname}...",
                    reply_markup=build_cancel_shutdown_keyboard(),
                )
                self._start_worker(target=self._run_rest_well_worker, args=(msg_id, show_live))
            return

        if action in ("rest_well", "restart"):
            is_restart = action == "restart"
            busy_name = None
            nonce = ""
            with self._state_lock:
                if self._busy_action is not None:
                    busy_name = self._busy_action
                else:
                    nonce = secrets.token_hex(8)
                    self._pending_confirm_nonce = nonce
                    self._pending_confirm_action = action
                    self._pending_confirm_expires = time.monotonic() + CONFIRM_EXPIRY_SECONDS
                    self._pending_confirm_visual = plan.visual_monitor

            if busy_name is not None:
                self._safe_send(
                    f"{heard_prefix}⏳ Busy running {busy_name}.",
                    reply_markup=self._main_keyboard(),
                )
                return

            if is_restart:
                live_note = "\n👁️ Live screen monitoring will run while Restart executes." if self._should_show_live_for_action(plan.visual_monitor) else ""
                self._safe_send(
                    f"{heard_prefix}⚠️ Confirm KABOOM - Restart on {self.hostname}?\n\n"
                    "This will save your workspace snapshot (including browser tabs), "
                    "gracefully close apps, clean temp files, restart Windows, and "
                    "automatically recover your workspace on next login."
                    f"{live_note}\n\n"
                    "Tap ✅ Confirm below or say \"confirm\" / \"oo\" within 30s.",
                    reply_markup=build_confirm_restart_keyboard(nonce),
                )
            else:
                live_note = "\n👁️ Live screen monitoring will run while Rest Well executes." if self._should_show_live_for_action(plan.visual_monitor) else ""
                self._safe_send(
                    f"{heard_prefix}⚠️ Confirm KABOOM - Rest Well on {self.hostname}?\n\n"
                    "This will save your workspace snapshot (including browser tabs), "
                    "gracefully close apps, clean temp files, and shut down Windows."
                    f"{live_note}\n\n"
                    "Tap ✅ Confirm below or say \"confirm\" / \"oo\" within 30s.",
                    reply_markup=build_confirm_rest_well_keyboard(nonce),
                )
            return

        if action == "wake_up":
            busy_name = None
            with self._state_lock:
                if self._busy_action is not None:
                    busy_name = self._busy_action
                else:
                    self._busy_action = "Wake Up"
            if busy_name is not None:
                self._safe_send(f"{heard_prefix}⏳ Busy running {busy_name}.", reply_markup=self._main_keyboard())
                return
            show_live = self._should_show_live_for_action(plan.visual_monitor)
            msg_id = self._safe_send(
                f"{heard_prefix}🔄 Running KABOOM Wake Up on {self.hostname}...",
                reply_markup=None,
            )
            self._start_worker(target=self._run_wake_up_worker, args=(msg_id, False, show_live))
            return

        if action == "visual_monitor_on":
            with self._live_lock:
                self._visual_monitor_enabled = True
            self.start_live_screen(
                label="👁️ Visual Monitoring Mode ON (auto-shows while operating)",
                caption_prefix=heard_prefix,
            )
            return

        if action == "visual_monitor_off":
            with self._live_lock:
                self._visual_monitor_enabled = False
            was_running = self.stop_live_screen(wait=True)
            msg = (
                f"{heard_prefix}🙈 Live screen stopped & Visual Monitoring Mode turned OFF."
                if was_running
                else f"{heard_prefix}🙈 Visual Monitoring Mode turned OFF (on-demand only)."
            )
            self._safe_send(msg, reply_markup=self._main_keyboard())
            return

        if action == "live_screen":
            self.start_live_screen(caption_prefix=heard_prefix)
            return

        if action == "screenshot":
            self._send_single_screenshot(caption_prefix=heard_prefix)
            return

        if action in ("dry_run_rest_well", "dry_run_restart"):
            is_restart = action == "dry_run_restart"
            busy_name = None
            with self._state_lock:
                if self._busy_action is not None:
                    busy_name = self._busy_action
                else:
                    self._busy_action = "Restart Dry Run" if is_restart else "Rest Well Dry Run"
            if busy_name is not None:
                self._safe_send(f"{heard_prefix}⏳ Busy running {busy_name}.", reply_markup=self._main_keyboard())
                return
            msg_id = self._safe_send(
                f"{heard_prefix}🔄 Scanning open apps & temp files on {self.hostname} ({'Restart ' if is_restart else ''}Dry Run)...",
                reply_markup=None,
            )
            worker = self._run_restart_dry_run_worker if is_restart else self._run_rest_well_dry_run_worker
            self._start_worker(target=worker, args=(msg_id,))
            return

        if action == "dry_run_wake_up":
            busy_name = None
            with self._state_lock:
                if self._busy_action is not None:
                    busy_name = self._busy_action
                else:
                    self._busy_action = "Wake Up Dry Run"
            if busy_name is not None:
                self._safe_send(f"{heard_prefix}⏳ Busy running {busy_name}.", reply_markup=self._main_keyboard())
                return
            msg_id = self._safe_send(
                f"{heard_prefix}🔄 Running KABOOM Wake Up Dry Run on {self.hostname}...",
                reply_markup=None,
            )
            self._start_worker(target=self._run_wake_up_worker, args=(msg_id, True))
            return

        if action == "dry_run_menu":
            self._safe_send(
                f"{heard_prefix}🧪 Dry Run Preview on {self.hostname}\n\n"
                "Choose what to simulate (100% read-only):",
                reply_markup=build_dry_run_menu_keyboard(),
            )
            return

        if action == "status":
            self._safe_send(
                f"{heard_prefix}{self.build_status_text()}",
                reply_markup=self._main_keyboard(),
            )
            return

        if action == "menu":
            self._safe_send(
                f"{heard_prefix}{self.build_status_text()}\n\nChoose an action:",
                reply_markup=self._main_keyboard(),
            )
            return

        # Fallback to DeeDee conversational brain & program assistant actions right in Telegram chat too!
        now = time.monotonic()
        with self._state_lock:
            confirm_pending = bool(self._pending_confirm_nonce and now <= self._pending_confirm_expires)
            confirm_action = self._pending_confirm_action
            busy_action = self._busy_action
        fg_ctx = self._foreground_ctx_fn() if self._enforce_hierarchy else None
        turn = self._assistant.respond(
            text,
            confirm_pending=confirm_pending,
            busy_action=busy_action,
            foreground_ctx=fg_ctx,
            confirm_action=confirm_action,
            inspect_fields_fn=self._inspect_fields_fn,
            inspect_ide_review_fn=self._inspect_ide_review_fn,
        )
        if turn.action in (
            "open_app",
            "open_website",
            "browser_new_tab",
            "browser_incognito",
            "media_control",
            "spotify_control",
            "control_brightness",
            "control_volume",
            "take_screenshot",
            "smart_close",
            "window_state",
            "open_project",
            "open_chat_panel",
            "close_window",
            "switch_window",
            "switch_tab",
            "close_tab",
            "send_ai_prompt",
            "type_text_field",
            "search_field",
            "press_enter",
            "ide_review_action",
        ):
            res = self._execute_desktop_assistant_action(turn.action, turn.params)
            if self._should_show_live_for_action(turn.show_live):
                self.start_live_screen(label=f"⚡ {res.summary}", max_frames=min(8, self._live_max_frames))
            icon = "✅" if res.ok else "⚠️"
            msg = f"{heard_prefix}{icon} {turn.spoken_reply if res.ok else res.summary}"
            self._safe_send(msg, reply_markup=self._main_keyboard())
            return

        self._safe_send(
            f"{heard_prefix}💬 {turn.spoken_reply}",
            reply_markup=self._main_keyboard(),
        )

    def _handle_callback(self, cb: dict[str, Any]) -> None:
        cb_id = str(cb.get("id", ""))
        data = str(cb.get("data", ""))
        msg = cb.get("message") if isinstance(cb.get("message"), dict) else {}
        message_id = msg.get("message_id") if isinstance(msg.get("message_id"), int) else None

        if data == "show_status":
            self._safe_answer_cb(cb_id, "Status refreshed")
            self._safe_edit(message_id, self.build_status_text(), reply_markup=self._main_keyboard())
            return

        if data == "send_menu_new":
            self._safe_answer_cb(cb_id)
            self._safe_send(
                self.build_status_text() + "\n\nChoose an action:",
                reply_markup=self._main_keyboard(),
            )
            return

        if data == "snap_screen":
            self._safe_answer_cb(cb_id, "Capturing screen...")
            self._send_single_screenshot()
            return

        if data == "snap_screen_refresh":
            self._safe_answer_cb(cb_id, "Refreshing screen...")
            self.stop_live_screen(wait=True)
            self._send_single_screenshot(edit_message_id=message_id)
            return

        if data == "start_live_screen":
            self._safe_answer_cb(cb_id, "Starting live screen...")
            # Only edit in-place if tapped from an existing photo message (has 'photo' key)
            edit_id = message_id if isinstance(msg.get("photo"), list) else None
            self.start_live_screen(edit_message_id=edit_id)
            return

        if data == "stop_live_screen":
            was_running = self.stop_live_screen(wait=True)
            self._safe_answer_cb(cb_id, "Live view stopped" if was_running else "Live view not active")
            return

        if data == "back_to_menu":
            self._safe_answer_cb(cb_id)
            self._safe_edit(
                message_id,
                self.build_status_text() + "\n\nChoose an action:",
                reply_markup=self._main_keyboard(),
            )
            return

        if data == "prompt_dry_run":
            with self._state_lock:
                busy_name = self._busy_action
            if busy_name is not None:
                self._safe_answer_cb(cb_id, f"Busy running {busy_name}", show_alert=True)
                return
            self._safe_answer_cb(cb_id, "Choose preview type")
            self._safe_edit(
                message_id,
                f"🧪 Dry Run Preview on {self.hostname}\n\n"
                "Choose what to simulate (100% read-only — nothing will close, launch, or delete):",
                reply_markup=build_dry_run_menu_keyboard(),
            )
            return

        if data == "cancel_prompt":
            with self._state_lock:
                self._pending_confirm_nonce = None
                self._pending_confirm_action = "rest_well"
                self._pending_confirm_expires = 0.0
            self._safe_answer_cb(cb_id, "Cancelled")
            self._safe_edit(message_id, self.build_status_text(), reply_markup=self._main_keyboard())
            return

        if data == "cancel_shutdown":
            with self._state_lock:
                active = self._busy_action
            if active in ("Rest Well", "Restart"):
                self._cancel_shutdown_event.set()
                self._safe_answer_cb(cb_id, f"Cancelling {active.lower()}...")
            else:
                self._safe_answer_cb(cb_id, "No active shutdown or restart")
            return

        if data in ("prompt_rest_well", "prompt_restart"):
            is_restart = data == "prompt_restart"
            busy_name: Optional[str] = None
            nonce = ""
            with self._state_lock:
                if self._busy_action is not None:
                    busy_name = self._busy_action
                else:
                    nonce = secrets.token_hex(8)
                    self._pending_confirm_nonce = nonce
                    self._pending_confirm_action = "restart" if is_restart else "rest_well"
                    self._pending_confirm_expires = time.monotonic() + CONFIRM_EXPIRY_SECONDS
                    self._pending_confirm_visual = None

            if busy_name is not None:
                self._safe_answer_cb(cb_id, f"Busy running {busy_name}", show_alert=True)
                return

            self._safe_answer_cb(cb_id, "Tap Confirm within 30s")
            if is_restart:
                self._safe_edit(
                    message_id,
                    f"⚠️ Confirm KABOOM - Restart on {self.hostname}?\n\n"
                    "This will save your workspace snapshot (including browser tabs), "
                    "gracefully close apps, clean temp files, restart Windows, and "
                    "automatically recover your workspace on next login.",
                    reply_markup=build_confirm_restart_keyboard(nonce),
                )
            else:
                self._safe_edit(
                    message_id,
                    f"⚠️ Confirm KABOOM - Rest Well on {self.hostname}?\n\n"
                    "This will save your workspace snapshot (including browser tabs), "
                    "gracefully close apps, clean temp files, and shut down Windows.",
                    reply_markup=build_confirm_rest_well_keyboard(nonce),
                )
            return

        if data.startswith("confirm_rw:") or data.startswith("confirm_rs:"):
            is_restart_cb = data.startswith("confirm_rs:")
            expected_kind = "restart" if is_restart_cb else "rest_well"
            supplied_nonce = data.split(":", 1)[1]
            now = time.monotonic()
            expired = False
            busy_name = None
            confirm_visual: Optional[bool] = None
            with self._state_lock:
                expected = self._pending_confirm_nonce
                pending_kind = self._pending_confirm_action
                expires = self._pending_confirm_expires
                confirm_visual = self._pending_confirm_visual
                # Always invalidate nonce on any attempt (single-use)
                self._pending_confirm_nonce = None
                self._pending_confirm_action = "rest_well"
                self._pending_confirm_expires = 0.0
                self._pending_confirm_visual = None

                if (
                    not expected
                    or pending_kind != expected_kind
                    or now > expires
                    or not secrets.compare_digest(supplied_nonce, expected)
                ):
                    expired = True
                elif self._busy_action is not None:
                    busy_name = self._busy_action
                else:
                    self._busy_action = "Restart" if is_restart_cb else "Rest Well"
                    self._cancel_shutdown_event.clear()

            if expired:
                label = "Restart" if is_restart_cb else "Rest Well"
                self._safe_answer_cb(cb_id, f"Confirmation expired — tap {label} again.", show_alert=True)
                self._safe_edit(message_id, self.build_status_text(), reply_markup=self._main_keyboard())
                return
            if busy_name is not None:
                self._safe_answer_cb(cb_id, f"Busy running {busy_name}", show_alert=True)
                return

            show_live = self._should_show_live_for_action(confirm_visual)
            if is_restart_cb:
                self._safe_answer_cb(cb_id, "Starting Restart...")
                self._start_worker(target=self._run_restart_worker, args=(message_id, show_live))
            else:
                self._safe_answer_cb(cb_id, "Starting Rest Well...")
                self._start_worker(target=self._run_rest_well_worker, args=(message_id, show_live))
            return

        if data in ("run_dry_run_rest_well", "run_dry_run_restart"):
            is_restart_dry = data == "run_dry_run_restart"
            busy_name = None
            with self._state_lock:
                if self._busy_action is not None:
                    busy_name = self._busy_action
                else:
                    self._busy_action = "Restart Dry Run" if is_restart_dry else "Rest Well Dry Run"

            if busy_name is not None:
                self._safe_answer_cb(cb_id, f"Busy running {busy_name}", show_alert=True)
                return

            label = "Restart" if is_restart_dry else "Rest Well"
            self._safe_answer_cb(cb_id, f"Running {label} preview...")
            self._safe_edit(
                message_id,
                f"🔄 Scanning open apps & temp files on {self.hostname} ({label} Dry Run)...",
                reply_markup=None,
            )
            worker = self._run_restart_dry_run_worker if is_restart_dry else self._run_rest_well_dry_run_worker
            self._start_worker(target=worker, args=(message_id,))
            return

        if data in ("run_wake_up", "run_dry_run", "run_dry_run_wake_up"):
            dry_run = data in ("run_dry_run", "run_dry_run_wake_up")
            action_name = "Wake Up Dry Run" if dry_run else "Wake Up"
            busy_name = None
            with self._state_lock:
                if self._busy_action is not None:
                    busy_name = self._busy_action
                else:
                    self._busy_action = action_name

            if busy_name is not None:
                self._safe_answer_cb(cb_id, f"Busy running {busy_name}", show_alert=True)
                return

            show_live = (not dry_run) and self._should_show_live_for_action(None)
            self._safe_answer_cb(cb_id, f"Starting {action_name}...")
            self._safe_edit(
                message_id,
                f"🔄 Running KABOOM {action_name} on {self.hostname}...",
                reply_markup=None,
            )
            self._start_worker(target=self._run_wake_up_worker, args=(message_id, dry_run, show_live))
            return

        self._safe_answer_cb(cb_id, "Unknown action")

    def _start_worker(self, target: Callable[..., None], args: tuple[Any, ...]) -> None:
        t = threading.Thread(target=target, args=args, daemon=True)
        self._worker_thread = t
        t.start()

    def wait_for_worker(self, timeout: float = 5.0) -> None:
        """Wait for any in-flight worker thread (used cleanly by tests and graceful shutdown)."""
        t = self._worker_thread
        if t is not None and t.is_alive():
            t.join(timeout=timeout)

    # --- Polling Lifecycle ---

    def flush_pending_updates(self) -> Optional[int]:
        """Discard any updates queued while the laptop was offline so stale taps never trigger."""
        updates = self.client.get_updates(offset=-1, timeout=0, limit=100)
        if not updates:
            return None
        max_id = max(int(u.get("update_id", 0)) for u in updates if isinstance(u, dict))
        self.logger.info("Flushed %d stale offline Telegram update(s) up to update_id=%d.", len(updates), max_id)
        return max_id + 1

    def _process_post_restart_recovery_on_startup(self) -> Optional[str]:
        """Report RunOnce auto-recovery results or execute fallback Wake Up after a KABOOM Restart.

        Returns an optional banner string to embed into the startup online notification.
        """
        rec_res = consume_recovery_result(result_path=self._recovery_result_path)
        if rec_res is not None and rec_res.notify_telegram:
            if rec_res.blocked_by_lock:
                return f"🔄 Post-restart auto-recovery skipped: {rec_res.block_reason}"
            lines = [
                f"🔄 Post-restart workspace auto-recovered! "
                f"(Restored: {rec_res.restored_count} | Skipped: {rec_res.skipped_count} | Failed: {rec_res.failed_count})"
            ]
            lines.extend(rec_res.summary_items[:6])
            return "\n".join(lines)

        # Safety-net fallback: if Windows RunOnce didn't fire (or was disabled) and a real
        # reboot occurred since KABOOM - Restart armed the marker, auto-recover right now!
        marker = claim_pending_restart_recovery(
            marker_path=self._pending_marker_path,
            require_reboot=True,
            logger=self.logger,
        )
        if marker is not None:
            with self._state_lock:
                if self._busy_action is None:
                    self._busy_action = "Wake Up"
                    can_start = True
                else:
                    can_start = False
            if can_start:
                msg_id = self._safe_send(
                    f"🔄 {self.hostname} restarted! Auto-recovering your workspace now...",
                    reply_markup=None,
                )
                self._start_worker(target=self._run_wake_up_worker, args=(msg_id, False, False))
                return "🔄 Post-restart auto-recovery started automatically."
        return None

    def send_startup_notification(self, extra_banner: Optional[str] = None) -> None:
        if not self.config.notify_on_startup:
            return
        banner = f"\n\n{extra_banner}" if extra_banner else ""
        self._safe_send(
            f"🟢 {self.hostname} is online!{banner}\n\n" + self.build_status_text(),
            reply_markup=self._main_keyboard(),
        )

    def run_forever(self, stop_event: Optional[threading.Event] = None) -> None:
        """Connect, flush stale offline updates, notify online, and poll Telegram resiliently."""
        stop = stop_event or threading.Event()
        offset: Optional[int] = None

        # Wait cleanly for network/Wi-Fi after Windows boot before flushing & notifying
        startup_backoff = 2.0
        connected = False
        while not stop.is_set() and not connected:
            try:
                offset = self.flush_pending_updates()
                if self._startup_hook is not None:
                    try:
                        url = self._startup_hook()
                        if url:
                            self.set_web_app_url(url)
                    except Exception as exc:
                        self.logger.warning("Startup WebApp tunnel hook failed: %s", exc)
                try:
                    self.client.set_my_commands(
                        [
                            {"command": "menu", "description": "Show KABOOM control buttons"},
                            {"command": "screen", "description": "Take an instant screen snapshot"},
                            {"command": "live", "description": "Start live-updating screen view"},
                            {"command": "status", "description": "Check laptop & snapshot status"},
                            {"command": "cancel", "description": "Cancel active shutdown/restart countdown"},
                        ]
                    )
                except TelegramAPIError:
                    pass
                with self._state_lock:
                    hud_url = self._web_app_url
                try:
                    if hud_url:
                        self.client.set_chat_menu_button(
                            chat_id=self.config.authorized_chat_id,
                            text=f"🎤 {self.config.voice_assistant_name}",
                            web_app_url=hud_url,
                        )
                    elif self._startup_hook is not None and hasattr(self.client, "clear_chat_menu_button"):
                        # Remove any stale dead tunnel URL from Telegram's chat menu button
                        self.client.clear_chat_menu_button(chat_id=self.config.authorized_chat_id)
                except TelegramAPIError:
                    pass
                recovery_banner = self._process_post_restart_recovery_on_startup()
                self.send_startup_notification(extra_banner=recovery_banner)
                connected = True
                if self._background_mode:
                    winapi.trim_working_set()
                self.logger.info("KABOOM Remote connected and polling Telegram.")
            except TelegramAPIError as exc:
                self.logger.warning(
                    "Waiting for network/Telegram API (%s); retrying in %.0fs.",
                    redact_token(str(exc), self.config.bot_token),
                    startup_backoff,
                )
                stop.wait(startup_backoff)
                startup_backoff = min(30.0, startup_backoff * 1.5)

        backoff = 2.0
        while not stop.is_set():
            try:
                updates = self.client.get_updates(offset=offset, timeout=self.config.poll_timeout)
                backoff = 2.0
                for upd in updates:
                    if not isinstance(upd, dict):
                        continue
                    uid = upd.get("update_id")
                    if isinstance(uid, int):
                        offset = uid + 1
                    self.handle_update(upd)
            except TelegramAPIError as exc:
                if stop.is_set():
                    break
                self.logger.warning(
                    "Telegram poll error (%s); retrying in %.0fs.",
                    redact_token(str(exc), self.config.bot_token),
                    backoff,
                )
                stop.wait(backoff)
                backoff = min(30.0, backoff * 1.5)
            except Exception as exc:
                if stop.is_set():
                    break
                self.logger.exception("Unexpected error in Telegram poll loop: %s", exc)
                stop.wait(backoff)
                backoff = min(30.0, backoff * 1.5)
