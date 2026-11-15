from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.config import get_settings
from app.models.facebook_photo_ideas import FacebookPhotoIdea
from app.models.facebook_photo_sources import FacebookPhotoSource
from app.models.gallery import GalleryImage
from app.models.publish_jobs import AIProvider, ContentType, PublishJob, PublishJobStatus
from app.models.target_fanpages import PublishMode, TargetFanpage
from app.services.ai_caption import build_caption_prompt
from app.services.facebook_photo_source import (
    FacebookPhotoCandidate,
    _DownloadedPhoto,
    _photo_fields,
    build_idea_from_candidate,
)
from app.services.fb_source_format import is_direct_photo
from app.tasks import design_renderer
from app.tasks.design_renderer import render_facebook_photo
from app.tasks.facebook_photo import _consume_one


@pytest.fixture(autouse=True)
def no_group_jobs(monkeypatch):
    monkeypatch.setattr("app.services.fb_share.group_jobs.is_group_only", lambda *args: False)


@pytest.fixture
def mock_builder_env(tmp_path, monkeypatch):
    """Setup mock environment for build_idea_from_candidate tests."""
    monkeypatch.setattr(get_settings(), "storage_base_path", str(tmp_path))
    monkeypatch.setattr("app.services.facebook_photo_source._seen_fbids", lambda db, fid: set())

    photo_path = tmp_path / "temp_download.jpg"
    photo_path.write_bytes(b"dummy image bytes")

    item = _DownloadedPhoto(
        source_url="https://facebook.com/photo.jpg",
        local_path=str(photo_path),
        filename="temp_download.jpg",
        width=1000,
        height=1000,
    )
    monkeypatch.setattr("app.services.facebook_photo_source._download_photo", lambda *args, **kwargs: item)

    mock_db = MagicMock()
    added_objects = []

    def fake_add(obj):
        added_objects.append(obj)
        if hasattr(obj, "id") and getattr(obj, "id", None) is None:
            obj.id = len(added_objects)

    mock_db.add.side_effect = fake_add

    candidate = FacebookPhotoCandidate(fbid="12345", image_url="https://facebook.com/photo.jpg", alt_text=None)
    fanpage = TargetFanpage(
        id=1,
        name="GP Racing",
        mode2_gallery_niches=["motorsport"],
        facebook_photo_topic_filter=None,
    )

    return SimpleNamespace(
        db=mock_db,
        added=added_objects,
        candidate=candidate,
        fanpage=fanpage,
        item=item,
        tmp_path=tmp_path,
    )


# Case 1: Source format repost, classifier returns type other, on_topic True, describe returns dict
def test_repost_plain_photo_creates_photo_idea(mock_builder_env, monkeypatch):
    env = mock_builder_env
    source = FacebookPhotoSource(id=10, format="repost", chatgpt_edit_prompt=None)
    env.db.query(FacebookPhotoSource).filter_by(id=10).first.return_value = source

    monkeypatch.setattr(
        "app.services.facebook_content_classifier.classify_facebook_photo",
        lambda *args, **kwargs: {"type": "other", "on_topic": True},
    )

    mock_describe = MagicMock(
        return_value={
            "description": "A rider stands on a red Ducati.",
            "people": [{"name": "Carl Fogarty", "confidence": 0.9}, {"name": "X", "confidence": 0.5}],
            "visible_text": "",
            "is_meme": False,
        }
    )
    monkeypatch.setattr("app.services.caption_grounding.describe_image_for_caption", mock_describe)

    idea = build_idea_from_candidate(env.db, env.fanpage, env.candidate, source_id=10)

    assert idea is not None
    assert idea.category == "photo"
    assert idea.design_title == "A rider stands on a red Ducati."
    assert idea.design_subtitle == "Carl Fogarty"
    assert idea.design_caption is None
    # Seen marker exists
    assert any(isinstance(o, GalleryImage) and env.candidate.fbid in (o.keyword or "") for o in env.added)
    # image_local_path file exists
    assert idea.image_local_path and Path(idea.image_local_path).is_file()
    mock_describe.assert_called_once()


# Case 2: Source format None (follow), type other -> no idea, marker recorded, describe NOT called
def test_follow_plain_photo_rejected_without_describe(mock_builder_env, monkeypatch):
    env = mock_builder_env
    source = FacebookPhotoSource(id=10, format=None, chatgpt_edit_prompt=None)
    env.db.query(FacebookPhotoSource).filter_by(id=10).first.return_value = source

    monkeypatch.setattr(
        "app.services.facebook_content_classifier.classify_facebook_photo",
        lambda *args, **kwargs: {"type": "other", "on_topic": True},
    )

    mock_describe = MagicMock()
    monkeypatch.setattr("app.services.caption_grounding.describe_image_for_caption", mock_describe)

    idea = build_idea_from_candidate(env.db, env.fanpage, env.candidate, source_id=10)

    assert idea is None
    # Seen marker recorded
    assert any(isinstance(o, GalleryImage) and env.candidate.fbid in (o.keyword or "") for o in env.added)
    mock_describe.assert_not_called()


# Case 3: repost, type other, describe returns None -> no idea, NO marker (photo stays unseen)
def test_repost_plain_photo_describe_failed_stays_unseen(mock_builder_env, monkeypatch):
    env = mock_builder_env
    source = FacebookPhotoSource(id=10, format="repost", chatgpt_edit_prompt=None)
    env.db.query(FacebookPhotoSource).filter_by(id=10).first.return_value = source

    monkeypatch.setattr(
        "app.services.facebook_content_classifier.classify_facebook_photo",
        lambda *args, **kwargs: {"type": "other", "on_topic": True},
    )

    mock_describe = MagicMock(return_value=None)
    monkeypatch.setattr("app.services.caption_grounding.describe_image_for_caption", mock_describe)

    idea = build_idea_from_candidate(env.db, env.fanpage, env.candidate, source_id=10)

    assert idea is None
    # NO marker recorded
    assert not any(isinstance(o, GalleryImage) for o in env.added)
    mock_describe.assert_called_once()


# Case 4: repost, type other, on_topic False -> no idea, describe NOT called
def test_repost_plain_photo_off_topic_rejected(mock_builder_env, monkeypatch):
    env = mock_builder_env
    source = FacebookPhotoSource(id=10, format="repost", chatgpt_edit_prompt=None)
    env.db.query(FacebookPhotoSource).filter_by(id=10).first.return_value = source

    monkeypatch.setattr(
        "app.services.facebook_content_classifier.classify_facebook_photo",
        lambda *args, **kwargs: {"type": "other", "on_topic": False},
    )

    mock_describe = MagicMock()
    monkeypatch.setattr("app.services.caption_grounding.describe_image_for_caption", mock_describe)

    idea = build_idea_from_candidate(env.db, env.fanpage, env.candidate, source_id=10)

    assert idea is None
    mock_describe.assert_not_called()
    # Seen marker recorded for off-topic
    assert any(isinstance(o, GalleryImage) and env.candidate.fbid in (o.keyword or "") for o in env.added)


# Case 5: repost, type news with a headline -> news idea as today, describe NOT called
def test_repost_news_idea_unchanged(mock_builder_env, monkeypatch):
    env = mock_builder_env
    source = FacebookPhotoSource(id=10, format="repost", chatgpt_edit_prompt=None)
    env.db.query(FacebookPhotoSource).filter_by(id=10).first.return_value = source

    monkeypatch.setattr(
        "app.services.facebook_content_classifier.classify_facebook_photo",
        lambda *args, **kwargs: {"type": "news", "headline": "Breaking headline", "on_topic": True},
    )
    monkeypatch.setattr(
        "app.services.facebook_photo_source._localize_title",
        lambda ctype, text, fp: text,
    )

    mock_describe = MagicMock()
    monkeypatch.setattr("app.services.caption_grounding.describe_image_for_caption", mock_describe)

    idea = build_idea_from_candidate(env.db, env.fanpage, env.candidate, source_id=10)

    assert idea is not None
    assert idea.category == "news"
    assert idea.design_title == "Breaking headline"
    mock_describe.assert_not_called()


# Case 6: chatgpt with chatgpt_edit_prompt="Make it brighter" -> photo idea; chatgpt with empty prompt -> no idea
def test_chatgpt_source_with_prompt_creates_photo_idea_and_empty_prompt_skips(mock_builder_env, monkeypatch):
    env = mock_builder_env

    monkeypatch.setattr(
        "app.services.facebook_content_classifier.classify_facebook_photo",
        lambda *args, **kwargs: {"type": "other", "on_topic": True},
    )
    mock_describe = MagicMock(
        return_value={
            "description": "Bike on a straight.",
            "people": [],
            "visible_text": "",
            "is_meme": False,
        }
    )
    monkeypatch.setattr("app.services.caption_grounding.describe_image_for_caption", mock_describe)

    # 6a: chatgpt with prompt
    source_with_prompt = FacebookPhotoSource(id=11, format="chatgpt", chatgpt_edit_prompt="Make it brighter")
    env.db.query(FacebookPhotoSource).filter_by(id=11).first.return_value = source_with_prompt

    idea = build_idea_from_candidate(env.db, env.fanpage, env.candidate, source_id=11)
    assert idea is not None
    assert idea.category == "photo"
    assert idea.design_title == "Bike on a straight."

    # 6b: chatgpt with empty prompt
    env.added.clear()
    photo_path2 = env.tmp_path / "temp_download_2.jpg"
    photo_path2.write_bytes(b"dummy image bytes 2")
    item2 = _DownloadedPhoto(
        source_url="https://facebook.com/photo2.jpg",
        local_path=str(photo_path2),
        filename="temp_download_2.jpg",
        width=1000,
        height=1000,
    )
    monkeypatch.setattr("app.services.facebook_photo_source._download_photo", lambda *args, **kwargs: item2)
    candidate2 = FacebookPhotoCandidate(fbid="67890", image_url="https://facebook.com/photo2.jpg", alt_text=None)

    source_empty = FacebookPhotoSource(id=12, format="chatgpt", chatgpt_edit_prompt="")
    env.db.query(FacebookPhotoSource).filter_by(id=12).first.return_value = source_empty
    mock_describe.reset_mock()

    idea2 = build_idea_from_candidate(env.db, env.fanpage, candidate2, source_id=12)
    assert idea2 is None
    mock_describe.assert_not_called()


# Case 7: is_direct_photo unit cases
def test_is_direct_photo_unit_cases():
    assert is_direct_photo(FacebookPhotoSource(format="repost")) is True
    assert is_direct_photo(FacebookPhotoSource(format="chatgpt", chatgpt_edit_prompt="Make it brighter")) is True
    assert is_direct_photo(FacebookPhotoSource(format="chatgpt", chatgpt_edit_prompt="")) is False
    assert is_direct_photo(FacebookPhotoSource(format="chatgpt", chatgpt_edit_prompt="   ")) is False
    assert is_direct_photo(FacebookPhotoSource(format="chatgpt", chatgpt_edit_prompt=None)) is False
    assert is_direct_photo(FacebookPhotoSource(format="follow")) is False
    assert is_direct_photo(FacebookPhotoSource(format="template")) is False
    assert is_direct_photo(FacebookPhotoSource(format=None)) is False
    assert is_direct_photo(None) is False


# Case 8: _photo_fields unit cases
def test_photo_fields_unit_cases():
    assert _photo_fields(None) is None
    assert _photo_fields({}) is None
    assert _photo_fields({"description": ""}) is None
    assert _photo_fields({"description": "   "}) is None

    # People as plain strings kept
    res = _photo_fields({
        "description": "Rider on podium.",
        "people": ["Carl Fogarty", "Troy Corser"],
        "visible_text": "WorldSBK",
    })
    assert res == {
        "design_title": "Rider on podium.",
        "design_subtitle": "Carl Fogarty, Troy Corser",
        "design_caption": "WorldSBK",
    }

    # People with dicts and confidence filtering
    res2 = _photo_fields({
        "description": "Rider on track.",
        "people": [{"name": "Carl Fogarty", "confidence": 0.85}, {"name": "Unknown", "confidence": 0.6}],
        "visible_text": "",
    })
    assert res2 == {
        "design_title": "Rider on track.",
        "design_subtitle": "Carl Fogarty",
        "design_caption": None,
    }


# Case 9: _consume_one with a pending photo idea
def test_consume_one_photo_idea(monkeypatch):
    fanpage = TargetFanpage(id=1, name="GP Racing", facebook_photo_publish_mode=PublishMode.manual_review)
    idea = FacebookPhotoIdea(
        id=42,
        fanpage_id=1,
        source_id=10,
        gallery_image_id=99,
        category="photo",
        design_title="A rider stands on a red Ducati.",
        design_subtitle="Carl Fogarty",
        design_caption="Ducati Corse",
        status="pending",
    )

    mock_db = MagicMock()
    added_jobs = []
    mock_db.add.side_effect = lambda obj: added_jobs.append(obj)
    mock_db.query(FacebookPhotoIdea).filter.return_value.order_by.return_value.first.return_value = idea

    monkeypatch.setattr("app.services.ai_caption.generate_caption", lambda prompt: ("A generated caption", "gemini"))

    spy_build_prompt = MagicMock(wraps=build_caption_prompt)
    monkeypatch.setattr("app.services.ai_caption.build_caption_prompt", spy_build_prompt)

    success = _consume_one(mock_db, fanpage)

    assert success is True
    spy_build_prompt.assert_called_once()
    _, kwargs = spy_build_prompt.call_args
    img_desc = kwargs.get("image_description")
    assert img_desc is not None
    assert img_desc["description"] == idea.design_title
    assert img_desc["people"] == ["Carl Fogarty"]

    assert len(added_jobs) == 1
    job = added_jobs[0]
    assert job.design_template_id is None
    assert job.design_subtitle is None
    assert job.design_caption is None
    assert job.design_title == idea.design_title
    assert idea.status == "used"


# Case 10: render_facebook_photo guard for plain photo
def test_render_facebook_photo_plain_photo_guard(tmp_path, monkeypatch):
    monkeypatch.setattr(get_settings(), "storage_base_path", str(tmp_path))
    monkeypatch.setattr(design_renderer, "_release_queued_lock", MagicMock())

    mock_resolve_template = MagicMock()
    monkeypatch.setattr("app.services.design_images.resolve_template", mock_resolve_template)

    fanpage = TargetFanpage(id=1, name="GP Racing", facebook_photo_publish_mode=PublishMode.manual_review)
    job = PublishJob(
        id=901,
        fanpage_id=1,
        source_gallery_image_id=10,
        status=PublishJobStatus.pending_design,
        content_type=ContentType.facebook_recreate,
    )
    idea = FacebookPhotoIdea(
        id=3,
        fanpage_id=1,
        source_id=2,
        gallery_image_id=10,
        category="photo",
        image_local_path=str(tmp_path / "missing_file.jpg"),
    )

    db = MagicMock()

    def mock_query(model):
        m = MagicMock()
        if model == PublishJob:
            m.filter.return_value.update.return_value = 1
            m.filter_by.return_value.first.return_value = job
        elif model == TargetFanpage:
            m.filter_by.return_value.first.return_value = fanpage
        elif model == FacebookPhotoIdea:
            m.filter_by.return_value.order_by.return_value.first.return_value = idea
        elif model == FacebookPhotoSource:
            m.filter_by.return_value.first.return_value = source
        else:
            m.filter_by.return_value.first.return_value = None
        return m

    db.query.side_effect = mock_query
    monkeypatch.setattr(design_renderer, "SessionLocal", lambda: db)

    # 10a: photo idea with follow source -> last_error == "plain photo needs a repost or ChatGPT-edit source"
    source = FacebookPhotoSource(id=2, format="follow", chatgpt_edit_prompt=None)
    render_facebook_photo(job.id)

    assert job.status == PublishJobStatus.pending_design
    assert job.last_error == "plain photo needs a repost or ChatGPT-edit source"
    mock_resolve_template.assert_not_called()

    # 10b: photo idea with repost source but missing original file -> last_error == "original photo missing"
    source = FacebookPhotoSource(id=2, format="repost", chatgpt_edit_prompt=None)
    render_facebook_photo(job.id)

    assert job.status == PublishJobStatus.pending_design
    assert job.last_error == "original photo missing"
    mock_resolve_template.assert_not_called()
