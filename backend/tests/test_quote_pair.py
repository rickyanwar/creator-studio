"""Tests for quote cards signed by one person over a photo of another (job 28487)."""
from __future__ import annotations

from contextlib import ExitStack
from dataclasses import replace
import io
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from PIL import Image
import pytest

from app.config import get_settings
from app.services.ig_content_classifier import PostAnalysis
from app.services.local_layout import adapters, formats, roles
from app.services.local_layout.roles import RoleDecision, SeenImage, SeenPerson
from app.services.local_layout.types import LocalEdit, SourcePhoto
from app.services.visual_sourcing import PhotoPick, PhotoPlan

HAM = "Lewis Hamilton"
CLARKSON = "Jeremy Clarkson"
FMT = formats.get_format("real_photo_v1")
SEEN_HAM = SeenImage(
    people=(SeenPerson(name=HAM, name_source="face", role="main", face_visible=True, area=0.65),),
    vehicle_present=False, vehicle_kind="none", race_number="", vehicle_role="background",
    style="single", confidence=0.95,
)


@pytest.fixture(autouse=True)
def no_live_vision(monkeypatch):
    def _refuse(*args, **kwargs):
        raise RuntimeError("vision is not available in tests")

    monkeypatch.setattr("app.services.design_images._vision_chat", _refuse)


@pytest.fixture
def storage(tmp_path, monkeypatch):
    monkeypatch.setattr(get_settings(), "storage_base_path", str(tmp_path))
    return tmp_path


def _img(path: Path, color: tuple[int, int, int] = (30, 60, 120)) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    buf = io.BytesIO()
    Image.new("RGB", (160, 200), color).save(buf, format="PNG")
    path.write_bytes(buf.getvalue())
    return str(path)


def _fake_make_edit(captured: list[tuple[RoleDecision, list[SourcePhoto], list[SourcePhoto]]]):
    def _make(_db, fmt, dec, *, main_photos, second_photos, **kw):
        captured.append((dec, list(main_photos), list(second_photos)))
        if not main_photos:
            return None
        kind = "inset" if (dec.second and second_photos) else "single_person"
        return LocalEdit(
            format_key=fmt.key, kind=kind, refs=(), prompt="", size=fmt.request_size,
            main=main_photos[0], second=second_photos[0] if kind == "inset" else None,
        )

    return _make


def _quote_analysis(**overrides) -> PostAnalysis:
    base = dict(
        type="quote", text="He only cares about the lifestyle.", speaker=CLARKSON,
        main_subject=CLARKSON, secondary_kind="none", secondary="", inset_context="",
        inset_query="", inset_contexts=(), moment_summary="Clarkson on Hamilton",
        radio_lines=(), weather="none", mood="neutral", people=(CLARKSON,),
    )
    return PostAnalysis(**{**base, **overrides})


def _run_speaker(
    src_path: str, *, job: object, verified: list, rows_by_name: dict,
    content_kind: str = "facebook", crop_inset=None, gather_side_effect=None,
):
    captured_texts, captured_edits = [], []

    def _read(img, text, sport):
        captured_texts.append(text)
        return SEEN_HAM

    with ExitStack() as stack:
        stack.enter_context(patch("app.services.local_layout.service.local_layout_format", return_value=FMT))
        stack.enter_context(patch("app.services.local_layout.roles.read_source_image", side_effect=_read))
        stack.enter_context(patch("app.services.speaker_design.pick_speaker_photos", side_effect=lambda _d, n, mood="any", limit=2: rows_by_name.get(n, [])[:limit]))
        stack.enter_context(patch("app.services.speaker_design.verify_speaker_photo", return_value="yes"))
        stack.enter_context(patch("app.services.source_person.crop_source_person", return_value=None))
        stack.enter_context(patch("app.services.source_person.crop_source_companion", return_value=None))
        stack.enter_context(patch("app.services.source_inset.crop_source_inset", side_effect=crop_inset if callable(crop_inset) else (lambda *a: crop_inset)))
        stack.enter_context(patch("app.services.local_layout.service.make_local_edit", side_effect=_fake_make_edit(captured_edits)))
        if gather_side_effect is not None:
            stack.enter_context(patch("app.services.local_layout.adapters._gather_speaker_photos", side_effect=gather_side_effect))
        res = adapters.prepare_speaker_edit(
            None, SimpleNamespace(id=1), job, speaker=CLARKSON, subjects=[],
            article_text="He only cares about the lifestyle.", sport="Formula 1", mood="neutral",
            content_kind=content_kind, source_image_path=src_path, source_text="JEREMY CLARKSON",
            verified_speakers=verified, candidate_speakers=verified,
        )
    return res, captured_texts, captured_edits


def test_speaker_edit_quote_pair_with_both_photos(storage):
    src, ham, clarkson = _img(storage / "src.png"), _img(storage / "ham.png"), _img(storage / "jc.png")
    rows = {HAM: [SimpleNamespace(id=11, local_path=ham)], CLARKSON: [SimpleNamespace(id=12, local_path=clarkson)]}
    res, texts, edits = _run_speaker(src, job=SimpleNamespace(id=28487, design_subtitle=CLARKSON), verified=rows[CLARKSON], rows_by_name=rows)

    assert texts[0].speaker == CLARKSON and res is not None
    edit, dec, _, _ = res
    assert (dec.main, dec.second, dec.reason) == (HAM, CLARKSON, roles.QUOTE_PAIR_REASON)
    assert edit.kind == "inset" and [p.path for p in edits[0][1]] == [ham] and [p.path for p in edits[0][2]] == [clarkson]


def test_speaker_edit_quote_pair_no_speaker_photo_step_6b(storage):
    src, ham, clarkson = _img(storage / "src.png"), _img(storage / "ham.png"), _img(storage / "jc.png")
    ham_row, jc_row = SimpleNamespace(id=11, local_path=ham), SimpleNamespace(id=12, local_path=clarkson)

    # No speaker photo at all -> must not show Hamilton alone (returns None).
    res_none, _, edits_none = _run_speaker(src, job=SimpleNamespace(id=1, design_subtitle=CLARKSON), verified=[], rows_by_name={HAM: [ham_row]})
    assert res_none is None and edits_none == []

    # Verified speaker exists while second_photos came out empty -> step 6b falls back to speaker alone.
    res_fb, _, edits_fb = _run_speaker(
        src, job=SimpleNamespace(id=2, design_subtitle=CLARKSON), verified=[jc_row], rows_by_name={},
        gather_side_effect=[
            ([SourcePhoto(ham, HAM, 11)], [], [], {}),
            ([SourcePhoto(clarkson, CLARKSON, 12)], [], [], {}),
        ],
    )
    assert res_fb is not None
    edit, dec, _, _ = res_fb
    assert (dec.confident, dec.main, dec.second, dec.reason) == (True, CLARKSON, None, "main person from the text (seen main not supported by text)")
    assert edit.kind == "single_person" and [p.path for p in edits_fb[0][1]] == [clarkson] and edits_fb[0][2] == []


def test_speaker_edit_quote_pair_no_main_photo_swaps_step_6c(storage):
    src, clarkson = _img(storage / "src.png"), _img(storage / "jc.png")
    circle_ham = _img(storage / "source_insets" / "c2l_ham.jpg")
    rows = {CLARKSON: [SimpleNamespace(id=12, local_path=clarkson)]}

    # Source circle provides Hamilton -> swapped pair with Clarkson main and Hamilton in the circle.
    res_circle, _, edits_circle = _run_speaker(
        src, job=SimpleNamespace(id=1, design_subtitle=CLARKSON), verified=rows[CLARKSON], rows_by_name=rows,
        crop_inset=lambda _b, person, _d: circle_ham if person == HAM else None,
    )
    assert res_circle is not None
    edit, dec, _, _ = res_circle
    assert (dec.main, dec.second, dec.reason) == (CLARKSON, HAM, roles.QUOTE_PAIR_REASON)
    assert edit.kind == "inset" and [p.path for p in edits_circle[0][1]] == [clarkson] and [p.path for p in edits_circle[0][2]] == [circle_ham]

    # No source circle either -> speaker alone is fine.
    res_solo, _, edits_solo = _run_speaker(src, job=SimpleNamespace(id=2, design_subtitle=CLARKSON), verified=rows[CLARKSON], rows_by_name=rows)
    assert res_solo is not None
    edit_solo, dec_solo, _, _ = res_solo
    assert (dec_solo.main, dec_solo.second, edit_solo.kind) == (CLARKSON, None, "single_person")
    assert [p.path for p in edits_solo[0][1]] == [clarkson] and edits_solo[0][2] == []


def test_speaker_edit_discussion_and_mock_leave_speaker_empty(storage):
    src, clarkson = _img(storage / "src.png"), _img(storage / "jc.png")
    rows = {CLARKSON: [SimpleNamespace(id=12, local_path=clarkson)]}
    for job, kind in (
        (SimpleNamespace(id=1, design_subtitle="DISCUSSION"), "facebook"),
        (MagicMock(id=2), "facebook"),
        (SimpleNamespace(id=3, design_subtitle=CLARKSON), "news"),
    ):
        _, texts, _ = _run_speaker(src, job=job, verified=rows[CLARKSON], rows_by_name=rows, content_kind=kind)
        assert texts[0].speaker == ""


def test_ig_text_roles_sets_speaker_only_for_quote():
    post = SimpleNamespace(original_caption="Caption")
    assert adapters._ig_text_roles(_quote_analysis(), post).speaker == CLARKSON
    assert adapters._ig_text_roles(_quote_analysis(type="news"), post).speaker == ""
    assert adapters._ig_text_roles(_quote_analysis(type="team_radio"), post).speaker == ""
    assert adapters._ig_text_roles(_quote_analysis(speaker=MagicMock()), post).speaker == ""


def _run_ig(
    analysis: PostAnalysis, plan: PhotoPlan, rows_by_name: dict, *,
    used_keys=(), force_no_speaker: bool = False,
):
    captured_edits = []

    with ExitStack() as stack:
        stack.enter_context(patch("app.services.local_layout.service.local_layout_format", return_value=FMT))
        stack.enter_context(patch("app.services.local_layout.roles.read_source_image", return_value=SEEN_HAM))
        stack.enter_context(patch("app.services.speaker_design.pick_speaker_photos", side_effect=lambda _d, n, mood="any", limit=2: rows_by_name.get(n, [])[:limit]))
        stack.enter_context(patch("app.services.speaker_design.verify_speaker_photo", return_value="yes"))
        stack.enter_context(patch("app.services.source_inset.crop_source_inset", return_value=None))
        stack.enter_context(patch("app.services.local_layout.service.make_local_edit", side_effect=_fake_make_edit(captured_edits)))
        if force_no_speaker:
            orig = adapters._ig_text_roles
            stack.enter_context(patch("app.services.local_layout.adapters._ig_text_roles", side_effect=lambda a, p: replace(orig(a, p), speaker="")))
        res = adapters.prepare_ig_redesign_edit(
            None, SimpleNamespace(id=1), SimpleNamespace(id=28487), SimpleNamespace(original_caption=""),
            analysis, plan, "inset", b"src", "Formula 1", used_photo_keys=used_keys,
        )
    return res, captured_edits


def test_ig_adapter_quote_pair_with_both_portraits(storage):
    ham, jc_plan, jc_extra = _img(storage / "ham.png"), _img(storage / "jc_plan.png"), _img(storage / "jc_extra.png")
    ham_row = SimpleNamespace(id=11, local_path=ham, source_image_url=None)
    jc_extra_row = SimpleNamespace(id=12, local_path=jc_extra, source_image_url=None)
    analysis = _quote_analysis()
    plan_with_hero = PhotoPlan(
        hero=PhotoPick(path=jc_plan, source="gallery", gallery_id=1, url=None, label="face", reason="ok"),
        inset=None, insets=(), extra=(), notes=(), inset_is_distinct=False,
    )

    # Both Hamilton and Clarkson portraits in gallery -> Hamilton main, Clarkson (plan hero + gallery) second.
    res, edits = _run_ig(analysis, plan_with_hero, {HAM: [ham_row], CLARKSON: [jc_extra_row]})
    assert res is not None and res[0].kind == "inset"
    assert (res[1].main, res[1].second, res[1].reason) == (HAM, CLARKSON, roles.QUOTE_PAIR_REASON)
    assert [p.path for p in edits[0][1]] == [ham] and [p.path for p in edits[0][2]] == [jc_plan, jc_extra]

    # Only Hamilton in gallery, Clarkson supplied by plan.hero -> still makes the pair.
    res_plan_sec, edits_plan_sec = _run_ig(analysis, plan_with_hero, {HAM: [ham_row]})
    assert res_plan_sec is not None and (res_plan_sec[1].main, res_plan_sec[1].second) == (HAM, CLARKSON)
    assert [p.path for p in edits_plan_sec[0][1]] == [ham] and [p.path for p in edits_plan_sec[0][2]] == [jc_plan]

    # No plan.hero, both in gallery -> rescued as a pair.
    no_hero = PhotoPlan(hero=None, inset=None, insets=(), extra=(), notes=(), inset_is_distinct=False)
    res_no_hero, edits_no_hero = _run_ig(analysis, no_hero, {HAM: [ham_row], CLARKSON: [jc_extra_row]})
    assert res_no_hero is not None and (res_no_hero[1].main, res_no_hero[1].second) == (HAM, CLARKSON)
    assert [p.path for p in edits_no_hero[0][1]] == [ham] and [p.path for p in edits_no_hero[0][2]] == [jc_extra]


def test_ig_adapter_quote_pair_missing_portraits_matches_before_change(storage):
    ham, jc_plan, crop = _img(storage / "ham.png"), _img(storage / "jc.png"), _img(storage / "crop.png")
    ham_row = SimpleNamespace(id=11, local_path=ham, source_image_url=None)
    jc_row = SimpleNamespace(id=12, local_path=jc_plan, source_image_url=None)
    analysis = _quote_analysis()

    gallery_plan = PhotoPlan(hero=PhotoPick(path=jc_plan, source="gallery", gallery_id=12, url=None, label="face", reason="ok"), inset=None, insets=(), extra=(), notes=(), inset_is_distinct=False)
    crop_plan = PhotoPlan(hero=PhotoPick(path=crop, source="source_post", gallery_id=None, url=None, label="face", reason="crop"), inset=None, insets=(), extra=(), notes=(), inset_is_distinct=False)
    no_hero = PhotoPlan(hero=None, inset=None, insets=(), extra=(), notes=(), inset_is_distinct=False)

    for plan, rows, used in (
        (gallery_plan, {CLARKSON: [jc_row]}, ()),
        (gallery_plan, {HAM: [ham_row], CLARKSON: [jc_row]}, {ham}),
        (crop_plan, {HAM: [ham_row]}, ()),
        (no_hero, {HAM: [ham_row]}, ()),
        (no_hero, {CLARKSON: [jc_row]}, ()),
    ):
        new_res, new_edits = _run_ig(analysis, plan, rows, used_keys=used)
        old_res, old_edits = _run_ig(analysis, plan, rows, used_keys=used, force_no_speaker=True)
        assert new_res == old_res
        assert new_edits == old_edits
