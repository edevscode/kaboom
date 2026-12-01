"""Safe Windows & User temporary file cleanup with strict personal/profile safeguards."""

from __future__ import annotations

from dataclasses import dataclass, field
import logging
import os
from pathlib import Path
import sys
import tempfile
from typing import Callable, Optional

from kaboom.winapi import FILE_ATTRIBUTE_REPARSE_POINT


MAX_LOGGED_FAILURES_PER_DIR = 50

# Directory names that MUST NEVER be deleted or traversed into
FORBIDDEN_DIR_NAMES: frozenset[str] = frozenset(
    {
        "desktop",
        "documents",
        "my documents",
        "downloads",
        "pictures",
        "my pictures",
        "videos",
        "my videos",
        "music",
        "my music",
        "onedrive",
        "user data",
        "profiles",
        "mozilla",
        "firefox",
        "chrome",
        "chromium",
        "edge",
        "bravesoftware",
        "opera software",
        "vivaldi",
        "waterfox",
        "system32",
        "syswow64",
        "winsxs",
    }
)

# Relative path fragments representing browser profiles or personal trees
FORBIDDEN_PATH_FRAGMENTS: tuple[str, ...] = (
    os.path.normcase(r"\google\chrome\user data"),
    os.path.normcase(r"\microsoft\edge\user data"),
    os.path.normcase(r"\bravesoftware\brave-browser\user data"),
    os.path.normcase(r"\mozilla\firefox\profiles"),
    os.path.normcase(r"\opera software"),
    os.path.normcase(r"\vivaldi\user data"),
    os.path.normcase(r"\appdata\roaming"),
    os.path.normcase(r"\documents"),
    os.path.normcase(r"\desktop"),
    os.path.normcase(r"\downloads"),
    os.path.normcase(r"\pictures"),
    os.path.normcase(r"\videos"),
    os.path.normcase(r"\music"),
    os.path.normcase(r"\onedrive"),
)


@dataclass
class CleanupFailure:
    """Single skipped or failed temp item."""

    path: str
    reason: str


@dataclass
class DirectoryCleanupResult:
    """Cleanup statistics for one temporary directory."""

    label: str
    path: Path
    files_deleted: int = 0
    dirs_deleted: int = 0
    bytes_freed: int = 0
    skipped_count: int = 0
    failures: list[CleanupFailure] = field(default_factory=list)
    aborted_reason: Optional[str] = None


@dataclass
class TempCleanupReport:
    """Aggregated summary of all cleaned temporary directories."""

    results: list[DirectoryCleanupResult] = field(default_factory=list)

    @property
    def total_files_deleted(self) -> int:
        return sum(r.files_deleted for r in self.results)

    @property
    def total_dirs_deleted(self) -> int:
        return sum(r.dirs_deleted for r in self.results)

    @property
    def total_bytes_freed(self) -> int:
        return sum(r.bytes_freed for r in self.results)

    @property
    def total_skipped(self) -> int:
        return sum(r.skipped_count for r in self.results)


def _is_reparse_point_or_symlink(path: str | Path) -> bool:
    """Return True if path is a symlink, Windows junction, or any NTFS reparse point."""
    try:
        st = os.lstat(path)
        attrs = getattr(st, "st_file_attributes", 0)
        if attrs & FILE_ATTRIBUTE_REPARSE_POINT:
            return True
        return os.path.islink(path)
    except OSError:
        # If we cannot inspect attributes safely, treat as unsafe to traverse
        return True


def _normalize(path: Path) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


def is_safe_temp_directory(path: Path, allow_custom_sandbox: bool = False) -> tuple[bool, str]:
    """Verify a target directory is strictly a safe temporary directory."""
    if not path.exists():
        return False, "directory does not exist"
    if _is_reparse_point_or_symlink(path):
        return False, "target is a symlink/junction (refused)"
    if not path.is_dir():
        return False, "target is not a directory"

    resolved = path.resolve()
    norm = _normalize(resolved)

    # Never touch drive roots (e.g., C:\)
    if len(resolved.parts) <= 1:
        return False, "refused drive root"

    # Never touch critical root folders or user profile roots
    home_norm = _normalize(Path.home())
    sys_root_norm = _normalize(Path(os.environ.get("SystemRoot", r"C:\Windows")))
    local_app_data = os.environ.get("LOCALAPPDATA")
    forbidden_exact = {
        home_norm,
        sys_root_norm,
        os.path.normcase(os.path.join(sys_root_norm, "system32")),
        os.path.normcase(os.path.join(sys_root_norm, "syswow64")),
        _normalize(Path(os.environ.get("ProgramFiles", r"C:\Program Files"))),
        _normalize(Path(os.environ.get("ProgramData", r"C:\ProgramData"))),
    }
    if local_app_data:
        forbidden_exact.add(_normalize(Path(local_app_data)))

    if norm in forbidden_exact:
        return False, "refused protected system/profile root directory"

    # Never touch personal folders or browser profile paths
    for frag in FORBIDDEN_PATH_FRAGMENTS:
        if frag in norm:
            return False, f"refused protected personal/browser path ({frag})"

    if not allow_custom_sandbox:
        # Require directory name or parent chain to clearly be a Temp folder
        part_names_lower = [p.lower() for p in resolved.parts]
        if resolved.name.lower() not in {"temp", "tmp"} and "temp" not in part_names_lower:
            return False, "path does not appear to be a Windows/User Temp directory"

    return True, "ok"


def get_default_temp_targets() -> list[tuple[str, Path]]:
    """Return deduplicated (label, Path) list of User Temp and Windows Temp directories."""
    targets: list[tuple[str, Path]] = []
    seen: set[str] = set()

    def _add(label: str, raw: Optional[str]) -> None:
        if not raw:
            return
        try:
            p = Path(raw).resolve()
        except OSError:
            return
        key = _normalize(p)
        if key not in seen:
            seen.add(key)
            targets.append((label, p))

    # Current user's temporary directory
    _add("User Temp", tempfile.gettempdir())
    _add("User Temp (TEMP)", os.environ.get("TEMP"))
    _add("User Temp (TMP)", os.environ.get("TMP"))

    # Windows system temporary directory
    sys_root = os.environ.get("SystemRoot", r"C:\Windows")
    _add("Windows Temp", os.path.join(sys_root, "Temp"))

    return targets


def _get_protected_paths(extra_protected: Optional[list[Path]] = None) -> set[str]:
    """Build normalized paths that must never be deleted even if inside Temp."""
    protected: set[str] = set()

    # CRITICAL: Protect PyInstaller's own _MEI* runtime extraction folder!
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        try:
            protected.add(_normalize(Path(meipass).resolve()))
        except OSError:
            protected.add(_normalize(Path(meipass)))

    if extra_protected:
        for p in extra_protected:
            try:
                protected.add(_normalize(Path(p).resolve()))
            except OSError:
                protected.add(_normalize(Path(p)))

    return protected


def _is_under_protected(norm_path: str, protected_paths: set[str]) -> bool:
    for prot in protected_paths:
        if norm_path == prot or norm_path.startswith(prot + os.sep):
            return True
    return False


def _clean_directory_recursive(
    dir_path: Path,
    result: DirectoryCleanupResult,
    protected_paths: set[str],
    dry_run: bool,
    is_root: bool = False,
) -> bool:
    """Clean contents of dir_path safely. Returns True if all children were cleared."""
    all_cleared = True

    try:
        entries = list(os.scandir(dir_path))
    except (PermissionError, OSError) as exc:
        result.skipped_count += 1
        result.failures.append(CleanupFailure(str(dir_path), f"inaccessible directory ({exc.strerror or exc})"))
        return False

    for entry in entries:
        entry_path = Path(entry.path)
        norm_entry = _normalize(entry_path)

        # 1. Never delete or follow protected runtime/log paths
        if _is_under_protected(norm_entry, protected_paths):
            result.skipped_count += 1
            result.failures.append(CleanupFailure(entry.path, "protected active runtime/log path"))
            all_cleared = False
            continue

        # 2. Never follow or traverse symlinks / NTFS junctions / reparse points
        if _is_reparse_point_or_symlink(entry.path):
            result.skipped_count += 1
            result.failures.append(CleanupFailure(entry.path, "skipped symlink/junction (safety safeguard)"))
            all_cleared = False
            continue

        # 3. Never touch directories matching personal or browser profile names
        try:
            is_dir = entry.is_dir(follow_symlinks=False)
        except OSError as exc:
            result.skipped_count += 1
            result.failures.append(CleanupFailure(entry.path, f"stat failed ({exc.strerror or exc})"))
            all_cleared = False
            continue

        if is_dir:
            if entry.name.lower() in FORBIDDEN_DIR_NAMES:
                result.skipped_count += 1
                result.failures.append(CleanupFailure(entry.path, "skipped protected folder name"))
                all_cleared = False
                continue

            child_cleared = _clean_directory_recursive(
                dir_path=entry_path,
                result=result,
                protected_paths=protected_paths,
                dry_run=dry_run,
                is_root=False,
            )

            if child_cleared:
                if dry_run:
                    result.dirs_deleted += 1
                else:
                    try:
                        os.rmdir(entry.path)
                        result.dirs_deleted += 1
                    except (PermissionError, OSError) as exc:
                        result.skipped_count += 1
                        result.failures.append(
                            CleanupFailure(entry.path, f"locked/inaccessible dir ({exc.strerror or exc})")
                        )
                        all_cleared = False
            else:
                all_cleared = False
        else:
            try:
                size = entry.stat(follow_symlinks=False).st_size
            except OSError:
                size = 0

            if dry_run:
                result.files_deleted += 1
                result.bytes_freed += size
            else:
                try:
                    os.unlink(entry.path)
                    result.files_deleted += 1
                    result.bytes_freed += size
                except (PermissionError, OSError) as exc:
                    result.skipped_count += 1
                    result.failures.append(
                        CleanupFailure(entry.path, f"locked/inaccessible file ({exc.strerror or exc})")
                    )
                    all_cleared = False

    return all_cleared and not is_root


def format_bytes(num_bytes: int) -> str:
    """Format byte count into a clean human-readable string."""
    units = ("B", "KB", "MB", "GB", "TB")
    size = float(max(0, num_bytes))
    for unit in units:
        if size < 1024.0 or unit == units[-1]:
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024.0
    return f"{num_bytes} B"


def clean_temp_directories(
    logger: logging.Logger,
    dry_run: bool = False,
    targets: Optional[list[tuple[str, Path]]] = None,
    extra_protected: Optional[list[Path]] = None,
    allow_custom_sandbox: bool = False,
    progress_cb: Optional[Callable[[str], None]] = None,
) -> TempCleanupReport:
    """Clean safe temporary files from User Temp and Windows Temp directories."""
    target_list = targets if targets is not None else get_default_temp_targets()
    protected_paths = _get_protected_paths(extra_protected=extra_protected)
    report = TempCleanupReport()

    for label, target_path in target_list:
        dir_result = DirectoryCleanupResult(label=label, path=target_path)
        report.results.append(dir_result)

        safe, reason = is_safe_temp_directory(
            target_path,
            allow_custom_sandbox=allow_custom_sandbox,
        )
        if not safe:
            dir_result.aborted_reason = reason
            logger.warning("TEMP SKIPPED [%s] %s - %s", label, target_path, reason)
            if progress_cb:
                progress_cb(f"  [SKIP]  {label} ({target_path}): {reason}")
            continue

        if progress_cb:
            verb = "Scanning" if dry_run else "Cleaning"
            progress_cb(f"  [TEMP]  {verb} {label}: {target_path}")

        _clean_directory_recursive(
            dir_path=target_path,
            result=dir_result,
            protected_paths=protected_paths,
            dry_run=dry_run,
            is_root=True,
        )

        logger.info(
            "TEMP [%s] %s: %d file(s), %d folder(s) %s (%s), %d item(s) skipped.",
            label,
            target_path,
            dir_result.files_deleted,
            dir_result.dirs_deleted,
            "would be removed" if dry_run else "removed",
            format_bytes(dir_result.bytes_freed),
            dir_result.skipped_count,
        )

        # Keep logs lightweight: log individual failures up to cap + summary remainder
        logged_failures = dir_result.failures[:MAX_LOGGED_FAILURES_PER_DIR]
        for failure in logged_failures:
            logger.info("  CLEANUP SKIPPED: %s - %s", failure.path, failure.reason)
        overflow = len(dir_result.failures) - len(logged_failures)
        if overflow > 0:
            logger.info(
                "  ... and %d additional locked/inaccessible item(s) skipped in %s.",
                overflow,
                target_path,
            )

        if progress_cb:
            action_word = "would free" if dry_run else "freed"
            progress_cb(
                f"          -> {dir_result.files_deleted} files, {dir_result.dirs_deleted} folders "
                f"({action_word} {format_bytes(dir_result.bytes_freed)}), "
                f"{dir_result.skipped_count} locked/skipped"
            )

    return report
