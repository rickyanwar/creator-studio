"""Unit tests for YouTube yt-dlp fallback proxy retry on bot blocks."""

from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace

import pytest
import yt_dlp

from app.config import get_settings
from app.services import yt_downloader
from app.services.yt_downloader import YouTubeBlockedError, YouTubeUnavailableError


def _fake_db(row):
    commits = []

    class _Query:
        def filter_by(self, **_kw):
            return self

        def first(self):
            return row

    class _DB:
        def query(self, _model):
            return _Query()

        def commit(self):
            commits.append(True)

    return _DB(), commits


@pytest.fixture
def settings_row():
    return SimpleNamespace(
        youtube_proxy=None,
        youtube_cookies_encrypted=None,
        youtube_blocked_until=None,
        youtube_last_error=None,
    )


def test_config_reads_youtube_fallback_proxy_env(monkeypatch):
    get_settings.cache_clear()
    try:
        monkeypatch.setenv("YOUTUBE_FALLBACK_PROXY", "socks5://user:secret@proxy.example:1080")
        assert get_settings().youtube_fallback_proxy == "socks5://user:secret@proxy.example:1080"
    finally:
        get_settings.cache_clear()


def test_with_proxy_fallback_block_then_retry_succeeds(monkeypatch, settings_row, caplog):
    db, commits = _fake_db(settings_row)
    proxy_url = "socks5://alice:s3cr3t@res.example:1080"
    monkeypatch.setattr("app.config.get_settings", lambda: SimpleNamespace(youtube_fallback_proxy=proxy_url))
    mark_calls = []
    monkeypatch.setattr(yt_downloader, "_mark_blocked", lambda *a: mark_calls.append(a))

    seen_opts = []

    def run(ydl_opts: dict) -> str:
        seen_opts.append(dict(ydl_opts))
        if len(seen_opts) == 1:
            raise yt_dlp.utils.DownloadError("ERROR: Sign in to confirm you're not a bot")
        return "ok"

    original_opts = {"quiet": True}
    with caplog.at_level(logging.WARNING, logger=yt_downloader.logger.name):
        result = yt_downloader._with_proxy_fallback(db, original_opts, run)

    assert result == "ok"
    assert len(seen_opts) == 2
    assert "proxy" not in seen_opts[0]
    assert seen_opts[1]["proxy"] == proxy_url
    assert original_opts == {"quiet": True}
    assert mark_calls == []
    assert commits == []
    assert any("YouTube blocked the direct request; retrying via fallback proxy" in r.message for r in caplog.records)
    assert all(proxy_url not in r.getMessage() and "s3cr3t" not in r.getMessage() for r in caplog.records)


def test_with_proxy_fallback_block_retry_also_blocks(monkeypatch, settings_row):
    db, commits = _fake_db(settings_row)
    proxy_url = "socks5://alice:s3cr3t@res.example:1080"
    monkeypatch.setattr("app.config.get_settings", lambda: SimpleNamespace(youtube_fallback_proxy=proxy_url))

    mark_calls = []
    orig_mark = yt_downloader._mark_blocked

    def spy_mark(arg_db, msg):
        mark_calls.append(msg)
        orig_mark(arg_db, msg)

    monkeypatch.setattr(yt_downloader, "_mark_blocked", spy_mark)

    seen_opts = []

    def run(ydl_opts: dict) -> None:
        seen_opts.append(dict(ydl_opts))
        raise yt_dlp.utils.DownloadError("ERROR: HTTP Error 429: Too Many Requests")

    with pytest.raises(YouTubeBlockedError):
        yt_downloader._with_proxy_fallback(db, {"quiet": True}, run)

    assert len(seen_opts) == 2
    assert seen_opts[1]["proxy"] == proxy_url
    assert len(mark_calls) == 1
    assert len(commits) == 1
    assert settings_row.youtube_blocked_until is not None


def test_with_proxy_fallback_non_block_error_does_not_retry(monkeypatch, settings_row):
    db, _ = _fake_db(settings_row)
    monkeypatch.setattr(
        "app.config.get_settings",
        lambda: SimpleNamespace(youtube_fallback_proxy="socks5://res.example:1080"),
    )
    mark_calls = []
    monkeypatch.setattr(yt_downloader, "_mark_blocked", lambda *a: mark_calls.append(a))

    attempts = 0

    def run_unavailable(_ydl_opts: dict) -> None:
        nonlocal attempts
        attempts += 1
        raise yt_dlp.utils.DownloadError("ERROR: Private video")

    with pytest.raises(YouTubeUnavailableError):
        yt_downloader._with_proxy_fallback(db, {"quiet": True}, run_unavailable)
    assert attempts == 1
    assert mark_calls == []

    attempts = 0

    def run_other(_ydl_opts: dict) -> None:
        nonlocal attempts
        attempts += 1
        raise yt_dlp.utils.DownloadError("ERROR: Network timeout")

    with pytest.raises(yt_dlp.utils.DownloadError, match="Network timeout"):
        yt_downloader._with_proxy_fallback(db, {"quiet": True}, run_other)
    assert attempts == 1
    assert mark_calls == []


def test_with_proxy_fallback_not_configured_keeps_old_behavior(monkeypatch, settings_row):
    db, commits = _fake_db(settings_row)
    monkeypatch.setattr("app.config.get_settings", lambda: SimpleNamespace(youtube_fallback_proxy=""))

    attempts = 0

    def run(_ydl_opts: dict) -> None:
        nonlocal attempts
        attempts += 1
        raise yt_dlp.utils.DownloadError("Sign in to confirm you're not a bot")

    with pytest.raises(YouTubeBlockedError):
        yt_downloader._with_proxy_fallback(db, {"quiet": True}, run)

    assert attempts == 1
    assert len(commits) == 1
    assert settings_row.youtube_blocked_until is not None


def test_with_proxy_fallback_skips_when_settings_proxy_already_set(monkeypatch, settings_row):
    settings_row.youtube_proxy = "socks5://primary.example:1080"
    db, commits = _fake_db(settings_row)
    monkeypatch.setattr(
        "app.config.get_settings",
        lambda: SimpleNamespace(youtube_fallback_proxy="socks5://fallback.example:1080"),
    )

    seen_opts = []

    def run(ydl_opts: dict) -> None:
        seen_opts.append(dict(ydl_opts))
        raise yt_dlp.utils.DownloadError("Sign in to confirm you're not a bot")

    opts = yt_downloader._base_opts(db, Path("/tmp"))
    with pytest.raises(YouTubeBlockedError):
        yt_downloader._with_proxy_fallback(db, opts, run)

    assert len(seen_opts) == 1
    assert seen_opts[0]["proxy"] == "socks5://primary.example:1080"
    assert len(commits) == 1
    assert settings_row.youtube_blocked_until is not None


def test_fetch_video_and_run_download_retry_via_fallback_proxy(monkeypatch, settings_row, tmp_path):
    db, commits = _fake_db(settings_row)
    fallback_proxy = "socks5://user:pass@res.example:1080"
    monkeypatch.setattr("app.config.get_settings", lambda: SimpleNamespace(youtube_fallback_proxy=fallback_proxy))

    ydl_calls = []

    class FakeYoutubeDL:
        def __init__(self, params):
            self.params = dict(params)
            ydl_calls.append(self.params)

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def extract_info(self, _url, download=False):
            assert download is False
            if "proxy" not in self.params:
                raise yt_dlp.utils.DownloadError("Sign in to confirm you're not a bot")
            return {
                "title": "Test Video",
                "channel": "Test Channel",
                "duration": 42,
                "live_status": "not_live",
                "language": "en",
                "automatic_captions": {},
                "subtitles": {},
            }

        def download(self, _urls):
            if "proxy" not in self.params:
                raise yt_dlp.utils.DownloadError("HTTP Error 403: Forbidden")
            out = Path(self.params["outtmpl"].replace("%(ext)s", "mp4"))
            out.write_bytes(b"mp4-bytes")

    monkeypatch.setattr(yt_dlp, "YoutubeDL", FakeYoutubeDL)

    meta, subs = yt_downloader.fetch_video(db, "abc123", tmp_path / "meta")
    assert meta.title == "Test Video"
    assert subs is None
    assert len(ydl_calls) == 2
    assert "proxy" not in ydl_calls[0]
    assert ydl_calls[1]["proxy"] == fallback_proxy

    ydl_calls.clear()
    dl_dir = tmp_path / "dl"
    dl_dir.mkdir()
    media = yt_downloader._run_download(db, "abc123", dl_dir, "section", [(1.0, 5.0)])
    assert media.name == "section.mp4"
    assert len(ydl_calls) == 2
    assert "proxy" not in ydl_calls[0]
    assert ydl_calls[1]["proxy"] == fallback_proxy
    assert commits == []
    assert settings_row.youtube_blocked_until is None
