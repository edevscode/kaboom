"""5-second live shutdown countdown with instant ESC cancellation and Windows shutdown."""

from __future__ import annotations

from dataclasses import dataclass
import logging
import msvcrt
import sys
import time
from typing import Callable, Optional

from kaboom import winapi


@dataclass
class CountdownResult:
    """Result of the shutdown countdown phase."""

    cancelled: bool
    reason: str
    shutdown_initiated: bool = False
    shutdown_detail: str = ""


def _drain_console_input() -> None:
    """Consume any buffered keypresses before the countdown starts."""
    if not sys.stdin.isatty():
        return
    try:
        while msvcrt.kbhit():
            msvcrt.getch()
    except Exception:
        pass


def _poll_console_escape() -> Optional[str]:
    """Return cancellation reason if ESC or Ctrl+C was pressed in the console."""
    if not sys.stdin.isatty():
        return None
    try:
        while msvcrt.kbhit():
            ch = msvcrt.getch()
            if ch in (b"\x00", b"\xe0"):
                # Consume extended key second byte (arrows, function keys, etc.)
                if msvcrt.kbhit():
                    msvcrt.getch()
                continue
            if ch == b"\x1b":
                return "ESC pressed"
            if ch == b"\x03":
                return "Ctrl+C pressed"
    except Exception:
        pass
    return None


def run_countdown(
    seconds: int,
    logger: logging.Logger,
    poll_interval: float = 0.05,
    check_escape_fn: Optional[Callable[[], Optional[str]]] = None,
    use_global_escape: bool = True,
    render_fn: Optional[Callable[[int], None]] = None,
    action_label: str = "Shutting down Windows",
) -> CountdownResult:
    """Display a live countdown and allow instant cancellation via ESC.

    Parameters
    ----------
    seconds:
        Countdown duration in seconds (default 5 in production).
    logger:
        KABOOM logger instance.
    poll_interval:
        Sleep interval between keyboard polls (seconds).
    check_escape_fn:
        Optional injectable predicate for testing cancellation cleanly.
    use_global_escape:
        Also poll Win32 GetAsyncKeyState(VK_ESCAPE) when running interactively
        so ESC cancels even if focus briefly shifted away from the console.
    render_fn:
        Optional callback invoked once per remaining whole second.
    """
    duration = max(0, int(seconds))
    interactive = sys.stdin.isatty() and check_escape_fn is None

    if interactive:
        _drain_console_input()
        if use_global_escape:
            winapi.clear_escape_key_state()

    start = time.monotonic()
    deadline = start + duration
    last_displayed: Optional[int] = None

    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break

            whole_sec = max(1, int(remaining + 0.999))
            if whole_sec != last_displayed:
                last_displayed = whole_sec
                if render_fn is not None:
                    render_fn(whole_sec)
                else:
                    sys.stdout.write(
                        f"\r  {action_label} in {whole_sec}s... [Press ESC to cancel]   "
                    )
                    sys.stdout.flush()

            cancel_reason: Optional[str] = None
            if check_escape_fn is not None:
                cancel_reason = check_escape_fn()
            else:
                cancel_reason = _poll_console_escape()
                if cancel_reason is None and interactive and use_global_escape:
                    if winapi.is_escape_key_pressed():
                        cancel_reason = "ESC pressed"

            if cancel_reason:
                if render_fn is None:
                    sys.stdout.write("\n")
                    sys.stdout.flush()
                logger.info("Shutdown CANCELLED during countdown (%s).", cancel_reason)
                return CountdownResult(
                    cancelled=True,
                    reason=cancel_reason,
                    shutdown_initiated=False,
                )

            time.sleep(min(poll_interval, max(0.0, deadline - time.monotonic())))

    except KeyboardInterrupt:
        if render_fn is None:
            sys.stdout.write("\n")
            sys.stdout.flush()
        logger.info("Shutdown CANCELLED during countdown (KeyboardInterrupt).")
        return CountdownResult(
            cancelled=True,
            reason="Ctrl+C pressed",
            shutdown_initiated=False,
        )

    if render_fn is None:
        sys.stdout.write("\r  Countdown complete.                                                \n")
        sys.stdout.flush()

    logger.info("Countdown complete (%ds).", duration)
    return CountdownResult(
        cancelled=False,
        reason="countdown completed",
        shutdown_initiated=False,
    )


def execute_shutdown(
    logger: logging.Logger,
    dry_run: bool = False,
    no_shutdown: bool = False,
    shutdown_fn: Optional[Callable[[], tuple[bool, str]]] = None,
) -> tuple[bool, str]:
    """Trigger Windows shutdown (or simulate in dry-run / no-shutdown modes)."""
    if dry_run:
        msg = "Dry-run mode: Windows shutdown skipped."
        logger.info(msg)
        return True, msg

    if no_shutdown:
        msg = "No-shutdown flag set: Windows shutdown skipped."
        logger.info(msg)
        return True, msg

    trigger = shutdown_fn or winapi.initiate_windows_shutdown
    logger.info("Initiating Windows shutdown...")
    for handler in logger.handlers:
        try:
            handler.flush()
        except Exception:
            pass

    ok, detail = trigger()
    if ok:
        logger.info("Windows shutdown command accepted (%s).", detail)
    else:
        logger.error("Windows shutdown failed: %s", detail)
    return ok, detail


def execute_restart(
    logger: logging.Logger,
    dry_run: bool = False,
    no_restart: bool = False,
    restart_fn: Optional[Callable[[], tuple[bool, str]]] = None,
) -> tuple[bool, str]:
    """Trigger a clean Windows restart (or simulate in dry-run / no-restart modes)."""
    if dry_run:
        msg = "Dry-run mode: Windows restart skipped."
        logger.info(msg)
        return True, msg

    if no_restart:
        msg = "No-restart flag set: Windows restart skipped."
        logger.info(msg)
        return True, msg

    trigger = restart_fn or winapi.initiate_windows_restart
    logger.info("Initiating Windows restart...")
    for handler in logger.handlers:
        try:
            handler.flush()
        except Exception:
            pass

    ok, detail = trigger()
    if ok:
        logger.info("Windows restart command accepted (%s).", detail)
    else:
        logger.error("Windows restart failed: %s", detail)
    return ok, detail
