"""Tests for Flickr gallery source integration in image_downloader.py."""
from datetime import date, datetime, time as dtime, timezone, timedelta
from unittest.mock import MagicMock, patch, call

import pytest

from app.services.image_downloader import (
    FLICKR_FALLBACK_WINDOWS,
    _collect_urls_flickr,
    _dedup_key,
    flickr_fallback_window,
    flickr_taken_window,
    download_images,
    DownloadedImage,
    _WIB,
)


# ---------------------------------------------------------------------------
# 1. flickr_taken_window
# ---------------------------------------------------------------------------

def test_flickr_window_is_yesterday_and_today_wib():
    # 2026-10-31 03:00 UTC = 10:00 WIB → WIB date is 2026-10-31
    # Yesterday (WIB) starts 2026-10-30 00:00 WIB, today ends 2026-10-31 23:59:59.999999 WIB
    now_a = datetime(2026, 10, 31, 3, 0, tzinfo=timezone.utc)
    min_ts, max_ts, start_date = flickr_taken_window(now_a)

    wib = timezone(timedelta(hours=7))
    expected_start = datetime(2026, 10, 30, 0, 0, tzinfo=wib)
    expected_end = datetime(2026, 10, 31, 23, 59, 59, 999999, tzinfo=wib)

    assert min_ts == int(expected_start.timestamp())
    assert max_ts == int(expected_end.timestamp())
    assert start_date == date(2026, 10, 30)

    # 2026-10-30 18:00 UTC = 01:00 WIB on 2026-10-31 → same window
    now_b = datetime(2026, 10, 30, 18, 0, tzinfo=timezone.utc)
    min_ts2, max_ts2, start_date2 = flickr_taken_window(now_b)
    assert min_ts2 == min_ts
    assert max_ts2 == max_ts
    assert start_date2 == start_date


# ---------------------------------------------------------------------------
# 2. _collect_urls_flickr — upgrade to _b, skip non-photos, skip_urls
# ---------------------------------------------------------------------------

def test_collect_flickr_upgrades_to_large_and_skips_non_photos():
    now = datetime(2026, 10, 31, 3, 0, tzinfo=timezone.utc)
    min_ts, max_ts, start_date = flickr_taken_window(now)

    # Server 65535, photo_id 55620979849, secret 4f55d3647e
    # Server 65535, photo_id 11111111111, secret aabbccddee  ← will be in skip_urls
    # Non-photo: combo.staticflickr.com
    markdown = (
        "some text\n"
        "![photo1](https://live.staticflickr.com/65535/55620979849_4f55d3647e_m.jpg)\n"
        "![logo](https://combo.staticflickr.com/ap/build/images/getty/IStock_corporate_logo.svg)\n"
        "![photo2](https://live.staticflickr.com/65535/22222222222_ccddee1122_n.jpg)\n"
        "![skip](https://live.staticflickr.com/65535/11111111111_aabbccddee_m.jpg)\n"
    )

    # _b URL for the skipped photo
    skipped_b = "https://live.staticflickr.com/65535/11111111111_aabbccddee_b.jpg"
    skip_urls = {skipped_b}

    with patch("app.services.image_downloader._9router_fetch_markdown", return_value=markdown) as mock_fetch:
        urls, captured = _collect_urls_flickr("marc marquez", 10, skip_urls, now=now)

    assert len(urls) == 2
    assert "https://live.staticflickr.com/65535/55620979849_4f55d3647e_b.jpg" in urls
    assert "https://live.staticflickr.com/65535/22222222222_ccddee1122_b.jpg" in urls
    # skipped photo not in results
    assert skipped_b not in urls

    # captured dates mapped to window start
    from app.services.image_downloader import _dedup_key
    for u in urls:
        assert captured[_dedup_key(u)] == start_date

    # URL called contains expected params
    called_url = mock_fetch.call_args_list[0][0][0]
    assert "text=marc%20marquez" in called_url
    assert "min_taken_date=" in called_url
    assert "max_taken_date=" in called_url
    assert "page=1" in called_url


# ---------------------------------------------------------------------------
# 3. _collect_urls_flickr — stops on empty page, and on fetch error
# ---------------------------------------------------------------------------

def test_collect_flickr_stops_on_empty_page_and_on_fetch_error():
    now = datetime(2026, 10, 31, 3, 0, tzinfo=timezone.utc)

    page1_md = (
        "![p1](https://live.staticflickr.com/65535/10000000001_abcdef1234_m.jpg)\n"
    )

    def side_effect(url, **kwargs):
        if "page=1" in url:
            return page1_md
        raise RuntimeError("simulated fetch error on page 2")

    with patch("app.services.image_downloader._9router_fetch_markdown", side_effect=side_effect):
        urls, captured = _collect_urls_flickr("test keyword", 10, frozenset(), now=now)

    # Only page 1 results, no exception propagated
    assert len(urls) == 1
    assert "https://live.staticflickr.com/65535/10000000001_abcdef1234_b.jpg" in urls


# ---------------------------------------------------------------------------
# 4. download_images — Flickr first then Getty in same call
# ---------------------------------------------------------------------------

def _make_fake_image(engine: str, n: int) -> list[DownloadedImage]:
    return [
        DownloadedImage(
            source_url=f"https://example.com/{engine}/{i}",
            local_path=f"/tmp/{engine}_{i}.jpg",
            filename=f"{engine}_{i}.jpg",
            width=800,
            height=600,
            engine=engine,
        )
        for i in range(n)
    ]


def test_download_images_runs_flickr_then_getty_same_call():
    flickr_urls = [f"https://live.staticflickr.com/65535/{i}_abc123_b.jpg" for i in range(3)]
    flickr_dates = {}
    getty_urls = [f"https://media.gettyimages.com/id/{i}/photo/p.jpg" for i in range(4)]
    getty_dates = {}

    store_calls = []

    def fake_store(urls, dest_dir, max_num, min_size, skip_urls, engine, subject=None, captured_dates=None, vision_gate=True):
        results = _make_fake_image(engine, min(max_num, len(urls)))
        store_calls.append((engine, max_num))
        return results

    with patch("app.services.image_downloader._collect_urls_flickr", return_value=(flickr_urls, flickr_dates)) as mock_flickr, \
         patch("app.services.image_downloader._collect_urls_9router", return_value=(getty_urls, getty_dates)) as mock_getty, \
         patch("app.services.image_downloader._fetch_and_store", side_effect=fake_store):

        results = download_images(
            keyword="test",
            dest_dir="/tmp/test",
            max_num=6,
        )

    # First store call: flickr, max = (6+1)//2 = 3
    assert store_calls[0] == ("flickr", 3)
    # flickr returned 3 images; remaining = 6 - 3 = 3
    assert store_calls[1] == ("9router", 3)

    engines = [r.engine for r in results]
    assert "flickr" in engines
    assert "9router" in engines
    assert len(results) == 6


# ---------------------------------------------------------------------------
# 5. download_images — Getty still runs when Flickr fails
# ---------------------------------------------------------------------------

def test_download_images_getty_still_runs_when_flickr_fails():
    getty_urls = ["https://media.gettyimages.com/id/1/photo/p.jpg"]
    getty_dates = {}

    fake_getty_result = _make_fake_image("9router", 1)

    with patch("app.services.image_downloader._collect_urls_flickr", side_effect=RuntimeError("flickr boom")), \
         patch("app.services.image_downloader._collect_urls_9router", return_value=(getty_urls, getty_dates)), \
         patch("app.services.image_downloader._fetch_and_store", return_value=fake_getty_result):

        results = download_images(keyword="test", dest_dir="/tmp/test", max_num=4)

    assert len(results) == 1
    assert results[0].engine == "9router"


# ---------------------------------------------------------------------------
# 6. gallery_flickr_enabled=False → no fetch
# ---------------------------------------------------------------------------

def test_flickr_disabled_setting():
    with patch("app.services.image_downloader.get_settings") as mock_settings:
        s = MagicMock()
        s.gallery_flickr_enabled = False
        mock_settings.return_value = s

        with patch("app.services.image_downloader._9router_fetch_markdown") as mock_fetch:
            urls, captured = _collect_urls_flickr("anything", 10, frozenset())

        mock_fetch.assert_not_called()
    assert urls == []
    assert captured == {}


# ---------------------------------------------------------------------------
# 7. Flickr fallback windows
# ---------------------------------------------------------------------------

def test_flickr_fallback_window_borders():
    now = datetime(2026, 10, 31, 3, 0, tzinfo=timezone.utc)  # 2026-10-31 10:00 WIB
    normal_min, normal_max, _ = flickr_taken_window(now)

    expected_bounds = [
        (7, 2, date(2026, 10, 24), date(2026, 10, 29)),
        (30, 8, date(2026, 10, 1), date(2026, 10, 23)),
        (90, 31, date(2026, 8, 2), date(2026, 9, 30)),
    ]
    assert FLICKR_FALLBACK_WINDOWS == ((7, 2), (30, 8), (90, 31))

    prev_min = normal_min
    for days_start, days_end, exp_start, exp_end in expected_bounds:
        min_ts, max_ts, start_date = flickr_fallback_window(days_start, days_end, now)
        assert start_date == exp_start
        assert min_ts == int(datetime.combine(exp_start, dtime.min, tzinfo=_WIB).timestamp())
        assert max_ts == int(datetime.combine(exp_end, dtime.max, tzinfo=_WIB).timestamp())
        assert max_ts < prev_min
        prev_min = min_ts


def test_collect_flickr_normal_window_has_photos_no_fallback():
    now = datetime(2026, 10, 31, 3, 0, tzinfo=timezone.utc)
    normal_min, _, normal_start = flickr_taken_window(now)
    fallback_mins = {str(flickr_fallback_window(s, e, now)[0]) for s, e in FLICKR_FALLBACK_WINDOWS}

    page1_md = "![p1](https://live.staticflickr.com/65535/10000000001_abcdef1234_m.jpg)\n"

    def side_effect(url, **kwargs):
        if f"min_taken_date={normal_min}" in url and "page=1" in url:
            return page1_md
        return ""

    with patch("app.services.image_downloader._9router_fetch_markdown", side_effect=side_effect) as mock_fetch:
        urls, captured = _collect_urls_flickr("charles leclerc", 1, frozenset(), now=now)

    assert urls == ["https://live.staticflickr.com/65535/10000000001_abcdef1234_b.jpg"]
    assert captured[_dedup_key(urls[0])] == normal_start
    called_urls = [c[0][0] for c in mock_fetch.call_args_list]
    assert all(f"min_taken_date={normal_min}" in u for u in called_urls)
    assert not any(any(f"min_taken_date={m}" in u for m in fallback_mins) for u in called_urls)


def test_collect_flickr_fallback_to_7d_when_normal_empty():
    now = datetime(2026, 10, 31, 3, 0, tzinfo=timezone.utc)
    w7_min, _, w7_start = flickr_fallback_window(7, 2, now)
    w30_min, _, _ = flickr_fallback_window(30, 8, now)
    w90_min, _, _ = flickr_fallback_window(90, 31, now)

    w7_md = "![p1](https://live.staticflickr.com/65535/20000000002_1122334455_m.jpg)\n"

    def side_effect(url, **kwargs):
        if f"min_taken_date={w7_min}" in url:
            return w7_md
        return ""

    with patch("app.services.image_downloader._9router_fetch_markdown", side_effect=side_effect) as mock_fetch:
        urls, captured = _collect_urls_flickr("charles leclerc", 1, frozenset(), now=now)

    expected_b = "https://live.staticflickr.com/65535/20000000002_1122334455_b.jpg"
    assert urls == [expected_b]
    assert captured[_dedup_key(expected_b)] == w7_start
    assert mock_fetch.call_count == 2
    called_urls = [c[0][0] for c in mock_fetch.call_args_list]
    assert not any(f"min_taken_date={w30_min}" in u or f"min_taken_date={w90_min}" in u for u in called_urls)


def test_collect_flickr_skips_window_when_all_urls_in_skip_urls():
    now = datetime(2026, 10, 31, 3, 0, tzinfo=timezone.utc)
    normal_min, _, _ = flickr_taken_window(now)
    w7_min, _, _ = flickr_fallback_window(7, 2, now)
    w30_min, _, w30_start = flickr_fallback_window(30, 8, now)
    w90_min, _, _ = flickr_fallback_window(90, 31, now)

    skip_urls = {
        "https://live.staticflickr.com/65535/10000000001_aaaaaaaaaa_b.jpg",
        "https://live.staticflickr.com/65535/20000000002_bbbbbbbbbb_b.jpg",
    }

    def side_effect(url, **kwargs):
        if f"min_taken_date={normal_min}" in url:
            return "![n](https://live.staticflickr.com/65535/10000000001_aaaaaaaaaa_m.jpg)\n"
        if f"min_taken_date={w7_min}" in url:
            return "![w7](https://live.staticflickr.com/65535/20000000002_bbbbbbbbbb_m.jpg)\n"
        if f"min_taken_date={w30_min}" in url:
            return "![w30](https://live.staticflickr.com/65535/30000000003_cccccccccc_m.jpg)\n"
        return ""

    with patch("app.services.image_downloader._9router_fetch_markdown", side_effect=side_effect) as mock_fetch:
        urls, captured = _collect_urls_flickr("charles leclerc", 1, skip_urls, now=now)

    expected_b = "https://live.staticflickr.com/65535/30000000003_cccccccccc_b.jpg"
    assert urls == [expected_b]
    assert captured[_dedup_key(expected_b)] == w30_start
    called_urls = [c[0][0] for c in mock_fetch.call_args_list]
    assert not any(f"min_taken_date={w90_min}" in u for u in called_urls)


def test_collect_flickr_all_windows_empty():
    now = datetime(2026, 10, 31, 3, 0, tzinfo=timezone.utc)

    with patch("app.services.image_downloader._9router_fetch_markdown", return_value="") as mock_fetch:
        urls, captured = _collect_urls_flickr("nobody", 10, frozenset(), now=now)

    assert urls == []
    assert captured == {}
    assert 2 <= mock_fetch.call_count <= 4


def test_collect_flickr_fetch_error_in_normal_window_skips_fallbacks():
    now = datetime(2026, 10, 31, 3, 0, tzinfo=timezone.utc)

    with patch("app.services.image_downloader._9router_fetch_markdown", side_effect=RuntimeError("boom")) as mock_fetch:
        urls, captured = _collect_urls_flickr("charles leclerc", 10, frozenset(), now=now)

    assert urls == []
    assert captured == {}
    assert mock_fetch.call_count == 1


def test_collect_flickr_goes_on_after_a_single_stray_hit():
    now = datetime(2026, 10, 31, 3, 0, tzinfo=timezone.utc)
    normal_min, _, normal_start = flickr_taken_window(now)
    w7_min, _, w7_start = flickr_fallback_window(7, 2, now)

    def side_effect(url, **kwargs):
        if f"min_taken_date={normal_min}" in url and "page=1" in url:
            return "![jet](https://live.staticflickr.com/65535/10000000001_aaaaaaaaaa_m.jpg)\n"
        if f"min_taken_date={w7_min}" in url:
            return "".join(f"![p](https://live.staticflickr.com/65535/2000000000{i}_bbbbbbbbbb_m.jpg)\n" for i in range(5))
        return ""

    with patch("app.services.image_downloader._9router_fetch_markdown", side_effect=side_effect) as mock_fetch:
        urls, captured = _collect_urls_flickr("marc marquez", 10, frozenset(), now=now)

    assert len(urls) == 6
    assert captured[_dedup_key(urls[0])] == normal_start
    assert {captured[_dedup_key(u)] for u in urls[1:]} == {w7_start}
    assert sum(f"min_taken_date={w7_min}" in c[0][0] for c in mock_fetch.call_args_list) == 1


def test_collect_flickr_without_fallback_keeps_to_yesterday_and_today():
    now = datetime(2026, 10, 31, 3, 0, tzinfo=timezone.utc)
    with patch("app.services.image_downloader._9router_fetch_markdown", return_value="") as mock_fetch:
        assert _collect_urls_flickr("lewis hamilton", 10, frozenset(), now=now, allow_fallback=False) == ([], {})
    assert mock_fetch.call_count == 1
