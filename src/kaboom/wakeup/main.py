"""KABOOM - Wake Up CLI and orchestration entry point."""

from __future__ import annotations

import argparse
from datetime import datetime
import getpass
import os
from pathlib import Path
import sys
from typing import Optional

from kaboom import __version__, __wake_up_name__, winapi
from kaboom.logger import close_logger, setup_logger
from kaboom.shared.console import init_console, pause_before_exit
from kaboom.shared.paths import get_default_snapshot_path
from kaboom.shared.restart_recovery import (
    DEFAULT_RECOVERY_STARTUP_WAIT_SECONDS,
    PendingRestartMarker,
    RestartRecoveryResult,
    claim_pending_restart_recovery,
    disarm_post_restart_recovery,
    peek_pending_restart_recovery,
    save_recovery_result,
)
from kaboom.shared.snapshot import SnapshotValidationError, load_snapshot
from kaboom.shutdown import run_countdown
from kaboom.wakeup.restorer import restore_workspace


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="KABOOM-WakeUp",
        description="KABOOM - Wake Up: Safely restore your previous Windows workspace.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate snapshot and preview what would be restored without launching apps.",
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
        help="Optional custom directory for wake_up.log (default: %%LOCALAPPDATA%%\\KABOOM\\logs).",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=0.35,
        help="Delay in seconds between launching applications (default: 0.35).",
    )
    parser.add_argument(
        "--from-restart",
        action="store_true",
        help="Internal post-restart auto-recovery mode triggered after KABOOM - Restart.",
    )
    parser.add_argument(
        "--startup-wait",
        type=int,
        default=DEFAULT_RECOVERY_STARTUP_WAIT_SECONDS,
        help=(
            "Seconds to let Windows desktop & Wi-Fi settle in --from-restart mode before restoring "
            f"(default: {DEFAULT_RECOVERY_STARTUP_WAIT_SECONDS})."
        ),
    )
    parser.add_argument(
        "--no-pause",
        action="store_true",
        help="Exit immediately without waiting for a keypress.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"{__wake_up_name__} v{__version__}",
    )
    return parser.parse_args(argv)


def main(argv: Optional[list[str]] = None) -> int:
    args = parse_args(argv)
    c = init_console(__wake_up_name__)

    logger, log_path = setup_logger(
        log_dir=args.log_dir,
        filename="wake_up.log",
        logger_name="kaboom.wake_up",
    )
    snapshot_path = Path(args.snapshot) if args.snapshot else get_default_snapshot_path()
    mode_label = "DRY-RUN" if args.dry_run else ("POST-RESTART" if args.from_restart else "LIVE")
    session_id = winapi.get_session_id(os.getpid())

    logger.info("=" * 64)
    logger.info(
        "%s v%s started | mode=%s | user=%s | session=%s | pid=%d",
        __wake_up_name__,
        __version__,
        mode_label,
        getpass.getuser(),
        session_id,
        os.getpid(),
    )

    try:
        claimed_marker: Optional[PendingRestartMarker] = None
        if args.from_restart:
            claimed_marker = claim_pending_restart_recovery(
                require_reboot=(not args.dry_run),
                logger=logger,
            )
            if claimed_marker is None:
                logger.info("No eligible pending post-restart recovery marker found; exiting cleanly.")
                return 0
            if args.snapshot is None and claimed_marker.snapshot_path:
                snapshot_path = Path(claimed_marker.snapshot_path)

        print(f"\n{c.bold}{c.green}========================================================{c.reset}")
        banner_suffix = " (Auto-Recovery)" if args.from_restart else ""
        print(f"{c.bold}{c.green}  {__wake_up_name__}{banner_suffix}  v{__version__}{c.reset}")
        if args.dry_run:
            print(f"{c.yellow}  [DRY-RUN MODE: Snapshot validated; no applications will be launched]{c.reset}")
        elif args.from_restart:
            print(f"{c.cyan}  [POST-RESTART RECOVERY: Restoring your previous workspace automatically]{c.reset}")
        print(f"{c.bold}{c.green}========================================================{c.reset}\n")

        if args.from_restart and not args.dry_run:
            wait_sec = max(0, int(args.startup_wait))
            if wait_sec > 0:
                print(f"{c.bold}[0/2] Letting Windows desktop & Wi-Fi settle ({wait_sec}s)...{c.reset}")
                cd_res = run_countdown(
                    seconds=wait_sec,
                    logger=logger,
                    action_label="Restoring workspace",
                )
                if cd_res.cancelled:
                    print(f"\n{c.bold}{c.yellow}  AUTO-RECOVERY CANCELLED ({cd_res.reason}).{c.reset}")
                    print(f"  {c.dim}You can still run KABOOM - Wake Up anytime.{c.reset}")
                    print(f"  {c.dim}Log file: {log_path}{c.reset}")
                    pause_before_exit(args.no_pause)
                    return 0
                print("")

        # --- Phase 1: Load and Validate Workspace Snapshot ---
        print(f"{c.bold}[1/2] Reading workspace snapshot...{c.reset}")
        try:
            snapshot, resolved_path = load_snapshot(snapshot_path=snapshot_path, logger=logger)
        except FileNotFoundError:
            msg = f"No workspace snapshot found at: {snapshot_path}"
            logger.warning(msg)
            print(f"  {c.yellow}{msg}{c.reset}")
            print("  Run KABOOM - Rest Well first to capture your workspace before shutdown.")
            print(f"\n  {c.dim}Log file: {log_path}{c.reset}")
            pause_before_exit(args.no_pause)
            return 1
        except SnapshotValidationError as exc:
            logger.error("Invalid or corrupted workspace snapshot: %s", exc)
            print(f"  {c.red}Snapshot is invalid or corrupted:{c.reset} {exc}")
            print("  Run KABOOM - Rest Well to generate a fresh valid workspace snapshot.")
            print(f"\n  {c.dim}Log file: {log_path}{c.reset}")
            pause_before_exit(args.no_pause)
            return 1

        print(f"  Snapshot:  {resolved_path}")
        if snapshot.snapshot_id:
            print(f"  ID:        {snapshot.snapshot_id}")
        print(f"  Captured:  {snapshot.created_at}")
        print(
            f"  Recorded:  {len(snapshot.applications)} app(s) "
            f"({len(snapshot.closed_apps)} closed, {len(snapshot.skipped_apps)} skipped at shutdown)\n"
        )

        if not snapshot.applications:
            logger.info("Snapshot contains 0 applications to restore.")
            print(f"  {c.yellow}Snapshot recorded no user applications to restore.{c.reset}")
            print(f"\n  {c.dim}Log file: {log_path}{c.reset}")
            pause_before_exit(args.no_pause)
            return 0

        # --- Phase 2: Restore Workspace ---
        print(f"{c.bold}[2/2] Restoring workspace applications...{c.reset}")
        report = restore_workspace(
            snapshot=snapshot,
            snapshot_path=resolved_path,
            logger=logger,
            dry_run=args.dry_run,
            launch_delay=max(0.0, args.delay),
            progress_cb=print,
        )

        if report.blocked_by_lock:
            print(f"\n  {c.yellow}Skipped:{c.reset} {report.block_reason}")
        else:
            verb = "planned" if args.dry_run else "restored"
            summary_color = c.green if not report.failed else c.yellow
            print(
                f"\n  {summary_color}Done:{c.reset} {len(report.restored)} {verb}, "
                f"{len(report.skipped)} skipped, {len(report.failed)} failed."
            )
            if not args.dry_run and not args.from_restart and peek_pending_restart_recovery() is not None:
                # Manual Wake Up already restored the workspace; clear any lingering restart marker
                disarm_post_restart_recovery(logger=logger)

        if args.from_restart and not args.dry_run and claimed_marker is not None and claimed_marker.notify_telegram:
            try:
                summary_items = [
                    f"{'✅' if it.status == 'restored' else ('⏭️' if it.status == 'skipped' else '❌')} {it.name} — {it.detail}"
                    for it in report.items[:10]
                ]
                save_recovery_result(
                    RestartRecoveryResult(
                        completed_at=datetime.now().astimezone().isoformat(timespec="seconds"),
                        restored_count=len(report.restored),
                        skipped_count=len(report.skipped),
                        failed_count=len(report.failed),
                        blocked_by_lock=report.blocked_by_lock,
                        block_reason=report.block_reason,
                        summary_items=summary_items,
                        notify_telegram=True,
                    )
                )
            except Exception as res_exc:
                logger.warning("Could not write post-restart recovery result: %s", res_exc)

        print(f"  {c.dim}Log file: {log_path}{c.reset}")
        pause_before_exit(args.no_pause)
        return 0

    except Exception as exc:
        logger.exception("Unhandled error during KABOOM Wake Up execution: %s", exc)
        print(f"\n{c.red}  Unexpected error: {exc}{c.reset}")
        print(f"  {c.dim}See log: {log_path}{c.reset}")
        pause_before_exit(args.no_pause)
        return 1

    finally:
        logger.info("Run finished at %s.", datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
        close_logger(logger)


if __name__ == "__main__":
    sys.exit(main())
