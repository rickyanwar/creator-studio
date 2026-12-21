import pytest
from unittest.mock import MagicMock, patch

from app.models.posts import Post
from app.models.target_fanpages import TargetFanpage
from app.services.local_layout.roles import RoleDecision
from app.services.local_layout.types import LocalEdit, SourcePhoto
from app.services.redesign_pipeline import _inset_qa_modes, redesign_card
from app.services.visual_engine import GenerationResult


@pytest.mark.parametrize("kind,second_path,expected", [
    ("inset", "/tmp/c2l_circle.png", ["scene"]),
    ("inset", "/tmp/c2r_circle.png", ["scene"]),
    ("inset", "/tmp/c2_circle.png", ["scene"]),
    ("inset", "/gallery/charles_leclerc.jpg", ["real"]),
    ("inset", None, []),
    ("vehicle", "/tmp/c2l_circle.png", []),
    ("single_person", None, []),
])
def test_inset_qa_modes(kind, second_path, expected):
    main = SourcePhoto(path="/gallery/max.jpg", subject="Max Verstappen", gallery_image_id=1)
    second = SourcePhoto(path=second_path, subject="inset") if second_path is not None else None
    edit = LocalEdit(
        format_key="real_photo_v1",
        kind=kind,
        refs=("/layout.png", main.path),
        prompt="PROMPT",
        size="1024x1280",
        main=main,
        second=second,
    )
    assert _inset_qa_modes(edit) == expected


@pytest.mark.parametrize("second_path,expected_mode", [
    ("/tmp/c2l_circle.png", "scene"),
    ("/gallery/driver.jpg", "real"),
])
@patch("app.services.redesign_pipeline.analyze_ig_post")
@patch("app.services.redesign_pipeline.choose_layout")
@patch("app.services.redesign_pipeline.plan_photos")
@patch("app.services.redesign_pipeline.local_layout_adapters.prepare_ig_redesign_edit")
@patch("app.services.redesign_pipeline.local_layout_service.finalize", return_value=b"final_inset")
@patch("app.services.redesign_pipeline.local_layout_service.cleanup")
@patch("app.services.redesign_pipeline.local_layout_service.local_layout_format", return_value=None)
@patch("app.services.redesign_pipeline.generate_ex")
@patch("app.services.redesign_pipeline.check_generated")
@patch("app.services.redesign_pipeline._finish_card", return_value=("/tmp/out.png", "http://x/out.png"))
@patch("builtins.open")
def test_redesign_card_passes_scene_or_real_inset_mode(
    mock_open, mock_finish, mock_check, mock_generate, mock_fmt, mock_cleanup, mock_finalize,
    mock_prepare, mock_plan, mock_layout, mock_analyze, second_path, expected_mode
):
    post = Post(image_local_paths=["/source.jpg"])
    fanpage = TargetFanpage(radar_niches=["F1"])

    mock_open.return_value.__enter__.return_value.read.return_value = b"src"
    mock_analyze.return_value = MagicMock(
        type="news", main_subject="Max Verstappen", speaker=None,
        radio_lines=[], mood="neutral", scenario="transfer", target_team="Ferrari", weather="dry",
    )
    mock_layout.return_value = MagicMock(layout="inset")

    mock_plan_res = MagicMock()
    mock_plan_res.hero = MagicMock(path="/hero.jpg", gallery_id=5, url=None, source="gallery")
    mock_plan_res.inset = MagicMock(path=second_path, gallery_id=9, url=None, source="gallery")
    mock_plan_res.inset_is_distinct = True
    mock_plan_res.insets = []
    mock_plan_res.extra = []
    mock_plan_res.notes = []
    mock_plan.return_value = mock_plan_res

    main = SourcePhoto(path="/hero.jpg", subject="Max Verstappen", gallery_image_id=5)
    second = SourcePhoto(path=second_path, subject="inset")
    edit = LocalEdit(
        format_key="real_photo_v1",
        kind="inset",
        refs=("/layout.png", "/hero.jpg", second_path, "/closeups.png"),
        prompt="INSET PROMPT",
        size="1024x1280",
        main=main,
        second=second,
    )
    decision = RoleDecision(True, "Max Verstappen", "inset", False, "none", "inset circle")
    mock_prepare.return_value = (edit, decision, MagicMock(key="real_photo_v1"))
    mock_generate.return_value = GenerationResult(b"codex_inset", "9router", {}, None)
    mock_check.return_value = MagicMock(passed=True, problems=())

    with patch("app.services.redesign_pipeline.qa_enabled", return_value=True):
        res = redesign_card(MagicMock(), post=post, fanpage=fanpage, job=None, decision=None)

    assert res.ok is True
    mock_check.assert_called_once()
    assert mock_check.call_args.kwargs["inset_modes"] == (expected_mode,)
    assert mock_check.call_args.kwargs["inset_ref_paths"] == (second_path,)
    assert mock_check.call_args.kwargs["whatif_target_team"] is None  # real photos wear their own kit
