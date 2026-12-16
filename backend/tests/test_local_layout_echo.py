"""Tests for local_layout.echo (upload-echo detection)."""
from __future__ import annotations

import os
from pathlib import Path

import cv2
import numpy as np
import pytest

from app.services.local_layout.echo import is_upload_echo


def _textured_bgr(w: int, h: int, seed: int = 1) -> np.ndarray:
    rng = np.random.default_rng(seed)
    base = rng.integers(20, 235, (h // 8, w // 8, 3), dtype=np.uint8)
    return cv2.resize(base, (w, h), interpolation=cv2.INTER_CUBIC)


def _encode(bgr: np.ndarray, ext: str = ".png", quality: int = 90) -> bytes:
    params = [cv2.IMWRITE_JPEG_QUALITY, quality] if ext == ".jpg" else []
    ok, buf = cv2.imencode(ext, bgr, params)
    assert ok
    return bytes(buf)


def test_echo_detects_exact_bytes_reencode_and_resize(tmp_path: Path) -> None:
    img = _textured_bgr(320, 400, seed=11)
    upload = tmp_path / "layout.png"
    raw_png = _encode(img, ".png")
    upload.write_bytes(raw_png)

    assert is_upload_echo(raw_png, [str(upload)]) is True

    reencoded_jpg = _encode(img, ".jpg", quality=80)
    assert is_upload_echo(reencoded_jpg, [str(upload)]) is True

    resized = cv2.resize(img, (256, 320), interpolation=cv2.INTER_AREA)
    assert is_upload_echo(_encode(resized, ".png"), [str(upload)]) is True


def test_echo_rejects_different_image_and_skips_mismatched_aspect_ratio(tmp_path: Path) -> None:
    up_a = _textured_bgr(320, 400, seed=1)
    up_b = _textured_bgr(320, 400, seed=99)
    path_a = tmp_path / "a.png"
    path_a.write_bytes(_encode(up_a))

    assert is_upload_echo(_encode(up_b), [str(path_a)]) is False

    # Same colors when stretched, but aspect ratio differs by > 1% -> comparison skipped.
    wide_solid = np.full((200, 400, 3), 128, dtype=np.uint8)
    tall_solid = np.full((400, 200, 3), 128, dtype=np.uint8)
    wide_path = tmp_path / "wide.png"
    wide_path.write_bytes(_encode(wide_solid))
    assert is_upload_echo(_encode(tall_solid), [str(wide_path)]) is False


def test_echo_handles_empty_missing_or_invalid_inputs(tmp_path: Path) -> None:
    img_bytes = _encode(_textured_bgr(100, 125))
    assert is_upload_echo(b"", [str(tmp_path / "x.png")]) is False
    assert is_upload_echo(img_bytes, []) is False
    assert is_upload_echo(img_bytes, [str(tmp_path / "missing.png")]) is False
    valid_path = tmp_path / "valid.png"
    valid_path.write_bytes(img_bytes)
    assert is_upload_echo(b"not-an-image", [str(valid_path)]) is False


@pytest.mark.skipif(not os.getenv("LOCAL_LAYOUT_SAMPLES"), reason="LOCAL_LAYOUT_SAMPLES not set")
def test_echo_prototype_real_edits_and_reencoded_uploads() -> None:
    proto = Path("/Users/rickyanwar/Developments/Content Creator/Prompt motorsport/Tests_LocalFirst")
    real_cases = [
        (proto / "set7_chatgpt_fixed/chatgpt_1080x1380.png", [proto / "set7/layout.png", proto / "set7/source_01.png", proto / "set7/source_02.png"]),
        (proto / "set8_chatgpt_fixed/chatgpt_1080x1380.png", [proto / "set8/layout.png", proto / "set8/source_01.png", proto / "set8/source_02.png"]),
        (proto / "single1_chatgpt_fixed/chatgpt_1080x1380.png", [proto / "single1/layout.png", proto / "single1/source_01.png"]),
        (proto / "set7_style3/codex/final_1080x1380.png", [proto / "set7_style3/layout.png", proto / "set7_style3/source_01.png", proto / "set7_style3/source_02.png", proto / "set7_style3/source_03.png", proto / "set7_style3/source_04.png"]),
        (proto / "set8_style/codex/final_1080x1380.png", [proto / "set8_style/layout.png", proto / "set8_style/source_01.png", proto / "set8_style/source_02.png", proto / "set8_style/source_03.png", proto / "set8_style/source_04.png"]),
        (proto / "set9/codex/final_1080x1380.png", [proto / "set9/layout.png", proto / "set9/source_01.png", proto / "set9/source_02.png", proto / "set9/source_03.png"]),
        (proto / "set9/codex/final_raw.png", [proto / "set9/layout.png", proto / "set9/source_01.png", proto / "set9/source_02.png", proto / "set9/source_03.png"]),
    ]
    for result_path, uploads in real_cases:
        assert is_upload_echo(result_path.read_bytes(), [str(p) for p in uploads]) is False, str(result_path)

    # Re-encoded/resized copy of uploaded files must trigger echo detection.
    for upload in [proto / "set7/layout.png", proto / "set7_style3/source_04.png", proto / "single1/source_01.png"]:
        bgr = cv2.imread(str(upload))
        resized = cv2.resize(bgr, (int(bgr.shape[1] * 0.9), int(bgr.shape[0] * 0.9)), interpolation=cv2.INTER_AREA)
        assert is_upload_echo(_encode(resized, ".jpg", quality=85), [str(upload)]) is True
