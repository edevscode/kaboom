"""KABOOM - Rest Well CLI and orchestration entry point."""

from __future__ import annotations

import argparse
from datetime import datetime
import getpass
import os
from pathlib import Path
import sys
import time
from typing import Optional

from kaboom import __rest_well_name__, __version__, winapi
from kaboom.app_manager import close_user_applications, discover_user_applications
from kaboom.logger import close_logger, setup_logger
from kaboom.shared.console import init_console, pause_before_exit
from kaboom.shared.paths import get_default_snapshot_path
from kaboom.shared.snapshot import (
    WorkspaceSnapshot,
    build_snapshot_from_targets,
    enrich_snapshot_with_browser_sessions,
    get_existing_non_empty_snapshot,
    save_snapshot_atomic,
    update_snapshot_with_closure_report,
)
from kaboom.shutdown import execute_shutdown, run_countdown
from kaboom.temp_cleaner import clean_temp_directories, format_bytes


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="KABOOM-RestWell",
        description="KABOOM - Rest Well: Workspace snapshot, cleanup, and safe Windows shutdown.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Simulate snapshot capture, app closure, temp cleanup, and shutdown safely.",
    )
    parser.add_argument(
        "--no-shutdown",
        action="store_true",
        help="Capture snapshot, run cleanup and countdown without shutting down Windows.",
    )
    parser.add_argument(
        "--countdown",
        type=int,
        default=5,
        help="Shutdown countdown duration in seconds (default: 5).",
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
        help="Optional custom directory for rest_well.log (default: %%LOCALAPPDATA%%\\KABOOM\\logs).",
    )
    parser.add_argument(
        "--no-pause",
        action="store_true",
        help="Exit immediately without waiting for a keypress on cancel/dry-run/error.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"{__rest_well_name__} v{__version__}",
    )
    return parser.parse_args(argv)


def main(argv: Optional[list[str]] = None) -> int:
    args = parse_args(argv)
    c = init_console(__rest_well_name__)

    logger, log_path = setup_logger(
        log_dir=args.log_dir,
        filename="rest_well.log",
        logger_name="kaboom.rest_well",
    )
    snapshot_path = Path(args.snapshot) if args.snapshot else get_default_snapshot_path()
    mode_label = "DRY-RUN" if args.dry_run else ("NO-SHUTDOWN" if args.no_shutdown else "LIVE")
    session_id = winapi.get_session_id(os.getpid())

    logger.info("=" * 64)
    logger.info(
        "%s v%s started | mode=%s | user=%s | session=%s | pid=%d",
        __rest_well_name__,
        __version__,
        mode_label,
        getpass.getuser(),
        session_id,
        os.getpid(),
    )

    try:
        print(f"\n{c.bold}{c.red}========================================================{c.reset}")
        print(f"{c.bold}{c.red}  {__rest_well_name__}  v{__version__}{c.reset}")
        if args.dry_run:
            print(f"{c.yellow}  [DRY-RUN MODE: No snapshot saved, no apps closed, no files deleted, no shutdown]{c.reset}")
        elif args.no_shutdown:
            print(f"{c.yellow}  [NO-SHUTDOWN MODE: Snapshot & cleanup active, system shutdown disabled]{c.reset}")
        print(f"{c.bold}{c.red}========================================================{c.reset}\n")

        # --- Phase 1: Capture Workspace Snapshot BEFORE closing applications ---
        discovered = discover_user_applications(logger=logger)
        targets, initial_skipped, _ = discovered
        snapshot: Optional[WorkspaceSnapshot] = None
        pre_close_saved = False

        print(f"{c.bold}[1/4] Capturing workspace snapshot...{c.reset}")
        if args.no_snapshot:
            logger.info("Workspace snapshot skipped (--no-snapshot).")
            print("  Skipped (--no-snapshot).\n")
        else:
            candidate = build_snapshot_from_targets(targets, initial_skipped=initial_skipped)
            restorable_count = sum(1 for a in candidate.applications if a.restorable)
            browser_count = sum(1 for a in candidate.applications if a.is_browser)
            if args.dry_run:
                snapshot = candidate
                prev_existing = (
                    get_existing_non_empty_snapshot(snapshot_path=snapshot_path)
                    if not candidate.applications
                    else None
                )
                if prev_existing is not None:
                    print(
                        f"  {c.green}Simulated:{c.reset} 0 open apps — would preserve existing "
                        f"workspace snapshot ({len(prev_existing.applications)} app(s)) for future Wake Up.\n"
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
                    if not candidate.applications
                    else None
                )
                if prev_existing is not None:
                    logger.info(
                        "0 open apps at shutdown — preserving existing workspace snapshot (%d app(s)) at %s.",
                        len(prev_existing.applications),
                        snapshot_path,
                    )
                    print(
                        f"  {c.green}Preserved:{c.reset} 0 open apps right now — keeping your previous "
                        f"saved snapshot ({len(prev_existing.applications)} app(s)) intact for Wake Up.\n"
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
            defer_multi_window_ides=(not args.no_shutdown),
        )
        print(
            f"  {c.green}Done:{c.reset} {len(app_report.closed)} closed, "
            f"{len(app_report.skipped)} skipped, "
            f"{app_report.protected_background_count} system/background untouched.\n"
        )

        # Record closed vs skipped application outcomes (plus Stage C read-only browser
        # sessions flushed during Phase 2) without replacing `.prev.json`.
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
            print(f"{c.yellow}  Press ESC during the countdown to cancel shutdown and save your work.{c.reset}\n")

        # --- Phase 4: 5-Second Countdown & Shutdown ---
        countdown_sec = max(0, args.countdown)
        print(f"{c.bold}[4/4] Shutdown countdown ({countdown_sec}s)...{c.reset}")
        cd_result = run_countdown(seconds=countdown_sec, logger=logger)

        if cd_result.cancelled:
            print(f"\n{c.bold}{c.yellow}  SHUTDOWN CANCELLED ({cd_result.reason}).{c.reset}")
            print(f"  {c.dim}Log file: {log_path}{c.reset}")
            pause_before_exit(args.no_pause)
            return 0

        ok, detail = execute_shutdown(
            logger=logger,
            dry_run=args.dry_run,
            no_shutdown=args.no_shutdown,
        )
        if not ok:
            print(f"\n{c.bold}{c.red}  ERROR: Could not initiate Windows shutdown: {detail}{c.reset}")
            print(f"  {c.dim}Log file: {log_path}{c.reset}")
            pause_before_exit(args.no_pause)
            return 1

        if args.dry_run or args.no_shutdown:
            print(f"\n  {c.green}{detail}{c.reset}")
            print(f"  {c.dim}Snapshot: {snapshot_path}{c.reset}")
            print(f"  {c.dim}Log file: {log_path}{c.reset}")
            pause_before_exit(args.no_pause)
        else:
            print(f"  {c.green}Windows shutdown initiated ({detail}). Rest well!{c.reset}")

        return 0

    except Exception as exc:
        logger.exception("Unhandled error during KABOOM Rest Well execution: %s", exc)
        print(f"\n{c.red}  Unexpected error: {exc}{c.reset}")
        print(f"  {c.dim}See log: {log_path}{c.reset}")
        pause_before_exit(args.no_pause)
        return 1

    finally:
        logger.info("Run finished at %s.", datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
        close_logger(logger)


if __name__ == "__main__":
    sys.exit(main())
