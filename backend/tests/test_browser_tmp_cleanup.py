import logging
import os
import shutil
import signal
import sys
import types
from unittest.mock import MagicMock

import app.services.browser_tmp_cleanup as cleanup
import app.services.ig_viewer_scraper as ig_viewer_scraper
import app.services.news_scraper as news_scraper


def _make_proc_entry(proc_dir, pid, comm, ppid, cmdline=b""):
    pdir = proc_dir / str(pid)
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / "stat").write_text(f"{pid} ({comm}) S {ppid} 0 0\n")
    raw = cmdline.encode("utf-8") if isinstance(cmdline, str) else cmdline
    (pdir / "cmdline").write_bytes(raw)


def _make_dir_with_file(path, size_bytes=1024, mtime=None):
    path.mkdir(parents=True, exist_ok=True)
    data_file = path / "Cache"
    data_file.write_bytes(b"x" * size_bytes)
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def test_sweep_removes_only_stale_unused_prefixed_dirs(tmp_path, caplog):
    tmp_dir = tmp_path / "tmp"
    tmp_dir.mkdir()
    proc_dir = tmp_path / "proc"
    proc_dir.mkdir()

    now = 1_700_000_000.0
    stale_mtime = now - cleanup.STALE_AFTER_S - 60
    fresh_mtime = now - 60

    stale_pw = _make_dir_with_file(
        tmp_dir / "playwright_chromiumdev_profile-stale1",
        size_bytes=512 * 1024,
        mtime=stale_mtime,
    )
    stale_chrome = _make_dir_with_file(
        tmp_dir / "com.google.Chrome.stale2",
        size_bytes=512 * 1024,
        mtime=stale_mtime,
    )
    fresh_pw = _make_dir_with_file(
        tmp_dir / "playwright_chromiumdev_profile-fresh",
        mtime=fresh_mtime,
    )
    in_use_pw = _make_dir_with_file(
        tmp_dir / "playwright_chromiumdev_profile-active",
        mtime=stale_mtime,
    )
    other_dir = _make_dir_with_file(tmp_dir / "unrelated_dir", mtime=stale_mtime)
    prefixed_file = tmp_dir / "playwright_chromiumdev_profile-file"
    prefixed_file.write_text("keep me")
    os.utime(prefixed_file, (stale_mtime, stale_mtime))

    _make_proc_entry(
        proc_dir,
        500,
        "chrome",
        1,
        f"/opt/google/chrome/chrome\0--user-data-dir={in_use_pw}\0--headless".encode("utf-8"),
    )
    # Unreadable pid directory (missing cmdline) and empty cmdline are ignored safely.
    (proc_dir / "999").mkdir()
    _make_proc_entry(proc_dir, 998, "kthreadd", 0, b"")

    with caplog.at_level(logging.INFO, logger=cleanup.__name__):
        removed = cleanup.sweep_stale_profiles(
            tmp_dir=str(tmp_dir),
            max_age_s=cleanup.STALE_AFTER_S,
            proc_dir=str(proc_dir),
            now=now,
        )

    assert removed == 2
    assert not stale_pw.exists()
    assert not stale_chrome.exists()
    assert fresh_pw.exists()
    assert in_use_pw.exists()
    assert other_dir.exists()
    assert prefixed_file.exists()

    info_records = [r for r in caplog.records if r.levelno == logging.INFO]
    assert len(info_records) == 1
    assert "2" in info_records[0].getMessage()
    assert "1.0 MB" in info_records[0].getMessage()


def test_profiles_in_use_handles_missing_proc_and_separate_flag(tmp_path):
    assert cleanup.profiles_in_use(str(tmp_path / "missing_proc")) == set()

    proc_dir = tmp_path / "proc"
    profile_dir = tmp_path / "com.google.Chrome.abc"
    profile_dir.mkdir()
    _make_proc_entry(
        proc_dir,
        42,
        "chrome",
        1,
        b"/usr/bin/chrome\0--user-data-dir\0" + str(profile_dir).encode("utf-8") + b"\0--headless",
    )

    assert cleanup.profiles_in_use(str(proc_dir)) == {os.path.realpath(profile_dir)}


def test_symlink_with_prefix_is_not_followed_or_removed(tmp_path):
    tmp_dir = tmp_path / "tmp"
    tmp_dir.mkdir()
    outside_target = tmp_path / "outside_real_dir"
    _make_dir_with_file(outside_target, size_bytes=128)

    symlink_profile = tmp_dir / "playwright_chromiumdev_profile-symlink"
    symlink_profile.symlink_to(outside_target, target_is_directory=True)

    now = 1_700_000_000.0
    proc_dir = tmp_path / "proc"
    proc_dir.mkdir()

    removed_sweep = cleanup.sweep_stale_profiles(
        tmp_dir=str(tmp_dir),
        max_age_s=-1,
        proc_dir=str(proc_dir),
        now=now,
    )
    assert removed_sweep == 0
    assert symlink_profile.is_symlink()
    assert (outside_target / "Cache").exists()

    removed_direct = cleanup.remove_profiles(
        [str(symlink_profile), f"{symlink_profile}/"],
        tmp_dir=str(tmp_dir),
    )
    assert removed_direct == 0
    assert symlink_profile.is_symlink()
    assert (outside_target / "Cache").exists()


def test_remove_profiles_never_removes_outside_tmp_dir(tmp_path, monkeypatch):
    fake_tmp = tmp_path / "system_tmp"
    fake_tmp.mkdir()
    monkeypatch.setattr(cleanup.tempfile, "gettempdir", lambda: str(fake_tmp))

    outside_dir = tmp_path / "outside" / "playwright_chromiumdev_profile-outside"
    _make_dir_with_file(outside_dir)
    wrong_prefix_inside = _make_dir_with_file(fake_tmp / "keep_me")
    valid_inside = _make_dir_with_file(fake_tmp / "com.google.Chrome.valid")

    removed = cleanup.remove_profiles([
        str(outside_dir),
        str(wrong_prefix_inside),
        str(valid_inside),
        str(valid_inside),  # duplicate path should not double count
    ])

    assert removed == 1
    assert outside_dir.exists()
    assert wrong_prefix_inside.exists()
    assert not valid_inside.exists()


def test_sweep_never_raises_when_tmp_dir_missing(tmp_path, caplog):
    missing_dir = tmp_path / "does_not_exist"
    with caplog.at_level(logging.WARNING, logger=cleanup.__name__):
        removed = cleanup.sweep_stale_profiles(tmp_dir=str(missing_dir))
    assert removed == 0
    assert any(r.levelno == logging.WARNING for r in caplog.records)


def test_kill_browser_processes_removes_killed_browser_profiles(tmp_path, monkeypatch):
    fake_tmp = tmp_path / "tmp"
    fake_tmp.mkdir()
    monkeypatch.setattr(cleanup.tempfile, "gettempdir", lambda: str(fake_tmp))

    profile_1 = _make_dir_with_file(fake_tmp / "playwright_chromiumdev_profile-k1")
    profile_2 = _make_dir_with_file(fake_tmp / "com.google.Chrome.k2")
    unrelated = _make_dir_with_file(fake_tmp / "playwright_chromiumdev_profile-other")

    proc_dir = tmp_path / "proc"
    _make_proc_entry(proc_dir, 100, "python", 1, b"/usr/bin/python\0worker")
    _make_proc_entry(
        proc_dir,
        101,
        "node",
        100,
        b"/usr/local/bin/node\0driver.js",
    )
    _make_proc_entry(
        proc_dir,
        102,
        "chrome",
        101,
        f"/opt/google/chrome/chrome\0--user-data-dir={profile_1}\0--headless".encode("utf-8"),
    )
    _make_proc_entry(
        proc_dir,
        103,
        "chrome",
        102,
        f"/opt/google/chrome/chrome\0--type=renderer\0--user-data-dir={profile_2}".encode("utf-8"),
    )
    # Non-descendant browser process must stay untouched.
    _make_proc_entry(
        proc_dir,
        200,
        "chrome",
        1,
        f"/opt/google/chrome/chrome\0--user-data-dir={unrelated}".encode("utf-8"),
    )

    monkeypatch.setattr(ig_viewer_scraper.os, "getpid", lambda: 100)
    killed_signals = []

    def fake_kill(pid, sig):
        killed_signals.append((pid, sig))
        shutil.rmtree(proc_dir / str(pid), ignore_errors=True)

    monkeypatch.setattr(ig_viewer_scraper.os, "kill", fake_kill)

    killed_count = ig_viewer_scraper._kill_browser_processes(str(proc_dir))

    assert killed_count == 2
    assert killed_signals == [(102, signal.SIGKILL), (103, signal.SIGKILL)]
    assert not profile_1.exists()
    assert not profile_2.exists()
    assert unrelated.exists()


def test_launch_browser_and_news_scraper_sweep_stale_profiles(monkeypatch):
    calls = []
    monkeypatch.setattr(ig_viewer_scraper, "sweep_stale_profiles", lambda: calls.append("ig") or 0)

    fake_pw = MagicMock()
    fake_pw.chromium.launch.side_effect = RuntimeError("stop after launch")
    fake_sync_pw = MagicMock()
    fake_sync_pw.return_value.start.return_value = fake_pw
    fake_patchright_sync = types.SimpleNamespace(sync_playwright=fake_sync_pw)
    monkeypatch.setitem(sys.modules, "patchright", types.SimpleNamespace(sync_api=fake_patchright_sync))
    monkeypatch.setitem(sys.modules, "patchright.sync_api", fake_patchright_sync)
    monkeypatch.setattr(ig_viewer_scraper, "_detect_chrome_channel", lambda: "chromium")

    try:
        ig_viewer_scraper._launch_browser()
    except RuntimeError:
        pass
    assert calls == ["ig"]

    news_calls = []
    monkeypatch.setattr(news_scraper, "sweep_stale_profiles", lambda: news_calls.append("news") or 0)
    monkeypatch.setattr(news_scraper, "pick_proxy", lambda: None)

    fake_browser = MagicMock()
    fake_page = MagicMock()
    fake_page.content.return_value = "<html>ok</html>"
    fake_browser.new_page.return_value = fake_page
    fake_ctx = MagicMock()
    fake_ctx.__enter__.return_value.chromium.launch.return_value = fake_browser
    fake_playwright_sync = types.SimpleNamespace(sync_playwright=lambda: fake_ctx)
    monkeypatch.setitem(sys.modules, "playwright", types.SimpleNamespace(sync_api=fake_playwright_sync))
    monkeypatch.setitem(sys.modules, "playwright.sync_api", fake_playwright_sync)

    html = news_scraper._fetch_html_playwright("https://example.com")
    assert html == "<html>ok</html>"
    assert news_calls == ["news"]
