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
