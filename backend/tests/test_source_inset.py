"""Reuse the source's own circle photo (owner 2026-12-18)."""
import io

import pytest
from PIL import Image

from app.services import source_inset
from app.services.local_layout import adapters
from app.services.local_layout.roles import RoleDecision
from app.services.local_layout.types import SourcePhoto


def _card() -> bytes:
    img = Image.new("RGB", (1080, 1350), (20, 20, 20))
    img.paste((200, 30, 30), (60, 60, 460, 460))  # the circle photo area
    out = io.BytesIO()
    img.save(out, "JPEG")
    return out.getvalue()


@pytest.mark.parametrize("box, ok", [
    ({"inset": True, "x0": 0.05, "y0": 0.04, "x1": 0.43, "y1": 0.34}, True),
    ({"inset": False, "x0": 0.05, "y0": 0.04, "x1": 0.43, "y1": 0.34}, False),   # no circle
    ({"inset": True, "x0": 0.0, "y0": 0.0, "x1": 1.0, "y1": 1.0}, False),        # the main photo itself
    ({"inset": True, "x0": 0.9, "y0": 0.9, "x1": 0.95, "y1": 0.95}, False),      # a badge, too small
    ({"inset": True, "x0": 0.0, "y0": 0.4, "x1": 0.6, "y1": 0.5}, False),        # a banner, not a circle
    ({"inset": True, "x0": "a"}, False),
    (None, False),
])
def test_only_a_plausible_circle_box_is_used(box, ok):
    assert (source_inset.valid_box(box) is not None) is ok


def test_crop_trims_the_ring_and_saves(tmp_path, monkeypatch):
    monkeypatch.setattr(source_inset, "_ask_box", lambda image, person: {"inset": True, "x0": 60 / 1080, "y0": 60 / 1350, "x1": 460 / 1080, "y1": 460 / 1350})
    path = source_inset.crop_source_inset(_card(), "Jeremy Clarkson", tmp_path)
    crop = Image.open(path)
    assert crop.size == (320, 320)                      # 400 px box minus 10% on every side
    assert crop.getpixel((160, 160))[0] > 150           # the photo inside, not the dark card


def test_vision_error_means_no_crop(tmp_path, monkeypatch):
    def boom(image, person):
        raise RuntimeError("vision down")
    monkeypatch.setattr(source_inset, "_ask_box", boom)
    assert source_inset.crop_source_inset(_card(), "X", tmp_path) is None


def _decision(second):
    return RoleDecision(True, "Lewis Hamilton", second, False, "none", "r")


def test_local_layout_uses_the_source_circle_only_without_gallery_photos(monkeypatch):
    calls = []
    monkeypatch.setattr("app.services.source_inset.crop_source_inset", lambda b, p, d: calls.append(p) or "/x/crop.jpg")
    have = [SourcePhoto("/g/clarkson.jpg", subject="Jeremy Clarkson")]
    assert adapters.with_source_inset(have, _decision("Jeremy Clarkson"), b"img") == have
    assert adapters.with_source_inset([], _decision(None), b"img") == []
    assert adapters.with_source_inset([], _decision("Jeremy Clarkson"), None) == []
    assert calls == []
    assert adapters.with_source_inset([], _decision("Jeremy Clarkson"), b"img") == [SourcePhoto("/x/crop.jpg", subject="Jeremy Clarkson")]
