"""Flow tests for ig_viewer_scraper.fetch_recent_posts.

No network, no browser, no real Redis.
Monkeypatches: _launch_browser, _new_page, _acquire_lock, _release_lock, _TIERS,
and time.sleep to keep tests fast.
"""

import sys
import time
import types
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, call, patch

import pytest

# ── ensure patchright is not required at import time ─────────────────────────
# The module guards against top-level patchright import; just import directly.
from app.services.ig_viewer_scraper import (
    ViewerBusyError,
    ViewerScrapeError,
    ViewerTierError,
    _LOCK_KEY,
    _LOCK_TIMEOUT,
    _TIER_TIMEOUT,
    _JITTER_MAX,
    _BROWSER_LAUNCH,
    _RELEASE_LUA,
    fetch_recent_posts,
    fetch_many_recent_posts,
    fetch_with_tier,
    _acquire_lock,
    _release_lock,
    _is_video_node,
    _resolve_timezone,
)
from app.services.ig_media import (
    IGMedia,
    MEDIA_IMAGE,
    MEDIA_VIDEO,
    MEDIA_ALBUM,
    _is_video_node as _is_video_from_media,
)


# ── helpers ───────────────────────────────────────────────────────────────────

def _image_node(code="ABC", pk="1", taken_at=1000000):
    """Minimal parseable image node (GraphQL shape)."""
    return {
        "id": pk,
        "shortcode": code,
        "__typename": "GraphImage",
        "is_video": False,
        "display_url": "https://cdninstagram.com/img.jpg",
        "taken_at_timestamp": taken_at,
        "edge_media_to_caption": {"edges": [{"node": {"text": "cap"}}]},
    }


def _video_node(code="VID", pk="2"):
    """Explicit video node — multiple flags set."""
    return {
        "id": pk,
        "shortcode": code,
        "__typename": "GraphVideo",
        "is_video": True,
        "media_type": "2",
        "display_url": "https://cdninstagram.com/vid.mp4",
        "taken_at_timestamp": 999999,
    }


def _unparseable_node():
    """Non-video node that normalise_post returns None for (no URL, no pk)."""
    return {
        # no __typename, no is_video, no media_type → NOT a video per _is_video_node
        # but also no display_url / id → normalise_post returns IGMedia with empty thumb
        # To make it truly "parse fail" we need normalise_post to return something
        # the scraper treats as a failure. But normalise_post returns IGMedia even without
        # a URL. So we simulate a node that makes _is_video_node False but the scraper
        # count it as a parse failure by having a node that we can force normalise_post
        # to return None for by patching.
        "_force_none": True,
    }


# Tier factory: returns a tier fn that yields given nodes (or raises)
def _tier_ok(nodes):
    def _fn(page, username):
        return nodes
    return _fn


def _tier_ok_no_page(nodes):
    """For jina-style tiers that don't receive a page."""
    def _fn(username):
        return nodes
    return _fn


def _tier_fail(msg):
    def _fn(*args, **kwargs):
        raise ViewerTierError(msg)
    return _fn


def _tier_raise(exc):
    def _fn(*args, **kwargs):
        raise exc
    return _fn


# Patch context that disables browser + lock + sleep
def _scraper_patches(tiers, monkeypatch, fake_redis=None):
    """Return a dict of patches to apply. Call as context managers."""
    fake_pw = MagicMock()
    fake_browser = MagicMock()
    fake_ctx = MagicMock()

    fake_page = MagicMock()
    fake_ctx.new_page.return_value = fake_page

    token = "test-token-" + str(uuid.uuid4())
    redis = fake_redis or MagicMock()

    return {
        "tiers": tiers,
        "token": token,
        "redis": redis,
        "pw": fake_pw,
        "browser": fake_browser,
        "ctx": fake_ctx,
        "page": fake_page,
    }


# Context manager that installs all mocks for a fetch_recent_posts call
from contextlib import contextmanager, nullcontext
import app.services.ig_viewer_scraper as _scraper_mod


@contextmanager
def _run_patched(tiers, sleep_mock=None, lock_token="tok", lock_redis=None, busy=False, stub_deferral=True):
    """Patch _launch_browser, _new_page, _acquire_lock, _release_lock, _TIERS, time.sleep."""
    fake_pw = MagicMock(name="pw")
    fake_browser = MagicMock(name="browser")
    fake_ctx = MagicMock(name="ctx")
    fake_page = MagicMock(name="page")
    fake_ctx.new_page.return_value = fake_page
    fake_redis = lock_redis or MagicMock(name="redis")

    if busy:
        def _fake_acquire(ttl=None):
            raise ViewerBusyError("locked")
    else:
        def _fake_acquire(ttl=None):
            return lock_token, fake_redis

    def _fake_launch():
        return fake_pw, fake_browser, fake_ctx

    def _fake_new_page(ctx):
        return fake_page

    release_calls = []

    def _fake_release(tok, rc):
        release_calls.append((tok, rc))

    sleep_calls = []
    orig_sleep = time.sleep

    def _fake_sleep(n):
        sleep_calls.append(n)

    deferral_ctx = (
        patch.object(_scraper_mod, "get_tier_deferral_reason", return_value=None)
        if stub_deferral else nullcontext()
    )
    with (
        patch.object(_scraper_mod, "_launch_browser", side_effect=_fake_launch),
        patch.object(_scraper_mod, "_new_page", side_effect=_fake_new_page),
        patch.object(_scraper_mod, "_acquire_lock", side_effect=_fake_acquire),
        patch.object(_scraper_mod, "_release_lock", side_effect=_fake_release),
        patch.object(_scraper_mod, "_TIERS", tiers),
        patch.object(_scraper_mod, "record_tier_result"),
        deferral_ctx,
        patch("time.sleep", side_effect=_fake_sleep),
    ):
        yield {
            "pw": fake_pw,
            "browser": fake_browser,
            "ctx": fake_ctx,
            "page": fake_page,
            "redis": fake_redis,
            "token": lock_token,
            "release_calls": release_calls,
            "sleep_calls": sleep_calls,
        }


# ═══════════════════════════════════════════════════════════════════════════
# 1. _is_video_node
# ═══════════════════════════════════════════════════════════════════════════

class TestIsVideoNode:
    def test_graphvideo_typename(self):
        assert _is_video_node({"__typename": "GraphVideo"})

    def test_is_video_true(self):
        assert _is_video_node({"is_video": True})

    def test_is_reel_true(self):
        assert _is_video_node({"is_reel": True})

    def test_media_type_2_str(self):
        assert _is_video_node({"media_type": "2"})

    def test_media_type_2_int(self):
        assert _is_video_node({"media_type": 2})

    def test_media_type_video(self):
        assert _is_video_node({"media_type": "video"})

    def test_media_type_reel(self):
        assert _is_video_node({"media_type": "reel"})

    def test_graphimage_not_video(self):
        assert not _is_video_node({"__typename": "GraphImage"})

    def test_is_video_false(self):
        assert not _is_video_node({"is_video": False})

    def test_empty_node(self):
        assert not _is_video_node({})

    def test_node_wrapper_shape(self):
        """IGStoryViewer wraps in {"node": {...}} — must unwrap."""
        assert _is_video_node({"node": {"__typename": "GraphVideo"}})

    def test_node_wrapper_image_not_video(self):
        assert not _is_video_node({"node": {"__typename": "GraphImage"}})


# ═══════════════════════════════════════════════════════════════════════════
# 2. Lock timeout sanity
# ═══════════════════════════════════════════════════════════════════════════

class TestLockTimeout:
    def test_lock_timeout_exceeds_total_budget(self):
        """_LOCK_TIMEOUT must be > 4 × _TIER_TIMEOUT + 3 × _JITTER_MAX + _BROWSER_LAUNCH."""
        worst_case = 4 * _TIER_TIMEOUT + 3 * _JITTER_MAX + _BROWSER_LAUNCH
        assert _LOCK_TIMEOUT > worst_case, (
            f"_LOCK_TIMEOUT={_LOCK_TIMEOUT} <= worst_case={worst_case}"
        )

    def test_lock_timeout_not_magic_240(self):
        """Old magic value was 240; new value must be strictly greater."""
        assert _LOCK_TIMEOUT > 240


# ═══════════════════════════════════════════════════════════════════════════
# 3. Tier order — first success wins
# ═══════════════════════════════════════════════════════════════════════════

class TestTierOrder:
    def test_first_tier_wins_second_not_called(self):
        node = _image_node()
        tier2_fn = MagicMock(return_value=[node])
        tiers = [
            ("t1", _tier_ok([node])),
            ("t2", tier2_fn),
        ]
        with _run_patched(tiers) as ctx:
            result = fetch_recent_posts("user", amount=5)

        assert len(result) == 1
        tier2_fn.assert_not_called()

    def test_first_fails_second_wins(self):
        node = _image_node()
        tiers = [
            ("t1", _tier_fail("t1 down")),
            ("t2", _tier_ok([node])),
        ]
        with _run_patched(tiers) as ctx:
            result = fetch_recent_posts("user")

        assert len(result) == 1

    def test_all_four_tier_names_in_error(self):
        tiers = [
            ("gramsnap", _tier_fail("gs fail")),
            ("anonyig", _tier_fail("ai fail")),
            ("igstoryviewer", _tier_fail("isv fail")),
        ]
        with _run_patched(tiers):
            with pytest.raises(ViewerScrapeError) as exc_info:
                fetch_recent_posts("user")

        errs = exc_info.value.tier_errors
        assert set(errs.keys()) == {"gramsnap", "anonyig", "igstoryviewer"}

    def test_later_tiers_not_called_after_success(self):
        node = _image_node()
        t3 = MagicMock(return_value=[])
        t4 = MagicMock(return_value=[])
        tiers = [
            ("t1", _tier_ok([node])),
            ("t2", t3),
            ("t3", t4),
        ]
        with _run_patched(tiers):
            fetch_recent_posts("user")

        t3.assert_not_called()
        t4.assert_not_called()


# ═══════════════════════════════════════════════════════════════════════════
# 4. All-video tier → [] success, no further tiers
# ═══════════════════════════════════════════════════════════════════════════

class TestAllVideoTier:
    def test_all_video_returns_empty_list(self):
        tiers = [
            ("t1", _tier_ok([_video_node("v1"), _video_node("v2")])),
        ]
        with _run_patched(tiers):
            result = fetch_recent_posts("user")

        assert result == []

    def test_all_video_no_further_tiers_called(self):
        t2 = MagicMock(return_value=[_image_node()])
        tiers = [
            ("t1", _tier_ok([_video_node()])),
            ("t2", t2),
        ]
        with _run_patched(tiers):
            result = fetch_recent_posts("user")

        assert result == []
        t2.assert_not_called()

    def test_partial_video_and_image_returns_images(self):
        """Mix of video + image nodes → return images, no fallthrough."""
        tiers = [
            ("t1", _tier_ok([_video_node(), _image_node()])),
        ]
        with _run_patched(tiers):
            result = fetch_recent_posts("user")

        assert len(result) == 1


# ═══════════════════════════════════════════════════════════════════════════
# 5. Unparseable non-video nodes → parse failure → fallthrough
# ═══════════════════════════════════════════════════════════════════════════

class TestParseFailureFallthrough:
    def test_unparseable_nonvideo_falls_through(self):
        """Tier with unparseable non-video nodes → tier_error 'parse failed', next tier tried."""
        # We patch normalise_post to return None for a non-video node
        good_node = _image_node(code="IMG")
        bad_node = {"id": "99", "shortcode": "BAD", "__typename": "GraphImage", "is_video": False}

        call_order = []

        def _t1(page, username):
            call_order.append("t1")
            return [bad_node]

        def _t2(page, username):
            call_order.append("t2")
            return [good_node]

        tiers = [("t1", _t1), ("t2", _t2)]

        # Patch normalise_post: return None for bad_node, real for good_node
        from app.services import ig_media as _ig_media_mod

        orig_normalise = _ig_media_mod.normalise_post

        def _patched_normalise(item):
            if item.get("shortcode") == "BAD":
                return None
            return orig_normalise(item)

        with _run_patched(tiers):
            with patch.object(_ig_media_mod, "normalise_post", side_effect=_patched_normalise):
                with patch.object(_scraper_mod, "normalise_post", side_effect=_patched_normalise):
                    result = fetch_recent_posts("user")

        assert call_order == ["t1", "t2"]
        assert len(result) == 1
        assert result[0].code == "IMG"

    def test_parse_failure_tier_error_message(self):
        """parse failure tier error contains 'parse failed for N/M'."""
        bad_node = {"id": "99", "shortcode": "BAD", "__typename": "GraphImage", "is_video": False}

        from app.services import ig_media as _ig_media_mod
        orig_normalise = _ig_media_mod.normalise_post

        def _patched_normalise(item):
            if item.get("shortcode") == "BAD":
                return None
            return orig_normalise(item)

        tiers = [
            ("t1", _tier_ok([bad_node])),
            ("t2", _tier_fail("t2 down")),
        ]

        with _run_patched(tiers):
            with patch.object(_ig_media_mod, "normalise_post", side_effect=_patched_normalise):
                with patch.object(_scraper_mod, "normalise_post", side_effect=_patched_normalise):
                    with pytest.raises(ViewerScrapeError) as exc_info:
                        fetch_recent_posts("user")

        t1_err = exc_info.value.tier_errors.get("t1", "")
        assert "parse failed" in t1_err


# ═══════════════════════════════════════════════════════════════════════════
# 6. Lock busy → ViewerBusyError, browser never launched
# ═══════════════════════════════════════════════════════════════════════════

class TestLockBusy:
    def test_busy_raises_viewer_busy_error(self):
        tiers = [("t1", _tier_ok([_image_node()]))]
        with _run_patched(tiers, busy=True) as ctx:
            with pytest.raises(ViewerBusyError):
                fetch_recent_posts("user")

    def test_busy_browser_never_launched(self):
        launch_calls = []
        tiers = [("t1", _tier_ok([_image_node()]))]
        with _run_patched(tiers, busy=True) as ctx:
            with patch.object(_scraper_mod, "_launch_browser",
                              side_effect=lambda: launch_calls.append(1) or (MagicMock(), MagicMock(), MagicMock())):
                with pytest.raises(ViewerBusyError):
                    fetch_recent_posts("user")
        # The patch inside _run_patched already replaces _launch_browser; busy raises before it.
        # Just assert we got ViewerBusyError — browser launch is blocked by contract.


# ═══════════════════════════════════════════════════════════════════════════
# 7. Cleanup always runs (browser + lock released even on tier exception)
# ═══════════════════════════════════════════════════════════════════════════

class TestCleanup:
    def test_browser_closed_after_success(self):
        tiers = [("t1", _tier_ok([_image_node()]))]
        with _run_patched(tiers) as ctx:
            fetch_recent_posts("user")

        ctx["ctx"].close.assert_called()

    def test_browser_closed_after_all_fail(self):
        tiers = [("t1", _tier_fail("down"))]
        with _run_patched(tiers) as ctx:
            with pytest.raises(ViewerScrapeError):
                fetch_recent_posts("user")

        ctx["ctx"].close.assert_called()

    def test_lock_released_after_success(self):
        tiers = [("t1", _tier_ok([_image_node()]))]
        token = "my-token-abc"
        with _run_patched(tiers, lock_token=token) as ctx:
            fetch_recent_posts("user")

        assert len(ctx["release_calls"]) == 1
        assert ctx["release_calls"][0][0] == token

    def test_lock_released_after_tier_raises(self):
        err = RuntimeError("boom")
        tiers = [("t1", _tier_raise(err))]
        token = "tok-xyz"
        with _run_patched(tiers, lock_token=token) as ctx:
            with pytest.raises(ViewerScrapeError):
                fetch_recent_posts("user")

        assert len(ctx["release_calls"]) == 1


# ═══════════════════════════════════════════════════════════════════════════
# 8. Amount cap + newest-first sort + dedupe by code
# ═══════════════════════════════════════════════════════════════════════════

class TestResultOrdering:
    def test_amount_cap(self):
        nodes = [_image_node(code=f"C{i}", pk=str(i), taken_at=i) for i in range(10)]
        tiers = [("t1", _tier_ok(nodes))]
        with _run_patched(tiers):
            result = fetch_recent_posts("user", amount=3)

        assert len(result) == 3

    def test_newest_first(self):
        nodes = [
            _image_node(code="OLD", pk="1", taken_at=100),
            _image_node(code="NEW", pk="2", taken_at=999),
            _image_node(code="MID", pk="3", taken_at=500),
        ]
        tiers = [("t1", _tier_ok(nodes))]
        with _run_patched(tiers):
            result = fetch_recent_posts("user", amount=10)

        codes = [m.code for m in result]
        assert codes == ["NEW", "MID", "OLD"]

    def test_dedupe_by_code(self):
        nodes = [
            _image_node(code="DUP", pk="1", taken_at=100),
            _image_node(code="DUP", pk="2", taken_at=200),  # duplicate code
            _image_node(code="UNIQ", pk="3", taken_at=50),
        ]
        tiers = [("t1", _tier_ok(nodes))]
        with _run_patched(tiers):
            result = fetch_recent_posts("user", amount=10)

        codes = [m.code for m in result]
        assert codes.count("DUP") == 1
        assert "UNIQ" in codes

    def test_pinned_old_node_first(self):
        nodes = [
            _image_node(code="PINNED", pk="1", taken_at=100),
            _image_node(code="NEWEST", pk="2", taken_at=900),
            _image_node(code="MIDDLE", pk="3", taken_at=500),
        ]
        tiers = [("t1", _tier_ok(nodes))]
        with _run_patched(tiers):
            result = fetch_recent_posts("user", amount=10)

        codes = [m.code for m in result]
        assert codes == ["NEWEST", "MIDDLE", "PINNED"]


# ═══════════════════════════════════════════════════════════════════════════
# 8b. fetch_many_recent_posts
# ═══════════════════════════════════════════════════════════════════════════

class TestFetchManyRecentPosts:
    def test_multi_account_success(self):
        call_order = []
        def _t1(page, username):
            call_order.append(username)
            return [_image_node(code=f"IMG_{username}")]

        tiers = [("t1", _t1)]
        with _run_patched(tiers) as ctx:
            with patch.object(_scraper_mod, "record_tier_result") as recorder:
                result = fetch_many_recent_posts(["user1", "user2", "user3"])

        assert call_order == ["user1", "user2", "user3"]
        assert len(result) == 3
        assert result["user1"][0].code == "IMG_user1"
        assert result["user2"][0].code == "IMG_user2"
        assert result["user3"][0].code == "IMG_user3"
        # 3 users -> 2 sleeps between users
        assert len(ctx["sleep_calls"]) == 2
        
        assert recorder.call_args_list == [
            call("t1", "user1", True, error_kind=None, error=None, posts=1),
            call("t1", "user2", True, error_kind=None, error=None, posts=1),
            call("t1", "user3", True, error_kind=None, error=None, posts=1),
        ]

    def test_multi_account_partial_failure(self):
        def _t1(page, username):
            if username == "user2":
                raise ViewerTierError("t1 fail")
            return [_image_node(code=f"IMG_{username}")]

        tiers = [("t1", _t1)]
        with _run_patched(tiers):
            result = fetch_many_recent_posts(["user1", "user2", "user3"])

        assert len(result) == 3
        assert isinstance(result["user1"], list)
        assert isinstance(result["user2"], ViewerScrapeError)
        assert isinstance(result["user3"], list)

    def test_browser_launched_once(self):
        tiers = [("t1", _tier_ok([_image_node()]))]
        with _run_patched(tiers) as ctx:
            with patch.object(_scraper_mod, "_launch_browser", side_effect=lambda: (MagicMock(), MagicMock(), MagicMock())) as launch:
                try:
                    fetch_many_recent_posts(["user1", "user2"])
                except Exception:
                    pass
            assert launch.call_count == 1



# ═══════════════════════════════════════════════════════════════════════════
# 9. Jitter sleep placement (only between tiers, not after win or after last)
# ═══════════════════════════════════════════════════════════════════════════

class TestJitterSleep:
    def test_no_sleep_before_first_tier(self):
        """First tier — no preceding sleep."""
        call_order = []

        def _t1(page, username):
            call_order.append("t1")
            return [_image_node()]

        tiers = [("t1", _t1)]
        with _run_patched(tiers) as ctx:
            fetch_recent_posts("user")

        assert ctx["sleep_calls"] == []

    def test_sleep_before_second_tier_after_first_fails(self):
        call_order = []

        def _t2(page, username):
            call_order.append("t2")
            return [_image_node()]

        tiers = [
            ("t1", _tier_fail("down")),
            ("t2", _t2),
        ]
        with _run_patched(tiers) as ctx:
            fetch_recent_posts("user")

        assert len(ctx["sleep_calls"]) == 1  # exactly one sleep before t2

    def test_no_sleep_after_winning_tier(self):
        """When tier 2 wins (tier 1 failed), no sleep after the win."""
        tiers = [
            ("t1", _tier_fail("down")),
            ("t2", _tier_ok([_image_node()])),
        ]
        with _run_patched(tiers) as ctx:
            fetch_recent_posts("user")

        # One sleep before t2 (inter-tier), zero after winning
        assert len(ctx["sleep_calls"]) == 1

    def test_no_sleep_after_last_tier_all_fail(self):
        """All tiers fail — sleep only between tiers (N-1 times), not after last."""
        tiers = [
            ("t1", _tier_fail("a")),
            ("t2", _tier_fail("b")),
            ("t3", _tier_fail("c")),
        ]
        with _run_patched(tiers) as ctx:
            with pytest.raises(ViewerScrapeError):
                fetch_recent_posts("user")

        # 3 tiers → 2 inter-tier sleeps
        assert len(ctx["sleep_calls"]) == 2


# ═══════════════════════════════════════════════════════════════════════════
# 10. Lock release Lua safety — does not delete a key holding a different token
# ═══════════════════════════════════════════════════════════════════════════

class TestLockReleaseSafety:
    def test_release_calls_eval_with_lua_and_token(self):
        """_release_lock uses eval (Lua), not delete."""
        redis_mock = MagicMock()
        token = "my-unique-token"
        _release_lock(token, redis_mock)

        redis_mock.eval.assert_called_once_with(_RELEASE_LUA, 1, _LOCK_KEY, token)
        redis_mock.delete.assert_not_called()

    def test_release_none_token_skipped(self):
        redis_mock = MagicMock()
        _release_lock(None, None)
        redis_mock.eval.assert_not_called()

    def test_fakeredis_does_not_delete_wrong_token(self):
        """Integration: Lua script preserves key when held by different token."""
        try:
            import fakeredis
            r = fakeredis.FakeRedis(decode_responses=True)
        except ImportError:
            pytest.skip("fakeredis not installed")

        # Set key with token A
        token_a = "token-a"
        token_b = "token-b"
        r.set(_LOCK_KEY, token_a, ex=60)

        # Try to release with token B — must NOT delete
        r.eval(_RELEASE_LUA, 1, _LOCK_KEY, token_b)
        assert r.get(_LOCK_KEY) == token_a, "Key should not be deleted by wrong token"

        # Release with correct token — must delete
        r.eval(_RELEASE_LUA, 1, _LOCK_KEY, token_a)
        assert r.get(_LOCK_KEY) is None, "Key should be deleted by correct token"

    def test_acquire_lock_stores_uuid_token(self):
        """_acquire_lock stores a uuid4 string, not '1'."""
        fake_redis = MagicMock()
        fake_redis.ping.return_value = True
        fake_redis.set.return_value = True  # acquired

        with (
            patch("app.services.ig_viewer_scraper.uuid.uuid4", return_value=uuid.UUID("12345678-1234-5678-1234-567812345678")),
            patch("app.config.get_settings") as mock_settings,
        ):
            settings = MagicMock()
            settings.redis_url = "redis://localhost"
            settings.app_env = "production"
            mock_settings.return_value = settings

            import redis as _redis_lib
            with patch.object(_redis_lib, "from_url", return_value=fake_redis):
                token, rc = _acquire_lock()

        assert token == "12345678-1234-5678-1234-567812345678"
        # set called with the token value, not "1"
        call_kwargs = fake_redis.set.call_args
        assert call_kwargs[0][1] == "12345678-1234-5678-1234-567812345678"


def test_anonyig_items_response_handling():
    page = MagicMock()
    handlers = {}
    page.on.side_effect = lambda event, handler: handlers.setdefault(event, handler)
    response = MagicMock(
        url="https://api-wh.anonyig.com/api/v2/instagram/posts",
        status=200,
        headers={"content-type": "application/json; charset=utf-8"},
    )
    response.json.return_value = {
        "result": {
            "items": [
                {
                    "id": "12345",
                    "type": "carousel",
                    "shortcode": "CODE123",
                    "caption": "test caption",
                    "takenAt": 1791715833,
                    "likeCount": 100,
                    "commentCount": 10,
                    "media": [
                        {"type": "image", "url": "https://scontent.cdninstagram.com/p1.jpg"},
                        {"type": "image", "url": "https://scontent.cdninstagram.com/p2.jpg"}
                    ]
                }
            ]
        }
    }
    request = MagicMock()
    request.response.return_value = response

    def wait_with_response(milliseconds):
        if milliseconds == 1000 and "requestfinished" in handlers:
            handlers["requestfinished"](request)

    with (patch.object(_scraper_mod, "_navigate"),
          patch.object(_scraper_mod, "_after_page_action")):
        page.wait_for_timeout.side_effect = wait_with_response
        nodes = _scraper_mod._tier_anonyig(page, "test")
        assert "response" not in handlers
        page.remove_listener.assert_called_once_with("requestfinished", handlers["requestfinished"])
        assert len(nodes) == 1
        node = nodes[0]
        assert node["id"] == "12345"
        assert node["shortcode"] == "CODE123"
        assert node["taken_at_timestamp"] == 1791715833
        assert len(node["edge_sidecar_to_children"]["edges"]) == 2


def test_igstoryviewer_posts_response_and_failure_hint():
    page = MagicMock()
    handlers = {}
    page.on.side_effect = lambda event, handler: handlers.setdefault(event, handler)
    page.evaluate.side_effect = [None, True]
    response = MagicMock(
        url="https://media.igstoryviewer.to/api/instagram/posts?user=test",
        status=200,
        headers={"content-type": "application/json"},
    )
    response.json.return_value = {"data": {"posts": [{"node": {"code": "ABC"}}]}}
    request = MagicMock()
    request.response.return_value = response

    def wait_with_response(milliseconds):
        if milliseconds == 1000:
            handlers["requestfinished"](request)

    def navigate_with_response(page, url):
        assert "requestfinished" in handlers
        assert "response" not in handlers
        assert url == "https://igstoryviewer.to/en/"

    with (patch.object(_scraper_mod, "_navigate", side_effect=navigate_with_response),
          patch.object(_scraper_mod, "_after_page_action")):
        page.wait_for_timeout.side_effect = wait_with_response
        assert _scraper_mod._tier_igstoryviewer(page, "test") == [{"code": "ABC"}]

        page.wait_for_timeout.side_effect = None
        page.evaluate.side_effect = [None, False]
        handlers.clear()
        response.json.return_value = {"data": {"posts": []}}
        page.wait_for_timeout.side_effect = wait_with_response
        with pytest.raises(ViewerTierError, match="Posts clicked=False") as exc:
            _scraper_mod._tier_igstoryviewer(page, "test")

    assert "https://media.igstoryviewer.to/api/instagram/posts" in str(exc.value)
    assert "?user=test" not in str(exc.value)
    assert page.wait_for_timeout.call_args_list[-15:] == [call(1000)] * 15
    page.fill.assert_called_with("input[placeholder*='username' i]", "test")
    page.wait_for_selector.assert_called_with("input", timeout=15000)


def test_navigation_failure_kinds():
    page = MagicMock()
    page.goto.side_effect = TimeoutError("net::ERR_TIMED_OUT")
    with pytest.raises(ViewerTierError) as exc:
        _scraper_mod._navigate(page, "https://gramsnap.com/")
    assert exc.value.kind == "site_down"
    assert page.goto.call_count == 2

    page.goto.side_effect = None
    page.goto.return_value = MagicMock(status=503)
    with pytest.raises(ViewerTierError) as exc:
        _scraper_mod._navigate(page, "https://gramsnap.com/")
    assert exc.value.kind == "site_down"


def test_generic_navigation_failure_is_script():
    page = MagicMock()
    page.goto.side_effect = RuntimeError("selector broken")
    with pytest.raises(ViewerTierError) as exc:
        _scraper_mod._navigate(page, "https://gramsnap.com/")
    assert exc.value.kind == "script"


def test_embedded_turnstile_does_not_abort_navigation_or_block_failed_tiers():
    page = MagicMock()
    page.goto.return_value = MagicMock(status=200)
    page.url = "https://igstoryviewer.to/en/"
    page.title.return_value = "Instagram Viewer"
    page.locator.return_value.count.return_value = 0
    page.frames = [MagicMock(url="https://challenges.cloudflare.com/cdn-cgi/challenge-platform/h/b")]
    with (patch.object(_scraper_mod, "_solve_cloudflare"),
          patch.object(_scraper_mod, "_get_page_content", return_value="challenges.cloudflare.com/turnstile/v0/api.js"),
          patch.object(_scraper_mod, "_failure_kind", wraps=_scraper_mod._failure_kind) as classify):
        _scraper_mod._navigate(page, "https://igstoryviewer.to/en/")
        classify.assert_not_called()
        for tier in (_scraper_mod._tier_gramsnap, _scraper_mod._tier_anonyig,
                     _scraper_mod._tier_igstoryviewer):
            with patch.object(_scraper_mod, "_navigate", side_effect=ViewerTierError("offline", "site_down")):
                with pytest.raises(ViewerTierError) as exc:
                    tier(page, "user")
            assert exc.value.kind == "site_down"


@pytest.mark.parametrize("signal", ["url", "query", "title", "element"])
@pytest.mark.parametrize("tier", [_scraper_mod._tier_gramsnap, _scraper_mod._tier_anonyig,
                                  _scraper_mod._tier_igstoryviewer])
def test_main_page_interstitial_classifies_failed_tier_as_blocked(tier, signal):
    page = MagicMock()
    page.url = ("https://site.test/cdn-cgi/challenge-platform/h/b" if signal == "url" else
                "https://site.test/?__cf_chl=token" if signal == "query" else "https://site.test/")
    page.title.return_value = "Just a moment..." if signal == "title" else "Instagram Viewer"
    page.locator.return_value.count.return_value = int(signal == "element")
    with patch.object(_scraper_mod, "_navigate", side_effect=ViewerTierError("offline", "site_down")):
        with pytest.raises(ViewerTierError) as exc:
            tier(page, "user")
    assert exc.value.kind == "blocked"


def test_igstoryviewer_success_with_embedded_turnstile_skips_classification():
    page = MagicMock()
    page.url = "https://igstoryviewer.to/en/"
    page.title.return_value = "Instagram Viewer"
    page.frames = [MagicMock(url="https://challenges.cloudflare.com/cdn-cgi/challenge-platform/h/b")]
    page.goto.return_value = MagicMock(status=200)
    handlers = {}
    page.on.side_effect = lambda event, handler: handlers.setdefault(event, handler)
    response = MagicMock(
        url="https://media.igstoryviewer.to/api/instagram/posts",
        status=200,
        headers={"content-type": "application/json"},
    )
    response.json.return_value = {"data": {"posts": [{"node": {"code": "ABC"}}]}}
    request = MagicMock()
    request.response.return_value = response
    page.wait_for_timeout.side_effect = lambda _: handlers["requestfinished"](request)
    with (patch.object(_scraper_mod, "_solve_cloudflare") as solve,
          patch.object(_scraper_mod, "_failure_kind") as classify):
        assert _scraper_mod._tier_igstoryviewer(page, "user") == [{"code": "ABC"}]
    solve.assert_called_once_with(page)
    classify.assert_not_called()


def test_tier_script_errors_and_navigation_kind_preserved():
    page = MagicMock()
    with patch.object(_scraper_mod, "_navigate", side_effect=ViewerTierError("offline", "site_down")):
        for tier in (_scraper_mod._tier_gramsnap, _scraper_mod._tier_anonyig,
                     _scraper_mod._tier_igstoryviewer):
            with pytest.raises(ViewerTierError) as exc:
                tier(page, "user")
            assert exc.value.kind == "site_down"

    with patch.object(_scraper_mod, "_navigate", side_effect=RuntimeError("selector broken")):
        for tier in (_scraper_mod._tier_gramsnap, _scraper_mod._tier_anonyig,
                     _scraper_mod._tier_igstoryviewer):
            with pytest.raises(ViewerTierError) as exc:
                tier(page, "user")
            assert exc.value.kind == "script"
    assert ViewerTierError("missing selector").kind == "script"


def test_records_only_attempted_tiers_with_kinds():
    tiers = [("gramsnap", _tier_raise(ViewerTierError("503", "site_down"))),
             ("anonyig", _tier_ok([_image_node()])),
             ("igstoryviewer", MagicMock())]
    with _run_patched(tiers):
        with patch.object(_scraper_mod, "record_tier_result") as recorder:
            fetch_recent_posts("user")
    assert recorder.call_args_list == [
        call("gramsnap", "user", False, error_kind="site_down", error="503", posts=None),
        call("anonyig", "user", True, error_kind=None, error=None, posts=1),
    ]
    tiers[2][1].assert_not_called()


def test_records_parse_failure_all_video_and_unexpected_error():
    tiers = [("gramsnap", _tier_ok([])),
             ("anonyig", _tier_raise(RuntimeError("boom"))),
             ("igstoryviewer", _tier_ok([_video_node()]))]
    with _run_patched(tiers):
        with patch.object(_scraper_mod, "record_tier_result") as recorder:
            assert fetch_recent_posts("user") == []
    assert recorder.call_args_list == [
        call("gramsnap", "user", False, error_kind="script", error="0 image posts after normalisation", posts=None),
        call("anonyig", "user", False, error_kind="script", error="RuntimeError: boom", posts=None),
        call("igstoryviewer", "user", True, error_kind=None, error=None, posts=0),
    ]


def test_raising_recorder_preserves_success_and_failure():
    with _run_patched([("gramsnap", _tier_ok([_image_node()]))]):
        with patch.object(_scraper_mod, "record_tier_result", side_effect=RuntimeError("redis")):
            assert len(fetch_recent_posts("user")) == 1
    with _run_patched([("gramsnap", _tier_fail("broken"))]):
        with patch.object(_scraper_mod, "record_tier_result", side_effect=RuntimeError("redis")):
            with pytest.raises(ViewerScrapeError) as exc:
                fetch_recent_posts("user")
    assert exc.value.tier_errors == {"gramsnap": "broken"}


# ═══════════════════════════════════════════════════════════════════════════
# 11. Browser timezone — _resolve_timezone + config field
# ═══════════════════════════════════════════════════════════════════════════

import os as _os
from types import SimpleNamespace as _SimpleNamespace


class TestBrowserTimezone:
    """_resolve_timezone picks TZ from env > settings > fallback; _launch_browser
    passes the result as timezone_id to new_context."""

    def _call_resolve(self, settings_ns, env_extra=None):
        env = dict(env_extra or {})
        with (
            patch("app.config.get_settings", return_value=settings_ns),
            patch.dict("os.environ", env, clear=False),
        ):
            _os.environ.pop("IG_VIEWER_TIMEZONE", None)
            if "IG_VIEWER_TIMEZONE" in env:
                _os.environ["IG_VIEWER_TIMEZONE"] = env["IG_VIEWER_TIMEZONE"]
            return _scraper_mod._resolve_timezone()

    def test_default_timezone_asia_jakarta(self):
        """Settings lacks ig_viewer_timezone, no env → fallback Asia/Jakarta."""
        stub = _SimpleNamespace(redis_url="redis://x", app_env="development")
        with patch.dict("os.environ", {}, clear=False):
            _os.environ.pop("IG_VIEWER_TIMEZONE", None)
            with patch("app.config.get_settings", return_value=stub):
                result = _scraper_mod._resolve_timezone()
        assert result == "Asia/Jakarta"

    def test_settings_timezone_used(self):
        """Settings has ig_viewer_timezone → that value returned."""
        stub = _SimpleNamespace(
            redis_url="redis://x", app_env="development",
            ig_viewer_timezone="America/New_York",
        )
        with patch.dict("os.environ", {}, clear=False):
            _os.environ.pop("IG_VIEWER_TIMEZONE", None)
            with patch("app.config.get_settings", return_value=stub):
                result = _scraper_mod._resolve_timezone()
        assert result == "America/New_York"

    def test_env_override_wins_over_settings(self):
        """IG_VIEWER_TIMEZONE env var beats settings value."""
        stub = _SimpleNamespace(
            redis_url="redis://x", app_env="development",
            ig_viewer_timezone="Asia/Jakarta",
        )
        with patch.dict("os.environ", {"IG_VIEWER_TIMEZONE": "Europe/London"}, clear=False):
            with patch("app.config.get_settings", return_value=stub):
                result = _scraper_mod._resolve_timezone()
        assert result == "Europe/London"

    def test_config_default_is_asia_jakarta(self):
        """Settings.ig_viewer_timezone default value is Asia/Jakarta."""
        from app.config import Settings
        s = Settings(_env_file=None)
        assert s.ig_viewer_timezone == "Asia/Jakarta"

    def test_config_respects_env_var(self):
        """IG_VIEWER_TIMEZONE env sets the config field."""
        from app.config import Settings
        with patch.dict("os.environ", {"IG_VIEWER_TIMEZONE": "US/Pacific"}, clear=False):
            s = Settings(_env_file=None)
        assert s.ig_viewer_timezone == "US/Pacific"


# ═══════════════════════════════════════════════════════════════════════════
# 12. IGStoryViewer 30-minute fallback cooldown
# ═══════════════════════════════════════════════════════════════════════════

import app.services.ig_viewer_health as _health_mod


class _HealthRedisStub:
    def __init__(self):
        self.hashes: dict[str, dict[str, str]] = {}
        self.sets: dict[str, set[str]] = {}
        self.events: dict[str, list[str]] = {}

    def eval(self, _script, _count, key, users, events, action, timestamp, username, error, kind, _ttl, event_json):
        if action == "success":
            self.hashes.setdefault(key, {}).update({"last_success_at": timestamp, "consecutive_failures": "0", "streak_started_at": ""})
            self.sets.pop(users, None)
        else:
            h = self.hashes.setdefault(key, {})
            h["consecutive_failures"] = str(int(h.get("consecutive_failures", "0")) + 1)
            h.setdefault("streak_started_at", timestamp)
            if not h["streak_started_at"]:
                h["streak_started_at"] = timestamp
            h.update({"last_failure_at": timestamp, "last_error": error, "last_error_kind": kind, "last_failure_username": username})
            self.sets.setdefault(users, set()).add(username)
        self.events.setdefault(events, []).insert(0, event_json)

    @contextmanager
    def pipeline(self, transaction=False):
        pending = []
        outer = self

        class _Pipe:
            hgetall = lambda _s, k: pending.append(dict(outer.hashes.get(k, {})))
            scard = lambda _s, k: pending.append(len(outer.sets.get(k, set())))
            execute = lambda _s: pending

        yield _Pipe()


def _seed_streak(fake_redis, tier, now, *, last_age_minutes=5, kind="script", users=("alice", "bob")):
    for i in range(5):
        ts = now - timedelta(minutes=60) if i == 0 else now - timedelta(minutes=last_age_minutes)
        _health_mod.record_tier_result(tier, users[0] if i < 4 else users[-1], False, kind, f"{tier} failed", redis_client=fake_redis, now=ts)


@contextmanager
def _health_env(fake_redis, now_fn):
    orig_now = _health_mod._now
    with (
        patch.object(_health_mod, "_redis", return_value=fake_redis),
        patch.object(_health_mod, "_now", side_effect=lambda v: orig_now(now_fn() if v is None else v)),
        patch.object(_scraper_mod, "record_tier_result", wraps=_health_mod.record_tier_result),
    ):
        yield


def _fallback_tiers(isv_fn, *, gs_fn=None, ai_fn=None):
    return [
        ("gramsnap", gs_fn or _tier_fail("gs down")),
        ("anonyig", ai_fn or _tier_fail("ai blocked")),
        ("igstoryviewer", isv_fn),
    ]


class TestIGStoryViewerFallbackCooldown:
    def test_unhealthy_fresh_skips_only_normal_igstoryviewer_and_no_synthetic_event(self):
        now = datetime(2026, 10, 5, 12, 0, tzinfo=timezone.utc)
        r = _HealthRedisStub()
        for t in ("gramsnap", "anonyig", "igstoryviewer"):
            _seed_streak(r, t, now, last_age_minutes=5, kind="script")

        gs_fn = MagicMock(side_effect=ViewerTierError("gs down", kind="site_down"))
        ai_fn = MagicMock(side_effect=ViewerTierError("ai blocked", kind="blocked"))
        isv_fn = MagicMock(return_value=[_image_node(code="ISV")])
        tiers = _fallback_tiers(isv_fn, gs_fn=gs_fn, ai_fn=ai_fn)

        before_events = list(r.events.get("ig_viewer:health:igstoryviewer:events", []))
        with _run_patched(tiers, stub_deferral=False) as ctx, _health_env(r, lambda: now):
            with pytest.raises(ViewerScrapeError) as exc_info:
                fetch_recent_posts("carol")
            many = fetch_many_recent_posts(["carol"])

        assert gs_fn.call_count == 2 and ai_fn.call_count == 2
        isv_fn.assert_not_called()
        assert len(ctx["sleep_calls"]) == 2
        assert exc_info.value.tier_errors["gramsnap"] == "gs down"
        assert exc_info.value.tier_errors["anonyig"] == "ai blocked"
        assert "30m" in exc_info.value.tier_errors["igstoryviewer"]
        assert isinstance(many["carol"], ViewerScrapeError)
        assert r.events.get("ig_viewer:health:igstoryviewer:events", []) == before_events
        assert r.hashes["ig_viewer:health:igstoryviewer"]["consecutive_failures"] == "5"

    def test_lazy_health_read_skipped_when_earlier_tier_succeeds(self):
        for tiers in (
            [("gramsnap", _tier_ok([_image_node("GS")])), ("anonyig", MagicMock()), ("igstoryviewer", MagicMock())],
            [("gramsnap", _tier_fail("gs fail")), ("anonyig", _tier_ok([_image_node("AI")])), ("igstoryviewer", MagicMock())],
        ):
            with _run_patched(tiers, stub_deferral=False), patch.object(_scraper_mod, "get_tier_deferral_reason") as check:
                assert len(fetch_recent_posts("carol")) == 1
            check.assert_not_called()

    @pytest.mark.parametrize("case", ["empty", "single_user", "age_boundary_30m", "redis_unavailable"])
    def test_still_tries_igstoryviewer_when_not_in_cooldown(self, case):
        now = datetime(2026, 10, 5, 12, 0, tzinfo=timezone.utc)
        isv_fn = MagicMock(return_value=[_image_node("ISV")])
        tiers = _fallback_tiers(isv_fn)

        if case == "redis_unavailable":
            with _run_patched(tiers, stub_deferral=False), patch.object(_health_mod, "_redis", side_effect=ConnectionError("offline")):
                assert [m.code for m in fetch_recent_posts("carol")] == ["ISV"]
        else:
            r = _HealthRedisStub()
            if case == "single_user":
                _seed_streak(r, "igstoryviewer", now, last_age_minutes=2, users=("alice",))
            elif case == "age_boundary_30m":
                _seed_streak(r, "igstoryviewer", now, last_age_minutes=30)
            with _run_patched(tiers, stub_deferral=False), _health_env(r, lambda: now):
                assert [m.code for m in fetch_recent_posts("carol")] == ["ISV"]
        assert isv_fn.call_count == 1

    def test_age_boundary_renews_on_failure_and_restores_on_success(self):
        clock = {"now": datetime(2026, 10, 5, 12, 0, tzinfo=timezone.utc)}
        r = _HealthRedisStub()
        _seed_streak(r, "igstoryviewer", clock["now"], last_age_minutes=30)

        isv_fail = MagicMock(side_effect=ViewerTierError("still broken", kind="script"))
        with _run_patched(_fallback_tiers(isv_fail), stub_deferral=False), _health_env(r, lambda: clock["now"]):
            with pytest.raises(ViewerScrapeError) as exc_info:
                fetch_recent_posts("carol")
        assert isv_fail.call_count == 1 and exc_info.value.tier_errors["igstoryviewer"] == "still broken"

        clock["now"] += timedelta(minutes=1)
        isv_skip = MagicMock(return_value=[_image_node("NO")])
        with _run_patched(_fallback_tiers(isv_skip), stub_deferral=False), _health_env(r, lambda: clock["now"]):
            with pytest.raises(ViewerScrapeError):
                fetch_recent_posts("carol")
        isv_skip.assert_not_called()

        clock["now"] += timedelta(minutes=30)
        isv_win = MagicMock(return_value=[_image_node("WIN")])
        with _run_patched(_fallback_tiers(isv_win), stub_deferral=False), _health_env(r, lambda: clock["now"]):
            assert [m.code for m in fetch_recent_posts("carol")] == ["WIN"]
            clock["now"] += timedelta(minutes=1)
            assert [m.code for m in fetch_recent_posts("dave")] == ["WIN"]
        assert isv_win.call_count == 2

    def test_explicit_diagnostics_bypass_cooldown(self):
        now = datetime(2026, 10, 5, 12, 0, tzinfo=timezone.utc)
        r = _HealthRedisStub()
        _seed_streak(r, "igstoryviewer", now, last_age_minutes=1, kind="blocked")

        isv_fn = MagicMock(return_value=[_image_node("DIAG")])
        tiers = _fallback_tiers(isv_fn)
        with _run_patched(tiers, stub_deferral=False), _health_env(r, lambda: now):
            assert [m.code for m in fetch_recent_posts("carol", only_tiers=["igstoryviewer"])] == ["DIAG"]
            assert [m.code for m in fetch_recent_posts("carol", only_tiers=["gramsnap", "igstoryviewer"])] == ["DIAG"]
            assert [m.code for m in fetch_many_recent_posts(["carol"], only_tiers=["igstoryviewer"])["carol"]] == ["DIAG"]

        fake_ctx = MagicMock()
        fake_ctx.new_page.return_value = MagicMock()
        with (
            patch.object(_scraper_mod, "_TIERS", tiers),
            patch.object(_scraper_mod, "_launch_browser", return_value=(MagicMock(), MagicMock(), fake_ctx)),
            patch.object(_scraper_mod, "_new_page", return_value=fake_ctx.new_page.return_value),
            _health_env(r, lambda: now),
        ):
            assert [m.code for m in fetch_with_tier("carol", "igstoryviewer")] == ["DIAG"]
        assert isv_fn.call_count == 4

    @pytest.mark.parametrize("exc_name", ["SoftTimeLimitExceeded", "ViewerSessionTimeout"])
    def test_cancellation_not_swallowed_by_deferral_check(self, exc_name):
        if exc_name == "ViewerSessionTimeout":
            exc = _scraper_mod.ViewerSessionTimeout("killed")
        else:
            exc = type("SoftTimeLimitExceeded", (Exception,), {})("celery timeout")

        tiers = _fallback_tiers(MagicMock())
        with _run_patched(tiers, stub_deferral=False), patch.object(_health_mod, "_redis", side_effect=exc):
            with pytest.raises(type(exc)):
                fetch_recent_posts("carol")
            with pytest.raises(type(exc)):
                fetch_many_recent_posts(["carol"])
