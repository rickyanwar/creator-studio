"""Tests for local_layout.engine, geometry, closeups, mattes.load_photo, and model_files."""
from __future__ import annotations

from dataclasses import dataclass, replace
import hashlib
import http.server
import json
import os
from pathlib import Path
import threading

import cv2
import numpy as np
import pytest

from app.services.local_layout import checks, closeups, geometry, mattes, model_files
from app.services.local_layout.engine import build_layout
from app.services.local_layout.mattes import Face
from app.services.local_layout.types import LayoutRejected, LayoutRequest, LocalLayoutError, SourcePhoto

MANIFEST_PATH = Path(__file__).resolve().parents[1] / "app/assets/image_formats/real_photo_v1/manifest.json"


@dataclass(frozen=True)
class _StandinFormat:
    key: str
    canvas: tuple[int, int]
    geometry: dict
    finish: dict


def _standin_format(*, canvas: tuple[int, int] | None = None) -> _StandinFormat:
    raw = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    return _StandinFormat(
        key=raw["key"],
        canvas=canvas or tuple(raw["canvas"]),
        geometry=dict(raw["geometry"]),
        finish=dict(raw["finish"]),
    )


def _write_photo(path: Path, w: int = 600, h: int = 450, color: tuple[int, int, int] = (40, 100, 180)) -> str:
    img = np.full((h, w, 3), color, dtype=np.uint8)
    cv2.rectangle(img, (w // 4, h // 8), (3 * w // 4, h - 10), (200, 180, 160), -1)
    assert cv2.imwrite(str(path), img)
    return str(path)


def _stub_face(x: float = 220, y: float = 50, w: float = 150, h: float = 170, turn: float = 0.08) -> Face:
    ex = x + 0.5 * w
    return Face(
        box=(x, y, w, h),
        landmarks=((ex - 20, y + 40), (ex + 20, y + 40), (ex + turn * w, y + 75), (ex - 15, y + 110), (ex + 15, y + 110)),
        score=0.95,
    )


def _stub_person_alpha(bgr: np.ndarray) -> np.ndarray:
    a = np.zeros(bgr.shape[:2], np.float32)
    h, w = bgr.shape[:2]
    a[int(0.08 * h):int(0.95 * h), int(0.30 * w):int(0.70 * w)] = 1.0
    return a


def _stub_vehicle_alpha(bgr: np.ndarray) -> np.ndarray:
    a = np.zeros(bgr.shape[:2], np.float32)
    h, w = bgr.shape[:2]
    a[int(0.15 * h):int(0.85 * h), int(0.20 * w):int(0.80 * w)] = 1.0
    return a


def test_load_photo_downscales_over_2000_and_model_files_download(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    big_path = tmp_path / "big.png"
    big = np.zeros((1500, 3000, 3), np.uint8)
    assert cv2.imwrite(str(big_path), big)
    loaded = mattes.load_photo(str(big_path))
    assert loaded.bgr.shape[:2] == (1000, 2000)
    assert loaded.scale == pytest.approx(2000 / 3000)

    small_path = Path(_write_photo(tmp_path / "small.png", 400, 300))
    loaded_small = mattes.load_photo(str(small_path))
    assert loaded_small.bgr.shape[:2] == (300, 400)
    assert loaded_small.scale == 1.0

    # model_files: local HTTP server serving good and bad MD5 files
    payload = b"fake-onnx-model-bytes"
    good_md5 = hashlib.md5(payload).hexdigest()

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            data = payload if self.path == "/good.onnx" else b"corrupt"
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args: object) -> None:
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        models_dir = tmp_path / "models"
        monkeypatch.setenv("LOCAL_LAYOUT_MODELS_DIR", str(models_dir))
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        monkeypatch.setitem(
            model_files.MODELS,
            "test_good",
            model_files.ModelFile("good.onnx", good_md5, f"{base}/good.onnx"),
        )
        monkeypatch.setitem(
            model_files.MODELS,
            "test_bad",
            model_files.ModelFile("bad.onnx", good_md5, f"{base}/bad.onnx"),
        )
        out = model_files.model_path("test_good")
        assert Path(out).read_bytes() == payload
        with pytest.raises(LocalLayoutError, match="checksum mismatch"):
            model_files.model_path("test_bad")
        assert list(models_dir.glob(".*bad.onnx*")) == []
    finally:
        srv.shutdown()
        srv.server_close()


def test_build_layout_all_kinds_and_custom_canvas(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fmt = _standin_format()
    p_main = _write_photo(tmp_path / "main.png", 600, 450, (30, 80, 160))
    p_sec = _write_photo(tmp_path / "sec.png", 600, 450, (80, 140, 60))

    monkeypatch.setattr(mattes, "faces_of", lambda bgr, **kw: (_stub_face(),))
    monkeypatch.setattr(mattes, "person_alpha", _stub_person_alpha)
    monkeypatch.setattr(mattes, "subject_alpha", _stub_vehicle_alpha)

    # inset
    res_in = build_layout(LayoutRequest("inset", (SourcePhoto(p_main),), (SourcePhoto(p_sec),), None, fmt.key, str(tmp_path / "inset")), fmt)
    assert res_in.side == "left"
    assert cv2.imread(res_in.layout_path).shape[:2] == (1350, 1080)
    assert cv2.imread(res_in.closeups_path).shape == (900, 2700, 3)

    # vehicle
    res_v = build_layout(LayoutRequest("vehicle", (SourcePhoto(p_main),), (SourcePhoto(p_sec),), "motorcycle", fmt.key, str(tmp_path / "veh")), fmt)
    assert res_v.side == "left"
    assert cv2.imread(res_v.layout_path).shape[:2] == (1350, 1080)
    assert cv2.imread(res_v.closeups_path).shape == (900, 2700, 3)

    # single_person
    res_sp = build_layout(LayoutRequest("single_person", (SourcePhoto(p_main),), (), None, fmt.key, str(tmp_path / "sp")), fmt)
    assert res_sp.side is None
    assert cv2.imread(res_sp.layout_path).shape[:2] == (1350, 1080)
    assert cv2.imread(res_sp.closeups_path).shape == (900, 1800, 3)

    # single_vehicle (also with custom canvas to verify no hardcoded canvas dimensions)
    custom_geom = {**fmt.geometry, "head_top": 30, "text_top": 720, "single_side_clear": 40}
    custom_fmt = replace(fmt, canvas=(800, 1000), geometry=custom_geom)
    res_sv = build_layout(LayoutRequest("single_vehicle", (SourcePhoto(p_sec),), (), "car", fmt.key, str(tmp_path / "sv")), custom_fmt)
    assert res_sv.side is None
    assert cv2.imread(res_sv.layout_path).shape[:2] == (1000, 800)
    assert cv2.imread(res_sv.closeups_path).shape == (900, 1800, 3)


def test_build_layout_retries_candidates_caches_mattes_and_tracks_skipped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fmt = _standin_format()
    mains = [SourcePhoto(_write_photo(tmp_path / f"m{i}.png", 600, 450)) for i in range(4)]
    secs = [SourcePhoto(_write_photo(tmp_path / f"s{i}.png", 600, 450)) for i in range(4)]

    # Use distinct corner pixel markers to identify each photo in stubbed detectors.
    for idx, sp in enumerate(mains):
        img = cv2.imread(sp.path)
        img[0, 0] = (idx + 1, 0, 0)
        cv2.imwrite(sp.path, img)
    for idx, sp in enumerate(secs):
        img = cv2.imread(sp.path)
        img[0, 0] = (100 + idx, 0, 0)
        cv2.imwrite(sp.path, img)

    calls: dict[str, int] = {}

    def _faces(bgr: np.ndarray, **kw: object) -> tuple[Face, ...]:
        key = f"f:{int(bgr[0, 0, 0])}"
        calls[key] = calls.get(key, 0) + 1
        tag = int(bgr[0, 0, 0])
        if tag == 1:  # m0 has no face
            return ()
        if tag == 2:  # m1 has small face
            return (_stub_face(w=30, h=40),)
        return (_stub_face(),)

    def _p_alpha(bgr: np.ndarray) -> np.ndarray:
        key = f"p:{int(bgr[0, 0, 0])}"
        calls[key] = calls.get(key, 0) + 1
        return _stub_person_alpha(bgr)

    def _s_alpha(bgr: np.ndarray) -> np.ndarray:
        key = f"v:{int(bgr[0, 0, 0])}"
        calls[key] = calls.get(key, 0) + 1
        tag = int(bgr[0, 0, 0])
        if tag == 100:  # s0 vehicle not found
            return np.zeros(bgr.shape[:2], np.float32)
        return _stub_vehicle_alpha(bgr)

    monkeypatch.setattr(mattes, "faces_of", _faces)
    monkeypatch.setattr(mattes, "person_alpha", _p_alpha)
    monkeypatch.setattr(mattes, "subject_alpha", _s_alpha)

    res = build_layout(LayoutRequest("vehicle", tuple(mains), tuple(secs), "motorcycle", fmt.key, str(tmp_path / "out")), fmt)
    assert res.main == mains[2]
    assert res.second == secs[1]
    assert res.skipped == ("no_face", "face_too_small", "vehicle_not_found")
    assert all(v == 1 for v in calls.values())

    # Up to 6 main candidates are tried; the 7th never is.
    bad_mains = [SourcePhoto(_write_photo(tmp_path / f"bm{i}.png", 600, 450)) for i in range(7)]
    for idx, sp in enumerate(bad_mains):
        img = cv2.imread(sp.path)
        img[0, 0] = (20 + idx, 0, 0)
        cv2.imwrite(sp.path, img)
    monkeypatch.setattr(mattes, "faces_of", lambda bgr, **kw: (_stub_face(),) if int(bgr[0, 0, 0]) == 23 else ())
    res_sixth = build_layout(LayoutRequest("single_person", tuple(bad_mains), (), None, fmt.key, str(tmp_path / "fail")), fmt)
    assert res_sixth.main == bad_mains[3]
    assert res_sixth.skipped == ("no_face",) * 3


def test_build_layout_rejects_vehicle_hidden(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fmt = _standin_format()
    p_main = _write_photo(tmp_path / "main.png", 600, 450)
    p_sec = _write_photo(tmp_path / "sec.png", 600, 450)
    monkeypatch.setattr(mattes, "faces_of", lambda bgr, **kw: (_stub_face(turn=0.08),))
    monkeypatch.setattr(mattes, "person_alpha", lambda bgr: np.ones(bgr.shape[:2], np.float32))

    # Most of the vehicle's area sits on the inner side of its bounding box, so the person covers > 45%.
    def _covered_va(bgr: np.ndarray) -> np.ndarray:
        a = np.zeros(bgr.shape[:2], np.float32)
        a[100:280, 50:170] = 1.0
        a[175:185, 170:320] = 1.0
        return a

    monkeypatch.setattr(mattes, "subject_alpha", _covered_va)
    with pytest.raises(LayoutRejected) as exc:
        build_layout(LayoutRequest("vehicle", (SourcePhoto(p_main),), (SourcePhoto(p_sec),), "motorcycle", fmt.key, str(tmp_path / "hid")), fmt)
    assert exc.value.reason == "vehicle_hidden"


@pytest.mark.skipif(
    not (os.getenv("LOCAL_LAYOUT_SAMPLES") and os.getenv("LOCAL_LAYOUT_MODELS_DIR")),
    reason="LOCAL_LAYOUT_SAMPLES and LOCAL_LAYOUT_MODELS_DIR required",
)
def test_samples_accept_reject_and_geometry_equality(tmp_path: Path) -> None:
    proto = Path("/Users/rickyanwar/Developments/Content Creator/Prompt motorsport/Tests_LocalFirst")
    fmt_1380 = replace(_standin_format(), canvas=(1080, 1380))

    cases = [
        ("set7", "vehicle", "motorcycle", "left"),
        ("set8", "inset", None, "left"),
        ("set9", "vehicle", "motorcycle", "left"),
    ]
    for name, kind, vkind, expected_side in cases:
        req = LayoutRequest(
            kind=kind,
            main=(SourcePhoto(str(proto / name / "source_01.png")),),
            second=(SourcePhoto(str(proto / name / "source_02.png")),),
            vehicle_kind=vkind,
            format_key=fmt_1380.key,
            out_dir=str(tmp_path / name),
        )
        res = build_layout(req, fmt_1380)
        assert res.side == expected_side
        ours = cv2.imread(res.layout_path).astype(np.float32)
        theirs = cv2.imread(str(proto / name / "layout.png")).astype(np.float32)
        assert ours.shape == theirs.shape
        mad = float(np.abs(ours - theirs).mean())
        assert mad < 1.0, f"{name} geometry MAD={mad:.4f}"

    # single1 acceptance
    res_s1 = build_layout(
        LayoutRequest("single_vehicle", (SourcePhoto(str(proto / "single1/source_01.png")),), (), "motorcycle", fmt_1380.key, str(tmp_path / "single1")),
        fmt_1380,
    )
    assert res_s1.side is None
    assert cv2.imread(res_s1.closeups_path).shape == (900, 1800, 3)

    # set9 closeups equality
    ours_cu = cv2.imread(str(tmp_path / "set9/closeups.png")).astype(np.float32)
    theirs_cu = cv2.imread(str(proto / "set9/source_03.png")).astype(np.float32)
    assert float(np.abs(ours_cu - theirs_cu).mean()) < 1.0

    # gettyimages-2307726318 rejected with several_people (its neighbour is 0.59 of the face width)
    bad = Path("/Users/rickyanwar/Developments/Content Creator/Prompt motorsport/test sources/5/gettyimages-2307726318-612x612.jpg")
    with pytest.raises(LayoutRejected) as exc:
        build_layout(
            LayoutRequest("single_person", (SourcePhoto(str(bad)),), (), None, fmt_1380.key, str(tmp_path / "bad")),
            fmt_1380,
        )
    assert exc.value.reason == "several_people"


def _tagged_photos(tmp_path: Path, prefix: str, count: int, first_tag: int) -> list[SourcePhoto]:
    photos = []
    for i in range(count):
        path = _write_photo(tmp_path / f"{prefix}{i}.png", 600, 450)
        img = cv2.imread(path)
        img[0, 0] = (first_tag + i, 0, 0)
        cv2.imwrite(path, img)
        photos.append(SourcePhoto(path))
    return photos


def test_seventh_main_candidate_and_fourth_second_are_never_tried(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fmt = _standin_format()
    mains = _tagged_photos(tmp_path, "m", 7, 30)
    secs = _tagged_photos(tmp_path, "s", 4, 100)
    monkeypatch.setattr(mattes, "faces_of", lambda bgr, **kw: (_stub_face(),) if int(bgr[0, 0, 0]) == 36 else ())
    monkeypatch.setattr(mattes, "person_alpha", _stub_person_alpha)
    vehicle_tags: list[int] = []

    def _vehicle(bgr: np.ndarray) -> np.ndarray:
        vehicle_tags.append(int(bgr[0, 0, 0]))
        return np.zeros(bgr.shape[:2], np.float32) if int(bgr[0, 0, 0]) < 103 else _stub_vehicle_alpha(bgr)

    monkeypatch.setattr(mattes, "subject_alpha", _vehicle)
    with pytest.raises(LayoutRejected) as exc:
        build_layout(LayoutRequest("vehicle", tuple(mains), tuple(secs), "motorcycle", fmt.key, str(tmp_path / "a")), fmt)
    assert exc.value.reason == "no_face"
    monkeypatch.setattr(mattes, "faces_of", lambda bgr, **kw: (_stub_face(),) if int(bgr[0, 0, 0]) == 35 else ())
    assert vehicle_tags == []
    with pytest.raises(LayoutRejected):  # 6th main works, but only the first 3 vehicles are tried
        build_layout(LayoutRequest("vehicle", tuple(mains), tuple(secs), "motorcycle", fmt.key, str(tmp_path / "b")), fmt)
    assert vehicle_tags == [100, 101, 102]


def test_face_enlarged_too_far_is_rejected_before_any_layout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fmt = _standin_format()
    p_main = _write_photo(tmp_path / "main.png", 600, 450)
    monkeypatch.setattr(mattes, "faces_of", lambda bgr, **kw: (_stub_face(w=70, h=85),))
    monkeypatch.setattr(mattes, "person_alpha", _stub_person_alpha)
    with pytest.raises(LayoutRejected) as exc:
        build_layout(LayoutRequest("single_person", (SourcePhoto(p_main),), (), None, fmt.key, str(tmp_path / "o")), fmt)
    assert exc.value.reason == "face_too_small"


def test_vehicle_geometry_merges_car_block_and_leaves_motorcycle_alone() -> None:
    base = _standin_format().geometry
    moto = geometry.vehicle_geometry(base, "motorcycle")
    assert moto == {k: v for k, v in base.items() if k != "car"}
    assert geometry.vehicle_geometry(base, None) == moto
    car = geometry.vehicle_geometry(base, "car")
    assert (car["vehicle_width"], car["second_top"], car["vehicle_edge"]) == (0.85, 260, 0.0)
    assert (car["face_width_vehicle"], car["person_width"]) == ([0.26, 0.30], [0.55, 0.72])
    assert car["head_top"] == base["head_top"]
    retry = geometry.vehicle_geometry(base, "car", retry=True)
    assert (retry["vehicle_width"], retry["second_top"], retry["vehicle_edge"]) == (0.70, 82, 0.0)
    assert geometry.vehicle_geometry(base, "motorcycle", retry=True) == moto


def _stub_all(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mattes, "faces_of", lambda bgr, **kw: (_stub_face(),))
    monkeypatch.setattr(mattes, "person_alpha", _stub_person_alpha)
    monkeypatch.setattr(mattes, "subject_alpha", _stub_vehicle_alpha)


def test_car_uses_wider_lower_placement_than_motorcycle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fmt = _standin_format()
    _stub_all(monkeypatch)
    p_main = _write_photo(tmp_path / "main.png", 600, 450)
    p_sec = _write_photo(tmp_path / "sec.png", 600, 450)
    infos = {}
    for kind in ("car", "motorcycle"):
        req = LayoutRequest("vehicle", (SourcePhoto(p_main),), (SourcePhoto(p_sec),), kind, fmt.key, str(tmp_path / kind))
        infos[kind] = build_layout(req, fmt).info
    assert infos["car"]["vehicle_wh_pct"][0] == pytest.approx(85.0, abs=0.5)
    assert infos["motorcycle"]["vehicle_wh_pct"][0] == pytest.approx(62.0, abs=0.5)
    assert infos["car"]["vehicle_bottom"] > infos["motorcycle"]["vehicle_bottom"]
    assert infos["car"]["car_retry"] is False


def test_hidden_car_gets_one_retry_and_motorcycle_none(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fmt = _standin_format()
    _stub_all(monkeypatch)
    p_main = _write_photo(tmp_path / "main.png", 600, 450)
    p_sec = _write_photo(tmp_path / "sec.png", 600, 450)
    retries: list[bool] = []
    real = geometry.layout_vehicle

    def _spy(*args: object, retry: bool = False, **kw: object):
        retries.append(retry)
        return real(*args, retry=retry, **kw)

    monkeypatch.setattr(geometry, "layout_vehicle", _spy)
    verdicts = iter(["vehicle_hidden", None])
    monkeypatch.setattr(checks, "check_vehicle_hidden", lambda va, pa: next(verdicts))
    req = LayoutRequest("vehicle", (SourcePhoto(p_main),), (SourcePhoto(p_sec),), "car", fmt.key, str(tmp_path / "car"))
    res = build_layout(req, fmt)
    assert retries == [False, True]
    assert res.info["car_retry"] is True
    assert res.info["vehicle_wh_pct"][0] == pytest.approx(70.0, abs=0.5)

    retries.clear()
    monkeypatch.setattr(checks, "check_vehicle_hidden", lambda va, pa: "vehicle_hidden")
    with pytest.raises(LayoutRejected) as exc:
        build_layout(req, fmt)
    assert exc.value.reason == "vehicle_hidden"
    assert retries == [False, True]

    retries.clear()
    moto = LayoutRequest("vehicle", (SourcePhoto(p_main),), (SourcePhoto(p_sec),), "motorcycle", fmt.key, str(tmp_path / "m"))
    with pytest.raises(LayoutRejected):
        build_layout(moto, fmt)
    assert retries == [False]


def test_vehicle_matte_keeps_only_the_largest_vehicle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fmt = _standin_format()
    p_sec = _write_photo(tmp_path / "sec.png", 600, 450)
    both = np.zeros((450, 600), np.float32)
    both[100:350, 30:330] = 1.0
    both[150:300, 400:580] = 1.0  # second, smaller vehicle
    only_big = both.copy()
    only_big[:, 380:] = 0.0
    results = {}
    for name, alpha in (("both", both), ("big", only_big)):
        monkeypatch.setattr(mattes, "subject_alpha", lambda bgr, a=alpha: a)
        req = LayoutRequest("single_vehicle", (SourcePhoto(p_sec),), (), "car", fmt.key, str(tmp_path / name))
        results[name] = build_layout(req, fmt)
    assert results["both"].info["subject_wh_pct"] == pytest.approx(results["big"].info["subject_wh_pct"])
