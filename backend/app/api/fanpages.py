import io
import threading
import uuid
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, HTTPException, status, UploadFile, File, Body
from pydantic import BaseModel, Field
from sqlalchemy.orm import joinedload

from app.api.deps import CurrentUser, DB
from app.config import get_settings
from app.schemas.fanpage import (
    FanpageOut, FanpageDetailOut, FanpageUpdate,
    FanpageSourceAdd, PreviewCaptionRequest, PreviewCaptionResponse,
    FanpageNewsSourceAdd, NewsSourceRef,
    PreviewNewsCopyRequest, PreviewNewsCopyResponse,
    FanpageSourceRecreateUpdate, FanpageSourceTriggerUpdate,
    DiscussionTopicAdd, DiscussionTopicUpdate,
    DiscussionContentIdeaUpdate, DiscussionContentIdeaCreate, DiscussionContentIdeaRef,
    PinterestSourceAdd, PinterestSourceUpdate, PinterestContentIdeaUpdate,
    FacebookPhotoSourceAdd, FacebookPhotoSourceUpdate, FacebookPhotoIdeaUpdate,
)

router = APIRouter(prefix="/fanpages", tags=["fanpages"])

# Mode 5 content-ideas queue can grow to hundreds/month — pages of this size
# keep both the fanpage-detail hydration and the dedicated list endpoint cheap.
_IDEAS_PAGE_SIZE = 50


@router.get("", response_model=list[FanpageOut])
def list_fanpages(db: DB, _: CurrentUser):
    from app.models.target_fanpages import TargetFanpage
    from app.services.fb_share.lanes import lane_fanpage_ids
    return db.query(TargetFanpage).filter(TargetFanpage.id.notin_(lane_fanpage_ids())).order_by(TargetFanpage.name).all()


@router.get("/{fanpage_id}", response_model=FanpageDetailOut)
def get_fanpage(fanpage_id: int, db: DB, _: CurrentUser):
    from app.models.target_fanpages import TargetFanpage
    from app.models.fanpage_sources import FanpageSource
    from app.models.ig_sources import IGSource

    fp = db.query(TargetFanpage).filter_by(id=fanpage_id).first()
    if not fp:
        raise HTTPException(status_code=404, detail="Fanpage not found")

    links = db.query(FanpageSource).filter_by(fanpage_id=fanpage_id, is_active=True).all()
    source_ids = [l.ig_source_id for l in links]
    recreate_by_source = {l.ig_source_id: l.ig_recreate_enabled for l in links}
    override_by_source = {l.ig_source_id: l.visual_engine_override for l in links}
    edit_prompt_by_source = {l.ig_source_id: l.chatgpt_edit_prompt for l in links}
    min_likes_by_source = {l.ig_source_id: l.minimum_likes for l in links}
    trigger_by_source = {l.ig_source_id: l.trigger for l in links}
    sources = db.query(IGSource).filter(IGSource.id.in_(source_ids)).all() if source_ids else []

    from app.schemas.fanpage import IGSourceRef
    from app.services.ig_mode import format_from_source
    out = FanpageDetailOut.model_validate(fp)
    out.ig_sources = [
        IGSourceRef(
            id=s.id,
            ig_username=s.ig_username,
            album_image_indices=s.album_image_indices or [1],
            ig_recreate_enabled=recreate_by_source.get(s.id),
            visual_engine_override=override_by_source.get(s.id),
            chatgpt_edit_prompt=edit_prompt_by_source.get(s.id),
            minimum_likes=min_likes_by_source.get(s.id),
            format=format_from_source(recreate_by_source.get(s.id), override_by_source.get(s.id)),
            trigger=trigger_by_source.get(s.id, "every_post"),
            caption_tone=s.caption_tone,
            caption_language=s.caption_language,
            caption_max_length=s.caption_max_length,
            caption_hashtag_count=s.caption_hashtag_count,
            caption_cta_text=s.caption_cta_text,
            caption_custom_prompt=s.caption_custom_prompt,
        )
        for s in sources
    ]
    out.ig_source_usernames = [s.ig_username for s in sources]

    from app.models.fanpage_news_sources import FanpageNewsSource
    from app.models.news_sources import NewsSource
    news_links = db.query(FanpageNewsSource).filter_by(fanpage_id=fanpage_id, is_active=True).all()
    news_ids = [l.news_source_id for l in news_links]
    news = db.query(NewsSource).filter(NewsSource.id.in_(news_ids)).all() if news_ids else []
    out.news_sources = [
        NewsSourceRef(id=n.id, name=n.name, category_url=n.category_url) for n in news
    ]

    from app.models.discussion_topics import DiscussionTopic
    from app.schemas.fanpage import DiscussionTopicRef
    topics = (
        db.query(DiscussionTopic)
        .filter_by(fanpage_id=fanpage_id)
        .order_by(DiscussionTopic.id.asc())
        .all()
    )
    out.discussion_topics = [DiscussionTopicRef.model_validate(t) for t in topics]

    from app.models.discussion_content_ideas import DiscussionContentIdea
    from app.schemas.fanpage import DiscussionContentIdeaRef
    # First page only, same reasoning as pinterest_content_ideas below — the
    # UI's Content Ideas Queue section pages through the rest via
    # GET /discussion-content-ideas.
    disc_ideas = (
        db.query(DiscussionContentIdea)
        .filter_by(fanpage_id=fanpage_id, status="pending")
        .order_by(DiscussionContentIdea.created_at.asc())
        .limit(_IDEAS_PAGE_SIZE)
        .all()
    )
    out.discussion_content_ideas = [DiscussionContentIdeaRef.model_validate(i) for i in disc_ideas]

    from app.models.pinterest_sources import PinterestSource
    from app.models.pinterest_content_ideas import PinterestContentIdea
    from app.schemas.fanpage import PinterestSourceRef, PinterestContentIdeaRef
    pin_sources = (
        db.query(PinterestSource)
        .filter_by(fanpage_id=fanpage_id)
        .order_by(PinterestSource.id.asc())
        .all()
    )
    out.pinterest_sources = [PinterestSourceRef.model_validate(s) for s in pin_sources]
    # First page only (oldest-pending-first, matching FIFO consumption order)
    # — a fanpage can accumulate hundreds of ideas/month, so the full queue
    # is NOT hydrated here; the UI's "Content Ideas Queue" section pages
    # through the rest via GET /pinterest-content-ideas.
    ideas = (
        db.query(PinterestContentIdea)
        .filter_by(fanpage_id=fanpage_id, status="pending")
        .order_by(PinterestContentIdea.created_at.asc())
        .limit(_IDEAS_PAGE_SIZE)
        .all()
    )
    out.pinterest_content_ideas = [PinterestContentIdeaRef.model_validate(i) for i in ideas]

    from app.models.facebook_photo_sources import FacebookPhotoSource
    from app.models.facebook_photo_ideas import FacebookPhotoIdea
    from app.schemas.fanpage import FacebookPhotoSourceRef, FacebookPhotoIdeaRef
    fb_photo_sources = (
        db.query(FacebookPhotoSource)
        .filter_by(fanpage_id=fanpage_id)
        .order_by(FacebookPhotoSource.id.asc())
        .all()
    )
    out.facebook_photo_sources = [FacebookPhotoSourceRef.model_validate(s) for s in fb_photo_sources]
    # First page only, same reasoning as pinterest_content_ideas above — the
    # UI's Content Ideas Queue section pages through the rest via
    # GET /facebook-photo-ideas.
    fb_photo_ideas = (
        db.query(FacebookPhotoIdea)
        .filter_by(fanpage_id=fanpage_id, status="pending")
        .order_by(FacebookPhotoIdea.created_at.asc())
        .limit(_IDEAS_PAGE_SIZE)
        .all()
    )
    out.facebook_photo_ideas = [FacebookPhotoIdeaRef.model_validate(i) for i in fb_photo_ideas]

    # Mode 7 sources only — its clip-idea queue and video list are paged via
    # api/yt_clips.py (GET /fanpages/{id}/yt-clip-ideas, /yt-videos).
    from app.models.yt_clip_sources import YtClipSource
    from app.schemas.fanpage import YtClipSourceRef
    yt_sources = db.query(YtClipSource).filter_by(fanpage_id=fanpage_id).order_by(YtClipSource.id.asc()).all()
    out.yt_clip_sources = [YtClipSourceRef.model_validate(s) for s in yt_sources]
    return out


@router.put("/{fanpage_id}", response_model=FanpageOut)
def update_fanpage(fanpage_id: int, body: FanpageUpdate, db: DB, _: CurrentUser):
    from app.models.target_fanpages import TargetFanpage
    from app.services.ig_mode import apply_ig_mode

    dump = body.model_dump(exclude_unset=True)
    updates_clip_duration = "yt_clip_min_s" in dump or "yt_clip_max_s" in dump
    fanpage_query = db.query(TargetFanpage).filter_by(id=fanpage_id)
    if updates_clip_duration:
        fanpage_query = fanpage_query.with_for_update()
    fp = fanpage_query.first()
    if not fp:
        raise HTTPException(status_code=404, detail="Fanpage not found")

    if updates_clip_duration:
        minimum = dump.get("yt_clip_min_s", fp.yt_clip_min_s)
        maximum = dump.get("yt_clip_max_s", fp.yt_clip_max_s)
        if minimum > maximum:
            raise HTTPException(status_code=422, detail="Minimum YouTube clip length must be at or below the maximum.")

    mode = dump.pop("ig_mode", None)
    if mode is not None:
        apply_ig_mode(fp, mode)

    for field, value in dump.items():
        setattr(fp, field, value)

    if "template_style" in dump and dump["template_style"] is not None:
        from app.services.template_styles import CATEGORIES, style_template_ids

        ids = style_template_ids(db, dump["template_style"])
        for cat in CATEGORIES:
            key = f"default_{cat}_template_id"
            if key not in dump and ids.get(cat) is not None:
                setattr(fp, key, ids[cat])

    if fp.ai_video_templates is not None:
        fp.ai_video_template = fp.ai_video_templates[0] if fp.ai_video_templates else None

    # A brand's look (templates, colours, captions, logo) is shared with its Group Share lane.
    from app.services.fb_share.lanes import get_lane_id, sync_lane_from_brand
    lane_id = get_lane_id(db, fp.id)
    lane = db.get(TargetFanpage, lane_id) if lane_id is not None else None
    if lane is not None:
        sync_lane_from_brand(db, fp, lane)

    db.commit()
    db.refresh(fp)
    return fp


@router.post("/{fanpage_id}/sources", status_code=status.HTTP_201_CREATED)
def add_ig_source(fanpage_id: int, body: FanpageSourceAdd, db: DB, _: CurrentUser):
    """Add an IG username as a source for a fanpage. Auto-creates IGSource if new."""
    from app.models.target_fanpages import TargetFanpage
    from app.models.ig_sources import IGSource
    from app.models.fanpage_sources import FanpageSource

    fp = db.query(TargetFanpage).filter_by(id=fanpage_id).first()
    if not fp:
        raise HTTPException(status_code=404, detail="Fanpage not found")

    username = body.ig_username.lstrip("@").lower()

    # Upsert IGSource
    source = db.query(IGSource).filter_by(ig_username=username).first()
    if not source:
        source = IGSource(
            ig_username=username,
            is_active=True,
        )
        db.add(source)
        db.flush()

    # Upsert FanpageSource link
    link = db.query(FanpageSource).filter_by(fanpage_id=fanpage_id, ig_source_id=source.id).first()
    if link:
        link.is_active = True
    else:
        link = FanpageSource(fanpage_id=fanpage_id, ig_source_id=source.id, is_active=True)
        db.add(link)

    db.commit()
    return {"ok": True, "ig_source_id": source.id, "ig_username": source.ig_username}


@router.put("/{fanpage_id}/sources/{ig_source_id}/recreate")
def set_source_recreate_override(fanpage_id: int, ig_source_id: int, body: FanpageSourceRecreateUpdate, db: DB, _: CurrentUser):
    """Set (or clear, with null) this source's override of Mode-3 ig_recreate
    for this fanpage — null inherits the fanpage's blanket setting."""
    from app.models.fanpage_sources import FanpageSource
    from app.services.ig_mode import format_from_source, source_from_format

    link = db.query(FanpageSource).filter_by(fanpage_id=fanpage_id, ig_source_id=ig_source_id).first()
    if not link:
        raise HTTPException(status_code=404, detail="Source link not found")

    if body.format is not None:
        try:
            recreate_enabled, engine_override = source_from_format(body.format)
        except ValueError as err:
            raise HTTPException(status_code=422, detail=str(err))
        link.ig_recreate_enabled = recreate_enabled
        link.visual_engine_override = engine_override
    elif body.model_fields_set & {"ig_recreate_enabled", "visual_engine_override", "format"}:
        link.ig_recreate_enabled = body.ig_recreate_enabled
        if body.visual_engine_override is not None:
            link.visual_engine_override = body.visual_engine_override
        elif body.ig_recreate_enabled is False or body.ig_recreate_enabled is None:
            link.visual_engine_override = None

    if "chatgpt_edit_prompt" in body.model_fields_set:
        link.chatgpt_edit_prompt = body.chatgpt_edit_prompt

    if "minimum_likes" in body.model_fields_set:
        link.minimum_likes = body.minimum_likes

    db.commit()
    fmt = format_from_source(link.ig_recreate_enabled, link.visual_engine_override)
    return {
        "ok": True,
        "ig_recreate_enabled": link.ig_recreate_enabled,
        "visual_engine_override": link.visual_engine_override,
        "format": fmt,
        "chatgpt_edit_prompt": link.chatgpt_edit_prompt,
        "minimum_likes": link.minimum_likes,
    }


@router.put("/{fanpage_id}/sources/{ig_source_id}/trigger")
def set_source_trigger(fanpage_id: int, ig_source_id: int, body: FanpageSourceTriggerUpdate, db: DB, _: CurrentUser):
    from app.models.fanpage_sources import FanpageSource

    link = db.query(FanpageSource).filter_by(fanpage_id=fanpage_id, ig_source_id=ig_source_id).first()
    if not link:
        raise HTTPException(status_code=404, detail="Source link not found")

    link.trigger = body.trigger
    db.commit()
    return {"ok": True, "trigger": link.trigger}


@router.delete("/{fanpage_id}/sources/{ig_source_id}")
def remove_ig_source(fanpage_id: int, ig_source_id: int, db: DB, _: CurrentUser):
    from app.models.fanpage_sources import FanpageSource

    link = db.query(FanpageSource).filter_by(fanpage_id=fanpage_id, ig_source_id=ig_source_id).first()
    if not link:
        raise HTTPException(status_code=404, detail="Source link not found")

    link.is_active = False
    db.commit()
    return {"ok": True}


@router.delete("/{fanpage_id}/sources/by-username/{username}")
def remove_ig_source_by_username(fanpage_id: int, username: str, db: DB, _: CurrentUser):
    from app.models.ig_sources import IGSource
    from app.models.fanpage_sources import FanpageSource

    clean = username.lstrip("@").lower()
    source = db.query(IGSource).filter_by(ig_username=clean).first()
    if not source:
        raise HTTPException(status_code=404, detail="Source not found")

    link = db.query(FanpageSource).filter_by(fanpage_id=fanpage_id, ig_source_id=source.id).first()
    if not link:
        raise HTTPException(status_code=404, detail="Source link not found")

    link.is_active = False
    db.commit()
    return {"ok": True}


@router.post("/{fanpage_id}/news-sources", status_code=status.HTTP_201_CREATED)
def add_news_source_link(fanpage_id: int, body: FanpageNewsSourceAdd, db: DB, _: CurrentUser):
    """Subscribe a fanpage to a news source (Mode 2)."""
    from app.models.target_fanpages import TargetFanpage
    from app.models.news_sources import NewsSource
    from app.models.fanpage_news_sources import FanpageNewsSource

    fp = db.query(TargetFanpage).filter_by(id=fanpage_id).first()
    if not fp:
        raise HTTPException(status_code=404, detail="Fanpage not found")
    source = db.query(NewsSource).filter_by(id=body.news_source_id).first()
    if not source:
        raise HTTPException(status_code=404, detail="News source not found")

    link = db.query(FanpageNewsSource).filter_by(
        fanpage_id=fanpage_id, news_source_id=source.id
    ).first()
    if link:
        link.is_active = True
    else:
        db.add(FanpageNewsSource(fanpage_id=fanpage_id, news_source_id=source.id, is_active=True))

    db.commit()
    return {"ok": True, "news_source_id": source.id, "name": source.name}


@router.delete("/{fanpage_id}/news-sources/{news_source_id}")
def remove_news_source_link(fanpage_id: int, news_source_id: int, db: DB, _: CurrentUser):
    from app.models.fanpage_news_sources import FanpageNewsSource

    link = db.query(FanpageNewsSource).filter_by(
        fanpage_id=fanpage_id, news_source_id=news_source_id
    ).first()
    if not link:
        raise HTTPException(status_code=404, detail="News source link not found")

    link.is_active = False
    db.commit()
    return {"ok": True}


# ── Mode 4: evergreen discussion topics (per fanpage) ──

@router.post("/{fanpage_id}/discussion-topics", status_code=status.HTTP_201_CREATED)
def add_discussion_topic(fanpage_id: int, body: DiscussionTopicAdd, db: DB, _: CurrentUser):
    from app.models.target_fanpages import TargetFanpage
    from app.models.discussion_topics import DiscussionTopic

    fp = db.query(TargetFanpage).filter_by(id=fanpage_id).first()
    if not fp:
        raise HTTPException(status_code=404, detail="Fanpage not found")
    seed = (body.seed_text or "").strip()
    if not seed:
        raise HTTPException(status_code=400, detail="seed_text is required")

    topic = DiscussionTopic(
        fanpage_id=fanpage_id,
        seed_text=seed,
        subject_hint=(body.subject_hint or "").strip() or None,
    )
    db.add(topic)
    db.commit()
    db.refresh(topic)
    from app.schemas.fanpage import DiscussionTopicRef
    return DiscussionTopicRef.model_validate(topic)


@router.put("/{fanpage_id}/discussion-topics/{topic_id}")
def update_discussion_topic(fanpage_id: int, topic_id: int, body: DiscussionTopicUpdate, db: DB, _: CurrentUser):
    from app.models.discussion_topics import DiscussionTopic

    topic = db.query(DiscussionTopic).filter_by(id=topic_id, fanpage_id=fanpage_id).first()
    if not topic:
        raise HTTPException(status_code=404, detail="Topic not found")

    data = body.model_dump(exclude_unset=True)
    if "seed_text" in data and data["seed_text"] is not None:
        data["seed_text"] = data["seed_text"].strip()
    if "subject_hint" in data:
        data["subject_hint"] = (data["subject_hint"] or "").strip() or None
    for field, value in data.items():
        setattr(topic, field, value)
    db.commit()
    db.refresh(topic)
    from app.schemas.fanpage import DiscussionTopicRef
    return DiscussionTopicRef.model_validate(topic)


@router.delete("/{fanpage_id}/discussion-topics/{topic_id}")
def delete_discussion_topic(fanpage_id: int, topic_id: int, db: DB, _: CurrentUser):
    from app.models.discussion_topics import DiscussionTopic

    topic = db.query(DiscussionTopic).filter_by(id=topic_id, fanpage_id=fanpage_id).first()
    if not topic:
        raise HTTPException(status_code=404, detail="Topic not found")
    db.delete(topic)
    db.commit()
    return {"ok": True}


@router.get("/{fanpage_id}/discussion-content-ideas")
def list_discussion_content_ideas(fanpage_id: int, db: DB, _: CurrentUser, status: str = "pending", offset: int = 0):
    """Paginated queue listing (oldest-first, matching FIFO consumption
    order) — same pattern as list_pinterest_content_ideas below."""
    from app.models.discussion_content_ideas import DiscussionContentIdea
    from app.schemas.fanpage import DiscussionContentIdeaRef

    rows = (
        db.query(DiscussionContentIdea)
        .filter_by(fanpage_id=fanpage_id, status=status)
        .order_by(DiscussionContentIdea.created_at.asc())
        .offset(offset)
        .limit(_IDEAS_PAGE_SIZE)
        .all()
    )
    return {
        "items": [DiscussionContentIdeaRef.model_validate(i) for i in rows],
        "has_more": len(rows) == _IDEAS_PAGE_SIZE,
    }


@router.post("/{fanpage_id}/discussion-content-ideas", status_code=status.HTTP_201_CREATED)
def create_discussion_content_idea(fanpage_id: int, body: DiscussionContentIdeaCreate, db: DB, _: CurrentUser):
    """Manually seed the idea queue with a user-typed title/topic — AI drafts
    the actual question/label/caption synchronously (the same
    generate_discussion_copy call the evergreen tier uses), landing in the
    queue for review like any other idea. No Mode 5 equivalent exists —
    Pinterest ideas are always photo/AI-sourced, never manually typed."""
    from app.models.target_fanpages import TargetFanpage
    from app.models.discussion_content_ideas import DiscussionContentIdea
    from app.schemas.fanpage import DiscussionContentIdeaRef
    from app.services.news_copywriter import generate_discussion_copy

    fanpage = db.query(TargetFanpage).filter_by(id=fanpage_id).first()
    if not fanpage:
        raise HTTPException(status_code=404, detail="Fanpage not found")

    seed_text = body.seed_text.strip()
    if not seed_text:
        raise HTTPException(status_code=400, detail="seed_text is required")

    try:
        copy = generate_discussion_copy(fanpage, seed_text=seed_text, subject_hint=body.subject_hint)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"AI copywriting failed: {exc}")

    # An explicit label override is a one-off request for THIS idea, not a
    # fanpage-wide constraint — applied post-generation rather than steering
    # the prompt, since any phrasing mismatch is easily fixed by the user
    # editing the drafted question right here in the review queue.
    label = copy.label
    override = (body.label or "").strip().upper()
    if override in ("DISCUSSION", "HOT TAKE"):
        label = override

    idea = DiscussionContentIdea(
        fanpage_id=fanpage_id,
        label=label,
        question=copy.question,
        subject_name=copy.subject_name,
        caption=copy.caption,
        source_type="manual",
        status="pending",
    )
    db.add(idea)
    db.commit()
    db.refresh(idea)
    return DiscussionContentIdeaRef.model_validate(idea)


class DiscussionIdeasDraftRequest(BaseModel):
    count: int = Field(default=5, ge=1, le=10)
    topic_hint: Optional[str] = Field(default=None, max_length=200)


_running_drafts: set[int] = set()
_running_drafts_lock = threading.Lock()


def _acquire_draft_lock(fanpage_id: int):
    try:
        import redis
        settings = get_settings()
        if settings.redis_url:
            r = redis.from_url(settings.redis_url, decode_responses=True)
            key = f"lock:discussion_draft:{fanpage_id}"
            if not r.set(key, "1", nx=True, ex=60):
                return False, r, key
            return True, r, key
    except Exception:
        pass

    with _running_drafts_lock:
        if fanpage_id in _running_drafts:
            return False, None, None
        _running_drafts.add(fanpage_id)
        return True, None, None


def _release_draft_lock(fanpage_id: int, r, key):
    if r and key:
        try:
            r.delete(key)
        except Exception:
            pass
    with _running_drafts_lock:
        _running_drafts.discard(fanpage_id)


@router.post("/{fanpage_id}/discussion-ideas/draft", response_model=list[DiscussionContentIdeaRef])
def draft_discussion_ideas_endpoint(
    fanpage_id: int,
    db: DB,
    _: CurrentUser,
    body: DiscussionIdeasDraftRequest = Body(default_factory=DiscussionIdeasDraftRequest),
):
    """Draft multiple DiscussionContentIdea rows with AI (1..10 ideas), saving them
    as pending ideas in the review queue. Enforces max 1 running draft per brand."""
    from app.models.target_fanpages import TargetFanpage
    from app.models.discussion_content_ideas import DiscussionContentIdea
    from app.schemas.fanpage import DiscussionContentIdeaRef
    from app.services.news_copywriter import draft_discussion_ideas

    fanpage = db.query(TargetFanpage).filter_by(id=fanpage_id).first()
    if not fanpage:
        raise HTTPException(status_code=404, detail="Fanpage not found")

    if not fanpage.discussion_enabled:
        raise HTTPException(status_code=409, detail="Discussion mode is disabled for this brand")

    acquired, r_client, r_key = _acquire_draft_lock(fanpage_id)
    if not acquired:
        raise HTTPException(status_code=429, detail="A draft is already running for this brand")

    try:
        copies = draft_discussion_ideas(
            fanpage,
            count=body.count,
            topic_hint=body.topic_hint.strip() if body.topic_hint else None,
        )
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"AI drafting failed: {exc}")
    finally:
        _release_draft_lock(fanpage_id, r_client, r_key)

    created_ideas = []
    for copy in copies:
        idea = DiscussionContentIdea(
            fanpage_id=fanpage_id,
            label=copy.label,
            question=copy.question,
            subject_name=copy.subject_name,
            caption=copy.caption,
            source_type="ai_draft",
            status="pending",
        )
        db.add(idea)
        created_ideas.append(idea)

    db.commit()
    for idea in created_ideas:
        db.refresh(idea)

    return [DiscussionContentIdeaRef.model_validate(i) for i in created_ideas]



@router.put("/{fanpage_id}/discussion-content-ideas/{idea_id}")
def update_discussion_content_idea(fanpage_id: int, idea_id: int, body: DiscussionContentIdeaUpdate, db: DB, _: CurrentUser):
    """Edit a queued idea's label/question/subject/caption before it's
    consumed into a job."""
    from app.models.discussion_content_ideas import DiscussionContentIdea
    from app.schemas.fanpage import DiscussionContentIdeaRef

    idea = db.query(DiscussionContentIdea).filter_by(id=idea_id, fanpage_id=fanpage_id).first()
    if not idea:
        raise HTTPException(status_code=404, detail="Idea not found")

    data = body.model_dump(exclude_unset=True)
    for field in ("question", "subject_name", "caption"):
        if field in data and data[field] is not None:
            data[field] = data[field].strip()
    if "label" in data and data["label"] is not None:
        label = data["label"].strip().upper()
        data["label"] = label if label in ("DISCUSSION", "HOT TAKE") else idea.label
    for field, value in data.items():
        setattr(idea, field, value)
    db.commit()
    db.refresh(idea)
    return DiscussionContentIdeaRef.model_validate(idea)


@router.delete("/{fanpage_id}/discussion-content-ideas/{idea_id}")
def delete_discussion_content_idea(fanpage_id: int, idea_id: int, db: DB, _: CurrentUser):
    from app.models.discussion_content_ideas import DiscussionContentIdea

    idea = db.query(DiscussionContentIdea).filter_by(id=idea_id, fanpage_id=fanpage_id).first()
    if not idea:
        raise HTTPException(status_code=404, detail="Idea not found")
    db.delete(idea)
    db.commit()
    return {"ok": True}


# ── Mode 5: Pinterest content (per fanpage) ──

@router.post("/{fanpage_id}/pinterest-sources", status_code=status.HTTP_201_CREATED)
def add_pinterest_source(fanpage_id: int, body: PinterestSourceAdd, db: DB, _: CurrentUser):
    from app.models.target_fanpages import TargetFanpage
    from app.models.pinterest_sources import PinterestSource

    fp = db.query(TargetFanpage).filter_by(id=fanpage_id).first()
    if not fp:
        raise HTTPException(status_code=404, detail="Fanpage not found")
    url = (body.source_url or "").strip()
    if not url:
        raise HTTPException(status_code=400, detail="source_url is required")

    source = PinterestSource(
        fanpage_id=fanpage_id,
        source_url=url,
        label=(body.label or "").strip() or None,
    )
    db.add(source)
    db.commit()
    db.refresh(source)
    from app.schemas.fanpage import PinterestSourceRef
    return PinterestSourceRef.model_validate(source)


@router.put("/{fanpage_id}/pinterest-sources/{source_id}")
def update_pinterest_source(fanpage_id: int, source_id: int, body: PinterestSourceUpdate, db: DB, _: CurrentUser):
    from app.models.pinterest_sources import PinterestSource

    source = db.query(PinterestSource).filter_by(id=source_id, fanpage_id=fanpage_id).first()
    if not source:
        raise HTTPException(status_code=404, detail="Source not found")

    data = body.model_dump(exclude_unset=True)
    if "source_url" in data and data["source_url"] is not None:
        data["source_url"] = data["source_url"].strip()
    if "label" in data:
        data["label"] = (data["label"] or "").strip() or None
    for field, value in data.items():
        setattr(source, field, value)
    db.commit()
    db.refresh(source)
    from app.schemas.fanpage import PinterestSourceRef
    return PinterestSourceRef.model_validate(source)


@router.delete("/{fanpage_id}/pinterest-sources/{source_id}")
def delete_pinterest_source(fanpage_id: int, source_id: int, db: DB, _: CurrentUser):
    from app.models.pinterest_sources import PinterestSource

    source = db.query(PinterestSource).filter_by(id=source_id, fanpage_id=fanpage_id).first()
    if not source:
        raise HTTPException(status_code=404, detail="Source not found")
    db.delete(source)
    db.commit()
    return {"ok": True}


@router.get("/{fanpage_id}/pinterest-content-ideas")
def list_pinterest_content_ideas(fanpage_id: int, db: DB, _: CurrentUser, status: str = "pending", offset: int = 0):
    """Paginated queue listing (oldest-first, matching FIFO consumption
    order) — the UI's "Load more" button pages through this instead of the
    fanpage-detail payload, which only hydrates the first page (see
    _IDEAS_PAGE_SIZE)."""
    from app.models.pinterest_content_ideas import PinterestContentIdea
    from app.schemas.fanpage import PinterestContentIdeaRef

    rows = (
        db.query(PinterestContentIdea)
        .filter_by(fanpage_id=fanpage_id, status=status)
        .order_by(PinterestContentIdea.created_at.asc())
        .offset(offset)
        .limit(_IDEAS_PAGE_SIZE)
        .all()
    )
    return {
        "items": [PinterestContentIdeaRef.model_validate(i) for i in rows],
        "has_more": len(rows) == _IDEAS_PAGE_SIZE,
    }


@router.put("/{fanpage_id}/pinterest-content-ideas/{idea_id}")
def update_pinterest_content_idea(fanpage_id: int, idea_id: int, body: PinterestContentIdeaUpdate, db: DB, _: CurrentUser):
    """Edit a queued idea's title/description before it's consumed into a
    job — never re-picks the bound photo."""
    from app.models.pinterest_content_ideas import PinterestContentIdea

    idea = db.query(PinterestContentIdea).filter_by(id=idea_id, fanpage_id=fanpage_id).first()
    if not idea:
        raise HTTPException(status_code=404, detail="Idea not found")

    data = body.model_dump(exclude_unset=True)
    if "title" in data and data["title"] is not None:
        data["title"] = data["title"].strip()
    if "description" in data and data["description"] is not None:
        data["description"] = data["description"].strip()
    for field, value in data.items():
        setattr(idea, field, value)
    db.commit()
    db.refresh(idea)
    from app.schemas.fanpage import PinterestContentIdeaRef
    return PinterestContentIdeaRef.model_validate(idea)


@router.delete("/{fanpage_id}/pinterest-content-ideas/{idea_id}")
def delete_pinterest_content_idea(fanpage_id: int, idea_id: int, db: DB, _: CurrentUser):
    from app.models.pinterest_content_ideas import PinterestContentIdea

    idea = db.query(PinterestContentIdea).filter_by(id=idea_id, fanpage_id=fanpage_id).first()
    if not idea:
        raise HTTPException(status_code=404, detail="Idea not found")
    db.delete(idea)
    db.commit()
    return {"ok": True}


@router.post("/{fanpage_id}/preview-news-copy", response_model=PreviewNewsCopyResponse)
def preview_news_copy(fanpage_id: int, body: PreviewNewsCopyRequest, db: DB, _: CurrentUser):
    """Preview the Mode 2 copywriter output for pasted article text."""
    from types import SimpleNamespace
    from app.models.target_fanpages import TargetFanpage
    from app.services.news_copywriter import generate_news_copy

    fp = db.query(TargetFanpage).filter_by(id=fanpage_id).first()
    if not fp:
        raise HTTPException(status_code=404, detail="Fanpage not found")

    article = SimpleNamespace(
        scraped_title=body.title,
        scraped_content=body.content,
        news_source=SimpleNamespace(name=body.source_name) if body.source_name else None,
    )
    try:
        copy = generate_news_copy(fp, article, force_provider=body.provider)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"AI generation failed: {exc}")

    return PreviewNewsCopyResponse(title=copy.title, caption=copy.caption, provider_used=copy.provider)


@router.post("/{fanpage_id}/preview-caption", response_model=PreviewCaptionResponse)
def preview_caption(fanpage_id: int, body: PreviewCaptionRequest, db: DB, _: CurrentUser):
    from app.models.target_fanpages import TargetFanpage
    from app.services.ai_caption import build_caption_prompt, generate_caption

    fp = db.query(TargetFanpage).filter_by(id=fanpage_id).first()
    if not fp:
        raise HTTPException(status_code=404, detail="Fanpage not found")

    # Preview honours the source's own caption criteria when it exists.
    from app.models.ig_sources import IGSource
    src = db.query(IGSource).filter_by(ig_username=body.source_username.lstrip("@").strip()).first()

    prompt = build_caption_prompt(
        fanpage=fp,
        source_username=body.source_username,
        original_caption=body.original_caption,
        source=src,
    )
    try:
        caption, provider = generate_caption(prompt, force_provider=body.provider)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"AI generation failed: {exc}")

    return PreviewCaptionResponse(caption=caption, provider_used=provider)


@router.post("/{fanpage_id}/watermark-image")
async def upload_watermark_image(fanpage_id: int, db: DB, _: CurrentUser, file: UploadFile = File(...)):
    """Upload a logo watermark for the fanpage's designs (stored as PNG to keep
    transparency). Overrides the text watermark on every rendered design."""
    from PIL import Image
    from app.models.target_fanpages import TargetFanpage

    fp = db.query(TargetFanpage).filter_by(id=fanpage_id).first()
    if not fp:
        raise HTTPException(status_code=404, detail="Fanpage not found")

    raw = await file.read()
    try:
        img = Image.open(io.BytesIO(raw)).convert("RGBA")
    except Exception:
        raise HTTPException(status_code=400, detail="File is not a readable image")

    s = get_settings()
    dest_dir = Path(s.storage_base_path) / "watermarks"
    dest_dir.mkdir(parents=True, exist_ok=True)
    filename = f"fp{fanpage_id}_{uuid.uuid4().hex[:8]}.png"
    img.save(dest_dir / filename, format="PNG")

    fp.watermark_image_url = f"{s.storage_base_url.rstrip('/')}/watermarks/{filename}"
    db.commit()
    return {"watermark_image_url": fp.watermark_image_url}


@router.delete("/{fanpage_id}/watermark-image")
def delete_watermark_image(fanpage_id: int, db: DB, _: CurrentUser):
    """Remove the logo watermark (designs fall back to the text watermark)."""
    from app.models.target_fanpages import TargetFanpage

    fp = db.query(TargetFanpage).filter_by(id=fanpage_id).first()
    if not fp:
        raise HTTPException(status_code=404, detail="Fanpage not found")
    fp.watermark_image_url = None
    db.commit()
    return {"ok": True}


# ── Mode 6: Facebook photo recreate (per fanpage) ──

@router.post("/{fanpage_id}/facebook-photo-sources", status_code=status.HTTP_201_CREATED)
def add_facebook_photo_source(fanpage_id: int, body: FacebookPhotoSourceAdd, db: DB, _: CurrentUser):
    from app.models.target_fanpages import TargetFanpage
    from app.models.facebook_photo_sources import FacebookPhotoSource
    from app.services.fb_source_format import normalize_format

    fp = db.query(TargetFanpage).filter_by(id=fanpage_id).first()
    if not fp:
        raise HTTPException(status_code=404, detail="Fanpage not found")
    url = (body.page_url or "").strip()
    if not url:
        raise HTTPException(status_code=400, detail="page_url is required")

    source = FacebookPhotoSource(
        fanpage_id=fanpage_id,
        page_url=url,
        label=(body.label or "").strip() or None,
        format=normalize_format(body.format),
        minimum_likes=body.minimum_likes,
    )
    db.add(source)
    db.commit()
    db.refresh(source)
    from app.schemas.fanpage import FacebookPhotoSourceRef
    return FacebookPhotoSourceRef.model_validate(source)


@router.put("/{fanpage_id}/facebook-photo-sources/{source_id}")
def update_facebook_photo_source(fanpage_id: int, source_id: int, body: FacebookPhotoSourceUpdate, db: DB, _: CurrentUser):
    from app.models.facebook_photo_sources import FacebookPhotoSource
    from app.services.fb_source_format import normalize_format

    source = db.query(FacebookPhotoSource).filter_by(id=source_id, fanpage_id=fanpage_id).first()
    if not source:
        raise HTTPException(status_code=404, detail="Source not found")

    data = body.model_dump(exclude_unset=True)
    if "format" in data:
        data["format"] = normalize_format(data["format"])
    if "page_url" in data and data["page_url"] is not None:
        data["page_url"] = data["page_url"].strip()
    if "label" in data:
        data["label"] = (data["label"] or "").strip() or None
    for field, value in data.items():
        setattr(source, field, value)
    db.commit()
    db.refresh(source)
    from app.schemas.fanpage import FacebookPhotoSourceRef
    return FacebookPhotoSourceRef.model_validate(source)


@router.delete("/{fanpage_id}/facebook-photo-sources/{source_id}")
def delete_facebook_photo_source(fanpage_id: int, source_id: int, db: DB, _: CurrentUser):
    from app.models.facebook_photo_sources import FacebookPhotoSource

    source = db.query(FacebookPhotoSource).filter_by(id=source_id, fanpage_id=fanpage_id).first()
    if not source:
        raise HTTPException(status_code=404, detail="Source not found")
    db.delete(source)
    db.commit()
    return {"ok": True}


@router.get("/{fanpage_id}/facebook-photo-ideas")
def list_facebook_photo_ideas(fanpage_id: int, db: DB, _: CurrentUser, status: str = "pending", offset: int = 0):
    """Paginated queue listing (oldest-first, matching FIFO consumption
    order) — the UI's "Load more" button pages through this instead of the
    fanpage-detail payload, which only hydrates the first page (see
    _IDEAS_PAGE_SIZE)."""
    from app.models.facebook_photo_ideas import FacebookPhotoIdea
    from app.schemas.fanpage import FacebookPhotoIdeaRef

    rows = (
        db.query(FacebookPhotoIdea)
        .filter_by(fanpage_id=fanpage_id, status=status)
        .order_by(FacebookPhotoIdea.created_at.asc())
        .offset(offset)
        .limit(_IDEAS_PAGE_SIZE)
        .all()
    )
    return {
        "items": [FacebookPhotoIdeaRef.model_validate(i) for i in rows],
        "has_more": len(rows) == _IDEAS_PAGE_SIZE,
    }


@router.put("/{fanpage_id}/facebook-photo-ideas/{idea_id}")
def update_facebook_photo_idea(fanpage_id: int, idea_id: int, body: FacebookPhotoIdeaUpdate, db: DB, _: CurrentUser):
    """Edit a queued idea's text before it's consumed into a job — the edit
    is final (the text was already rewritten at topup; nothing re-rewrites
    or re-classifies it)."""
    from app.models.facebook_photo_ideas import FacebookPhotoIdea

    idea = db.query(FacebookPhotoIdea).filter_by(id=idea_id, fanpage_id=fanpage_id).first()
    if not idea:
        raise HTTPException(status_code=404, detail="Idea not found")

    data = body.model_dump(exclude_unset=True)
    for field in ("design_title", "design_subtitle", "design_caption"):
        if field in data and data[field] is not None:
            data[field] = data[field].strip()
    for field, value in data.items():
        setattr(idea, field, value)
    db.commit()
    db.refresh(idea)
    from app.schemas.fanpage import FacebookPhotoIdeaRef
    return FacebookPhotoIdeaRef.model_validate(idea)


@router.delete("/{fanpage_id}/facebook-photo-ideas/{idea_id}")
def delete_facebook_photo_idea(fanpage_id: int, idea_id: int, db: DB, _: CurrentUser):
    from app.models.facebook_photo_ideas import FacebookPhotoIdea

    idea = db.query(FacebookPhotoIdea).filter_by(id=idea_id, fanpage_id=fanpage_id).first()
    if not idea:
        raise HTTPException(status_code=404, detail="Idea not found")
    db.delete(idea)
    db.commit()
    return {"ok": True}
