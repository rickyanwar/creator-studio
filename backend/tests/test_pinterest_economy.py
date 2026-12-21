"""Regression tests for Pinterest grid compact fetch, avatar filtering, and 24 h rejection memory."""

from __future__ import annotations

import hashlib
import logging
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from PIL import Image, ImageDraw
import httpx
import pytest
from redis.exceptions import RedisError
from sqlalchemy import create_engine, event
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.models.gallery import GalleryImage
from app.models.pinterest_content_ideas import PinterestContentIdea
from app.models.pinterest_sources import PinterestSource
from app.models.publish_jobs import PublishJob
from app.models.target_fanpages import TargetFanpage
from app.services import ai_doubt, design_images, facebook_photo_compact, image_downloader, pinterest_source, vision_breaker
from app.services.image_downloader import (
    PINTEREST_GRID_FORMAT,
    PinCandidate,
    WebFetchBalanceUnavailable,
    WebFetchUnavailable,
    _dedup_key,
    fetch_board_pins,
    fetch_pin,
    fetch_profile_boards,
    search_pinterest_candidates,
)


@compiles(ARRAY, "sqlite")
@compiles(JSONB, "sqlite")
def _compile_pg_types_sqlite(type_, compiler, **kw):
    return "TEXT"


class FakeClockRedis:
    """In-memory Redis stub tracking MGET calls and TTL expiration."""

    def __init__(self):
        self.data: dict[str, str] = {}
        self.ttls: dict[str, int | None] = {}
        self.expires_at: dict[str, float | None] = {}
        self.now: float = 2_000_000.0
        self.mget_calls: list[list[str]] = []

    def advance(self, seconds: float) -> None:
        self.now += seconds

    def get(self, key: str) -> str | None:
        exp = self.expires_at.get(key)
        if exp is not None and self.now >= exp:
            self.data.pop(key, None)
            self.ttls.pop(key, None)
            self.expires_at.pop(key, None)
            return None
        return self.data.get(key)

    def mget(self, keys: list[str]) -> list[str | None]:
        self.mget_calls.append(list(keys))
        return [self.get(k) for k in keys]

    def set(self, key: str, value: str, ex: int | None = None, nx: bool = False) -> bool:
        if nx and self.get(key) is not None:
            return False
        self.data[key] = value
        self.ttls[key] = ex
        self.expires_at[key] = (self.now + ex) if ex is not None else None
        return True

    def exists(self, key: str) -> int:
        return 1 if self.get(key) is not None else 0


@pytest.fixture
def fake_redis(monkeypatch):
    r = FakeClockRedis()
    monkeypatch.setattr(image_downloader, "_redis", lambda: r)
    return r


@pytest.fixture
def pin_db():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    @event.listens_for(engine, "before_cursor_execute", retval=True)
    def _sqlite_now(_conn, _cursor, statement, parameters, _context, _many):
        return statement.replace("DEFAULT now()", "DEFAULT CURRENT_TIMESTAMP"), parameters

    for table in (
        TargetFanpage.__table__,
        GalleryImage.__table__,
        PinterestSource.__table__,
        PinterestContentIdea.__table__,
        PublishJob.__table__,
    ):
        table.create(engine, checkfirst=True)

    with Session(engine) as session:
        fp1 = TargetFanpage(
            id=1,
            name="F1 Archive",
            is_active=True,
            pinterest_enabled=True,
            pinterest_source_mode="both",
            pinterest_daily_count=5,
        )
        fp2 = TargetFanpage(
            id=2,
            name="MotoGP Archive",
            is_active=True,
            pinterest_enabled=True,
            pinterest_source_mode="both",
            pinterest_daily_count=5,
        )
        session.add_all([fp1, fp2])
        session.commit()
        yield session, fp1, fp2
    engine.dispose()


def _mock_router_http(monkeypatch, post_mock):
    monkeypatch.setattr(
        "app.services.nine_router.get_nine_router_config",
        lambda: SimpleNamespace(base_url="https://router.example/v1", api_key="test-key"),
    )
    monkeypatch.setattr(image_downloader, "_log_fetch_event", MagicMock())
    monkeypatch.setattr(image_downloader.httpx, "post", post_mock)


def _rejected_key(fanpage_id: int, image_url: str) -> str:
    digest = hashlib.sha256(_dedup_key(image_url).encode("utf-8")).hexdigest()
    return f"pinterest:rejected:v1:{fanpage_id}:{digest}"


# ── 1. Small format request, exact args, cache hit, non-jina provider, profile/pin unchanged ──


def test_small_format_used_first_with_exact_arguments_and_cache_hit(fake_redis, monkeypatch):
    board_url = "https://www.pinterest.com/f1fan/senna/"
    search_url = "https://www.pinterest.com/search/pins/?q=senna"
    payload_text = (
        "![Image 1: Manuel Kuski](https://i.pinimg.com/75x75_RS/2a/ce/4d/2ace4d.jpg)"
        "![Image 2: Pin](https://i.pinimg.com/236x/e7/9c/91/e79c91.jpg)"
    )

    post = MagicMock()
    post.return_value.status_code = 200
    post.return_value.json.return_value = {
        "content": {"text": payload_text},
        "usage": {"tokens": 985},
    }
    _mock_router_http(monkeypatch, post)
    monkeypatch.setattr(
        image_downloader,
        "get_settings",
        lambda: SimpleNamespace(gallery_fetch_provider="jina-reader", gallery_getty_browser_url=""),
    )

    with patch.object(image_downloader, "_9router_fetch_markdown", side_effect=AssertionError("must not fall back")) as md_mock:
        pins = fetch_board_pins(board_url, limit=10)
        # Cache hit makes zero upstream calls
        pins_cached = fetch_board_pins(board_url, limit=10)
        search_pins = search_pinterest_candidates(search_url, limit=10)
        search_cached = search_pinterest_candidates(search_url, limit=10)

    assert md_mock.call_count == 0
    assert post.call_count == 2
    assert post.call_args_list[0].kwargs["json"] == {
        "url": board_url,
        "provider": "jina-reader",
        "format": PINTEREST_GRID_FORMAT,
    }
    assert post.call_args_list[1].kwargs["json"] == {
        "url": search_url,
        "provider": "jina-reader",
        "format": PINTEREST_GRID_FORMAT,
    }
    expected = [PinCandidate(image_url="https://i.pinimg.com/originals/e7/9c/91/e79c91.jpg", description=None)]
    assert pins == expected
    assert pins_cached == expected
    assert search_pins == expected
    assert search_cached == expected


def test_grid_calls_9router_fetch_with_exact_kwargs_and_keeps_profile_pin_unchanged(fake_redis):
    board_url = "https://www.pinterest.com/f1fan/lotus/"
    profile_url = "https://www.pinterest.com/f1fan/"
    pin_url = "https://www.pinterest.com/pin/123456/"

    with patch.object(image_downloader, "_9router_fetch", return_value="![Pin](https://i.pinimg.com/474x/aa/bb/cc.jpg)") as fetch_mock, \
         patch.object(image_downloader, "_9router_fetch_markdown") as md_mock:
        pins = fetch_board_pins(board_url, limit=5)

    assert len(pins) == 1
    assert md_mock.call_count == 0
    fetch_mock.assert_called_once_with(
        board_url,
        context="pinterest_board",
        response_format=PINTEREST_GRID_FORMAT,
        provider="jina-reader",
    )

    with patch.object(image_downloader, "_9router_fetch_markdown", side_effect=[
        "[![img] ## Senna , 120 Pins , 2y](https://www.pinterest.com/f1fan/senna/)",
        "![Pin](https://i.pinimg.com/736x/dd/ee/ff.jpg)\nAyrton Senna at Monaco in 1988",
    ]) as md_mock:
        boards = fetch_profile_boards(profile_url)
        pin = fetch_pin(pin_url)

    assert boards == ["https://www.pinterest.com/f1fan/senna/"]
    assert pin == PinCandidate(
        image_url="https://i.pinimg.com/originals/dd/ee/ff.jpg",
        description="Ayrton Senna at Monaco in 1988",
    )
    assert md_mock.call_args_list[0].args == (profile_url,)
    assert md_mock.call_args_list[0].kwargs == {"context": "pinterest_profile"}
    assert md_mock.call_args_list[1].args == (pin_url,)
    assert md_mock.call_args_list[1].kwargs == {"context": "pinterest_pin"}


def test_non_jina_provider_skips_small_request_and_uses_plain_markdown(fake_redis, monkeypatch):
    board_url = "https://www.pinterest.com/f1fan/non-jina/"
    monkeypatch.setattr(
        image_downloader,
        "get_settings",
        lambda: SimpleNamespace(gallery_fetch_provider="firecrawl", gallery_getty_browser_url=""),
    )

    with patch.object(image_downloader, "_9router_fetch", side_effect=AssertionError("must skip compact")) as compact_mock, \
         patch.object(image_downloader, "_9router_fetch_markdown", return_value="![Pin](https://i.pinimg.com/564x/11/22/33.jpg)") as md_mock:
        pins = fetch_board_pins(board_url, limit=10)

    assert compact_mock.call_count == 0
    md_mock.assert_called_once_with(board_url, context="pinterest_board")
    assert pins == [PinCandidate(image_url="https://i.pinimg.com/originals/11/22/33.jpg")]


# ── 2. Fallback cases (exactly one plain markdown call) & non-fallback errors ──


@pytest.mark.parametrize(
    "compact_exc_or_text",
    [
        WebFetchUnavailable("HTTP 400 web_fetch_unsupported_format"),
        httpx.HTTPStatusError(
            "bad request",
            request=httpx.Request("POST", "https://router.example/v1/web/fetch"),
            response=httpx.Response(400),
        ),
        httpx.HTTPStatusError(
            "no images",
            request=httpx.Request("POST", "https://router.example/v1/web/fetch"),
            response=httpx.Response(422),
        ),
        "Title: Board\nNo images here",
        "![Avatar](https://i.pinimg.com/75x75_RS/aa/bb/cc.jpg)",
    ],
)
def test_fallback_cases_make_exactly_one_plain_markdown_call(fake_redis, compact_exc_or_text):
    board_url = "https://www.pinterest.com/f1fan/fallback/"

    def _compact_side_effect(*args, **kwargs):
        if isinstance(compact_exc_or_text, Exception):
            raise compact_exc_or_text
        return compact_exc_or_text

    plain_md = "![Pin](https://i.pinimg.com/736x/99/88/77.jpg)"
    with patch.object(image_downloader, "_9router_fetch", side_effect=_compact_side_effect) as compact_mock, \
         patch.object(image_downloader, "_9router_fetch_markdown", return_value=plain_md) as md_mock:
        pins = fetch_board_pins(board_url, limit=10)

    assert compact_mock.call_count == 1
    md_mock.assert_called_once_with(board_url, context="pinterest_board")
    assert pins == [PinCandidate(image_url="https://i.pinimg.com/originals/99/88/77.jpg")]
    assert len(fake_redis.data) == 1


@pytest.mark.parametrize(
    "status_code, body",
    [
        (400, {"error": "Unsupported format for jina-reader"}),
        (400, {"error": "Invalid Pinterest board URL"}),
        (422, {"error": "No images on page"}),
    ],
)
def test_http_400_unsupported_and_422_via_httpx_fall_back_once(fake_redis, monkeypatch, status_code, body):
    board_url = "https://www.pinterest.com/f1fan/http-fallback/"
    req = httpx.Request("POST", "https://router.example/v1/web/fetch")
    resp_err = httpx.Response(status_code, json=body, request=req)
    resp_ok = httpx.Response(
        200,
        json={"content": {"text": "![Pin](https://i.pinimg.com/236x/ab/cd/ef.jpg)"}, "usage": {"tokens": 500}},
        request=req,
    )
    post = MagicMock(side_effect=[resp_err, resp_ok])
    _mock_router_http(monkeypatch, post)
    monkeypatch.setattr(
        image_downloader,
        "get_settings",
        lambda: SimpleNamespace(gallery_fetch_provider="jina-reader", gallery_getty_browser_url=""),
    )

    pins = fetch_board_pins(board_url, limit=10)
    assert post.call_count == 2
    assert post.call_args_list[0].kwargs["json"]["format"] == PINTEREST_GRID_FORMAT
    assert "format" not in post.call_args_list[1].kwargs["json"]
    assert pins == [PinCandidate(image_url="https://i.pinimg.com/originals/ab/cd/ef.jpg")]


def test_fallback_plain_markdown_still_applies_bot_challenge_and_empty_rules(fake_redis):
    board_url = "https://www.pinterest.com/f1fan/challenge-fallback/"
    with patch.object(image_downloader, "_9router_fetch", return_value=""), \
         patch.object(image_downloader, "_9router_fetch_markdown", return_value="Title: Just a moment...\nPerforming security verification"):
        assert fetch_board_pins(board_url, limit=10) == []
    assert fake_redis.data == {}

    with patch.object(image_downloader, "_9router_fetch", return_value=""), \
         patch.object(image_downloader, "_9router_fetch_markdown", return_value="Title: Pinterest\nNo pins found"):
        assert fetch_board_pins(board_url, limit=10) == []
    assert list(fake_redis.ttls.values()) == [15 * 60]


@pytest.mark.parametrize(
    "exc",
    [
        WebFetchBalanceUnavailable("HTTP 402 Payment Required: jina-reader balance unavailable"),
        WebFetchUnavailable("HTTP 401 web_fetch_unauthorized"),
        WebFetchUnavailable("HTTP 403 web_fetch_forbidden"),
        WebFetchUnavailable("HTTP 429 web_fetch_rate_limited"),
        WebFetchUnavailable("HTTP 503 web_fetch_upstream_unavailable"),
        httpx.ReadTimeout("timed out"),
        httpx.HTTPStatusError(
            "server error",
            request=httpx.Request("POST", "https://router.example/v1/web/fetch"),
            response=httpx.Response(502),
        ),
    ],
)
def test_non_fallback_errors_make_no_second_call_and_cache_nothing(fake_redis, exc):
    board_url = "https://www.pinterest.com/f1fan/hard-error/"
    with patch.object(image_downloader, "_9router_fetch", side_effect=exc) as compact_mock, \
         patch.object(image_downloader, "_9router_fetch_markdown", side_effect=AssertionError("must not fall back")) as md_mock:
        with pytest.raises(type(exc)):
            fetch_board_pins(board_url, limit=10)

    assert compact_mock.call_count == 1
    assert md_mock.call_count == 0
    assert fake_redis.data == {}


@pytest.mark.parametrize("status_code", [402, 429, 500, 503])
def test_http_402_429_5xx_via_httpx_make_no_second_call_and_cache_nothing(fake_redis, monkeypatch, status_code):
    board_url = "https://www.pinterest.com/f1fan/http-outage/"
    req = httpx.Request("POST", "https://router.example/v1/web/fetch")
    resp = httpx.Response(status_code, json={"error": "unavailable"}, request=req)
    post = MagicMock(return_value=resp)
    _mock_router_http(monkeypatch, post)
    monkeypatch.setattr(
        image_downloader,
        "get_settings",
        lambda: SimpleNamespace(gallery_fetch_provider="jina-reader", gallery_getty_browser_url=""),
    )

    with pytest.raises(WebFetchUnavailable):
        fetch_board_pins(board_url, limit=10)

    assert post.call_count == 1
    # Only balance cooldown key (for 402) may exist; no pinterest:parsed cache entry.
    assert not any(k.startswith("pinterest:parsed:") for k in fake_redis.data)


# ── 3. Avatar filtering & Facebook compact invariance ──


def test_avatars_skipped_and_normal_pins_kept_in_grid_parser(fake_redis):
    board_url = "https://www.pinterest.com/f1fan/avatars/"
    md = "\n".join([
        "![Avatar 30](https://i.pinimg.com/30x30/11/22/33/avatar30.jpg)",
        "![Avatar 60](https://i.pinimg.com/60x60/11/22/33/avatar60.jpg)",
        "![Avatar 75](https://i.pinimg.com/75x75_RS/2a/ce/4d/2ace4d.jpg)",
        "![Avatar 140](https://i.pinimg.com/140x140_RS/aa/bb/cc/avatar140.jpg)",
        "![Pin 236](https://i.pinimg.com/236x/e7/9c/91/p236.jpg)",
        "![Pin 474](https://i.pinimg.com/474x/e7/9c/91/p474.jpg)",
        "![Pin 564](https://i.pinimg.com/564x/e7/9c/91/p564.jpg)",
        "![Pin 736](https://i.pinimg.com/736x/e7/9c/91/p736.jpg)",
        "![Pin orig](https://i.pinimg.com/originals/e7/9c/91/porig.jpg)",
    ])

    with patch.object(image_downloader, "_9router_fetch", return_value=md):
        pins = fetch_board_pins(board_url, limit=20)

    assert [p.image_url for p in pins] == [
        "https://i.pinimg.com/originals/e7/9c/91/p236.jpg",
        "https://i.pinimg.com/originals/e7/9c/91/p474.jpg",
        "https://i.pinimg.com/originals/e7/9c/91/p564.jpg",
        "https://i.pinimg.com/originals/e7/9c/91/p736.jpg",
        "https://i.pinimg.com/originals/e7/9c/91/porig.jpg",
    ]


def test_facebook_compact_formats_and_behavior_unchanged(monkeypatch, caplog):
    assert PINTEREST_GRID_FORMAT not in facebook_photo_compact.COMPACT_FORMATS
    assert facebook_photo_compact.COMPACT_FORMATS == frozenset({"facebook-compact-post", "facebook-compact-grid"})

    body_text = '<pre id="studio-compact-reader-result">{"ok": true}</pre>'
    post = MagicMock()
    post.return_value.status_code = 200
    post.return_value.json.return_value = {"content": {"text": body_text}, "usage": {"tokens": 1200}}
    _mock_router_http(monkeypatch, post)
    monkeypatch.setattr(image_downloader, "_redis", lambda: None)

    with caplog.at_level(logging.INFO, logger=image_downloader.logger.name):
        out = image_downloader._9router_fetch(
            "https://www.facebook.com/GPfanscom/photos",
            context="facebook_photo_source",
            provider="jina-reader",
            response_format="facebook-compact-grid",
        )
    assert out == body_text
    assert any("tokens=1200" in rec.getMessage() for rec in caplog.records)


# ── 4. 24 h per-fanpage rejection memory ──


def _mock_rejection_build(monkeypatch, *, reject_step: str = "watermark"):
    item = SimpleNamespace(
        local_path="/tmp/fake_rejected_pin.jpg",
        source_url="https://i.pinimg.com/originals/bad_pin.jpg?foo=1",
        filename="bad_pin.jpg",
        width=800,
        height=800,
        label=None,
    )
    monkeypatch.setattr(image_downloader, "_fetch_and_store", lambda *a, **k: [item])
    monkeypatch.setattr("app.services.pinterest_source.Path.read_bytes", lambda self: b"fakebytes")
    monkeypatch.setattr("app.services.pinterest_source.Path.unlink", lambda self, missing_ok=True: None)
    monkeypatch.setattr("app.services.design_images._is_low_quality_photo", lambda b: reject_step == "pixel")
    monkeypatch.setattr(
        "app.services.photo_orientation.make_upright",
        lambda p: None if reject_step == "upright" else (800, 800),
    )
    monkeypatch.setattr("app.services.design_images.vision_has_watermark", lambda b: reject_step == "watermark")
    monkeypatch.setattr("app.services.design_images.vision_check_photo_quality", lambda b: reject_step != "quality")
    monkeypatch.setattr(
        "app.services.design_images.vision_identify_pin_subject",
        lambda *a, **k: {"identified": reject_step != "identify", "title": "T", "description": "D"},
    )
    monkeypatch.setattr(vision_breaker, "is_open", lambda: False)


@pytest.mark.parametrize("reject_step", ["pixel", "upright", "watermark", "quality", "identify"])
def test_build_idea_reject_stores_24h_per_fanpage_key(pin_db, fake_redis, monkeypatch, reject_step):
    db, fp1, _fp2 = pin_db
    _mock_rejection_build(monkeypatch, reject_step=reject_step)

    cand = PinCandidate(image_url="https://i.pinimg.com/originals/bad_pin.jpg?sig=abc")
    res = pinterest_source.build_idea_from_candidate(db, fp1, cand, "curated")

    assert res is None
    key = _rejected_key(fp1.id, cand.image_url)
    assert fake_redis.data.get(key) == "1"
    assert fake_redis.ttls.get(key) == 86400


def test_rejected_pin_skipped_for_same_fanpage_not_other_and_expires_after_24h(pin_db, fake_redis, monkeypatch):
    db, fp1, fp2 = pin_db
    _mock_rejection_build(monkeypatch, reject_step="watermark")

    bad_url = "https://i.pinimg.com/originals/bad_001.jpg"
    good_url = "https://i.pinimg.com/originals/good_002.jpg"

    assert pinterest_source.build_idea_from_candidate(db, fp1, PinCandidate(image_url=bad_url + "?v=1"), "curated") is None

    # All four paths skip bad_url for fp1 using one MGET per candidate list:
    # 1) search (ai_keyword)
    search_md = (
        f"![Bad](https://i.pinimg.com/236x/bad_001.jpg?v=99)\n"
        f"![Good](https://i.pinimg.com/236x/good_002.jpg)"
    )
    fake_redis.mget_calls.clear()
    with patch("app.services.news_copywriter.generate_pinterest_search_keyword", return_value="Senna"), \
         patch.object(image_downloader, "_9router_fetch", return_value=search_md):
        got_search = pinterest_source.collect_new_candidates(db, fp1, "ai_keyword", limit=6)
    assert [c.image_url for c, _st, _ref in got_search] == [good_url]
    assert len(fake_redis.mget_calls) == 1

    # 2) board
    board_url = "https://www.pinterest.com/f1fan/board/"
    db.add(PinterestSource(fanpage_id=fp1.id, source_url=board_url, is_active=True))
    db.commit()
    fake_redis.mget_calls.clear()
    with patch.object(image_downloader, "_9router_fetch", return_value=search_md):
        got_board = pinterest_source.collect_new_candidates(db, fp1, "curated", limit=6)
    assert [c.image_url for c, _st, _ref in got_board] == [good_url]
    assert len(fake_redis.mget_calls) == 1

    # 3) profile (2 boards: board1 has only bad_url -> skipped; board2 has good_url -> 1 MGET per board)
    db.query(PinterestSource).delete()
    profile_url = "https://www.pinterest.com/f1collector/"
    b1_url = "https://www.pinterest.com/f1collector/b1/"
    b2_url = "https://www.pinterest.com/f1collector/b2/"
    db.add(PinterestSource(fanpage_id=fp1.id, source_url=profile_url, is_active=True))
    db.commit()
    prof_md = (
        f"[![img] ## B1 , 10 Pins , 1y]({b1_url})\n"
        f"[![img] ## B2 , 10 Pins , 1y]({b2_url})"
    )

    def _prof_fetch(url, **kw):
        if url == profile_url:
            return prof_md
        if url == b1_url:
            return "![Bad](https://i.pinimg.com/236x/bad_001.jpg)"
        if url == b2_url:
            return "![Good](https://i.pinimg.com/236x/good_002.jpg)"
        return ""

    fake_redis.mget_calls.clear()
    with patch.object(image_downloader, "_9router_fetch", side_effect=_prof_fetch):
        got_profile = pinterest_source.collect_new_candidates(db, fp1, "curated", limit=6)
    assert [c.image_url for c, _st, _ref in got_profile] == [good_url]
    assert len(fake_redis.mget_calls) == 2

    # 4) pin
    db.query(PinterestSource).delete()
    pin_url = "https://www.pinterest.com/pin/444555/"
    db.add(PinterestSource(fanpage_id=fp1.id, source_url=pin_url, is_active=True))
    db.commit()
    fake_redis.mget_calls.clear()
    with patch.object(image_downloader, "_9router_fetch", return_value="![Pin](https://i.pinimg.com/736x/bad_001.jpg)"):
        got_pin = pinterest_source.collect_new_candidates(db, fp1, "curated", limit=6)
    assert got_pin == []
    assert len(fake_redis.mget_calls) == 1

    # Different fanpage (fp2) does NOT skip bad_url!
    db.add(PinterestSource(fanpage_id=fp2.id, source_url=board_url, is_active=True))
    db.commit()
    with patch.object(image_downloader, "_9router_fetch", return_value=search_md):
        got_fp2 = pinterest_source.collect_new_candidates(db, fp2, "curated", limit=6)
    assert [c.image_url for c, _st, _ref in got_fp2] == [bad_url + "?v=99", good_url]

    # Still skipped at 23h59m59s, eligible again after 24h
    fake_redis.advance(86399)
    with patch.object(image_downloader, "_9router_fetch", side_effect=AssertionError("cached")):
        assert pinterest_source.collect_new_candidates(db, fp1, "curated", limit=6) == []

    fake_redis.advance(2)
    with patch.object(image_downloader, "_9router_fetch", return_value="![Pin](https://i.pinimg.com/736x/bad_001.jpg)"):
        got_expired = pinterest_source.collect_new_candidates(db, fp1, "curated", limit=6)
    assert [c.image_url for c, _st, _ref in got_expired] == [bad_url]


def test_not_stored_for_download_failure_integrity_error_or_open_breaker(pin_db, fake_redis, monkeypatch):
    db, fp1, _fp2 = pin_db
    cand = PinCandidate(image_url="https://i.pinimg.com/originals/transient.jpg")

    # 1) Download failure
    monkeypatch.setattr(image_downloader, "_fetch_and_store", lambda *a, **k: [])
    assert pinterest_source.build_idea_from_candidate(db, fp1, cand, "curated") is None
    assert fake_redis.data == {}

    # 2) IntegrityError on commit
    _mock_rejection_build(monkeypatch, reject_step="none")
    monkeypatch.setattr(db, "commit", MagicMock(side_effect=IntegrityError("dup", {}, None)))
    assert pinterest_source.build_idea_from_candidate(db, fp1, cand, "curated") is None
    db.rollback()
    assert fake_redis.data == {}

    # 3) Open vision breaker: _reject still returns None, nothing stored in Redis
    _mock_rejection_build(monkeypatch, reject_step="pixel")
    monkeypatch.setattr(vision_breaker, "is_open", lambda: True)
    assert pinterest_source.build_idea_from_candidate(db, fp1, cand, "curated") is None
    assert fake_redis.data == {}


def _crisp_test_image(tmp_path, name: str = "pin.jpg"):
    """Write a sharp 500x500 checkerboard JPEG that passes _is_low_quality_photo."""
    img = Image.new("RGB", (500, 500), (240, 240, 240))
    draw = ImageDraw.Draw(img)
    for x in range(0, 500, 25):
        for y in range(0, 500, 25):
            if ((x // 25) + (y // 25)) % 2 == 0:
                draw.rectangle((x, y, x + 23, y + 23), fill=(20, 30, 40))
    path = tmp_path / name
    img.save(path, "JPEG", quality=95)
    return path


def _setup_real_vision_pipeline(monkeypatch, tmp_path, fake_redis, *, candidate_url: str):
    path = _crisp_test_image(tmp_path)
    item = SimpleNamespace(
        local_path=str(path),
        source_url=candidate_url,
        filename=path.name,
        width=500,
        height=500,
        label=None,
    )
    monkeypatch.setattr(image_downloader, "_fetch_and_store", lambda *a, **k: [item])
    monkeypatch.setattr(vision_breaker, "_redis", lambda: fake_redis)
    monkeypatch.setattr("app.services.vision_cache.get_cached", lambda *a, **k: None)
    monkeypatch.setattr("app.services.vision_cache.put_cached", lambda *a, **k: None)
    monkeypatch.setattr("app.services.ai_caption.log_ai_copy_event", lambda **k: None)
    return path


def test_ai_doubt_track_reset_and_nesting():
    # Outside any track() context, note_failure() is a safe no-op.
    ai_doubt.note_failure()

    with ai_doubt.track() as outer:
        assert outer.failed is False
        with ai_doubt.track() as inner:
            assert inner.failed is False
            ai_doubt.note_failure()
            assert inner.failed is True
            assert outer.failed is False
        assert outer.failed is False
        ai_doubt.note_failure()
        assert outer.failed is True
        with ai_doubt.track() as nested_clean:
            assert nested_clean.failed is False
        assert outer.failed is True

    # Reset after normal exit: outside tracker must not leak to next track().
    with pytest.raises(RuntimeError, match="boom"):
        with ai_doubt.track() as err_tracker:
            ai_doubt.note_failure()
            assert err_tracker.failed is True
            raise RuntimeError("boom")

    ai_doubt.note_failure()
    with ai_doubt.track() as fresh:
        assert fresh.failed is False


@pytest.mark.parametrize(
    "case",
    [
        "upright_timeout",
        "upright_429",
        "upright_no_json",
        "watermark_timeout",
        "watermark_429",
        "watermark_no_json",
        "watermark_non_bool",
        "quality_timeout",
        "quality_429",
        "quality_no_json",
        "desc_timeout",
        "desc_429",
        "desc_no_json",
        "identify_timeout",
        "identify_429",
        "identify_no_json",
        "twice_zero_providers",
        "twice_one_provider",
    ],
)
def test_real_vision_failures_skip_pin_without_storing_24h_rejection(
    pin_db, fake_redis, monkeypatch, tmp_path, case
):
    from app.services import chatgpt_chain

    db, fp1, _fp2 = pin_db
    cand_url = f"https://i.pinimg.com/originals/{case}.jpg"
    path = _setup_real_vision_pipeline(monkeypatch, tmp_path, fake_redis, candidate_url=cand_url)
    description = "Senna at Monaco 1988" if case.startswith("desc_") else None
    if case.startswith("twice_"):
        fp1.pinterest_chatgpt_identify = True
        db.commit()

    def _vision_side_effect(content, *, max_tokens=1500, context="vision", **kw):
        if context == "photo_orientation":
            if case == "upright_timeout":
                raise httpx.ReadTimeout("vision timeout")
            if case == "upright_429":
                raise RuntimeError("HTTP 429 rate limited")
            if case == "upright_no_json":
                return "cannot tell right now"
            return '{"upright": "A", "reason": "sharp grid"}'
        if context == "vision_has_watermark":
            if case == "watermark_timeout":
                raise httpx.ReadTimeout("vision timeout")
            if case == "watermark_429":
                raise RuntimeError("HTTP 429 rate limited")
            if case == "watermark_no_json":
                return "no json here"
            if case == "watermark_non_bool":
                return '{"has_watermark": "false"}'
            return '{"has_watermark": false}'
        if context == "vision_check_photo_quality":
            if case == "quality_timeout":
                raise httpx.ReadTimeout("vision timeout")
            if case == "quality_429":
                raise RuntimeError("HTTP 429 rate limited")
            if case == "quality_no_json":
                return "quality unknown"
            return '{"detail_score": 8, "good_quality": true, "reason": "sharp"}'
        if context == "vision_check_pin_description":
            if case == "desc_timeout":
                raise httpx.ReadTimeout("vision timeout")
            if case == "desc_429":
                raise RuntimeError("HTTP 429 rate limited")
            if case == "desc_no_json":
                return "not json"
            return '{"valid": true, "title": "Senna", "description": "Senna at Monaco."}'
        if context == "vision_identify_pin_subject":
            if case == "identify_timeout":
                raise httpx.ReadTimeout("vision timeout")
            if case == "identify_429":
                raise RuntimeError("HTTP 429 rate limited")
            if case == "identify_no_json":
                return "not json"
        raise AssertionError(f"Unexpected vision context: {context}")

    monkeypatch.setattr(design_images, "_vision_chat", _vision_side_effect)

    if case == "twice_zero_providers":
        monkeypatch.setattr(chatgpt_chain, "_ask_chatgpt", MagicMock(side_effect=RuntimeError("timeout")))
        monkeypatch.setattr(chatgpt_chain, "_ask_agy", MagicMock(side_effect=RuntimeError("429")))
        monkeypatch.setattr(chatgpt_chain, "_ask_codex", MagicMock(side_effect=RuntimeError("503")))
    elif case == "twice_one_provider":
        monkeypatch.setattr(
            chatgpt_chain,
            "_ask_chatgpt",
            lambda *a, **k: '{"identified": true, "person": "Ayrton Senna", "vehicle": "McLaren MP4/4", "confidence": 95}',
        )
        monkeypatch.setattr(chatgpt_chain, "_ask_agy", MagicMock(side_effect=RuntimeError("timeout")))
        monkeypatch.setattr(chatgpt_chain, "_ask_codex", MagicMock(side_effect=RuntimeError("429")))

    cand = PinCandidate(image_url=cand_url, description=description)
    res = pinterest_source.build_idea_from_candidate(db, fp1, cand, "curated")

    assert res is None
    assert not path.exists()
    assert not any(k.startswith("pinterest:rejected:") for k in fake_redis.data)


@pytest.mark.parametrize(
    "case",
    [
        "upright_null",
        "watermark_true",
        "quality_false",
        "desc_invalid",
        "identify_false",
        "twice_cannot_name",
        "twice_disagree",
    ],
)
def test_real_negative_vision_answers_store_24h_rejection(
    pin_db, fake_redis, monkeypatch, tmp_path, case
):
    from app.services import chatgpt_chain

    db, fp1, _fp2 = pin_db
    cand_url = f"https://i.pinimg.com/originals/neg_{case}.jpg"
    path = _setup_real_vision_pipeline(monkeypatch, tmp_path, fake_redis, candidate_url=cand_url)
    description = "Wrong driver claim" if case == "desc_invalid" else None
    if case.startswith("twice_"):
        fp1.pinterest_chatgpt_identify = True
        db.commit()

    def _vision_side_effect(content, *, max_tokens=1500, context="vision", **kw):
        if context == "photo_orientation":
            if case == "upright_null":
                return '{"upright": null, "reason": "nothing indicates up"}'
            return '{"upright": "A", "reason": "upright"}'
        if context == "vision_has_watermark":
            if case == "watermark_true":
                return '{"has_watermark": true}'
            return '{"has_watermark": false}'
        if context == "vision_check_photo_quality":
            if case == "quality_false":
                return '{"detail_score": 3, "good_quality": false, "reason": "upscaled artifacts"}'
            return '{"detail_score": 8, "good_quality": true, "reason": "sharp"}'
        if context == "vision_check_pin_description":
            return '{"valid": false, "title": "", "description": ""}'
        if context == "vision_identify_pin_subject":
            return '{"identified": false, "title": "", "description": ""}'
        raise AssertionError(f"Unexpected vision context: {context}")

    monkeypatch.setattr(design_images, "_vision_chat", _vision_side_effect)

    if case == "twice_cannot_name":
        monkeypatch.setattr(chatgpt_chain, "_ask_chatgpt", lambda *a, **k: '{"identified": false, "confidence": 10}')
        monkeypatch.setattr(chatgpt_chain, "_ask_agy", MagicMock(side_effect=AssertionError("stops after unidentifiable")))
        monkeypatch.setattr(chatgpt_chain, "_ask_codex", MagicMock(side_effect=AssertionError("stops after unidentifiable")))
    elif case == "twice_disagree":
        monkeypatch.setattr(
            chatgpt_chain,
            "_ask_chatgpt",
            lambda *a, **k: '{"identified": true, "person": "Ayrton Senna", "vehicle": "Lotus 98T", "confidence": 95}',
        )
        monkeypatch.setattr(
            chatgpt_chain,
            "_ask_agy",
            lambda *a, **k: '{"identified": true, "person": "Alain Prost", "vehicle": "McLaren MP4/4", "confidence": 95}',
        )

    cand = PinCandidate(image_url=cand_url, description=description)
    res = pinterest_source.build_idea_from_candidate(db, fp1, cand, "curated")

    assert res is None
    assert not path.exists()
    key = _rejected_key(fp1.id, cand_url)
    assert fake_redis.data.get(key) == "1"
    assert fake_redis.ttls.get(key) == 86400


def test_rejected_pin_memory_safe_when_redis_missing_or_failing(pin_db, monkeypatch):
    db, fp1, _fp2 = pin_db
    _mock_rejection_build(monkeypatch, reject_step="watermark")
    cand = PinCandidate(image_url="https://i.pinimg.com/originals/redis_fail.jpg")
    board_url = "https://www.pinterest.com/f1fan/redis-fail/"
    db.add(PinterestSource(fanpage_id=fp1.id, source_url=board_url, is_active=True))
    db.commit()

    # Redis None
    monkeypatch.setattr(image_downloader, "_redis", lambda: None)
    assert pinterest_source.build_idea_from_candidate(db, fp1, cand, "curated") is None
    with patch.object(image_downloader, "_9router_fetch", return_value="![Pin](https://i.pinimg.com/236x/redis_fail.jpg)"):
        got = pinterest_source.collect_new_candidates(db, fp1, "curated", limit=6)
    assert [c.image_url for c, _st, _ref in got] == ["https://i.pinimg.com/originals/redis_fail.jpg"]

    # Redis raising RedisError on get/mget/set
    class _FailingRedis:
        def get(self, key):
            raise RedisError("read down")

        def mget(self, keys):
            raise RedisError("mget down")

        def set(self, key, value, ex=None):
            raise RedisError("write down")

    monkeypatch.setattr(image_downloader, "_redis", lambda: _FailingRedis())
    assert pinterest_source.build_idea_from_candidate(db, fp1, cand, "curated") is None
    with patch.object(image_downloader, "_9router_fetch", return_value="![Pin](https://i.pinimg.com/236x/redis_fail.jpg)"):
        got2 = pinterest_source.collect_new_candidates(db, fp1, "curated", limit=6)
    assert [c.image_url for c, _st, _ref in got2] == ["https://i.pinimg.com/originals/redis_fail.jpg"]
