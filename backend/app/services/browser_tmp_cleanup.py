"""Cleanup helpers for orphaned Chrome / Playwright temporary profile directories."""

import logging
import os
import shutil
import tempfile
import time
from typing import Iterable

logger = logging.getLogger(__name__)

PROFILE_PREFIXES = ("playwright_chromiumdev_profile-", "com.google.Chrome.")
STALE_AFTER_S = 3 * 3600


def extract_user_data_dirs(args: Iterable[str]) -> list[str]:
    """Return all non-empty --user-data-dir values from an argv sequence."""
    args_list = list(args)
    dirs: list[str] = []
    for idx, raw in enumerate(args_list):
        arg = raw.strip()
        if arg.startswith("--user-data-dir="):
            val = arg.split("=", 1)[1].strip()
            if val:
                dirs.append(val)
        elif arg == "--user-data-dir" and idx + 1 < len(args_list):
            val = args_list[idx + 1].strip()
            if val and not val.startswith("-"):
                dirs.append(val)
    return dirs


def profiles_in_use(proc_dir: str = "/proc") -> set[str]:
    """Read /proc/<pid>/cmdline entries and return resolved --user-data-dir paths in use."""
    proc_path = os.fspath(proc_dir)
    try:
        entries = os.listdir(proc_path)
    except OSError:
        return set()

    in_use: set[str] = set()
    for entry in entries:
        if not entry.isdigit():
            continue
        cmdline_path = os.path.join(proc_path, entry, "cmdline")
        try:
            with open(cmdline_path, "rb") as f:
                data = f.read()
        except OSError:
            continue
        if not data:
            continue
        args = [part.decode("utf-8", errors="replace") for part in data.split(b"\0")]
        for val in extract_user_data_dirs(args):
            try:
                in_use.add(os.path.realpath(val))
            except OSError:
                continue
    return in_use


def remove_profiles(
    paths: Iterable[str | os.PathLike[str]],
    *,
    tmp_dir: str | os.PathLike[str] | None = None,
) -> int:
    """Remove real profile directories inside tmp_dir matching PROFILE_PREFIXES."""
    base_dir = tempfile.gettempdir() if tmp_dir is None else os.fspath(tmp_dir)
    expected_parent = os.path.realpath(base_dir)
    removed = 0
    seen: set[str] = set()

    for raw in paths:
        if not raw:
            continue
        abs_path = os.path.abspath(os.fspath(raw))
        if abs_path in seen:
            continue
        seen.add(abs_path)
        if os.path.islink(abs_path):
            continue
        if os.path.realpath(os.path.dirname(abs_path)) != expected_parent:
            continue
        if not os.path.basename(abs_path).startswith(PROFILE_PREFIXES):
            continue
        if not os.path.isdir(abs_path):
            continue
        shutil.rmtree(abs_path, ignore_errors=True)
        if not os.path.exists(abs_path):
            removed += 1
    return removed


def _dir_size_bytes(path: str) -> int:
    total = 0
    stack = [path]
    while stack:
        curr = stack.pop()
        try:
            with os.scandir(curr) as it:
                for entry in it:
                    try:
                        if entry.is_symlink():
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return total


def sweep_stale_profiles(
    tmp_dir: str | os.PathLike[str] | None = None,
    max_age_s: float = STALE_AFTER_S,
    proc_dir: str = "/proc",
    now: float | None = None,
) -> int:
    """Delete stale prefixed temp profile dirs not referenced by any running process."""
    try:
        target_dir = tempfile.gettempdir() if tmp_dir is None else os.fspath(tmp_dir)
        now_ts = time.time() if now is None else now
        aged_candidates: list[tuple[str, str]] = []

        with os.scandir(target_dir) as it:
            for entry in it:
                if not entry.name.startswith(PROFILE_PREFIXES):
                    continue
                try:
                    if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                        continue
                    mtime = entry.stat(follow_symlinks=False).st_mtime
                except OSError:
                    continue
                if (now_ts - mtime) > max_age_s:
                    aged_candidates.append((entry.path, os.path.realpath(entry.path)))

        if not aged_candidates:
            return 0

        in_use = profiles_in_use(proc_dir=proc_dir)
        to_remove = [path for path, resolved in aged_candidates if resolved not in in_use]
        if not to_remove:
            return 0

        sizes = {path: _dir_size_bytes(path) for path in to_remove}
        if tmp_dir is None or os.path.realpath(target_dir) == os.path.realpath(tempfile.gettempdir()):
            removed = remove_profiles(to_remove)
        else:
            removed = remove_profiles(to_remove, tmp_dir=target_dir)

        if removed > 0:
            freed_mb = sum(sz for path, sz in sizes.items() if not os.path.exists(path)) / (1024 * 1024)
            logger.info("Swept %d stale Chrome temp profile(s), freed %.1f MB", removed, freed_mb)
        return removed
    except OSError as exc:
        logger.warning("Failed to sweep stale Chrome temp profiles: %s", exc)
        return 0
