"""Tests for retired Google Flow video models and template defaults."""

import json
from pathlib import Path

from app.api.gflow_worker import RETIRED_VIDEO_MODELS, current_video_model


TEMPLATE_DIR = Path(__file__).resolve().parents[1] / "app" / "video_templates"


def test_all_video_templates_use_non_retired_models():
    template_files = sorted(p for p in TEMPLATE_DIR.glob("*.json") if not p.name.startswith("_"))
    assert template_files
    for path in template_files:
        data = json.loads(path.read_text(encoding="utf-8"))
        model = data["generation"]["model"]
        assert model not in RETIRED_VIDEO_MODELS, f"{path.name} still uses retired model {model}"


def test_current_video_model_maps_retired_and_keeps_active():
    assert current_video_model("omni-flash") == "omni-1.2-flash"
    assert current_video_model("veo-lite") == "veo-lite"
