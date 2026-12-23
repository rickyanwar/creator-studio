"""Tests for compact Facebook reader decoding, exact format requests, and token guard."""

from __future__ import annotations

import html as html_lib
import json
import logging
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.services import facebook_photo_engagement as engagement_svc
from app.services import facebook_photo_source as source_svc
from app.services import image_downloader
from app.services.facebook_photo_engagement import FacebookPhotoEngagement, fetch_photo_engagement, parse_photo_engagement
from app.services.facebook_photo_source import FacebookPhotoCandidate, _parse_grid_candidates, fetch_photo_candidates

POST_ID = "1504747998471917"
PHOTO_ID = "1504747958471921"
CANONICAL_POST = f"https://www.facebook.com/GPfanscom/posts/{POST_ID}"
VIEWER_URL = (
    "https://scontent.example.fbcdn.net/full.jpg"
    "?stp=dst-jpg_tt6&cstp=mx1080x1920&ctp=s1080x1920&oh=signature"
)
CROPPED_URL = "https://scontent.example.fbcdn.net/grid.jpg?stp=c0.89.1080.1080a_dst-jpg_tt6&ctp=s206x206"


def _wrap_compact_pre(payload_obj: object, *, html_escape_inner: bool = False, outer_extra: str = "") -> str:
    raw_json = json.dumps(payload_obj)
    inner = html_lib.escape(raw_json, quote=False) if html_escape_inner else raw_json.replace("<", r"\u003c")
    return f'<html><body>{outer_extra}<pre id="studio-compact-reader-result">{inner}</pre></body></html>'


def _compact_post_obj(
    *,
    post_id: str = POST_ID,
    photo_id: str = PHOTO_ID,
    likes: int = 77,
    comments: int = 3,
    reactions: int = 102,
    canonical: str | None = CANONICAL_POST,
    og_url: str | None = CANONICAL_POST,
    og_image: str | None = "https://scontent.example.fbcdn.net/og.jpg",
    title: str | None = "GPfans | Facebook",
    actor_url: str = "https://www.facebook.com/GPfanscom",
) -> dict:
    # Matches the exact projection shape from .notes/router-fixture/compact_reader.prototype.js
    story_item = {
        "post_id": post_id,
        "__typename": "Story",
        "actors": [{"id": "100064538800001", "url": actor_url}],
        "attachments": [
            {
                "media": {
                    "id": photo_id,
                    "__typename": "Photo",
                    "images": [{"uri": VIEWER_URL, "width": 1080, "height": 1920}],
                }
            }
        ],
        "feedback_target_with_context": {
            "comet_ufi_summary_and_actions_renderer": {
                "feedback": {
                    "reaction_count": {"count": reactions},
                    "comment_rendering_instance": {"comments": {"total_count": comments}},
                    "top_reactions": {
                        "edges": [
                            {
                                "reaction_count": likes,
                                "node": {
                                    "id": "1635855486666999",
                                    "reaction_type": "LIKE",
                                    "localized_name": "Like",
                                },
                            }
                        ]
                    },
                }
            }
        },
    }
    out: dict = {"payload": {"post_id": post_id, "story": [story_item]}}
    if title is not None:
        out["title"] = title
    if canonical is not None:
        out["canonical"] = canonical
    if og_url is not None:
        out["og_url"] = og_url
    if og_image is not None:
        out["og_image"] = og_image
    return out


def _compact_grid_obj(photos: list[tuple[str, str, str, int, int]]) -> dict:
    edges = [
        {
            "node": {
                "node": {
                    "__typename": "Photo",
                    "id": fbid,
                    "accessibility_caption": alt,
                    "viewer_image": {"uri": uri, "width": w, "height": h},
                }
            }
        }
        for fbid, uri, alt, w, h in photos
    ]
    return {
        "payload": [
            {
                "__typename": "TimelineAppCollectionPhotosRenderer",
                "collection": {"pageItems": {"edges": edges}},
            }
        ]
    }


def test_decode_compact_post_valid_and_parses_engagement():
    from app.services.facebook_photo_compact import decode_compact_post_html

    for escape_inner in (False, True):
        raw = _wrap_compact_pre(_compact_post_obj(), html_escape_inner=escape_inner)
        decoded = decode_compact_post_html(raw)
        assert decoded
        assert parse_photo_engagement(decoded, PHOTO_ID, "GPfanscom") == FacebookPhotoEngagement(
            post_url=CANONICAL_POST, likes=77, comments=3, reactions=102,
        )

    # Canonical-only or og_url-only metadata still reconstructs valid HTML
    only_canon = _wrap_compact_pre(_compact_post_obj(og_url=None, og_image=None))
    assert parse_photo_engagement(decode_compact_post_html(only_canon), PHOTO_ID, "GPfanscom") == (
        FacebookPhotoEngagement(post_url=CANONICAL_POST, likes=77, comments=3, reactions=102)
    )
    only_og = _wrap_compact_pre(_compact_post_obj(canonical=None))
    assert parse_photo_engagement(decode_compact_post_html(only_og), PHOTO_ID, "GPfanscom") == (
        FacebookPhotoEngagement(post_url=CANONICAL_POST, likes=77, comments=3, reactions=102)
    )


def test_decode_compact_post_escapes_html_attributes_and_script_breakouts():
    from app.services.facebook_photo_compact import decode_compact_post_html

    evil_title = 'GPfans </title><script>alert(1)</script> & "Friends"'
    evil_url = f'{CANONICAL_POST}?a=1&b="><script>alert(2)</script>'
    evil_img = 'https://scontent.example.fbcdn.net/x.jpg?q="><img src=x onerror=alert(3)>'
    obj = _compact_post_obj(title=evil_title, og_image=evil_img)
    obj["payload"]["story"][0]["injected"] = "</script><script>alert(4)</script>"

    decoded = decode_compact_post_html(_wrap_compact_pre(obj, html_escape_inner=True))
    assert "</script><script>" not in decoded
    assert "</title><script>" not in decoded
    assert "onerror=alert(3)" not in decoded or "&quot;" in decoded
    assert html_lib.escape(evil_title) in decoded
    assert html_lib.escape(evil_img, quote=True) in decoded
    assert r"\u003c/script>" in decoded

    # Canonical/og_url with clean URL + & still round-trips through BeautifulSoup attributes
    query_obj = _compact_post_obj(
        canonical=f"{CANONICAL_POST}?a=1&b=2",
        og_url=f"{CANONICAL_POST}?a=1&b=2",
    )
    decoded_query = decode_compact_post_html(_wrap_compact_pre(query_obj))
    assert parse_photo_engagement(decoded_query, PHOTO_ID, "GPfanscom") == FacebookPhotoEngagement(
        post_url=CANONICAL_POST, likes=77, comments=3, reactions=102,
    )
    # Escaped attribute injection cannot break out of href/content attributes
    decoded_evil_url = decode_compact_post_html(_wrap_compact_pre(_compact_post_obj(canonical=evil_url, og_url=evil_url)))
    assert decoded_evil_url
    assert "<script>alert(2)</script>" not in decoded_evil_url
    assert "&quot;&gt;&lt;script&gt;alert(2)&lt;/script&gt;" in decoded_evil_url
    bad_host_url = f'https://evil.example.com/GPfanscom/posts/{POST_ID}?x="><script>alert(2)</script>'
    assert parse_photo_engagement(
        decode_compact_post_html(_wrap_compact_pre(_compact_post_obj(canonical=bad_host_url, og_url=bad_host_url))),
        PHOTO_ID,
        "GPfanscom",
    ) is None


def test_decode_compact_post_ignores_outer_html_and_still_requires_validator_checks():
    from app.services.facebook_photo_compact import decode_compact_post_html

    # Outer raw HTML containing a decoy canonical/script cannot override or supply metrics
    outer_decoy = (
        f'<link rel="canonical" href="https://www.facebook.com/Other/posts/999">'
        f'<script type="application/json" data-sjs>{{"post_id": "999"}}</script>'
    )
    raw = _wrap_compact_pre(_compact_post_obj(actor_url="https://www.facebook.com/OtherPage"), outer_extra=outer_decoy)
    decoded = decode_compact_post_html(raw)
    assert decoded
    # Outer decoy ignored; inner ownership mismatch still rejected by parse_photo_engagement
    assert "Other/posts/999" not in decoded
    assert parse_photo_engagement(decoded, PHOTO_ID, "GPfanscom") is None

    # Wrong photo attachment inside valid compact envelope still fails closed
    wrong_photo = _wrap_compact_pre(_compact_post_obj(photo_id="999999999"))
    assert parse_photo_engagement(decode_compact_post_html(wrong_photo), PHOTO_ID, "GPfanscom") is None


@pytest.mark.parametrize(
    "bad_raw",
    [
        "",
        "   ",
        None,
        "<html><head><title>GPfans</title></head><body><div>raw full html without marker</div></body></html>",
        (
            f'<html><head><link rel="canonical" href="{CANONICAL_POST}"></head><body>'
            f'<script type="application/json" data-sjs>{{"post_id":"{POST_ID}"}}</script></body></html>'
        ),
        _wrap_compact_pre({"error": "Expected public Facebook payload not available"}),
        _wrap_compact_pre({"error": "", "payload": {"post_id": POST_ID, "story": []}}),
        '<pre id="studio-compact-reader-result">{bad json</pre>',
        (
            '<pre id="studio-compact-reader-result">{"payload":{"post_id":"1","story":[]}}</pre>'
            '<pre id="studio-compact-reader-result">{"payload":{"post_id":"1","story":[]}}</pre>'
        ),
        (
            '<div id="studio-compact-reader-result">x</div>'
            '<pre id="studio-compact-reader-result">{"canonical":"https://www.facebook.com/a/posts/1","payload":{"post_id":"1","story":[]}}</pre>'
        ),
        '<div id="studio-compact-reader-result">{"canonical":"https://www.facebook.com/a/posts/1","payload":{"post_id":"1","story":[]}}</div>',
        _wrap_compact_pre([{"__typename": "TimelineAppCollectionPhotosRenderer"}]),
        _wrap_compact_pre("not a dict"),
        _wrap_compact_pre({"canonical": CANONICAL_POST}),
        _wrap_compact_pre({"canonical": CANONICAL_POST, "payload": []}),  # grid shape in post decoder
        _wrap_compact_pre({"canonical": CANONICAL_POST, "payload": {"story": []}}),
        _wrap_compact_pre({"canonical": CANONICAL_POST, "payload": {"post_id": 123, "story": []}}),
        _wrap_compact_pre({"canonical": CANONICAL_POST, "payload": {"post_id": True, "story": []}}),
        _wrap_compact_pre({"canonical": CANONICAL_POST, "payload": {"post_id": "", "story": []}}),
        _wrap_compact_pre({"canonical": CANONICAL_POST, "payload": {"post_id": POST_ID, "story": {}}}),
        _wrap_compact_pre({"canonical": CANONICAL_POST, "payload": {"post_id": POST_ID, "story": ["bad"]}}),
        _wrap_compact_pre({"title": "No URLs", "payload": {"post_id": POST_ID, "story": []}}),
        _wrap_compact_pre({"title": 123, "canonical": CANONICAL_POST, "payload": {"post_id": POST_ID, "story": []}}),
        _wrap_compact_pre({"canonical": ["bad"], "payload": {"post_id": POST_ID, "story": []}}),
        _wrap_compact_pre({"canonical": CANONICAL_POST, "og_url": True, "payload": {"post_id": POST_ID, "story": []}}),
        _wrap_compact_pre({"canonical": CANONICAL_POST, "og_image": 99, "payload": {"post_id": POST_ID, "story": []}}),
    ],
)
def test_decode_compact_post_rejects_unusable_inputs(bad_raw):
    from app.services.facebook_photo_compact import decode_compact_post_html

    assert decode_compact_post_html(bad_raw) == ""  # type: ignore[arg-type]


def test_decode_compact_post_and_grid_reject_oversized_content():
    from app.services.facebook_photo_compact import (
        MAX_COMPACT_CONTENT_CHARS,
        decode_compact_grid_html,
        decode_compact_post_html,
    )

    oversized = '<pre id="studio-compact-reader-result">' + ("x" * (MAX_COMPACT_CONTENT_CHARS + 1)) + "</pre>"
    assert decode_compact_post_html(oversized) == ""
    assert decode_compact_grid_html(oversized) == ""


def test_decode_compact_grid_valid_escaping_and_rejections():
    from app.services.facebook_photo_compact import decode_compact_grid_html

    grid_obj = _compact_grid_obj([
        ("201", VIEWER_URL, "Race </script><script>alert(1)</script> photo", 1080, 1920),
        ("202", CROPPED_URL, "Cropped thumb", 206, 206),
        ("203", "https://fbcdn.net.example.com/bad.jpg", "Wrong host", 1080, 1920),
    ])
    raw = _wrap_compact_pre(grid_obj, html_escape_inner=True)
    decoded = decode_compact_grid_html(raw)
    assert decoded
    assert "</script><script>" not in decoded
    assert _parse_grid_candidates(decoded) == [
        FacebookPhotoCandidate(
            fbid="201",
            image_url=VIEWER_URL,
            alt_text="Race </script><script>alert(1)</script> photo",
            viewer_size=(1080, 1920),
        )
    ]

    for bad in (
        "",
        None,
        "<html><body>raw html</body></html>",
        _wrap_compact_pre({"error": "Expected public Facebook payload not available"}),
        _wrap_compact_pre(_compact_post_obj()),  # post dict fed to grid decoder
        _wrap_compact_pre({"payload": "not-a-list"}),
        _wrap_compact_pre({"payload": ["not-a-dict"]}),
        '<pre id="studio-compact-reader-result">{}</pre><pre id="studio-compact-reader-result">{}</pre>',
    ):
        assert decode_compact_grid_html(bad) == ""  # type: ignore[arg-type]


def test_fetch_photo_candidates_requests_compact_grid_and_fails_closed(monkeypatch):
    valid_raw = _wrap_compact_pre(_compact_grid_obj([("101", VIEWER_URL, "Driver shot", 1080, 1920)]))
    fetch = MagicMock(side_effect=["<html>raw html without marker</html>", valid_raw])
    monkeypatch.setattr("app.services.image_downloader._9router_fetch", fetch)

    candidates = fetch_photo_candidates("gpfansglobal", limit=5)
    assert candidates == [
        FacebookPhotoCandidate(fbid="101", image_url=VIEWER_URL, alt_text="Driver shot", viewer_size=(1080, 1920))
    ]
    assert fetch.call_count == 2
    for call in fetch.call_args_list:
        assert call.kwargs["provider"] == "jina-reader"
        assert call.kwargs["response_format"] == "facebook-compact-grid"
        assert call.kwargs["context"] == "facebook_photo_source"


def test_engagement_requests_compact_post_with_updated_timeout_and_ttl(monkeypatch):
    assert engagement_svc._FETCH_TIMEOUT_SECONDS == 50.0
    assert engagement_svc._CLAIM_TTL_SECONDS == 280
    assert engagement_svc._CLAIM_TTL_SECONDS > engagement_svc._FETCH_ATTEMPTS * engagement_svc._FETCH_TIMEOUT_SECONDS

    monkeypatch.setattr(engagement_svc, "_redis_client", lambda: None)
    fetch = MagicMock(return_value=_wrap_compact_pre(_compact_post_obj()))
    monkeypatch.setattr("app.services.image_downloader._9router_fetch", fetch)

    res = fetch_photo_engagement("GPfanscom", PHOTO_ID)
    assert res == FacebookPhotoEngagement(post_url=CANONICAL_POST, likes=77, comments=3, reactions=102)
    assert fetch.call_args.kwargs == {
        "context": "facebook_photo_engagement",
        "response_format": "facebook-compact-post",
        "provider": "jina-reader",
        "timeout": 50.0,
    }

    # Unusable / error compact output fails closed without fallback
    for bad in (
        "<html>raw full html</html>",
        _wrap_compact_pre({"error": "Expected public Facebook payload not available"}),
    ):
        monkeypatch.setattr("app.services.image_downloader._9router_fetch", MagicMock(return_value=bad))
        assert fetch_photo_engagement("GPfanscom", PHOTO_ID) is None


@pytest.mark.parametrize("fmt", ["facebook-compact-post", "facebook-compact-grid"])
def test_9router_fetch_compact_logs_tokens_safely_and_enforces_budget(monkeypatch, caplog, fmt):
    secret_key = "jina_super_secret_token_xyz"
    target_url = "https://www.facebook.com/GPfanscom/posts/secret-slug-123"
    body_text = _wrap_compact_pre({"error": "marker_payload_secret_check"})

    monkeypatch.setattr(
        "app.services.nine_router.get_nine_router_config",
        lambda: SimpleNamespace(base_url="https://router.example/v1", api_key=secret_key),
    )
    monkeypatch.setattr(image_downloader, "_redis", lambda: None)
    log_mock = MagicMock()
    monkeypatch.setattr(image_downloader, "_log_fetch_event", log_mock)

    post = MagicMock()
    post.return_value.status_code = 200
    post.return_value.json.return_value = {
        "content": {"text": body_text},
        "usage": {"tokens": 4568},
    }
    monkeypatch.setattr(image_downloader.httpx, "post", post)

    with caplog.at_level(logging.INFO, logger=image_downloader.logger.name):
        out = image_downloader._9router_fetch(
            target_url,
            context="facebook_photo_engagement",
            provider="jina-reader",
            response_format=fmt,
            timeout=50.0,
        )

    assert out == body_text
    assert post.call_args.kwargs["json"] == {"url": target_url, "provider": "jina-reader", "format": fmt}
    assert post.call_args.kwargs["timeout"] == 50.0
    compact_logs = [rec.getMessage() for rec in caplog.records if "4568" in rec.getMessage()]
    assert len(compact_logs) == 1
    msg = compact_logs[0]
    assert "facebook_photo_engagement" in msg
    assert "jina-reader" in msg
    assert target_url not in msg
    assert secret_key not in msg
    assert "marker_payload_secret_check" not in msg

    # Exactly 30,000 tokens is allowed; >30,000 raises fixed RuntimeError without fallback
    caplog.clear()
    post.return_value.json.return_value = {"content": {"text": body_text}, "usage": {"tokens": 30000}}
    assert image_downloader._9router_fetch(target_url, context="ctx", provider="jina-reader", response_format=fmt) == body_text

    post.return_value.json.return_value = {"content": {"text": body_text}, "usage": {"tokens": 30001}}
    with caplog.at_level(logging.INFO, logger=image_downloader.logger.name):
        with pytest.raises(RuntimeError) as exc_info:
            image_downloader._9router_fetch(target_url, context="ctx", provider="jina-reader", response_format=fmt)
    assert target_url not in str(exc_info.value)
    assert secret_key not in str(exc_info.value)
    assert "marker_payload_secret_check" not in str(exc_info.value)
    assert post.call_count == 3  # no retry/fallback to full HTML
    assert log_mock.call_args.args[4] == str(exc_info.value)


@pytest.mark.parametrize("bad_tokens", [True, False, -1, 45.5, "50000", None])
def test_9router_fetch_compact_ignores_non_int_or_negative_tokens(monkeypatch, caplog, bad_tokens):
    monkeypatch.setattr(
        "app.services.nine_router.get_nine_router_config",
        lambda: SimpleNamespace(base_url="https://router.example/v1", api_key="k"),
    )
    monkeypatch.setattr(image_downloader, "_redis", lambda: None)
    monkeypatch.setattr(image_downloader, "_log_fetch_event", MagicMock())
    post = MagicMock()
    post.return_value.status_code = 200
    post.return_value.json.return_value = {"content": {"text": "ok"}, "usage": {"tokens": bad_tokens}}
    monkeypatch.setattr(image_downloader.httpx, "post", post)

    with caplog.at_level(logging.INFO, logger=image_downloader.logger.name):
        assert image_downloader._9router_fetch(
            "https://www.facebook.com/x/posts/1",
            context="ctx",
            provider="jina-reader",
            response_format="facebook-compact-post",
        ) == "ok"
    assert not any("tokens=" in rec.getMessage() for rec in caplog.records)


def test_9router_fetch_non_compact_keeps_existing_behavior_above_30000_tokens(monkeypatch):
    monkeypatch.setattr(
        "app.services.nine_router.get_nine_router_config",
        lambda: SimpleNamespace(base_url="https://router.example/v1", api_key="k"),
    )
    monkeypatch.setattr(image_downloader, "_redis", lambda: None)
    monkeypatch.setattr(image_downloader, "_log_fetch_event", MagicMock())
    post = MagicMock()
    post.return_value.status_code = 200
    post.return_value.json.return_value = {"content": {"text": "full html"}, "usage": {"tokens": 999999}}
    monkeypatch.setattr(image_downloader.httpx, "post", post)

    assert image_downloader._9router_fetch(
        "https://example.com/page", context="gallery", provider="jina-reader", response_format="html",
    ) == "full html"


@pytest.mark.parametrize(
    "status_code, body, expected_code",
    [
        (400, {"error": {"message": "No credentials for provider: jina-reader"}}, "web_fetch_no_credentials"),
        (400, {"error": "Unsupported format for jina-reader. Supported: markdown, html, text"}, "web_fetch_unsupported_format"),
        (401, {"error": "Invalid API key"}, "web_fetch_unauthorized"),
        (403, {"error": "Forbidden"}, "web_fetch_forbidden"),
        (429, {"error": "Too many requests"}, "web_fetch_rate_limited"),
        (500, {"error": "Internal server error"}, "web_fetch_upstream_unavailable"),
        (502, {"error": "Bad gateway secret_leak_payload"}, "web_fetch_upstream_unavailable"),
        (503, {"error": "All accounts unavailable"}, "web_fetch_upstream_unavailable"),
    ],
)
def test_9router_fetch_compact_classifies_router_outage_errors(monkeypatch, status_code, body, expected_code):
    import httpx
    from app.services.image_downloader import WebFetchUnavailable

    secret_key = "jina_secret_should_not_leak"
    target_url = "https://www.facebook.com/GPfanscom/posts/123456"
    fake_redis = MagicMock()
    fake_redis.exists.return_value = 0

    monkeypatch.setattr(
        "app.services.nine_router.get_nine_router_config",
        lambda: SimpleNamespace(base_url="https://router.example/v1", api_key=secret_key),
    )
    monkeypatch.setattr(image_downloader, "_redis", lambda: fake_redis)
    monkeypatch.setattr(image_downloader, "_log_fetch_event", MagicMock())

    req = httpx.Request("POST", "https://router.example/v1/web/fetch")
    resp = httpx.Response(status_code, json=body, request=req)
    monkeypatch.setattr(image_downloader.httpx, "post", MagicMock(return_value=resp))

    with pytest.raises(WebFetchUnavailable) as exc_info:
        image_downloader._9router_fetch(
            target_url,
            context="facebook_photo_engagement",
            provider="jina-reader",
            response_format="facebook-compact-post",
        )

    assert expected_code in str(exc_info.value)
    assert secret_key not in str(exc_info.value)
    assert target_url not in str(exc_info.value)
    assert "secret_leak_payload" not in str(exc_info.value)
    fake_redis.set.assert_not_called()


def test_9router_fetch_compact_400_bad_url_and_422_and_noncompact_preserve_http_status_error(monkeypatch):
    import httpx
    from app.services.image_downloader import WebFetchBalanceUnavailable, WebFetchUnavailable

    monkeypatch.setattr(
        "app.services.nine_router.get_nine_router_config",
        lambda: SimpleNamespace(base_url="https://router.example/v1", api_key="k"),
    )
    monkeypatch.setattr(image_downloader, "_redis", lambda: None)
    monkeypatch.setattr(image_downloader, "_log_fetch_event", MagicMock())

    req = httpx.Request("POST", "https://router.example/v1/web/fetch")
    for status_code, body in (
        (400, {"error": "Invalid compact Facebook URL"}),
        (422, {"error": "Compact Facebook response unusable"}),
    ):
        resp = httpx.Response(status_code, json=body, request=req)
        monkeypatch.setattr(image_downloader.httpx, "post", MagicMock(return_value=resp))
        with pytest.raises(httpx.HTTPStatusError) as exc_info:
            image_downloader._9router_fetch(
                "https://www.facebook.com/GPfanscom/posts/123456",
                context="facebook_photo_engagement",
                provider="jina-reader",
                response_format="facebook-compact-post",
            )
        assert not isinstance(exc_info.value, WebFetchUnavailable)

    # Non-compact calls keep old HTTPStatusError behavior for 400/401/403/429/503
    for status_code, body in (
        (400, {"error": "No credentials for provider: jina-reader"}),
        (401, {"error": "Unauthorized"}),
        (403, {"error": "Forbidden"}),
        (429, {"error": "Rate limited"}),
        (503, {"error": "All accounts unavailable"}),
    ):
        resp = httpx.Response(status_code, json=body, request=req)
        monkeypatch.setattr(image_downloader.httpx, "post", MagicMock(return_value=resp))
        with pytest.raises(httpx.HTTPStatusError):
            image_downloader._9router_fetch(
                "https://example.com/page",
                context="gallery",
                provider="jina-reader",
                response_format="html",
            )

    # HTTP 402 still raises WebFetchBalanceUnavailable (subclass of WebFetchUnavailable)
    resp_402 = httpx.Response(402, json={"error": "Payment Required"}, request=req)
    monkeypatch.setattr(image_downloader.httpx, "post", MagicMock(return_value=resp_402))
    with pytest.raises(WebFetchBalanceUnavailable) as exc_402:
        image_downloader._9router_fetch(
            "https://www.facebook.com/GPfanscom/posts/123456",
            context="facebook_photo_engagement",
            provider="jina-reader",
            response_format="facebook-compact-post",
        )
    assert isinstance(exc_402.value, WebFetchUnavailable)


@pytest.mark.parametrize("payload", [["not-a-dict"], {"content": "bad"}, {"content": {"text": 123}}])
def test_9router_fetch_compact_malformed_envelope_fails_closed(monkeypatch, payload):
    import httpx

    monkeypatch.setattr(
        "app.services.nine_router.get_nine_router_config",
        lambda: SimpleNamespace(base_url="https://router.example/v1", api_key="k"),
    )
    monkeypatch.setattr(image_downloader, "_redis", lambda: None)
    monkeypatch.setattr(image_downloader, "_log_fetch_event", MagicMock())
    req = httpx.Request("POST", "https://router.example/v1/web/fetch")
    resp = httpx.Response(200, json=payload, request=req)
    monkeypatch.setattr(image_downloader.httpx, "post", MagicMock(return_value=resp))

    with pytest.raises(RuntimeError):
        image_downloader._9router_fetch(
            "https://www.facebook.com/GPfanscom/posts/123456",
            context="facebook_photo_engagement",
            provider="jina-reader",
            response_format="facebook-compact-post",
        )
