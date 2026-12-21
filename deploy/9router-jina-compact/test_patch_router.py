#!/usr/bin/env python3
"""Unit tests for deploy/9router-jina-compact/patch_router.py."""

from __future__ import annotations

import contextlib
import io
import json
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

PATCH_DIR = Path(__file__).resolve().parent
REPO_ROOT = PATCH_DIR.parent.parent
FIXTURE_ROUTE = REPO_ROOT / ".notes" / "router-fixture" / "route.js"
FIXTURE_V110 = REPO_ROOT / ".notes" / "router-fixture" / "route.v110.js"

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
        if FIXTURE_V110.is_file():
            rc_v110 = patch_router.main(["--target", str(FIXTURE_V110), "--in-place"])
            self.assertNotEqual(rc_v110, 0)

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

            # Helper-only updates: --copy-helpers still copies changed helpers on already_patched.
            helper_copy = out.parent / "compact_jina.cjs"
            helper_copy.write_text("// stale helper\n", encoding="utf-8")
            rc3 = patch_router.main(["--target", str(out), "--in-place", "--copy-helpers"])
            self.assertEqual(rc3, 0)
            self.assertEqual(
                patch_router.sha256_bytes(out.read_bytes()),
                patch_router.EXPECTED_PATCHED_SHA256,
            )
            self.assertEqual(
                helper_copy.read_bytes(),
                (PATCH_DIR / "compact_jina.cjs").read_bytes(),
            )
            node_bin = shutil.which("node")
            self.assertIsNotNone(node_bin, "node binary is required for node --check")
            subprocess.run([node_bin, "--check", str(out)], check=True)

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

        # Again idempotent in absolute helper path mode too.
        again = patch_router.compute_patched_content(
            res["patched_bytes"], helper_path="/opt/9router-local-fixes/jina-compact/compact_jina.cjs"
        )
        self.assertEqual(again["status"], "already_patched")

    @unittest.skipUnless(
        FIXTURE_ROUTE.is_file() and FIXTURE_V110.is_file(),
        "Requires local fixtures .notes/router-fixture/{route.js,route.v110.js}",
    )
    def test_upgrade_from_v110_matches_fresh_patch_backup_rollback_and_idempotency(self) -> None:
        orig_bytes = FIXTURE_ROUTE.read_bytes()
        v110_bytes = FIXTURE_V110.read_bytes()
        self.assertEqual(
            patch_router.sha256_bytes(v110_bytes),
            patch_router.PREVIOUS_PATCHED_SHA256,
        )

        # Fresh patch from original 0.6.3 route.js.
        fresh_res = patch_router.compute_patched_content(orig_bytes)
        self.assertEqual(fresh_res["status"], "patched")
        self.assertNotIn("upgraded_from", fresh_res)
        self.assertEqual(fresh_res["patched_sha256"], patch_router.EXPECTED_PATCHED_SHA256)

        # Tampered v110 and v110 with --helper-path are both rejected.
        with self.assertRaises(patch_router.PatchError):
            patch_router.compute_patched_content(v110_bytes + b" ")
        with self.assertRaises(patch_router.PatchError):
            patch_router.compute_patched_content(
                v110_bytes,
                helper_path="/opt/9router-local-fixes/jina-compact/compact_jina.cjs",
            )

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            target = tmp_path / "route.js"
            backup = tmp_path / "route.js.orig"
            target.write_bytes(v110_bytes)

            # Dry-run check on v110 reports upgrade from 1.1.0 without modifying target.
            dry_buf = io.StringIO()
            with contextlib.redirect_stdout(dry_buf):
                rc_dry = patch_router.main(["--target", str(target), "--dry-run", "--json"])
            self.assertEqual(rc_dry, 0)
            dry_report = json.loads(dry_buf.getvalue())
            self.assertEqual(dry_report["status"], "patched")
            self.assertEqual(dry_report["upgraded_from"], "1.1.0")
            self.assertEqual(dry_report["original_sha256"], patch_router.EXPECTED_ORIGINAL_SHA256)
            self.assertEqual(dry_report["current_sha256"], patch_router.PREVIOUS_PATCHED_SHA256)
            self.assertEqual(dry_report["patched_sha256"], patch_router.EXPECTED_PATCHED_SHA256)
            self.assertEqual(target.read_bytes(), v110_bytes)

            # In-place upgrade writes 1.2.0 output, rebuilt original backup, and copies helpers.
            up_buf = io.StringIO()
            with contextlib.redirect_stdout(up_buf):
                rc_up = patch_router.main(
                    [
                        "--target",
                        str(target),
                        "--in-place",
                        "--backup",
                        str(backup),
                        "--copy-helpers",
                        "--json",
                    ]
                )
            self.assertEqual(rc_up, 0)
            up_report = json.loads(up_buf.getvalue())
            self.assertEqual(up_report["status"], "patched")
            self.assertEqual(up_report["upgraded_from"], "1.1.0")
            self.assertEqual(up_report["patch_version"], "1.2.0")
            self.assertEqual(up_report["patched_sha256"], patch_router.EXPECTED_PATCHED_SHA256)

            # Output is byte-identical to a fresh patch and passes node --check.
            self.assertEqual(target.read_bytes(), fresh_res["patched_bytes"])
            node_bin = shutil.which("node")
            self.assertIsNotNone(node_bin, "node binary is required for node --check")
            subprocess.run([node_bin, "--check", str(target)], check=True)
            subprocess.run([node_bin, "--check", str(tmp_path / "compact_jina.cjs")], check=True)
            subprocess.run([node_bin, "--check", str(tmp_path / "compact_reader.js")], check=True)

            # Backup equals the original 0.6.3 route.js (0600).
            self.assertEqual(backup.read_bytes(), orig_bytes)
            self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o600)

            # Idempotent second run on upgraded file returns already_patched and refreshes helpers.
            (tmp_path / "compact_jina.cjs").write_text("// modified helper\n", encoding="utf-8")
            idem_buf = io.StringIO()
            with contextlib.redirect_stdout(idem_buf):
                rc_idem = patch_router.main(
                    [
                        "--target",
                        str(target),
                        "--in-place",
                        "--backup",
                        str(backup),
                        "--copy-helpers",
                        "--json",
                    ]
                )
            self.assertEqual(rc_idem, 0)
            idem_report = json.loads(idem_buf.getvalue())
            self.assertEqual(idem_report["status"], "already_patched")
            self.assertNotIn("upgraded_from", idem_report)
            self.assertEqual(target.read_bytes(), fresh_res["patched_bytes"])
            self.assertEqual(
                (tmp_path / "compact_jina.cjs").read_bytes(),
                (PATCH_DIR / "compact_jina.cjs").read_bytes(),
            )

            # Rollback from backup restores exact original 0.6.3 route.js.
            rc_rb = patch_router.main(
                ["--target", str(target), "--rollback", "--backup", str(backup)]
            )
            self.assertEqual(rc_rb, 0)
            self.assertEqual(target.read_bytes(), orig_bytes)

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
