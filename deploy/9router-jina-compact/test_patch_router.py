#!/usr/bin/env python3
"""Unit tests for deploy/9router-jina-compact/patch_router.py."""

from __future__ import annotations

import shutil
import stat
import sys
import tempfile
import unittest
from pathlib import Path

PATCH_DIR = Path(__file__).resolve().parent
REPO_ROOT = PATCH_DIR.parent.parent
FIXTURE_ROUTE = REPO_ROOT / ".notes" / "router-fixture" / "route.js"

sys.path.insert(0, str(PATCH_DIR))
import patch_router  # noqa: E402


class PatchRouterTests(unittest.TestCase):
    @unittest.skipUnless(FIXTURE_ROUTE.is_file(), "Requires local fixture .notes/router-fixture/route.js")
    def test_fixture_hash_matches_and_dry_run_preserves_fixture(self) -> None:
        before = FIXTURE_ROUTE.read_bytes()
        self.assertEqual(patch_router.sha256_bytes(before), patch_router.EXPECTED_ORIGINAL_SHA256)

        rc = patch_router.main(["--target", str(FIXTURE_ROUTE), "--dry-run"])
        self.assertEqual(rc, 0)
        self.assertEqual(FIXTURE_ROUTE.read_bytes(), before)

    @unittest.skipUnless(FIXTURE_ROUTE.is_file(), "Requires local fixture .notes/router-fixture/route.js")
    def test_refuses_in_place_on_readonly_fixture(self) -> None:
        rc = patch_router.main(["--target", str(FIXTURE_ROUTE), "--in-place"])
        self.assertNotEqual(rc, 0)

    @unittest.skipUnless(FIXTURE_ROUTE.is_file(), "Requires local fixture .notes/router-fixture/route.js")
    def test_patch_to_output_idempotency_and_helpers_copy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            target = tmp_path / "route.orig.js"
            out = tmp_path / "out" / "route.js"
            shutil.copy2(FIXTURE_ROUTE, target)

            rc = patch_router.main(
                ["--target", str(target), "--output", str(out), "--copy-helpers"]
            )
            self.assertEqual(rc, 0)
            self.assertTrue(out.is_file())
            self.assertTrue((out.parent / "compact_jina.cjs").is_file())
            self.assertTrue((out.parent / "compact_reader.js").is_file())
            self.assertEqual(
                patch_router.sha256_bytes(out.read_bytes()),
                patch_router.EXPECTED_PATCHED_SHA256,
            )
            # Original copy untouched.
            self.assertEqual(
                patch_router.sha256_bytes(target.read_bytes()),
                patch_router.EXPECTED_ORIGINAL_SHA256,
            )

            # Re-running on already-patched file succeeds idempotently.
            rc2 = patch_router.main(["--target", str(out), "--dry-run"])
            self.assertEqual(rc2, 0)
            rc3 = patch_router.main(["--target", str(out), "--in-place"])
            self.assertEqual(rc3, 0)
            self.assertEqual(
                patch_router.sha256_bytes(out.read_bytes()),
                patch_router.EXPECTED_PATCHED_SHA256,
            )

    @unittest.skipUnless(FIXTURE_ROUTE.is_file(), "Requires local fixture .notes/router-fixture/route.js")
    def test_in_place_backup_and_rollback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            target = tmp_path / "route.js"
            backup = tmp_path / "route.js.bak"
            shutil.copy2(FIXTURE_ROUTE, target)

            rc = patch_router.main(
                ["--target", str(target), "--in-place", "--backup", str(backup), "--copy-helpers"]
            )
            self.assertEqual(rc, 0)
            self.assertEqual(
                patch_router.sha256_bytes(target.read_bytes()),
                patch_router.EXPECTED_PATCHED_SHA256,
            )
            self.assertEqual(
                patch_router.sha256_bytes(backup.read_bytes()),
                patch_router.EXPECTED_ORIGINAL_SHA256,
            )
            mode = stat.S_IMODE(backup.stat().st_mode)
            self.assertEqual(mode, 0o600)

            # Rollback restores exact original bytes.
            rc_rb = patch_router.main(
                ["--target", str(target), "--rollback", "--backup", str(backup)]
            )
            self.assertEqual(rc_rb, 0)
            self.assertEqual(
                patch_router.sha256_bytes(target.read_bytes()),
                patch_router.EXPECTED_ORIGINAL_SHA256,
            )

            # Refuses overwriting existing backup when patching again.
            rc_dup_bak = patch_router.main(
                ["--target", str(target), "--in-place", "--backup", str(backup)]
            )
            self.assertNotEqual(rc_dup_bak, 0)

    @unittest.skipUnless(FIXTURE_ROUTE.is_file(), "Requires local fixture .notes/router-fixture/route.js")
    def test_refuses_unknown_hash_and_missing_or_repeated_anchors(self) -> None:
        orig_bytes = FIXTURE_ROUTE.read_bytes()
        # Slightly altered comment -> unknown SHA256 even though anchors remain intact.
        with self.assertRaises(patch_router.PatchError):
            patch_router.compute_patched_content(orig_bytes + b"/*extra*/")

        # Missing anchor / corrupted anchor inside compute_patched_content check.
        bad_anchor = orig_bytes.replace(b"Unsupported provider:", b"Unsupported_provider:")
        with self.assertRaises(patch_router.PatchError):
            patch_router.compute_patched_content(bad_anchor)

        # Repeated anchor also rejected.
        dup_anchor = orig_bytes + patch_router.ANCHOR_M.encode("utf-8")
        with self.assertRaises(patch_router.PatchError):
            patch_router.compute_patched_content(dup_anchor)

        # Tampered patched file rejected.
        patched = patch_router.compute_patched_content(orig_bytes)["patched_bytes"]
        with self.assertRaises(patch_router.PatchError):
            patch_router.compute_patched_content(patched + b" ")

    @unittest.skipUnless(FIXTURE_ROUTE.is_file(), "Requires local fixture .notes/router-fixture/route.js")
    def test_absolute_helper_path_mode_and_validation(self) -> None:
        orig_bytes = FIXTURE_ROUTE.read_bytes()
        with self.assertRaises(patch_router.PatchError):
            patch_router.compute_patched_content(orig_bytes, helper_path="relative/compact_jina.cjs")

        res = patch_router.compute_patched_content(
            orig_bytes, helper_path="/opt/9router-local-fixes/jina-compact/compact_jina.cjs"
        )
        self.assertEqual(res["status"], "patched")
        self.assertIn(
            b'require("/opt/9router-local-fixes/jina-compact/compact_jina.cjs")',
            res["patched_bytes"],
        )

        # Idempotent detection works in absolute helper path mode too.
        again = patch_router.compute_patched_content(
            res["patched_bytes"], helper_path="/opt/9router-local-fixes/jina-compact/compact_jina.cjs"
        )
        self.assertEqual(again["status"], "already_patched")

    def test_synthetic_guards_run_without_fixture(self) -> None:
        with self.assertRaises(patch_router.PatchError):
            patch_router.compute_patched_content(b"/* synthetic unknown route.js */")
        with self.assertRaises(patch_router.PatchError):
            patch_router.build_patched_j(helper_path="relative/compact_jina.cjs")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            fake_fixture = tmp_path / "router-fixture" / "route.js"
            fake_fixture.parent.mkdir()
            fake_fixture.write_text("/* synthetic */", encoding="utf-8")
            self.assertNotEqual(
                patch_router.main(["--target", str(fake_fixture), "--in-place"]),
                0,
            )
            self.assertNotEqual(
                patch_router.main(["--target", str(tmp_path / "missing.js"), "--check"]),
                0,
            )


if __name__ == "__main__":
    unittest.main()
