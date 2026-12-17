"""Unit tests for app.services.local_layout.service."""
from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from celery.exceptions import SoftTimeLimitExceeded

from app.config import get_settings
from app.services.local_layout import formats, service
from app.services.local_layout.roles import RoleDecision
from app.services.local_layout.types import (
    LayoutBusy,
    LayoutRejected,
    LayoutRequest,
    LayoutResult,
    LocalEdit,
    LocalLayoutError,
    SourcePhoto,
)


def _db(enabled: bool = True):
    db = MagicMock()
    db.query.return_value.first.return_value = SimpleNamespace(local_layout_enabled=enabled)
    return db


def _fanpage(key: str | None = "real_photo_v1"):
    return SimpleNamespace(id=1, image_format_key=key)


def _decision(
    *,
    confident: bool = True,
    main: str | None = "Marc Marquez",
    second: str | None = None,
    vehicle_only: bool = False,
    vehicle_kind: str = "none",
    reason: str = "image confirmed by text",
) -> RoleDecision:
    return RoleDecision(
        confident=confident,
        main=main,
        second=second,
        vehicle_only=vehicle_only,
        vehicle_kind=vehicle_kind,
        reason=reason,
    )


def _photo(name: str, subject: str = "Marc Marquez", gid: int = 1) -> SourcePhoto:
    return SourcePhoto(path=f"/tmp/{name}.jpg", subject=subject, gallery_image_id=gid)


@pytest.mark.parametrize(
    "sport",
    [
        "Formula 1",
        "F1",
        "MotoGP",
        "WorldSBK",
        "Superbike",
        "GT",
        "GT World Challenge Europe",
        "endurance",
        "WEC",
        "NASCAR",
        "IndyCar",
        "rally",
        "Rally / WRC",
    ],
)
def test_local_layout_format_motorsport_enabled(sport: str):
    fmt = service.local_layout_format(_db(True), _fanpage("real_photo_v1"), sport)
    assert fmt is not None
    assert fmt.key == "real_photo_v1"
    assert service.active_format_key(_db(True), _fanpage("real_photo_v1"), sport) == "real_photo_v1"


@pytest.mark.parametrize("sport", ["UFC", "boxing", "football", "basketball", "", None])
def test_local_layout_format_non_motorsport_returns_none(sport):
    assert service.local_layout_format(_db(True), _fanpage("real_photo_v1"), sport) is None
    assert service.active_format_key(_db(True), _fanpage("real_photo_v1"), sport) == ""


def test_local_layout_format_requires_switch_and_known_key():
    assert service.local_layout_format(_db(False), _fanpage("real_photo_v1"), "Formula 1") is None
    assert service.local_layout_format(_db(True), _fanpage(None), "Formula 1") is None
    assert service.local_layout_format(_db(True), _fanpage("unknown_fmt"), "Formula 1") is None
    assert service.local_layout_format(_db(True), None, "Formula 1") is None
    # MagicMock values never accidentally enable
    assert service.local_layout_format(MagicMock(), MagicMock(), "Formula 1") is None


def test_local_layout_format_works_for_lane_carrying_brand_key():
    lane = SimpleNamespace(id=99, name="Brand F1 (groups)", image_format_key="real_photo_v1")
    fmt = service.local_layout_format(_db(True), lane, "Formula 1")
    assert fmt is not None and fmt.key == "real_photo_v1"


def test_make_local_edit_not_confident_skips_run_layout():
    fmt = formats.get_format("real_photo_v1")
    with patch("app.services.local_layout.service.run_layout") as mock_run:
        res = service.make_local_edit(
            _db(True), fmt, _decision(confident=False, main=None),
            main_photos=(_photo("main"),), second_photos=(), vehicle_photos=(), job_id=10,
        )
    assert res is None
    mock_run.assert_not_called()


def test_make_local_edit_selects_expected_kind_and_calls_release_tx_before_run(tmp_path, monkeypatch):
    monkeypatch.setattr(get_settings(), "storage_base_path", str(tmp_path))
    fmt = formats.get_format("real_photo_v1")
    main_p = _photo("main", "Marc Marquez", 11)
    sec_p = _photo("sec", "Valentino Rossi", 22)
    veh_p = _photo("veh", "Marc Marquez", 33)

    calls: list[tuple[str, object]] = []

    def fake_release(db):
        calls.append(("release", db))
        return True

    def fake_run(req: LayoutRequest, **kwargs) -> LayoutResult:
        calls.append(("run", req))
        out = Path(req.out_dir)
        out.mkdir(parents=True, exist_ok=True)
        lp, cp = out / "layout.png", out / "closeups.png"
        lp.write_bytes(b"layout")
        cp.write_bytes(b"closeups")
        return LayoutResult(
            kind=req.kind,
            layout_path=str(lp),
            closeups_path=str(cp),
            main=req.main[0],
            second=req.second[0] if req.second else None,
            side="left" if req.kind in ("inset", "vehicle") else None,
        )

    db = _db(True)
    with patch("app.services.local_layout.service.release_read_tx", side_effect=fake_release), \
         patch("app.services.local_layout.service.run_layout", side_effect=fake_run):
        # 1. inset
        edit_inset = service.make_local_edit(
            db, fmt, _decision(second="Valentino Rossi"),
            main_photos=(main_p,), second_photos=(sec_p,), vehicle_photos=(veh_p,),
            job_id=42, sport="MotoGP",
        )
        # 2. vehicle (sport MotoGP -> motorcycle when decision vehicle_kind="none")
        edit_veh = service.make_local_edit(
            db, fmt, _decision(second=None, vehicle_kind="none"),
            main_photos=(main_p,), second_photos=(), vehicle_photos=(veh_p,),
            job_id=43, sport="WorldSBK",
        )
        # 3. single_person
        edit_sp = service.make_local_edit(
            db, fmt, _decision(second=None),
            main_photos=(main_p,), second_photos=(), vehicle_photos=(),
            job_id=44, sport="Formula 1",
        )
        # 4. single_vehicle (sport F1 -> car)
        edit_sv = service.make_local_edit(
            db, fmt, _decision(vehicle_only=True, vehicle_kind="none"),
            main_photos=(main_p,), second_photos=(), vehicle_photos=(veh_p,),
            job_id=45, sport="Formula 1",
        )

    assert [c[0] for c in calls[:2]] == ["release", "run"]
    assert edit_inset is not None and edit_inset.kind == "inset"
    assert edit_inset.refs[1:3] == (main_p.path, sec_p.path)
    assert len(edit_inset.refs) == 4
    assert edit_inset.size == fmt.request_size

    req_veh = calls[3][1]
    assert isinstance(req_veh, LayoutRequest)
    assert req_veh.kind == "vehicle" and req_veh.vehicle_kind == "motorcycle"
    assert edit_veh is not None and edit_veh.kind == "vehicle"
    assert "motorcycle" in edit_veh.prompt

    assert edit_sp is not None and edit_sp.kind == "single_person"
    assert len(edit_sp.refs) == 3

    req_sv = calls[7][1]
    assert isinstance(req_sv, LayoutRequest)
    assert req_sv.kind == "single_vehicle" and req_sv.main == (veh_p,) and req_sv.second == ()
    assert req_sv.vehicle_kind == "car"
    assert edit_sv is not None and edit_sv.kind == "single_vehicle"
    assert "race car" in edit_sv.prompt

    # Out dir is unpredictable and cleanup removes it
    out_dir = Path(edit_inset.refs[0]).parent
    assert out_dir.parent == tmp_path / "designs" / "local_layout"
    assert out_dir.name.startswith("job_42_") and len(out_dir.name) == len("job_42_") + 16
    service.cleanup(edit_inset)
    assert not out_dir.exists()
    service.cleanup(None)  # no-op


@pytest.mark.parametrize("sport, expected", [
    ("MotoGP", ["inset", "vehicle", "single_person"]),
    ("Formula 1", ["inset", "single_person"]),  # an F1 driver is never placed beside a car
])
def test_make_local_edit_inset_fallback_chain_to_vehicle_then_single_person(tmp_path, monkeypatch, sport, expected):
    monkeypatch.setattr(get_settings(), "storage_base_path", str(tmp_path))
    fmt = formats.get_format("real_photo_v1")
    main_p, sec_p, veh_p = _photo("main"), _photo("sec", "Rossi"), _photo("veh")

    seen_kinds: list[str] = []

    def fake_run(req: LayoutRequest, **kwargs) -> LayoutResult:
        seen_kinds.append(req.kind)
        if req.kind in ("inset", "vehicle"):
            raise LayoutRejected(f"{req.kind}_bad")
        out = Path(req.out_dir)
        out.mkdir(parents=True, exist_ok=True)
        lp, cp = out / "layout.png", out / "closeups.png"
        lp.write_bytes(b"l")
        cp.write_bytes(b"c")
        return LayoutResult("single_person", str(lp), str(cp), req.main[0], None, None)

    with patch("app.services.local_layout.service.run_layout", side_effect=fake_run):
        edit = service.make_local_edit(
            _db(True), fmt, _decision(second="Valentino Rossi"),
            main_photos=(main_p,), second_photos=(sec_p,), vehicle_photos=(veh_p,),
            job_id=77, sport=sport,
        )

    assert seen_kinds == expected
    assert edit is not None and edit.kind == "single_person"
    service.cleanup(edit)


@pytest.mark.parametrize(
    "exc",
    [
        LayoutRejected("hard_photo"),
        LayoutBusy("no ram"),
        LocalLayoutError("crashed"),
        RuntimeError("unexpected"),
    ],
)
def test_make_local_edit_error_returns_none_cleans_up_and_logs_one_line(tmp_path, monkeypatch, caplog, exc):
    monkeypatch.setattr(get_settings(), "storage_base_path", str(tmp_path))
    fmt = formats.get_format("real_photo_v1")
    created_dirs: list[Path] = []

    def fake_run(req: LayoutRequest, **kwargs) -> LayoutResult:
        d = Path(req.out_dir)
        d.mkdir(parents=True, exist_ok=True)
        (d / "worker.log").write_text("log", encoding="utf-8")
        created_dirs.append(d)
        raise exc

    caplog.set_level(logging.WARNING, logger="app.services.local_layout.service")
    with patch("app.services.local_layout.service.run_layout", side_effect=fake_run):
        res = service.make_local_edit(
            _db(True), fmt, _decision(),
            main_photos=(_photo("main"),), second_photos=(), vehicle_photos=(),
            job_id=88, sport="Formula 1",
        )

    assert res is None
    assert created_dirs and not created_dirs[0].exists()
    assert len([r for r in caplog.records if "local_layout skipped" in r.message]) == 1


def test_finalize_rejects_echo_and_calls_finish_image(tmp_path):
    fmt = formats.get_format("real_photo_v1")
    ref = tmp_path / "layout.png"
    ref.write_bytes(b"REF-BYTES")
    edit = LocalEdit(
        format_key=fmt.key,
        kind="single_person",
        refs=(str(ref),),
        prompt="p",
        size=fmt.request_size,
        main=_photo("main"),
        second=None,
    )

    with pytest.raises(LocalLayoutError, match="engine returned an uploaded image"):
        service.finalize(b"REF-BYTES", edit, fmt)

    with patch("app.services.local_layout.service.is_upload_echo", return_value=False), \
         patch("app.services.local_layout.service.finish_image", return_value=b"FINISHED") as mock_fin:
        out = service.finalize(b"NEW-IMAGE", edit, fmt)

    assert out == b"FINISHED"
    mock_fin.assert_called_once_with(b"NEW-IMAGE", fmt.finish)


def test_note_metadata_and_job_analysis_helpers():
    decision = _decision(main="Marc Marquez", second="Valentino Rossi", reason="text confirmed")
    edit = LocalEdit(
        format_key="real_photo_v1",
        kind="inset",
        refs=("/tmp/l.png", "/tmp/m.jpg", "/tmp/s.jpg", "/tmp/c.png"),
        prompt="p",
        size="1024x1280",
        main=SourcePhoto(path="/tmp/m.jpg", subject="Marc Marquez"),
        second=SourcePhoto(path="/tmp/s.jpg", subject="Valentino Rossi"),
    )
    meta = service.metadata(decision, edit)
    assert meta == {
        "format": "real_photo_v1",
        "kind": "inset",
        "main": "Marc Marquez",
        "second": "Valentino Rossi",
        "reason": "text confirmed",
    }
    assert service.note(decision, edit) == (
        "real photo format real_photo_v1 · inset · main Marc Marquez, inset Valentino Rossi"
    )
    assert len(service.append_note("x" * 190, service.note(decision, edit))) == 200

    original = {"existing": 1}
    job = SimpleNamespace(design_analysis_json=original)
    service.record_job_analysis(job, meta)
    assert original == {"existing": 1}  # no in-place mutation
    assert job.design_analysis_json == {"existing": 1, "local_layout": meta}

    service.clear_job_analysis(job)
    assert job.design_analysis_json == {"existing": 1}


def test_make_local_edit_shared_budget_and_per_attempt_limits(tmp_path, monkeypatch):
    monkeypatch.setattr(get_settings(), "storage_base_path", str(tmp_path))
    fmt = formats.get_format("real_photo_v1")
    main_p, sec_p, veh_p = _photo("main"), _photo("sec", "Rossi"), _photo("veh")

    now = [1000.0]
    monkeypatch.setattr(service.time, "monotonic", lambda: now[0])

    recorded: list[tuple[str, float, float]] = []

    def fake_run(req: LayoutRequest, *, wait_s: float = 300, timeout_s: float = 180) -> LayoutResult:
        recorded.append((req.kind, wait_s, timeout_s))
        if req.kind == "inset":
            now[0] += 140.0  # remaining becomes 100s on a 240s budget
            raise LayoutRejected("inset_bad")
        if req.kind == "vehicle":
            now[0] += 45.0   # remaining becomes 55s (< 60s) -> single_person must NOT start
            raise LayoutRejected("vehicle_bad")
        raise AssertionError("single_person must not start with < 60s left")

    with patch("app.services.local_layout.service.run_layout", side_effect=fake_run):
        res = service.make_local_edit(
            _db(True), fmt, _decision(second="Valentino Rossi"),
            main_photos=(main_p,), second_photos=(sec_p,), vehicle_photos=(veh_p,),
            job_id=91, sport="MotoGP", budget_s=240,
        )

    assert res is None
    assert recorded == [
        ("inset", 180.0, 180.0),
        ("vehicle", 40.0, 100.0),
    ]

    # Default budget 360s -> first attempt wait_s = min(360-60, 300) = 300, timeout_s = min(360, 180) = 180
    now[0] = 2000.0
    recorded.clear()

    def fake_run_ok(req: LayoutRequest, *, wait_s: float = 300, timeout_s: float = 180) -> LayoutResult:
        recorded.append((req.kind, wait_s, timeout_s))
        out = Path(req.out_dir)
        out.mkdir(parents=True, exist_ok=True)
        lp, cp = out / "l.png", out / "c.png"
        lp.write_bytes(b"l")
        cp.write_bytes(b"c")
        return LayoutResult(req.kind, str(lp), str(cp), req.main[0], None, None)

    with patch("app.services.local_layout.service.run_layout", side_effect=fake_run_ok):
        edit = service.make_local_edit(
            _db(True), fmt, _decision(),
            main_photos=(main_p,), second_photos=(), vehicle_photos=(),
            job_id=92, sport="Formula 1",
        )
    assert edit is not None
    assert recorded == [("single_person", 300.0, 180.0)]
    service.cleanup(edit)


def test_make_local_edit_lazy_vehicle_loader_and_soft_limit_propagation(tmp_path, monkeypatch):
    monkeypatch.setattr(get_settings(), "storage_base_path", str(tmp_path))
    fmt = formats.get_format("real_photo_v1")
    main_p, sec_p = _photo("main"), _photo("sec", "Rossi")
    loader_calls = 0

    def empty_loader():
        nonlocal loader_calls
        loader_calls += 1
        return ()

    def fake_run(req: LayoutRequest, *, wait_s: float = 300, timeout_s: float = 180) -> LayoutResult:
        out = Path(req.out_dir)
        out.mkdir(parents=True, exist_ok=True)
        lp, cp = out / "l.png", out / "c.png"
        lp.write_bytes(b"l")
        cp.write_bytes(b"c")
        return LayoutResult(req.kind, str(lp), str(cp), req.main[0], req.second[0] if req.second else None, "left" if req.second else None)

    # 1. Inset succeeds -> vehicle_loader never called
    with patch("app.services.local_layout.service.run_layout", side_effect=fake_run):
        edit = service.make_local_edit(
            _db(True), fmt, _decision(second="Valentino Rossi"),
            main_photos=(main_p,), second_photos=(sec_p,), job_id=93, sport="MotoGP",
            vehicle_loader=empty_loader,
        )
    assert edit is not None and edit.kind == "inset" and loader_calls == 0
    service.cleanup(edit)

    # 2. No second person, empty loader -> falls back to single_person
    with patch("app.services.local_layout.service.run_layout", side_effect=fake_run):
        edit2 = service.make_local_edit(
            _db(True), fmt, _decision(second=None),
            main_photos=(main_p,), second_photos=(), job_id=94, sport="MotoGP",
            vehicle_loader=empty_loader,
        )
    assert edit2 is not None and edit2.kind == "single_person" and loader_calls == 1
    service.cleanup(edit2)

    # 3. SoftTimeLimitExceeded propagates and cleans up out_dir
    created: list[Path] = []

    def raise_soft(req: LayoutRequest, **kwargs):
        d = Path(req.out_dir)
        d.mkdir(parents=True, exist_ok=True)
        created.append(d)
        raise SoftTimeLimitExceeded()

    with patch("app.services.local_layout.service.run_layout", side_effect=raise_soft):
        with pytest.raises(SoftTimeLimitExceeded):
            service.make_local_edit(
                _db(True), fmt, _decision(),
                main_photos=(main_p,), second_photos=(), job_id=95, sport="MotoGP",
            )
    assert created and not created[0].exists()
