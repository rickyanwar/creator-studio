#!/usr/bin/env python3
"""Deterministic, hash/anchor-guarded patcher for /root/.hermes/scripts/9router-autoupdate.py.

Preserves all existing staged-update, STB relay transport, PM2 rollback, and
configuration/DB invariants while hooking the compact Jina Reader patcher
(/opt/9router-local-fixes/jina-compact/patch_router.py) into patches(package)
and verifying node --check on the candidate route.js and adjacent helpers.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import stat
import sys
from pathlib import Path

PATCH_VERSION = "1.0.0"
COMPACT_BUNDLE_DIR = "/opt/9router-local-fixes/jina-compact"
COMPACT_PATCHER_PATH = f"{COMPACT_BUNDLE_DIR}/patch_router.py"

EXPECTED_ORIGINAL_SHA256 = "079b2c86a5a048b271824b0a18722b82278990e833e6ec6c142ffd1a81f62c9b"
EXPECTED_PATCHED_SHA256 = "893c9fc09a7cd07603e2dea47020f83b3b61bc5a85a9a2e6038e6e048fa526b7"

ANCHOR_IMPORTS = (
    ("pathlib import", "from pathlib import Path\n"),
    ("tempfile import", "import tempfile\n"),
)
ANCHOR_AFTER_PATCHES = "\n\ndef restart():\n"

ANCHOR_PATCHES = (
    "def patches(package):\n"
    "    build = package / 'app/.next-cli-build'\n"
    "    # Owner policy: STB transport only; no combo, ToS guard, dashboard or appeal patches.\n"
    "    run(['bash', SKILLS / '9router-antigravity-fallback/scripts/relay-stb-fallback.sh', build / 'server/chunks'])\n"
    "    print(run(['/usr/bin/node', SKILLS / '9router-antigravity-fallback/scripts/test-stb-fallback.cjs', build]).strip(), flush=True)\n"
)

PATCHED_PATCHES = (
    ANCHOR_PATCHES
    + "    route = build / 'server/app/api/v1/web/fetch/route.js'\n"
    + "    with tempfile.TemporaryDirectory(prefix='compact-backup-') as backup_dir:\n"
    + "        print(run([\n"
    + "            '/usr/bin/python3',\n"
    + f"            '{COMPACT_PATCHER_PATH}',\n"
    + "            '--target', route,\n"
    + "            '--in-place',\n"
    + "            '--backup', Path(backup_dir) / 'route.js.orig',\n"
    + "            '--copy-helpers',\n"
    + "            '--json',\n"
    + "        ]).strip(), flush=True)\n"
    + "    for check_target in (route, route.parent / 'compact_reader.js', route.parent / 'compact_jina.cjs'):\n"
    + "        run(['/usr/bin/node', '--check', check_target])\n"
)


class PatchError(RuntimeError):
    """Raised when preflight, hash, anchor, or I/O validation fails."""


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _assert_not_readonly_fixture(path: Path) -> None:
    resolved = path.resolve()
    if resolved.parent.name == "router-fixture":
        raise PatchError(f"Refusing to modify read-only fixture path: {resolved}")


def _atomic_write_bytes(dest: Path, data: bytes, default_mode: int = 0o644) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    mode = stat.S_IMODE(dest.stat().st_mode) if dest.exists() else default_mode
    tmp = dest.with_name(f".{dest.name}.tmp.{os.getpid()}")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
        try:
            os.write(fd, data)
        finally:
            os.close(fd)
        os.chmod(tmp, mode)
        os.replace(tmp, dest)
    except Exception:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
        raise


def _write_backup_exclusive(backup_path: Path, data: bytes) -> None:
    _assert_not_readonly_fixture(backup_path)
    backup_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(backup_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError as exc:
        raise PatchError(f"Backup path already exists (refusing overwrite): {backup_path}") from exc
    try:
        os.write(fd, data)
    finally:
        os.close(fd)


def compute_patched_content(raw_bytes: bytes) -> dict:
    """Validate input bytes and compute patched 9router-autoupdate.py content without writing."""
    actual_sha = sha256_bytes(raw_bytes)
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise PatchError("Target 9router-autoupdate.py is not valid UTF-8") from exc

    if actual_sha == EXPECTED_PATCHED_SHA256:
        return {
            "status": "already_patched",
            "original_sha256": EXPECTED_ORIGINAL_SHA256,
            "current_sha256": actual_sha,
            "patched_sha256": EXPECTED_PATCHED_SHA256,
            "patched_bytes": raw_bytes,
        }

    if actual_sha != EXPECTED_ORIGINAL_SHA256:
        raise PatchError(
            f"Unknown 9router-autoupdate.py SHA256 {actual_sha} "
            f"(expected original {EXPECTED_ORIGINAL_SHA256})"
        )

    for label, anchor in [*ANCHOR_IMPORTS, ("patches()", ANCHOR_PATCHES), ("restart()", ANCHOR_AFTER_PATCHES)]:
        count = text.count(anchor)
        if count != 1:
            raise PatchError(f"Anchor {label} count mismatch: expected 1, found {count}")

    patched = text.replace(ANCHOR_PATCHES, PATCHED_PATCHES, 1)

    if patched.count(PATCHED_PATCHES) != 1:
        raise PatchError("Post-patch verification failed: patched patches() count != 1")
    if text.split(ANCHOR_PATCHES, 1) != patched.split(PATCHED_PATCHES, 1):
        raise PatchError("Post-patch verification failed: content outside patches() changed unexpectedly")

    try:
        compile(patched, "<9router-autoupdate.py>", "exec")
    except SyntaxError as exc:
        raise PatchError(f"Post-patch syntax check failed: {exc}") from exc

    patched_bytes = patched.encode("utf-8")
    patched_sha = sha256_bytes(patched_bytes)
    if patched_sha != EXPECTED_PATCHED_SHA256:
        raise PatchError(
            f"Unexpected patched SHA256 {patched_sha} (expected {EXPECTED_PATCHED_SHA256})"
        )

    return {
        "status": "patched",
        "original_sha256": actual_sha,
        "current_sha256": actual_sha,
        "patched_sha256": patched_sha,
        "patched_bytes": patched_bytes,
    }


def run_patch(args: argparse.Namespace) -> dict:
    target = Path(args.target)
    if not target.is_file():
        raise PatchError(f"Target file does not exist: {target}")

    if args.rollback:
        if args.output or args.in_place:
            raise PatchError("--rollback cannot be combined with --output or --in-place")
        if not args.backup:
            raise PatchError("--rollback requires --backup")
        _assert_not_readonly_fixture(target)
        backup_path = Path(args.backup)
        if not backup_path.is_file():
            raise PatchError(f"Backup file does not exist: {backup_path}")
        backup_bytes = backup_path.read_bytes()
        backup_sha = sha256_bytes(backup_bytes)
        if backup_sha != EXPECTED_ORIGINAL_SHA256:
            raise PatchError(
                f"Backup SHA256 {backup_sha} does not match expected original {EXPECTED_ORIGINAL_SHA256}"
            )
        if not args.dry_run and not args.check:
            _atomic_write_bytes(target, backup_bytes)
        return {
            "status": "would_rollback" if (args.dry_run or args.check) else "rolled_back",
            "patch_version": PATCH_VERSION,
            "target": str(target),
            "backup": str(backup_path),
            "restored_sha256": backup_sha,
            "dry_run": bool(args.dry_run or args.check),
        }

    if args.output and args.in_place:
        raise PatchError("Specify at most one of --output or --in-place")

    raw_bytes = target.read_bytes()
    result = compute_patched_content(raw_bytes)

    report = {
        "status": result["status"],
        "patch_version": PATCH_VERSION,
        "compact_patcher": COMPACT_PATCHER_PATH,
        "target": str(target),
        "original_sha256": result["original_sha256"],
        "current_sha256": result["current_sha256"],
        "patched_sha256": result["patched_sha256"],
        "dry_run": bool(args.dry_run or args.check),
    }

    if args.dry_run or args.check:
        return report

    if args.output:
        if args.backup:
            raise PatchError("--backup is only valid with --in-place or --rollback")
        out_path = Path(args.output)
        _assert_not_readonly_fixture(out_path)
        _atomic_write_bytes(out_path, result["patched_bytes"])
        report["output"] = str(out_path)
        return report

    if args.in_place:
        _assert_not_readonly_fixture(target)
        if result["status"] == "patched":
            if args.backup:
                _write_backup_exclusive(Path(args.backup), raw_bytes)
                report["backup"] = str(args.backup)
            _atomic_write_bytes(target, result["patched_bytes"])
        return report

    raise PatchError("Specify one of --dry-run, --check, --output PATH, or --in-place")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Deterministic hash/anchor-guarded patcher for 9router-autoupdate.py",
    )
    parser.add_argument("--target", required=True, help="Path to 9router-autoupdate.py to inspect or patch")
    parser.add_argument("--output", help="Write patched updater script to a separate output path")
    parser.add_argument("--in-place", action="store_true", help="Modify --target in place (never allowed on fixture)")
    parser.add_argument("--backup", help="Exclusive 0600 backup path for original updater (with --in-place or --rollback)")
    parser.add_argument("--dry-run", action="store_true", help="Validate hash/anchors and report without writing")
    parser.add_argument("--check", action="store_true", help="Preflight check (alias for read-only verification)")
    parser.add_argument("--rollback", action="store_true", help="Restore --target from --backup after verifying original SHA256")
    parser.add_argument("--json", action="store_true", help="Emit machine-readable JSON output")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        report = run_patch(args)
    except PatchError as exc:
        if args.json:
            print(json.dumps({"status": "error", "error": str(exc)}), file=sys.stderr)
        else:
            print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(
            f"[{report['status']}] patch_version={report['patch_version']} "
            f"target={report['target']} "
            f"sha256={report.get('patched_sha256') or report.get('restored_sha256')}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
