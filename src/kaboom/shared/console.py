"""Shared lightweight console styling and exit-pause helpers."""

from __future__ import annotations

import msvcrt
import sys

from kaboom import winapi


class AnsiPalette:
    """Minimal ANSI color helper (auto-disabled when stdout is not a TTY)."""

    def __init__(self, enabled: bool) -> None:
        self.enabled = enabled
        self.reset = "\033[0m" if enabled else ""
        self.bold = "\033[1m" if enabled else ""
        self.red = "\033[91m" if enabled else ""
        self.green = "\033[92m" if enabled else ""
        self.yellow = "\033[93m" if enabled else ""
        self.cyan = "\033[96m" if enabled else ""
        self.dim = "\033[90m" if enabled else ""


def init_console(title: str) -> AnsiPalette:
    """Set Windows console title and enable ANSI processing if interactive."""
    winapi.set_console_title(title)
    ansi_ok = sys.stdout.isatty() and winapi.enable_ansi_console()
    return AnsiPalette(ansi_ok)


def pause_before_exit(no_pause: bool) -> None:
    """Wait for a single keypress when launched interactively (e.g., Desktop double-click)."""
    if no_pause or not sys.stdin.isatty():
        return
    print("\n  Press any key to exit...")
    try:
        while msvcrt.kbhit():
            msvcrt.getch()
        msvcrt.getch()
    except Exception:
        pass
