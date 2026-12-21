"""Tests for image format manifests, prompt building, and GET /image-formats."""

import json
import logging
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
import pytest

from app.api.deps import get_current_user
from app.main import app
from app.services.local_layout import formats


@pytest.fixture(autouse=True)
def _clear_format_cache():
    formats._formats.cache_clear()
    yield
    formats._formats.cache_clear()


def _write_format(root: Path, folder_name: str, manifest: dict, files: dict[str, str] | None = None) -> Path:
    folder = root / folder_name
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    for name, body in (files or {}).items():
        (folder / name).write_text(body, encoding="utf-8")
    return folder


def _valid_manifest(key: str = "sample_fmt", **overrides) -> dict:
    data = {
        "key": key,
        "name": "Sample Format",
        "description": "Sample description",
        "version": 1,
        "sports": ["motorsport"],
        "canvas": [1080, 1350],
        "request_size": "1024x1280",
        "geometry": {"head_top": 40},
        "finish": {"grain": 2.0},
        "prompts": {
            "inset": "inset.txt",
            "vehicle": "vehicle.txt",
            "single_person": "single_person.txt",
            "single_vehicle": "single_vehicle.txt",
        },
        "vehicle_blocks": {
            "motorcycle": "block_moto.txt",
            "car": "block_car.txt",
        },
    }
    data.update(overrides)
    return data


_VALID_FILES = {
    "inset.txt": "Two people inset prompt.",
    "vehicle.txt": "Person with {vehicle}. {vehicle_block}",
    "single_person.txt": "One person prompt.",
    "single_vehicle.txt": "One {vehicle}. {vehicle_block}",
    "block_moto.txt": "Motorcycle details.",
    "block_car.txt": "Race car details.",
}


def test_real_photo_v1_loads_and_builds_all_prompts():
    all_formats = formats.list_formats()
    assert len(all_formats) >= 1
    assert formats.is_known_format("real_photo_v1") is True
    assert formats.is_known_format("missing_fmt") is False
    assert formats.is_known_format(None) is False
    assert formats.is_known_format("") is False

    fmt = formats.get_format("real_photo_v1")
    assert fmt.key == "real_photo_v1"
    assert fmt.canvas == (1080, 1350)
    assert fmt.request_size == "1024x1280"
    assert fmt.layouts == ("inset", "vehicle", "single_person", "single_vehicle")
    assert fmt.sports == ("motorsport",)

    with pytest.raises(AttributeError):
        fmt.name = "changed"  # type: ignore[misc]

    for kind in ("inset", "single_person"):
        for vehicle_kind in (None, "motorcycle", "car"):
            prompt = formats.build_prompt(fmt, kind, vehicle_kind)  # type: ignore[arg-type]
            assert prompt
            assert "{" not in prompt and "}" not in prompt

    for kind in ("vehicle", "single_vehicle"):
        moto_prompt = formats.build_prompt(fmt, kind, "motorcycle")
        assert "{" not in moto_prompt and "}" not in moto_prompt
        assert "motorcycle" in moto_prompt.lower()

        car_prompt = formats.build_prompt(fmt, kind, "car")
        assert "{" not in car_prompt and "}" not in car_prompt
        assert "race car" in car_prompt.lower()


def test_get_format_unknown_raises_key_error():
    with pytest.raises(KeyError):
        formats.get_format("does_not_exist")


@pytest.mark.parametrize("kind", ["vehicle", "single_vehicle"])
@pytest.mark.parametrize("vehicle_kind", [None, "", "truck"])
def test_build_prompt_requires_known_vehicle_kind(kind, vehicle_kind):
    fmt = formats.get_format("real_photo_v1")
    with pytest.raises(ValueError):
        formats.build_prompt(fmt, kind, vehicle_kind)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "bad_prompt",
    [
        "Hello {unknown_token}",
        "Hello {FooBar}",
        "Hello {vehicle_2}",
        "Hello {}",
        "Unclosed {brace",
    ],
)
def test_build_prompt_rejects_unknown_tokens(tmp_path, bad_prompt):
    folder = _write_format(
        tmp_path,
        "token_test",
        _valid_manifest("token_test", prompts={"inset": "inset.txt"}, vehicle_blocks={}),
        {"inset.txt": bad_prompt},
    )
    fmt = formats.load_format(folder)
    with pytest.raises(ValueError, match="unknown token"):
        formats.build_prompt(fmt, "inset", None)


def test_build_prompt_rejects_vehicle_token_in_non_vehicle_layout(tmp_path):
    folder = _write_format(
        tmp_path,
        "inset_token",
        _valid_manifest("inset_token", prompts={"inset": "inset.txt"}, vehicle_blocks={}),
        {"inset.txt": "Unexpected {vehicle}"},
    )
    fmt = formats.load_format(folder)
    with pytest.raises(ValueError, match="unknown token"):
        formats.build_prompt(fmt, "inset", "car")


def test_load_all_skips_invalid_folders_and_keeps_valid(tmp_path, caplog):
    _write_format(tmp_path, "valid_fmt", _valid_manifest("valid_fmt"), _VALID_FILES)

    # 1. Key does not match folder name
    _write_format(tmp_path, "wrong_dir", _valid_manifest("other_name"), _VALID_FILES)
    # 2. Invalid key characters (hyphen)
    _write_format(tmp_path, "bad-key", _valid_manifest("bad-key"), _VALID_FILES)
    # 3. Boolean in canvas (isinstance(True, int) trap)
    _write_format(tmp_path, "bool_canvas", _valid_manifest("bool_canvas", canvas=[True, 1350]), _VALID_FILES)
    # 4. Non-positive canvas
    _write_format(tmp_path, "zero_canvas", _valid_manifest("zero_canvas", canvas=[0, 1350]), _VALID_FILES)
    # 5. Missing prompt file
    _write_format(tmp_path, "missing_txt", _valid_manifest("missing_txt"), {"inset.txt": "hi"})
    # 6. Path traversal outside format folder
    (tmp_path / "secret.txt").write_text("outside", encoding="utf-8")
    _write_format(
        tmp_path,
        "escape_fmt",
        _valid_manifest("escape_fmt", prompts={"inset": "../secret.txt"}, vehicle_blocks={}),
    )
    # 7. Unknown layout kind
    _write_format(
        tmp_path,
        "bad_layout",
        _valid_manifest("bad_layout", prompts={"split": "inset.txt"}, vehicle_blocks={}),
        {"inset.txt": "x"},
    )
    # 8. Unknown vehicle kind
    _write_format(
        tmp_path,
        "bad_vehicle",
        _valid_manifest("bad_vehicle", vehicle_blocks={"boat": "block_car.txt"}),
        _VALID_FILES,
    )
    # 9. Broken JSON
    broken = tmp_path / "broken_json"
    broken.mkdir()
    (broken / "manifest.json").write_text("{not valid json", encoding="utf-8")

    with caplog.at_level(logging.ERROR):
        loaded = formats.load_all(tmp_path)

    assert list(loaded.keys()) == ["valid_fmt"]
    for bad in (
        "wrong_dir",
        "bad-key",
        "bool_canvas",
        "zero_canvas",
        "missing_txt",
        "escape_fmt",
        "bad_layout",
        "bad_vehicle",
        "broken_json",
    ):
        assert bad in caplog.text


def test_list_formats_is_lru_cached():
    with patch.object(formats, "load_all", wraps=formats.load_all) as spy:
        first = formats.list_formats()
        second = formats.list_formats()
        assert first == second
        assert spy.call_count == 1
        formats._formats.cache_clear()
        formats.list_formats()
        assert spy.call_count == 2


def test_image_formats_endpoint_requires_auth_and_returns_metadata():
    client = TestClient(app)
    unauth = client.get("/image-formats")
    assert unauth.status_code in (401, 403)

    previous = app.dependency_overrides.copy()
    app.dependency_overrides[get_current_user] = lambda: "admin"
    try:
        res = client.get("/image-formats")
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(previous)

    assert res.status_code == 200
    body = res.json()
    assert isinstance(body, list)
    real = next(item for item in body if item["key"] == "real_photo_v1")
    assert set(real.keys()) == {"key", "name", "description", "sports", "layouts"}
    assert real["sports"] == ["motorsport"]
    assert real["layouts"] == ["inset", "vehicle", "single_person", "single_vehicle"]
    assert real["name"]
    assert real["description"]


def test_source_circle_prompt_block_only_on_inset_and_after_same_person():
    fmt = formats.get_format("real_photo_v1")
    assert fmt.geometry["source_circle_margin"] == 40
    assert fmt.geometry["source_circle_overlap"] == [0.06, 0.10]
    assert fmt.source_circle_block

    base = formats.build_prompt(fmt, "inset", None)
    assert fmt.source_circle_block not in base
    assert fmt.same_person_block not in base

    with_circle = formats.build_prompt(fmt, "inset", None, is_source_circle=True)
    assert with_circle == f"{base}\n\n{fmt.source_circle_block}"

    with_both = formats.build_prompt(fmt, "inset", None, is_same_person=True, is_source_circle=True)
    assert with_both == f"{base}\n\n{fmt.same_person_block}\n\n{fmt.source_circle_block}"
    assert with_both.index(fmt.same_person_block) < with_both.index(fmt.source_circle_block)

    with_all = formats.build_prompt(
        fmt, "inset", None, is_body_short=True, is_same_person=True, is_source_circle=True
    )
    assert with_all == f"{base}\n\n{fmt.short_body_block}\n\n{fmt.same_person_block}\n\n{fmt.source_circle_block}"

    for kind, vk in (("single_person", None), ("vehicle", "motorcycle"), ("single_vehicle", "car")):
        prompt = formats.build_prompt(fmt, kind, vk, is_source_circle=True)  # type: ignore[arg-type]
        assert fmt.source_circle_block not in prompt


def test_source_circle_block_is_optional_and_rejects_bad_paths_or_tokens(tmp_path):
    plain_folder = _write_format(
        tmp_path,
        "no_circle_block",
        _valid_manifest("no_circle_block"),
        _VALID_FILES,
    )
    plain_fmt = formats.load_format(plain_folder)
    assert plain_fmt.source_circle_block == ""
    assert formats.build_prompt(plain_fmt, "inset", None, is_source_circle=True) == "Two people inset prompt."

    (tmp_path / "outside.txt").write_text("secret", encoding="utf-8")
    escape_folder = _write_format(
        tmp_path,
        "escape_circle_block",
        _valid_manifest("escape_circle_block", source_circle_block="../outside.txt"),
        _VALID_FILES,
    )
    with pytest.raises(ValueError, match="prompt file"):
        formats.load_format(escape_folder)

    bad_token_folder = _write_format(
        tmp_path,
        "token_circle_block",
        _valid_manifest("token_circle_block", source_circle_block="block_circle.txt"),
        {**_VALID_FILES, "block_circle.txt": "Bad {stray_token}"},
    )
    token_fmt = formats.load_format(bad_token_folder)
    with pytest.raises(ValueError, match="unknown token"):
        formats.build_prompt(token_fmt, "inset", None, is_source_circle=True)


@pytest.mark.parametrize("value", [0, -1, 40.5, True, False, "40"])
def test_manifest_source_circle_margin_must_be_positive_integer(tmp_path, value):
    with pytest.raises(ValueError, match="source_circle_margin"):
        formats._validate_geometry({"source_circle_margin": value})

    bad_folder = _write_format(
        tmp_path,
        "bad_margin",
        _valid_manifest("bad_margin", geometry={"head_top": 40, "source_circle_margin": value}),
        _VALID_FILES,
    )
    with pytest.raises(ValueError, match="source_circle_margin"):
        formats.load_format(bad_folder)


@pytest.mark.parametrize(
    "value",
    [
        "0.06,0.10",
        0.1,
        {},
        [],
        [0.06],
        [0.06, 0.08, 0.10],
        [True, 0.5],
        [0.1, False],
        [-0.01, 0.5],
        [0.1, 1.01],
        [0.10, 0.06],
        ["0.06", "0.10"],
        [None, 0.1],
    ],
)
def test_manifest_source_circle_overlap_must_be_two_ascending_unit_numbers(tmp_path, value):
    with pytest.raises(ValueError, match="source_circle_overlap"):
        formats._validate_geometry({"source_circle_overlap": value})

    bad_folder = _write_format(
        tmp_path,
        "bad_overlap",
        _valid_manifest("bad_overlap", geometry={"head_top": 40, "source_circle_overlap": value}),
        _VALID_FILES,
    )
    with pytest.raises(ValueError, match="source_circle_overlap"):
        formats.load_format(bad_folder)


@pytest.mark.parametrize("value", [float("nan"), float("inf")])
def test_manifest_source_circle_overlap_rejects_non_finite_numbers(value):
    with pytest.raises(ValueError, match="source_circle_overlap"):
        formats._validate_geometry({"source_circle_overlap": [0.0, value]})


def test_manifest_source_circle_geometry_accepts_valid_and_omitted_values():
    formats._validate_geometry({})
    formats._validate_geometry({"source_circle_margin": 40, "source_circle_overlap": [0.06, 0.10]})
    formats._validate_geometry({"source_circle_margin": 1, "source_circle_overlap": [0, 1]})
    formats._validate_geometry({"source_circle_overlap": (0.05, 0.05)})


def test_source_circle_prompt_block_only_for_inset_and_after_same_person(tmp_path):
    fmt = formats.get_format("real_photo_v1")
    assert "CIRCLE IS A SCENE" in fmt.source_circle_block
    inset_source = formats.build_prompt(fmt, "inset", None, is_source_circle=True)
    assert "CIRCLE IS A SCENE" in inset_source
    assert "CIRCLE IS A SCENE" not in formats.build_prompt(fmt, "inset", None)
    assert "CIRCLE IS A SCENE" not in formats.build_prompt(fmt, "inset", None, is_source_circle=False)
    assert "CIRCLE IS A SCENE" not in formats.build_prompt(fmt, "single_person", None, is_source_circle=True)
    assert "CIRCLE IS A SCENE" not in formats.build_prompt(fmt, "vehicle", "motorcycle", is_source_circle=True)
    assert "CIRCLE IS A SCENE" not in formats.build_prompt(fmt, "single_vehicle", "car", is_source_circle=True)

    both = formats.build_prompt(fmt, "inset", None, is_same_person=True, is_source_circle=True)
    assert "SAME PERSON TWICE" in both and "CIRCLE IS A SCENE" in both
    assert both.index("SAME PERSON TWICE") < both.index("CIRCLE IS A SCENE")

    # Optional field: formats without source_circle_block keep working.
    no_block = formats.load_format(_write_format(tmp_path, "plain_fmt", _valid_manifest("plain_fmt"), _VALID_FILES))
    assert no_block.source_circle_block == ""
    assert formats.build_prompt(no_block, "inset", None, is_source_circle=True) == _VALID_FILES["inset.txt"]

    # Missing source_circle_block file fails validation.
    bad_folder = _write_format(
        tmp_path,
        "missing_sc",
        _valid_manifest("missing_sc", source_circle_block="missing.txt"),
        _VALID_FILES,
    )
    with pytest.raises(ValueError, match="missing"):
        formats.load_format(bad_folder)


@pytest.mark.parametrize("margin", [0, -1, 1.5, True, "40"])
def test_manifest_rejects_invalid_source_circle_margin(margin):
    with pytest.raises(ValueError, match="source_circle_margin"):
        formats._validate_geometry({"source_circle_margin": margin})


@pytest.mark.parametrize(
    "overlap",
    [
        [0.1],
        [0.05, 0.1, 0.2],
        [-0.01, 0.1],
        [0.1, 1.01],
        [0.15, 0.10],
        [True, 0.5],
        ["0.06", "0.10"],
        0.1,
        [float("nan"), 0.5],
    ],
)
def test_manifest_rejects_invalid_source_circle_overlap(overlap):
    with pytest.raises(ValueError, match="source_circle_overlap"):
        formats._validate_geometry({"source_circle_overlap": overlap})


def test_real_photo_v1_manifest_source_circle_geometry_is_valid():
    fmt = formats.get_format("real_photo_v1")
    assert fmt.geometry["source_circle_margin"] == 40
    assert fmt.geometry["source_circle_overlap"] == [0.06, 0.10]
    formats._validate_geometry(fmt.geometry)
    formats._validate_geometry({"source_circle_margin": 40, "source_circle_overlap": [0, 1]})
    formats._validate_geometry({"source_circle_overlap": [0.1, 0.1]})
