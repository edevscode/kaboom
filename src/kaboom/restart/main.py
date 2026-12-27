"""KABOOM - Restart CLI and orchestration entry point.

Runs the exact same 4-phase workspace capture, graceful app closure, Stage C browser
session extraction, temporary-file cleanup, and 5-second ESC-cancellable countdown as
`KABOOM - Rest Well`, then arms automatic post-reboot Wake Up recovery and triggers a
clean planned Windows restart.
"""

from __future__ import annotations

import argparse
from datetime import datetime
import getpass
import os
from pathlib import Path
import sys
import time
from typing import Optional

from kaboom import __restart_name__, __version__, winapi
from kaboom.app_manager import close_user_applications, discover_user_applications
from kaboom.logger import close_logger, setup_logger
from kaboom.shared.console import init_console, pause_before_exit
from kaboom.shared.paths import get_default_snapshot_path
from kaboom.shared.restart_recovery import (
    DEFAULT_RECOVERY_STARTUP_WAIT_SECONDS,
    arm_post_restart_recovery,
    disarm_post_restart_recovery,
)
from kaboom.shared.snapshot import (
    WorkspaceSnapshot,
    build_snapshot_from_targets,
    enrich_snapshot_with_browser_sessions,
    get_existing_non_empty_snapshot,
    save_snapshot_atomic,
    update_snapshot_with_closure_report,
)
from kaboom.shutdown import execute_restart, run_countdown
from kaboom.temp_cleaner import clean_temp_directories, format_bytes


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="KABOOM-Restart",
        description=(
            "KABOOM - Restart: Workspace snapshot, cleanup, safe Windows restart, "
            "and automatic Wake Up recovery on next login."
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Simulate snapshot capture, app closure, temp cleanup, auto-recovery arming, and restart safely.",
    )
    parser.add_argument(
        "--no-restart",
        "--no-shutdown",
        dest="no_restart",
        action="store_true",
        help="Capture snapshot, run cleanup and countdown without restarting Windows or arming RunOnce.",
    )
    parser.add_argument(
        "--no-auto-recover",
        action="store_true",
        help="Restart without automatically running KABOOM - Wake Up on next Windows login.",
    )
    parser.add_argument(
        "--startup-wait",
        type=int,
        default=DEFAULT_RECOVERY_STARTUP_WAIT_SECONDS,
        help=(
            "Seconds to wait after next Windows login before auto-restoring apps "
            f"(default: {DEFAULT_RECOVERY_STARTUP_WAIT_SECONDS})."
        ),
    )
    parser.add_argument(
        "--countdown",
        type=int,
        default=5,
        help="Restart countdown duration in seconds (default: 5).",
    )
    parser.add_argument(
        "--grace-timeout",
        type=float,
        default=4.0,
        help="Seconds to wait for graceful application exit (default: 4.0).",
    )
    parser.add_argument(
        "--snapshot",
        type=Path,
        default=None,
        help="Custom workspace snapshot path (default: %%LOCALAPPDATA%%\\KABOOM\\snapshots\\workspace_snapshot.json).",
    )
    parser.add_argument(
        "--no-snapshot",
        action="store_true",
        help="Skip capturing/saving the workspace snapshot.",
    )
    parser.add_argument(
        "--log-dir",
        type=Path,
        default=None,
        help="Optional custom directory for restart.log (default: %%LOCALAPPDATA%%\\KABOOM\\logs).",
    )
    parser.add_argument(
        "--no-pause",
        action="store_true",
        help="Exit immediately without waiting for a keypress on cancel/dry-run/error.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"{__restart_name__} v{__version__}",
    )
    return parser.parse_args(argv)


def main(argv: Optional[list[str]] = None) -> int:
    args = parse_args(argv)
    c = init_console(__restart_name__)

    logger, log_path = setup_logger(
        log_dir=args.log_dir,
        filename="restart.log",
        logger_name="kaboom.restart",
    )
    snapshot_path = Path(args.snapshot) if args.snapshot else get_default_snapshot_path()
    mode_label = "DRY-RUN" if args.dry_run else ("NO-RESTART" if args.no_restart else "LIVE")
    session_id = winapi.get_session_id(os.getpid())
    auto_recover = (not args.no_auto_recover) and (not args.no_snapshot)

    logger.info("=" * 64)
    logger.info(
        "%s v%s started | mode=%s | auto_recover=%s | user=%s | session=%s | pid=%d",
        __restart_name__,
        __version__,
        mode_label,
        auto_recover,
        getpass.getuser(),
        session_id,
        os.getpid(),
    )

    try:
        print(f"\n{c.bold}{c.cyan}========================================================{c.reset}")
        print(f"{c.bold}{c.cyan}  {__restart_name__}  v{__version__}{c.reset}")
        if args.dry_run:
            print(f"{c.yellow}  [DRY-RUN MODE: No snapshot saved, no apps closed, no files deleted, no restart]{c.reset}")
        elif args.no_restart:
            print(f"{c.yellow}  [NO-RESTART MODE: Snapshot & cleanup active, system restart disabled]{c.reset}")
        elif auto_recover:
            print(f"{c.dim}  [AUTO-RECOVERY ON: Workspace will restore automatically after reboot]{c.reset}")
        print(f"{c.bold}{c.cyan}========================================================{c.reset}\n")

        # --- Phase 1: Capture Workspace Snapshot BEFORE closing applications ---
        discovered = discover_user_applications(logger=logger)
        targets, initial_skipped, _ = discovered
        snapshot: Optional[WorkspaceSnapshot] = None
        pre_close_saved = False
        preserved_prev_count = 0
        has_open_apps_to_recover = False

        print(f"{c.bold}[1/4] Capturing workspace snapshot...{c.reset}")
        if args.no_snapshot:
            logger.info("Workspace snapshot skipped (--no-snapshot).")
            print("  Skipped (--no-snapshot).\n")
        else:
            candidate = build_snapshot_from_targets(targets, initial_skipped=initial_skipped)
            restorable_count = sum(1 for a in candidate.applications if a.restorable)
            browser_count = sum(1 for a in candidate.applications if a.is_browser)
            has_open_apps_to_recover = len(candidate.applications) > 0
            if args.dry_run:
                snapshot = candidate
                prev_existing = (
                    get_existing_non_empty_snapshot(snapshot_path=snapshot_path)
                    if not has_open_apps_to_recover
                    else None
                )
                if prev_existing is not None:
                    preserved_prev_count = len(prev_existing.applications)
                    print(
                        f"  {c.green}Simulated:{c.reset} 0 open apps — would preserve existing "
                        f"workspace snapshot ({preserved_prev_count} app(s)) for future Wake Up.\n"
                    )
                else:
                    logger.info(
                        "DRY-RUN snapshot prepared (not written): %d app(s) (%d restorable, %d browser(s)).",
                        len(snapshot.applications),
                        restorable_count,
                        browser_count,
                    )
                    print(
                        f"  {c.green}Simulated:{c.reset} {len(snapshot.applications)} app(s) captured "
                        f"({restorable_count} restorable, {browser_count} browser(s)) -> {snapshot_path}\n"
                    )
            else:
                prev_existing = (
                    get_existing_non_empty_snapshot(snapshot_path=snapshot_path)
                    if not has_open_apps_to_recover
                    else None
                )
                if prev_existing is not None:
                    preserved_prev_count = len(prev_existing.applications)
                    logger.info(
                        "0 open apps at restart — preserving existing workspace snapshot (%d app(s)) at %s.",
                        preserved_prev_count,
                        snapshot_path,
                    )
                    print(
                        f"  {c.green}Preserved:{c.reset} 0 open apps right now — keeping your previous "
                        f"saved snapshot ({preserved_prev_count} app(s)) intact for Wake Up.\n"
                    )
                else:
                    snapshot = candidate
                    try:
                        saved_to = save_snapshot_atomic(
                            snapshot,
                            snapshot_path=snapshot_path,
                            logger=logger,
                            preserve_backup=True,
                        )
                        pre_close_saved = True
                        print(
                            f"  {c.green}Saved:{c.reset} {len(snapshot.applications)} app(s) "
                            f"({restorable_count} restorable, {browser_count} browser(s)) -> {saved_to}\n"
                        )
                    except Exception as snap_exc:
                        logger.error("Failed to save pre-close workspace snapshot: %s", snap_exc)
                        print(f"  {c.yellow}Warning: Could not save snapshot ({snap_exc}); continuing safely.{c.reset}\n")

        # --- Phase 2: Application Management ---
        print(f"{c.bold}[2/4] Closing user applications...{c.reset}")
        close_started_ts = time.time()
        app_report = close_user_applications(
            logger=logger,
            dry_run=args.dry_run,
            grace_timeout=max(0.5, args.grace_timeout),
            browser_grace_timeout=max(1.0, args.grace_timeout + 1.0),
            progress_cb=print,
            pre_discovered=discovered,
            defer_multi_window_ides=(not args.no_restart),
        )
        print(
            f"  {c.green}Done:{c.reset} {len(app_report.closed)} closed, "
            f"{len(app_report.skipped)} skipped, "
            f"{app_report.protected_background_count} system/background untouched.\n"
        )

        # Record closed vs skipped outcomes + Stage C read-only browser sessions
        if snapshot is not None and not args.dry_run:
            try:
                update_snapshot_with_closure_report(snapshot, app_report, logger=logger)
                enrich_snapshot_with_browser_sessions(
                    snapshot,
                    targets=targets,
                    shutdown_started_ts=close_started_ts,
                    logger=logger,
                )
                save_snapshot_atomic(
                    snapshot,
                    snapshot_path=snapshot_path,
                    logger=logger,
                    preserve_backup=(not pre_close_saved),
                )
            except Exception as snap_exc:
                logger.error("Failed to update workspace snapshot with closure outcomes: %s", snap_exc)

        # --- Phase 3: Temporary File Cleanup ---
        print(f"{c.bold}[3/4] Cleaning temporary files...{c.reset}")
        temp_report = clean_temp_directories(
            logger=logger,
            dry_run=args.dry_run,
            extra_protected=[log_path.parent, snapshot_path.parent],
            progress_cb=print,
        )
        freed_str = format_bytes(temp_report.total_bytes_freed)
        verb = "Would free" if args.dry_run else "Freed"
        print(
            f"  {c.green}Done:{c.reset} {temp_report.total_files_deleted} files, "
            f"{temp_report.total_dirs_deleted} folders ({verb} {freed_str}), "
            f"{temp_report.total_skipped} locked/skipped.\n"
        )

        # --- Unsaved-work Warning Banner ---
        if app_report.unsaved_skipped:
            print(
                f"{c.bold}{c.yellow}  WARNING: Unsaved-work safeguard kept "
                f"{len(app_report.unsaved_skipped)} app(s) open:{c.reset}"
            )
            for rec in app_report.unsaved_skipped:
                print(f"{c.yellow}    - {rec.name} (PID {rec.pid}): {rec.reason}{c.reset}")
            print(f"{c.yellow}  Press ESC during the countdown to cancel restart and save your work.{c.reset}\n")

        # --- Phase 4: Countdown, Auto-Recovery Arming & Restart ---
        countdown_sec = max(0, args.countdown)
        print(f"{c.bold}[4/4] Restart countdown ({countdown_sec}s)...{c.reset}")
        cd_result = run_countdown(
            seconds=countdown_sec,
            logger=logger,
            action_label="Restarting Windows",
        )

        if cd_result.cancelled:
            print(f"\n{c.bold}{c.yellow}  RESTART CANCELLED ({cd_result.reason}).{c.reset}")
            print(f"  {c.dim}Log file: {log_path}{c.reset}")
            pause_before_exit(args.no_pause)
            return 0

        recovery_armed = False
        if auto_recover and has_open_apps_to_recover and not args.dry_run and not args.no_restart:
            try:
                arm_post_restart_recovery(
                    snapshot_path=snapshot_path,
                    source="restart_cli",
                    notify_telegram=True,
                    startup_wait_seconds=max(0, int(args.startup_wait)),
                    logger=logger,
                )
                recovery_armed = True
                print(
                    f"  {c.green}Auto-recovery armed:{c.reset} "
                    f"KABOOM - Wake Up will restore your workspace automatically after login."
                )
            except Exception as arm_exc:
                logger.error("Failed to arm post-restart auto-recovery: %s", arm_exc)
                print(f"  {c.yellow}Warning: Could not arm auto-recovery ({arm_exc}); continuing restart.{c.reset}")
        elif auto_recover and not has_open_apps_to_recover and not args.dry_run and not args.no_restart:
            logger.info("Skipping post-restart auto-recovery arming because 0 user apps were open.")
            print(
                f"  {c.dim}Auto-recovery skipped (0 open apps at restart). "
                f"Manual KABOOM - Wake Up still recovers your saved workspace.{c.reset}"
            )

        ok, detail = execute_restart(
            logger=logger,
            dry_run=args.dry_run,
            no_restart=args.no_restart,
        )
        if not ok:
            if recovery_armed:
                disarm_post_restart_recovery(logger=logger)
            print(f"\n{c.bold}{c.red}  ERROR: Could not initiate Windows restart: {detail}{c.reset}")
            print(f"  {c.dim}Log file: {log_path}{c.reset}")
            pause_before_exit(args.no_pause)
            return 1

        if args.dry_run or args.no_restart:
            print(f"\n  {c.green}{detail}{c.reset}")
            if auto_recover and has_open_apps_to_recover:
                print(
                    f"  {c.dim}Auto-recovery plan: would run KABOOM - Wake Up automatically "
                    f"({max(0, int(args.startup_wait))}s after next login).{c.reset}"
                )
            elif auto_recover:
                extra = f" (existing {preserved_prev_count}-app snapshot preserved for manual Wake Up)" if preserved_prev_count else ""
                print(
                    f"  {c.dim}Auto-recovery plan: 0 open apps — would skip post-reboot popup{extra}.{c.reset}"
                )
            print(f"  {c.dim}Snapshot: {snapshot_path}{c.reset}")
            print(f"  {c.dim}Log file: {log_path}{c.reset}")
            pause_before_exit(args.no_pause)
        else:
            print(f"  {c.green}Windows restart initiated ({detail}). See you right back!{c.reset}")

        return 0

    except Exception as exc:
        logger.exception("Unhandled error during KABOOM Restart execution: %s", exc)
        print(f"\n{c.red}  Unexpected error: {exc}{c.reset}")
        print(f"  {c.dim}See log: {log_path}{c.reset}")
        pause_before_exit(args.no_pause)
        return 1

    finally:
        logger.info("Run finished at %s.", datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
        close_logger(logger)


if __name__ == "__main__":
    sys.exit(main())
