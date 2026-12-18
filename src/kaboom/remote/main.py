"""KABOOM - Remote CLI, interactive Telegram pairing wizard, and background daemon."""

from __future__ import annotations

import argparse
from datetime import datetime
import getpass
import os
from pathlib import Path
import secrets
import sys
import threading
import time
from typing import Callable, Optional

import psutil

# Allow direct script execution (e.g., `pythonw.exe src/kaboom/remote/main.py --background`)
if not getattr(sys, "frozen", False):
    _src_root = str(Path(__file__).resolve().parents[2])
    if _src_root not in sys.path:
        sys.path.insert(0, _src_root)

from kaboom import __remote_name__, __version__, winapi
from kaboom.logger import close_logger, setup_logger
from kaboom.remote.autostart import (
    AutostartStatus,
    DEFAULT_STARTUP_DELAY_SECONDS,
    clamp_startup_delay,
    get_autostart_status,
    install_autostart,
    uninstall_autostart,
)
from kaboom.remote.config import (
    DEFAULT_VOICE_ASSISTANT_NAME,
    RemoteConfig,
    RemoteConfigError,
    is_valid_bot_token_format,
    is_valid_groq_api_key_format,
    load_remote_config,
    redact_token,
    save_remote_config_atomic,
)
from kaboom.remote.controller import (
    KaboomRemoteController,
    REMOTE_MUTEX_NAME,
    build_main_keyboard,
)
from kaboom.remote.telegram import TelegramAPIError, TelegramClient
from kaboom.remote.tts import close_tts_worker
from kaboom.remote.tunnel import CloudflareQuickTunnel
from kaboom.remote.voice import GroqWhisperTranscriber
from kaboom.remote.webapp import DeeDeeWebAppServer
from kaboom.shared.console import init_console, pause_before_exit
from kaboom.shared.paths import get_default_remote_config_path, get_default_snapshot_path


_INTERACTIVE_SHELL_NAMES = frozenset(
    {
        "cmd.exe",
        "powershell.exe",
        "pwsh.exe",
        "windowsterminal.exe",
        "bash.exe",
        "mintty.exe",
    }
)


def _should_hide_console() -> bool:
    """Return True only when this process owns a dedicated console (never hide a user's terminal)."""
    if winapi.is_conpty_hosted():
        return False
    hwnd = winapi.get_console_hwnd()
    if not hwnd:
        return False
    pids = winapi.get_console_process_pids()
    my_pid = os.getpid()
    for pid in pids:
        if pid == my_pid:
            continue
        try:
            name = psutil.Process(pid).name().lower()
            if name in _INTERACTIVE_SHELL_NAMES:
                return False
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue
    return True


def _extract_pairing_code_from_text(text: str) -> Optional[str]:
    """Parse `/pair <code>`, `/pair@bot <code>`, or bare 6-digit `<code>`."""
    stripped = text.strip()
    if not stripped:
        return None
    parts = stripped.split()
    if len(parts) == 1:
        return parts[0]
    first = parts[0].lower().split("@")[0]
    if first == "/pair" and len(parts) >= 2:
        return parts[1]
    return None


def wait_for_pairing_code(
    client: TelegramClient,
    pairing_code: str,
    timeout_seconds: float = 180.0,
    poll_timeout: int = 15,
    clock: Callable[[], float] = time.monotonic,
) -> Optional[tuple[int, int, str]]:
    """Wait for a private Telegram message containing the exact one-time pairing code.

    Strictly ignores group/supergroup/channel messages so only a direct private chat
    can claim ownership of KABOOM Remote.
    """
    offset: Optional[int] = None
    # Flush any pre-existing messages so an old message can never pair
    existing = client.get_updates(offset=-1, timeout=0, limit=100)
    if existing:
        max_id = max(int(u.get("update_id", 0)) for u in existing if isinstance(u, dict))
        offset = max_id + 1

    deadline = clock() + max(1.0, float(timeout_seconds))
    while True:
        remaining = deadline - clock()
        if remaining <= 0:
            return None
        wait_sec = max(1, min(int(poll_timeout), int(remaining)))
        updates = client.get_updates(offset=offset, timeout=wait_sec, limit=20)
        for upd in updates:
            if not isinstance(upd, dict):
                continue
            uid_num = upd.get("update_id")
            if isinstance(uid_num, int):
                offset = uid_num + 1

            msg = upd.get("message")
            if not isinstance(msg, dict):
                continue
            chat = msg.get("chat") if isinstance(msg.get("chat"), dict) else {}
            sender = msg.get("from") if isinstance(msg.get("from"), dict) else {}
            if str(chat.get("type", "")) != "private":
                continue

            user_id = sender.get("id")
            chat_id = chat.get("id")
            raw_text = msg.get("text")
            if not (
                isinstance(user_id, int)
                and not isinstance(user_id, bool)
                and user_id > 0
                and isinstance(chat_id, int)
                and not isinstance(chat_id, bool)
                and chat_id > 0
                and isinstance(raw_text, str)
            ):
                continue

            supplied = _extract_pairing_code_from_text(raw_text)
            if supplied and secrets.compare_digest(supplied, pairing_code):
                display = str(
                    sender.get("username")
                    or sender.get("first_name")
                    or f"user_{user_id}"
                )
                return user_id, chat_id, display


def run_setup_wizard(
    config_path: Path,
    input_fn: Callable[[str], str] = input,
    print_fn: Callable[[str], None] = print,
    client_factory: Callable[[str], TelegramClient] = TelegramClient,
    pairing_timeout: float = 180.0,
) -> Optional[RemoteConfig]:
    """Interactive setup wizard to connect a Telegram bot and pair one authorized owner."""
    print_fn("\n=== KABOOM - Remote Setup Wizard (Telegram Bot) ===\n")
    print_fn("Step 1: Create your private Telegram bot (one-time):")
    print_fn("  1. Open Telegram on your phone and search for @BotFather")
    print_fn("  2. Send /newbot and follow the prompts (name + username ending in 'bot')")
    print_fn("  3. Copy the HTTP API token BotFather sends you.\n")

    token = ""
    bot_username = ""
    client: Optional[TelegramClient] = None

    while True:
        try:
            raw = input_fn("Paste your Telegram Bot Token (or type 'q' to cancel): ").strip()
        except (EOFError, KeyboardInterrupt):
            print_fn("\nSetup cancelled.")
            return None

        if raw.lower() in ("q", "quit", "exit"):
            print_fn("Setup cancelled.")
            return None
        if not is_valid_bot_token_format(raw):
            print_fn("  Invalid token format. Expected something like 123456789:AAH... Please try again.")
            continue

        candidate = client_factory(raw)
        print_fn("  Verifying bot token with Telegram...")
        try:
            me = candidate.get_me(timeout=12.0)
        except TelegramAPIError as exc:
            print_fn(f"  Could not verify token: {redact_token(str(exc), raw)}")
            print_fn("  Check your internet connection and bot token, then try again.")
            continue

        bot_username = str(me.get("username") or "").strip().lstrip("@")
        token = raw
        client = candidate
        label = f"@{bot_username}" if bot_username else "your bot"
        print_fn(f"  Connected to {label}!\n")
        break

    assert client is not None
    pairing_code = f"{secrets.randbelow(1_000_000):06d}"
    bot_hint = f"https://t.me/{bot_username} (@{bot_username})" if bot_username else "your new bot in Telegram"

    print_fn("Step 2: Pair your phone (single-owner lock):")
    print_fn(f"  1. Open {bot_hint} in Telegram and tap Start.")
    print_fn(f"  2. Send this one-time code in private chat:  /pair {pairing_code}")
    print_fn(f"     (You can also just send {pairing_code} directly. Expires in {int(pairing_timeout)}s.)\n")
    print_fn("  Waiting for pairing message from Telegram...")

    try:
        paired = wait_for_pairing_code(
            client=client,
            pairing_code=pairing_code,
            timeout_seconds=pairing_timeout,
        )
    except TelegramAPIError as exc:
        print_fn(f"  Telegram error while waiting for pairing: {redact_token(str(exc), token)}")
        return None
    except KeyboardInterrupt:
        print_fn("\nSetup cancelled.")
        return None

    if paired is None:
        print_fn("  Pairing timed out. Run with --setup again whenever you are ready.")
        return None

    user_id, chat_id, display_name = paired
    config = RemoteConfig(
        bot_token=token,
        authorized_user_id=user_id,
        authorized_chat_id=chat_id,
        bot_username=bot_username,
        notify_on_startup=True,
    )
    saved_path = save_remote_config_atomic(config, config_path=config_path)

    print_fn(f"\n  Paired successfully with '{display_name}' (user_id={user_id})!")
    print_fn(f"  Config saved locally to: {saved_path}")
    print_fn("  Only this Telegram account can control your PC.\n")

    try:
        client.set_my_commands(
            [
                {"command": "menu", "description": "Show KABOOM control buttons"},
                {"command": "status", "description": "Check laptop & snapshot status"},
                {"command": "cancel", "description": "Cancel active shutdown countdown"},
            ]
        )
        client.send_message(
            chat_id=chat_id,
            text=(
                "✅ Paired with KABOOM - Remote!\n"
                "Your phone can now safely control Rest Well and Wake Up on this PC."
            ),
            reply_markup=build_main_keyboard(),
        )
    except TelegramAPIError:
        pass

    return config


def run_voice_setup_wizard(
    config_path: Path,
    input_fn: Callable[[str], str] = input,
    print_fn: Callable[[str], None] = print,
    transcriber_factory: Callable[[str], GroqWhisperTranscriber] = GroqWhisperTranscriber,
) -> Optional[RemoteConfig]:
    """Configure Groq Whisper voice transcription + assistant wake name on an existing config."""
    try:
        config, _ = load_remote_config(config_path=config_path)
    except FileNotFoundError:
        print_fn("\n  No Telegram remote config found yet. Run `--setup` first to pair your Telegram bot.")
        return None
    except RemoteConfigError as exc:
        print_fn(f"\n  Invalid remote config: {exc}. Run `--setup` first.")
        return None

    print_fn("\n=== KABOOM - Remote Voice Setup (Groq Whisper) ===\n")
    print_fn("Step 1: Get a free Groq API key (no credit card needed):")
    print_fn("  1. Open https://console.groq.com/keys and sign in.")
    print_fn("  2. Click 'Create API Key' and copy the key starting with 'gsk_...'.\n")

    groq_key = ""
    while True:
        try:
            prompt_hint = " (or press Enter to keep current key, 'clear' to disable, 'q' to cancel)" if config.groq_api_key else " (or 'q' to cancel)"
            raw = input_fn(f"Paste your Groq API Key{prompt_hint}: ").strip()
        except (EOFError, KeyboardInterrupt):
            print_fn("\nVoice setup cancelled.")
            return None

        if raw.lower() in ("q", "quit", "exit"):
            print_fn("Voice setup cancelled.")
            return None
        if raw.lower() == "clear":
            groq_key = ""
            print_fn("  Voice note transcription disabled (text dictation still works).")
            break
        if not raw and config.groq_api_key:
            groq_key = config.groq_api_key
            print_fn("  Keeping existing Groq API key.")
            break
        if not is_valid_groq_api_key_format(raw):
            print_fn("  Invalid format. Groq API keys start with 'gsk_' (at least 24 chars). Please try again.")
            continue

        print_fn("  Verifying Groq API key...")
        verifier = transcriber_factory(raw)
        ok, detail = verifier.verify_api_key()
        if not ok:
            print_fn(f"  Could not verify key: {redact_token(detail, extra_secrets=(raw,))}")
            print_fn("  Check your key and internet connection, then try again.")
            continue

        print_fn(f"  {detail}\n")
        groq_key = raw
        break

    default_name = config.voice_assistant_name or DEFAULT_VOICE_ASSISTANT_NAME
    try:
        raw_name = input_fn(f"Assistant wake name (default '{default_name}'): ").strip()
    except (EOFError, KeyboardInterrupt):
        raw_name = ""
    assistant_name = raw_name[:32] if raw_name else default_name

    default_owner = config.owner_name or ""
    owner_prompt = (
        f"Your name for personalized greetings (default '{default_owner}'): "
        if default_owner
        else "Your name for personalized greetings (e.g., Alex, optional): "
    )
    try:
        raw_owner = input_fn(owner_prompt).strip()
    except (EOFError, KeyboardInterrupt):
        raw_owner = ""
    owner_name = raw_owner[:40] if raw_owner else default_owner

    config.groq_api_key = groq_key
    config.voice_assistant_name = assistant_name
    config.owner_name = owner_name
    saved_path = save_remote_config_atomic(config, config_path=config_path)

    print_fn(f"\n  Voice settings saved locally to: {saved_path}")
    print_fn(f"  Wake name: {config.voice_assistant_name}" + (f" | Owner: {config.owner_name}" if config.owner_name else ""))
    if config.groq_api_key:
        print_fn("  Telegram voice notes + DeeDee AI conversation are now ENABLED (Groq)!")
        print_fn("  If KABOOM-Remote is already running in the background, it will hot-reload automatically!\n")
    return config


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="KABOOM-Remote",
        description="KABOOM - Remote: Control Rest Well and Wake Up from your phone via Telegram.",
    )
    parser.add_argument(
        "--setup",
        action="store_true",
        help="Run the interactive Telegram bot setup and phone pairing wizard.",
    )
    parser.add_argument(
        "--setup-voice",
        action="store_true",
        help="Configure Groq Whisper voice note transcription, owner name & assistant wake name (e.g., DeeDee).",
    )
    parser.add_argument(
        "--set-owner-name",
        type=str,
        default=None,
        help="Set your preferred name locally in remote_config.json so DeeDee greets you personally and exit.",
    )
    parser.add_argument(
        "--background",
        action="store_true",
        help="Run silently in the background (hides console window when started standalone).",
    )
    parser.add_argument(
        "--no-notify",
        action="store_true",
        help="Do not send the 'is online!' Telegram message on startup for this run.",
    )
    parser.add_argument(
        "--no-webapp",
        action="store_true",
        help="Disable the DeeDee Mini App / Phone Web HUD and Cloudflare HTTPS tunnel.",
    )
    parser.add_argument(
        "--install-autostart",
        action="store_true",
        help="Register delayed KABOOM Remote startup via Windows Task Scheduler (default 45s logon delay) and exit.",
    )
    parser.add_argument(
        "--startup-delay",
        type=int,
        default=None,
        help="Seconds to delay startup after Windows login (default: 45s for --install-autostart/--setup, 0s otherwise).",
    )
    parser.add_argument(
        "--uninstall-autostart",
        action="store_true",
        help="Remove KABOOM Remote from Windows login auto-start (Task Scheduler & Registry) and exit.",
    )
    parser.add_argument(
        "--status-autostart",
        action="store_true",
        help="Show whether Windows login auto-start is currently enabled and exit.",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="Custom remote_config.json path (default: %%LOCALAPPDATA%%\\KABOOM\\remote_config.json).",
    )
    parser.add_argument(
        "--snapshot",
        type=Path,
        default=None,
        help="Custom snapshot file path (default: %%LOCALAPPDATA%%\\KABOOM\\snapshots\\workspace_snapshot.json).",
    )
    parser.add_argument(
        "--log-dir",
        type=Path,
        default=None,
        help="Optional custom directory for remote.log (default: %%LOCALAPPDATA%%\\KABOOM\\logs).",
    )
    parser.add_argument(
        "--no-pause",
        action="store_true",
        help="Exit immediately on errors or management commands without waiting for a keypress.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"{__remote_name__} v{__version__}",
    )
    return parser.parse_args(argv)


def _format_autostart_summary(status: AutostartStatus) -> str:
    if not status.enabled:
        return "Auto-start is DISABLED."
    method_label = (
        "Windows Task Scheduler"
        if status.method == "task_scheduler"
        else "Windows Registry Run (fallback)"
    )
    delay_label = f"{status.delay_seconds}s logon delay" if status.delay_seconds > 0 else "no delay"
    return (
        f"Auto-start is ENABLED via {method_label} ({delay_label}, low-priority background):\n"
        f"  {status.command}"
    )


def main(argv: Optional[list[str]] = None) -> int:
    args = parse_args(argv)
    config_path = Path(args.config) if args.config else get_default_remote_config_path()
    snapshot_path = Path(args.snapshot) if args.snapshot else get_default_snapshot_path()
    install_delay = clamp_startup_delay(
        DEFAULT_STARTUP_DELAY_SECONDS if args.startup_delay is None else args.startup_delay
    )
    runtime_delay = clamp_startup_delay(0 if args.startup_delay is None else args.startup_delay)

    # Management flags exit quickly without starting the poller
    if args.install_autostart:
        status = install_autostart(config_path=args.config, delay_seconds=install_delay)
        print(_format_autostart_summary(status))
        pause_before_exit(args.no_pause)
        return 0

    if args.uninstall_autostart:
        removed = uninstall_autostart()
        if removed:
            print("Auto-start removed from Windows login (Task Scheduler & Registry).")
        else:
            print("Auto-start was not enabled.")
        pause_before_exit(args.no_pause)
        return 0

    if args.status_autostart:
        print(_format_autostart_summary(get_autostart_status()))
        pause_before_exit(args.no_pause)
        return 0

    if args.set_owner_name is not None:
        try:
            cfg_existing, _ = load_remote_config(config_path=config_path)
        except (FileNotFoundError, RemoteConfigError) as exc:
            print(f"Cannot set owner name: {exc}")
            pause_before_exit(args.no_pause)
            return 1
        cfg_existing.owner_name = args.set_owner_name.strip()[:40]
        save_remote_config_atomic(cfg_existing, config_path=config_path)
        print(f"Saved owner_name='{cfg_existing.owner_name}' locally (auto hot-reloads in background).")
        pause_before_exit(args.no_pause)
        return 0

    if args.setup_voice:
        init_console(__remote_name__)
        updated = run_voice_setup_wizard(config_path=config_path)
        pause_before_exit(args.no_pause)
        return 0 if updated is not None else 1

    if args.background:
        if _should_hide_console():
            winapi.hide_console_window()
        winapi.set_efficiency_mode(True)
    else:
        c = init_console(__remote_name__)

    logger, log_path = setup_logger(
        log_dir=args.log_dir,
        filename="remote.log",
        logger_name="kaboom.remote",
    )
    session_id = winapi.get_session_id(os.getpid())
    logger.info("=" * 64)
    logger.info(
        "%s v%s started | background=%s | setup=%s | delay=%ds | user=%s | session=%s | pid=%d",
        __remote_name__,
        __version__,
        args.background,
        args.setup,
        runtime_delay,
        getpass.getuser(),
        session_id,
        os.getpid(),
    )

    if args.background and runtime_delay > 0:
        logger.info("Waiting %ds startup delay before initializing Telegram polling...", runtime_delay)
        winapi.trim_working_set()
        time.sleep(runtime_delay)

    mutex_handle: Optional[int] = None
    try:
        # Acquire single-instance mutex so two pollers never conflict on Telegram getUpdates (HTTP 409)
        mutex_handle, mutex_status = winapi.acquire_named_mutex(REMOTE_MUTEX_NAME)
        if mutex_status == "busy":
            msg = "Another KABOOM - Remote instance is already running."
            logger.info(msg)
            if not args.background:
                print(f"\n  {c.yellow}{msg}{c.reset}")
                if args.setup:
                    print("  Close the running KABOOM-Remote process first, then re-run --setup.")
                pause_before_exit(args.no_pause)
            return 0 if not args.setup else 1

        # Load config or run interactive setup wizard
        config: Optional[RemoteConfig] = None
        if args.setup:
            config = run_setup_wizard(config_path=config_path)
            if config is None:
                pause_before_exit(args.no_pause)
                return 1
            try:
                ans = input(
                    f"Enable delayed auto-start ({install_delay}s after Windows login, low-priority EcoQoS)? [Y/n]: "
                ).strip().lower()
            except (EOFError, KeyboardInterrupt):
                ans = "n"
            if ans in ("", "y", "yes"):
                status = install_autostart(config_path=args.config, delay_seconds=install_delay)
                print(f"  {_format_autostart_summary(status)}\n")
            try:
                start_now = input("Start KABOOM - Remote right now? [Y/n]: ").strip().lower()
            except (EOFError, KeyboardInterrupt):
                start_now = "n"
            if start_now not in ("", "y", "yes"):
                print("Setup complete. Run KABOOM-Remote.exe anytime (or reboot if auto-start is enabled).")
                pause_before_exit(args.no_pause)
                return 0
        else:
            try:
                config, _ = load_remote_config(config_path=config_path)
            except FileNotFoundError:
                if args.background:
                    logger.warning("No remote_config.json found in --background mode; exiting. Run --setup first.")
                    return 1
                print(f"\n  {c.yellow}No Telegram configuration found yet. Launching first-time setup...{c.reset}")
                config = run_setup_wizard(config_path=config_path)
                if config is None:
                    pause_before_exit(args.no_pause)
                    return 1
                try:
                    ans = input(
                        f"Enable delayed auto-start ({install_delay}s after Windows login, low-priority EcoQoS)? [Y/n]: "
                    ).strip().lower()
                except (EOFError, KeyboardInterrupt):
                    ans = "n"
                if ans in ("", "y", "yes"):
                    status = install_autostart(config_path=args.config, delay_seconds=install_delay)
                    print(f"  {_format_autostart_summary(status)}\n")
            except RemoteConfigError as exc:
                logger.error("Invalid remote_config.json: %s", exc)
                if not args.background:
                    print(f"\n  {c.red}Invalid remote config:{c.reset} {exc}")
                    print("  Run KABOOM-Remote.exe --setup to reconfigure.")
                    pause_before_exit(args.no_pause)
                return 1

        assert config is not None
        if args.no_notify:
            config.notify_on_startup = False

        if not args.background:
            bot_label = f"@{config.bot_username}" if config.bot_username else "Telegram Bot"
            print(f"\n{c.bold}{c.cyan}========================================================{c.reset}")
            print(f"{c.bold}{c.cyan}  {__remote_name__}  v{__version__}{c.reset}")
            print(f"  Bot: {bot_label} | Authorized User ID: {config.authorized_user_id}")
            print(f"  Log: {log_path}")
            print(f"{c.bold}{c.cyan}========================================================{c.reset}")
            print("  Listening for Telegram commands... (Press Ctrl+C to stop)\n")

        client = TelegramClient(config.bot_token)
        webapp_server: Optional[DeeDeeWebAppServer] = None
        tunnel: Optional[CloudflareQuickTunnel] = None
        tunnel_stop = threading.Event()
        tunnel_watchdog: Optional[threading.Thread] = None

        def _stop_webapp_and_tunnel() -> None:
            tunnel_stop.set()
            close_tts_worker()
            if controller is not None:
                controller.close_transcriber()
            if tunnel is not None:
                tunnel.stop()
            if webapp_server is not None:
                webapp_server.stop()

        controller: Optional[KaboomRemoteController] = None
        controller = KaboomRemoteController(
            config=config,
            client=client,
            logger=logger,
            snapshot_path=snapshot_path,
            log_dir=args.log_dir,
            background_mode=args.background,
            config_path=config_path,
            before_shutdown_hook=_stop_webapp_and_tunnel,
        )

        if not args.no_webapp:
            webapp_server = DeeDeeWebAppServer(
                backend=controller,
                bot_token=config.bot_token,
                authorized_user_id=config.authorized_user_id,
                logger=logger,
                assistant_name=config.voice_assistant_name,
            )

            def _apply_live_tunnel_url(pub_url: str, notify_ready: bool) -> None:
                assert webapp_server is not None and controller is not None
                full_url = f"{pub_url}/#token={webapp_server.session_token}"
                controller.set_web_app_url(full_url)
                try:
                    client.set_chat_menu_button(
                        chat_id=config.authorized_chat_id,
                        text=f"🎤 {config.voice_assistant_name}",
                        web_app_url=full_url,
                    )
                except TelegramAPIError:
                    pass
                if notify_ready:
                    try:
                        client.send_message(
                            chat_id=config.authorized_chat_id,
                            text=f"🎙️ {config.voice_assistant_name} Live HUD is ready! Tap the updated button below:",
                            reply_markup=controller._main_keyboard(),
                        )
                    except TelegramAPIError:
                        pass

            def _tunnel_watchdog_loop() -> None:
                nonlocal tunnel
                backoff = 10.0
                # Wait briefly so controller startup finishes initial connect/notification first
                if tunnel_stop.wait(5.0):
                    return
                while not tunnel_stop.is_set():
                    if tunnel is not None and tunnel.is_running and tunnel.public_url:
                        backoff = 10.0
                        if tunnel_stop.wait(15.0):
                            return
                        continue

                    if webapp_server is not None and controller is not None:
                        had_url = bool(controller._web_app_url)
                        if had_url:
                            logger.warning("DeeDee HTTPS tunnel dropped; clearing stale link and reconnecting...")
                            controller.set_web_app_url(None)
                            try:
                                client.clear_chat_menu_button(chat_id=config.authorized_chat_id)
                            except TelegramAPIError:
                                pass
                        try:
                            local_port = webapp_server.port or webapp_server.start()
                            if tunnel is None:
                                tunnel = CloudflareQuickTunnel(local_port=local_port, logger=logger)
                            pub_url = tunnel.start(timeout_seconds=26.0, max_attempts=2)
                            if pub_url and not tunnel_stop.is_set():
                                _apply_live_tunnel_url(pub_url, notify_ready=True)
                                backoff = 10.0
                                continue
                        except Exception as exc:
                            logger.warning("Background tunnel recovery attempt failed: %s", exc)

                    if tunnel_stop.wait(backoff):
                        return
                    backoff = min(60.0, backoff * 1.5)

            def _start_webapp_and_tunnel() -> Optional[str]:
                nonlocal tunnel, tunnel_watchdog
                assert webapp_server is not None
                local_port = webapp_server.start()
                tunnel = CloudflareQuickTunnel(local_port=local_port, logger=logger)
                pub_url = tunnel.start(timeout_seconds=26.0, max_attempts=3)
                if tunnel_watchdog is None or not tunnel_watchdog.is_alive():
                    tunnel_watchdog = threading.Thread(
                        target=_tunnel_watchdog_loop,
                        name="kaboom-tunnel-watchdog",
                        daemon=True,
                    )
                    tunnel_watchdog.start()
                if not pub_url:
                    return None
                return f"{pub_url}/#token={webapp_server.session_token}"

            controller._startup_hook = _start_webapp_and_tunnel

        if args.background:
            winapi.trim_working_set()

        try:
            controller.run_forever()
        except KeyboardInterrupt:
            logger.info("KABOOM - Remote stopped by user (Ctrl+C).")
            if not args.background:
                print("\n  Stopped KABOOM - Remote cleanly.")
        finally:
            controller.stop_live_screen(wait=True)
            controller.close_transcriber()
            _stop_webapp_and_tunnel()
            client.close()
        return 0

    except Exception as exc:
        logger.exception("Unhandled error in KABOOM - Remote: %s", exc)
        if not args.background:
            print(f"\n  Unexpected error: {exc}")
            print(f"  See log: {log_path}")
            pause_before_exit(args.no_pause)
        return 1

    finally:
        winapi.release_named_mutex(mutex_handle)
        logger.info("Remote session ended at %s.", datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
        close_logger(logger)


if __name__ == "__main__":
    sys.exit(main())
