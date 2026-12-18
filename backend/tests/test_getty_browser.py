"""Tests for the Getty host browser fetch client and transport-scoped block lifecycle."""
import io
import json
import logging
from datetime import date
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import pytest
from PIL import Image

from app.config import Settings
from app.services.gallery_link_import import LinkError, resolve_link
from app.services.image_downloader import (
    GETTY_BLOCK_KEY,
    GETTY_BLOCK_PAUSE_SECONDS,
    GETTY_BROWSER_BLOCK_KEY,
    GETTY_BROWSER_PAUSE_KEY,
    GETTY_PAUSE_KEY,
    DownloadedImage,
    SourceBlocked,
    _9router_fetch,
    _9router_fetch_markdown,
    _collect_urls_9router,
    _dedup_key,
    _fetch_and_store,
    download_images,
    getty_block,
    getty_paused,
)


class FakeRedis:
    def __init__(self):
        self.data: dict[str, str] = {}
        self.ttls: dict[str, int | None] = {}

    def get(self, key: str):
        return self.data.get(key)

    def set(self, key: str, value: str, ex: int | None = None):
        self.data[key] = value
        self.ttls[key] = ex
        return True

    def delete(self, *keys: str):
        removed = 0
        for key in keys:
            if key in self.data:
                del self.data[key]
                self.ttls.pop(key, None)
                removed += 1
        return removed

    def exists(self, key: str) -> int:
        return 1 if key in self.data else 0


def _settings(
    url: str = "http://172.17.0.1:8118/",
    token: str = "secret-browser-token",
    **extra,
) -> SimpleNamespace:
    defaults = {
        "gallery_getty_browser_url": url,
        "gallery_getty_browser_token": token,
        "gallery_fetch_provider": "jina-reader",
        "gallery_search_url_template": (
            "https://www.gettyimages.com/search/2/image?family=editorial&phrase={query}&sort=newest&page={page}"
        ),
        "gallery_max_pages": 2,
        "gallery_stop_after_consecutive_dupes": 20,
        "gallery_flickr_enabled": False,
        "gallery_flickr_search_url_template": (
            "https://www.flickr.com/search/?text={query}&min_taken_date={min_ts}&max_taken_date={max_ts}&page={page}"
        ),
        "gallery_flickr_max_pages": 2,
    }
    defaults.update(extra)
    return SimpleNamespace(**defaults)


def _mock_response(status_code: int, json_body=None, *, text: str = "", json_exc: Exception | None = None) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status_code
    resp.text = text
    if json_exc is not None:
        resp.json.side_effect = json_exc
    else:
        resp.json.return_value = json_body
    return resp


def _mock_client_cls(resp=None, *, post_side_effect=None):
    client = MagicMock()
    if post_side_effect is not None:
        client.post.side_effect = post_side_effect
    else:
        client.post.return_value = resp
    cm = MagicMock()
    cm.__enter__.return_value = client
    cm.__exit__.return_value = False
    cls = MagicMock(return_value=cm)
    return cls, client


def test_settings_defaults_and_env_override(monkeypatch):
    s_default = Settings(_env_file=None)
    assert s_default.gallery_getty_browser_url == ""
    assert s_default.gallery_getty_browser_token == ""

    monkeypatch.setenv("GALLERY_GETTY_BROWSER_URL", "http://172.17.0.1:8118")
    monkeypatch.setenv("GALLERY_GETTY_BROWSER_TOKEN", "tok-123")
    s_env = Settings(_env_file=None)
    assert s_env.gallery_getty_browser_url == "http://172.17.0.1:8118"
    assert s_env.gallery_getty_browser_token == "tok-123"


def test_configured_transport_posts_search_contract_and_logs_health():
    fake = FakeRedis()
    search_url = "https://www.gettyimages.com/search/2/image?family=editorial&phrase=marc%20marquez&sort=newest&page=1"
    signed_url = "https://media.gettyimages.com/id/2299474047/photo/marc-marquez.jpg?s=612x612&w=0&k=20&c=sig123=="
    resp = _mock_response(
        200,
        {"images": [{"url": signed_url, "caption": "Marc Marquez at Silverstone on August 09, 2026 in England."}]},
    )
    client_cls, client = _mock_client_cls(resp)

    with patch("app.services.image_downloader.get_settings", return_value=_settings()), \
         patch("app.services.image_downloader._redis", return_value=fake), \
         patch("app.services.image_downloader.httpx.Client", client_cls), \
         patch("app.services.image_downloader._9router_fetch", side_effect=AssertionError("must not fall back to Jina")), \
         patch("app.services.image_downloader._log_fetch_event") as mock_log:
        md = _9router_fetch_markdown(search_url, context="gallery", keyword="marc marquez", niche="MotoGP")

    client_cls.assert_called_once()
    client_kwargs = client_cls.call_args[1]
    assert client_kwargs["trust_env"] is False
    assert client_kwargs["follow_redirects"] is False
    assert client_kwargs["timeout"].read == 180.0
    assert client_kwargs["timeout"].connect == 5.0
    client.post.assert_called_once_with(
        "http://172.17.0.1:8118/search",
        headers={
            "Authorization": "Bearer secret-browser-token",
            "Content-Type": "application/json",
        },
        json={"url": search_url},
    )
    assert signed_url in md
    assert "Marc Marquez at Silverstone on August 09, 2026 in England." in md
    mock_log.assert_called_once()
    assert mock_log.call_args[0][:5] == ("gallery", "marc marquez", "MotoGP", search_url, None)


def test_preserves_signed_url_sanitizes_caption_dedup_and_parses_date():
    fake = FakeRedis()
    seen_signed = "https://media.gettyimages.com/id/100/photo/old.jpg?s=612x612&w=0&k=20&c=old_sig"
    new_signed = "https://media.gettyimages.com/id/200/photo/new.jpg?s=612x612&w=0&k=20&c=new+sig/ab=="
    resp = _mock_response(
        200,
        {
            "images": [
                {"url": seen_signed, "caption": "Old shot on July 01, 2026"},
                {"url": new_signed, "caption": "Max Verstappen [Red Bull]\non September 14, 2026 in Baku."},
            ]
        },
    )
    skip_urls = {_dedup_key(seen_signed)}
    client_cls, _ = _mock_client_cls(resp)

    with patch("app.services.image_downloader.get_settings", return_value=_settings(gallery_max_pages=1)), \
         patch("app.services.image_downloader._redis", return_value=fake), \
         patch("app.services.image_downloader.httpx.Client", client_cls), \
         patch("app.services.image_downloader._log_fetch_event"):
        urls, captured_dates = _collect_urls_9router(
            "max verstappen", max_num=5, skip_urls=skip_urls, max_pages=1, allow_topup=False,
        )

    assert urls == [new_signed]
    assert captured_dates == {_dedup_key(new_signed): date(2026, 9, 14)}


def test_gallery_link_import_retains_w0_guard_through_browser_transport():
    fake = FakeRedis()
    resp = _mock_response(
        200,
        {
            "images": [
                {
                    "url": "https://media.gettyimages.com/id/2299474047/photo/marc.jpg?w=gi",
                    "caption": "Watermarked",
                },
                {
                    "url": "https://media.gettyimages.com/id/2299474047/photo/marc.jpg?s=594x594&w=0&k=20&c=ok",
                    "caption": "Marc Marquez on August 09, 2026",
                },
            ]
        },
    )
    client_cls, _ = _mock_client_cls(resp)
    with patch("app.services.image_downloader.get_settings", return_value=_settings()), \
         patch("app.services.image_downloader._redis", return_value=fake), \
         patch("app.services.image_downloader.httpx.Client", client_cls), \
         patch("app.services.image_downloader._log_fetch_event"):
        resolved = resolve_link("https://www.gettyimages.com/detail/news-photo/marc-2299474047")

    assert resolved.download_url == "https://media.gettyimages.com/id/2299474047/photo/marc.jpg?s=594x594&w=0&k=20&c=ok"
    assert resolved.captured_date == date(2026, 8, 9)

    resp_gi_only = _mock_response(
        200,
        {
            "images": [
                {
                    "url": "https://media.gettyimages.com/id/2299474047/photo/marc.jpg?w=gi",
                    "caption": "Watermarked",
                }
            ]
        },
    )
    client_cls_gi, _ = _mock_client_cls(resp_gi_only)
    with patch("app.services.image_downloader.get_settings", return_value=_settings()), \
         patch("app.services.image_downloader._redis", return_value=fake), \
         patch("app.services.image_downloader.httpx.Client", client_cls_gi), \
         patch("app.services.image_downloader._log_fetch_event"):
        with pytest.raises(LinkError, match="getty_not_found"):
            resolve_link("https://www.gettyimages.com/detail/news-photo/marc-2299474047")


def test_challenge_403_sets_independent_browser_pause_and_success_clears_it():
    fake = FakeRedis()
    search_url = "https://www.gettyimages.com/search/2/image?family=editorial&phrase=marc+marquez&page=1"
    challenge_resp = _mock_response(403, {"error": "challenge"})
    client_cls, client = _mock_client_cls(challenge_resp)

    with patch("app.services.image_downloader.get_settings", return_value=_settings()), \
         patch("app.services.image_downloader._redis", return_value=fake), \
         patch("app.services.image_downloader.httpx.Client", client_cls), \
         patch("app.services.image_downloader._9router_fetch", side_effect=AssertionError("no Jina fallback")), \
         patch("app.services.image_downloader._log_fetch_event") as mock_log:
        with pytest.raises(SourceBlocked):
            _9router_fetch_markdown(search_url, context="gallery", keyword="marc marquez")

        assert GETTY_BROWSER_BLOCK_KEY in fake.data
        assert fake.data[GETTY_BROWSER_PAUSE_KEY] == "1"
        assert fake.ttls[GETTY_BROWSER_PAUSE_KEY] == GETTY_BLOCK_PAUSE_SECONDS
        assert GETTY_BLOCK_KEY not in fake.data
        assert GETTY_PAUSE_KEY not in fake.data
        assert getty_paused() is True
        assert getty_block() is not None
        assert mock_log.call_args[0][4] is not None

        # Paused: skips HTTP call and fetch-event log
        client_cls.reset_mock()
        client.post.reset_mock()
        mock_log.reset_mock()
        with pytest.raises(SourceBlocked):
            _9router_fetch_markdown(search_url, context="gallery", keyword="marc marquez")
        client_cls.assert_not_called()
        client.post.assert_not_called()
        mock_log.assert_not_called()

        # Pause expires and next valid empty page clears the browser block
        fake.delete(GETTY_BROWSER_PAUSE_KEY)
        empty_ok = _mock_response(200, {"images": []})
        client_cls_ok, _ = _mock_client_cls(empty_ok)
        with patch("app.services.image_downloader.httpx.Client", client_cls_ok):
            md = _9router_fetch_markdown(search_url, context="gallery", keyword="marc marquez")
        assert md == ""
        assert GETTY_BROWSER_BLOCK_KEY not in fake.data
        assert GETTY_BROWSER_PAUSE_KEY not in fake.data
        assert getty_block() is None
        assert getty_paused() is False


@pytest.mark.parametrize(
    "resp",
    [
        _mock_response(503, {"error": "browser_busy"}),
        _mock_response(403, {"error": "forbidden"}),
        _mock_response(500, json_exc=ValueError("bad json")),
        _mock_response(200, json_exc=ValueError("invalid json")),
        _mock_response(200, {"wrong": []}),
        _mock_response(200, {"images": "not-a-list"}),
        _mock_response(200, {"images": [{"url": "https://media.gettyimages.com/id/1/photo/a.jpg"}]}),
        _mock_response(200, {"images": [{"url": "http://media.gettyimages.com/id/1/photo/a.jpg", "caption": "x"}]}),
        _mock_response(200, {"images": [{"url": "https://evil.example/id/1/photo/a.jpg", "caption": "x"}]}),
        _mock_response(200, {"images": [{"url": "https://127.0.0.1/id/1/photo/a.jpg", "caption": "x"}]}),
        _mock_response(200, {"images": [{"url": "https://www.gettyimages.com/id/1/photo/a.jpg", "caption": "x"}]}),
        _mock_response(200, {"images": [{"url": "https://media.gettyimages.com/id/1/photo/a.jpg)bad", "caption": "x"}]}),
        _mock_response(200, {"images": [{"url": "https://media.gettyimages.com/id/1/photo/no-ext", "caption": "x"}]}),
        _mock_response(200, {"images": [{"url": "https://media.gettyimages.com/photo/no-id.jpg", "caption": "x"}]}),
        _mock_response(200, {"images": [{"url": "https://media.gettyimages.com/id/abc/photo/a.jpg", "caption": "x"}]}),
        _mock_response(200, {"images": [{"url": "https://media.gettyimages.com/id/123/../secret.jpg", "caption": "x"}]}),
    ],
)
def test_non_challenge_errors_and_malformed_responses_do_not_mark_challenge_or_clear_block(resp):
    fake = FakeRedis()
    fake.set(GETTY_BROWSER_BLOCK_KEY, json.dumps({"since": "2026-12-19T00:00:00+00:00", "last_seen": "2026-12-19T00:00:00+00:00"}))
    search_url = "https://www.gettyimages.com/search/2/image?family=editorial&phrase=test&page=1"
    client_cls, _ = _mock_client_cls(resp)

    with patch("app.services.image_downloader.get_settings", return_value=_settings()), \
         patch("app.services.image_downloader._redis", return_value=fake), \
         patch("app.services.image_downloader.httpx.Client", client_cls), \
         patch("app.services.image_downloader._9router_fetch", side_effect=AssertionError("no Jina fallback")), \
         patch("app.services.image_downloader._log_fetch_event") as mock_log:
        with pytest.raises(RuntimeError):
            _9router_fetch_markdown(search_url, context="gallery", keyword="test")

    assert GETTY_BROWSER_PAUSE_KEY not in fake.data
    assert GETTY_BROWSER_BLOCK_KEY in fake.data
    assert mock_log.call_args[0][4] is not None


def test_missing_token_or_host_unavailable_fails_without_jina_or_secret_leak():
    fake = FakeRedis()
    search_url = "https://www.gettyimages.com/search/2/image?family=editorial&phrase=test&page=1"
    client_cls_empty, _ = _mock_client_cls()

    with patch("app.services.image_downloader.get_settings", return_value=_settings(token="")), \
         patch("app.services.image_downloader._redis", return_value=fake), \
         patch("app.services.image_downloader.httpx.Client", client_cls_empty), \
         patch("app.services.image_downloader._9router_fetch", side_effect=AssertionError("no Jina fallback")), \
         patch("app.services.image_downloader._log_fetch_event") as mock_log:
        with pytest.raises(RuntimeError, match="token"):
            _9router_fetch_markdown(search_url, context="gallery", keyword="test")
        client_cls_empty.assert_not_called()
        assert mock_log.call_args[0][4] is not None
        assert GETTY_BROWSER_PAUSE_KEY not in fake.data

    secret = "super-secret-token-xyz"
    err = httpx.ConnectError(f"boom Bearer {secret}")
    client_cls_err, _ = _mock_client_cls(post_side_effect=err)
    with patch("app.services.image_downloader.get_settings", return_value=_settings(token=secret)), \
         patch("app.services.image_downloader._redis", return_value=fake), \
         patch("app.services.image_downloader.httpx.Client", client_cls_err), \
         patch("app.services.image_downloader._9router_fetch", side_effect=AssertionError("no Jina fallback")), \
         patch("app.services.image_downloader._log_fetch_event") as mock_log:
        with pytest.raises(RuntimeError) as exc_info:
            _9router_fetch_markdown(search_url, context="gallery", keyword="test")

    assert secret not in str(exc_info.value)
    assert secret not in (mock_log.call_args[0][4] or "")
    assert GETTY_BROWSER_PAUSE_KEY not in fake.data


def test_blank_config_preserves_legacy_jina_and_non_getty_stays_on_jina():
    fake = FakeRedis()
    getty_url = "https://www.gettyimages.com/search/2/image?phrase=test"
    flickr_url = "https://www.flickr.com/search/?text=test"

    # Blank config -> legacy Jina via _9router_fetch
    client_cls, _ = _mock_client_cls()
    with patch("app.services.image_downloader.get_settings", return_value=_settings(url="", token="")), \
         patch("app.services.image_downloader._9router_fetch", return_value="legacy-md") as mock_jina, \
         patch("app.services.image_downloader.httpx.Client", client_cls):
        assert _9router_fetch_markdown(getty_url, context="gallery") == "legacy-md"
        mock_jina.assert_called_once()
        client_cls.assert_not_called()

    # Configured -> non-Getty still goes to _9router_fetch, and direct _9router_fetch stays untouched
    with patch("app.services.image_downloader.get_settings", return_value=_settings()), \
         patch("app.services.image_downloader._9router_fetch", return_value="flickr-md") as mock_jina, \
         patch("app.services.image_downloader.httpx.Client", client_cls):
        assert _9router_fetch_markdown(flickr_url, context="gallery") == "flickr-md"
        mock_jina.assert_called_once()
        client_cls.assert_not_called()

    with patch("app.services.image_downloader.get_settings", return_value=_settings()), \
         patch("app.services.image_downloader._redis", return_value=fake), \
         patch("app.services.nine_router.get_nine_router_config", return_value=SimpleNamespace(base_url="http://router.local/v1", api_key="rk")), \
         patch("app.services.image_downloader.httpx.post") as mock_post, \
         patch("app.services.image_downloader._log_fetch_event"):
        resp = MagicMock()
        resp.raise_for_status.return_value = None
        resp.json.return_value = {"content": {"text": "direct-jina"}}
        mock_post.return_value = resp
        assert _9router_fetch(getty_url, context="gallery") == "direct-jina"
        assert mock_post.call_args[0][0] == "http://router.local/v1/web/fetch"


def test_old_jina_pause_does_not_block_first_browser_fetch_or_half_flickr_budget(tmp_path):
    fake = FakeRedis()
    fake.set(GETTY_BLOCK_KEY, json.dumps({"since": "2026-11-14T08:00:00+00:00", "last_seen": "2026-11-14T08:00:00+00:00"}))
    fake.set(GETTY_PAUSE_KEY, "1", ex=GETTY_BLOCK_PAUSE_SECONDS)

    getty_img = "https://media.gettyimages.com/id/123/photo/marc.jpg?s=612x612&k=20&c=sig"
    browser_resp = _mock_response(200, {"images": [{"url": getty_img, "caption": "Marc Marquez on August 09, 2026"}]})
    client_cls, client = _mock_client_cls(browser_resp)
    store_calls = []

    def fake_store(urls, dest_dir, max_num, min_size, skip_urls, engine, **kwargs):
        store_calls.append((engine, max_num, list(urls)))
        return []

    with patch("app.services.image_downloader.get_settings", return_value=_settings(gallery_max_pages=1, gallery_flickr_enabled=True)), \
         patch("app.services.image_downloader._redis", return_value=fake), \
         patch("app.services.image_downloader.httpx.Client", client_cls), \
         patch("app.services.image_downloader._collect_urls_flickr", return_value=(["https://live.staticflickr.com/65535/1_a_b.jpg"], {})), \
         patch("app.services.image_downloader._fetch_and_store", side_effect=fake_store), \
         patch("app.services.image_downloader._log_fetch_event"):
        assert getty_paused() is False
        assert getty_block() is None
        download_images("marc marquez", tmp_path, max_num=6, allow_topup=False)

    assert client.post.call_count == 1
    assert store_calls[0][0:2] == ("flickr", 3)
    assert store_calls[1] == ("9router", 6, [getty_img])
    assert GETTY_PAUSE_KEY in fake.data


def test_live_subject_and_topic_callers_work_via_browser_markdown(tmp_path):
    from app.services import design_images

    fake = FakeRedis()
    signed_url = "https://media.gettyimages.com/id/555111/photo/marc-marquez.jpg?s=612x612&k=20&c=sig"
    browser_resp = _mock_response(
        200,
        {"images": [{"url": signed_url, "caption": "Marc Marquez on August 09, 2026 in England."}]},
    )
    client_cls, client = _mock_client_cls(browser_resp)

    # 1. Live subject search routes Getty through browser service and feeds _fetch_and_store
    db = MagicMock()
    db.query.return_value.filter.return_value.all.return_value = []
    saved_item = SimpleNamespace(
        source_url=_dedup_key(signed_url),
        local_path=str(tmp_path / "marc.jpg"),
        filename="marc.jpg",
        width=612,
        height=408,
        engine="9router-live",
        label="face",
    )
    (tmp_path / "marc.jpg").write_bytes(b"fake-jpg")

    with patch("app.services.image_downloader.get_settings", return_value=_settings(storage_base_path=str(tmp_path), storage_base_url="http://localhost/media")), \
         patch("app.config.get_settings", return_value=_settings(storage_base_path=str(tmp_path), storage_base_url="http://localhost/media")), \
         patch("app.services.image_downloader._redis", return_value=fake), \
         patch("app.services.image_downloader.httpx.Client", client_cls), \
         patch("app.services.image_downloader._9router_fetch", side_effect=AssertionError("no Jina for Getty")), \
         patch("app.services.image_downloader._fetch_and_store", return_value=[saved_item]) as mock_store, \
         patch("app.services.image_downloader._log_fetch_event"), \
         patch.object(design_images, "file_to_datauri", return_value="data:image/jpeg;base64,ZmFrZQ=="), \
         patch.object(design_images, "vision_verify_subject", return_value={"match": True, "confidence": 0.9}), \
         patch.object(design_images, "vision_pick_best", return_value=0), \
         patch.object(design_images, "_mark_gallery_image_used"):
        uri, gi = design_images.fetch_subject_datauri(db, "Marc Marquez", niche="MotoGP")

    assert uri == "data:image/jpeg;base64,ZmFrZQ=="
    assert gi.source_engine == "9router-live"
    assert client.post.call_count == 1
    assert mock_store.call_args[0][0] == [signed_url]
    assert mock_store.call_args[1]["captured_dates"] == {_dedup_key(signed_url): date(2026, 8, 9)}

    # 2. Live topic search: empty Getty browser response falls back to Google via _9router_fetch (Jina)
    empty_browser_resp = _mock_response(200, {"images": []})
    client_cls_empty, client_empty = _mock_client_cls(empty_browser_resp)
    google_md = "![Topic](https://encrypted-tbn0.gstatic.com/images?q=tbn:123)"
    google_img_resp = MagicMock(status_code=200, headers={"content-type": "image/jpeg"}, content=b"img-bytes")

    with patch("app.services.image_downloader.get_settings", return_value=_settings(
             gallery_search_url_template_google="https://www.google.com/search?q={query}&tbm=isch",
         )), \
         patch("app.config.get_settings", return_value=_settings(
             gallery_search_url_template_google="https://www.google.com/search?q={query}&tbm=isch",
         )), \
         patch("app.services.image_downloader._redis", return_value=fake), \
         patch("app.services.image_downloader.httpx.Client", client_cls_empty), \
         patch("app.services.image_downloader._9router_fetch", return_value=google_md) as mock_jina, \
         patch("app.services.image_downloader._log_fetch_event"), \
         patch("httpx.get", return_value=google_img_resp), \
         patch("app.services.upscaler.upscale_image_bytes", side_effect=lambda b: b), \
         patch.object(design_images, "vision_verify_match", return_value={"match": True}), \
         patch.object(design_images, "vision_pick_best", return_value=0):
        topic_uri = design_images.fetch_topic_datauri("Silverstone Sprint Race", "MotoGP")

    assert topic_uri is not None and topic_uri.startswith("data:image/jpeg;base64,")
    assert client_empty.post.call_count == 1
    assert mock_jina.call_count == 1
    assert "google.com/search" in mock_jina.call_args[0][0]


def test_source_status_uses_active_browser_block_and_ignores_stale_jina_block():
    from app.api.gallery import get_source_status

    fake = FakeRedis()
    fake.set(GETTY_BLOCK_KEY, json.dumps({"since": "2026-11-14T08:00:00+00:00", "last_seen": "2026-11-14T08:00:00+00:00"}))
    db = MagicMock()
    db.query.return_value.filter.return_value.scalar.return_value = None

    with patch("app.services.image_downloader.get_settings", return_value=_settings()), \
         patch("app.services.image_downloader._redis", return_value=fake):
        status_before = get_source_status(db=db, _=None)
        assert status_before["getty_blocked"] is False
        assert status_before["getty_blocked_since"] is None

        browser_since = "2026-12-19T01:00:00+00:00"
        fake.set(GETTY_BROWSER_BLOCK_KEY, json.dumps({"since": browser_since, "last_seen": browser_since}))
        status_after = get_source_status(db=db, _=None)
        assert status_after["getty_blocked"] is True
        assert status_after["getty_blocked_since"] == browser_since


# ---------------------------------------------------------------------------
# Browser collection: no redundant topup, partial vs total failure, 600s budget
# ---------------------------------------------------------------------------

def test_browser_collection_skips_press_topup_on_first_phrase_error_and_reraises():
    with patch("app.services.image_downloader.get_settings", return_value=_settings(gallery_max_pages=2)), \
         patch("app.services.image_downloader._9router_fetch_markdown", side_effect=RuntimeError("HTTP 503: browser_busy")) as mock_fetch:
        with pytest.raises(RuntimeError, match="browser_busy"):
            _collect_urls_9router("marc marquez", max_num=10, max_pages=2, allow_topup=True)

    # Only first phrase page 1 was attempted — no press topup!
    assert mock_fetch.call_count == 1
    assert mock_fetch.call_args_list[0][1]["keyword"] == "marc marquez"


def test_browser_collection_preserves_partial_getty_urls_on_later_page_error():
    p1_url = "https://media.gettyimages.com/id/111/photo/p1.jpg?s=612x612&k=20&c=sig1"
    p1_md = f"![Marc Marquez on August 09, 2026]({p1_url})"

    def fake_fetch(url, **kwargs):
        if "page=1" in url and "press" not in url:
            return p1_md
        raise RuntimeError("HTTP 503: browser_busy")

    with patch("app.services.image_downloader.get_settings", return_value=_settings(gallery_max_pages=3)), \
         patch("app.services.image_downloader._9router_fetch_markdown", side_effect=fake_fetch) as mock_fetch:
        urls, dates = _collect_urls_9router("marc marquez", max_num=10, max_pages=3, allow_topup=True)

    assert urls == [p1_url]
    assert dates == {_dedup_key(p1_url): date(2026, 8, 9)}
    # Page 1 succeeded, page 2 errored -> stopped without press topup
    assert mock_fetch.call_count == 2
    assert all("press" not in c[1]["keyword"] for c in mock_fetch.call_args_list)


def test_browser_collection_respects_600s_budget_before_page_and_topup():
    p1_url = "https://media.gettyimages.com/id/222/photo/p1.jpg?s=612x612&k=20&c=sig2"
    p1_md = f"![Shot on August 10, 2026]({p1_url})"
    clock = [1000.0]

    def fake_monotonic():
        return clock[0]

    def fake_fetch(url, **kwargs):
        clock[0] += 601.0
        return p1_md

    with patch("app.services.image_downloader.get_settings", return_value=_settings(gallery_max_pages=3)), \
         patch("app.services.image_downloader.time.monotonic", side_effect=fake_monotonic), \
         patch("app.services.image_downloader._9router_fetch_markdown", side_effect=fake_fetch) as mock_fetch:
        urls, _ = _collect_urls_9router("marc marquez", max_num=10, max_pages=3, allow_topup=True)

    assert urls == [p1_url]
    assert mock_fetch.call_count == 1


def test_download_images_returns_partial_flickr_on_total_getty_failure_and_reraises_when_empty(tmp_path):
    flickr_item = DownloadedImage(
        source_url="https://live.staticflickr.com/65535/1_a_b.jpg",
        local_path=str(tmp_path / "f.jpg"),
        filename="f.jpg",
        width=800,
        height=600,
        engine="flickr",
    )

    # 1. Partial Flickr saved + Getty total failure -> returns Flickr results without raising
    with patch("app.services.image_downloader.get_settings", return_value=_settings(gallery_flickr_enabled=True)), \
         patch("app.services.image_downloader.getty_paused", return_value=False), \
         patch("app.services.image_downloader._collect_urls_flickr", return_value=(["https://live.staticflickr.com/65535/1_a_b.jpg"], {})), \
         patch("app.services.image_downloader._fetch_and_store", return_value=[flickr_item]), \
         patch("app.services.image_downloader._9router_fetch_markdown", side_effect=SourceBlocked("challenge")):
        res = download_images("marc marquez", tmp_path, max_num=6)
    assert res == [flickr_item]

    # 2. No Flickr results + Getty genuine failure -> re-raises to download_keyword error path
    with patch("app.services.image_downloader.get_settings", return_value=_settings(gallery_flickr_enabled=False)), \
         patch("app.services.image_downloader.getty_paused", return_value=False), \
         patch("app.services.image_downloader._9router_fetch_markdown", side_effect=RuntimeError("browser unavailable")):
        with pytest.raises(RuntimeError, match="browser unavailable"):
            download_images("marc marquez", tmp_path, max_num=6)

    # 3. Normal empty Getty response (no error) -> returns [] cleanly
    with patch("app.services.image_downloader.get_settings", return_value=_settings(gallery_flickr_enabled=False)), \
         patch("app.services.image_downloader.getty_paused", return_value=False), \
         patch("app.services.image_downloader._9router_fetch_markdown", return_value=""):
        assert download_images("marc marquez", tmp_path, max_num=6) == []


def test_blank_config_jina_preserves_legacy_topup_and_empty_return_on_error():
    p_topup = "https://media.gettyimages.com/id/333/photo/press.jpg?s=612x612"

    with patch("app.services.image_downloader.get_settings", return_value=_settings(url="", token="", gallery_max_pages=1)), \
         patch("app.services.image_downloader._9router_fetch_markdown", side_effect=[RuntimeError("jina flake"), f"![Press]({p_topup})"]) as mock_fetch:
        urls, _ = _collect_urls_9router("marc marquez", max_num=5, max_pages=1, allow_topup=True)
    assert urls == [p_topup]
    assert mock_fetch.call_count == 2

    with patch("app.services.image_downloader.get_settings", return_value=_settings(url="", token="", gallery_max_pages=1)), \
         patch("app.services.image_downloader._9router_fetch_markdown", side_effect=RuntimeError("jina down")):
        urls, dates = _collect_urls_9router("marc marquez", max_num=5, max_pages=1, allow_topup=True)
    assert urls == []
    assert dates == {}


# ---------------------------------------------------------------------------
# Direct Getty CDN download pacing & 403/429 early stop in _fetch_and_store
# ---------------------------------------------------------------------------

def _jpeg_bytes(size: tuple[int, int] = (600, 400)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, "blue").save(buf, format="JPEG")
    return buf.getvalue()


def test_getty_cdn_pacing_enforces_2s_gap_and_dedups_before_sleep(tmp_path):
    img_bytes = _jpeg_bytes()
    u1 = "https://media.gettyimages.com/id/1/photo/a.jpg?s=612x612&c=sig1"
    u_dup = "https://media.gettyimages.com/id/1/photo/a.jpg?s=612x612&c=sig1_other"
    u_skip = "https://media.gettyimages.com/id/99/photo/skip.jpg?s=612x612&c=sig_skip"
    u2 = "https://media.gettyimages.com/id/2/photo/b.jpg?s=612x612&c=sig2"
    u3 = "https://media.gettyimages.com/id/3/photo/c.jpg?s=612x612&c=sig3"

    clock = [10.0]
    sleeps: list[float] = []
    request_starts: list[float] = []

    def fake_monotonic():
        return clock[0]

    def fake_sleep(seconds: float):
        sleeps.append(seconds)
        clock[0] += seconds

    def fake_get(url, **kwargs):
        request_starts.append(clock[0])
        # First request + gate takes 0.5s -> next should sleep 1.5s;
        # second request + gate takes 2.5s -> third should not sleep!
        if url == u1:
            clock[0] += 0.5
        elif url == u2:
            clock[0] += 2.5
        return SimpleNamespace(status_code=200, content=img_bytes)

    with patch("app.services.image_downloader.get_settings", return_value=_settings(gallery_upscale_enabled=False, hq_upscale_enabled=False)), \
         patch("app.services.image_downloader.time.monotonic", side_effect=fake_monotonic), \
         patch("app.services.image_downloader.time.sleep", side_effect=fake_sleep), \
         patch("app.services.image_downloader.httpx.get", side_effect=fake_get) as mock_get:
        saved = _fetch_and_store(
            [u1, u_dup, u_skip, u2, u3],
            tmp_path,
            max_num=5,
            min_size=(500, 300),
            skip_urls={_dedup_key(u_skip)},
            engine="9router",
            subject="marc marquez",
            vision_gate=False,
        )

    assert len(saved) == 3
    assert mock_get.call_count == 3
    assert request_starts == [10.0, 12.0, 14.5]
    assert sleeps == [pytest.approx(1.5)]


def test_getty_cdn_pacing_respects_900s_loop_budget(tmp_path):
    img_bytes = _jpeg_bytes()
    u1 = "https://media.gettyimages.com/id/1/photo/a.jpg?s=612x612&c=sig1"
    u2 = "https://media.gettyimages.com/id/2/photo/b.jpg?s=612x612&c=sig2"
    u3 = "https://media.gettyimages.com/id/3/photo/c.jpg?s=612x612&c=sig3"
    clock = [0.0]

    def fake_get(url, **kwargs):
        if url == u1:
            clock[0] = 898.5
        elif url == u2:
            clock[0] = 899.0  # 0.5s elapsed -> next gap 1.5s would push to 900.5 > 900s
        return SimpleNamespace(status_code=200, content=img_bytes)

    with patch("app.services.image_downloader.get_settings", return_value=_settings(gallery_upscale_enabled=False, hq_upscale_enabled=False)), \
         patch("app.services.image_downloader.time.monotonic", side_effect=lambda: clock[0]), \
         patch("app.services.image_downloader.time.sleep", side_effect=AssertionError("must not sleep past 900s budget")), \
         patch("app.services.image_downloader.httpx.get", side_effect=fake_get) as mock_get:
        saved = _fetch_and_store(
            [u1, u2, u3], tmp_path, max_num=5, min_size=(500, 300),
            skip_urls=frozenset(), engine="9router", subject="marc marquez", vision_gate=False,
        )

    assert len(saved) == 2
    assert mock_get.call_count == 2


@pytest.mark.parametrize("status_code", [403, 429])
def test_getty_cdn_403_or_429_stops_batch_retains_saved_and_logs_without_signed_url(tmp_path, caplog, status_code):
    img_bytes = _jpeg_bytes()
    u1 = "https://media.gettyimages.com/id/1/photo/ok.jpg?s=612x612&c=secret_sig_1"
    u2 = "https://media.gettyimages.com/id/2/photo/blocked.jpg?s=612x612&c=secret_sig_2"
    u3 = "https://media.gettyimages.com/id/3/photo/never.jpg?s=612x612&c=secret_sig_3"
    fake = FakeRedis()

    def fake_get(url, **kwargs):
        if url == u1:
            return SimpleNamespace(status_code=200, content=img_bytes)
        return SimpleNamespace(status_code=status_code, content=b"denied")

    with caplog.at_level(logging.WARNING), \
         patch("app.services.image_downloader.get_settings", return_value=_settings(gallery_upscale_enabled=False, hq_upscale_enabled=False)), \
         patch("app.services.image_downloader._redis", return_value=fake), \
         patch("app.services.image_downloader.time.sleep"), \
         patch("app.services.image_downloader.httpx.get", side_effect=fake_get) as mock_get:
        saved = _fetch_and_store(
            [u1, u2, u3], tmp_path, max_num=5, min_size=(500, 300),
            skip_urls=frozenset(), engine="9router", subject="marc marquez", vision_gate=False,
        )

    assert len(saved) == 1
    assert saved[0].source_url == _dedup_key(u1)
    assert mock_get.call_count == 2
    assert GETTY_BROWSER_BLOCK_KEY not in fake.data
    assert GETTY_BROWSER_PAUSE_KEY not in fake.data
    assert GETTY_BLOCK_KEY not in fake.data
    assert str(status_code) in caplog.text
    assert "secret_sig_2" not in caplog.text
    assert "c=" not in caplog.text


def test_non_getty_and_custom_fetcher_unaffected_by_getty_cdn_pacing_and_403_stop(tmp_path):
    img_bytes = _jpeg_bytes()
    flickr_u1 = "https://live.staticflickr.com/65535/1_abc_b.jpg"
    flickr_u2 = "https://live.staticflickr.com/65535/2_def_b.jpg"

    def fake_flickr_get(url, **kwargs):
        if url == flickr_u1:
            return SimpleNamespace(status_code=403, content=b"not-an-image")
        return SimpleNamespace(status_code=200, content=img_bytes)

    with patch("app.services.image_downloader.get_settings", return_value=_settings(gallery_upscale_enabled=False, hq_upscale_enabled=False)), \
         patch("app.services.image_downloader.time.sleep", side_effect=AssertionError("Flickr must not sleep")), \
         patch("app.services.image_downloader.httpx.get", side_effect=fake_flickr_get) as mock_get:
        saved = _fetch_and_store(
            [flickr_u1, flickr_u2], tmp_path, max_num=5, min_size=(500, 300),
            skip_urls=frozenset(), engine="flickr", subject="marc marquez", vision_gate=False,
        )

    assert len(saved) == 1
    assert saved[0].source_url == flickr_u2
    assert mock_get.call_count == 2

    # Custom fetcher on Getty URLs also skips pacing and httpx.get
    getty_u1 = "https://media.gettyimages.com/id/10/photo/a.jpg?s=612x612&c=sig"
    getty_u2 = "https://media.gettyimages.com/id/11/photo/b.jpg?s=612x612&c=sig"
    with patch("app.services.image_downloader.get_settings", return_value=_settings(gallery_upscale_enabled=False, hq_upscale_enabled=False)), \
         patch("app.services.image_downloader.time.sleep", side_effect=AssertionError("custom fetcher must not sleep")), \
         patch("app.services.image_downloader.httpx.get", side_effect=AssertionError("custom fetcher must be used")):
        saved_custom = _fetch_and_store(
            [getty_u1, getty_u2], tmp_path, max_num=5, min_size=(500, 300),
            skip_urls=frozenset(), engine="9router", fetcher=lambda _u: img_bytes, vision_gate=False,
        )
    assert len(saved_custom) == 2
