"""Core Telegram remote-control engine for KABOOM - Remote.

Enforces strict single-owner authorization (private chat only), flushes stale offline
updates on startup, requires single-use expiring confirmation for Rest Well, supports
live cancellation from both Telegram and laptop ESC, and never sends URLs or secrets.
"""

from __future__ import annotations

import logging
from pathlib import Path
import secrets
import socket
import threading
import time
from typing import Any, Callable, Optional

from kaboom import __version__, winapi
from kaboom.app_manager import close_user_applications, discover_user_applications
from kaboom.remote.config import RemoteConfig, RemoteConfigError, load_remote_config, redact_token
from kaboom.remote.intents import IntentParser, RuleBasedIntentParser
from kaboom.remote.telegram import TelegramAPIError, TelegramClient
from kaboom.remote.voice import (
    GroqWhisperTranscriber,
    MAX_VOICE_BYTES,
    MAX_VOICE_DURATION_SECONDS,
    VoiceTranscriber,
    VoiceTranscriptionError,
)
from kaboom.shared.paths import get_default_log_dir, get_default_snapshot_path
from kaboom.shared.snapshot import (
    SnapshotValidationError,
    build_snapshot_from_targets,
    enrich_snapshot_with_browser_sessions,
    load_snapshot,
    save_snapshot_atomic,
    update_snapshot_with_closure_report,
)
from kaboom.shutdown import execute_shutdown, run_countdown
from kaboom.temp_cleaner import clean_temp_directories, format_bytes
from kaboom.wakeup.restorer import restore_workspace


CONFIRM_EXPIRY_SECONDS = 30.0
REMOTE_MUTEX_NAME = "Local\\KABOOM_Remote_Singleton"


def build_main_keyboard() -> dict[str, Any]:
    return {
        "inline_keyboard": [
            [
                {"text": "🔴 Rest Well", "callback_data": "prompt_rest_well"},
                {"text": "🟢 Wake Up", "callback_data": "run_wake_up"},
            ],
            [
                {"text": "📊 Status", "callback_data": "show_status"},
                {"text": "🧪 Dry Run", "callback_data": "prompt_dry_run"},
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


def build_cancel_shutdown_keyboard() -> dict[str, Any]:
    return {
        "inline_keyboard": [
            [{"text": "🛑 Cancel Shutdown", "callback_data": "cancel_shutdown"}]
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
        use_global_escape: bool = True,
        hostname: Optional[str] = None,
        background_mode: bool = False,
        transcriber: Optional[VoiceTranscriber] = None,
        intent_parser: Optional[IntentParser] = None,
        config_path: Optional[Path] = None,
    ) -> None:
        self.config = config
        self.client = client
        self.logger = logger
        self.snapshot_path = Path(snapshot_path) if snapshot_path else get_default_snapshot_path()
        self.log_dir = Path(log_dir) if log_dir else get_default_log_dir()
        self._shutdown_fn = shutdown_fn
        self._use_global_escape = use_global_escape
        self.hostname = hostname or socket.gethostname()
        self._background_mode = background_mode
        self._config_path = Path(config_path) if config_path else None
        self._config_mtime: float = self._read_config_mtime()
        self._custom_transcriber = transcriber is not None
        self._custom_intent_parser = intent_parser is not None
        if transcriber is not None:
            self._transcriber: Optional[VoiceTranscriber] = transcriber
        elif config.groq_api_key:
            self._transcriber = GroqWhisperTranscriber(
                api_key=config.groq_api_key,
                model=config.voice_model,
            )
        else:
            self._transcriber = None
        self._intent_parser: IntentParser = intent_parser or RuleBasedIntentParser(
            assistant_name=config.voice_assistant_name
        )

        self._state_lock = threading.Lock()
        self._busy_action: Optional[str] = None
        self._pending_confirm_nonce: Optional[str] = None
        self._pending_confirm_expires: float = 0.0
        self._cancel_shutdown_event = threading.Event()
        self._worker_thread: Optional[threading.Thread] = None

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
        if not self._custom_transcriber:
            self._transcriber = (
                GroqWhisperTranscriber(api_key=fresh.groq_api_key, model=fresh.voice_model)
                if fresh.groq_api_key
                else None
            )
        if not self._custom_intent_parser:
            self._intent_parser = RuleBasedIntentParser(assistant_name=fresh.voice_assistant_name)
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

        voice_state = (
            f"Ready ({self.config.voice_assistant_name} / Groq Whisper)"
            if self._transcriber is not None
            else f"Text ready (run --setup-voice for {self.config.voice_assistant_name} voice notes)"
        )
        lines = [
            f"💻 KABOOM Remote v{__version__}",
            f"Host: {self.hostname}",
            f"Uptime: {_format_uptime()}",
            f"State: {f'Running {busy}' if busy else 'Ready'}",
            f"Voice: {voice_state}",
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

    # --- Action Workers ---

    def _run_wake_up_worker(self, message_id: Optional[int], dry_run: bool) -> None:
        label = "Dry Run (Wake Up preview)" if dry_run else "Wake Up"
        if self._background_mode:
            winapi.set_efficiency_mode(False)
        try:
            try:
                snap, resolved_path = load_snapshot(snapshot_path=self.snapshot_path, logger=self.logger)
            except FileNotFoundError:
                self._safe_edit(
                    message_id,
                    f"⚠️ {label}: No workspace snapshot found yet.\nRun Rest Well first to capture your workspace.",
                    reply_markup=build_main_keyboard(),
                )
                return
            except SnapshotValidationError as exc:
                self._safe_edit(
                    message_id,
                    f"❌ {label}: Snapshot is invalid or corrupted ({exc}).",
                    reply_markup=build_main_keyboard(),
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
                    reply_markup=build_main_keyboard(),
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

            self._safe_edit(message_id, "\n".join(lines), reply_markup=build_main_keyboard())
        except Exception as exc:
            self.logger.exception("Unhandled error in remote %s worker: %s", label, exc)
            self._safe_edit(
                message_id,
                f"❌ {label} encountered an unexpected error ({exc}). Check remote.log.",
                reply_markup=build_main_keyboard(),
            )
        finally:
            with self._state_lock:
                self._busy_action = None
            if self._background_mode:
                winapi.set_efficiency_mode(True)
                winapi.trim_working_set()

    def _run_rest_well_dry_run_worker(self, message_id: Optional[int]) -> None:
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

            lines = [
                f"🌙 KABOOM Rest Well Dry Run Preview ({self.hostname})",
                f"• Would close: {len(app_report.closed)} | Deferred/Protected: {len(app_report.skipped)}",
                f"• Temp would free: {format_bytes(temp_report.total_bytes_freed)} "
                f"({temp_report.total_files_deleted} file(s), {temp_report.total_dirs_deleted} folder(s))",
            ]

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

            lines.append("\nNo apps closed, no files deleted, no shutdown triggered.")
            self._safe_edit(message_id, "\n".join(lines), reply_markup=build_main_keyboard())
        except Exception as exc:
            self.logger.exception("Unhandled error in remote Rest Well dry-run worker: %s", exc)
            self._safe_edit(
                message_id,
                f"❌ Rest Well Dry Run encountered an unexpected error ({exc}). Check remote.log.",
                reply_markup=build_main_keyboard(),
            )
        finally:
            with self._state_lock:
                self._busy_action = None
            if self._background_mode:
                winapi.set_efficiency_mode(True)
                winapi.trim_working_set()

    def _run_rest_well_worker(self, message_id: Optional[int]) -> None:
        if self._background_mode:
            winapi.set_efficiency_mode(False)
        try:
            self._safe_edit(
                message_id,
                f"🔄 Running KABOOM - Rest Well on {self.hostname}...\n"
                "1/4 Capturing workspace snapshot & closing apps...",
                reply_markup=build_cancel_shutdown_keyboard(),
            )

            discovered = discover_user_applications(logger=self.logger)
            targets, initial_skipped, _ = discovered
            snapshot = build_snapshot_from_targets(targets, initial_skipped=initial_skipped)

            pre_close_saved = False
            try:
                save_snapshot_atomic(
                    snapshot,
                    snapshot_path=self.snapshot_path,
                    logger=self.logger,
                    preserve_backup=True,
                )
                pre_close_saved = True
            except Exception as exc:
                self.logger.error("Remote Rest Well: failed pre-close snapshot save: %s", exc)

            close_started_ts = time.time()
            app_report = close_user_applications(
                logger=self.logger,
                dry_run=False,
                grace_timeout=4.0,
                browser_grace_timeout=5.0,
                pre_discovered=discovered,
                defer_multi_window_ides=True,
            )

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
                self.logger.error("Remote Rest Well: failed post-close snapshot update: %s", exc)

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
            if total_tabs:
                summary_lines.append(f"• Browser tabs captured: {total_tabs}")
            if app_report.unsaved_skipped:
                unsaved_names = ", ".join(r.name for r in app_report.unsaved_skipped[:5])
                summary_lines.append(f"⚠️ Unsaved-work safeguard kept open: {unsaved_names}")

            if self._cancel_shutdown_event.is_set():
                self._safe_edit(
                    message_id,
                    "✅ Shutdown cancelled from Telegram!\n"
                    "Snapshot & cleanup finished safely; laptop stayed ON.\n"
                    + "\n".join(summary_lines),
                    reply_markup=build_main_keyboard(),
                )
                return

            countdown_sec = max(0, int(self.config.rest_well_countdown))
            if countdown_sec > 0:
                self._safe_edit(
                    message_id,
                    f"⏳ Shutting down {self.hostname} in {countdown_sec}s...\n"
                    + "\n".join(summary_lines)
                    + "\n\nTap Cancel below (or press ESC on laptop) to abort.",
                    reply_markup=build_cancel_shutdown_keyboard(),
                )

            cd_result = run_countdown(
                seconds=countdown_sec,
                logger=self.logger,
                check_escape_fn=lambda: "Cancelled from Telegram" if self._cancel_shutdown_event.is_set() else None,
                use_global_escape=self._use_global_escape,
                render_fn=lambda _rem: None,
            )

            if cd_result.cancelled:
                self._safe_edit(
                    message_id,
                    f"✅ Shutdown cancelled ({cd_result.reason})!\n"
                    f"{self.hostname} stays ON.\n" + "\n".join(summary_lines),
                    reply_markup=build_main_keyboard(),
                )
                return

            self._safe_edit(
                message_id,
                f"🔴 Shutting down {self.hostname} now… Rest well!\n" + "\n".join(summary_lines),
                reply_markup=None,
            )

            ok, detail = execute_shutdown(
                logger=self.logger,
                dry_run=False,
                no_shutdown=False,
                shutdown_fn=self._shutdown_fn,
            )
            if not ok:
                self._safe_send(
                    f"❌ Windows shutdown failed: {detail}",
                    reply_markup=build_main_keyboard(),
                )
        except Exception as exc:
            self.logger.exception("Unhandled error in remote Rest Well worker: %s", exc)
            self._safe_edit(
                message_id,
                f"❌ Rest Well encountered an unexpected error ({exc}). Check remote.log.",
                reply_markup=build_main_keyboard(),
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
                reply_markup=build_main_keyboard(),
            )
        elif cmd == "/status":
            self._safe_send(self.build_status_text(), reply_markup=build_main_keyboard())
        elif cmd == "/cancel":
            self._cancel_pending_or_active_shutdown(prefix="")
        elif cmd.startswith("/"):
            self._safe_send(
                "Use the buttons below (or /menu, /status, /cancel, or send a voice/text command):",
                reply_markup=build_main_keyboard(),
            )
        else:
            self._dispatch_natural_command(raw_text.strip(), source="text")

    def _cancel_pending_or_active_shutdown(self, prefix: str = "") -> None:
        with self._state_lock:
            active = self._busy_action
            had_pending = self._pending_confirm_nonce is not None
            self._pending_confirm_nonce = None
            self._pending_confirm_expires = 0.0

        if active == "Rest Well":
            self._cancel_shutdown_event.set()
            self._safe_send(f"{prefix}🛑 Cancel signal sent to Rest Well countdown.")
        elif had_pending:
            self._safe_send(
                f"{prefix}✅ Cancelled pending Rest Well confirmation.",
                reply_markup=build_main_keyboard(),
            )
        else:
            self._safe_send(
                f"{prefix}No active shutdown to cancel.",
                reply_markup=build_main_keyboard(),
            )

    def _handle_voice_message(self, voice: dict[str, Any]) -> None:
        if self._transcriber is None:
            self._safe_send(
                f"🎤 Voice notes for {self.config.voice_assistant_name} aren't configured yet.\n"
                "Run `.\\dist\\KABOOM-Remote.exe --setup-voice` on your PC to connect free Groq Whisper (~30s).\n\n"
                "Tip: You can already type or use phone keyboard dictation (e.g., \"DeeDee, status\" or \"wake up\")!",
                reply_markup=build_main_keyboard(),
            )
            return

        file_id = voice.get("file_id")
        if not isinstance(file_id, str) or not file_id.strip():
            self._safe_send("🎤 Received an invalid voice message.", reply_markup=build_main_keyboard())
            return

        duration = voice.get("duration", 0)
        if isinstance(duration, int) and duration > MAX_VOICE_DURATION_SECONDS:
            self._safe_send(
                f"🎤 Voice note is too long ({duration}s; max {MAX_VOICE_DURATION_SECONDS}s).",
                reply_markup=build_main_keyboard(),
            )
            return

        file_size = voice.get("file_size", 0)
        if isinstance(file_size, int) and file_size > MAX_VOICE_BYTES:
            self._safe_send(
                "🎤 Voice note is too large (max 5 MB).",
                reply_markup=build_main_keyboard(),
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
                reply_markup=build_main_keyboard(),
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
                reply_markup=build_main_keyboard(),
            )
            return

        if not transcript.strip():
            self._safe_send(
                "🎤 Couldn't hear any speech in that voice note. Try again or use the buttons below:",
                reply_markup=build_main_keyboard(),
            )
            return

        self._dispatch_natural_command(transcript.strip(), source="voice")

    def _dispatch_natural_command(self, text: str, source: str = "text") -> None:
        plan = self._intent_parser.parse(text)
        heard_prefix = f'🎤 Heard: "{text}"\n' if source == "voice" else ""
        action = plan.primary_action

        if action == "cancel":
            self._cancel_pending_or_active_shutdown(prefix=heard_prefix)
            return

        if action == "confirm":
            now = time.monotonic()
            expired = False
            busy_name: Optional[str] = None
            with self._state_lock:
                expected = self._pending_confirm_nonce
                expires = self._pending_confirm_expires
                self._pending_confirm_nonce = None
                self._pending_confirm_expires = 0.0
                if not expected or now > expires:
                    expired = True
                elif self._busy_action is not None:
                    busy_name = self._busy_action
                else:
                    self._busy_action = "Rest Well"
                    self._cancel_shutdown_event.clear()

            if expired:
                self._safe_send(
                    f"{heard_prefix}No pending Rest Well confirmation (or it expired). Say \"Rest Well\" first.",
                    reply_markup=build_main_keyboard(),
                )
                return
            if busy_name is not None:
                self._safe_send(
                    f"{heard_prefix}⏳ Busy running {busy_name}.",
                    reply_markup=build_main_keyboard(),
                )
                return

            msg_id = self._safe_send(
                f"{heard_prefix}🔄 Starting KABOOM - Rest Well on {self.hostname}...",
                reply_markup=build_cancel_shutdown_keyboard(),
            )
            self._start_worker(target=self._run_rest_well_worker, args=(msg_id,))
            return

        if action == "rest_well":
            busy_name = None
            nonce = ""
            with self._state_lock:
                if self._busy_action is not None:
                    busy_name = self._busy_action
                else:
                    nonce = secrets.token_hex(8)
                    self._pending_confirm_nonce = nonce
                    self._pending_confirm_expires = time.monotonic() + CONFIRM_EXPIRY_SECONDS

            if busy_name is not None:
                self._safe_send(
                    f"{heard_prefix}⏳ Busy running {busy_name}.",
                    reply_markup=build_main_keyboard(),
                )
                return

            self._safe_send(
                f"{heard_prefix}⚠️ Confirm KABOOM - Rest Well on {self.hostname}?\n\n"
                "This will save your workspace snapshot (including browser tabs), "
                "gracefully close apps, clean temp files, and shut down Windows.\n\n"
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
                self._safe_send(f"{heard_prefix}⏳ Busy running {busy_name}.", reply_markup=build_main_keyboard())
                return
            msg_id = self._safe_send(
                f"{heard_prefix}🔄 Running KABOOM Wake Up on {self.hostname}...",
                reply_markup=None,
            )
            self._start_worker(target=self._run_wake_up_worker, args=(msg_id, False))
            return

        if action == "dry_run_rest_well":
            busy_name = None
            with self._state_lock:
                if self._busy_action is not None:
                    busy_name = self._busy_action
                else:
                    self._busy_action = "Rest Well Dry Run"
            if busy_name is not None:
                self._safe_send(f"{heard_prefix}⏳ Busy running {busy_name}.", reply_markup=build_main_keyboard())
                return
            msg_id = self._safe_send(
                f"{heard_prefix}🔄 Scanning open apps & temp files on {self.hostname} (Dry Run)...",
                reply_markup=None,
            )
            self._start_worker(target=self._run_rest_well_dry_run_worker, args=(msg_id,))
            return

        if action == "dry_run_wake_up":
            busy_name = None
            with self._state_lock:
                if self._busy_action is not None:
                    busy_name = self._busy_action
                else:
                    self._busy_action = "Wake Up Dry Run"
            if busy_name is not None:
                self._safe_send(f"{heard_prefix}⏳ Busy running {busy_name}.", reply_markup=build_main_keyboard())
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
                reply_markup=build_main_keyboard(),
            )
            return

        if action == "menu":
            self._safe_send(
                f"{heard_prefix}{self.build_status_text()}\n\nChoose an action:",
                reply_markup=build_main_keyboard(),
            )
            return

        self._safe_send(
            f"{heard_prefix}🤔 Didn't recognize a KABOOM command yet.\n"
            f"Try saying \"{self.config.voice_assistant_name}, Rest Well\", \"Wake Up\", "
            "\"Status\", \"Preview Rest Well\", \"Preview Wake Up\", or \"Cancel\":",
            reply_markup=build_main_keyboard(),
        )

    def _handle_callback(self, cb: dict[str, Any]) -> None:
        cb_id = str(cb.get("id", ""))
        data = str(cb.get("data", ""))
        msg = cb.get("message") if isinstance(cb.get("message"), dict) else {}
        message_id = msg.get("message_id") if isinstance(msg.get("message_id"), int) else None

        if data == "show_status":
            self._safe_answer_cb(cb_id, "Status refreshed")
            self._safe_edit(message_id, self.build_status_text(), reply_markup=build_main_keyboard())
            return

        if data == "back_to_menu":
            self._safe_answer_cb(cb_id)
            self._safe_edit(
                message_id,
                self.build_status_text() + "\n\nChoose an action:",
                reply_markup=build_main_keyboard(),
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
                self._pending_confirm_expires = 0.0
            self._safe_answer_cb(cb_id, "Cancelled")
            self._safe_edit(message_id, self.build_status_text(), reply_markup=build_main_keyboard())
            return

        if data == "cancel_shutdown":
            with self._state_lock:
                active = self._busy_action
            if active == "Rest Well":
                self._cancel_shutdown_event.set()
                self._safe_answer_cb(cb_id, "Cancelling shutdown...")
            else:
                self._safe_answer_cb(cb_id, "No active shutdown")
            return

        if data == "prompt_rest_well":
            busy_name: Optional[str] = None
            nonce = ""
            with self._state_lock:
                if self._busy_action is not None:
                    busy_name = self._busy_action
                else:
                    nonce = secrets.token_hex(8)
                    self._pending_confirm_nonce = nonce
                    self._pending_confirm_expires = time.monotonic() + CONFIRM_EXPIRY_SECONDS

            if busy_name is not None:
                self._safe_answer_cb(cb_id, f"Busy running {busy_name}", show_alert=True)
                return

            self._safe_answer_cb(cb_id, "Tap Confirm within 30s")
            self._safe_edit(
                message_id,
                f"⚠️ Confirm KABOOM - Rest Well on {self.hostname}?\n\n"
                "This will save your workspace snapshot (including browser tabs), "
                "gracefully close apps, clean temp files, and shut down Windows.",
                reply_markup=build_confirm_rest_well_keyboard(nonce),
            )
            return

        if data.startswith("confirm_rw:"):
            supplied_nonce = data.split(":", 1)[1]
            now = time.monotonic()
            expired = False
            busy_name = None
            with self._state_lock:
                expected = self._pending_confirm_nonce
                expires = self._pending_confirm_expires
                # Always invalidate nonce on any attempt (single-use)
                self._pending_confirm_nonce = None
                self._pending_confirm_expires = 0.0

                if not expected or now > expires or not secrets.compare_digest(supplied_nonce, expected):
                    expired = True
                elif self._busy_action is not None:
                    busy_name = self._busy_action
                else:
                    self._busy_action = "Rest Well"
                    self._cancel_shutdown_event.clear()

            if expired:
                self._safe_answer_cb(cb_id, "Confirmation expired — tap Rest Well again.", show_alert=True)
                self._safe_edit(message_id, self.build_status_text(), reply_markup=build_main_keyboard())
                return
            if busy_name is not None:
                self._safe_answer_cb(cb_id, f"Busy running {busy_name}", show_alert=True)
                return

            self._safe_answer_cb(cb_id, "Starting Rest Well...")
            self._start_worker(target=self._run_rest_well_worker, args=(message_id,))
            return

        if data == "run_dry_run_rest_well":
            busy_name = None
            with self._state_lock:
                if self._busy_action is not None:
                    busy_name = self._busy_action
                else:
                    self._busy_action = "Rest Well Dry Run"

            if busy_name is not None:
                self._safe_answer_cb(cb_id, f"Busy running {busy_name}", show_alert=True)
                return

            self._safe_answer_cb(cb_id, "Running Rest Well preview...")
            self._safe_edit(
                message_id,
                f"🔄 Scanning open apps & temp files on {self.hostname} (Dry Run)...",
                reply_markup=None,
            )
            self._start_worker(target=self._run_rest_well_dry_run_worker, args=(message_id,))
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

            self._safe_answer_cb(cb_id, f"Starting {action_name}...")
            self._safe_edit(
                message_id,
                f"🔄 Running KABOOM {action_name} on {self.hostname}...",
                reply_markup=None,
            )
            self._start_worker(target=self._run_wake_up_worker, args=(message_id, dry_run))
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

    def send_startup_notification(self) -> None:
        if not self.config.notify_on_startup:
            return
        self._safe_send(
            f"🟢 {self.hostname} is online!\n\n" + self.build_status_text(),
            reply_markup=build_main_keyboard(),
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
                try:
                    self.client.set_my_commands(
                        [
                            {"command": "menu", "description": "Show KABOOM control buttons"},
                            {"command": "status", "description": "Check laptop & snapshot status"},
                            {"command": "cancel", "description": "Cancel active shutdown countdown"},
                        ]
                    )
                except TelegramAPIError:
                    pass
                self.send_startup_notification()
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
