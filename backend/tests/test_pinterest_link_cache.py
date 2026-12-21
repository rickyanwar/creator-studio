"""Regression tests for Mode 5 Pinterest parsed link cache and sweep-scoped attempts."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from redis.exceptions import RedisError
from sqlalchemy import create_engine, event
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.models.gallery import GalleryImage
from app.models.pinterest_content_ideas import PinterestContentIdea
from app.models.pinterest_sources import PinterestSource
from app.models.publish_jobs import PublishJob
from app.models.target_fanpages import TargetFanpage
from app.services import image_downloader, pinterest_source
from app.services.image_downloader import (
    PinCandidate,
    WebFetchUnavailable,
    fetch_board_pins,
    fetch_pin,
    fetch_profile_boards,
    search_pinterest_candidates,
)
from app.tasks import pinterest as pinterest_task


@compiles(ARRAY, "sqlite")
@compiles(JSONB, "sqlite")
def _compile_pg_types_sqlite(type_, compiler, **kw):
    return "TEXT"


class FakeClockRedis:
    """In-memory Redis stub with controllable monotonic clock for TTL expiry tests."""

    def __init__(self):
        self.data: dict[str, str] = {}
        self.ttls: dict[str, int | None] = {}
        self.expires_at: dict[str, float | None] = {}
        self.now: float = 1_000_000.0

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
        return [self.get(k) for k in keys]

    def set(self, key: str, value: str, ex: int | None = None, nx: bool = False) -> bool:
        if nx and self.get(key) is not None:
            return False
        self.data[key] = value
        self.ttls[key] = ex
        self.expires_at[key] = (self.now + ex) if ex is not None else None
        return True

    def delete(self, *keys: str) -> None:
        for k in keys:
            self.data.pop(k, None)
            self.ttls.pop(k, None)
            self.expires_at.pop(k, None)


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
        fp = TargetFanpage(
            id=1,
            name="F1 Archive",
            is_active=True,
            pinterest_enabled=True,
            pinterest_source_mode="both",
            pinterest_daily_count=5,
        )
        session.add(fp)
        session.commit()
        yield session, fp
    engine.dispose()


def _board_markdown(count: int, prefix: str = "pin") -> str:
    lines = ["# Board Title"]
    for i in range(1, count + 1):
        lines.append(f"![Image {i}: Pin](https://i.pinimg.com/236x/{prefix}_{i:03d}.jpg)")
    return "\n".join(lines)


def _profile_markdown(boards: list[str]) -> str:
    return "\n".join(
        f"[![img] ## Board {i} , {100 + i} Pins , 2y]({url})"
        for i, url in enumerate(boards, start=1)
    )


def _add_used_pinterest_images(db: Session, urls: list[str]) -> None:
    for idx, url in enumerate(urls):
        db.add(
            GalleryImage(
                keyword=f"used-{idx}",
                source_image_url=url,
                local_path=f"/tmp/used_{idx}.jpg",
                public_url=f"/gallery/pinterest/used_{idx}.jpg",
                width=800,
                height=800,
                source_engine="pinterest",
            )
        )
    db.commit()


# ── 1. Board / search cache: single upstream, 100-cap parsing, slices, TTLs ──


def test_repeated_board_hits_cache_single_upstream_and_stores_parsed_only(fake_redis):
    board_url = "https://www.pinterest.com/f1fan/classic-cars/"
    raw_html_marker = "RAW_BOARD_HEADER_DO_NOT_CACHE"
    md = raw_html_marker + "\n" + _board_markdown(17, prefix="b1")
    calls = []

    def _fake_fetch(url, context="unknown", **kw):
        calls.append((url, context))
        return md

    with patch.object(image_downloader, "_9router_fetch", side_effect=_fake_fetch):
        first = fetch_board_pins(board_url, limit=10)
        second = fetch_board_pins(board_url, limit=10)
        third = fetch_board_pins(board_url, limit=17)
        zero = fetch_board_pins(board_url, limit=0)

    assert len(calls) == 1
    assert [c.image_url for c in first] == [f"https://i.pinimg.com/originals/b1_{i:03d}.jpg" for i in range(1, 11)]
    assert second == first
    assert [c.image_url for c in third] == [f"https://i.pinimg.com/originals/b1_{i:03d}.jpg" for i in range(1, 18)]
    assert zero == []

    assert len(fake_redis.data) == 1
    cache_key, raw_payload = next(iter(fake_redis.data.items()))
    assert fake_redis.ttls[cache_key] == 24 * 60 * 60
    assert raw_html_marker not in raw_payload
    parsed = json.loads(raw_payload)
    assert len(parsed["pins"]) == 17


def test_board_parses_unique_up_to_100_and_respects_limit(fake_redis):
    board_url = "https://www.pinterest.com/f1fan/big-board/"
    # Include duplicates (different thumbnail sizes of same image) plus 105 unique pins.
    dup_line = "![dup](https://i.pinimg.com/736x/big_001.jpg)"
    md = _board_markdown(105, prefix="big") + "\n" + dup_line

    with patch.object(image_downloader, "_9router_fetch", return_value=md) as mock_fetch:
        capped = fetch_board_pins(board_url, limit=150)
        sliced = fetch_board_pins(board_url, limit=5)

    assert mock_fetch.call_count == 1
    assert len(capped) == 100
    assert len(sliced) == 5
    assert capped[:5] == sliced
    assert capped[0].image_url == "https://i.pinimg.com/originals/big_001.jpg"
    assert capped[-1].image_url == "https://i.pinimg.com/originals/big_100.jpg"


def test_search_distinguishes_cache_key_and_6h_ttl_from_board(fake_redis):
    url = "https://www.pinterest.com/search/pins/?q=ayrton%20senna"
    md = _board_markdown(12, prefix="search")
    calls = []

    def _fake_fetch(u, **kw):
        calls.append(u)
        return md

    with patch.object(image_downloader, "_9router_fetch", side_effect=_fake_fetch):
        s_res = search_pinterest_candidates(url, limit=10)
        s_res2 = search_pinterest_candidates(url, limit=6)
        # Same exact URL via fetch_board_pins must not collide on kind="search" vs "board".
        b_res = fetch_board_pins(url, limit=10)

    assert len(calls) == 2
    assert len(s_res) == 10
    assert s_res2 == s_res[:6]
    assert b_res == s_res

    ttls = sorted(fake_redis.ttls.values())
    assert ttls == [6 * 60 * 60, 24 * 60 * 60]

    # Exact URL difference (query string) must produce distinct cache keys.
    with patch.object(image_downloader, "_9router_fetch", return_value=_board_markdown(3, prefix="other")) as m2:
        other = search_pinterest_candidates("https://www.pinterest.com/search/pins/?q=prost", limit=10)
    assert m2.call_count == 1
    assert len(other) == 3


def test_cache_expiry_re_fetches_upstream_and_empty_uses_15m_ttl(fake_redis):
    search_url = "https://www.pinterest.com/search/pins/?q=empty%20query"
    board_url = "https://www.pinterest.com/f1fan/empty-board/"
    profile_url = "https://www.pinterest.com/f1fan/"
    pin_url = "https://www.pinterest.com/pin/123456/"

    # Valid empty pages (e.g., 643 tokens of navigation with 0 pinimg URLs).
    empty_md = "Title: Pinterest\n\nExplore today's ideas\nNo matching pins found."
    with patch.object(image_downloader, "_9router_fetch", return_value=empty_md) as m_empty:
        assert search_pinterest_candidates(search_url, limit=10) == []
        assert search_pinterest_candidates(search_url, limit=10) == []
        assert fetch_board_pins(board_url, limit=10) == []
        assert fetch_board_pins(board_url, limit=10) == []
        assert fetch_profile_boards(profile_url) == []
        assert fetch_profile_boards(profile_url) == []
        assert fetch_pin(pin_url) is None
        assert fetch_pin(pin_url) is None

    # Search & board each do 1 compact + 1 plain fallback; profile & pin each do 1 plain fetch.
    assert m_empty.call_count == 6
    assert all(ttl == 15 * 60 for ttl in fake_redis.ttls.values())

    # Before 15 minutes pass, still cached.
    fake_redis.advance(14 * 60)
    with patch.object(image_downloader, "_9router_fetch", side_effect=AssertionError("should hit cache")):
        assert search_pinterest_candidates(search_url, limit=10) == []
        assert fetch_pin(pin_url) is None

    # After 15 minutes pass, cache expires and re-fetches upstream.
    fake_redis.advance(61)
    with patch.object(image_downloader, "_9router_fetch", return_value=_board_markdown(2, prefix="refetched")) as m_refetch:
        refetched = search_pinterest_candidates(search_url, limit=10)
    assert m_refetch.call_count == 1
    assert len(refetched) == 2

    # Search positive TTL is 6h: expires after 6h.
    fake_redis.advance(6 * 60 * 60 + 1)
    with patch.object(image_downloader, "_9router_fetch", return_value=_board_markdown(1, prefix="after6h")) as m_6h:
        after_6h = search_pinterest_candidates(search_url, limit=10)
    assert m_6h.call_count == 1
    assert after_6h[0].image_url.endswith("after6h_001.jpg")


def test_profile_and_single_pin_cache_behavior(fake_redis):
    profile_url = "https://www.pinterest.com/f1collector/"
    boards = [
        "https://www.pinterest.com/f1collector/senna/",
        "https://www.pinterest.com/f1collector/prost/",
        "https://www.pinterest.com/f1collector/mansell/",
        "https://www.pinterest.com/f1collector/lauda/",
    ]
    prof_md = _profile_markdown(boards)

    with patch.object(image_downloader, "_9router_fetch_markdown", return_value=prof_md) as m_prof:
        got1 = fetch_profile_boards(profile_url)
        got2 = fetch_profile_boards(profile_url)
    assert m_prof.call_count == 1
    assert got1 == boards
    assert got2 == boards

    pin_url = "https://www.pinterest.com/pin/999888/"
    pin_md = (
        "Title: Pin\n"
        "![Pin](https://i.pinimg.com/736x/single_pin.jpg)\n"
        "Ayrton Senna Lotus 97T Estoril 1985\n"
    )
    with patch.object(image_downloader, "_9router_fetch_markdown", return_value=pin_md) as m_pin:
        p1 = fetch_pin(pin_url)
        p2 = fetch_pin(pin_url)
    assert m_pin.call_count == 1
    assert p1 == PinCandidate(
        image_url="https://i.pinimg.com/originals/single_pin.jpg",
        description="Ayrton Senna Lotus 97T Estoril 1985",
    )
    assert p2 == p1

    # Both profile and positive pin use 24h TTL.
    assert sorted(fake_redis.ttls.values()) == [24 * 60 * 60, 24 * 60 * 60]


# ── 2. Errors & bot challenges never cached; bad Redis falls back cleanly ──


@pytest.mark.parametrize(
    "challenge_md",
    [
        "Title: Just a moment...\nPerforming security verification",
        "Checking your browser before accessing pinterest.com",
        "Access Denied - please verify you are human",
    ],
)
def test_bot_challenges_never_cached(fake_redis, challenge_md):
    board_url = "https://www.pinterest.com/f1fan/challenged/"
    pin_url = "https://www.pinterest.com/pin/555/"
    profile_url = "https://www.pinterest.com/challenged_user/"

    with patch.object(image_downloader, "_9router_fetch", return_value=challenge_md):
        assert fetch_board_pins(board_url, limit=10) == []
        assert search_pinterest_candidates(board_url, limit=10) == []
        assert fetch_profile_boards(profile_url) == []
        assert fetch_pin(pin_url) is None

    assert fake_redis.data == {}

    # Subsequent healthy fetch still calls upstream and caches normally.
    with patch.object(image_downloader, "_9router_fetch", return_value=_board_markdown(2, prefix="ok")) as m_ok:
        res = fetch_board_pins(board_url, limit=10)
    assert m_ok.call_count == 1
    assert len(res) == 2


def test_thrown_errors_never_cached(fake_redis):
    board_url = "https://www.pinterest.com/f1fan/error-board/"

    with patch.object(image_downloader, "_9router_fetch", side_effect=WebFetchUnavailable("HTTP 429")):
        with pytest.raises(WebFetchUnavailable):
            fetch_board_pins(board_url, limit=10)

    assert fake_redis.data == {}

    with patch.object(image_downloader, "_9router_fetch", return_value=_board_markdown(2, prefix="recovered")) as m_ok:
        res = fetch_board_pins(board_url, limit=10)
    assert m_ok.call_count == 1
    assert len(res) == 2


@pytest.mark.parametrize(
    "corrupt_payload",
    [
        "{not-json",
        "{}",
        '{"pins": "not-a-list"}',
        '{"pins": [{"wrong": "shape"}]}',
        '{"pins": [{"image_url": ""}]}',
        '{"boards": [123]}',
        '{"pin": "invalid"}',
    ],
)
def test_corrupt_redis_payload_falls_back_to_upstream(fake_redis, corrupt_payload):
    board_url = "https://www.pinterest.com/f1fan/corrupt-board/"
    profile_url = "https://www.pinterest.com/corrupt_user/"
    pin_url = "https://www.pinterest.com/pin/777/"

    # Pre-seed corrupt cache entries for whatever key gets queried.
    class _AlwaysCorruptRedis:
        def get(self, key):
            return corrupt_payload

        def set(self, key, value, ex=None):
            fake_redis.set(key, value, ex=ex)

    with patch.object(image_downloader, "_redis", return_value=_AlwaysCorruptRedis()):
        with patch.object(image_downloader, "_9router_fetch", return_value=_board_markdown(2, prefix="fb")) as mb:
            b = fetch_board_pins(board_url, limit=10)
        with patch.object(image_downloader, "_9router_fetch_markdown", return_value=_profile_markdown(["https://www.pinterest.com/u/b1/"])) as mp:
            p = fetch_profile_boards(profile_url)
        with patch.object(image_downloader, "_9router_fetch_markdown", return_value="![Pin](https://i.pinimg.com/236x/x.jpg)") as mpin:
            sp = fetch_pin(pin_url)

    assert mb.call_count == 1 and len(b) == 2
    assert mp.call_count == 1 and p == ["https://www.pinterest.com/u/b1/"]
    assert mpin.call_count == 1 and sp is not None and sp.image_url == "https://i.pinimg.com/originals/x.jpg"


def test_redis_unavailable_or_raising_falls_back_to_upstream():
    board_url = "https://www.pinterest.com/f1fan/no-redis/"
    md = _board_markdown(3, prefix="nr")

    with patch.object(image_downloader, "_redis", return_value=None):
        with patch.object(image_downloader, "_9router_fetch", return_value=md) as m1:
            res = fetch_board_pins(board_url, limit=10)
    assert m1.call_count == 1 and len(res) == 3

    class _BrokenRedis:
        def get(self, key):
            raise RedisError("read failed")

        def set(self, key, value, ex=None):
            raise RedisError("write failed")

    with patch.object(image_downloader, "_redis", return_value=_BrokenRedis()):
        with patch.object(image_downloader, "_9router_fetch", return_value=md) as m2:
            res2 = fetch_board_pins(board_url, limit=10)
    assert m2.call_count == 1 and len(res2) == 3


# ── 3. collect_new_candidates: 17+ reuse, profile unseen break, AI->curated ──


def test_collect_new_candidates_reuses_17_plus_when_first_10_used(pin_db, fake_redis):
    db, fp = pin_db
    board_url = "https://www.pinterest.com/f1fan/retro-f1/"
    db.add(PinterestSource(fanpage_id=fp.id, source_url=board_url, is_active=True))
    _add_used_pinterest_images(
        db,
        [f"https://i.pinimg.com/originals/retro_{i:03d}.jpg" for i in range(1, 11)],
    )

    md = _board_markdown(17, prefix="retro")
    with patch.object(image_downloader, "_9router_fetch", return_value=md) as mock_fetch:
        got = pinterest_source.collect_new_candidates(db, fp, "curated", limit=6)
        # Second call hits cache (0 extra upstream calls).
        got_again = pinterest_source.collect_new_candidates(db, fp, "curated", limit=6)

    assert mock_fetch.call_count == 1
    assert [c.image_url for c, _st, _ref in got] == [
        f"https://i.pinimg.com/originals/retro_{i:03d}.jpg" for i in range(11, 17)
    ]
    assert got_again == got


def test_collect_new_candidates_ai_keyword_reuses_17_plus_when_first_10_used(pin_db, fake_redis):
    db, fp = pin_db
    _add_used_pinterest_images(
        db,
        [f"https://i.pinimg.com/originals/aisearch_{i:03d}.jpg" for i in range(1, 11)],
    )
    md = _board_markdown(17, prefix="aisearch")
    with patch("app.services.news_copywriter.generate_pinterest_search_keyword", return_value="Senna Monaco"), \
         patch.object(image_downloader, "_9router_fetch", return_value=md) as mock_fetch:
        got = pinterest_source.collect_new_candidates(db, fp, "ai_keyword", limit=6)
        got_again = pinterest_source.collect_new_candidates(db, fp, "ai_keyword", limit=6)

    assert mock_fetch.call_count == 1
    assert [c.image_url for c, _st, _ref in got] == [
        f"https://i.pinimg.com/originals/aisearch_{i:03d}.jpg" for i in range(11, 17)
    ]
    assert got_again == got


def test_profile_boards_preserve_order_max_3_and_early_break_on_unseen_only(pin_db, fake_redis):
    db, fp = pin_db
    profile_url = "https://www.pinterest.com/f1archive/"
    boards = [
        "https://www.pinterest.com/f1archive/board-1/",
        "https://www.pinterest.com/f1archive/board-2/",
        "https://www.pinterest.com/f1archive/board-3/",
        "https://www.pinterest.com/f1archive/board-4/",
    ]
    db.add(PinterestSource(fanpage_id=fp.id, source_url=profile_url, is_active=True))
    # All 12 pins on board-1 and all 12 pins on board-2 are already used.
    used_b1 = [f"https://i.pinimg.com/originals/b1_{i:03d}.jpg" for i in range(1, 13)]
    used_b2 = [f"https://i.pinimg.com/originals/b2_{i:03d}.jpg" for i in range(1, 13)]
    _add_used_pinterest_images(db, used_b1 + used_b2)

    fetched_urls = []

    def _fake_fetch(url, **kw):
        fetched_urls.append(url)
        if url == profile_url:
            return _profile_markdown(boards)
        if url == boards[0]:
            return _board_markdown(12, prefix="b1")
        if url == boards[1]:
            return _board_markdown(12, prefix="b2")
        if url == boards[2]:
            return _board_markdown(8, prefix="b3")
        if url == boards[3]:
            return _board_markdown(8, prefix="b4")
        return ""

    with patch.object(image_downloader, "_9router_fetch", side_effect=_fake_fetch):
        got = pinterest_source.collect_new_candidates(db, fp, "curated", limit=6)

    # Board 1 & 2 had 24 raw pins but 0 unseen -> did NOT break early; board 3 was reached.
    # Board 4 is beyond [:3] and never fetched.
    assert fetched_urls == [profile_url, boards[0], boards[1], boards[2]]
    assert [c.image_url for c, _st, _ref in got] == [
        f"https://i.pinimg.com/originals/b3_{i:03d}.jpg" for i in range(1, 7)
    ]

    # When board-1 itself has >= limit unseen pins, board-2 and board-3 are NOT fetched.
    fake_redis.data.clear()
    fetched_urls.clear()
    boards_fresh = [
        "https://www.pinterest.com/f1archive/fresh-1/",
        "https://www.pinterest.com/f1archive/fresh-2/",
        "https://www.pinterest.com/f1archive/fresh-3/",
    ]

    def _fake_fetch_fresh(url, **kw):
        fetched_urls.append(url)
        if url == profile_url:
            return _profile_markdown(boards_fresh)
        if url == boards_fresh[0]:
            return _board_markdown(8, prefix="f1")
        raise AssertionError(f"Should have stopped after board 1: {url}")

    with patch.object(image_downloader, "_9router_fetch", side_effect=_fake_fetch_fresh):
        got_fresh = pinterest_source.collect_new_candidates(db, fp, "curated", limit=6)

    assert fetched_urls == [profile_url, boards_fresh[0]]
    assert [c.image_url for c, _st, _ref in got_fresh] == [
        f"https://i.pinimg.com/originals/f1_{i:03d}.jpg" for i in range(1, 7)
    ]


def test_source_mode_both_ai_before_curated_and_fallback(pin_db, fake_redis):
    db, fp = pin_db
    board_url = "https://www.pinterest.com/f1fan/fallback-board/"
    db.add(PinterestSource(fanpage_id=fp.id, source_url=board_url, is_active=True))
    db.commit()

    def _fetch_ai_empty_curated_ok(url, **kw):
        if "/search/pins/" in url:
            return "Title: Pinterest\nNo results"
        return _board_markdown(4, prefix="cur")

    with patch("app.services.news_copywriter.generate_pinterest_search_keyword", return_value="Niki Lauda"), \
         patch.object(image_downloader, "_9router_fetch", side_effect=_fetch_ai_empty_curated_ok):
        got_fallback = pinterest_source.collect_new_candidates(db, fp, "both", limit=6)

    assert len(got_fallback) == 4
    assert all(st == "curated" for _c, st, _ref in got_fallback)

    # When AI keyword returns usable pins, curated source is NOT used.
    fake_redis.data.clear()
    with patch("app.services.news_copywriter.generate_pinterest_search_keyword", return_value="Alain Prost"), \
         patch.object(image_downloader, "_9router_fetch", return_value=_board_markdown(3, prefix="ai")) as m_ai:
        got_ai = pinterest_source.collect_new_candidates(db, fp, "both", limit=6)

    assert m_ai.call_count == 1
    assert len(got_ai) == 3
    assert all(st == "ai_keyword" for _c, st, _ref in got_ai)


# ── 4. _topup_queue sweep-scoped attempted set (no cross-tick penalty) ──


def test_topup_sweep_attempted_skips_failed_batch_without_cross_tick_penalty(pin_db, fake_redis):
    db, fp = pin_db
    fp.pinterest_source_mode = "curated"
    board_url = "https://www.pinterest.com/f1fan/mixed-quality/"
    db.add(PinterestSource(fanpage_id=fp.id, source_url=board_url, is_active=True))
    db.commit()

    md = _board_markdown(17, prefix="sweep")
    seen_in_tick1: list[str] = []
    seen_in_tick2: list[str] = []

    def _build_tick1(db_sess, fanpage, candidate, source_type):
        seen_in_tick1.append(candidate.image_url)
        # First 6 fail transiently (watermark/vision error); 7th succeeds!
        if candidate.image_url.endswith("sweep_007.jpg"):
            return SimpleNamespace(id=7)
        return None

    with patch.object(image_downloader, "_9router_fetch", return_value=md) as mock_fetch, \
         patch("app.services.pinterest_source.build_idea_from_candidate", side_effect=_build_tick1):
        created1 = pinterest_task._topup_queue(db, fp)

    assert created1 == 1
    # Upstream board fetched only ONCE across the multi-attempt sweep!
    assert mock_fetch.call_count == 1
    # First batch (001..006) failed, second batch (007..012) ran without repeating 001..006.
    assert seen_in_tick1[:6] == [f"https://i.pinimg.com/originals/sweep_{i:03d}.jpg" for i in range(1, 7)]
    assert seen_in_tick1[6] == "https://i.pinimg.com/originals/sweep_007.jpg"
    assert len(set(seen_in_tick1)) == len(seen_in_tick1)

    # Next tick: no cross-tick penalty! Transient failures (001..006) are eligible again.
    def _build_tick2(db_sess, fanpage, candidate, source_type):
        seen_in_tick2.append(candidate.image_url)
        return SimpleNamespace(id=1)

    with patch.object(image_downloader, "_9router_fetch", side_effect=AssertionError("should hit cache")), \
         patch("app.services.pinterest_source.build_idea_from_candidate", side_effect=_build_tick2):
        created2 = pinterest_task._topup_queue(db, fp)

    assert created2 == 6
    assert seen_in_tick2[0] == "https://i.pinimg.com/originals/sweep_001.jpg"


# ── 5. Curated LRU fallback across exhausted sources & blank replies ──


def test_curated_exhausted_source_advances_to_next_in_same_call(pin_db, fake_redis):
    db, fp = pin_db
    b1 = "https://www.pinterest.com/f1fan/exhausted-1/"
    b2 = "https://www.pinterest.com/f1fan/fresh-2/"
    s1 = PinterestSource(fanpage_id=fp.id, source_url=b1, is_active=True)
    s2 = PinterestSource(fanpage_id=fp.id, source_url=b2, is_active=True)
    db.add_all([s1, s2])
    _add_used_pinterest_images(db, [f"https://i.pinimg.com/originals/ex1_{i:03d}.jpg" for i in range(1, 5)])

    def _fake_fetch(url, **kw):
        if url == b1:
            return _board_markdown(4, prefix="ex1")
        if url == b2:
            return _board_markdown(3, prefix="fr2")
        raise AssertionError(f"Unexpected url: {url}")

    with patch.object(image_downloader, "_9router_fetch", side_effect=_fake_fetch):
        got = pinterest_source.collect_new_candidates(db, fp, "curated", limit=6)

    db.refresh(s1)
    db.refresh(s2)
    assert [c.image_url for c, _st, _ref in got] == [
        f"https://i.pinimg.com/originals/fr2_{i:03d}.jpg" for i in range(1, 4)
    ]
    assert all(ref == b2 for _c, _st, ref in got)
    assert s1.times_used == 1 and s1.last_used_at is not None
    assert s2.times_used == 1 and s2.last_used_at is not None


def test_curated_checks_at_most_three_sources_per_call(pin_db, fake_redis):
    db, fp = pin_db
    boards = [f"https://www.pinterest.com/f1fan/cap-{i}/" for i in range(1, 5)]
    sources = [PinterestSource(fanpage_id=fp.id, source_url=url, is_active=True) for url in boards]
    db.add_all(sources)
    _add_used_pinterest_images(
        db,
        [f"https://i.pinimg.com/originals/cap{b}_{i:03d}.jpg" for b in range(1, 4) for i in range(1, 3)],
    )

    fetched = []

    def _fake_fetch(url, **kw):
        fetched.append(url)
        idx = boards.index(url) + 1
        return _board_markdown(2, prefix=f"cap{idx}")

    with patch.object(image_downloader, "_9router_fetch", side_effect=_fake_fetch):
        got = pinterest_source.collect_new_candidates(db, fp, "curated", limit=6)

    assert got == []
    assert fetched == boards[:3]
    for s in sources:
        db.refresh(s)
    assert [s.times_used for s in sources] == [1, 1, 1, 0]
    assert sources[3].last_used_at is None


def test_curated_exception_stops_without_checking_more_sources(pin_db, fake_redis):
    db, fp = pin_db
    boards = [f"https://www.pinterest.com/f1fan/err-{i}/" for i in range(1, 4)]
    sources = [PinterestSource(fanpage_id=fp.id, source_url=url, is_active=True) for url in boards]
    db.add_all(sources)
    _add_used_pinterest_images(db, [f"https://i.pinimg.com/originals/err1_{i:03d}.jpg" for i in range(1, 3)])

    fetched = []

    def _fake_fetch(url, **kw):
        fetched.append(url)
        if url == boards[0]:
            return _board_markdown(2, prefix="err1")
        if url == boards[1]:
            raise WebFetchUnavailable("HTTP 402 Payment Required")
        raise AssertionError("Must stop after exception")

    with patch.object(image_downloader, "_9router_fetch", side_effect=_fake_fetch):
        got = pinterest_source.collect_new_candidates(db, fp, "curated", limit=6)

    assert got == []
    assert fetched == [boards[0], boards[1]]
    for s in sources:
        db.refresh(s)
    assert [s.times_used for s in sources] == [1, 0, 0]


def test_topup_queue_mode_both_empty_search_falls_back_to_curated_with_lru_rotation(pin_db, fake_redis):
    db, fp = pin_db
    fp.pinterest_source_mode = "both"
    b1 = "https://www.pinterest.com/f1fan/both-exhausted/"
    b2 = "https://www.pinterest.com/f1fan/both-healthy/"
    b3 = "https://www.pinterest.com/f1fan/both-next/"
    s1 = PinterestSource(fanpage_id=fp.id, source_url=b1, is_active=True)
    s2 = PinterestSource(fanpage_id=fp.id, source_url=b2, is_active=True)
    s3 = PinterestSource(fanpage_id=fp.id, source_url=b3, is_active=True)
    db.add_all([s1, s2, s3])
    _add_used_pinterest_images(db, [f"https://i.pinimg.com/originals/bx1_{i:03d}.jpg" for i in range(1, 4)])

    fetched = []

    def _fake_fetch(url, **kw):
        fetched.append(url)
        if "/search/pins/" in url:
            return "Title: Pinterest\nNo pins found"
        if url == b1:
            return _board_markdown(3, prefix="bx1")
        if url == b2:
            return _board_markdown(2, prefix="bh2")
        if url == b3:
            return _board_markdown(2, prefix="bn3")
        return ""

    staged = []

    def _build_ok(db_sess, fanpage, candidate, source_type):
        staged.append((candidate.image_url, source_type))
        return SimpleNamespace(id=len(staged))

    with patch("app.services.news_copywriter.generate_pinterest_search_keyword", return_value="Fangio"), \
         patch.object(image_downloader, "_9router_fetch", side_effect=_fake_fetch), \
         patch.object(image_downloader, "_9router_fetch_markdown", return_value="Title: Pinterest\nNo pins found"), \
         patch("app.services.pinterest_source.build_idea_from_candidate", side_effect=_build_ok):
        created1 = pinterest_task._topup_queue(db, fp)
        created2 = pinterest_task._topup_queue(db, fp)

    assert created1 == 2
    assert created2 == 2
    assert staged == [
        ("https://i.pinimg.com/originals/bh2_001.jpg", "curated"),
        ("https://i.pinimg.com/originals/bh2_002.jpg", "curated"),
        ("https://i.pinimg.com/originals/bn3_001.jpg", "curated"),
        ("https://i.pinimg.com/originals/bn3_002.jpg", "curated"),
    ]
    for s in (s1, s2, s3):
        db.refresh(s)
    assert [s.times_used for s in (s1, s2, s3)] == [1, 1, 1]


@pytest.mark.parametrize("blank_text", ["", "   \n\t  "])
def test_blank_markdown_returns_empty_and_is_not_cached(fake_redis, monkeypatch, blank_text):
    board_url = "https://www.pinterest.com/f1fan/blank-board/"
    profile_url = "https://www.pinterest.com/blank_profile/"
    pin_url = "https://www.pinterest.com/pin/111222/"

    # 1) _fetch_pinterest_grid_pins (jina-reader compact -> plain fallback blank)
    with patch.object(image_downloader, "_9router_fetch", return_value=""), \
         patch.object(image_downloader, "_9router_fetch_markdown", return_value=blank_text):
        assert fetch_board_pins(board_url, limit=10) == []
    assert fake_redis.data == {}

    # 2) _fetch_pinterest_grid_pins (non-jina direct plain markdown blank)
    monkeypatch.setattr(
        image_downloader,
        "get_settings",
        lambda: SimpleNamespace(gallery_fetch_provider="firecrawl", gallery_getty_browser_url=""),
    )
    with patch.object(image_downloader, "_9router_fetch_markdown", return_value=blank_text):
        assert fetch_board_pins(board_url, limit=10) == []
    assert fake_redis.data == {}

    # 3) fetch_profile_boards blank
    with patch.object(image_downloader, "_9router_fetch_markdown", return_value=blank_text):
        assert fetch_profile_boards(profile_url) == []
    assert fake_redis.data == {}

    # 4) fetch_pin blank
    with patch.object(image_downloader, "_9router_fetch_markdown", return_value=blank_text):
        assert fetch_pin(pin_url) is None
    assert fake_redis.data == {}

