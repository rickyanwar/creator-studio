"""Unit tests for the candidate photos and the people a news poster shows."""
from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from celery.exceptions import SoftTimeLimitExceeded

from app.services import speaker_design
from app.services.local_layout import photo_sources
from app.services.local_layout.photo_sources import poster_main_photos, select_poster_people
from app.services.local_layout.roles import RoleDecision
from app.services.pro_poster.pipeline import promote_secondary
from app.services.pro_poster.types import EventContext, PhotoCandidate, PhotoCheck, PhotoSelection, PosterBrief, Subject

HERO, SECOND, THIRD = "Lewis Hamilton", "Fred Vasseur", "Toto Wolff"


def _brief(*names: str) -> PosterBrief:
    roles = ("hero", "secondary", "mentioned")
    return PosterBrief(
        job_id=1, subjects=tuple(Subject(name=n, role=r) for n, r in zip(names, roles)),
        event=EventContext(series="Formula 1"), story_type="quote", mood="neutral", badge_label="F1 NEWS",
    )


def _cand(path: str, *, role: str = "hero", source: str = "gallery") -> PhotoCandidate:
    return PhotoCandidate(source=source, gallery_image_id=None, path_or_url=path, role=role)


def _chk(path: str, *, role: str = "hero", person: str = "yes", event: str = "yes", **kw) -> PhotoCheck:
    return PhotoCheck(
        candidate=_cand(path, role=role), person=person, event_match=event,
        obstructed=kw.get("obstructed", False), watermark=kw.get("watermark", False), quality=kw.get("quality", 4),
    )


@pytest.fixture
def gallery():
    """Fake gallery: `candidates[hero]` per person, `checks[path]` overrides the verdict, `checked` records calls."""
    state = SimpleNamespace(candidates={}, checks={}, checked=[], selections={}, selected=[])

    def check(cand, brief, *, story=None):
        state.checked.append((brief.subjects[0].name, cand.path_or_url))
        return state.checks.get(cand.path_or_url) or _chk(cand.path_or_url)

    def select(_db, brief, *, story=None, **_):
        state.selected.append(brief.subjects[0].name)
        return state.selections.get(brief.subjects[0].name, PhotoSelection(hero=None))

    with patch("app.services.pro_poster.photos.gather_candidates", side_effect=lambda _db, b, **_: state.candidates.get(b.subjects[0].name, [])), \
         patch("app.services.pro_poster.photos.check_photo", side_effect=check), \
         patch("app.services.pro_poster.photos.select_photos", side_effect=select):
        yield state


def _paths(found) -> list[str]:
    return [p.path for p in found]


# ── poster_main_photos ────────────────────────────────────────────────────────


def test_checked_photos_come_first_in_order_then_extra_gallery_photos(gallery):
    selection = PhotoSelection(
        hero=_chk("hero"), portrait=_chk("portrait", event="no"),
        context=(_chk("ctx_hero"), _chk("ctx_car", role="context")),
        rejected=(_chk("rejected_ok", event="unsure"), _chk("hero")),
    )
    gallery.candidates[HERO] = [_cand("hero"), _cand("extra1"), _cand("car", role="context"), _cand("story", source="story"), _cand("extra2")]
    found = poster_main_photos(None, _brief(HERO), selection, HERO, "story", limit=6)
    assert _paths(found) == ["hero", "portrait", "ctx_hero", "rejected_ok", "extra1", "extra2"]
    assert {p.subject for p in found} == {HERO}
    assert sorted(path for _, path in gallery.checked) == ["extra1", "extra2"]


def test_unsuitable_rejected_photos_are_never_used_or_checked_again(gallery):
    rejected = (
        _chk("other_event", event="no"), _chk("other_person", person="no"), _chk("unsure", person="unsure"),
        _chk("blocked", obstructed=True), _chk("logo", watermark=True), _chk("blurry", quality=2),
    )
    selection = PhotoSelection(hero=None, rejected=rejected, face_ref=_chk("face_ref", event="no"))
    gallery.candidates[HERO] = [_cand(c.candidate.path_or_url) for c in (*rejected, selection.face_ref)]
    assert poster_main_photos(None, _brief(HERO), selection, HERO, "story") == []
    assert gallery.checked == []


def test_extra_checks_are_limited_and_keep_only_usable_photos(gallery):
    gallery.candidates[HERO] = [_cand(f"e{i}") for i in range(8)]
    gallery.checks = {"e0": _chk("e0", event="no"), "e2": _chk("e2", person="error")}
    found = poster_main_photos(None, _brief(HERO), PhotoSelection(hero=_chk("hero")), HERO, "story", limit=5, max_extra_checks=4)
    assert _paths(found) == ["hero", "e1", "e3"]
    assert sorted(path for _, path in gallery.checked) == ["e0", "e1", "e2", "e3"]


def test_no_extra_checks_when_enough_photos_and_result_is_cut(gallery):
    gallery.candidates[HERO] = [_cand("extra")]
    selection = PhotoSelection(hero=_chk("h"), portrait=_chk("p"), rejected=tuple(_chk(f"r{i}") for i in range(5)))
    assert _paths(poster_main_photos(None, _brief(HERO), selection, HERO, "story", limit=3)) == ["h", "p", "r0"]
    assert gallery.checked == []


def test_photos_are_never_labelled_with_a_person_they_were_not_checked_for(gallery):
    assert poster_main_photos(None, _brief(HERO), PhotoSelection(hero=_chk("hero")), SECOND, "story") == []


def test_failing_extra_search_keeps_checked_photos_but_soft_limit_propagates(gallery):
    selection = PhotoSelection(hero=_chk("hero"))
    with patch("app.services.pro_poster.photos.gather_candidates", side_effect=RuntimeError("db down")):
        assert _paths(poster_main_photos(None, _brief(HERO), selection, HERO, "story")) == ["hero"]
    with patch("app.services.pro_poster.photos.gather_candidates", side_effect=SoftTimeLimitExceeded()):
        with pytest.raises(SoftTimeLimitExceeded):
            poster_main_photos(None, _brief(HERO), selection, HERO, "story")


def test_read_transaction_is_released_before_the_vision_calls(gallery):
    gallery.candidates[HERO] = [_cand("extra")]
    with patch.object(photo_sources, "release_read_tx", side_effect=lambda _db: gallery.checked.append("released")):
        poster_main_photos(None, _brief(HERO), PhotoSelection(hero=None), HERO, "story")
    assert gallery.checked == ["released", (HERO, "extra")]


# ── select_poster_people ──────────────────────────────────────────────────────


def _people(brief, selection, main, second=None, **kw):
    decision = RoleDecision(True, main, second, kw.pop("vehicle_only", False), "car", "ok")
    return select_poster_people(None, brief, selection, decision, "story", promote_secondary, **kw)


@pytest.mark.parametrize("main", [None, HERO, "Hamilton"])
def test_brief_hero_is_main_when_decision_agrees_or_is_silent(gallery, main):
    gallery.selections[SECOND] = PhotoSelection(hero=_chk("fred"))
    gallery.candidates[SECOND] = [_cand(f"fred{i}") for i in range(5)]
    people = _people(_brief(HERO, SECOND), PhotoSelection(hero=_chk("lewis")), main, SECOND)
    assert (people.main, people.second) == (HERO, SECOND)
    assert _paths(people.main_photos) == ["lewis"]
    # Second person: own brief, at most 2 extra checks and 3 photos.
    assert _paths(people.second_photos) == ["fred", "fred0", "fred1"]
    assert {name for name, _ in gallery.checked} == {SECOND}


def test_other_main_person_gets_own_photos_and_hero_becomes_second(gallery):
    gallery.selections[SECOND] = PhotoSelection(hero=_chk("fred"))
    people = _people(_brief(HERO, SECOND), PhotoSelection(hero=_chk("lewis")), SECOND, HERO)
    assert (people.main, people.second) == (SECOND, HERO)
    assert [(p.path, p.subject) for p in people.main_photos] == [("fred", SECOND)]
    assert [(p.path, p.subject) for p in people.second_photos] == [("lewis", HERO)]
    assert gallery.selected == [SECOND]


def test_other_main_person_without_photo_stops_the_method(gallery, caplog):
    with caplog.at_level("INFO"):
        assert _people(_brief(HERO, SECOND), PhotoSelection(hero=_chk("lewis")), SECOND, HERO, job_id=7) is None
    assert [r.message for r in caplog.records if "job=7" in r.message and SECOND in r.message]


def test_promoted_hero_is_main_when_decision_names_the_person_without_photo(gallery):
    promoted = promote_secondary(_brief(HERO, SECOND))
    for second in (SECOND, HERO, None):
        people = _people(promoted, PhotoSelection(hero=_chk("fred")), HERO, second, promoted_from=HERO)
        assert (people.main, people.second, people.second_photos) == (SECOND, None, ())
        assert [(p.path, p.subject) for p in people.main_photos] == [("fred", SECOND)]
    assert gallery.selected == []


def test_promoted_story_keeps_another_second_person(gallery):
    gallery.selections[THIRD] = PhotoSelection(hero=_chk("toto"))
    promoted = promote_secondary(_brief(HERO, SECOND, THIRD))
    people = _people(promoted, PhotoSelection(hero=_chk("fred")), SECOND, THIRD, promoted_from=HERO)
    assert (people.main, people.second) == (SECOND, THIRD)


def test_second_person_without_photo_is_not_named(gallery):
    people = _people(_brief(HERO, SECOND), PhotoSelection(hero=_chk("lewis")), HERO, SECOND)
    assert (people.second, people.second_photos) == (None, ())


def test_second_person_never_reuses_a_main_photo(gallery):
    gallery.selections[SECOND] = PhotoSelection(hero=_chk("both"), portrait=_chk("fred"))
    people = _people(_brief(HERO, SECOND), PhotoSelection(hero=_chk("both")), HERO, SECOND)
    assert _paths(people.main_photos) == ["both"] and _paths(people.second_photos) == ["fred"]


def test_vehicle_only_needs_no_person_photos(gallery):
    people = _people(_brief(HERO), PhotoSelection(hero=None), HERO, vehicle_only=True)
    assert (people.main, people.main_photos) == (HERO, ())
    assert gallery.checked == [] and gallery.selected == []


# ── pick_speaker_photos ───────────────────────────────────────────────────────


def test_pick_speaker_photos_limit(monkeypatch):
    rows = [
        SimpleNamespace(label="face", attributes={}, local_path=f"p{i}", downloaded_at=datetime(2026, 1, 10) - timedelta(days=i), captured_at=None)
        for i in range(6)
    ]
    monkeypatch.setattr(speaker_design, "_rows", lambda *_: rows)
    monkeypatch.setattr(speaker_design, "_usable_face", lambda *_: True)
    monkeypatch.setattr(speaker_design, "_is_half_body_source", lambda *_: True)
    assert [r.local_path for r in speaker_design.pick_speaker_photos(None, HERO)] == ["p0", "p1"]
    assert [r.local_path for r in speaker_design.pick_speaker_photos(None, HERO, limit=5)] == ["p0", "p1", "p2", "p3", "p4"]
    assert len(speaker_design.pick_speaker_photos(None, HERO, limit=50)) == 6
