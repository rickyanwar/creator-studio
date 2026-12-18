"""Integration tests for local_layout across Pro Poster, IG Redesign, and Speaker/Facebook."""
from __future__ import annotations

import io
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from celery.exceptions import SoftTimeLimitExceeded
from PIL import Image
from sqlalchemy import create_engine, text
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from sqlalchemy.schema import DefaultClause

from app.config import get_settings
from app.models.ai_video import VideoJob
from app.models.design_templates import DesignTemplate
from app.models.f1_drivers import F1Driver
from app.models.facebook_photo_ideas import FacebookPhotoIdea
from app.models.facebook_photo_sources import FacebookPhotoSource
from app.models.fanpage_sources import FanpageSource
from app.models.fb_group_share import FbShareBrandSettings, FbShareGroupJob, FbShareLane
from app.models.gallery import GalleryImage
from app.models.ig_sources import IGSource
from app.models.news_sources import NewsSource
from app.models.posts import Post
from app.models.publish_jobs import ContentType, PublishJob, PublishJobStatus
from app.models.radar import RadarStoryDecision
from app.models.scraped_articles import ScrapedArticle
from app.models.settings import Settings
from app.models.social_publishing import SocialDestination
from app.models.target_fanpages import PublishMode, TargetFanpage
from app.models.vision_check_cache import VisionCheckCache
from app.services import ai_image_reuse, redesign_pipeline, speaker_design, vision_cache
from app.services.fb_share import lanes
from app.services.fb_share.brand_settings import set_brand_share
from app.services.ig_content_classifier import PostAnalysis
from app.services.local_layout import adapters, service, vehicle_check
from app.services.local_layout.roles import RoleDecision
from app.services.local_layout.types import LayoutBusy, LayoutRejected, LayoutRequest, LayoutResult, SourcePhoto
from app.services.pro_poster.pipeline import _REUSE_FORMAT, compose_pro_poster
from app.services.pro_poster.types import (
    ArtDirection,
    EventContext,
    PhotoCandidate,
    PhotoCheck,
    PhotoSelection,
    PosterBrief,
    QAResult,
    Subject,
)
from app.services.visual_engine import GenerationRequest, GenerationResult, VisualEngineDeferred
from app.services.visual_sourcing import InsetPlan, PhotoPlan, PhotoPick
from app.tasks import design_renderer, ig_recreate

sqlite3.register_adapter(list, json.dumps)
NOW = datetime.now(timezone.utc).replace(tzinfo=None)


@compiles(ARRAY, "sqlite")
def _compile_array(type_, compiler, **kw):
    return "TEXT"


@compiles(JSONB, "sqlite")
def _compile_jsonb(type_, compiler, **kw):
    return "JSON"


def _png_bytes(color: tuple[int, int, int] = (20, 60, 120), size: tuple[int, int] = (200, 250)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


def _write_img(path: Path, color: tuple[int, int, int] = (20, 60, 120)) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(_png_bytes(color))
    return str(path)


def _fake_run_layout_factory():
    created_dirs: list[Path] = []

    def fake_run(req: LayoutRequest, **kwargs) -> LayoutResult:
        out = Path(req.out_dir)
        out.mkdir(parents=True, exist_ok=True)
        created_dirs.append(out)
        lp = out / "layout.png"
        cp = out / "closeups.png"
        lp.write_bytes(_png_bytes((200, 30, 30)))
        cp.write_bytes(_png_bytes((30, 200, 30)))
        return LayoutResult(
            kind=req.kind,
            layout_path=str(lp),
            closeups_path=str(cp),
            main=req.main[0],
            second=req.second[0] if req.second else None,
            side="left" if req.kind in ("inset", "vehicle") else None,
        )

    return fake_run, created_dirs


def _parse_sqlite_array(val):
    if not isinstance(val, str):
        return val
    if val.startswith("["):
        return json.loads(val)
    if val == "{}":
        return []
    if val.startswith("{") and val.endswith("}"):
        return [item.strip().strip('"') for item in val[1:-1].split(",") if item.strip()]
    return [val] if val else []


def _sqlite_array_result_processor(orig_rp):
    def _proc(self, dialect, coltype):
        if dialect.name == "sqlite":
            return _parse_sqlite_array
        return orig_rp(self, dialect, coltype)
    return _proc


@pytest.fixture(autouse=True)
def no_live_vision(monkeypatch):
    """Any vision call a test does not mock fails at once (the checks then fail closed) instead of using the network."""
    def _refuse(*args, **kwargs):
        raise RuntimeError("vision is not available in tests")

    monkeypatch.setattr("app.services.design_images._vision_chat", _refuse)


@pytest.fixture
def storage(tmp_path, monkeypatch):
    monkeypatch.setattr(get_settings(), "storage_base_path", str(tmp_path))
    return tmp_path


@pytest.fixture
def db(monkeypatch):
    with patch.object(ARRAY, "result_processor", _sqlite_array_result_processor(ARRAY.result_processor)), \
         patch.object(SocialDestination.__table__.c.supported_media, "server_default", DefaultClause(text("'[]'"))), \
         patch.object(VideoJob.__table__.c.clips_done, "server_default", DefaultClause(text("'[]'"))):
        engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        for model in (
            Settings, TargetFanpage, FanpageSource, IGSource, NewsSource,
            FbShareBrandSettings, FbShareGroupJob, FbShareLane,
            PublishJob, SocialDestination, VideoJob, RadarStoryDecision, GalleryImage, ScrapedArticle,
            Post, DesignTemplate, F1Driver, FacebookPhotoSource, FacebookPhotoIdea, VisionCheckCache,
        ):
            model.__table__.create(engine, checkfirst=True)
        cache_maker = sessionmaker(bind=engine, autocommit=False, autoflush=False)
        monkeypatch.setattr(vision_cache, "SessionLocal", cache_maker)
        with sessionmaker(bind=engine, expire_on_commit=False)() as session:
            session.add(Settings(
                id=1, crawl_interval_minutes=30, max_post_age_days=2,
                ai_provider_primary="gemini", ai_provider_fallback="groq",
                ai_fallback_after_failures=3, ai_fallback_reset_after_minutes=15,
                local_layout_enabled=True, pro_poster_enabled=True,
            ))
            session.add(NewsSource(id=1, name="Autosport", category_url="https://autosport.com/rss"))
            session.add(IGSource(id=71, ig_username="f1_source", niche="F1"))
            session.add_all([
                TargetFanpage(id=1, name="Brand F1", mode2_gallery_niches=["Formula 1"], radar_niches=["F1"],
                              image_format_key="real_photo_v1", accent_color="#FF0000", mode2_publish_mode=PublishMode.manual_review),
                TargetFanpage(id=2, name="Brand Plain", mode2_gallery_niches=["Formula 1"], radar_niches=["F1"],
                              image_format_key=None, accent_color="#FF0000", mode2_publish_mode=PublishMode.manual_review),
            ])
            session.flush()
            set_brand_share(session, 1, True, {})
            set_brand_share(session, 2, True, {})
            session.commit()
            yield session
        engine.dispose()


def _set_enabled(db, enabled: bool) -> None:
    db.query(Settings).first().local_layout_enabled = enabled
    db.commit()


def _make_brief(
    job_id: int = 10, *, hero: str = "Lando Norris", second: str | None = "Oscar Piastri", series: str = "Formula 1",
) -> PosterBrief:
    subjs = [Subject(name=hero, role="hero", team="McLaren")]
    if second:
        subjs.append(Subject(name=second, role="secondary", team="McLaren"))
    return PosterBrief(
        job_id=job_id,
        subjects=tuple(subjs),
        event=EventContext(series=series, vehicle="Formula 1 car", circuit="Monza"),
        story_type="result",
        mood="happy",
        badge_label="F1 NEWS",
        accent_colors=("#FF8000",),
    )


def _check(path: str, *, source: str = "gallery", gid: int | None = 1, person: str = "yes",
           event_match: str = "yes", caption: str | None = None, shows: str = "", role: str = "hero") -> PhotoCheck:
    return PhotoCheck(
        candidate=PhotoCandidate(source=source, gallery_image_id=gid, path_or_url=path, role=role, caption=caption),
        person=person, event_match=event_match, obstructed=False, watermark=False, quality=4, shows=shows,
    )


# ── 1. News Pro Poster ────────────────────────────────────────────────────────


def test_pro_poster_switch_off_identical_and_on_success_and_fallbacks(db, storage):
    hero_path = _write_img(storage / "hero.jpg", (50, 80, 120))
    sec_path = _write_img(storage / "sec.jpg", (120, 80, 50))
    story_path = storage / "story.jpg"
    story_path.write_bytes(_png_bytes((90, 90, 90)))
    car_other = _write_img(storage / "other_car.jpg", (10, 10, 10))
    car_norris = _write_img(storage / "norris_car.jpg", (250, 120, 0))

    fp = db.get(TargetFanpage, 1)
    article = ScrapedArticle(id=101, news_source_id=1, scraped_title="Norris beats Piastri", scraped_content="Race story", article_url="http://x/101")
    job = PublishJob(id=201, fanpage_id=1, content_type=ContentType.news_content, source_article_id=101, status=PublishJobStatus.rendering, design_title="Norris beats Piastri", design_analysis_json={}, is_deleted=False)
    db.add_all([article, job])
    db.commit()

    brief = _make_brief(201)
    sel_main = PhotoSelection(
        hero=_check(hero_path, gid=11),
        context=(
            _check(car_other, gid=12, role="context", person="no", caption="oscar piastri mclaren", shows="Piastri car"),
            _check(car_norris, gid=13, role="context", person="no", caption="lando norris mclaren", shows="Norris car"),
        ),
    )
    sel_sec = PhotoSelection(hero=_check(sec_path, gid=22))
    legacy_dir = ArtDirection(layout="hero_with_context", prompt="LEGACY PROMPT", refs=(hero_path, car_other))
    gen_out = _png_bytes((240, 240, 10))

    # (a) Switch OFF -> byte-identical GenerationRequest, no resolve_roles or run_layout
    _set_enabled(db, False)
    seen_reqs: list[GenerationRequest] = []

    def fake_gen(_db, req, **kw):
        seen_reqs.append(req)
        return GenerationResult(gen_out, "gptcli", {}, None)

    with patch("app.services.pro_poster.pipeline.build_brief", return_value=brief), \
         patch("app.services.story_photo.fetch_story_photo", return_value=story_path.read_bytes()), \
         patch("app.services.pro_poster.photos.select_photos", return_value=sel_main), \
         patch("app.services.pro_poster.art_direction.direct", return_value=legacy_dir), \
         patch("app.services.pro_poster.pipeline.generate_ex", side_effect=fake_gen), \
         patch("app.services.pro_poster.qa.check_safety", return_value=QAResult(passed=True, scores={"identity": 5})), \
         patch("app.services.local_layout.roles.resolve_roles") as mock_roles, \
         patch("app.services.local_layout.service.run_layout") as mock_run:
        res_off = compose_pro_poster(db, fp, job, article)

    assert res_off.image is not None
    assert seen_reqs[-1] == GenerationRequest(layout="inset", refs=legacy_dir.refs, prompt="LEGACY PROMPT", size=legacy_dir.size)
    mock_roles.assert_not_called()
    mock_run.assert_not_called()
    assert "local_layout" not in (job.design_analysis_json or {})

    # (b) Switch ON + success -> inset layout, finalize called, hero QA ref kept, temp cleaned
    _set_enabled(db, True)
    fake_run, created_dirs = _fake_run_layout_factory()
    qa_refs: list[bytes | None] = []
    qa_kwargs: list[dict] = []

    def fake_select(_db, b, **kw):
        hero = next(s for s in b.subjects if s.role == "hero")
        return sel_main if hero.name == "Lando Norris" else sel_sec

    def fake_qa(img, b, *, hero_ref_bytes=None, headline=None, **kwargs):
        qa_refs.append(hero_ref_bytes)
        qa_kwargs.append(kwargs)
        return QAResult(passed=True, scores={"identity": 5})

    decision = RoleDecision(True, "Lando Norris", "Oscar Piastri", False, "car", "text confirmed by image")
    with patch("app.services.pro_poster.pipeline.build_brief", return_value=brief), \
         patch("app.services.story_photo.fetch_story_photo", return_value=story_path.read_bytes()), \
         patch("app.services.pro_poster.photos.select_photos", side_effect=fake_select), \
         patch("app.services.pro_poster.art_direction.direct", return_value=legacy_dir), \
         patch("app.services.local_layout.roles.resolve_roles", return_value=decision), \
         patch("app.services.local_layout.service.run_layout", side_effect=fake_run), \
         patch("app.services.pro_poster.pipeline.generate_ex", side_effect=fake_gen), \
         patch("app.services.pro_poster.qa.check_safety", side_effect=fake_qa):
        res_on = compose_pro_poster(db, fp, job, article)

    assert res_on.image is not None
    req_on = seen_reqs[-1]
    assert req_on.refs[1:3] == (hero_path, sec_path)
    assert req_on.size == "1024x1280"
    assert req_on.prompt != "LEGACY PROMPT"
    assert qa_refs[-1] == Path(hero_path).read_bytes()
    assert qa_kwargs[-1] == {"real_photos": True, "hero_name": "Lando Norris"}
    assert created_dirs and not created_dirs[-1].exists()
    assert job.design_analysis_json["local_layout"] == {
        "format": "real_photo_v1", "kind": "inset", "main": "Lando Norris", "second": "Oscar Piastri", "reason": "text confirmed by image"
    }
    # Check render_design appends local_layout note onto job.design_engine_note (<= 200 chars)
    tpl = DesignTemplate(id=19, name="News Tpl", template_json={"objects": []}, canvas_width=1080, canvas_height=1350, category="news")
    article_rd = ScrapedArticle(id=102, news_source_id=1, scraped_title="Norris beats Piastri", scraped_content="Race story", article_url="http://x/102")
    job_rd = PublishJob(id=202, fanpage_id=1, content_type=ContentType.news_content, source_article_id=102,
                        status=PublishJobStatus.pending_design, design_title="Norris beats Piastri",
                        design_template_id=19, design_analysis_json={}, is_deleted=False)
    db.add_all([tpl, article_rd, job_rd])
    db.commit()
    with patch("app.tasks.design_renderer.SessionLocal", return_value=db), \
         patch("app.tasks.design_renderer._release_queued_lock"), \
         patch("app.services.design_images.resolve_template", return_value=tpl), \
         patch("app.services.pro_poster.pipeline.build_brief", return_value=brief), \
         patch("app.services.story_photo.fetch_story_photo", return_value=story_path.read_bytes()), \
         patch("app.services.pro_poster.photos.select_photos", side_effect=fake_select), \
         patch("app.services.pro_poster.art_direction.direct", return_value=legacy_dir), \
         patch("app.services.local_layout.roles.resolve_roles", return_value=decision), \
         patch("app.services.local_layout.service.run_layout", side_effect=fake_run), \
         patch("app.services.pro_poster.pipeline.generate_ex", side_effect=fake_gen), \
         patch("app.services.pro_poster.qa.check_safety", side_effect=fake_qa), \
         patch("app.tasks.design_renderer.render_card_png", return_value=_png_bytes()):
        design_renderer.render_design.run(job_rd.id)
    assert "real photo format real_photo_v1 · inset · main Lando Norris, inset Oscar Piastri" in job_rd.design_engine_note
    assert len(job_rd.design_engine_note) <= 200

    # (c) Switch ON + not confident / LayoutRejected / LayoutBusy -> unchanged request
    for mode_name in ("not_confident", "rejected", "busy"):
        job.design_analysis_json = {"pro_poster_brief": job.design_analysis_json["pro_poster_brief"], "local_layout": {"stale": True}}
        if mode_name == "not_confident":
            patch_roles = RoleDecision(False, None, None, False, "none", "disagree")
            run_side = fake_run
        elif mode_name == "rejected":
            patch_roles = decision
            run_side = LayoutRejected("two_faces")
        else:
            patch_roles = decision
            run_side = LayoutBusy("no ram")
        with patch("app.services.story_photo.fetch_story_photo", return_value=story_path.read_bytes()), \
             patch("app.services.pro_poster.photos.select_photos", side_effect=fake_select), \
             patch("app.services.pro_poster.art_direction.direct", return_value=legacy_dir), \
             patch("app.services.local_layout.roles.resolve_roles", return_value=patch_roles), \
             patch("app.services.local_layout.vehicle_check.verify_vehicle_photo", return_value=True), \
             patch("app.services.local_layout.service.run_layout", side_effect=run_side), \
             patch("app.services.pro_poster.pipeline.generate_ex", side_effect=fake_gen), \
             patch("app.services.pro_poster.qa.check_safety", side_effect=fake_qa):
            compose_pro_poster(db, fp, job, article)
        assert seen_reqs[-1] == GenerationRequest(layout="inset", refs=legacy_dir.refs, prompt="LEGACY PROMPT", size=legacy_dir.size)
        assert qa_kwargs[-1] == {"real_photos": False, "hero_name": None}
        assert "local_layout" not in job.design_analysis_json

    # (d) face_ref never used, and context photo of another driver never used as vehicle
    face_ref_sel = PhotoSelection(hero=None, face_ref=_check(hero_path, gid=11, event_match="no"), context=(sel_main.context[0],))
    with patch("app.services.story_photo.fetch_story_photo", return_value=None), \
         patch("app.services.pro_poster.photos.select_photos", return_value=face_ref_sel), \
         patch("app.services.pro_poster.art_direction.direct", return_value=legacy_dir), \
         patch("app.services.local_layout.roles.resolve_roles", return_value=RoleDecision(True, "Lando Norris", None, False, "car", "text alone")), \
         patch("app.services.speaker_design.pick_bike_photos", return_value=[]), \
         patch("app.services.local_layout.service.run_layout") as mock_run2, \
         patch("app.services.pro_poster.pipeline.generate_ex", side_effect=fake_gen), \
         patch("app.services.pro_poster.qa.check_safety", side_effect=fake_qa):
        compose_pro_poster(db, fp, job, article)
    mock_run2.assert_not_called()

    # (e) VisualEngineDeferred propagates and cleans temp folder
    created_dirs.clear()
    with patch("app.services.story_photo.fetch_story_photo", return_value=story_path.read_bytes()), \
         patch("app.services.pro_poster.photos.select_photos", side_effect=fake_select), \
         patch("app.services.pro_poster.art_direction.direct", return_value=legacy_dir), \
         patch("app.services.local_layout.roles.resolve_roles", return_value=decision), \
         patch("app.services.local_layout.service.run_layout", side_effect=fake_run), \
         patch("app.services.pro_poster.pipeline.generate_ex", side_effect=VisualEngineDeferred(NOW, "night")):
        with pytest.raises(VisualEngineDeferred):
            compose_pro_poster(db, fp, job, article)
    assert created_dirs and not created_dirs[-1].exists()

    # (g) A promoted story uses the local layout too, without the person who has no photo
    job.design_analysis_json = {}
    promoted_dec = RoleDecision(True, "Oscar Piastri", "Lando Norris", False, "car", "text confirmed by image")
    with patch("app.services.pro_poster.pipeline.build_brief", return_value=brief), \
         patch("app.services.story_photo.fetch_story_photo", return_value=story_path.read_bytes()), \
         patch("app.services.pro_poster.photos.select_photos", side_effect=[PhotoSelection(hero=None), sel_sec]), \
         patch("app.services.pro_poster.art_direction.direct", return_value=legacy_dir), \
         patch("app.services.local_layout.roles.resolve_roles", return_value=promoted_dec), \
         patch("app.services.local_layout.service.run_layout", side_effect=fake_run), \
         patch("app.services.pro_poster.pipeline.generate_ex", side_effect=fake_gen), \
         patch("app.services.pro_poster.qa.check_safety", side_effect=fake_qa):
        compose_pro_poster(db, fp, job, article)
    assert seen_reqs[-1].refs[1] == sec_path and len(seen_reqs[-1].refs) == 3
    assert job.design_analysis_json["pro_poster_promoted"] == {"from": "Lando Norris", "to": "Oscar Piastri"}
    assert job.design_analysis_json["local_layout"]["kind"] == "single_person"
    assert job.design_analysis_json["local_layout"]["main"] == "Oscar Piastri"
    assert job.design_analysis_json["local_layout"]["second"] is None
    assert qa_refs[-1] == Path(sec_path).read_bytes()
    assert qa_kwargs[-1] == {"real_photos": True, "hero_name": "Oscar Piastri"}

    # (h) Unexpected exception falls back cleanly; an extra image-only person gets a synthetic brief
    job.design_analysis_json = {}
    seen_sec_briefs: list[PosterBrief] = []
    extra_sec_path = _write_img(storage / "leclerc.jpg", (200, 30, 30))
    sel_leclerc = PhotoSelection(hero=_check(extra_sec_path, gid=33))

    def fake_select_synth(_db, b, **kw):
        hero = next(s for s in b.subjects if s.role == "hero")
        seen_sec_briefs.append(b)
        return sel_main if hero.name == "Lando Norris" else sel_leclerc

    extra_dec = RoleDecision(True, "Lando Norris", "Charles Leclerc", False, "car", "found Leclerc in image")
    with patch("app.services.pro_poster.pipeline.build_brief", return_value=brief), \
         patch("app.services.story_photo.fetch_story_photo", return_value=story_path.read_bytes()), \
         patch("app.services.pro_poster.photos.select_photos", side_effect=fake_select_synth), \
         patch("app.services.pro_poster.art_direction.direct", return_value=legacy_dir), \
         patch("app.services.local_layout.roles.resolve_roles", return_value=extra_dec), \
         patch("app.services.local_layout.service.run_layout", side_effect=fake_run), \
         patch("app.services.pro_poster.pipeline.generate_ex", side_effect=fake_gen), \
         patch("app.services.pro_poster.qa.check_safety", side_effect=fake_qa):
        compose_pro_poster(db, fp, job, article)
    assert any(next(s for s in b.subjects if s.role == "hero").name == "Charles Leclerc" for b in seen_sec_briefs)
    assert seen_reqs[-1].refs[1:3] == (hero_path, extra_sec_path)

    with patch("app.services.pro_poster.pipeline.build_brief", return_value=brief), \
         patch("app.services.story_photo.fetch_story_photo", return_value=story_path.read_bytes()), \
         patch("app.services.pro_poster.photos.select_photos", return_value=sel_main), \
         patch("app.services.pro_poster.art_direction.direct", return_value=legacy_dir), \
         patch("app.services.local_layout.roles.resolve_roles", side_effect=RuntimeError("boom")), \
         patch("app.services.pro_poster.pipeline.generate_ex", side_effect=fake_gen), \
         patch("app.services.pro_poster.qa.check_safety", side_effect=fake_qa):
        res_err = compose_pro_poster(db, fp, job, article)
    assert res_err.image is not None and seen_reqs[-1] == GenerationRequest(layout="inset", refs=legacy_dir.refs, prompt="LEGACY PROMPT", size=legacy_dir.size)

    # (f) Echo fails both ON and OFF
    for enabled in (True, False):
        _set_enabled(db, enabled)
        with patch("app.services.story_photo.fetch_story_photo", return_value=story_path.read_bytes()), \
             patch("app.services.pro_poster.photos.select_photos", side_effect=fake_select), \
             patch("app.services.pro_poster.art_direction.direct", return_value=legacy_dir), \
             patch("app.services.local_layout.roles.resolve_roles", return_value=decision), \
             patch("app.services.local_layout.service.run_layout", side_effect=fake_run), \
             patch("app.services.pro_poster.pipeline.generate_ex", return_value=GenerationResult(Path(hero_path).read_bytes(), "gptcli", {}, None)):
            echo_res = compose_pro_poster(db, fp, job, article)
        assert echo_res.image is None and echo_res.attempts == 1
        assert echo_res.fallback_reason == "engine: returned an uploaded image"


# ── 2. Instagram Recreate ─────────────────────────────────────────────────────


def test_ig_redesign_paths_matrix_and_guards(db, storage):
    src_path = _write_img(storage / "ig_src.jpg", (80, 80, 80))
    hero_path = _write_img(storage / "ig_hero.jpg", (30, 100, 200))
    sec_path = _write_img(storage / "ig_sec.jpg", (200, 100, 30))
    crop_path = _write_img(storage / "ig_crop.jpg", (40, 40, 40))

    fp = db.get(TargetFanpage, 1)
    post = Post(id=501, ig_source_id=9, ig_media_id="m501", media_type="image",
                image_local_paths=[src_path], original_caption="Max and Charles")
    job = PublishJob(id=601, fanpage_id=1, post_id=501, content_type=ContentType.ig_recreate,
                     status=PublishJobStatus.rendering, design_title="Max speaks", is_deleted=False)
    analysis = PostAnalysis(
        type="quote", text="We pushed hard", speaker="Max Verstappen", main_subject="Max Verstappen",
        secondary_kind="person", secondary="Charles Leclerc", inset_context="Charles Leclerc",
        inset_query="Leclerc", inset_contexts=(), moment_summary="Max and Charles",
        radio_lines=(), weather="none", mood="neutral", people=("Max Verstappen", "Charles Leclerc"),
    )
    plan = PhotoPlan(
        hero=PhotoPick(path=hero_path, source="gallery", gallery_id=1, url=None, label="face", reason="ok"),
        inset=PhotoPick(path=sec_path, source="gallery", gallery_id=2, url=None, label="face", reason="ok"),
        insets=(InsetPlan(pick=PhotoPick(path=sec_path, source="gallery", gallery_id=2, url=None, label="face", reason="ok"),
                          mode="real", context_desc="Charles Leclerc"),),
        extra=(), notes=(), inset_is_distinct=True,
    )
    gen_out = _png_bytes((220, 210, 50))
    seen_reqs: list[GenerationRequest] = []

    def fake_gen(_db, req, **kw):
        seen_reqs.append(req)
        return GenerationResult(gen_out, "9router", {}, None)

    # (a) Switch OFF
    _set_enabled(db, False)
    with patch("app.services.redesign_pipeline.plan_photos", return_value=plan), \
         patch("app.services.redesign_pipeline.choose_layout", return_value=SimpleNamespace(layout="inset")), \
         patch("app.services.redesign_pipeline.qa_enabled", return_value=False), \
         patch("app.services.redesign_pipeline.generate_ex", side_effect=fake_gen), \
         patch("app.services.redesign_pipeline._finish_card", return_value=(str(storage / "out.png"), "http://x/out.png")), \
         patch("app.services.local_layout.roles.resolve_roles") as mock_roles:
        res_off = redesign_pipeline.redesign_card(db, post=post, fanpage=fp, job=job, pre_analysis=analysis)
    assert res_off.ok is True
    mock_roles.assert_not_called()
    legacy_req = seen_reqs[-1]

    # (b) Switch ON + success
    _set_enabled(db, True)
    fake_run, created_dirs = _fake_run_layout_factory()
    decision = RoleDecision(True, "Max Verstappen", "Charles Leclerc", False, "car", "image confirmed")
    with patch("app.services.redesign_pipeline.plan_photos", return_value=plan), \
         patch("app.services.redesign_pipeline.choose_layout", return_value=SimpleNamespace(layout="inset")), \
         patch("app.services.redesign_pipeline.qa_enabled", return_value=False), \
         patch("app.services.local_layout.roles.resolve_roles", return_value=decision), \
         patch("app.services.local_layout.service.run_layout", side_effect=fake_run), \
         patch("app.services.redesign_pipeline.generate_ex", side_effect=fake_gen), \
         patch("app.services.redesign_pipeline._finish_card", return_value=(str(storage / "out.png"), "http://x/out.png")):
        res_on = redesign_pipeline.redesign_card(db, post=post, fanpage=fp, job=job, pre_analysis=analysis)
    assert res_on.ok is True
    assert seen_reqs[-1].refs[1:3] == (hero_path, sec_path)
    assert seen_reqs[-1].size == "1024x1280"
    assert "real photo format real_photo_v1" in res_on.engine_note
    assert job.design_analysis_json["local_layout"]["kind"] == "inset"
    assert created_dirs and not created_dirs[-1].exists()

    # (c) source_post hero never used + different main than plan.hero skipped
    crop_plan = PhotoPlan(
        hero=PhotoPick(path=crop_path, source="source_post", gallery_id=None, url=None, label="face", reason="crop"),
        inset=None, insets=(), extra=(), notes=(), inset_is_distinct=False,
    )
    for test_plan, dec in (
        (crop_plan, decision),
        (plan, RoleDecision(True, "Lewis Hamilton", None, False, "car", "other person")),
        (plan, RoleDecision(False, None, None, True, "car", "not confident, a car post")),
    ):
        with patch("app.services.redesign_pipeline.plan_photos", return_value=test_plan), \
             patch("app.services.redesign_pipeline.choose_layout", return_value=SimpleNamespace(layout="inset")), \
             patch("app.services.redesign_pipeline.qa_enabled", return_value=False), \
             patch("app.services.local_layout.roles.resolve_roles", return_value=dec), \
             patch("app.services.local_layout.service.run_layout") as mock_run, \
             patch("app.services.redesign_pipeline.generate_ex", side_effect=fake_gen), \
             patch("app.services.redesign_pipeline._finish_card", return_value=(str(storage / "out.png"), "http://x/out.png")):
            redesign_pipeline.redesign_card(db, post=post, fanpage=fp, job=job, pre_analysis=analysis)
        mock_run.assert_not_called()
        if test_plan is crop_plan:
            assert seen_reqs[-1].refs == (crop_path,)
        else:
            assert seen_reqs[-1] == legacy_req

    # (c1) Source picture unclear: the story's main person alone, large, in this format (owner 2026-12-19)
    fake_single, _ = _fake_run_layout_factory()
    with patch("app.services.redesign_pipeline.plan_photos", return_value=plan), \
         patch("app.services.redesign_pipeline.choose_layout", return_value=SimpleNamespace(layout="inset")), \
         patch("app.services.redesign_pipeline.qa_enabled", return_value=False), \
         patch("app.services.local_layout.roles.resolve_roles", return_value=RoleDecision(False, None, None, False, "none", "unclear")), \
         patch("app.services.local_layout.service.run_layout", side_effect=fake_single) as mock_single, \
         patch("app.services.redesign_pipeline.generate_ex", side_effect=fake_gen), \
         patch("app.services.redesign_pipeline._finish_card", return_value=(str(storage / "out.png"), "http://x/out.png")):
        redesign_pipeline.redesign_card(db, post=post, fanpage=fp, job=job, pre_analysis=analysis)
    single_req = mock_single.call_args.args[0]
    assert (single_req.kind, single_req.main[0].path, single_req.main[0].subject, single_req.second) == ("single_person", hero_path, "Max Verstappen", ())
    assert seen_reqs[-1] != legacy_req

    # (c2) LayoutRejected, LayoutBusy, and unexpected adapter errors fall back cleanly
    for err in (LayoutRejected("bad"), LayoutBusy("busy"), RuntimeError("boom")):
        resolve_kw = {"side_effect": err} if isinstance(err, RuntimeError) else {"return_value": decision}
        run_kw = {"side_effect": err} if isinstance(err, (LayoutRejected, LayoutBusy)) else {}
        with patch("app.services.redesign_pipeline.plan_photos", return_value=plan), \
             patch("app.services.redesign_pipeline.choose_layout", return_value=SimpleNamespace(layout="inset")), \
             patch("app.services.redesign_pipeline.qa_enabled", return_value=False), \
             patch("app.services.local_layout.roles.resolve_roles", **resolve_kw), \
             patch("app.services.local_layout.service.run_layout", **run_kw), \
             patch("app.services.redesign_pipeline.generate_ex", side_effect=fake_gen), \
             patch("app.services.redesign_pipeline._finish_card", return_value=(str(storage / "out.png"), "http://x/out.png")):
            fb_res = redesign_pipeline.redesign_card(db, post=post, fanpage=fp, job=job, pre_analysis=analysis)
        assert fb_res.ok is True and seen_reqs[-1] == legacy_req

    # (d) team_radio and transfer untouched
    radio_analysis = PostAnalysis(
        type="team_radio", text="Box box", speaker="Max Verstappen", main_subject="Max Verstappen",
        secondary_kind="none", secondary="", inset_context="", inset_query="", inset_contexts=(),
        moment_summary="Radio", radio_lines=(("driver", "Box box"),), weather="none",
    )
    whatif_analysis = PostAnalysis(
        type="quote", text="Joining Ferrari", speaker="Max Verstappen", main_subject="Max Verstappen",
        secondary_kind="person", secondary="Charles Leclerc", inset_context="", inset_query="", inset_contexts=(),
        moment_summary="Transfer", radio_lines=(), weather="none", scenario="transfer", target_team="Ferrari",
    )
    with patch("app.services.redesign_pipeline.plan_photos", return_value=plan), \
         patch("app.services.redesign_pipeline.get_driver", return_value=SimpleNamespace(full_name="Max Verstappen", surname="Verstappen", number=1, team_colour="#000", team_name="Red Bull", team_logo_path=None)), \
         patch("app.services.redesign_pipeline.choose_layout", side_effect=[SimpleNamespace(layout="team_radio"), SimpleNamespace(layout="team_radio"), SimpleNamespace(layout="inset"), SimpleNamespace(layout="inset")]), \
         patch("app.services.redesign_pipeline.qa_enabled", return_value=False), \
         patch("app.services.local_layout.roles.resolve_roles") as mock_roles, \
         patch("app.services.redesign_pipeline.generate_ex", side_effect=fake_gen), \
         patch("app.services.redesign_pipeline._finish_card", return_value=(str(storage / "out.png"), "http://x/out.png")):
        redesign_pipeline.redesign_card(db, post=post, fanpage=fp, job=job, pre_analysis=radio_analysis)
        mock_roles.assert_not_called()
        # Transfer stories use real photos too (owner 2026-12-18): no more skipping to the AI what-if circle.
        redesign_pipeline.redesign_card(db, post=post, fanpage=fp, job=job, pre_analysis=whatif_analysis)
    assert mock_roles.call_count == 1 and mock_roles.call_args.kwargs["mode"] == "ig_recreate"

    # (e) Echo fails both ON and OFF, Deferred cleans up
    for enabled in (True, False):
        _set_enabled(db, enabled)
        with patch("app.services.redesign_pipeline.plan_photos", return_value=plan), \
             patch("app.services.redesign_pipeline.choose_layout", return_value=SimpleNamespace(layout="inset")), \
             patch("app.services.redesign_pipeline.qa_enabled", return_value=False), \
             patch("app.services.local_layout.roles.resolve_roles", return_value=decision), \
             patch("app.services.local_layout.service.run_layout", side_effect=fake_run), \
             patch("app.services.redesign_pipeline.generate_ex", return_value=GenerationResult(Path(hero_path).read_bytes(), "gptcli", {}, None)):
            echo_res = redesign_pipeline.redesign_card(db, post=post, fanpage=fp, job=job, pre_analysis=analysis)
        assert echo_res.ok is False

    _set_enabled(db, True)
    created_dirs.clear()
    with patch("app.services.redesign_pipeline.plan_photos", return_value=plan), \
         patch("app.services.redesign_pipeline.choose_layout", return_value=SimpleNamespace(layout="inset")), \
         patch("app.services.local_layout.roles.resolve_roles", return_value=decision), \
         patch("app.services.local_layout.service.run_layout", side_effect=fake_run), \
         patch("app.services.redesign_pipeline.generate_ex", side_effect=VisualEngineDeferred(NOW, "night")):
        with pytest.raises(VisualEngineDeferred):
            redesign_pipeline.redesign_card(db, post=post, fanpage=fp, job=job, pre_analysis=analysis)
    assert created_dirs and not created_dirs[-1].exists()


@pytest.mark.parametrize("case", ["repost", "template", "chatgpt_no_prompt", "chatgpt_with_prompt"])
def test_ig_source_format_matrix(db, storage, case):
    src_path = _write_img(storage / "ig.jpg", (70, 70, 70))
    fp = TargetFanpage(id=10, name="IG Brand", visual_engine="chatgpt", publish_mode=PublishMode.manual_review,
                       ig_recreate_enabled=(case != "repost"), image_format_key="real_photo_v1")
    post = Post(id=701, ig_source_id=71, ig_media_id="m701", media_type="image", image_local_paths=[src_path])
    tpl = DesignTemplate(id=71, name="IG Tpl", template_json={"objects": []}, canvas_width=1080, canvas_height=1350, category="quote")
    job = PublishJob(id=801, fanpage_id=10, post_id=701, design_template_id=71,
                     content_type=ContentType.ig_recreate, status=PublishJobStatus.pending_design, design_title="Title", is_deleted=False)
    if case == "template":
        link = FanpageSource(fanpage_id=10, ig_source_id=71, ig_recreate_enabled=True, visual_engine_override="template")
    elif case == "chatgpt_with_prompt":
        link = FanpageSource(fanpage_id=10, ig_source_id=71, ig_recreate_enabled=True, visual_engine_override="chatgpt", chatgpt_edit_prompt="Rainy sky")
    elif case == "chatgpt_no_prompt":
        link = FanpageSource(fanpage_id=10, ig_source_id=71, ig_recreate_enabled=True, visual_engine_override="chatgpt", chatgpt_edit_prompt=None)
    else:
        link = FanpageSource(fanpage_id=10, ig_source_id=71, ig_recreate_enabled=False)

    db.add_all([fp, post, tpl, job, link])
    db.commit()
    if case == "repost":
        assert link.ig_recreate_enabled is False
        return

    with patch("app.tasks.ig_recreate.SessionLocal", return_value=db), \
         patch("app.services.redesign_pipeline.redesign_card", return_value=SimpleNamespace(ok=True, image_path="/x.png", image_url="http://x/x.png", engine="chatgpt", engine_note="", problems=[])) as mock_redesign, \
         patch("app.tasks.ig_recreate._render_ig_edit") as mock_edit, \
         patch("app.services.design_images.source_news_main", return_value=(None, None)), \
         patch("app.services.design_images.prepare_design_images", return_value=({"objects": []}, ["data:image/png;base64,AA"])), \
         patch("app.services.design_images.focus_points_for", return_value=[]), \
         patch("app.services.design_images.watermark_datauri", return_value=None), \
         patch("app.tasks.ig_recreate.httpx.post", return_value=SimpleNamespace(content=_png_bytes(), raise_for_status=lambda: None)):
        ig_recreate.render_ig_recreate.run(job.id)

    if case == "chatgpt_no_prompt":
        mock_redesign.assert_called_once()
        mock_edit.assert_not_called()
    elif case == "chatgpt_with_prompt":
        mock_edit.assert_called_once()
        mock_redesign.assert_not_called()
    else:
        mock_redesign.assert_not_called()
        mock_edit.assert_not_called()


# ── 3. Facebook Recreate & Speaker Design ─────────────────────────────────────


def test_speaker_design_facebook_and_swapped_and_fallbacks(db, storage):
    alex_path = _write_img(storage / "alex.jpg", (40, 50, 60))
    marc_path = _write_img(storage / "marc.jpg", (90, 40, 30))
    fb_src = _write_img(storage / "fb_src.jpg", (15, 15, 15))
    moment_path = _write_img(storage / "moment.jpg", (70, 70, 20))
    fp = db.get(TargetFanpage, 1)
    fp.mode2_gallery_niches = ["MotoGP"]
    db.commit()

    idea = FacebookPhotoIdea(id=1, fanpage_id=1, gallery_image_id=101, category="quote", design_title="Quote", image_local_path=fb_src)
    db.add(idea)
    db.commit()
    job = PublishJob(id=901, fanpage_id=1, content_type=ContentType.facebook_recreate, source_gallery_image_id=101,
                     status=PublishJobStatus.rendering, design_title="Alex speaks", design_subtitle="Alex Marquez",
                     design_analysis_json={}, is_deleted=False)
    alex_row = SimpleNamespace(id=11, local_path=alex_path)
    marc_row = SimpleNamespace(id=12, local_path=marc_path)
    moment_row = SimpleNamespace(local_path=moment_path)

    seen_reqs: list[GenerationRequest] = []
    gen_out = _png_bytes((220, 180, 90))

    def fake_gen(_db, req, **kw):
        seen_reqs.append(req)
        return GenerationResult(gen_out, "gptcli", {}, None)

    def pick_sp(_db, name, **kw):
        if "Marc" in name:
            return [marc_row]
        if "Alex" in name:
            return [alex_row]
        return []

    # (a) Switch OFF -> unchanged request
    _set_enabled(db, False)
    with patch("app.services.speaker_design.pick_speaker_photos", side_effect=pick_sp), \
         patch("app.services.speaker_design.verify_speaker_photo", return_value="yes"), \
         patch("app.services.speaker_design.pick_moment_photos", return_value=[moment_row]), \
         patch("app.services.speaker_design.pick_bike_photos", return_value=[]), \
         patch("app.services.speaker_design.speaker_side", return_value="left"), \
         patch("app.services.design_images.extract_two_subjects", return_value=("Alex Marquez", "Marc Marquez")), \
         patch("app.services.speaker_design.qa_enabled", return_value=False), \
         patch("app.services.speaker_design.visual_engine.generate_ex", side_effect=fake_gen), \
         patch("app.services.local_layout.roles.resolve_roles") as mock_roles:
        res_off = design_renderer._maybe_compose_speaker_design(db, fp, job, None, mode="facebook", force=True)
    assert res_off is not None
    mock_roles.assert_not_called()
    legacy_req = seen_reqs[-1]

    # (b) Switch ON + swapped main/second where new main HAS verified photo -> follows decision
    _set_enabled(db, True)
    fake_run, created_dirs = _fake_run_layout_factory()
    swapped_dec = RoleDecision(True, "Marc Marquez", "Alex Marquez", False, "motorcycle", "swapped in image")
    captured_source_imgs: list[bytes | None] = []

    def fake_resolve(*, mode, text, source_image, sport):
        captured_source_imgs.append(source_image)
        return swapped_dec

    with patch("app.services.speaker_design.pick_speaker_photos", side_effect=pick_sp), \
         patch("app.services.speaker_design.verify_speaker_photo", return_value="yes"), \
         patch("app.services.speaker_design.pick_moment_photos", return_value=[moment_row]), \
         patch("app.services.speaker_design.pick_bike_photos", return_value=[]), \
         patch("app.services.speaker_design.speaker_side", return_value="left"), \
         patch("app.services.design_images.extract_two_subjects", return_value=("Alex Marquez", "Marc Marquez")), \
         patch("app.services.speaker_design.qa_enabled", return_value=False), \
         patch("app.services.local_layout.roles.resolve_roles", side_effect=fake_resolve), \
         patch("app.services.local_layout.service.run_layout", side_effect=fake_run), \
         patch("app.services.speaker_design.visual_engine.generate_ex", side_effect=fake_gen):
        res_swap = design_renderer._maybe_compose_speaker_design(db, fp, job, None, mode="facebook", force=True)

    assert res_swap is not None
    assert captured_source_imgs[-1] == Path(fb_src).read_bytes()
    assert seen_reqs[-1].refs[1:3] == (marc_path, alex_path)
    assert "main Marc Marquez, inset Alex Marquez" in res_swap.engine_note
    assert job.design_analysis_json["local_layout"]["main"] == "Marc Marquez"
    assert created_dirs and not created_dirs[-1].exists()

    # (c) Swapped main with NO verified photo -> falls back to legacy request
    with patch("app.services.speaker_design.pick_speaker_photos", side_effect=lambda _db, name, **kw: [alex_row] if "Alex" in name else []), \
         patch("app.services.speaker_design.verify_speaker_photo", return_value="yes"), \
         patch("app.services.speaker_design.pick_moment_photos", return_value=[moment_row]), \
         patch("app.services.speaker_design.pick_bike_photos", return_value=[]), \
         patch("app.services.speaker_design.speaker_side", return_value="left"), \
         patch("app.services.design_images.extract_two_subjects", return_value=("Alex Marquez", "Marc Marquez")), \
         patch("app.services.speaker_design.qa_enabled", return_value=False), \
         patch("app.services.local_layout.roles.resolve_roles", return_value=swapped_dec), \
         patch("app.services.local_layout.service.run_layout") as mock_run, \
         patch("app.services.speaker_design.visual_engine.generate_ex", side_effect=fake_gen):
        design_renderer._maybe_compose_speaker_design(db, fp, job, None, mode="facebook", force=True)
    mock_run.assert_not_called()
    assert seen_reqs[-1] == legacy_req

    # (c2) Not confident, LayoutRejected, LayoutBusy, and unexpected exception fall back to legacy request
    for case_kind in ("not_confident", "rejected", "busy", "error"):
        r_kw = {"side_effect": RuntimeError("boom")} if case_kind == "error" else {
            "return_value": RoleDecision(False, None, None, False, "none", "unsure") if case_kind == "not_confident" else swapped_dec
        }
        run_kw = {"side_effect": LayoutRejected("two_faces") if case_kind == "rejected" else LayoutBusy("busy")} if case_kind in ("rejected", "busy") else {"side_effect": fake_run}
        with patch("app.services.speaker_design.pick_speaker_photos", side_effect=pick_sp), \
             patch("app.services.speaker_design.verify_speaker_photo", return_value="yes"), \
             patch("app.services.speaker_design.pick_moment_photos", return_value=[moment_row]), \
             patch("app.services.speaker_design.pick_bike_photos", return_value=[]), \
             patch("app.services.speaker_design.speaker_side", return_value="left"), \
             patch("app.services.design_images.extract_two_subjects", return_value=("Alex Marquez", "Marc Marquez")), \
             patch("app.services.speaker_design.qa_enabled", return_value=False), \
             patch("app.services.local_layout.roles.resolve_roles", **r_kw), \
             patch("app.services.local_layout.service.run_layout", **run_kw), \
             patch("app.services.speaker_design.visual_engine.generate_ex", side_effect=fake_gen):
            design_renderer._maybe_compose_speaker_design(db, fp, job, None, mode="facebook", force=True)
        if case_kind == "not_confident":  # verified speaker: the same person alone in this format (owner 2026-12-19)
            assert seen_reqs[-1] != legacy_req
            assert seen_reqs[-1].refs[1] == alex_path and marc_path not in seen_reqs[-1].refs
            continue
        assert seen_reqs[-1] == legacy_req

    # (c3) News without Pro poster passes story_photo_path as source_image
    story_news_bytes = _png_bytes((55, 66, 77))
    news_job = PublishJob(id=902, fanpage_id=1, content_type=ContentType.news_content, status=PublishJobStatus.rendering,
                          design_title="Alex speaks", design_subtitle="Alex Marquez", design_analysis_json={}, is_deleted=False)
    news_art = SimpleNamespace(scraped_title="Alex speaks", scraped_content="Alex quotes after sprint", ai_summary="Alex summary")
    captured_news_src: list[tuple[str, bytes | None]] = []

    def fake_resolve_news(*, mode, text, source_image, sport):
        captured_news_src.append((mode, source_image))
        return swapped_dec

    with patch("app.services.speaker_design.pick_speaker_photos", side_effect=pick_sp), \
         patch("app.services.speaker_design.verify_speaker_photo", return_value="yes"), \
         patch("app.services.speaker_design.pick_moment_photos", return_value=[moment_row]), \
         patch("app.services.speaker_design.pick_bike_photos", return_value=[]), \
         patch("app.services.speaker_design.speaker_side", return_value="left"), \
         patch("app.services.design_images.extract_two_subjects", return_value=("Alex Marquez", "Marc Marquez")), \
         patch("app.services.speaker_design.qa_enabled", return_value=False), \
         patch("app.services.story_photo.fetch_story_photo", return_value=story_news_bytes), \
         patch("app.services.story_photo.describe_story_photo", return_value="Story photo"), \
         patch("app.services.local_layout.roles.resolve_roles", side_effect=fake_resolve_news), \
         patch("app.services.local_layout.service.run_layout", side_effect=fake_run), \
         patch("app.services.speaker_design.visual_engine.generate_ex", side_effect=fake_gen):
        res_news = design_renderer._maybe_compose_speaker_design(db, fp, news_job, news_art, mode="news", force=True)
    assert res_news is not None and captured_news_src[-1] == ("news", story_news_bytes)

    # (d) Echo fails both ON and OFF, Deferred propagates and cleans up
    for enabled in (True, False):
        _set_enabled(db, enabled)
        with patch("app.services.speaker_design.pick_speaker_photos", side_effect=pick_sp), \
             patch("app.services.speaker_design.verify_speaker_photo", return_value="yes"), \
             patch("app.services.speaker_design.pick_moment_photos", return_value=[moment_row]), \
             patch("app.services.speaker_design.pick_bike_photos", return_value=[]), \
             patch("app.services.speaker_design.speaker_side", return_value="left"), \
             patch("app.services.design_images.extract_two_subjects", return_value=("Alex Marquez", "Marc Marquez")), \
             patch("app.services.speaker_design.qa_enabled", return_value=False), \
             patch("app.services.local_layout.roles.resolve_roles", return_value=swapped_dec), \
             patch("app.services.local_layout.service.run_layout", side_effect=fake_run), \
             patch("app.services.speaker_design.visual_engine.generate_ex", return_value=GenerationResult(Path(marc_path if enabled else alex_path).read_bytes(), "gptcli", {}, None)):
            echo_res = design_renderer._maybe_compose_speaker_design(db, fp, job, None, mode="facebook", force=True)
        assert echo_res is None

    _set_enabled(db, True)
    created_dirs.clear()
    with patch("app.services.speaker_design.pick_speaker_photos", side_effect=pick_sp), \
         patch("app.services.speaker_design.verify_speaker_photo", return_value="yes"), \
         patch("app.services.design_images.extract_two_subjects", return_value=("Alex Marquez", "Marc Marquez")), \
         patch("app.services.local_layout.roles.resolve_roles", return_value=swapped_dec), \
         patch("app.services.local_layout.service.run_layout", side_effect=fake_run), \
         patch("app.services.speaker_design.visual_engine.generate_ex", side_effect=VisualEngineDeferred(NOW, "night")):
        with pytest.raises(VisualEngineDeferred):
            design_renderer._maybe_compose_speaker_design(db, fp, job, None, mode="facebook", force=True)
    assert created_dirs and not created_dirs[-1].exists()


@pytest.mark.parametrize("case", ["repost", "template", "chatgpt_no_prompt", "chatgpt_with_prompt"])
def test_facebook_source_format_matrix(db, storage, case):
    fb_src = _write_img(storage / "fb.jpg", (50, 50, 50))
    fp = TargetFanpage(id=20, name="FB Brand", mode2_gallery_niches=["F1"],
                       facebook_photo_publish_mode=PublishMode.manual_review, image_format_key="real_photo_v1")
    tpl = DesignTemplate(id=81, name="FB Tpl", template_json={"objects": []}, canvas_width=1080, canvas_height=1350, category="quote")
    gi = GalleryImage(id=81, keyword="facebook_photo:20:555", source_image_url="u", local_path="/no.jpg",
                      public_url="/no.jpg", width=10, height=10, source_engine="facebook_photo", is_deleted=True)
    src = FacebookPhotoSource(id=81, fanpage_id=20, page_url="https://fb.com/x",
                              format="repost" if case == "repost" else ("template" if case == "template" else "chatgpt"),
                              chatgpt_edit_prompt="Make rainy" if case == "chatgpt_with_prompt" else None)
    idea = FacebookPhotoIdea(id=81, fanpage_id=20, gallery_image_id=81, source_id=81,
                             category="quote", design_title="Quote", design_subtitle="Max Verstappen", image_local_path=fb_src)
    job = PublishJob(id=810, fanpage_id=20, content_type=ContentType.facebook_recreate, source_gallery_image_id=81,
                     design_template_id=81, status=PublishJobStatus.pending_design, design_title="Quote", design_subtitle="Max Verstappen", is_deleted=False)
    db.add_all([fp, tpl, gi, src, idea, job])
    db.commit()

    with patch("app.tasks.design_renderer.SessionLocal", return_value=db), \
         patch("app.tasks.design_renderer._release_queued_lock"), \
         patch("app.tasks.design_renderer._maybe_compose_speaker_design", return_value=None) as mock_speaker, \
         patch("app.tasks.design_renderer._render_facebook_direct") as mock_direct, \
         patch("app.tasks.design_renderer._pick_fitting_facebook_photo", return_value=("data:image/png;base64,AA", None, "search")), \
         patch("app.services.design_images.resolve_template", return_value=tpl), \
         patch("app.services.design_images.prepare_design_images", return_value=({"objects": []}, ["data:image/png;base64,AA"])), \
         patch("app.tasks.design_renderer.httpx.post", return_value=SimpleNamespace(content=_png_bytes(), raise_for_status=lambda: None)):
        design_renderer.render_facebook_photo.run(job.id)

    if case == "chatgpt_no_prompt":
        mock_speaker.assert_called_once()
        assert mock_speaker.call_args.kwargs == {"mode": "facebook", "force": True}
        mock_direct.assert_not_called()
    elif case in ("repost", "chatgpt_with_prompt"):
        mock_direct.assert_called_once()
        mock_speaker.assert_not_called()
    else:
        mock_speaker.assert_not_called()
        mock_direct.assert_not_called()


# ── 4. Reuse keys + Lane of a brand ───────────────────────────────────────────


def test_reuse_keys_isolate_format_and_lane_reuses_brand(db, storage):
    lane = lanes.ensure_lane(db, 1)
    assert lane.image_format_key == "real_photo_v1"
    db.add_all([
        SocialDestination(id=10, content_project_id=1, name="Profile", kind="facebook_profile"),
        SocialDestination(id=11, content_project_id=2, name="Brand Plain Page", kind="facebook_page", parent_profile_id=10),
    ])
    db.commit()

    brand_fp = db.get(TargetFanpage, 1)
    plain_fp = db.get(TargetFanpage, 2)

    # (a) Reuse keys differ when format active, and stay legacy when switch off
    post = SimpleNamespace(id=55)
    analysis = PostAnalysis(type="quote", text="q", speaker="Max", main_subject="Max",
                            secondary_kind="none", secondary="", inset_context="", inset_query="",
                            inset_contexts=(), moment_summary="", radio_lines=(), weather="none")
    _set_enabled(db, False)
    j1 = PublishJob(id=1001, fanpage_id=1, content_type=ContentType.ig_recreate, post_id=55, source_article_id=77, status=PublishJobStatus.rendering, is_deleted=False)
    j2 = PublishJob(id=1002, fanpage_id=2, content_type=ContentType.ig_recreate, post_id=55, source_article_id=77, status=PublishJobStatus.rendering, is_deleted=False)
    assert redesign_pipeline._reuse_key(db, post=post, fanpage=brand_fp, job=j1, analysis=analysis, sport="Formula 1")["format_key"] == "ig_redesign"
    assert speaker_design.speaker_reuse_key(db, j1, None, mode="news", speaker="Max", subjects=[], sport="Formula 1", fanpage=brand_fp)["format_key"] == "speaker"

    _set_enabled(db, True)
    k_brand_ig = redesign_pipeline._reuse_key(db, post=post, fanpage=brand_fp, job=j1, analysis=analysis, sport="Formula 1")
    k_plain_ig = redesign_pipeline._reuse_key(db, post=post, fanpage=plain_fp, job=j2, analysis=analysis, sport="Formula 1")
    assert k_brand_ig["format_key"] == "ig_redesign:real_photo_v1"
    assert k_plain_ig["format_key"] == "ig_redesign"

    k_brand_sp = speaker_design.speaker_reuse_key(db, j1, None, mode="news", speaker="Max", subjects=[], sport="Formula 1", fanpage=brand_fp)
    k_plain_sp = speaker_design.speaker_reuse_key(db, j2, None, mode="news", speaker="Max", subjects=[], sport="Formula 1", fanpage=plain_fp)
    assert k_brand_sp["format_key"] == "speaker:real_photo_v1"
    assert k_plain_sp["format_key"] == "speaker"

    # Also verify Brand <-> Plain isolation on IG redesign & Speaker reuse lookups, plus Brand -> Lane reuse
    ig_img = _write_img(storage / "ig_reused.png", (10, 20, 200))
    ig_brand = PublishJob(id=1200, fanpage_id=1, content_type=ContentType.ig_recreate, post_id=55,
                          status=PublishJobStatus.pending_publish, design_image_path=ig_img, design_engine="chatgpt", is_deleted=False)
    ig_meta = {"format": "real_photo_v1", "kind": "single_person", "main": "Max", "second": None, "reason": "ok"}
    ai_image_reuse.remember(ig_brand, ig_img, source_key="ig:55", format_key=k_brand_ig["format_key"],
                            prompt_text=k_brand_ig["prompt_text"], engine="chatgpt", qa_checked=True,
                            layout="solo", local_layout=ig_meta)
    ig_lane_job = PublishJob(id=1201, fanpage_id=lane.id, content_type=ContentType.ig_recreate, post_id=55, status=PublishJobStatus.rendering, is_deleted=False)
    ig_plain_job = PublishJob(id=1202, fanpage_id=2, content_type=ContentType.ig_recreate, post_id=55, status=PublishJobStatus.rendering, is_deleted=False)
    db.add_all([ig_brand, ig_lane_job, ig_plain_job])
    db.commit()
    assert ai_image_reuse.find_reusable(db, ig_lane_job, qa_required=True, **redesign_pipeline._reuse_key(db, post=post, fanpage=lane, job=ig_lane_job, analysis=analysis, sport="Formula 1")) is not None
    assert ai_image_reuse.find_reusable(db, ig_plain_job, qa_required=False, **k_plain_ig) is None

    sp_img = _write_img(storage / "sp_reused.png", (200, 20, 20))
    sp_brand = PublishJob(id=1300, fanpage_id=1, content_type=ContentType.news_content, source_article_id=88,
                          status=PublishJobStatus.pending_publish, design_image_path=sp_img, design_engine="chatgpt", is_deleted=False)
    k_sp_b = speaker_design.speaker_reuse_key(db, sp_brand, None, mode="news", speaker="Max", subjects=[], sport="Formula 1", fanpage=brand_fp)
    ai_image_reuse.remember(sp_brand, sp_img, engine="chatgpt", qa_checked=True, local_layout=ig_meta, **k_sp_b)
    sp_lane_job = PublishJob(id=1301, fanpage_id=lane.id, content_type=ContentType.news_content, source_article_id=88, status=PublishJobStatus.rendering, is_deleted=False)
    sp_plain_job = PublishJob(id=1302, fanpage_id=2, content_type=ContentType.news_content, source_article_id=88, status=PublishJobStatus.rendering, is_deleted=False)
    db.add_all([sp_brand, sp_lane_job, sp_plain_job])
    db.commit()
    k_sp_l = speaker_design.speaker_reuse_key(db, sp_lane_job, None, mode="news", speaker="Max", subjects=[], sport="Formula 1", fanpage=lane)
    k_sp_p = speaker_design.speaker_reuse_key(db, sp_plain_job, None, mode="news", speaker="Max", subjects=[], sport="Formula 1", fanpage=plain_fp)
    reused_sp = speaker_design.reuse_sibling_speaker_design(db, lane, sp_lane_job, k_sp_l, mode="news")
    assert reused_sp is not None and "real photo format real_photo_v1" in reused_sp.engine_note
    assert sp_lane_job.design_analysis_json["local_layout"] == ig_meta
    assert speaker_design.reuse_sibling_speaker_design(db, plain_fp, sp_plain_job, k_sp_p, mode="news") is None

    # (b) Brand with format saves image -> lane reuses it, plain brand never reuses it
    img_path = _write_img(storage / "brand_poster.png", (10, 200, 10))
    brand_job = PublishJob(
        id=1100, fanpage_id=1, content_type=ContentType.news_content, source_article_id=77,
        status=PublishJobStatus.pending_publish, design_image_path=img_path, design_engine="chatgpt", is_deleted=False,
        design_analysis_json={
            "pro_poster_brief": {"job_id": 1100, "subjects": [{"name": "Max Verstappen", "role": "hero", "team": None}],
                                 "event": {"series": "Formula 1"}, "story_type": "result", "mood": "happy", "badge_label": "F1 NEWS"},
            "local_layout": {"format": "real_photo_v1", "kind": "single_person", "main": "Max Verstappen", "second": None, "reason": "ok"},
        },
    )
    ai_image_reuse.remember(
        brand_job, img_path, source_key="news:77", format_key=f"{_REUSE_FORMAT}:real_photo_v1",
        prompt_text="", engine="chatgpt", qa_checked=True, layout="hero_solo",
        local_layout=brand_job.design_analysis_json["local_layout"],
    )
    lane_job = PublishJob(id=1101, fanpage_id=lane.id, content_type=ContentType.news_content, source_article_id=77, status=PublishJobStatus.rendering, is_deleted=False)
    plain_job = PublishJob(id=1102, fanpage_id=2, content_type=ContentType.news_content, source_article_id=77, status=PublishJobStatus.rendering, is_deleted=False)
    db.add_all([brand_job, lane_job, plain_job])
    db.commit()

    with patch("app.services.pro_poster.pipeline.generate_ex", side_effect=AssertionError("should reuse")), \
         patch("app.services.pro_poster.pipeline.qa_enabled", return_value=True):
        lane_res = compose_pro_poster(db, lane, lane_job, SimpleNamespace(id=77))
    assert lane_res.image == Path(img_path).read_bytes()
    assert lane_res.attempts == 0
    assert lane_job.design_analysis_json["local_layout"]["format"] == "real_photo_v1"

    from app.services.pro_poster.pipeline import _reuse_sibling_poster
    with patch("app.services.pro_poster.pipeline.qa_enabled", return_value=False):
        assert _reuse_sibling_poster(db, plain_fp, plain_job, SimpleNamespace(id=77)) is None


# ── 5. TASK-D2 fixes (vehicle check, others order, non-face IG, reuse, lanes, tx, budgets) ──


def test_pro_poster_vehicle_check_context_and_bikes_and_lazy(db, storage):
    hero_path = _write_img(storage / "hero_lh.jpg", (50, 80, 120))
    sec_path = _write_img(storage / "sec_cl.jpg", (120, 80, 50))
    story_path = _write_img(storage / "story_lh.jpg", (90, 90, 90))
    haas_path = _write_img(storage / "haas87.jpg", (10, 10, 10))
    ferrari_path = _write_img(storage / "ferrari44.jpg", (220, 10, 10))

    fp = db.get(TargetFanpage, 1)
    article = ScrapedArticle(id=151, news_source_id=1, scraped_title="Hamilton speaks", scraped_content="Story", article_url="http://x/151")
    job = PublishJob(id=251, fanpage_id=1, content_type=ContentType.news_content, source_article_id=151,
                     status=PublishJobStatus.rendering, design_title="Hamilton speaks", design_analysis_json={}, is_deleted=False)
    db.add_all([
        article, job,
        F1Driver(id=44, season=2026, surname="Hamilton", full_name="Lewis Hamilton", number=44, team_name="Ferrari", team_colour="#DC0000", verified=True),
        GalleryImage(id=87, keyword="lewis hamilton", source_image_url="u87", local_path=haas_path, public_url="p87",
                     width=800, height=600, source_engine="getty", label="action", attributes={"caption": "Lewis Hamilton Ferrari"}),
    ])
    db.commit()

    brief = PosterBrief(
        job_id=251, subjects=(Subject(name="Lewis Hamilton", role="hero", team="Ferrari"),),
        event=EventContext(series="Formula 1", vehicle="Formula 1 car", circuit="Monza"),
        story_type="quote", mood="neutral", badge_label="F1 NEWS",
    )
    sel = PhotoSelection(
        hero=_check(hero_path, gid=11),
        context=(_check(ferrari_path, gid=None, role="context", person="no", caption="lewis hamilton ferrari", shows="Hamilton car"),),
    )
    legacy_dir = ArtDirection(layout="hero_solo", prompt="LEGACY", refs=(hero_path,))
    fake_run, _ = _fake_run_layout_factory()
    seen_reqs: list[GenerationRequest] = []

    def fake_gen(_db, req, **kw):
        seen_reqs.append(req)
        return GenerationResult(_png_bytes((200, 200, 10)), "gptcli", {}, None)

    # (a) Inset possible and succeeds -> verify_vehicle_photo NOT called
    inset_dec = RoleDecision(True, "Lewis Hamilton", "Charles Leclerc", False, "car", "two people")
    with patch("app.services.pro_poster.pipeline.build_brief", return_value=brief), \
         patch("app.services.story_photo.fetch_story_photo", return_value=Path(story_path).read_bytes()), \
         patch("app.services.pro_poster.photos.select_photos", side_effect=[sel, PhotoSelection(hero=_check(sec_path, gid=22))]), \
         patch("app.services.pro_poster.art_direction.direct", return_value=legacy_dir), \
         patch("app.services.local_layout.roles.resolve_roles", return_value=inset_dec), \
         patch("app.services.local_layout.vehicle_check.verify_vehicle_photo", side_effect=AssertionError("wasted vehicle vision")), \
         patch("app.services.local_layout.service.run_layout", side_effect=fake_run), \
         patch("app.services.pro_poster.pipeline.generate_ex", side_effect=fake_gen), \
         patch("app.services.pro_poster.qa.check_safety", return_value=QAResult(passed=True)):
        res_inset = compose_pro_poster(db, fp, job, article)
    assert res_inset.image is not None and job.design_analysis_json["local_layout"]["kind"] == "inset"

    # (b) No second person -> context + pick_bike_photos BOTH verified; haas rejected, ferrari accepted; facts passed
    checked_calls: list[tuple[bytes, str, str, str]] = []

    def fake_verify(img, owner, vk, sport, caption, facts):
        checked_calls.append((img, owner, caption, facts))
        return img == Path(ferrari_path).read_bytes()

    solo_dec = RoleDecision(True, "Lewis Hamilton", None, False, "car", "solo")
    with patch("app.services.pro_poster.pipeline.build_brief", return_value=brief), \
         patch("app.services.story_photo.fetch_story_photo", return_value=Path(story_path).read_bytes()), \
         patch("app.services.pro_poster.photos.select_photos", return_value=sel), \
         patch("app.services.pro_poster.art_direction.direct", return_value=legacy_dir), \
         patch("app.services.local_layout.roles.resolve_roles", return_value=solo_dec), \
         patch("app.services.speaker_design.pick_bike_photos", return_value=[db.get(GalleryImage, 87)]), \
         patch("app.services.local_layout.vehicle_check.verify_vehicle_photo", side_effect=fake_verify), \
         patch("app.services.local_layout.service.run_layout", side_effect=fake_run), \
         patch("app.services.pro_poster.pipeline.generate_ex", side_effect=fake_gen), \
         patch("app.services.pro_poster.qa.check_safety", return_value=QAResult(passed=True)):
        compose_pro_poster(db, fp, job, article)
    # F1 never places the driver beside the car (owner 2026-12-17): no car photo is checked or used
    assert checked_calls == []
    assert ferrari_path not in seen_reqs[-1].refs
    assert job.design_analysis_json["local_layout"]["kind"] == "single_person"

    # (c) All vehicle candidates rejected -> falls back to single_person
    with patch("app.services.pro_poster.pipeline.build_brief", return_value=brief), \
         patch("app.services.story_photo.fetch_story_photo", return_value=Path(story_path).read_bytes()), \
         patch("app.services.pro_poster.photos.select_photos", return_value=sel), \
         patch("app.services.pro_poster.art_direction.direct", return_value=legacy_dir), \
         patch("app.services.local_layout.roles.resolve_roles", return_value=solo_dec), \
         patch("app.services.speaker_design.pick_bike_photos", return_value=[db.get(GalleryImage, 87)]), \
         patch("app.services.local_layout.vehicle_check.verify_vehicle_photo", return_value=False), \
         patch("app.services.local_layout.service.run_layout", side_effect=fake_run), \
         patch("app.services.pro_poster.pipeline.generate_ex", side_effect=fake_gen), \
         patch("app.services.pro_poster.qa.check_safety", return_value=QAResult(passed=True)):
        compose_pro_poster(db, fp, job, article)
    assert job.design_analysis_json["local_layout"]["kind"] == "single_person"


def test_ig_and_speaker_vehicle_check_and_fallbacks(db, storage):
    src_path = _write_img(storage / "ig_s.jpg", (40, 40, 40))
    hero_path = _write_img(storage / "ig_h.jpg", (50, 90, 140))
    wrong_car = _write_img(storage / "haas_wrong.jpg", (30, 30, 30))
    fb_src = _write_img(storage / "fb_s.jpg", (20, 20, 20))
    marc_path = _write_img(storage / "marc_s.jpg", (80, 40, 20))
    fp = db.get(TargetFanpage, 1)

    post = Post(id=551, ig_source_id=9, ig_media_id="m551", media_type="image", image_local_paths=[src_path], original_caption="Haas car")
    job_ig = PublishJob(id=651, fanpage_id=1, post_id=551, content_type=ContentType.ig_recreate, status=PublishJobStatus.rendering, design_title="Car", is_deleted=False)
    analysis = PostAnalysis(
        type="news", text="Car news", speaker="", main_subject="Lewis Hamilton",
        secondary_kind="none", secondary="", inset_context="", inset_query="",
        inset_contexts=(), moment_summary="Car news", radio_lines=(), weather="none", mood="neutral", people=("Lewis Hamilton",),
    )
    action_plan = PhotoPlan(
        hero=PhotoPick(path=wrong_car, source="gallery", gallery_id=5, url=None, label="action", reason="car"),
        inset=None, insets=(), extra=(), notes=(), inset_is_distinct=False,
    )
    seen_reqs: list[GenerationRequest] = []

    def fake_gen(_db, req, **kw):
        seen_reqs.append(req)
        return GenerationResult(_png_bytes((210, 210, 30)), "9router", {}, None)

    # IG vehicle_only with rejected vehicle -> falls back to legacy request
    veh_only_dec = RoleDecision(True, "Lewis Hamilton", None, True, "car", "vehicle only")
    with patch("app.services.redesign_pipeline.plan_photos", return_value=action_plan), \
         patch("app.services.redesign_pipeline.choose_layout", return_value=SimpleNamespace(layout="action")), \
         patch("app.services.redesign_pipeline.qa_enabled", return_value=False), \
         patch("app.services.local_layout.roles.resolve_roles", return_value=veh_only_dec), \
         patch("app.services.speaker_design.pick_bike_photos", return_value=[]), \
         patch("app.services.local_layout.vehicle_check.verify_vehicle_photo", return_value=False) as mock_vc, \
         patch("app.services.local_layout.service.run_layout") as mock_run, \
         patch("app.services.redesign_pipeline.generate_ex", side_effect=fake_gen), \
         patch("app.services.redesign_pipeline._finish_card", return_value=(str(storage / "out.png"), "http://x/o.png")):
        redesign_pipeline.redesign_card(db, post=post, fanpage=fp, job=job_ig, pre_analysis=analysis)
    mock_vc.assert_called_once()
    mock_run.assert_not_called()
    assert seen_reqs[-1].refs == (wrong_car,)

    # IG non-vehicle_only with face hero + rejected vehicle -> falls back to single_person
    fake_run, _ = _fake_run_layout_factory()
    face_plan = PhotoPlan(
        hero=PhotoPick(path=hero_path, source="gallery", gallery_id=6, url=None, label="face", reason="face"),
        inset=None, insets=(), extra=(), notes=(), inset_is_distinct=False,
    )
    solo_dec = RoleDecision(True, "Lewis Hamilton", None, False, "car", "confirmed")
    with patch("app.services.redesign_pipeline.plan_photos", return_value=face_plan), \
         patch("app.services.redesign_pipeline.choose_layout", return_value=SimpleNamespace(layout="solo")), \
         patch("app.services.redesign_pipeline.qa_enabled", return_value=False), \
         patch("app.services.local_layout.roles.resolve_roles", return_value=solo_dec), \
         patch("app.services.speaker_design.pick_bike_photos", return_value=[SimpleNamespace(id=99, local_path=wrong_car, attributes={})]), \
         patch("app.services.local_layout.vehicle_check.verify_vehicle_photo", return_value=False) as mock_vc2, \
         patch("app.services.local_layout.service.run_layout", side_effect=fake_run), \
         patch("app.services.redesign_pipeline.generate_ex", side_effect=fake_gen), \
         patch("app.services.redesign_pipeline._finish_card", return_value=(str(storage / "out2.png"), "http://x/o2.png")):
        res_ig_sp = redesign_pipeline.redesign_card(db, post=post, fanpage=fp, job=job_ig, pre_analysis=analysis)
    mock_vc2.assert_not_called()  # F1: person + car is never tried
    assert res_ig_sp.ok and job_ig.design_analysis_json["local_layout"]["kind"] == "single_person"

    # Speaker design with rejected bike -> falls back to single_person
    fp.mode2_gallery_niches = ["MotoGP"]
    db.add(FacebookPhotoIdea(id=51, fanpage_id=1, gallery_image_id=151, category="quote", design_title="Q", image_local_path=fb_src))
    job_fb = PublishJob(id=951, fanpage_id=1, content_type=ContentType.facebook_recreate, source_gallery_image_id=151,
                        status=PublishJobStatus.rendering, design_title="Marc", design_subtitle="Marc Marquez", design_analysis_json={}, is_deleted=False)
    db.add(job_fb)
    db.commit()
    marc_row = SimpleNamespace(id=21, local_path=marc_path)
    bike_row = SimpleNamespace(id=22, local_path=wrong_car, attributes={})
    with patch("app.services.speaker_design.pick_speaker_photos", return_value=[marc_row]), \
         patch("app.services.speaker_design.verify_speaker_photo", return_value="yes"), \
         patch("app.services.speaker_design.pick_bike_photos", return_value=[bike_row]), \
         patch("app.services.design_images.extract_two_subjects", return_value=("Marc Marquez", None)), \
         patch("app.services.design_images.extract_secondary_subject", return_value=None), \
         patch("app.services.speaker_design.qa_enabled", return_value=False), \
         patch("app.services.local_layout.roles.resolve_roles", return_value=RoleDecision(True, "Marc Marquez", None, False, "motorcycle", "ok")), \
         patch("app.services.local_layout.vehicle_check.verify_vehicle_photo", return_value=False) as mock_vc3, \
         patch("app.services.local_layout.service.run_layout", side_effect=fake_run), \
         patch("app.services.speaker_design.visual_engine.generate_ex", side_effect=fake_gen):
        res_sp = design_renderer._maybe_compose_speaker_design(db, fp, job_fb, None, mode="facebook", force=True)
    mock_vc3.assert_called_once()
    assert res_sp is not None and job_fb.design_analysis_json["local_layout"]["kind"] == "single_person"


def test_text_mentions_person_checks_others_before_full_name():
    assert adapters._text_mentions_person("Lando Norris and Oscar Piastri", "Lando Norris", ("Oscar Piastri",)) is False
    assert adapters._text_mentions_person("Lando Norris overtakes Piastri", "Lando Norris", ("Oscar Piastri",)) is False
    assert adapters._text_mentions_person("Lando Norris in McLaren", "Lando Norris", ("Oscar Piastri",)) is True
    assert adapters._text_mentions_person("Marc Marquez on Ducati", "Marc Marquez", ("Alex Marquez",)) is True


def test_ig_nonface_gallery_requires_confident_subject_match(db, storage):
    hero_path = _write_img(storage / "action_hero.jpg", (10, 80, 120))
    sec_path = _write_img(storage / "action_sec.jpg", (120, 80, 10))
    dec = RoleDecision(True, "Max Verstappen", "Charles Leclerc", False, "car", "ok")
    analysis = PostAnalysis(
        type="news", text="Max", speaker="Max Verstappen", main_subject="Max Verstappen",
        secondary_kind="person", secondary="Charles Leclerc", inset_context="Leclerc",
        inset_query="Leclerc", inset_contexts=(), moment_summary="Max", radio_lines=(), weather="none",
    )
    plan = PhotoPlan(
        hero=PhotoPick(path=hero_path, source="gallery", gallery_id=1, url=None, label="action", reason="act"),
        inset=None,
        insets=(InsetPlan(pick=PhotoPick(path=sec_path, source="gallery", gallery_id=2, url=None, label="action", reason="act"), mode="real", context_desc="Charles Leclerc"),),
        extra=(), notes=(), inset_is_distinct=True,
    )

    with patch("app.services.design_images.vision_verify_subject", return_value={"match": True, "confidence": 0.9}):
        assert len(adapters._ig_main_photos(plan, dec, "Max Verstappen", db=db, sport="Formula 1")) == 1
        assert len(adapters._ig_second_photos(plan, analysis, dec, set(), db=db, sport="Formula 1")) == 1

    for bad_res in ({"match": True, "confidence": 0.65}, {"match": False, "confidence": 0.95}):
        with patch("app.services.design_images.vision_verify_subject", return_value=bad_res):
            assert adapters._ig_main_photos(plan, dec, "Max Verstappen", db=db, sport="Formula 1") == []
            assert adapters._ig_second_photos(plan, analysis, dec, set(), db=db, sport="Formula 1") == []

    with patch("app.services.design_images.vision_verify_subject", side_effect=RuntimeError("vision down")):
        assert adapters._ig_main_photos(plan, dec, "Max Verstappen", db=db, sport="Formula 1") == []
        assert adapters._ig_second_photos(plan, analysis, dec, set(), db=db, sport="Formula 1") == []


def test_pro_poster_reuse_key_uses_configured_format_and_ig_empty_niche_lane(db, storage):
    from app.services.pro_poster.pipeline import _poster_reuse_format, _remember_poster

    # Item 4: brand with empty mode2_gallery_niches produces identical format key before brief & on remember
    brand_no_niches = TargetFanpage(
        id=31, name="No Niches F1", mode2_gallery_niches=[], radar_niches=["F1"],
        image_format_key="real_photo_v1", accent_color="#FF0000", mode2_publish_mode=PublishMode.manual_review,
    )
    plain_fp = db.get(TargetFanpage, 2)
    db.add(brand_no_niches)
    db.commit()
    set_brand_share(db, 31, True, {})
    lane_31 = lanes.ensure_lane(db, 31)
    lane_31.radar_niches = []
    lane_31.mode2_gallery_niches = []
    db.commit()

    assert _poster_reuse_format(db, brand_no_niches) == "pro_poster:real_photo_v1"
    assert _poster_reuse_format(db, lane_31) == "pro_poster:real_photo_v1"
    assert _poster_reuse_format(db, plain_fp) == "pro_poster"
    _set_enabled(db, False)
    assert _poster_reuse_format(db, brand_no_niches) == "pro_poster"

    # Item 5: IG lane with empty radar_niches & mode2_gallery_niches inherits sport from parent brand and runs local_layout
    _set_enabled(db, True)
    assert adapters.ig_sport_for_fanpage(db, lane_31, "") == "Formula 1"
    src_path = _write_img(storage / "lane_src.jpg", (50, 50, 50))
    hero_path = _write_img(storage / "lane_hero.jpg", (30, 80, 180))
    post = Post(id=599, ig_source_id=71, ig_media_id="m599", media_type="image", image_local_paths=[src_path], original_caption="Max")
    lane_job = PublishJob(id=699, fanpage_id=lane_31.id, post_id=599, content_type=ContentType.ig_recreate,
                          status=PublishJobStatus.rendering, design_title="Max", is_deleted=False)
    analysis = PostAnalysis(
        type="quote", text="Fast", speaker="Max Verstappen", main_subject="Max Verstappen",
        secondary_kind="none", secondary="", inset_context="", inset_query="",
        inset_contexts=(), moment_summary="Max", radio_lines=(), weather="none", people=("Max Verstappen",),
    )
    plan = PhotoPlan(
        hero=PhotoPick(path=hero_path, source="gallery", gallery_id=1, url=None, label="face", reason="ok"),
        inset=None, insets=(), extra=(), notes=(), inset_is_distinct=False,
    )
    fake_run, _ = _fake_run_layout_factory()
    decision = RoleDecision(True, "Max Verstappen", None, False, "car", "ok")
    with patch("app.services.redesign_pipeline.plan_photos", return_value=plan), \
         patch("app.services.redesign_pipeline.choose_layout", return_value=SimpleNamespace(layout="solo")), \
         patch("app.services.redesign_pipeline.qa_enabled", return_value=False), \
         patch("app.services.local_layout.roles.resolve_roles", return_value=decision), \
         patch("app.services.local_layout.service.run_layout", side_effect=fake_run), \
         patch("app.services.redesign_pipeline.generate_ex", return_value=GenerationResult(_png_bytes((200, 200, 10)), "gptcli", {}, None)), \
         patch("app.services.redesign_pipeline._finish_card", return_value=(str(storage / "lane_out.png"), "http://x/l.png")):
        res_lane = redesign_pipeline.redesign_card(db, post=post, fanpage=lane_31, job=lane_job, pre_analysis=analysis)
    assert res_lane.ok is True
    assert lane_job.design_analysis_json["local_layout"]["format"] == "real_photo_v1"
    k_brand = redesign_pipeline._reuse_key(db, post=post, fanpage=brand_no_niches, job=PublishJob(id=700), analysis=analysis, sport="Formula 1")
    k_lane = redesign_pipeline._reuse_key(db, post=post, fanpage=lane_31, job=lane_job, analysis=analysis, sport=adapters.ig_sport_for_fanpage(db, lane_31, ""))
    assert k_brand == k_lane and k_lane["format_key"] == "ig_redesign:real_photo_v1"

    # Keep _remember_poster check
    b_job = PublishJob(id=701, fanpage_id=brand_no_niches.id, content_type=ContentType.news_content, source_article_id=77, status=PublishJobStatus.pending_publish, is_deleted=False)
    db.add(b_job)
    db.commit()
    _remember_poster(db, brand_no_niches, b_job, SimpleNamespace(id=77), _png_bytes(), engine="gptcli", qa_checked=True, layout="hero_solo", sport="MotoGP")
    assert b_job.design_analysis_json["ai_image_reuse"]["format_key"] == "pro_poster:real_photo_v1"


class _SessionDouble:
    """Session proxy that counts commits and checks dirty/in_transaction state during slow calls."""

    def __init__(self, inner):
        self._inner = inner
        self.commits = 0
        self.observations: list[tuple[str, bool, bool]] = []

    def is_dirty_or_tx(self) -> tuple[bool, bool]:
        dirty = bool(self._inner.new or self._inner.dirty or self._inner.deleted)
        return dirty, bool(self._inner.in_transaction())

    def record(self, stage: str) -> None:
        self.observations.append((stage, *self.is_dirty_or_tx()))

    def commit(self):
        self.commits += 1
        return self._inner.commit()

    def __getattr__(self, name):
        return getattr(self._inner, name)


def test_session_clean_not_dirty_or_in_tx_during_vision_and_layout(storage, monkeypatch):
    # Use a real SQLite engine with expire_on_commit=True (same as production SessionLocal)
    with patch.object(ARRAY, "result_processor", _sqlite_array_result_processor(ARRAY.result_processor)), \
         patch.object(SocialDestination.__table__.c.supported_media, "server_default", DefaultClause(text("'[]'"))), \
         patch.object(VideoJob.__table__.c.clips_done, "server_default", DefaultClause(text("'[]'"))):
        engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        for model in (
            Settings, TargetFanpage, FanpageSource, IGSource, NewsSource,
            FbShareBrandSettings, FbShareGroupJob, FbShareLane,
            PublishJob, SocialDestination, VideoJob, RadarStoryDecision, GalleryImage, ScrapedArticle,
            Post, DesignTemplate, F1Driver, FacebookPhotoSource, FacebookPhotoIdea, VisionCheckCache,
        ):
            model.__table__.create(engine, checkfirst=True)
        monkeypatch.setattr(vision_cache, "SessionLocal", sessionmaker(bind=engine, autocommit=False, autoflush=False))

        SessionStrict = sessionmaker(bind=engine, expire_on_commit=True)
        with SessionStrict() as raw:
            raw.add(Settings(id=1, crawl_interval_minutes=30, max_post_age_days=2, ai_provider_primary="gemini",
                             ai_provider_fallback="groq", ai_fallback_after_failures=3, ai_fallback_reset_after_minutes=15,
                             local_layout_enabled=True, pro_poster_enabled=True))
            raw.add(NewsSource(id=1, name="Autosport", category_url="http://x/rss"))
            raw.add(IGSource(id=71, ig_username="f1", niche="F1"))
            raw.add(TargetFanpage(id=1, name="Brand F1", mode2_gallery_niches=["Formula 1"], radar_niches=["F1"],
                                  image_format_key="real_photo_v1", accent_color="#FF0000",
                                  mode2_publish_mode=PublishMode.manual_review, visual_engine="chatgpt",
                                  ig_recreate_enabled=True, facebook_photo_publish_mode=PublishMode.manual_review))
            raw.add(DesignTemplate(id=1, name="T", template_json={"objects": []}, canvas_width=1080, canvas_height=1350, category="quote"))
            raw.commit()

        hero_path = _write_img(storage / "tx_h.jpg", (50, 90, 120))
        car_path = _write_img(storage / "tx_c.jpg", (200, 40, 40))
        src_path = _write_img(storage / "tx_s.jpg", (80, 80, 80))

        # 1. Pro poster (dry_run=False)
        with SessionStrict() as raw:
            raw.add(ScrapedArticle(id=1, news_source_id=1, scraped_title="Max wins", scraped_content="Race", article_url="http://x/1"))
            raw.add(PublishJob(id=10, fanpage_id=1, content_type=ContentType.news_content, source_article_id=1,
                               status=PublishJobStatus.rendering, design_title="Max wins",
                               design_analysis_json={"local_layout": {"stale": True}}, is_deleted=False))
            raw.commit()
            dbl = _SessionDouble(raw)
            fp, job, art = dbl.get(TargetFanpage, 1), dbl.get(PublishJob, 10), dbl.get(ScrapedArticle, 1)
            brief = _make_brief(10, hero="Max Verstappen", second=None)
            sel = PhotoSelection(hero=_check(hero_path, gid=1), context=(_check(car_path, gid=None, role="context", person="no", caption="max verstappen", shows="Max car"),))
            legacy_dir = ArtDirection(layout="hero_solo", prompt="L", refs=(hero_path,))
            fake_run, _ = _fake_run_layout_factory()

            def _rec_roles(**kw):
                dbl.record("pro_roles")
                return RoleDecision(True, "Max Verstappen", None, False, "motorcycle", "ok")  # person + vehicle runs for bikes only

            def _rec_veh(*a, **kw):
                dbl.record("pro_vehicle")
                return True

            def _rec_run(req, **kw):
                dbl.record("pro_run")
                return fake_run(req)

            with patch("app.services.pro_poster.pipeline.build_brief", return_value=brief), \
                 patch("app.services.story_photo.fetch_story_photo", return_value=Path(src_path).read_bytes()), \
                 patch("app.services.pro_poster.photos.select_photos", return_value=sel), \
                 patch("app.services.pro_poster.art_direction.direct", return_value=legacy_dir), \
                 patch("app.services.local_layout.roles.resolve_roles", side_effect=_rec_roles), \
                 patch("app.services.local_layout.vehicle_check.verify_vehicle_photo", side_effect=_rec_veh), \
                 patch("app.services.speaker_design.pick_bike_photos", return_value=[]), \
                 patch("app.services.local_layout.service.run_layout", side_effect=_rec_run), \
                 patch("app.services.pro_poster.pipeline.generate_ex", return_value=GenerationResult(_png_bytes((220, 220, 10)), "gptcli", {}, None)), \
                 patch("app.services.pro_poster.qa.check_safety", return_value=QAResult(passed=True)):
                res = compose_pro_poster(dbl, fp, job, art)
            assert res.image is not None
            assert dbl.observations == [("pro_roles", False, False), ("pro_vehicle", False, False), ("pro_run", False, False)]

        # 2. render_ig_recreate -> redesign_card
        with SessionStrict() as raw:
            raw.add(Post(id=2, ig_source_id=71, ig_media_id="m2", media_type="image", image_local_paths=[src_path], original_caption="Max"))
            raw.add(PublishJob(id=20, fanpage_id=1, post_id=2, design_template_id=1, content_type=ContentType.ig_recreate,
                               status=PublishJobStatus.pending_design, design_title="  Max wins  ",
                               design_not_before=NOW, design_analysis_json={"local_layout": {"stale": True}}, is_deleted=False))
            raw.commit()
            dbl = _SessionDouble(raw)
            analysis = PostAnalysis(type="quote", text="Win", speaker="Max Verstappen", main_subject="Max Verstappen",
                                    secondary_kind="none", secondary="", inset_context="", inset_query="",
                                    inset_contexts=(), moment_summary="Max", radio_lines=(), weather="none", people=("Max Verstappen",))
            plan = PhotoPlan(hero=PhotoPick(path=hero_path, source="gallery", gallery_id=1, url=None, label="face", reason="ok"),
                             inset=None, insets=(), extra=(), notes=(), inset_is_distinct=False)
            fake_run, _ = _fake_run_layout_factory()

            def _rec_ig_roles(**kw):
                dbl.record("ig_roles")
                return RoleDecision(True, "Max Verstappen", None, False, "motorcycle", "ok")  # person + vehicle runs for bikes only

            def _rec_ig_veh(*a, **kw):
                dbl.record("ig_vehicle")
                return True

            def _rec_ig_run(req, **kw):
                dbl.record("ig_run")
                return fake_run(req)

            with patch("app.tasks.ig_recreate.SessionLocal", return_value=dbl), \
                 patch("app.tasks.design_renderer._release_queued_lock"), \
                 patch("app.services.redesign_pipeline.analyze_ig_post", return_value=analysis), \
                 patch("app.services.redesign_pipeline.plan_photos", return_value=plan), \
                 patch("app.services.redesign_pipeline.choose_layout", return_value=SimpleNamespace(layout="solo")), \
                 patch("app.services.redesign_pipeline.qa_enabled", return_value=False), \
                 patch("app.services.local_layout.roles.resolve_roles", side_effect=_rec_ig_roles), \
                 patch("app.services.speaker_design.pick_bike_photos", return_value=[SimpleNamespace(id=99, local_path=car_path, attributes={})]), \
                 patch("app.services.local_layout.vehicle_check.verify_vehicle_photo", side_effect=_rec_ig_veh), \
                 patch("app.services.local_layout.service.run_layout", side_effect=_rec_ig_run), \
                 patch("app.services.redesign_pipeline.generate_ex", return_value=GenerationResult(_png_bytes((220, 220, 10)), "gptcli", {}, None)), \
                 patch("app.services.redesign_pipeline._finish_card", return_value=(str(storage / "ig_out.png"), "http://x/ig.png")):
                ig_recreate.render_ig_recreate.run(20)
            assert dbl.observations == [("ig_roles", False, False), ("ig_vehicle", False, False), ("ig_run", False, False)]

        # 3. compose_speaker_design (with real GalleryImage ORM rows so expire_on_commit is exercised!)
        with SessionStrict() as raw:
            raw.add(GalleryImage(id=301, keyword="max verstappen", source_image_url="u301", local_path=hero_path, public_url="p301",
                                 width=600, height=800, source_engine="getty", label="face", attributes={"shot_type": "portrait"}))
            raw.add(GalleryImage(id=302, keyword="max verstappen", source_image_url="u302", local_path=car_path, public_url="p302",
                                 width=800, height=600, source_engine="getty", label="action", attributes={"caption": "Max Verstappen"}))
            raw.add(FacebookPhotoIdea(id=30, fanpage_id=1, gallery_image_id=301, category="quote", design_title="Max", image_local_path=src_path))
            raw.add(PublishJob(id=30, fanpage_id=1, content_type=ContentType.facebook_recreate, source_gallery_image_id=301,
                               status=PublishJobStatus.rendering, design_title="Max", design_subtitle="Max Verstappen",
                               design_analysis_json={"local_layout": {"stale": True}}, is_deleted=False))
            raw.commit()
            dbl = _SessionDouble(raw)
            fp, job = dbl.get(TargetFanpage, 1), dbl.get(PublishJob, 30)
            fake_run, _ = _fake_run_layout_factory()

            def _rec_sp_verify(photo, name):
                dbl.record("sp_verify")
                return "yes"

            def _rec_sp_roles(**kw):
                dbl.record("sp_roles")
                return RoleDecision(True, "Max Verstappen", None, False, "motorcycle", "ok")  # person + vehicle runs for bikes only

            def _rec_sp_veh(*a, **kw):
                dbl.record("sp_vehicle")
                return True

            def _rec_sp_run(req, **kw):
                dbl.record("sp_run")
                return fake_run(req)

            with patch("app.services.speaker_design.face_info", return_value={"box": (50, 50, 200, 200)}), \
                 patch("app.services.speaker_design.verify_speaker_photo", side_effect=_rec_sp_verify), \
                 patch("app.services.design_images.extract_two_subjects", return_value=("Max Verstappen", None)), \
                 patch("app.services.design_images.extract_secondary_subject", return_value=None), \
                 patch("app.services.speaker_design.qa_enabled", return_value=False), \
                 patch("app.services.local_layout.roles.resolve_roles", side_effect=_rec_sp_roles), \
                 patch("app.services.local_layout.vehicle_check.verify_vehicle_photo", side_effect=_rec_sp_veh), \
                 patch("app.services.local_layout.service.run_layout", side_effect=_rec_sp_run), \
                 patch("app.services.speaker_design.visual_engine.generate_ex", return_value=GenerationResult(_png_bytes((220, 220, 10)), "gptcli", {}, None)):
                res_sp = design_renderer._maybe_compose_speaker_design(dbl, fp, job, None, mode="facebook", force=True)
            assert res_sp is not None
            assert dbl.observations == [
                ("sp_verify", False, False), ("sp_roles", False, False), ("sp_vehicle", False, False), ("sp_run", False, False)
            ]

        # 4. With method OFF, the only commit records the use of the photo, after the poster is finished
        with SessionStrict() as raw:
            raw.query(Settings).first().local_layout_enabled = False
            raw.commit()
            dbl = _SessionDouble(raw)
            fp, job, art = dbl.get(TargetFanpage, 1), dbl.get(PublishJob, 10), dbl.get(ScrapedArticle, 1)
            brief = _make_brief(10, second=None)
            sel = PhotoSelection(hero=_check(hero_path, gid=1))
            legacy_dir = ArtDirection(layout="hero_solo", prompt="L", refs=(hero_path,))
            with patch("app.services.pro_poster.pipeline.build_brief", return_value=brief), \
                 patch("app.services.story_photo.fetch_story_photo", return_value=None), \
                 patch("app.services.pro_poster.photos.select_photos", return_value=sel), \
                 patch("app.services.pro_poster.art_direction.direct", return_value=legacy_dir), \
                 patch("app.services.pro_poster.pipeline.generate_ex", return_value=GenerationResult(_png_bytes((220, 220, 10)), "gptcli", {}, None)), \
                 patch("app.services.pro_poster.qa.check_safety", return_value=QAResult(passed=True)):
                raw.add(GalleryImage(id=1, keyword="max verstappen", extra_keywords="[]", source_image_url="u1", local_path=hero_path,
                                     public_url="u1", width=1080, height=1350, source_engine="manual"))
                raw.commit()
                compose_pro_poster(dbl, fp, job, art)
            assert dbl.commits == 1
            assert raw.get(GalleryImage, 1).last_used_at is not None
        engine.dispose()


def test_adapters_budgets_and_soft_time_limit_propagation(db, storage):
    hero_path = _write_img(storage / "b_h.jpg", (50, 80, 120))
    src_path = _write_img(storage / "b_s.jpg", (80, 80, 80))
    fp = db.get(TargetFanpage, 1)
    dec = RoleDecision(True, "Max Verstappen", None, False, "car", "ok")

    seen_budgets: list[float] = []

    def spy_make_local_edit(*args, **kwargs):
        seen_budgets.append(kwargs.get("budget_s"))
        return None

    # Budgets: 240 for IG redesign, 360 for Pro poster and Speaker
    post = Post(id=590, ig_source_id=71, ig_media_id="m590", media_type="image", image_local_paths=[src_path], original_caption="Max")
    job = PublishJob(id=690, fanpage_id=1, post_id=590, content_type=ContentType.ig_recreate, status=PublishJobStatus.rendering, design_title="Max", is_deleted=False)
    analysis = PostAnalysis(type="quote", text="q", speaker="Max Verstappen", main_subject="Max Verstappen",
                            secondary_kind="none", secondary="", inset_context="", inset_query="",
                            inset_contexts=(), moment_summary="m", radio_lines=(), weather="none", people=("Max Verstappen",))
    plan = PhotoPlan(hero=PhotoPick(path=hero_path, source="gallery", gallery_id=1, url=None, label="face", reason="ok"),
                     inset=None, insets=(), extra=(), notes=(), inset_is_distinct=False)
    brief = _make_brief(690, hero="Max Verstappen", second=None)
    sel = PhotoSelection(hero=_check(hero_path, gid=1))

    with patch("app.services.local_layout.roles.resolve_roles", return_value=dec), \
         patch("app.services.local_layout.service.make_local_edit", side_effect=spy_make_local_edit):
        adapters.prepare_ig_redesign_edit(db, fp, job, post, analysis, plan, "solo", b"src", "Formula 1")
        adapters.prepare_pro_poster_edit(db, fp, job, brief, sel, headline="H", story_text="S", story_photo_path=None, story="H", promote_fn=lambda b: b)
        adapters.prepare_speaker_edit(
            db, fp, job, speaker="Max Verstappen", subjects=[], article_text="a", sport="Formula 1", mood="any",
            content_kind="facebook", source_image_path=src_path, source_text="q",
            verified_speakers=[SimpleNamespace(id=1, local_path=hero_path)], candidate_speakers=[],
        )
    assert seen_budgets == [240.0, 360.0, 360.0]

    # SoftTimeLimitExceeded propagates across all paths
    with patch("app.services.local_layout.roles.resolve_roles", side_effect=SoftTimeLimitExceeded()):
        with pytest.raises(SoftTimeLimitExceeded):
            adapters.prepare_ig_redesign_edit(db, fp, job, post, analysis, plan, "solo", b"src", "Formula 1")
        with pytest.raises(SoftTimeLimitExceeded):
            adapters.prepare_pro_poster_edit(db, fp, job, brief, sel, headline="H", story_text="S", story_photo_path=None, story="H", promote_fn=lambda b: b)
        with pytest.raises(SoftTimeLimitExceeded):
            adapters.prepare_speaker_edit(
                db, fp, job, speaker="Max Verstappen", subjects=[], article_text="a", sport="Formula 1", mood="any",
                content_kind="facebook", source_image_path=src_path, source_text="q",
                verified_speakers=[SimpleNamespace(id=1, local_path=hero_path)], candidate_speakers=[],
            )
    with patch("app.services.speaker_design.pick_speaker_photos", return_value=[SimpleNamespace(id=1, local_path=hero_path)]), \
         patch("app.services.speaker_design.verify_speaker_photo", side_effect=SoftTimeLimitExceeded()):
        with pytest.raises(SoftTimeLimitExceeded):
            speaker_design.compose_speaker_design(db, fp, speaker="Max Verstappen", subjects=[], article_text="a", sport="Formula 1", around=NOW, job=job)


def test_ig_redesign_codex_single_vehicle_skips_identity_qa_e2e(db, storage):
    src_path = _write_img(storage / "sv_src.jpg", (50, 50, 50))
    car_path = _write_img(storage / "sv_car.jpg", (220, 20, 20))
    fp = db.get(TargetFanpage, 1)
    _set_enabled(db, True)

    post = Post(id=595, ig_source_id=9, ig_media_id="m595", media_type="image", image_local_paths=[src_path], original_caption="Ferrari car")
    job = PublishJob(id=695, fanpage_id=1, post_id=595, content_type=ContentType.ig_recreate, status=PublishJobStatus.rendering, design_title="Ferrari", is_deleted=False)
    analysis = PostAnalysis(
        type="news", text="Ferrari upgrade", speaker="", main_subject="Lewis Hamilton",
        secondary_kind="none", secondary="", inset_context="", inset_query="",
        inset_contexts=(), moment_summary="Ferrari car on track", radio_lines=(), weather="none", mood="neutral", people=("Lewis Hamilton",),
    )
    action_plan = PhotoPlan(
        hero=PhotoPick(path=car_path, source="gallery", gallery_id=5, url=None, label="action", reason="car"),
        inset=None, insets=(), extra=(), notes=(), inset_is_distinct=False,
    )
    fake_run, _ = _fake_run_layout_factory()
    veh_dec = RoleDecision(True, "Lewis Hamilton", None, True, "car", "car only")
    gen_out = _png_bytes((200, 190, 40))

    with patch("app.services.redesign_pipeline.plan_photos", return_value=action_plan), \
         patch("app.services.redesign_pipeline.choose_layout", return_value=SimpleNamespace(layout="action")), \
         patch("app.services.redesign_pipeline.qa_enabled", return_value=True), \
         patch("app.services.local_layout.roles.resolve_roles", return_value=veh_dec), \
         patch("app.services.local_layout.vehicle_check.verify_vehicle_photo", return_value=True), \
         patch("app.services.local_layout.service.run_layout", side_effect=fake_run), \
         patch("app.services.redesign_pipeline.generate_ex", return_value=GenerationResult(gen_out, "9router", {}, None)), \
         patch("app.services.visual_qa._vision_chat", return_value='{"identity_hero": false, "identity_inset": null, "source_branding_visible": false}') as mock_qa_chat, \
         patch("app.services.redesign_pipeline._finish_card", return_value=(str(storage / "out_sv.png"), "http://x/out_sv.png")):
        res_ok = redesign_pipeline.redesign_card(db, post=post, fanpage=fp, job=job, pre_analysis=analysis)

    assert res_ok.ok is True
    assert res_ok.engine == "codex"
    assert job.design_analysis_json["local_layout"]["kind"] == "single_vehicle"
    assert "identity_hero" not in mock_qa_chat.call_args.args[0][-1]["text"]

    # Branding QA remains active even when hero identity QA is skipped
    with patch("app.services.redesign_pipeline.plan_photos", return_value=action_plan), \
         patch("app.services.redesign_pipeline.choose_layout", return_value=SimpleNamespace(layout="action")), \
         patch("app.services.redesign_pipeline.qa_enabled", return_value=True), \
         patch("app.services.local_layout.roles.resolve_roles", return_value=veh_dec), \
         patch("app.services.local_layout.vehicle_check.verify_vehicle_photo", return_value=True), \
         patch("app.services.local_layout.service.run_layout", side_effect=fake_run), \
         patch("app.services.redesign_pipeline.generate_ex", return_value=GenerationResult(gen_out, "9router", {}, None)), \
         patch("app.services.visual_qa._vision_chat", return_value='{"identity_inset": null, "source_branding_visible": true}'), \
         patch("app.services.redesign_pipeline._finish_card", return_value=(str(storage / "out_sv.png"), "http://x/out_sv.png")):
        res_brand = redesign_pipeline.redesign_card(db, post=post, fanpage=fp, job=job, pre_analysis=analysis)

    assert res_brand.ok is False
    assert "source_branding" in res_brand.problems


# ── 6. TASK-G1 (who is main, QA reference, IG rescue, more Facebook photos) ───


def _news_job(db, article_id: int, job_id: int):
    article = ScrapedArticle(id=article_id, news_source_id=1, scraped_title="Norris and Piastri", scraped_content="Story", article_url=f"http://x/{article_id}")
    job = PublishJob(id=job_id, fanpage_id=1, content_type=ContentType.news_content, source_article_id=article_id,
                     status=PublishJobStatus.rendering, design_title="Norris and Piastri", design_analysis_json={}, is_deleted=False)
    db.add_all([article, job])
    db.commit()
    return article, job


def _compose_news(db, article, job, brief, select, decision, *, qa, gen, run):
    with patch("app.services.pro_poster.pipeline.build_brief", return_value=brief), \
         patch("app.services.story_photo.fetch_story_photo", return_value=None), \
         patch("app.services.pro_poster.photos.select_photos", side_effect=select), \
         patch("app.services.pro_poster.art_direction.direct", return_value=ArtDirection(layout="hero_solo", prompt="LEGACY", refs=("legacy.jpg",))), \
         patch("app.services.local_layout.roles.resolve_roles", return_value=decision), \
         patch("app.services.speaker_design.pick_bike_photos", return_value=[]), \
         patch("app.services.local_layout.service.run_layout", side_effect=run), \
         patch("app.services.pro_poster.pipeline.generate_ex", side_effect=gen), \
         patch("app.services.pro_poster.qa.check_safety", side_effect=qa):
        return compose_pro_poster(db, db.get(TargetFanpage, 1), job, article)


def test_pro_poster_main_is_not_the_brief_hero(db, storage):
    norris = _write_img(storage / "g_norris.jpg", (50, 80, 120))
    piastri = _write_img(storage / "g_piastri.jpg", (120, 80, 50))
    article, job = _news_job(db, 161, 261)
    selections = {"Lando Norris": PhotoSelection(hero=_check(norris, gid=11)), "Oscar Piastri": PhotoSelection(hero=_check(piastri, gid=22))}
    qa_calls: list[dict] = []
    seen_reqs: list[GenerationRequest] = []
    fake_run, _ = _fake_run_layout_factory()

    def select(_db, b, **kw):
        return selections[b.subjects[0].name]

    def qa(img, b, **kw):
        qa_calls.append(kw)
        return QAResult(passed=True)

    def gen(_db, req, **kw):
        seen_reqs.append(req)
        return GenerationResult(_png_bytes((240, 240, 10)), "gptcli", {}, None)

    swapped = RoleDecision(True, "Oscar Piastri", "Lando Norris", False, "car", "ok")
    _compose_news(db, article, job, _make_brief(261), select, swapped, qa=qa, gen=gen, run=fake_run)
    # Each person is shown with their own photo, and QA compares with the person who is really the main one.
    assert seen_reqs[-1].refs[1:3] == (piastri, norris)
    assert (job.design_analysis_json["local_layout"]["main"], job.design_analysis_json["local_layout"]["second"]) == ("Oscar Piastri", "Lando Norris")
    assert qa_calls[-1]["hero_ref_bytes"] == Path(piastri).read_bytes()
    assert qa_calls[-1]["hero_name"] == "Oscar Piastri" and qa_calls[-1]["real_photos"] is True

    # No verified photo of that person: never the hero's photo under the other name, the usual request is used.
    selections["Oscar Piastri"] = PhotoSelection(hero=None)
    _compose_news(db, article, job, _make_brief(261), select, swapped, qa=qa, gen=gen, run=fake_run)
    assert seen_reqs[-1].refs == ("legacy.jpg",)
    assert "local_layout" not in job.design_analysis_json
    assert qa_calls[-1]["real_photos"] is False and qa_calls[-1]["hero_ref_bytes"] == Path(norris).read_bytes()


def test_pro_poster_drops_local_layout_when_main_photo_is_unreadable(db, storage):
    article, job = _news_job(db, 162, 262)
    sel = PhotoSelection(hero=_check(str(storage / "missing.jpg"), gid=11))
    seen_reqs: list[GenerationRequest] = []
    fake_run, created_dirs = _fake_run_layout_factory()

    def gen(_db, req, **kw):
        seen_reqs.append(req)
        return GenerationResult(_png_bytes((240, 240, 10)), "gptcli", {}, None)

    decision = RoleDecision(True, "Lando Norris", None, False, "car", "ok")
    _compose_news(db, article, job, _make_brief(262, second=None), lambda *a, **k: sel, decision,
                  qa=lambda *a, **k: QAResult(passed=True), gen=gen, run=fake_run)
    assert seen_reqs[-1].refs == ("legacy.jpg",)
    assert created_dirs and not created_dirs[-1].exists()
    assert "local_layout" not in job.design_analysis_json


def _ig_case(storage, *, hero: PhotoPick, insets: tuple = ()):
    analysis = PostAnalysis(
        type="quote", text="q", speaker="Max Verstappen", main_subject="Max Verstappen",
        secondary_kind="person", secondary="Charles Leclerc", inset_context="", inset_query="",
        inset_contexts=(), moment_summary="m", radio_lines=(), weather="none", people=("Max Verstappen", "Charles Leclerc"),
    )
    plan = PhotoPlan(hero=hero, inset=None, insets=insets, extra=(), notes=(), inset_is_distinct=False)
    return analysis, plan


def _run_ig(db, analysis, plan, decision, rows_by_name, verify):
    """Return (picks, make_local_edit kwargs) of one prepare_ig_redesign_edit call."""
    picks: list[tuple[str, str, int]] = []
    edits: list[dict] = []

    def pick(_db, name, mood="any", limit=2):
        picks.append((name, mood, limit))
        return rows_by_name.get(name, [])[:limit]

    with patch("app.services.local_layout.roles.resolve_roles", return_value=decision), \
         patch("app.services.speaker_design.pick_speaker_photos", side_effect=pick), \
         patch("app.services.speaker_design.verify_speaker_photo", side_effect=verify), \
         patch("app.services.local_layout.service.make_local_edit", side_effect=lambda *a, **k: edits.append(k)):
        adapters.prepare_ig_redesign_edit(
            db, db.get(TargetFanpage, 1), SimpleNamespace(id=1), SimpleNamespace(original_caption=""), analysis, plan, "solo", b"src", "Formula 1",
        )
    return picks, (edits[0] if edits else None)


def test_ig_adds_verified_portraits_and_rescues_an_unusable_plan_hero(db, storage):
    crop = _write_img(storage / "g_crop.jpg", (1, 1, 1))
    max_rows = [SimpleNamespace(id=i, local_path=_write_img(storage / f"g_max{i}.jpg", (i, 10, 10))) for i in range(1, 7)]
    cl_rows = [SimpleNamespace(id=i, local_path=_write_img(storage / f"g_cl{i}.jpg", (10, i, 10))) for i in range(11, 16)]
    rows = {"Max Verstappen": max_rows, "Charles Leclerc": cl_rows}
    decision = RoleDecision(True, "Max Verstappen", "Charles Leclerc", False, "car", "ok")
    refused = Path(max_rows[1].local_path).read_bytes()

    def verify(raw, name):
        return "no" if raw == refused else "yes"

    # The plan hero is a crop of the source post (never usable): gallery portraits that pass the check are used.
    analysis, plan = _ig_case(storage, hero=PhotoPick(path=crop, source="source_post", gallery_id=None, url=None, label="face", reason="crop"))
    picks, edit = _run_ig(db, analysis, plan, decision, rows, verify)
    assert picks == [("Max Verstappen", "any", 4), ("Charles Leclerc", "any", 3)]
    assert [p.path for p in edit["main_photos"]] == [max_rows[i].local_path for i in (0, 2, 3)]
    assert {p.subject for p in edit["main_photos"]} == {"Max Verstappen"}
    assert [p.path for p in edit["second_photos"]] == [r.local_path for r in cl_rows[:3]]
    assert {p.subject for p in edit["second_photos"]} == {"Charles Leclerc"}

    # A usable plan hero stays first and is not checked or listed twice.
    analysis, plan = _ig_case(storage, hero=PhotoPick(path=max_rows[0].local_path, source="gallery", gallery_id=1, url=None, label="face", reason="ok"))
    _, edit = _run_ig(db, analysis, plan, decision, rows, lambda raw, name: "yes")
    assert [p.path for p in edit["main_photos"]] == [r.local_path for r in max_rows[:4]]

    # A plan hero refused by the identity check does not come back through the portrait search.
    analysis, plan = _ig_case(storage, hero=PhotoPick(path=max_rows[0].local_path, source="gallery", gallery_id=1, url=None, label="action", reason="ok"))
    with patch("app.services.design_images.vision_verify_subject", return_value={"match": False, "confidence": 0.9}):
        _, edit = _run_ig(db, analysis, plan, decision, {"Max Verstappen": max_rows[:1]}, lambda raw, name: "yes")
    assert edit["main_photos"] == []

    # Two usable insets are enough: no search for the second person.
    insets = tuple(
        InsetPlan(pick=PhotoPick(path=r.local_path, source="gallery", gallery_id=r.id, url=None, label="face", reason="ok"), mode="real", context_desc="Charles Leclerc")
        for r in cl_rows[:2]
    )
    analysis, plan = _ig_case(storage, hero=PhotoPick(path=crop, source="source_post", gallery_id=None, url=None, label="face", reason="crop"), insets=insets)
    picks, edit = _run_ig(db, analysis, plan, decision, rows, lambda raw, name: "yes")
    assert [name for name, _, _ in picks] == ["Max Verstappen"]
    assert [p.path for p in edit["second_photos"]] == [r.local_path for r in cl_rows[:2]]

    # Vehicle-only posts never search for portraits.
    picks, _ = _run_ig(db, analysis, plan, RoleDecision(True, "Max Verstappen", None, True, "car", "ok"), rows, verify)
    assert picks == []


def test_speaker_adapter_uses_up_to_five_main_and_three_second_photos(db, storage):
    rows = {
        name: [SimpleNamespace(id=base + i, local_path=_write_img(storage / f"g_sp{base + i}.jpg", (base, i, 10))) for i in range(7)]
        for name, base in (("Marc Marquez", 100), ("Alex Marquez", 200))
    }
    refused = Path(rows["Marc Marquez"][2].local_path).read_bytes()
    picks: list[tuple[str, int]] = []
    edits: list[dict] = []

    def pick(_db, name, mood="any", limit=2):
        picks.append((name, limit))
        return rows[name][:limit]

    with patch("app.services.local_layout.roles.resolve_roles", return_value=RoleDecision(True, "Marc Marquez", "Alex Marquez", False, "motorcycle", "ok")), \
         patch("app.services.speaker_design.pick_speaker_photos", side_effect=pick), \
         patch("app.services.speaker_design.verify_speaker_photo", side_effect=lambda raw, name: "no" if raw == refused else "yes"), \
         patch("app.services.local_layout.service.make_local_edit", side_effect=lambda *a, **k: edits.append(k)):
        adapters.prepare_speaker_edit(
            db, db.get(TargetFanpage, 1), SimpleNamespace(id=1), speaker="Marc Marquez", subjects=["Alex Marquez"], article_text="a",
            sport="MotoGP", mood="serious", content_kind="facebook", source_image_path=None, source_text="q",
            verified_speakers=rows["Marc Marquez"][:1], candidate_speakers=rows["Marc Marquez"][:2],
        )
    assert picks == [("Marc Marquez", 5), ("Alex Marquez", 3)]
    assert [p.path for p in edits[0]["main_photos"]] == [rows["Marc Marquez"][i].local_path for i in (0, 1, 3, 4)]
    assert [p.path for p in edits[0]["second_photos"]] == [r.local_path for r in rows["Alex Marquez"][:3]]


# ── 7. IG post without a plan hero, and the photos recorded as used ───────────

KIMI = "Kimi Antonelli"


def _kimi_rows(db, storage, count: int = 6) -> list[str]:
    """Add gallery face photos of the main person, newest first; return their paths."""
    paths = [_write_img(storage / f"kimi{i}.jpg", (i * 20, 30, 60)) for i in range(count)]
    db.add_all([
        GalleryImage(id=700 + i, keyword="kimi antonelli", source_image_url=f"https://x/kimi{i}", local_path=path, public_url=f"p{i}",
                     width=600, height=800, source_engine="getty", label="face", attributes={"shot_type": "half_body"},
                     captured_at=datetime(2026, 1, 20 - i))
        for i, path in enumerate(paths)
    ])
    db.commit()
    return paths


def _kimi_analysis(**kw) -> PostAnalysis:
    fields = dict(
        type="quote", text="q", speaker=KIMI, main_subject=KIMI, secondary_kind="none", secondary="", inset_context="",
        inset_query="", inset_contexts=(), moment_summary="m", radio_lines=(), weather="none", people=(KIMI,),
    )
    return PostAnalysis(**{**fields, **kw})


def _redesign(db, storage, *, plan, analysis, roles_decision, layout="solo", decision=None, used=frozenset(), run=None, engine="gptcli"):
    """Run redesign_card with mocked AI. Returns (result, requests, job, identity mock, run mock)."""
    src = _write_img(storage / "rescue_src.jpg", (9, 9, 9))
    post = Post(id=801, ig_source_id=9, ig_media_id="m801", media_type="image", image_local_paths=[src], original_caption="Kimi")
    job = PublishJob(id=901, fanpage_id=1, post_id=801, content_type=ContentType.ig_recreate, status=PublishJobStatus.rendering,
                     design_title="Kimi", design_analysis_json={}, is_deleted=False)
    requests: list[GenerationRequest] = []

    def gen(_db, req, **kw):
        requests.append(req)
        return GenerationResult(_png_bytes((220, 210, 50)), engine, {}, None)

    run_mock = MagicMock(side_effect=run or _fake_run_layout_factory()[0])
    with patch("app.services.redesign_pipeline.plan_photos", return_value=plan), \
         patch("app.services.redesign_pipeline.choose_layout", return_value=SimpleNamespace(layout=layout)), \
         patch("app.services.redesign_pipeline.decision_photo_keys", return_value=set(used)), \
         patch("app.services.redesign_pipeline.qa_enabled", return_value=True), \
         patch("app.services.redesign_pipeline.check_identity", return_value=SimpleNamespace(passed=True, reason="ok")) as identity, \
         patch("app.services.redesign_pipeline.check_generated", return_value=SimpleNamespace(passed=True, problems=())) as full_qa, \
         patch("app.services.local_layout.roles.resolve_roles", return_value=roles_decision) as resolve, \
         patch("app.services.speaker_design._usable_face", return_value=True), \
         patch("app.services.speaker_design.verify_speaker_photo", return_value="yes"), \
         patch("app.services.speaker_design.pick_bike_photos", return_value=[]), \
         patch("app.services.local_layout.service.run_layout", run_mock), \
         patch("app.services.redesign_pipeline.generate_ex", side_effect=gen), \
         patch("app.services.redesign_pipeline._finish_card", return_value=(str(storage / "o.png"), "http://x/o.png")):
        res = redesign_pipeline.redesign_card(db, post=post, fanpage=db.get(TargetFanpage, 1), job=job, decision=decision, pre_analysis=analysis)
    return SimpleNamespace(res=res, requests=requests, job=job, identity=identity, full_qa=full_qa, resolve=resolve, run=run_mock)


NO_HERO_PLAN = PhotoPlan(hero=None, inset=None, insets=(), extra=(), notes=("Nothing found for hero",), inset_is_distinct=False)
KIMI_DECISION = RoleDecision(True, KIMI, None, False, "car", "image confirmed")


@pytest.mark.parametrize("engine", ["gptcli", "9router"])
def test_ig_without_plan_hero_is_rescued_by_verified_gallery_portraits(db, storage, engine):
    paths = _kimi_rows(db, storage)
    radar = RadarStoryDecision(id=5, story_id=77, used_photo_key="old.jpg")
    out = _redesign(db, storage, plan=NO_HERO_PLAN, analysis=_kimi_analysis(), roles_decision=KIMI_DECISION, decision=radar, engine=engine)

    assert out.res.ok is True and out.res.problems == []
    assert len(out.requests) == 1 and out.requests[0].refs[1] == paths[0]
    assert [p.path for p in out.run.call_args.args[0].main] == paths[:4]
    assert "real photo format real_photo_v1" in out.res.engine_note
    assert out.job.design_analysis_json["local_layout"]["main"] == KIMI
    # Identity QA compares with the photo that was really used.
    if engine == "gptcli":
        assert out.identity.call_args.args[0] == Path(paths[0]).read_bytes()
        assert out.identity.call_args.kwargs["subject"] == KIMI
    else:
        assert out.full_qa.call_args.kwargs["hero_ref_path"] == paths[0]
    assert radar.used_photo_key == f"old.jpg|{paths[0]}|https://x/kimi0"


def test_ig_rescue_skips_photos_another_fanpage_used_for_the_story(db, storage):
    paths = _kimi_rows(db, storage)
    radar = RadarStoryDecision(id=5, story_id=77)
    used = {paths[0], "https://x/kimi1", "702"}
    out = _redesign(db, storage, plan=NO_HERO_PLAN, analysis=_kimi_analysis(), roles_decision=KIMI_DECISION, decision=radar, used=used)
    assert [p.path for p in out.run.call_args.args[0].main] == paths[3:]
    assert radar.used_photo_key == f"{paths[3]}|https://x/kimi3"


def test_ig_without_plan_hero_keeps_the_old_failure_when_rescue_is_not_possible(db, storage):
    _kimi_rows(db, storage)
    base = dict(plan=NO_HERO_PLAN, analysis=_kimi_analysis(), roles_decision=KIMI_DECISION)

    def failure(**kw):
        out = _redesign(db, storage, **{**base, **kw})
        assert out.requests == []
        return out

    _set_enabled(db, False)
    off = failure()
    assert off.resolve.call_count == 0
    assert off.res.ok is False and off.res.problems == ["No hero photo found"] and off.res.layout == "solo"
    _set_enabled(db, True)

    # Never asked: team radio layout, or no person named by the analysis.
    assert failure(layout="team_radio").resolve.call_count == 0
    team = _kimi_analysis(speaker="", main_subject="Mercedes", people=())
    assert failure(analysis=team).resolve.call_count == 0
    # Asked, but no edit: exactly the result of today.
    for kw in (
        {"roles_decision": RoleDecision(False, None, None, False, "none", "unsure")},
        {"run": LayoutRejected("no_face")},
        {"roles_decision": RoleDecision(True, "Nobody Known", None, False, "car", "ok")},
    ):
        out = failure(**kw)
        assert out.resolve.call_count == 1
        assert out.res == off.res


def test_ig_without_plan_hero_follows_the_person_in_the_image(db, storage):
    """The guard 'decision main differs from the plan hero' only protects a plan that has a hero photo."""
    paths = _kimi_rows(db, storage)
    analysis = _kimi_analysis(speaker="Toto Wolff", main_subject="Toto Wolff", people=("Toto Wolff", KIMI))
    out = _redesign(db, storage, plan=NO_HERO_PLAN, analysis=analysis, roles_decision=KIMI_DECISION)
    assert out.res.ok is True and out.requests[0].refs[1] == paths[0]
    assert out.identity.call_args.kwargs["subject"] == KIMI

    toto = _write_img(storage / "toto.jpg", (5, 5, 5))
    with_hero = PhotoPlan(hero=PhotoPick(path=toto, source="gallery", gallery_id=1, url=None, label="face", reason="ok"),
                          inset=None, insets=(), extra=(), notes=(), inset_is_distinct=False)
    out = _redesign(db, storage, plan=with_hero, analysis=analysis, roles_decision=KIMI_DECISION)
    assert out.run.call_count == 0 and out.requests[0].refs == (toto,)


def test_ig_team_as_subject_uses_portraits_of_the_person_not_the_team_photo(db, storage):
    """The plan photo was searched for "Mercedes", so it proves nothing about the person in the post."""
    paths = _kimi_rows(db, storage)
    team_photo = _write_img(storage / "team.jpg", (5, 5, 5))
    plan = PhotoPlan(hero=PhotoPick(path=team_photo, source="gallery", gallery_id=1, url=None, label="face", reason="ok"),
                     inset=None, insets=(), extra=(), notes=(), inset_is_distinct=False)
    analysis = _kimi_analysis(type="news", speaker="", main_subject="Mercedes", people=(KIMI,))
    out = _redesign(db, storage, plan=plan, analysis=analysis, roles_decision=KIMI_DECISION)
    assert out.res.ok is True and out.requests[0].refs[1] == paths[0]
    assert team_photo not in [p.path for p in out.run.call_args.args[0].main]
    assert out.identity.call_args.kwargs["subject"] == KIMI


def test_used_photo_keys_record_what_the_edit_really_shows(db, storage):
    from app.services.local_layout.types import LocalEdit

    paths = _kimi_rows(db, storage, 2)
    plan = PhotoPlan(
        hero=PhotoPick(path="plan.jpg", source="jina", gallery_id=None, url="https://x/plan", label="face", reason=""),
        inset=PhotoPick(path="crop.jpg", source="source_post", gallery_id=None, url=None, label="face", reason=""),
        insets=(), extra=(), notes=(),
    )
    assert redesign_pipeline._used_photo_keys(db, plan, None) == ["plan.jpg", "https://x/plan"]

    def edit(main, second):
        return LocalEdit(format_key="f", kind="inset", refs=(), prompt="", size="", main=main, second=second)

    rescued = edit(SourcePhoto(paths[0], KIMI, 700), SourcePhoto(paths[1], "B", 701))
    assert redesign_pipeline._used_photo_keys(db, plan, rescued) == [paths[0], "https://x/kimi0", paths[1], "https://x/kimi1"]
    assert redesign_pipeline._used_photo_keys(db, plan, edit(SourcePhoto("plan.jpg", "A"), None)) == ["plan.jpg", "https://x/plan"]


# ── 8. A topic or an unknown person named as the main subject ─────────────────


from app.services.local_layout import adapters as ig_adapters  # noqa: E402


def _decision(main, second=None, *, vehicle_only=False):
    from app.services.local_layout.roles import RoleDecision

    return RoleDecision(confident=True, main=main, second=second, vehicle_only=vehicle_only, vehicle_kind="car", reason="t")


@pytest.mark.parametrize(
    "main, people, expected",
    [
        ("2026 F1 crash damage", ("Ollie Bearman",), "Ollie Bearman"),
        ("2026 F1 crash damage", ("Ollie Bearman", "Max Verstappen"), "2026 F1 crash damage"),
        ("2026 F1 crash damage", (), "2026 F1 crash damage"),
        ("Max Verstappen", ("Max Verstappen",), "Max Verstappen"),
        ("2026 F1 crash damage", ("second:Ollie Bearman",), "Ollie Bearman"),
    ],
)
def test_vehicle_only_topic_gets_the_only_named_person(main, people, expected):
    second = next((name.removeprefix("second:") for name in people if name.startswith("second:")), "")
    analysis = SimpleNamespace(speaker="", people=() if second else people, secondary=second, secondary_kind="person" if second else "none")
    settled = ig_adapters._settle_ig_main(None, analysis, _decision(main, vehicle_only=True), main, has_plan_photo=True)
    assert settled.main == expected and settled.vehicle_only is True


def test_unknown_main_person_gives_way_to_the_plan_hero_only_without_photos(monkeypatch):
    analysis = SimpleNamespace(speaker="", people=("Yael", "Lance Stroll"))
    first, found = _decision("Yael", "Lance Stroll"), []
    monkeypatch.setattr(ig_adapters, "add_verified_portraits", lambda *a, **k: list(found))
    settled = ig_adapters._settle_ig_main(None, analysis, first, "Lance Stroll", has_plan_photo=True)
    assert (settled.main, settled.second) == ("Lance Stroll", None)
    other = _decision("Yael", "Max Verstappen")
    assert ig_adapters._settle_ig_main(None, analysis, other, "Lance Stroll", has_plan_photo=True) is other
    found.append(SourcePhoto("yael.jpg", "Yael"))
    assert ig_adapters._settle_ig_main(None, analysis, first, "Lance Stroll", has_plan_photo=True) is first


@pytest.mark.parametrize(
    "subject, person, expected",
    [
        ("Lance Stroll and Yael", "Lance Stroll", True),
        ("Hamilton & Leclerc", "Charles Leclerc", True),
        ("Lance Stroll", "Lance Stroll", False),
        ("Lando Norris and Yael", "Lance Stroll", False),
    ],
)
def test_joined_names_are_recognised(subject, person, expected):
    assert ig_adapters._names_several(subject, person) is expected
