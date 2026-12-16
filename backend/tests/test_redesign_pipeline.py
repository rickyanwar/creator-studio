import os
import pytest
from unittest.mock import patch, MagicMock
from app.services.redesign_pipeline import redesign_card
from app.services.visual_engine import GenerationResult, NoAllowedEngine
from app.models.publish_jobs import PublishJob
from app.models.target_fanpages import TargetFanpage
from app.models.posts import Post
from app.models.radar import RadarStoryDecision
from app.models.f1_drivers import F1Driver

@pytest.fixture
def dummy_deps():
    post = Post(image_local_paths=["/source.jpg"])
    fanpage = TargetFanpage(radar_niches=["F1"])
    return post, fanpage

@patch("app.services.redesign_pipeline.analyze_ig_post")
@patch("app.services.redesign_pipeline.choose_layout")
@patch("app.services.redesign_pipeline.plan_photos")
@patch("app.services.redesign_pipeline.get_driver")
@patch("app.services.redesign_pipeline.generate_ex")
@patch("app.services.redesign_pipeline.check_generated")
@patch("app.services.redesign_pipeline.upscale_image_bytes")
@patch("builtins.open")
@patch("os.makedirs")
@pytest.mark.parametrize("full_name, header", [("Max Verstappen", "MAX VERSTAPPEN"), (None, "VERSTAPPEN")])
def test_redesign_team_radio(
    mock_makedirs, mock_open, mock_upscale, mock_check, mock_generate, mock_driver, mock_plan, mock_layout, mock_analyze, dummy_deps, full_name, header
):
    post, fanpage = dummy_deps
    
    analysis = MagicMock(type="team_radio", main_subject="Max", radio_lines=[("driver", "yes")])
    mock_analyze.return_value = analysis
    
    mock_layout.return_value = MagicMock(layout="team_radio")
    
    mock_plan_res = MagicMock()
    mock_plan_res.hero = MagicMock(path="/hero.jpg", gallery_id=1)
    mock_plan_res.inset = None
    mock_plan_res.notes = []
    mock_car = MagicMock(path="/car.jpg"); mock_car.gallery_id = 2; mock_plan_res.extra = [mock_car]
    mock_plan.return_value = mock_plan_res
    
    driver = F1Driver(full_name=full_name, surname="Verstappen", number=1, team_colour="#000000", team_name="Red Bull Racing")
    mock_driver.return_value = driver
    
    mock_generate.return_value = GenerationResult(b"gen", "9router", {}, None)
    mock_check.return_value = MagicMock(passed=True, problems=[])
    mock_upscale.return_value = b"upscaled"
    
    decision = RadarStoryDecision(id=1)
    
    # Team radio skips template rendering
    res = redesign_card(MagicMock(), post=post, fanpage=fanpage, job=None, decision=decision)
    
    assert res.ok is True
    assert res.layout == "team_radio"
    assert res.final_text_rendered_by == "ai"
    assert mock_generate.call_count == 1
    assert mock_check.call_args.kwargs["expected_header"] == (header, "#1")
    assert mock_check.call_args.kwargs["expected_lines"] == ("yes",)
    
    req = mock_generate.call_args[0][1]  # generate(db, req, ...)
    assert len(req.refs) == 4
    assert req.refs[0] == "/hero.jpg"
    assert req.refs[1] == "/car.jpg"
    assert req.refs[2].endswith("style_hadjar.png")
    assert req.refs[3].endswith("style_radio_format.png")
    assert os.path.isfile(req.refs[2]) and os.path.isfile(req.refs[3])
    
    assert decision.used_photo_key == "/hero.jpg|/car.jpg"

@patch("app.services.redesign_pipeline.analyze_ig_post")
@patch("app.services.redesign_pipeline.choose_layout")
@patch("app.services.redesign_pipeline.plan_photos")
@patch("app.services.redesign_pipeline.get_driver")
@patch("app.services.redesign_pipeline.generate_ex")
@patch("app.services.redesign_pipeline.check_generated")
@patch("app.services.redesign_pipeline.upscale_image_bytes")
@patch("builtins.open")
@patch("os.makedirs")
@pytest.mark.parametrize("engine_unavailable", [False, True])
def test_redesign_qa_fail_single_call(
    mock_makedirs, mock_open, mock_upscale, mock_check, mock_generate, mock_driver, mock_plan, mock_layout, mock_analyze, dummy_deps, engine_unavailable
):
    post, fanpage = dummy_deps
    
    analysis = MagicMock(type="team_radio", main_subject="Max", radio_lines=[])
    mock_analyze.return_value = analysis
    
    mock_layout.return_value = MagicMock(layout="team_radio")
    
    mock_plan_res = MagicMock()
    mock_plan_res.hero = MagicMock(path="/hero.jpg", gallery_id=1)
    mock_plan_res.inset = None
    mock_plan_res.notes = []
    mock_car = MagicMock(path="/car.jpg"); mock_car.gallery_id = 2; mock_plan_res.extra = [mock_car]
    mock_plan.return_value = mock_plan_res
    
    driver = F1Driver(full_name="Max Verstappen", surname="Verstappen", number=1, team_colour="#000000", team_name="Red Bull Racing")
    mock_driver.return_value = driver
    
    mock_generate.return_value = GenerationResult(b"gen", "9router", {}, None)
    if engine_unavailable:
        mock_generate.side_effect = NoAllowedEngine()
    mock_upscale.return_value = b"upscaled"
    
    # QA fails and the single-call pipeline returns without retrying.
    mock_check.return_value = MagicMock(passed=False, problems=["Bad"])
    
    res = redesign_card(MagicMock(), post=post, fanpage=fanpage, job=None, decision=None)
    
    assert res.ok is False
    assert mock_generate.call_count == 1
    assert res.engine_unavailable is engine_unavailable
    if engine_unavailable:
        mock_check.assert_not_called()
    else:
        assert "Bad" in res.problems
        assert "QA failed; no retry (single-call mode)" in res.notes
        mock_check.assert_called_once()


@patch("app.services.redesign_pipeline.analyze_ig_post")
@patch("app.services.redesign_pipeline.choose_layout")
@patch("app.services.redesign_pipeline.plan_photos")
@patch("app.services.redesign_pipeline.local_layout_adapters.prepare_ig_redesign_edit")
@patch("app.services.redesign_pipeline.local_layout_service.finalize", return_value=b"final_car")
@patch("app.services.redesign_pipeline.local_layout_service.cleanup")
@patch("app.services.redesign_pipeline.local_layout_service.local_layout_format", return_value=None)
@patch("app.services.redesign_pipeline.generate_ex")
@patch("app.services.redesign_pipeline.check_generated")
@patch("app.services.redesign_pipeline._finish_card", return_value=("/tmp/out.png", "http://x/out.png"))
@patch("builtins.open")
def test_redesign_codex_single_vehicle_skips_hero_identity_qa(
    mock_open, mock_finish, mock_check, mock_generate, mock_fmt, mock_cleanup, mock_finalize,
    mock_prepare, mock_plan, mock_layout, mock_analyze, dummy_deps
):
    from app.services.local_layout.roles import RoleDecision
    from app.services.local_layout.types import LocalEdit, SourcePhoto

    post, fanpage = dummy_deps
    mock_open.return_value.__enter__.return_value.read.return_value = b"src"
    mock_analyze.return_value = MagicMock(
        type="news", main_subject="Lewis Hamilton", radio_lines=[], mood="neutral", scenario="none"
    )
    mock_layout.return_value = MagicMock(layout="action")
    mock_plan_res = MagicMock()
    mock_plan_res.hero = MagicMock(path="/car.jpg", gallery_id=5)
    mock_plan_res.inset = None
    mock_plan_res.notes = []
    mock_plan_res.extra = []
    mock_plan.return_value = mock_plan_res

    car = SourcePhoto(path="/car.jpg", subject="Lewis Hamilton", gallery_image_id=5)
    edit = LocalEdit(
        format_key="real_photo_v1", kind="single_vehicle",
        refs=("/layout.png", "/car.jpg", "/closeups.png"),
        prompt="CAR PROMPT", size="1024x1280", main=car, second=None,
    )
    decision = RoleDecision(True, "Lewis Hamilton", None, True, "car", "car only")
    mock_prepare.return_value = (edit, decision, MagicMock(key="real_photo_v1"))
    mock_generate.return_value = GenerationResult(b"codex_car", "9router", {}, None)
    mock_check.return_value = MagicMock(passed=True, problems=())

    with patch("app.services.redesign_pipeline.qa_enabled", return_value=True):
        res = redesign_card(MagicMock(), post=post, fanpage=fanpage, job=None, decision=None)

    assert res.ok is True
    mock_check.assert_called_once()
    assert mock_check.call_args.kwargs["hero_ref_path"] is None
    assert mock_check.call_args.kwargs["layout"] == "action"
