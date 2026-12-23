"""Unit tests for public Facebook photo engagement reader."""

from __future__ import annotations

import inspect
import json
import threading
from dataclasses import FrozenInstanceError
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest
from redis.exceptions import RedisError

from app.services import facebook_photo_engagement as svc
from app.services.facebook_photo_engagement import (
    FacebookPhotoEngagement,
    fetch_photo_engagement,
    parse_photo_engagement,
)

POST_ID_1 = "1504747998471917"
PHOTO_ID_1 = "1504747958471921"
CANONICAL_1 = f"https://www.facebook.com/GPfanscom/posts/{POST_ID_1}"
POST_ID_2 = "1504703258476391"
PHOTO_ID_2 = "1504703238476393"
CANONICAL_2 = f"https://www.facebook.com/GPfanscom/posts/{POST_ID_2}"


def _wrap_sjs(payload: dict) -> str:
    encoded = json.dumps(payload).replace("&", r"\u0026")
    return f'<script type="application/json" data-sjs>{encoded}</script>'


def _make_html(
    canonical_url: str | None,
    scripts: list[str],
    *,
    og_url: str | None = None,
    title: str = "GPfans | Facebook",
) -> str:
    head = [f"<title>{title}</title>"]
    if canonical_url is not None:
        head.append(f'<link rel="canonical" href="{canonical_url}">')
    if og_url is not None:
        head.append(f'<meta property="og:url" content="{og_url}">')
    return f"<html><head>{''.join(head)}</head><body>{''.join(scripts)}</body></html>"


def _gpfans_payload(
    *,
    post_id: str = POST_ID_1,
    photo_id: str = PHOTO_ID_1,
    likes: int | str | None = 77,
    comments_total: int | str | None = 3,
    comments_ordinary: int | None = None,
    reactions: int | str | None = 102,
    actor_id: str = "100064538800001",
    actor_url: str = "https://www.facebook.com/GPfanscom",
    via_styles_attachment: bool = False,
    via_inner_story: bool = False,
    via_subattachment: bool = False,
    summary_renderer_comments: bool = False,
    use_feed_location_comments: bool = False,
    extra_edges: list[dict] | None = None,
    extra_story_comments: list[dict] | None = None,
    story_permalink: str | None = None,
) -> dict:
    photo_obj = {"id": photo_id, "__typename": "Photo"}
    if via_inner_story:
        attachments_holder: dict = {
            "comet_sections": {
                "content": {"story": {"attachments": [{"target": photo_obj, "media": photo_obj}]}}
            }
        }
    elif via_subattachment:
        attachments_holder = {
            "attachments": [{"all_subattachments": {"nodes": [{"media": photo_obj}]}}]
        }
    elif via_styles_attachment:
        attachments_holder = {"attachments": [{"styles": {"attachment": {"media": photo_obj}}}]}
    else:
        attachments_holder = {"attachments": [{"media": photo_obj}]}

    edges: list[dict] = []
    if likes is not None:
        edges.append({
            "reaction_count": likes,
            "node": {"id": "1635855486666999", "reaction_type": "LIKE", "localized_name": "Like"},
        })
    if extra_edges:
        edges.extend(extra_edges)

    comments_obj: dict = {}
    if comments_total is not None:
        comments_obj["total_count"] = comments_total
    if comments_ordinary is not None:
        comments_obj["count"] = comments_ordinary
    if extra_story_comments:
        comments_obj["edges"] = extra_story_comments

    cri_key = (
        "comment_rendering_instance_for_feed_location"
        if use_feed_location_comments
        else "comment_rendering_instance"
    )
    feedback: dict = {}
    if reactions is not None:
        feedback["reaction_count"] = {"count": reactions}
    if edges or extra_edges == []:
        feedback["top_reactions"] = {"edges": edges}
    if not summary_renderer_comments and comments_obj:
        feedback[cri_key] = {"comments": comments_obj}

    summary_renderer: dict = {"feedback": feedback}
    if summary_renderer_comments and comments_obj:
        summary_renderer[cri_key] = {"comments": comments_obj}

    node_v2: dict = {
        "__typename": "Story",
        "post_id": post_id,
        "actors": [{"id": actor_id, "url": actor_url}],
        **attachments_holder,
        "story_ufi_container": {
            "story": {
                "feedback_context": {
                    "feedback_target_with_context": {
                        "comet_ufi_summary_and_actions_renderer": summary_renderer,
                    }
                }
            }
        },
    }
    if story_permalink is not None:
        node_v2["permalink_url"] = story_permalink

    return {
        "require": [[
            "ScheduledServerJS",
            "handle",
            None,
            [{"__bbox": {"complete": True, "result": {"data": {"node_v2": node_v2}}}}],
        ]]
    }


def _html_for(**payload_kwargs) -> str:
    canonical = payload_kwargs.pop("canonical_url", CANONICAL_1)
    og_url = payload_kwargs.pop("og_url", None)
    title = payload_kwargs.pop("title", "GPfans | Facebook")
    return _make_html(canonical, [_wrap_sjs(_gpfans_payload(**payload_kwargs))], og_url=og_url, title=title)


def _wrap_compact_post(
    canonical_url: str | None,
    story_items: list[dict],
    *,
    post_id: str = POST_ID_1,
    og_url: str | None = None,
    og_image: str | None = None,
    title: str = "GPfans | Facebook",
    outer_comment: str = "",
) -> str:
    envelope = {
        "title": title,
        "canonical": canonical_url,
        "og_url": og_url,
        "og_image": og_image,
        "payload": {"post_id": post_id, "story": story_items},
    }
    encoded = json.dumps(envelope).replace("<", r"\u003c")
    return f'<html><body>{outer_comment}<pre id="studio-compact-reader-result">{encoded}</pre></body></html>'


def _compact_html_for(**payload_kwargs) -> str:
    canonical = payload_kwargs.pop("canonical_url", CANONICAL_1)
    og_url = payload_kwargs.pop("og_url", None)
    og_image = payload_kwargs.pop("og_image", None)
    title = payload_kwargs.pop("title", "GPfans | Facebook")
    outer_comment = payload_kwargs.pop("outer_comment", "")
    post_id = payload_kwargs.get("post_id", POST_ID_1)
    payload = _gpfans_payload(**payload_kwargs)
    node_v2 = payload["require"][0][3][0]["__bbox"]["result"]["data"]["node_v2"]
    return _wrap_compact_post(
        canonical,
        [node_v2],
        post_id=post_id,
        og_url=og_url,
        og_image=og_image,
        title=title,
        outer_comment=outer_comment,
    )


class _FakeRedis:
    def __init__(self) -> None:
        self.store: dict[str, str] = {}
        self.ttls: dict[str, int | None] = {}
        self._lock = threading.Lock()
        self.get_calls = 0
        self.delete_calls = 0
        self.eval_calls = 0

    def get(self, key: str) -> str | None:
        with self._lock:
            self.get_calls += 1
            return self.store.get(key)

    def set(self, key: str, value: str, *, nx: bool = False, ex: int | None = None) -> bool:
        with self._lock:
            if nx and key in self.store:
                return False
            self.store[key] = value
            self.ttls[key] = ex
            return True

    def delete(self, key: str) -> int:
        with self._lock:
            self.delete_calls += 1
            return 1 if self.store.pop(key, None) is not None else 0

    def eval(self, script: str, numkeys: int, key: str, token: str) -> int:
        with self._lock:
            self.eval_calls += 1
            if self.store.get(key) == token:
                self.store.pop(key, None)
                self.ttls.pop(key, None)
                return 1
            return 0


def test_public_interface_signatures_and_immutability():
    assert list(inspect.signature(FacebookPhotoEngagement).parameters) == [
        "post_url", "likes", "comments", "reactions",
    ]
    assert list(inspect.signature(parse_photo_engagement).parameters) == ["html", "photo_id", "page_url"]
    assert list(inspect.signature(fetch_photo_engagement).parameters) == ["page_url", "photo_id", "fresh"]

    item = FacebookPhotoEngagement(post_url=CANONICAL_1, likes=77, comments=3, reactions=102)
    with pytest.raises(FrozenInstanceError):
        item.likes = 99  # type: ignore[misc]


def test_gpfans_realistic_compact_scripts_77_3_102_and_39_8_52():
    html_1 = _make_html(
        f"https://www.facebook.com/GPfanscom/posts/martin-brundle-emotionele-overwinning/{POST_ID_1}/",
        [
            '<script type="application/json" data-sjs>{broken json</script>',
            _wrap_sjs(_gpfans_payload(via_styles_attachment=True)),
        ],
    )
    assert parse_photo_engagement(html_1, PHOTO_ID_1, "https://www.facebook.com/GPfanscom/photos") == (
        FacebookPhotoEngagement(post_url=CANONICAL_1, likes=77, comments=3, reactions=102)
    )

    html_2 = _html_for(
        canonical_url=f"{CANONICAL_2}/",
        post_id=POST_ID_2,
        photo_id=PHOTO_ID_2,
        likes=39,
        comments_total=8,
        comments_ordinary=6,
        reactions=52,
        via_inner_story=True,
        summary_renderer_comments=True,
        use_feed_location_comments=True,
    )
    assert parse_photo_engagement(html_2, PHOTO_ID_2, "GPfanscom") == (
        FacebookPhotoEngagement(post_url=CANONICAL_2, likes=39, comments=8, reactions=52)
    )

    sub_html = _html_for(via_subattachment=True)
    assert parse_photo_engagement(sub_html, PHOTO_ID_1, "GPfanscom") == (
        FacebookPhotoEngagement(post_url=CANONICAL_1, likes=77, comments=3, reactions=102)
    )


def test_data_spanning_multiple_script_payloads():
    attach_only = {
        "__bbox": {"result": {"data": {"node_v2": {
            "post_id": POST_ID_1,
            "actors": [{"id": "100064538800001", "url": "https://www.facebook.com/GPfanscom"}],
            "attachments": [{"media": {"id": PHOTO_ID_1}}],
        }}}}
    }
    ufi_only = {
        "__bbox": {"result": {"data": {"story": {
            "post_id": POST_ID_1,
            "story_ufi_container": {"story": {"feedback_context": {"feedback_target_with_context": {
                "comet_ufi_summary_and_actions_renderer": {
                    "feedback": {
                        "reaction_count": {"count": "102"},
                        "top_reactions": {"edges": [
                            {"reaction_count": "77", "node": {"id": "1635855486666999"}}
                        ]},
                    },
                    "comment_rendering_instance": {"comments": {"total_count": "3", "count": "2"}},
                }
            }}}},
        }}}}
    }
    html = _make_html(
        f"https://m.facebook.com/GPfanscom/posts/slug-here/{POST_ID_1}",
        [_wrap_sjs(attach_only), _wrap_sjs(ufi_only)],
        og_url=CANONICAL_1,
    )
    assert parse_photo_engagement(html, PHOTO_ID_1, "GPfanscom") == (
        FacebookPhotoEngagement(post_url=CANONICAL_1, likes=77, comments=3, reactions=102)
    )


def test_multiple_unrelated_scripts_preceding_target_story():
    # Multiple preceding SJS scripts allocate/free dicts before the final valid story script.
    decoy_scripts = [
        _wrap_sjs({"require": [["ScheduledServerJS", "handle", None, [{"__bbox": {"noise": list(range(50))}}]]]})
        for _ in range(5)
    ]
    target = _wrap_sjs(_gpfans_payload(post_id=POST_ID_2, photo_id=PHOTO_ID_2, likes=42, comments_total=8, reactions=57))
    html = _make_html(CANONICAL_2, decoy_scripts + [target])
    assert parse_photo_engagement(html, PHOTO_ID_2, "GPfanscom") == (
        FacebookPhotoEngagement(post_url=CANONICAL_2, likes=42, comments=8, reactions=57)
    )


def test_wrong_or_missing_requested_photo_fails_closed():
    payload = _gpfans_payload(
        photo_id="999999999999",
        extra_story_comments=[{
            "node": {
                "__typename": "Comment",
                "attachments": [{"media": {"id": PHOTO_ID_1}}],
                "feedback": {
                    "reaction_count": {"count": 999},
                    "top_reactions": {"edges": [{"reaction_count": 888, "node": {"reaction_type": "LIKE"}}]},
                },
            }
        }],
    )
    node_v2 = payload["require"][0][3][0]["__bbox"]["result"]["data"]["node_v2"]
    node_v2["attached_story"] = {"post_id": "777777", "attachments": [{"media": {"id": PHOTO_ID_1}}]}
    node_v2["recommended_stories"] = [{"post_id": "888888", "attachments": [{"media": {"id": PHOTO_ID_1}}]}]
    node_v2["related_stories"] = [{"post_id": "666666", "attachments": [{"media": {"id": PHOTO_ID_1}}]}]
    html = _make_html(CANONICAL_1, [_wrap_sjs(payload), f"<div>{PHOTO_ID_1}</div>"])
    assert parse_photo_engagement(html, PHOTO_ID_1, "GPfanscom") is None


def test_comment_vs_post_and_wrong_post_isolation():
    target_payload = _gpfans_payload(
        post_id=POST_ID_2,
        photo_id=PHOTO_ID_2,
        likes=39,
        comments_total=8,
        comments_ordinary=6,
        reactions=52,
        extra_story_comments=[{
            "node": {
                "__typename": "Comment",
                "feedback": {
                    "reaction_count": {"count": 999},
                    "top_reactions": {"edges": [{"reaction_count": 888, "node": {"id": "1635855486666999"}}]},
                    "comment_rendering_instance": {"comments": {"total_count": 400}},
                },
            }
        }],
    )
    wrong_post = _gpfans_payload(post_id="555555555", photo_id=PHOTO_ID_2, likes=999, comments_total=999, reactions=999)
    html = _make_html(CANONICAL_2, [_wrap_sjs(wrong_post), _wrap_sjs(target_payload)])
    assert parse_photo_engagement(html, PHOTO_ID_2, "GPfanscom") == (
        FacebookPhotoEngagement(post_url=CANONICAL_2, likes=39, comments=8, reactions=52)
    )


def test_nested_count_ignores_ordinary_count_only():
    html = _html_for(
        canonical_url=CANONICAL_2, post_id=POST_ID_2, photo_id=PHOTO_ID_2,
        likes=39, comments_total=None, comments_ordinary=6, reactions=52,
    )
    assert parse_photo_engagement(html, PHOTO_ID_2, "GPfanscom") == (
        FacebookPhotoEngagement(post_url=CANONICAL_2, likes=39, comments=None, reactions=52)
    )


@pytest.mark.parametrize(
    "reactions, extra_edges, expected_likes",
    [
        (0, [], 0),
        (15, [{"reaction_count": 10, "node": {"id": "1678524932434102", "reaction_type": "LOVE"}}], None),
        (15, [
            {"reaction_count": 10, "node": {"id": "1678524932434102", "reaction_type": "LOVE"}},
            {"reaction_count": 5, "node": {"id": "1633202863612098", "reaction_type": "HAHA"}},
        ], 0),
        (15, [
            {"reaction_count": 10, "node": {"id": "1678524932434102", "reaction_type": "LOVE"}},
            {"reaction_count": 5, "node": {}},
        ], None),
        (15, [
            {"reaction_count": 10, "node": {"id": "1678524932434102", "reaction_type": "LOVE"}},
            {"reaction_count": 5, "node": {"id": "1678524932434102", "reaction_type": "LOVE"}},
        ], None),
    ],
)
def test_zero_vs_missing_and_breakdown_proof(reactions, extra_edges, expected_likes):
    html = _html_for(likes=None, comments_total=2 if reactions else 0, reactions=reactions, extra_edges=extra_edges)
    assert parse_photo_engagement(html, PHOTO_ID_1, "GPfanscom") == FacebookPhotoEngagement(
        post_url=CANONICAL_1, likes=expected_likes, comments=2 if reactions else 0, reactions=reactions,
    )


def test_abbreviations_contradictions_and_no_usable_metrics():
    abbrev_html = _html_for(likes="1.2K", comments_total="2K", reactions="3.5K")
    assert parse_photo_engagement(abbrev_html, PHOTO_ID_1, "GPfanscom") is None

    contradictory_html = _html_for(likes=120, comments_total=5, reactions=100)
    assert parse_photo_engagement(contradictory_html, PHOTO_ID_1, "GPfanscom") == (
        FacebookPhotoEngagement(post_url=CANONICAL_1, likes=None, comments=5, reactions=None)
    )
    assert parse_photo_engagement(
        _html_for(likes=120, comments_total=None, reactions=100), PHOTO_ID_1, "GPfanscom",
    ) is None


def test_conflicting_authoritative_values_become_unknown_order_independent():
    p1 = _gpfans_payload(likes=77, comments_total=3, reactions=102)
    p2 = _gpfans_payload(likes=77, comments_total=5, reactions=109, use_feed_location_comments=True)
    expected = FacebookPhotoEngagement(post_url=CANONICAL_1, likes=77, comments=None, reactions=None)
    assert parse_photo_engagement(_make_html(CANONICAL_1, [_wrap_sjs(p1), _wrap_sjs(p2)]), PHOTO_ID_1, "GPfanscom") == expected
    assert parse_photo_engagement(_make_html(CANONICAL_1, [_wrap_sjs(p2), _wrap_sjs(p1)]), PHOTO_ID_1, "GPfanscom") == expected


def test_conflicting_totals_below_likes_suppress_likes_and_invalid_totals_stay_unreadable():
    # Two valid-looking blocks agree on likes=120 while totals disagree below 120 -> likes suppressed.
    p_a = _gpfans_payload(likes=120, comments_total=5, reactions=100)
    p_b = _gpfans_payload(likes=120, comments_total=5, reactions=110)
    assert parse_photo_engagement(_make_html(CANONICAL_1, [_wrap_sjs(p_a), _wrap_sjs(p_b)]), PHOTO_ID_1, "GPfanscom") == (
        FacebookPhotoEngagement(post_url=CANONICAL_1, likes=None, comments=5, reactions=None)
    )
    # Even if one conflicting total exceeds likes while another is below, likes is contradictory.
    p_c = _gpfans_payload(likes=120, comments_total=None, reactions=150)
    p_d = _gpfans_payload(likes=120, comments_total=None, reactions=100)
    assert parse_photo_engagement(_make_html(CANONICAL_1, [_wrap_sjs(p_c), _wrap_sjs(p_d)]), PHOTO_ID_1, "GPfanscom") is None

    # Negative or out-of-range reaction totals stay unreadable without suppressing valid likes.
    for bad_total in (-1, 2_147_483_648):
        assert parse_photo_engagement(
            _html_for(likes=77, comments_total=3, reactions=bad_total), PHOTO_ID_1, "GPfanscom",
        ) == FacebookPhotoEngagement(post_url=CANONICAL_1, likes=77, comments=3, reactions=None)


def test_integer_bounds_and_strict_typing_in_parse_and_cache(monkeypatch):
    max_pg = 2_147_483_647
    for max_val in (max_pg, str(max_pg)):
        assert parse_photo_engagement(
            _html_for(likes=max_val, comments_total=max_val, reactions=max_val), PHOTO_ID_1, "GPfanscom",
        ) == FacebookPhotoEngagement(post_url=CANONICAL_1, likes=max_pg, comments=max_pg, reactions=max_pg)

    for bad_val in (True, False, -1, "-1", max_pg + 1, str(max_pg + 1), "9" * 5000):
        assert parse_photo_engagement(
            _html_for(likes=bad_val, comments_total=bad_val, reactions=bad_val), PHOTO_ID_1, "GPfanscom",
        ) is None

    fake_redis = _FakeRedis()
    monkeypatch.setattr(svc, "_redis_client", lambda: fake_redis)
    cache_key = f"fb_photo_engagement:v1:gpfanscom:{PHOTO_ID_1}"

    # Strict cache hit accepts PG int max as int, rejects bool/str/negative/oversized values.
    max_entry = FacebookPhotoEngagement(post_url=CANONICAL_1, likes=max_pg, comments=max_pg, reactions=max_pg)
    fake_redis.store[cache_key] = json.dumps({
        "status": "ok", "post_url": CANONICAL_1, "likes": max_pg, "comments": max_pg, "reactions": max_pg,
    })
    fetch_mock = MagicMock(return_value=_compact_html_for())
    monkeypatch.setattr("app.services.image_downloader._9router_fetch", fetch_mock)
    assert fetch_photo_engagement("GPfanscom", PHOTO_ID_1) == max_entry
    assert fetch_mock.call_count == 0

    for bad_cached in ("77", True, False, -1, max_pg + 1):
        fake_redis.store[cache_key] = json.dumps({
            "status": "ok", "post_url": CANONICAL_1, "likes": bad_cached, "comments": 3, "reactions": max_pg,
        })
        res = fetch_photo_engagement("GPfanscom", PHOTO_ID_1)
        assert res == FacebookPhotoEngagement(post_url=CANONICAL_1, likes=77, comments=3, reactions=102)
    assert fetch_mock.call_count == 5


def test_missing_login_and_invalid_canonical_or_ownership():
    assert parse_photo_engagement("<html>Login required</html>", PHOTO_ID_1, "GPfanscom") is None

    bad_cases = [
        dict(title="Log in to Facebook"),
        dict(canonical_url="https://www.facebook.com/login/?next=x"),
        dict(canonical_url=None),
        dict(canonical_url=f"https://www.facebook.com/OtherPage/posts/{POST_ID_1}"),
        dict(og_url="https://www.facebook.com/GPfanscom/posts/9999999999"),
        dict(og_url=f"https://evil.example.com/GPfanscom/posts/{POST_ID_1}"),
        dict(canonical_url=f"https://www.facebook.com:bad/GPfanscom/posts/{POST_ID_1}"),
        dict(actor_id="100064538800001", story_permalink=f"https://www.facebook.com/OtherPage/posts/{POST_ID_1}"),
    ]
    for kwargs in bad_cases:
        assert parse_photo_engagement(_html_for(**kwargs), PHOTO_ID_1, "GPfanscom") is None

    # Numeric source rejects conflicting actor_id, but accepts matching numeric canonical URL.
    assert parse_photo_engagement(
        _html_for(actor_id="999999999"), PHOTO_ID_1, "https://www.facebook.com/profile.php?id=100064538800001",
    ) is None
    assert parse_photo_engagement(
        _html_for(actor_url="https://www.facebook.com/OtherPage"), PHOTO_ID_1, "GPfanscom",
    ) is None
    assert parse_photo_engagement(
        _html_for(canonical_url=None, og_url=CANONICAL_1), PHOTO_ID_1, "GPfanscom",
    ) == FacebookPhotoEngagement(post_url=CANONICAL_1, likes=77, comments=3, reactions=102)
    numeric_canon = f"https://www.facebook.com/100064538800001/posts/{POST_ID_1}"
    assert parse_photo_engagement(
        _html_for(canonical_url=numeric_canon, actor_id="100064538800001"),
        PHOTO_ID_1,
        "https://www.facebook.com/profile.php?id=100064538800001",
    ) == FacebookPhotoEngagement(post_url=numeric_canon, likes=77, comments=3, reactions=102)


@pytest.mark.parametrize(
    "source_ref, expected_route",
    [
        ("GPfanscom", f"https://www.facebook.com/GPfanscom/posts/{PHOTO_ID_1}"),
        ("https://www.facebook.com/GPfanscom/photos", f"https://www.facebook.com/GPfanscom/posts/{PHOTO_ID_1}"),
        ("https://m.facebook.com/GPfanscom", f"https://www.facebook.com/GPfanscom/posts/{PHOTO_ID_1}"),
        ("https://web.facebook.com/GPfanscom/", f"https://www.facebook.com/GPfanscom/posts/{PHOTO_ID_1}"),
        ("https://www.facebook.com/profile.php?id=100064538800001&sk=photos", f"https://www.facebook.com/100064538800001/posts/{PHOTO_ID_1}"),
        ("https://www.facebook.com/people/GP-Fans/100064538800001/photos", f"https://www.facebook.com/100064538800001/posts/{PHOTO_ID_1}"),
    ],
)
def test_supported_source_routes_construct_expected_post_url(monkeypatch, source_ref, expected_route):
    fetch_mock = MagicMock(return_value=_compact_html_for())
    monkeypatch.setattr("app.services.image_downloader._9router_fetch", fetch_mock)
    monkeypatch.setattr(svc, "_redis_client", lambda: _FakeRedis())

    res = fetch_photo_engagement(source_ref, PHOTO_ID_1)
    assert res == FacebookPhotoEngagement(post_url=CANONICAL_1, likes=77, comments=3, reactions=102)
    assert fetch_mock.call_args.args[0] == expected_route
    assert fetch_mock.call_args.kwargs == {
        "context": "facebook_photo_engagement",
        "response_format": "facebook-compact-post",
        "provider": "jina-reader",
        "timeout": svc._FETCH_TIMEOUT_SECONDS,
    }


@pytest.mark.parametrize(
    "bad_page, bad_photo",
    [
        ("", PHOTO_ID_1),
        ("bad input", PHOTO_ID_1),
        ("https://example.com/GPfanscom", PHOTO_ID_1),
        ("https://facebook.com.evil.com/GPfanscom", PHOTO_ID_1),
        ("ftp://facebook.com/GPfanscom", PHOTO_ID_1),
        ("javascript:alert(1)", PHOTO_ID_1),
        ("https://www.facebook.com/", PHOTO_ID_1),
        ("https://www.facebook.com/login", PHOTO_ID_1),
        ("https://www.facebook.com/profile.php?id=abc", PHOTO_ID_1),
        ("https://www.facebook.com/people/Name/abc", PHOTO_ID_1),
        ("https://www.facebook.com/photo/?fbid=123", PHOTO_ID_1),
        ("https://user:pass@www.facebook.com/GPfanscom", PHOTO_ID_1),
        ("https://@www.facebook.com/GPfanscom", PHOTO_ID_1),
        ("https://www.facebook.com:8443/GPfanscom", PHOTO_ID_1),
        ("https://www.facebook.com:443/GPfanscom", PHOTO_ID_1),
        ("https://www.facebook.com:badport/GPfanscom", PHOTO_ID_1),
        ("https://www.facebook.com:99999/GPfanscom", PHOTO_ID_1),
        ("www.facebook.com", PHOTO_ID_1),
        ("GPfanscom", ""),
        ("GPfanscom", "abc123"),
        ("GPfanscom", "123/456"),
        ("GPfanscom", 1504747958471921),
    ],
)
def test_invalid_source_routes_fail_closed_without_fetch_or_redis(monkeypatch, bad_page, bad_photo):
    monkeypatch.setattr("app.services.image_downloader._9router_fetch", MagicMock(side_effect=AssertionError("no fetch")))
    monkeypatch.setattr(svc, "_redis_client", MagicMock(side_effect=AssertionError("no redis")))

    assert fetch_photo_engagement(bad_page, bad_photo) is None
    assert parse_photo_engagement("<html></html>", bad_photo, bad_page) is None


def test_9router_fetch_explicit_provider_and_timeout_overrides(monkeypatch):
    from app.services import image_downloader

    monkeypatch.setattr(
        "app.services.nine_router.get_nine_router_config",
        lambda: SimpleNamespace(base_url="https://router.example/v1", api_key="secret-key"),
    )
    log_mock = MagicMock()
    monkeypatch.setattr(image_downloader, "_log_fetch_event", log_mock)
    post = MagicMock()
    post.return_value.json.return_value = {"content": {"text": "<html/>"}}
    monkeypatch.setattr(image_downloader.httpx, "post", post)

    assert image_downloader._9router_fetch("https://example.com", context="gallery") == "<html/>"
    assert post.call_args.kwargs["json"]["provider"] == "jina-reader"
    assert post.call_args.kwargs["timeout"] == 60.0

    route = f"https://www.facebook.com/GPfanscom/posts/{PHOTO_ID_1}"
    assert image_downloader._9router_fetch(
        route, context="facebook_photo_engagement", response_format="html", provider="jina-reader", timeout=20.0,
    ) == "<html/>"
    assert post.call_args.kwargs["json"] == {"url": route, "provider": "jina-reader", "format": "html"}
    assert post.call_args.kwargs["timeout"] == 20.0
    assert log_mock.call_count == 2
    assert log_mock.call_args_list[1].args[0] == "facebook_photo_engagement"


def test_positive_and_negative_cache_and_cross_client_reuse(monkeypatch):
    fake_redis = _FakeRedis()
    monkeypatch.setattr(svc, "_redis_client", lambda: fake_redis)

    secret = "jina_secret_should_not_persist"
    html = _compact_html_for(outer_comment=f"<!-- {secret} -->")
    fetch_mock = MagicMock(return_value=html)
    monkeypatch.setattr("app.services.image_downloader._9router_fetch", fetch_mock)

    r1 = fetch_photo_engagement("https://www.facebook.com/GPfanscom/photos", PHOTO_ID_1)
    r2 = fetch_photo_engagement("gpfanscom", PHOTO_ID_1)
    assert r1 == r2 == FacebookPhotoEngagement(post_url=CANONICAL_1, likes=77, comments=3, reactions=102)
    assert fetch_mock.call_count == 1

    cache_key = f"fb_photo_engagement:v1:gpfanscom:{PHOTO_ID_1}"
    lock_key = f"fb_photo_engagement:lock:v1:gpfanscom:{PHOTO_ID_1}"
    assert fake_redis.ttls[cache_key] == 3600
    assert lock_key not in fake_redis.store
    assert fake_redis.eval_calls == 1
    assert fake_redis.delete_calls == 0
    assert "<html" not in fake_redis.store[cache_key]
    assert secret not in fake_redis.store[cache_key]
    assert json.loads(fake_redis.store[cache_key]) == {
        "status": "ok", "post_url": CANONICAL_1, "likes": 77, "comments": 3, "reactions": 102,
    }

    # Corrupted cached data is treated as a cache miss and refetched cleanly.
    fake_redis.store[cache_key] = json.dumps({"status": "ok", "post_url": "https://evil.com/x", "likes": 1})
    assert fetch_photo_engagement("GPfanscom", PHOTO_ID_1) == r1
    assert fetch_mock.call_count == 2

    # Negative cache (15 minutes)
    neg_compact = '<html><body><pre id="studio-compact-reader-result">{"error": "Expected public Facebook payload not available"}</pre></body></html>'
    fetch_neg = MagicMock(return_value=neg_compact)
    monkeypatch.setattr("app.services.image_downloader._9router_fetch", fetch_neg)
    assert fetch_photo_engagement("GPfanscom", PHOTO_ID_2) is None
    assert fetch_photo_engagement("https://m.facebook.com/gpfanscom", PHOTO_ID_2) is None
    assert fetch_neg.call_count == svc._FETCH_ATTEMPTS
    neg_key = f"fb_photo_engagement:v1:gpfanscom:{PHOTO_ID_2}"
    assert fake_redis.ttls[neg_key] == 900
    assert json.loads(fake_redis.store[neg_key]) == {"status": "miss"}


def test_single_flight_claim_skips_without_polling_and_uses_token_lua_release(monkeypatch):
    fake_redis = _FakeRedis()
    monkeypatch.setattr(svc, "_redis_client", lambda: fake_redis)

    entered = threading.Event()
    release_fetch = threading.Event()
    calls = 0

    def slow_fetch(*args, **kwargs):
        nonlocal calls
        calls += 1
        entered.set()
        release_fetch.wait(timeout=2.0)
        return _compact_html_for()

    monkeypatch.setattr("app.services.image_downloader._9router_fetch", slow_fetch)
    t1_out: list[FacebookPhotoEngagement | None] = []
    t1 = threading.Thread(target=lambda: t1_out.append(fetch_photo_engagement("GPfanscom", PHOTO_ID_1)))
    t1.start()
    assert entered.wait(timeout=1.0)

    # Concurrent caller sees active claim -> skips immediately without polling or duplicate fetch.
    assert fetch_photo_engagement("gpfanscom", PHOTO_ID_1) is None
    assert calls == 1
    assert fake_redis.get_calls == 3  # 2 reads by t1 + 1 initial miss by concurrent caller (no polling)

    release_fetch.set()
    t1.join(timeout=2.0)
    expected = FacebookPhotoEngagement(post_url=CANONICAL_1, likes=77, comments=3, reactions=102)
    assert t1_out == [expected]
    # Retry after claim owner finishes hits shared cache without a second live request.
    assert fetch_photo_engagement("gpfanscom", PHOTO_ID_1) == expected
    assert calls == 1

    # Foreign claim blocks fetch; wrong token cannot delete foreign claim; no non-atomic delete fallback.
    lock_key = f"fb_photo_engagement:lock:v1:gpfanscom:{PHOTO_ID_2}"
    fake_redis.set(lock_key, "other-worker-token", ex=30)
    monkeypatch.setattr("app.services.image_downloader._9router_fetch", MagicMock(side_effect=AssertionError("no fetch")))
    assert fetch_photo_engagement("GPfanscom", PHOTO_ID_2) is None
    svc._release_claim(fake_redis, lock_key, "wrong-token")
    assert fake_redis.get(lock_key) == "other-worker-token"

    no_eval_client = SimpleNamespace(get=fake_redis.get, delete=MagicMock(side_effect=AssertionError("no delete fallback")))
    svc._release_claim(no_eval_client, lock_key, "other-worker-token")
    assert fake_redis.delete_calls == 0


def test_transient_fetch_errors_redis_errors_and_programming_errors(monkeypatch):
    fake_redis = _FakeRedis()
    monkeypatch.setattr(svc, "_redis_client", lambda: fake_redis)

    req = httpx.Request("POST", "https://router.example/v1/web/fetch")
    for exc in (
        httpx.ReadTimeout("timed out", request=req),
        httpx.HTTPStatusError("bad gateway", request=req, response=httpx.Response(502, request=req)),
        RuntimeError("timeout"),
    ):
        monkeypatch.setattr("app.services.image_downloader._9router_fetch", MagicMock(side_effect=exc))
        assert fetch_photo_engagement("GPfanscom", PHOTO_ID_1) is None
        assert fake_redis.store == {}

    # Programming bug is not swallowed as a transient transport failure.
    monkeypatch.setattr("app.services.image_downloader._9router_fetch", MagicMock(side_effect=TypeError("bad kwarg")))
    with pytest.raises(TypeError):
        fetch_photo_engagement("GPfanscom", PHOTO_ID_1)

    # Redis unavailability (ConnectionError / RedisError) still degrades safely to live fetch.
    monkeypatch.setattr(svc, "_redis_client", MagicMock(side_effect=RedisError("redis down")))
    monkeypatch.setattr("app.services.image_downloader._9router_fetch", MagicMock(return_value=_compact_html_for()))
    assert fetch_photo_engagement("GPfanscom", PHOTO_ID_1) == (
        FacebookPhotoEngagement(post_url=CANONICAL_1, likes=77, comments=3, reactions=102)
    )


def test_timeout_is_retried_once_and_other_errors_are_not(monkeypatch):
    monkeypatch.setattr(svc, "_redis_client", lambda: _FakeRedis())
    req = httpx.Request("POST", "https://router.example/v1/web/fetch")

    slow_then_ok = MagicMock(side_effect=[httpx.ReadTimeout("timed out", request=req), _compact_html_for()])
    monkeypatch.setattr("app.services.image_downloader._9router_fetch", slow_then_ok)
    assert fetch_photo_engagement("GPfanscom", PHOTO_ID_1).likes == 77
    assert slow_then_ok.call_count == 2

    always_slow = MagicMock(side_effect=httpx.ReadTimeout("timed out", request=req))
    monkeypatch.setattr("app.services.image_downloader._9router_fetch", always_slow)
    assert fetch_photo_engagement("GPfanscom", PHOTO_ID_1) is None
    assert always_slow.call_count == svc._FETCH_ATTEMPTS

    bad_gateway = MagicMock(
        side_effect=httpx.HTTPStatusError("bad gateway", request=req, response=httpx.Response(502, request=req)))
    monkeypatch.setattr("app.services.image_downloader._9router_fetch", bad_gateway)
    assert fetch_photo_engagement("GPfanscom", PHOTO_ID_1) is None
    assert bad_gateway.call_count == 1


def test_claim_outlives_all_fetch_attempts():
    assert svc._CLAIM_TTL_SECONDS > svc._FETCH_ATTEMPTS * svc._FETCH_TIMEOUT_SECONDS


def test_provider_balance_error_is_propagated_without_caching_a_miss(monkeypatch):
    from app.services.image_downloader import WebFetchBalanceUnavailable

    fake = _FakeRedis()
    monkeypatch.setattr(svc, "_redis_client", lambda: fake)
    monkeypatch.setattr("app.services.image_downloader._9router_fetch", MagicMock(
        side_effect=WebFetchBalanceUnavailable("HTTP 402 Payment Required"),
    ))
    with pytest.raises(WebFetchBalanceUnavailable):
        fetch_photo_engagement("GPfanscom", PHOTO_ID_1, fresh=True)
    assert fake.store == {}


def test_provider_unavailable_propagates_with_or_without_redis(monkeypatch):
    from app.services.image_downloader import WebFetchUnavailable

    fake = _FakeRedis()
    monkeypatch.setattr(svc, "_redis_client", lambda: fake)
    monkeypatch.setattr("app.services.image_downloader._9router_fetch", MagicMock(
        side_effect=WebFetchUnavailable("HTTP 400 web_fetch_no_credentials"),
    ))
    with pytest.raises(WebFetchUnavailable):
        fetch_photo_engagement("GPfanscom", PHOTO_ID_1, fresh=True)
    assert fake.store == {}

    # Redis down still propagates WebFetchUnavailable (e.g. 503) without caching or hiding outage
    monkeypatch.setattr(svc, "_redis_client", MagicMock(side_effect=RedisError("redis down")))
    monkeypatch.setattr("app.services.image_downloader._9router_fetch", MagicMock(
        side_effect=WebFetchUnavailable("HTTP 503 web_fetch_upstream_unavailable"),
    ))
    with pytest.raises(WebFetchUnavailable):
        fetch_photo_engagement("GPfanscom", PHOTO_ID_1, fresh=True)


def test_422_from_9router_fetch_retries_and_is_per_photo_miss(monkeypatch):
    from app.services import image_downloader

    fake = _FakeRedis()
    monkeypatch.setattr(svc, "_redis_client", lambda: fake)
    monkeypatch.setattr(
        "app.services.nine_router.get_nine_router_config",
        lambda: SimpleNamespace(base_url="https://router.example/v1", api_key="k"),
    )
    monkeypatch.setattr(image_downloader, "_redis", lambda: None)
    monkeypatch.setattr(image_downloader, "_log_fetch_event", MagicMock())
    req = httpx.Request("POST", "https://router.example/v1/web/fetch")
    post_422 = MagicMock(return_value=httpx.Response(422, json={"error": "Compact Facebook response unusable"}, request=req))
    monkeypatch.setattr(image_downloader.httpx, "post", post_422)

    assert fetch_photo_engagement("GPfanscom", PHOTO_ID_1, fresh=True) is None
    assert post_422.call_count == svc._FETCH_ATTEMPTS
    assert fake.store == {}


def _walled_post_html() -> str:
    return '<html><body><pre id="studio-compact-reader-result">{"error":"Expected public Facebook payload not available"}</pre></body></html>'


def _post_http_status_error(status_code: int) -> httpx.HTTPStatusError:
    req = httpx.Request("POST", "http://r")
    return httpx.HTTPStatusError("x", request=req, response=httpx.Response(status_code, request=req))


def test_walled_envelope_twice_then_valid_post_parses_engagement(monkeypatch):
    monkeypatch.setattr(svc, "_redis_client", lambda: _FakeRedis())
    fetch_mock = MagicMock(side_effect=[_walled_post_html(), _walled_post_html(), _compact_html_for()])
    monkeypatch.setattr("app.services.image_downloader._9router_fetch", fetch_mock)

    res = fetch_photo_engagement("GPfanscom", PHOTO_ID_1)
    assert res == FacebookPhotoEngagement(post_url=CANONICAL_1, likes=77, comments=3, reactions=102)
    assert fetch_mock.call_count == 3


def test_422_then_valid_post_parses_engagement(monkeypatch):
    monkeypatch.setattr(svc, "_redis_client", lambda: _FakeRedis())
    fetch_mock = MagicMock(side_effect=[_post_http_status_error(422), _compact_html_for()])
    monkeypatch.setattr("app.services.image_downloader._9router_fetch", fetch_mock)

    res = fetch_photo_engagement("GPfanscom", PHOTO_ID_1)
    assert res == FacebookPhotoEngagement(post_url=CANONICAL_1, likes=77, comments=3, reactions=102)
    assert fetch_mock.call_count == 2


def test_always_walled_post_returns_empty_after_five_calls(monkeypatch):
    fetch_mock = MagicMock(return_value=_walled_post_html())
    monkeypatch.setattr("app.services.image_downloader._9router_fetch", fetch_mock)

    assert svc._fetch_post_html(CANONICAL_1) == ""
    assert svc._FETCH_ATTEMPTS == 5
    assert fetch_mock.call_count == svc._FETCH_ATTEMPTS


def test_always_422_post_raises_after_five_calls(monkeypatch):
    fetch_mock = MagicMock(side_effect=_post_http_status_error(422))
    monkeypatch.setattr("app.services.image_downloader._9router_fetch", fetch_mock)

    with pytest.raises(httpx.HTTPStatusError):
        svc._fetch_post_html(CANONICAL_1)
    assert svc._FETCH_ATTEMPTS == 5
    assert fetch_mock.call_count == svc._FETCH_ATTEMPTS


def test_500_post_raises_immediately_without_retry(monkeypatch):
    fetch_mock = MagicMock(side_effect=_post_http_status_error(500))
    monkeypatch.setattr("app.services.image_downloader._9router_fetch", fetch_mock)

    with pytest.raises(httpx.HTTPStatusError):
        svc._fetch_post_html(CANONICAL_1)
    assert fetch_mock.call_count == 1
