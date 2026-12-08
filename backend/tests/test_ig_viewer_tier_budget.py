"""Tests for per-tier wall-clock budgets in ig_viewer_scraper.

No real browser, no network, no Redis: uses fake page/frame objects whose waits
advance a monkeypatched time.monotonic clock.
"""

from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

import app.services.ig_viewer_scraper as scraper
from app.services.ig_viewer_scraper import (
    TIER_BUDGET_S,
    ViewerScrapeError,
    ViewerSessionTimeout,
    ViewerTierError,
    _fetch_for_username,
    _solve_cloudflare,
    _tier_igstoryviewer,
)


class FakeClock:
    def __init__(self, start: float = 1000.0):
        self.now = start

    def monotonic(self) -> float:
        return self.now

    def advance_ms(self, ms: int) -> None:
        self.now += ms / 1000.0


class FakeFrameElement:
    def __init__(self, *, visible: bool = False, box: dict | None = None):
        self._visible = visible
        self._box = box or {}

    def is_visible(self) -> bool:
        return self._visible

    def bounding_box(self) -> dict:
        return dict(self._box)


class FakeFrame:
    def __init__(self, clock: FakeClock, *, visible: bool = False, load_hang_ms: int = 0):
        self.clock = clock
        self.load_state_calls: list[tuple[str | None, dict, float]] = []
        self._element = FakeFrameElement(visible=visible)
        self._load_hang_ms = load_hang_ms

    def wait_for_load_state(self, state: str | None = None, **kwargs) -> None:
        remaining_before = self.clock.now
        self.load_state_calls.append((state, dict(kwargs), remaining_before))
        if self._load_hang_ms > 0:
            step = min(self._load_hang_ms, kwargs.get("timeout", self._load_hang_ms))
            self.clock.advance_ms(step)
            if "timeout" in kwargs and self._load_hang_ms > kwargs["timeout"]:
                raise TimeoutError("iframe wait_for_load_state timed out")

    def frame_element(self) -> FakeFrameElement:
        return self._element


class FakeLocator:
    def __init__(self, *, texts: list[str] | None = None, count_val: int = 0, box: dict | None = None):
        self._texts = texts or []
        self._count_val = count_val
        self._box = box or {}
        self.last = SimpleNamespace(bounding_box=lambda: dict(self._box))

    def all_inner_texts(self) -> list[str]:
        return list(self._texts)

    def count(self) -> int:
        return self._count_val


class FakePage:
    def __init__(
        self,
        clock: FakeClock,
        *,
        html: str = "<html><body>ok</body></html>",
        cf_frame: FakeFrame | None = None,
        load_hang_ms: int = 0,
        selector_hang_ms: int = 0,
    ):
        self.clock = clock
        self.html = html
        self.url = "https://igstoryviewer.to/en/"
        self.context = SimpleNamespace(_ig_stealth_script=None)
        self.mouse = SimpleNamespace(move=lambda *a, **kw: None, click=lambda *a, **kw: None)
        self._cf_frame = cf_frame
        self._load_hang_ms = load_hang_ms
        self._selector_hang_ms = selector_hang_ms
        self._handlers: dict = {}

        self.timeout_calls: list[tuple[int, float]] = []
        self.load_state_calls: list[tuple[str | None, dict, float]] = []
        self.selector_calls: list[tuple[str, dict, float]] = []
        self.goto_calls: list[tuple[str, dict, float]] = []

    def on(self, event: str, handler) -> None:
        self._handlers[event] = handler

    def goto(self, url: str, **kwargs):
        self.goto_calls.append((url, dict(kwargs), self.clock.now))
        return SimpleNamespace(status=200)

    def content(self) -> str:
        return self.html

    def title(self) -> str:
        if "<title>Just a moment...</title>" in self.html:
            return "Just a moment..."
        return "Instagram Viewer"

    def frame(self, url=None):
        return self._cf_frame

    def locator(self, selector: str) -> FakeLocator:
        return FakeLocator()

    def fill(self, selector: str, value: str) -> None:
        return None

    def evaluate(self, script: str):
        return False

    def wait_for_timeout(self, ms: int) -> None:
        self.timeout_calls.append((ms, self.clock.now))
        self.clock.advance_ms(ms)

    def wait_for_load_state(self, state: str | None = None, **kwargs) -> None:
        self.load_state_calls.append((state, dict(kwargs), self.clock.now))
        if self._load_hang_ms > 0:
            step = min(self._load_hang_ms, kwargs.get("timeout", self._load_hang_ms))
            self.clock.advance_ms(step)
            if "timeout" in kwargs and self._load_hang_ms > kwargs["timeout"]:
                raise TimeoutError("wait_for_load_state timed out")

    def wait_for_selector(self, selector: str, **kwargs) -> None:
        self.selector_calls.append((selector, dict(kwargs), self.clock.now))
        if self._selector_hang_ms > 0:
            step = min(self._selector_hang_ms, kwargs.get("timeout", self._selector_hang_ms))
            self.clock.advance_ms(step)
            if "timeout" in kwargs and self._selector_hang_ms > kwargs["timeout"]:
                raise TimeoutError("wait_for_selector timed out")

    def close(self) -> None:
        pass

    def set_default_navigation_timeout(self, ms: int) -> None:
        self.default_navigation_timeout = ms

    def set_default_timeout(self, ms: int) -> None:
        self.default_timeout = ms


def _image_node(code: str = "POST1") -> dict:
    return {
        "id": "101",
        "shortcode": code,
        "__typename": "GraphImage",
        "is_video": False,
        "display_url": "https://cdninstagram.com/img.jpg",
        "taken_at_timestamp": 1700000000,
        "edge_media_to_caption": {"edges": [{"node": {"text": "caption"}}]},
    }


@contextmanager
def _fake_time_env(clock: FakeClock):
    with (
        patch.object(scraper.time, "monotonic", side_effect=clock.monotonic),
        patch.object(scraper.time, "sleep", side_effect=lambda s: clock.advance_ms(int(s * 1000))),
    ):
        yield


def test_tier_budget_constant_is_150():
    assert TIER_BUDGET_S == 150


def test_igstoryviewer_stops_after_budget_with_tier_budget_exceeded():
    clock = FakeClock(1000.0)
    # Slow page: wait_for_load_state burns 40s each time (_wait_for_stability x 2 + CF networkidle),
    # then polling loop burns the rest until the 150s budget expires.
    page = FakePage(clock, load_hang_ms=40_000)
    deadline = clock.monotonic() + TIER_BUDGET_S

    with _fake_time_env(clock):
        with pytest.raises(ViewerTierError, match="igstoryviewer: tier budget exceeded"):
            _tier_igstoryviewer(page, "f1user", deadline=deadline)

    assert clock.now - 1000.0 <= TIER_BUDGET_S + 0.001
    # Every wait_for_load_state and wait_for_timeout respected remaining budget
    for _state, kwargs, called_at in page.load_state_calls:
        assert "timeout" in kwargs
        assert kwargs["timeout"] <= 30000
        assert kwargs["timeout"] <= int((deadline - called_at) * 1000) + 1
    for ms, called_at in page.timeout_calls:
        assert ms <= int((deadline - called_at) * 1000) + 1


def test_igstoryviewer_polling_loop_stops_at_deadline_when_no_posts_arrive():
    clock = FakeClock(500.0)
    page = FakePage(clock)

    def slow_navigate(pg, url, deadline=None, tier="viewer"):
        clock.advance_ms(145_500)

    deadline = clock.monotonic() + TIER_BUDGET_S
    with _fake_time_env(clock), patch.object(scraper, "_navigate", side_effect=slow_navigate):
        with pytest.raises(ViewerTierError, match="igstoryviewer: tier budget exceeded"):
            _tier_igstoryviewer(page, "f1user", deadline=deadline)

    assert clock.now == pytest.approx(500.0 + TIER_BUDGET_S, abs=0.002)
    # Polling wait_for_timeout calls were capped to remaining budget (e.g., final wait < 1000ms)
    assert any(ms < 1000 for ms, _ in page.timeout_calls)
    for ms, called_at in page.timeout_calls:
        assert ms <= int((deadline - called_at) * 1000) + 1


def test_budget_exceeded_counts_as_tier_failure_and_next_tier_runs():
    clock = FakeClock(2000.0)
    pages_created: list[FakePage] = []
    ctx = MagicMock()

    def make_page():
        pg = FakePage(clock)
        pages_created.append(pg)
        return pg

    ctx.new_page.side_effect = make_page

    def stuck_tier(page, username, deadline=None):
        assert deadline is not None
        assert deadline == pytest.approx(clock.now + TIER_BUDGET_S)
        # Simulate burning the full tier budget
        while clock.monotonic() < deadline:
            scraper._wait_timeout(page, 1000, deadline, "igstoryviewer")
        raise AssertionError("should have raised before exiting loop")

    next_tier_deadlines: list[float | None] = []

    def healthy_tier(page, username, deadline=None):
        next_tier_deadlines.append(deadline)
        return [_image_node("WIN1")]

    tiers = [("igstoryviewer", stuck_tier), ("gramsnap", healthy_tier)]

    with (
        _fake_time_env(clock),
        patch.object(scraper, "record_tier_result") as recorder,
    ):
        medias = _fetch_for_username(ctx, "f1user", 5, tiers)

    assert len(medias) == 1
    assert medias[0].code == "WIN1"
    assert len(next_tier_deadlines) == 1
    assert next_tier_deadlines[0] is not None
    assert recorder.call_args_list[0].args == ("igstoryviewer", "f1user", False)
    assert "tier budget exceeded" in recorder.call_args_list[0].kwargs["error"]
    assert recorder.call_args_list[1].args == ("gramsnap", "f1user", True)


def test_all_tiers_exceeding_budget_raises_viewer_scrape_error_not_watchdog():
    clock = FakeClock(3000.0)
    ctx = MagicMock()
    ctx.new_page.side_effect = lambda: FakePage(clock)

    def stuck_tier_factory(name: str):
        def _fn(page, username, deadline=None):
            while True:
                scraper._wait_timeout(page, 10_000, deadline, name)
        return _fn

    tiers = [
        ("gramsnap", stuck_tier_factory("gramsnap")),
        ("anonyig", stuck_tier_factory("anonyig")),
        ("igstoryviewer", stuck_tier_factory("igstoryviewer")),
    ]

    with (
        _fake_time_env(clock),
        patch.object(scraper, "record_tier_result") as recorder,
    ):
        with pytest.raises(ViewerScrapeError) as exc_info:
            _fetch_for_username(ctx, "f1user", 5, tiers)

    assert not isinstance(exc_info.value, ViewerSessionTimeout)
    assert set(exc_info.value.tier_errors.keys()) == {"gramsnap", "anonyig", "igstoryviewer"}
    for name, msg in exc_info.value.tier_errors.items():
        assert msg == f"{name}: tier budget exceeded"
    assert recorder.call_count == 3


def test_deadline_none_keeps_old_behaviour_igstoryviewer():
    clock = FakeClock(100.0)
    page = FakePage(clock)

    with (
        _fake_time_env(clock),
        patch.object(scraper, "_navigate"),
        patch.object(scraper, "_after_page_action"),
    ):
        with pytest.raises(ViewerTierError, match="igstoryviewer: no posts captured"):
            _tier_igstoryviewer(page, "f1user")

    # Full 20 + 15 = 35 iterations of 1000ms ran even without a deadline
    assert [ms for ms, _ in page.timeout_calls] == [1000] * 35
    # selector timeout kept exact old 15000ms
    assert page.selector_calls == [("input", {"timeout": 15000}, 100.0)]


def test_deadline_none_keeps_old_behaviour_cloudflare():
    clock = FakeClock(100.0)
    # Non-interactive CF challenge that never clears -> runs full 30 attempts
    page = FakePage(clock, html="<title>Just a moment...</title>")

    with _fake_time_env(clock):
        _solve_cloudflare(page)

    assert [ms for ms, _ in page.timeout_calls] == [1000] * 30
    # Unparameterized wait_for_load_state() calls inside non-interactive loop have no timeout kwarg
    loop_load_calls = [kw for st, kw, _ in page.load_state_calls if st is None]
    assert len(loop_load_calls) == 30
    assert all("timeout" not in kw for kw in loop_load_calls)


def test_cloudflare_non_interactive_respects_deadline_and_caps_timeouts():
    clock = FakeClock(400.0)
    page = FakePage(clock, html="<title>Just a moment...</title>")
    deadline = clock.monotonic() + 3.4

    with _fake_time_env(clock):
        with pytest.raises(ViewerTierError, match="igstoryviewer: tier budget exceeded"):
            _solve_cloudflare(page, deadline=deadline, tier="igstoryviewer")

    assert clock.now == pytest.approx(403.4, abs=0.002)
    for _state, kwargs, called_at in page.load_state_calls:
        assert "timeout" in kwargs
        rem_ms = int((deadline - called_at) * 1000)
        assert kwargs["timeout"] <= min(30000, max(1, rem_ms))
    for ms, called_at in page.timeout_calls:
        rem_ms = int((deadline - called_at) * 1000)
        assert ms <= max(1, rem_ms)


def test_cloudflare_spinner_and_iframe_loops_respect_deadline_and_cap_iframe_timeout():
    clock = FakeClock(700.0)
    cf_frame = FakeFrame(clock, visible=False, load_hang_ms=500)
    page = FakePage(
        clock,
        html="<html>cType: 'interactive' Verifying you are human.</html>",
        cf_frame=cf_frame,
    )
    # After 2 spinner loops (1000ms), clear "Verifying you are human." so iframe loop runs
    orig_content = page.content

    def dynamic_content():
        if len(page.timeout_calls) >= 2:
            return "<html>cType: 'interactive' <title>Just a moment...</title></html>"
        return orig_content()

    page.content = dynamic_content  # type: ignore[method-assign]
    deadline = clock.monotonic() + 2.3

    with _fake_time_env(clock):
        with pytest.raises(ViewerTierError, match="cloudflare: tier budget exceeded"):
            _solve_cloudflare(page, deadline=deadline)

    assert clock.now == pytest.approx(702.3, abs=0.002)
    assert len(cf_frame.load_state_calls) == 1
    state, kwargs, called_at = cf_frame.load_state_calls[0]
    assert state == "load"
    assert "timeout" in kwargs
    assert kwargs["timeout"] <= min(30000, int((deadline - called_at) * 1000))


def test_waits_receive_timeout_capped_by_remaining_budget_and_page_default():
    # Case 1: Large remaining budget (100s) -> capped at page default (30000) / selector (15000)
    clock_large = FakeClock(1000.0)
    page_large = FakePage(clock_large)
    deadline_large = clock_large.monotonic() + 100.0

    with _fake_time_env(clock_large):
        scraper._wait_for_stability(page_large, deadline=deadline_large, tier="igstoryviewer")
        assert all(kw["timeout"] == 30000 for _, kw, _ in page_large.load_state_calls)

    # Case 2: Small remaining budget (4.2s) -> wait_for_load_state and wait_for_selector capped <= remaining_ms
    clock_small = FakeClock(1000.0)
    page_small = FakePage(clock_small)
    deadline_small = clock_small.monotonic() + 4.2

    def short_navigate(pg, url, deadline=None, tier="viewer"):
        scraper._wait_for_stability(pg, deadline=deadline, tier=tier)

    with _fake_time_env(clock_small), patch.object(scraper, "_navigate", side_effect=short_navigate):
        with pytest.raises(ViewerTierError, match="igstoryviewer: tier budget exceeded"):
            _tier_igstoryviewer(page_small, "f1user", deadline=deadline_small)

    for _st, kw, called_at in page_small.load_state_calls:
        assert kw["timeout"] <= min(30000, int((deadline_small - called_at) * 1000))
    assert len(page_small.selector_calls) == 1
    _sel, sel_kw, sel_at = page_small.selector_calls[0]
    assert sel_kw["timeout"] <= min(15000, int((deadline_small - sel_at) * 1000))
