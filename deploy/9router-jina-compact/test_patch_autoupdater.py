#!/usr/bin/env python3
"""Unit tests for deploy/9router-jina-compact/patch_autoupdater.py."""

from __future__ import annotations

import builtins
import contextlib
import importlib.util
import io
import json
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

PATCH_DIR = Path(__file__).resolve().parent
REPO_ROOT = PATCH_DIR.parent.parent
FIXTURE_DIR = REPO_ROOT / ".notes" / "router-fixture"
FIXTURE_UPDATER = FIXTURE_DIR / "9router-autoupdate.py"
FIXTURE_ROUTE = FIXTURE_DIR / "route.js"
REAL_PATCH_ROUTER = PATCH_DIR / "patch_router.py"

sys.path.insert(0, str(PATCH_DIR))
import patch_autoupdater  # noqa: E402
import patch_router  # noqa: E402


def _load_module(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    assert spec is not None and spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _make_candidate(root: Path, route_bytes: bytes, pkg_version: str = "0.6.4") -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "package.json").write_text(json.dumps({"version": pkg_version}))
    build = root / "app" / ".next-cli-build"
    (build / "server" / "chunks").mkdir(parents=True, exist_ok=True)
    route = build / "server" / "app" / "api" / "v1" / "web" / "fetch" / "route.js"
    route.parent.mkdir(parents=True, exist_ok=True)
    route.write_bytes(route_bytes)
    return root


class PatchAutoupdaterTests(unittest.TestCase):
    @unittest.skipUnless(
        FIXTURE_UPDATER.is_file(),
        "Requires local fixture .notes/router-fixture/9router-autoupdate.py",
    )
    def test_fixture_hash_and_readonly_checks(self) -> None:
        before = FIXTURE_UPDATER.read_bytes()
        self.assertEqual(
            patch_autoupdater.sha256_bytes(before),
            patch_autoupdater.EXPECTED_ORIGINAL_SHA256,
        )

        for flag in ("--dry-run", "--check"):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = patch_autoupdater.main(["--target", str(FIXTURE_UPDATER), flag, "--json"])
            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            self.assertEqual(payload["status"], "patched")
            self.assertTrue(payload["dry_run"])
            self.assertEqual(FIXTURE_UPDATER.read_bytes(), before)

    @unittest.skipUnless(
        FIXTURE_UPDATER.is_file(),
        "Requires local fixture .notes/router-fixture/9router-autoupdate.py",
    )
    def test_refuses_modifying_readonly_fixture(self) -> None:
        before = FIXTURE_UPDATER.read_bytes()
        with tempfile.TemporaryDirectory() as tmp:
            bak = Path(tmp) / "updater.orig"
            bak.write_bytes(before)

            for argv in (
                ["--target", str(FIXTURE_UPDATER), "--in-place"],
                ["--target", str(FIXTURE_UPDATER), "--output", str(FIXTURE_UPDATER)],
                ["--target", str(FIXTURE_UPDATER), "--rollback", "--backup", str(bak)],
                ["--target", str(bak), "--in-place", "--backup", str(FIXTURE_DIR / "bak.tmp")],
            ):
                with contextlib.redirect_stderr(io.StringIO()):
                    rc = patch_autoupdater.main(argv)
                self.assertNotEqual(rc, 0)

        self.assertEqual(FIXTURE_UPDATER.read_bytes(), before)

    @unittest.skipUnless(
        FIXTURE_UPDATER.is_file(),
        "Requires local fixture .notes/router-fixture/9router-autoupdate.py",
    )
    def test_output_mode_idempotency_and_syntax_import(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            copy = tmp_path / "9router-autoupdate.orig.py"
            out = tmp_path / "out" / "9router-autoupdate.py"
            shutil.copy2(FIXTURE_UPDATER, copy)

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = patch_autoupdater.main(["--target", str(copy), "--output", str(out), "--json"])
            self.assertEqual(rc, 0)
            report = json.loads(buf.getvalue())
            self.assertEqual(report["status"], "patched")
            self.assertEqual(
                patch_autoupdater.sha256_bytes(out.read_bytes()),
                patch_autoupdater.EXPECTED_PATCHED_SHA256,
            )
            self.assertEqual(
                patch_autoupdater.sha256_bytes(copy.read_bytes()),
                patch_autoupdater.EXPECTED_ORIGINAL_SHA256,
            )

            # Idempotent re-runs on already-patched file.
            for extra in (["--dry-run"], ["--check"], ["--in-place"]):
                buf2 = io.StringIO()
                with contextlib.redirect_stdout(buf2):
                    rc2 = patch_autoupdater.main(["--target", str(out), *extra, "--json"])
                self.assertEqual(rc2, 0)
                self.assertEqual(json.loads(buf2.getvalue())["status"], "already_patched")
                self.assertEqual(
                    patch_autoupdater.sha256_bytes(out.read_bytes()),
                    patch_autoupdater.EXPECTED_PATCHED_SHA256,
                )

            # Syntax and module import check.
            compile(out.read_text(), str(out), "exec")
            mod = _load_module(out, "patched_autoupdate_syntax_test")
            self.assertTrue(callable(mod.patches))
            self.assertTrue(callable(mod.deploy))

    @unittest.skipUnless(
        FIXTURE_UPDATER.is_file(),
        "Requires local fixture .notes/router-fixture/9router-autoupdate.py",
    )
    def test_in_place_exclusive_backup_and_rollback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            target = tmp_path / "9router-autoupdate.py"
            backup = tmp_path / "9router-autoupdate.py.orig"
            shutil.copy2(FIXTURE_UPDATER, target)
            target.chmod(0o750)

            rc = patch_autoupdater.main(
                ["--target", str(target), "--in-place", "--backup", str(backup), "--json"]
            )
            self.assertEqual(rc, 0)
            self.assertEqual(
                patch_autoupdater.sha256_bytes(target.read_bytes()),
                patch_autoupdater.EXPECTED_PATCHED_SHA256,
            )
            self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o750)
            self.assertEqual(
                patch_autoupdater.sha256_bytes(backup.read_bytes()),
                patch_autoupdater.EXPECTED_ORIGINAL_SHA256,
            )
            self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o600)

            # Idempotent --in-place when already patched does not fail on existing backup.
            buf_idem = io.StringIO()
            with contextlib.redirect_stdout(buf_idem):
                rc_idem = patch_autoupdater.main(
                    ["--target", str(target), "--in-place", "--backup", str(backup), "--json"]
                )
            self.assertEqual(rc_idem, 0)
            self.assertEqual(json.loads(buf_idem.getvalue())["status"], "already_patched")

            # Rollback dry-run does not modify target.
            rc_rb_dry = patch_autoupdater.main(
                ["--target", str(target), "--rollback", "--backup", str(backup), "--dry-run"]
            )
            self.assertEqual(rc_rb_dry, 0)
            self.assertEqual(
                patch_autoupdater.sha256_bytes(target.read_bytes()),
                patch_autoupdater.EXPECTED_PATCHED_SHA256,
            )

            # Real rollback restores exact original bytes and keeps mode.
            rc_rb = patch_autoupdater.main(
                ["--target", str(target), "--rollback", "--backup", str(backup), "--json"]
            )
            self.assertEqual(rc_rb, 0)
            self.assertEqual(
                patch_autoupdater.sha256_bytes(target.read_bytes()),
                patch_autoupdater.EXPECTED_ORIGINAL_SHA256,
            )
            self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o750)

            # Refuses overwriting existing backup when patching again.
            with contextlib.redirect_stderr(io.StringIO()):
                rc_dup = patch_autoupdater.main(
                    ["--target", str(target), "--in-place", "--backup", str(backup), "--json"]
                )
            self.assertNotEqual(rc_dup, 0)
            self.assertEqual(
                patch_autoupdater.sha256_bytes(target.read_bytes()),
                patch_autoupdater.EXPECTED_ORIGINAL_SHA256,
            )

            # Refuses rollback from tampered backup.
            bad_bak = tmp_path / "bad.bak"
            bad_bak.write_bytes(backup.read_bytes() + b"\n# tampered\n")
            with contextlib.redirect_stderr(io.StringIO()):
                rc_bad_rb = patch_autoupdater.main(
                    ["--target", str(target), "--rollback", "--backup", str(bad_bak)]
                )
            self.assertNotEqual(rc_bad_rb, 0)

    @unittest.skipUnless(
        FIXTURE_UPDATER.is_file(),
        "Requires local fixture .notes/router-fixture/9router-autoupdate.py",
    )
    def test_refuses_unknown_hash_corrupt_anchors_and_invalid_cli(self) -> None:
        orig_bytes = FIXTURE_UPDATER.read_bytes()

        with self.assertRaises(patch_autoupdater.PatchError):
            patch_autoupdater.compute_patched_content(orig_bytes + b"\n# extra\n")

        bad_anchor = orig_bytes.replace(b"def patches(package):", b"def patches_v2(package):")
        with self.assertRaises(patch_autoupdater.PatchError):
            patch_autoupdater.compute_patched_content(bad_anchor)

        patched_bytes = patch_autoupdater.compute_patched_content(orig_bytes)["patched_bytes"]
        with self.assertRaises(patch_autoupdater.PatchError):
            patch_autoupdater.compute_patched_content(patched_bytes + b" ")

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "updater.py"
            target.write_bytes(orig_bytes)
            for bad_argv in (
                ["--target", str(target)],
                ["--target", str(target), "--output", str(Path(tmp) / "o.py"), "--in-place"],
                ["--target", str(target), "--output", str(Path(tmp) / "o.py"), "--backup", str(Path(tmp) / "b")],
                ["--target", str(target), "--rollback"],
                ["--target", str(target), "--rollback", "--in-place", "--backup", str(Path(tmp) / "b")],
            ):
                with contextlib.redirect_stderr(io.StringIO()):
                    self.assertNotEqual(patch_autoupdater.main(bad_argv), 0)

    @unittest.skipUnless(
        FIXTURE_UPDATER.is_file() and FIXTURE_ROUTE.is_file(),
        "Requires local fixtures .notes/router-fixture/{9router-autoupdate.py,route.js}",
    )
    def test_patched_updater_patches_hook_and_node_check(self) -> None:
        node_bin = shutil.which("node")
        self.assertIsNotNone(node_bin, "node binary is required for node --check test")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            updater_path = tmp_path / "9router-autoupdate.py"
            shutil.copy2(FIXTURE_UPDATER, updater_path)
            self.assertEqual(
                patch_autoupdater.main(["--target", str(updater_path), "--in-place"]),
                0,
            )

            u = _load_module(updater_path, "patched_autoupdate_hook_test")
            candidate = _make_candidate(tmp_path / "candidate", FIXTURE_ROUTE.read_bytes())
            route = candidate / "app" / ".next-cli-build" / "server" / "app" / "api" / "v1" / "web" / "fetch" / "route.js"
            recorded = []
            backup_paths_seen = []

            def fake_run(args, timeout=600):
                argv = list(map(str, args))
                recorded.append(argv)
                if argv[0] == "bash" and argv[1].endswith("relay-stb-fallback.sh"):
                    return ""
                if argv[0] == "/usr/bin/node" and argv[1].endswith("test-stb-fallback.cjs"):
                    return "PASS fixture"
                if argv[0] == "/usr/bin/python3" and argv[1] == "/opt/9router-local-fixes/jina-compact/patch_router.py":
                    bak_idx = argv.index("--backup") + 1
                    bak_path = Path(argv[bak_idx])
                    backup_paths_seen.append(bak_path)
                    # Backup must live in TemporaryDirectory outside candidate package.
                    self.assertFalse(bak_path.resolve().is_relative_to(candidate.resolve()))
                    proc = subprocess.run(
                        [sys.executable, str(REAL_PATCH_ROUTER), *argv[2:]],
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    if proc.returncode != 0:
                        raise RuntimeError("command failed: python3 exit=" + str(proc.returncode))
                    return proc.stdout
                if argv[0] == "/usr/bin/node" and argv[1] == "--check":
                    proc = subprocess.run(
                        [node_bin, "--check", argv[2]],
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    if proc.returncode != 0:
                        raise RuntimeError("command failed: node exit=" + str(proc.returncode))
                    return ""
                raise AssertionError(f"Unexpected run() call: {argv}")

            with patch.object(u, "run", side_effect=fake_run), contextlib.redirect_stdout(io.StringIO()):
                u.patches(candidate)

            # Verify call sequence: relay -> stb test -> compact patch_router -> 3x node --check.
            self.assertEqual(len(recorded), 6)
            self.assertEqual(Path(recorded[0][1]).name, "relay-stb-fallback.sh")
            self.assertEqual(Path(recorded[0][2]), candidate / "app/.next-cli-build/server/chunks")
            self.assertEqual(Path(recorded[1][1]).name, "test-stb-fallback.cjs")
            self.assertEqual(Path(recorded[1][2]), candidate / "app/.next-cli-build")

            self.assertEqual(
                recorded[2][:4],
                ["/usr/bin/python3", "/opt/9router-local-fixes/jina-compact/patch_router.py", "--target", str(route)],
            )
            self.assertIn("--in-place", recorded[2])
            self.assertIn("--copy-helpers", recorded[2])
            self.assertIn("--json", recorded[2])

            self.assertEqual(recorded[3], ["/usr/bin/node", "--check", str(route)])
            self.assertEqual(recorded[4], ["/usr/bin/node", "--check", str(route.parent / "compact_reader.js")])
            self.assertEqual(recorded[5], ["/usr/bin/node", "--check", str(route.parent / "compact_jina.cjs")])

            # Temporary backup directory cleaned up after patches().
            self.assertEqual(len(backup_paths_seen), 1)
            self.assertFalse(backup_paths_seen[0].parent.exists())

            # Staged candidate route.js is patched and helpers are copied adjacent.
            self.assertEqual(
                patch_router.sha256_bytes(route.read_bytes()),
                patch_router.EXPECTED_PATCHED_SHA256,
            )
            self.assertTrue((route.parent / "compact_reader.js").is_file())
            self.assertTrue((route.parent / "compact_jina.cjs").is_file())

    @unittest.skipUnless(
        FIXTURE_UPDATER.is_file() and FIXTURE_ROUTE.is_file(),
        "Requires local fixtures .notes/router-fixture/{9router-autoupdate.py,route.js}",
    )
    def test_staged_main_aborts_before_deploy_on_unsupported_or_missing_bundle(self) -> None:
        node_bin = shutil.which("node")
        self.assertIsNotNone(node_bin)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            updater_path = tmp_path / "9router-autoupdate.py"
            shutil.copy2(FIXTURE_UPDATER, updater_path)
            self.assertEqual(
                patch_autoupdater.main(["--target", str(updater_path), "--in-place"]),
                0,
            )
            u = _load_module(updater_path, "patched_autoupdate_main_test")

            live = tmp_path / "live"
            live.mkdir()
            (live / "package.json").write_text('{"version":"0.6.3"}')
            state = tmp_path / "state"
            fake_db = tmp_path / "data.sqlite"
            with sqlite3.connect(fake_db) as conn:
                conn.execute("CREATE TABLE meta (k TEXT)")
            lock_file = tmp_path / "9router-update.lock"
            real_open = builtins.open

            def fake_open(file, *args, **kwargs):
                if str(file) == "/run/lock/9router-update.lock":
                    return real_open(lock_file, *args, **kwargs)
                return real_open(file, *args, **kwargs)

            def run_main_with_candidate(route_bytes: bytes, missing_bundle: bool = False, corrupt_helper_after: bool = False):
                deploy_snapshots = []

                def fake_run(args, timeout=600):
                    argv = list(map(str, args))
                    if argv[0] == "/usr/bin/npm" and argv[1] == "install":
                        prefix = Path(argv[argv.index("--prefix") + 1])
                        _make_candidate(prefix / "node_modules" / "9router", route_bytes, pkg_version="0.6.4")
                        return ""
                    if argv[0] == "bash" and argv[1].endswith("relay-stb-fallback.sh"):
                        return ""
                    if argv[0] == "/usr/bin/node" and argv[1].endswith("test-stb-fallback.cjs"):
                        return "PASS fixture"
                    if argv[0] == "/usr/bin/python3" and argv[1] == "/opt/9router-local-fixes/jina-compact/patch_router.py":
                        script = str(tmp_path / "missing" / "patch_router.py") if missing_bundle else str(REAL_PATCH_ROUTER)
                        proc = subprocess.run([sys.executable, script, *argv[2:]], capture_output=True, text=True, check=False)
                        if proc.returncode != 0:
                            raise RuntimeError("command failed: python3 exit=" + str(proc.returncode))
                        if corrupt_helper_after:
                            target_route = Path(argv[argv.index("--target") + 1])
                            (target_route.parent / "compact_jina.cjs").write_text("function broken( {\n")
                        return proc.stdout
                    if argv[0] == "/usr/bin/node" and argv[1] == "--check":
                        proc = subprocess.run([node_bin, "--check", argv[2]], capture_output=True, text=True, check=False)
                        if proc.returncode != 0:
                            raise RuntimeError("command failed: node exit=" + str(proc.returncode))
                        return ""
                    if argv[:2] == ["/usr/bin/pm2", "save"]:
                        return ""
                    raise AssertionError(f"Unexpected run() call: {argv}")

                def fake_deploy(candidate_pkg, *_args):
                    route_file = candidate_pkg / "app" / ".next-cli-build" / "server" / "app" / "api" / "v1" / "web" / "fetch" / "route.js"
                    deploy_snapshots.append(
                        {
                            "route_sha256": patch_router.sha256_bytes(route_file.read_bytes()),
                            "has_reader": (route_file.parent / "compact_reader.js").is_file(),
                            "has_jina": (route_file.parent / "compact_jina.cjs").is_file(),
                        }
                    )

                with (
                    patch.object(u, "LIVE", live),
                    patch.object(u, "STATE", state),
                    patch.object(u, "DB", fake_db),
                    patch.object(u, "latest", return_value="0.6.4"),
                    patch.object(u, "configuration", return_value="cfg-sha-1"),
                    patch.object(u, "health", return_value=None),
                    patch.object(u, "run", side_effect=fake_run),
                    patch.object(u, "deploy", side_effect=fake_deploy),
                    patch.object(builtins, "open", side_effect=fake_open),
                    patch("sys.argv", ["9router-autoupdate.py"]),
                    contextlib.redirect_stdout(io.StringIO()),
                ):
                    u.main()
                return deploy_snapshots

            # 1. Unsupported newer 9Router route.js hash aborts before deploy.
            with self.assertRaises(RuntimeError):
                run_main_with_candidate(FIXTURE_ROUTE.read_bytes() + b"\n/* 0.6.4 */\n")
            self.assertEqual(u.version(live), "0.6.3")
            self.assertFalse((state / "transaction.json").exists())

            # 2. Missing compact bundle aborts before deploy.
            with self.assertRaises(RuntimeError):
                run_main_with_candidate(FIXTURE_ROUTE.read_bytes(), missing_bundle=True)
            self.assertEqual(u.version(live), "0.6.3")
            self.assertFalse((state / "transaction.json").exists())

            # 3. Failed node --check aborts before deploy.
            with self.assertRaises(RuntimeError):
                run_main_with_candidate(FIXTURE_ROUTE.read_bytes(), corrupt_helper_after=True)
            self.assertEqual(u.version(live), "0.6.3")
            self.assertFalse((state / "transaction.json").exists())

            # 4. Compatible candidate proceeds to deploy with patched route + helpers.
            deployed = run_main_with_candidate(FIXTURE_ROUTE.read_bytes())
            self.assertEqual(
                deployed,
                [
                    {
                        "route_sha256": patch_router.EXPECTED_PATCHED_SHA256,
                        "has_reader": True,
                        "has_jina": True,
                    }
                ],
            )
            self.assertFalse((state / "transaction.json").exists())

    @unittest.skipUnless(
        FIXTURE_UPDATER.is_file(),
        "Requires local fixture .notes/router-fixture/9router-autoupdate.py",
    )
    def test_existing_updater_invariants_preserved(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            updater_path = tmp_path / "9router-autoupdate.py"
            shutil.copy2(FIXTURE_UPDATER, updater_path)
            self.assertEqual(
                patch_autoupdater.main(["--target", str(updater_path), "--in-place"]),
                0,
            )
            u = _load_module(updater_path, "patched_autoupdate_invariants_test")

            candidate = tmp_path / "candidate"
            live = tmp_path / "live"
            backup = tmp_path / "backup"
            for p in (candidate, live, backup):
                p.mkdir()
            (candidate / "package.json").write_text('{"version":"2.0.0"}')
            (live / "package.json").write_text('{"version":"1.0.0"}')

            calls = []

            def restart():
                calls.append(u.version(live))

            def bad_health():
                if u.version(live) == "2.0.0":
                    raise RuntimeError("synthetic health failure")

            with self.assertRaises(RuntimeError):
                u.deploy(candidate, live, backup, restart, bad_health, lambda: None)
            self.assertEqual(u.version(live), "1.0.0")
            self.assertEqual(calls, ["2.0.0", "1.0.0"])
            self.assertEqual(u.version(backup / "failed-package"), "2.0.0")

            # --check path remains comparison-only without configuration or staging.
            out = io.StringIO()
            with (
                patch.object(u, "version", return_value="1.0.0"),
                patch.object(u, "latest", return_value="2.0.0"),
                patch("sys.argv", ["updater", "--check"]),
                patch.object(u, "configuration", side_effect=AssertionError("read-only check")),
                contextlib.redirect_stdout(out),
            ):
                u.main()
            self.assertTrue(json.loads(out.getvalue())["update_available"])

    def test_synthetic_guards_run_without_fixture(self) -> None:
        with self.assertRaises(patch_autoupdater.PatchError):
            patch_autoupdater.compute_patched_content(b"# synthetic unknown updater")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            fake_fixture = tmp_path / "router-fixture" / "9router-autoupdate.py"
            fake_fixture.parent.mkdir()
            fake_fixture.write_text("# synthetic", encoding="utf-8")
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertNotEqual(
                    patch_autoupdater.main(["--target", str(fake_fixture), "--in-place"]),
                    0,
                )
                self.assertNotEqual(
                    patch_autoupdater.main(["--target", str(tmp_path / "missing.py"), "--check"]),
                    0,
                )


if __name__ == "__main__":
    unittest.main()
