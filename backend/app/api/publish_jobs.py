from typing import Optional
from fastapi import APIRouter, File, HTTPException, Query, UploadFile
from pydantic import BaseModel, Field

from app.api.deps import CurrentUser, DB
from app.schemas.publish_job import PublishJobOut, PublishJobCaptionUpdate, RegenerateCaptionRequest

router = APIRouter(prefix="/publish-jobs", tags=["publish-jobs"])


def _enrich_job(job, db) -> PublishJobOut:
    from app.models.posts import Post
    from app.models.target_fanpages import TargetFanpage
    from app.models.ig_sources import IGSource
    from app.models.scraped_articles import ScrapedArticle
    from app.models.news_sources import NewsSource

    post = db.query(Post).filter_by(id=job.post_id).first()
    fanpage = db.query(TargetFanpage).filter_by(id=job.fanpage_id).first()
    ig_source = db.query(IGSource).filter_by(id=post.ig_source_id).first() if post else None
    article = db.query(ScrapedArticle).filter_by(id=job.source_article_id).first() if job.source_article_id else None
    news_source = db.query(NewsSource).filter_by(id=article.news_source_id).first() if article else None

    out = PublishJobOut.model_validate(job)
    out.fanpage_name = fanpage.name if fanpage else None
    out.fanpage_picture_url = fanpage.picture_url if fanpage else None
    out.ig_username = ig_source.ig_username if ig_source else None
    out.image_public_urls = list(post.image_public_urls) if post and post.image_public_urls else []
    out.image_source_urls = list(post.image_source_urls) if post and post.image_source_urls else []
    out.media_type = post.media_type.value if post else None
    out.ig_post_url = post.ig_post_url if post else None
    out.article_url = article.article_url if article else None
    out.article_source_name = news_source.name if news_source else None
    out.design_engine = getattr(job, "design_engine", None)
    out.design_engine_note = getattr(job, "design_engine_note", None)

    # S9: Mode-6 source photo link — prefer verified persisted idea.source_post_url,
    # otherwise extract the final numeric fbid from `facebook_photo:<fanpage_id>:<fbid>`
    # or legacy `facebook_photo:<fbid>`, rejecting malformed markers.
    from app.models.publish_jobs import ContentType as CT
    if job.content_type == CT.facebook_recreate and job.source_gallery_image_id:
        import re
        from urllib.parse import urlparse
        from app.models.facebook_photo_ideas import FacebookPhotoIdea
        from app.models.gallery import GalleryImage
        from app.services.facebook_photo_source import _MARKER_PREFIX, fbid_to_url

        source_url = None
        if job.fanpage_id is not None:
            idea = (
                db.query(FacebookPhotoIdea)
                .filter_by(fanpage_id=job.fanpage_id, gallery_image_id=job.source_gallery_image_id)
                .order_by(FacebookPhotoIdea.created_at.desc(), FacebookPhotoIdea.id.desc())
                .first()
            )
            raw_post_url = idea.source_post_url.strip() if idea and isinstance(idea.source_post_url, str) else ""
            if raw_post_url and not any(ch.isspace() for ch in raw_post_url):
                try:
                    parsed = urlparse(raw_post_url)
                    port = parsed.port
                except ValueError:
                    parsed = None
                    port = None
                netloc = parsed.netloc.lower() if parsed else ""
                host = (parsed.hostname or "").lower() if parsed else ""
                if (
                    parsed
                    and parsed.scheme in {"http", "https"}
                    and parsed.username is None
                    and parsed.password is None
                    and port is None
                    and netloc == host
                    and (host == "facebook.com" or (host.endswith(".facebook.com") and not host.startswith(".")))
                    and (parsed.path.strip("/") or parsed.query)
                ):
                    source_url = raw_post_url

        if source_url is None:
            gi = db.query(GalleryImage).filter_by(id=job.source_gallery_image_id).first()
            if gi and isinstance(gi.keyword, str) and gi.keyword.startswith(_MARKER_PREFIX):
                marker = gi.keyword[len(_MARKER_PREFIX):]
                fbid = None
                if re.fullmatch(r"[0-9]+", marker):
                    fbid = marker
                else:
                    parts = marker.split(":")
                    if len(parts) == 2 and all(re.fullmatch(r"[0-9]+", p) for p in parts):
                        fbid = parts[1]
                source_url = fbid_to_url(fbid)

        out.source_photo_url = source_url

    return out


@router.get("", response_model=list[PublishJobOut])
def list_jobs(
    db: DB,
    _: CurrentUser,
    status: Optional[str] = Query(None),
    fanpage_id: Optional[int] = Query(None),
    limit: int = Query(50, le=200),
    offset: int = Query(0),
    include_group_only: bool = False,
):
    from app.models.publish_jobs import PublishJob, PublishJobStatus

    q = db.query(PublishJob).filter(PublishJob.is_deleted == False)
    if not include_group_only:
        from app.services.fb_share.group_jobs import group_publish_job_ids
        q = q.filter(PublishJob.id.notin_(group_publish_job_ids()))
    if status:
        try:
            q = q.filter(PublishJob.status == PublishJobStatus(status))
        except ValueError:
            raise HTTPException(status_code=400, detail=f"Unknown status: {status}")
    if fanpage_id:
        q = q.filter(PublishJob.fanpage_id == fanpage_id)

    jobs = q.order_by(PublishJob.created_at.desc()).offset(offset).limit(limit).all()
    return [_enrich_job(j, db) for j in jobs]


@router.get("/stats")
def job_stats(
    db: DB,
    _: CurrentUser,
    fanpage_id: Optional[int] = Query(None),
):
    """Summary counts for the History page's fanpage filter: today's/this
    month's/all-time published count and the all-time failure count, scoped
    to one fanpage (or across all fanpages when fanpage_id is omitted)."""
    from datetime import datetime, timezone
    from app.models.publish_jobs import PublishJob, PublishJobStatus

    now = datetime.now(timezone.utc)
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    month_start = today_start.replace(day=1)

    def _count(*filters):
        q = db.query(PublishJob).filter(PublishJob.is_deleted == False, *filters)
        if fanpage_id:
            q = q.filter(PublishJob.fanpage_id == fanpage_id)
        return q.count()

    return {
        "published_today": _count(
            PublishJob.status == PublishJobStatus.published,
            PublishJob.published_at >= today_start,
        ),
        "published_this_month": _count(
            PublishJob.status == PublishJobStatus.published,
            PublishJob.published_at >= month_start,
        ),
        "published_total": _count(PublishJob.status == PublishJobStatus.published),
        "failed_total": _count(PublishJob.status == PublishJobStatus.failed),
    }


@router.get("/{job_id}", response_model=PublishJobOut)
def get_job(job_id: int, db: DB, _: CurrentUser):
    from app.models.publish_jobs import PublishJob

    job = db.query(PublishJob).filter_by(id=job_id).first()
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    return _enrich_job(job, db)


@router.put("/{job_id}/caption", response_model=PublishJobOut)
def update_caption(job_id: int, body: PublishJobCaptionUpdate, db: DB, _: CurrentUser):
    from app.models.publish_jobs import PublishJob

    job = db.query(PublishJob).filter_by(id=job_id).first()
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    job.ai_generated_caption = body.caption
    db.commit()
    db.refresh(job)
    return _enrich_job(job, db)


@router.post("/{job_id}/regenerate-caption", response_model=PublishJobOut)
def regenerate_caption(job_id: int, body: RegenerateCaptionRequest, db: DB, _: CurrentUser):
    from app.models.publish_jobs import PublishJob, PublishJobStatus
    from app.tasks.ai_generator import generate_caption_for_job

    job = db.query(PublishJob).filter_by(id=job_id).first()
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    job.status = PublishJobStatus.pending_caption
    db.commit()

    generate_caption_for_job.delay(job_id, force_provider=body.provider)
    db.refresh(job)
    return _enrich_job(job, db)


@router.post("/{job_id}/publish", response_model=PublishJobOut)
def manual_publish(job_id: int, db: DB, _: CurrentUser):
    from app.models.publish_jobs import PublishJob, PublishJobStatus
    from app.tasks.publisher import publish_job

    job = db.query(PublishJob).filter_by(id=job_id).first()
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    if job.status not in (PublishJobStatus.pending_review, PublishJobStatus.pending_publish, PublishJobStatus.failed):
        raise HTTPException(status_code=400, detail=f"Cannot publish job in status: {job.status}")

    job.status = PublishJobStatus.pending_publish
    db.commit()

    publish_job.delay(job_id)
    db.refresh(job)
    return _enrich_job(job, db)


@router.get("/{job_id}/design-payload")
def get_design_payload(job_id: int, db: DB, _: CurrentUser):
    """Everything the designer page needs to preload a news job."""
    from app.models.publish_jobs import PublishJob, ContentType
    from app.models.target_fanpages import TargetFanpage
    from app.models.scraped_articles import ScrapedArticle
    from app.models.gallery import GalleryImage
    from app.models.design_templates import DesignTemplate
    from app.services.design_images import resolve_template

    job = db.query(PublishJob).filter_by(id=job_id).first()
    if not job or job.content_type not in (ContentType.news_content, ContentType.ig_recreate):
        raise HTTPException(status_code=404, detail="Design job not found")

    fanpage = db.query(TargetFanpage).filter_by(id=job.fanpage_id).first()
    article = db.query(ScrapedArticle).filter_by(id=job.source_article_id).first() if job.source_article_id else None

    # Same cascade as the auto-renderer (design_renderer.render_design): job
    # override → fanpage's default_{category}_template_id → shared category
    # default. The copywriter classifies news_content jobs as "news"/"quote"
    # and pins design_template_id to the matching pool; that template's own
    # category drives the cascade so it survives falling back to a shared
    # default (not just the fanpage's own pinned template).
    job_template = (
        db.query(DesignTemplate).filter_by(id=job.design_template_id).first()
        if job.design_template_id else None
    )
    category = job_template.category if job_template and job_template.category else "news"
    template = resolve_template(db, category, fanpage=fanpage, job_template_id=job.design_template_id)

    # image candidates: fanpage gallery niches only. The article's own
    # scraped_image_url (its og:image/hero photo) is deliberately NOT offered
    # here (removed 2026-08-17) — it's the original publisher's/
    # photographer's photo, not licensed editorial stock, so surfacing it as
    # a one-click option is a real copyright exposure even with a human in
    # the loop. See design_renderer.select_image_for_job's docstring for the
    # matching removal from the automatic pipeline.
    candidates: list[dict] = []
    if fanpage and fanpage.mode2_gallery_niches:
        from sqlalchemy import or_
        from app.services.design_images import niche_keywords

        from app.services.gallery_filters import not_pinterest
        pool = niche_keywords(db, fanpage.mode2_gallery_niches)
        imgs = (
            db.query(GalleryImage)
            .filter(
                # A photo can feature more than one person — also match images
                # tagged with a pool keyword as a secondary (extra) tag.
                or_(GalleryImage.keyword.in_(pool), GalleryImage.extra_keywords.overlap(pool)),
                GalleryImage.is_deleted == False,
                not_pinterest(),
            )
            .order_by(GalleryImage.is_used.asc(), GalleryImage.downloaded_at.desc())
            .limit(24)
            .all()
        )
        candidates = [
            {"public_url": i.public_url, "keyword": i.keyword, "is_used": i.is_used, "width": i.width, "height": i.height}
            for i in imgs
        ]
    # IG-recreate: the recreated design uses the IG post's own image(s)
    if job.content_type == ContentType.ig_recreate and job.post_id:
        from app.models.posts import Post
        post = db.query(Post).filter_by(id=job.post_id).first()
        for u in reversed(list((post.image_public_urls if post else None) or [])):
            candidates.insert(0, {"public_url": u, "keyword": "IG post", "is_used": False, "width": None, "height": None})

    return {
        "job_id": job.id,
        "status": job.status.value,
        "design_title": job.design_title,
        "design_subtitle": job.design_subtitle,
        "design_caption": job.design_caption,
        "caption": job.ai_generated_caption,
        "design_image_url": job.design_image_url,
        "design_engine": job.design_engine,
        "design_engine_note": job.design_engine_note,
        "article_title": article.scraped_title if article else None,
        "article_url": article.article_url if article else None,
        "fanpage_id": job.fanpage_id,
        "fanpage_name": fanpage.name if fanpage else None,
        "template": {
            "id": template.id,
            "name": template.name,
            "canvas_width": template.canvas_width,
            "canvas_height": template.canvas_height,
            "template_json": template.template_json,
            "category": template.category if template else category,
        } if template else None,
        "image_candidates": candidates,
        "design_draft_json": job.design_draft_json,
        "saved_at": job.design_draft_saved_at.isoformat() if job.design_draft_saved_at else None,
        "design_draft_saved_at": job.design_draft_saved_at.isoformat() if job.design_draft_saved_at else None,
    }


class DesignDraftIn(BaseModel):
    draft: dict = Field(..., description="Fabric canvas JSON serialization")


@router.put("/{job_id}/design-draft")
def save_design_draft(job_id: int, body: DesignDraftIn, db: DB, _: CurrentUser):
    """Save an in-progress design draft for a pending_design job."""
    import json
    from datetime import datetime, timezone
    from app.models.publish_jobs import PublishJob, PublishJobStatus

    job = db.query(PublishJob).filter_by(id=job_id).first()
    if not job:
        raise HTTPException(status_code=404, detail="Publish job not found")

    if job.status != PublishJobStatus.pending_design:
        raise HTTPException(
            status_code=409,
            detail=f"Cannot save draft for job in status: {job.status.value}",
        )

    try:
        raw_bytes = json.dumps(body.draft).encode("utf-8")
    except (TypeError, ValueError) as e:
        raise HTTPException(status_code=400, detail=f"Invalid draft JSON: {e}")

    if len(raw_bytes) > 2 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="Draft exceeds maximum allowed size (~2 MB)")

    saved_at = datetime.now(timezone.utc)
    job.design_draft_json = body.draft
    job.design_draft_saved_at = saved_at
    db.commit()

    return {"status": "ok", "saved_at": saved_at.isoformat()}


@router.delete("/{job_id}/design-draft")
def delete_design_draft(job_id: int, db: DB, _: CurrentUser):
    """Discard an in-progress design draft."""
    from app.models.publish_jobs import PublishJob

    job = db.query(PublishJob).filter_by(id=job_id).first()
    if not job:
        raise HTTPException(status_code=404, detail="Publish job not found")

    job.design_draft_json = None
    job.design_draft_saved_at = None
    db.commit()

    return {"status": "ok"}


@router.post("/{job_id}/design-image", response_model=PublishJobOut)
async def upload_design_image(job_id: int, db: DB, _: CurrentUser, file: UploadFile = File(...)):
    """Store an exported design PNG (from the review-mode designer) and move
    the job to pending_publish."""
    import uuid as _uuid
    from pathlib import Path
    from app.config import get_settings
    from app.models.publish_jobs import PublishJob, PublishJobStatus, ContentType
    from app.models.scraped_articles import ScrapedArticle, ArticleStatus

    settings = get_settings()
    job = db.query(PublishJob).filter_by(id=job_id).first()
    if not job or job.content_type not in (ContentType.news_content, ContentType.ig_recreate):
        raise HTTPException(status_code=404, detail="Design job not found")

    data = await file.read()
    if not data:
        raise HTTPException(status_code=400, detail="Empty file")

    designs_dir = Path(settings.storage_base_path) / "designs"
    designs_dir.mkdir(parents=True, exist_ok=True)
    filename = f"job_{job.id}_{_uuid.uuid4().hex[:8]}.png"
    (designs_dir / filename).write_bytes(data)

    job.design_image_path = str(designs_dir / filename)
    job.design_image_url = f"{settings.storage_base_url.rstrip('/')}/designs/{filename}"
    job.design_engine = "template"
    job.design_engine_note = "Designer (manual)"
    job.status = PublishJobStatus.pending_publish
    job.last_error = None
    job.design_draft_json = None
    job.design_draft_saved_at = None

    article = db.query(ScrapedArticle).filter_by(id=job.source_article_id).first() if job.source_article_id else None
    if article:
        article.status = ArticleStatus.designed

    db.commit()

    # Exporting from the designer is the review-mode approval → publish now.
    from app.tasks.publisher import publish_job
    publish_job.delay(job.id)

    db.refresh(job)
    return _enrich_job(job, db)


@router.post("/{job_id}/render-now", response_model=PublishJobOut)
def render_now(job_id: int, db: DB, _: CurrentUser):
    """Manually trigger the headless auto-render for a pending_design job.
    For a Mode 7 clip this is a RE-render: the old MP4 is discarded and the
    clip is rendered again with the fanpage's current settings (crop mode,
    captions, watermark) — the job keeps its own clip range."""
    from app.models.publish_jobs import PublishJob, PublishJobStatus, ContentType
    from app.tasks.design_renderer import render_design

    job = db.query(PublishJob).filter_by(id=job_id).first()
    if job and job.content_type == ContentType.youtube_clip:
        return _rerender_clip(job, db)
    if job and job.content_type == ContentType.ai_video:
        return _rerender_ai_video(job, db)
    if not job or job.content_type != ContentType.news_content:
        raise HTTPException(status_code=404, detail="News job not found")
    if job.status != PublishJobStatus.pending_design:
        raise HTTPException(status_code=400, detail=f"Cannot render job in status: {job.status.value}")
    # A manual re-render must make a new image: drop the edit-once record so neither this job
    # nor its siblings reuse the old one.
    from app.services.ai_image_reuse import forget
    forget(job)
    db.commit()

    from app.models.target_fanpages import TargetFanpage
    from app.services.engine_router import render_queue_for

    fanpage = db.query(TargetFanpage).filter_by(id=job.fanpage_id).first()
    q = render_queue_for(db, fanpage, "news") if fanpage else None
    if q:
        render_design.apply_async(args=[job_id], queue=q)
    else:
        render_design.delay(job_id)
    db.refresh(job)
    return _enrich_job(job, db)


def _rerender_clip(job, db):
    from pathlib import Path
    from app.models.publish_jobs import PublishJobStatus
    from app.tasks.yt_clip_render import render_youtube_clip

    if job.status not in (PublishJobStatus.pending_publish, PublishJobStatus.pending_design, PublishJobStatus.failed):
        raise HTTPException(status_code=400, detail=f"Can't re-render a clip that is {job.status.value}")
    for path in (job.video_path, job.video_thumbnail_path):
        if path:
            Path(path).unlink(missing_ok=True)
    job.video_path = job.video_url = job.video_thumbnail_path = job.video_thumbnail_url = None
    job.video_duration_s = None
    job.status = PublishJobStatus.pending_design
    job.last_error = None
    job.attempt_count = 0
    db.commit()
    render_youtube_clip.delay(job.id)
    db.refresh(job)
    return _enrich_job(job, db)


def _rerender_ai_video(job, db):
    from app.models.publish_jobs import PublishJobStatus
    from app.tasks.ai_video_finalize import find_raw_ai_video_path, rerender_ai_video_overlay

    if job.status not in (
        PublishJobStatus.pending_review,
        PublishJobStatus.pending_publish,
        PublishJobStatus.failed,
    ):
        raise HTTPException(status_code=400, detail=f"Can't re-render an AI video that is {job.status.value}")

    raw_path = find_raw_ai_video_path(job, db)
    if not raw_path:
        raise HTTPException(
            status_code=409,
            detail="The original AI video file is gone; it cannot be re-rendered",
        )

    job.status = PublishJobStatus.pending_design
    job.last_error = None
    db.commit()
    rerender_ai_video_overlay.apply_async(args=[job.id], queue="video")
    db.refresh(job)
    return _enrich_job(job, db)


@router.post("/{job_id}/skip", response_model=PublishJobOut)
def skip_job(job_id: int, db: DB, _: CurrentUser):
    from app.models.publish_jobs import PublishJob, PublishJobStatus

    job = db.query(PublishJob).filter_by(id=job_id).first()
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    job.status = PublishJobStatus.skipped
    db.commit()
    db.refresh(job)
    return _enrich_job(job, db)


@router.delete("/{job_id}")
def delete_job(job_id: int, db: DB, _: CurrentUser):
    """Remove a job from History. If it was published via Repliz, also try to
    delete the live post through Repliz's API first. The local record is a
    soft delete (kept, hidden) — the post_id/fanpage_id and source_article_id/
    fanpage_id unique constraints must survive so the same content can't be
    reposted again."""
    import logging
    from datetime import datetime, timezone
    from app.models.publish_jobs import PublishJob, PublishJobStatus

    logger = logging.getLogger(__name__)

    job = db.query(PublishJob).filter_by(id=job_id, is_deleted=False).first()
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    if job.status not in (PublishJobStatus.published, PublishJobStatus.failed, PublishJobStatus.skipped):
        raise HTTPException(status_code=400, detail=f"Cannot delete a job still in progress (status: {job.status.value})")

    repliz_deleted = None
    repliz_error = None
    if job.repliz_schedule_id:
        try:
            from app.services.repliz_client import get_repliz_client_from_db

            with get_repliz_client_from_db(db) as client:
                client.delete_schedule(job.repliz_schedule_id)
            repliz_deleted = True
        except Exception as exc:
            repliz_deleted = False
            repliz_error = str(exc)[:500]
            logger.warning(
                "Repliz delete failed for job %d (schedule %s): %s",
                job_id, job.repliz_schedule_id, exc,
            )

    job.is_deleted = True
    job.deleted_at = datetime.now(timezone.utc).replace(tzinfo=None)
    db.commit()

    return {"ok": True, "repliz_deleted": repliz_deleted, "repliz_error": repliz_error}


@router.post("/{job_id}/reedit", response_model=PublishJobOut)
def reedit_job(job_id: int, db: DB, _: CurrentUser):
    """History "Re-edit with new image": cancel the job on Repliz (whether
    it's already live or still sitting in its scheduled slot there), then send
    it back through the design pipeline for a fresh render — job.last_image_marker
    is left as-is so select_image_for_job (design_renderer.py) skips the exact
    photo it picked last time instead of landing on the same one again.

    Only news_content jobs: the image-sourcing cascade (gallery/Getty/Google
    search) is what makes "pick a different photo" meaningful. ig_repost/
    ig_recreate posts use the source's own photo, which re-rendering can't swap."""
    import logging
    from app.models.publish_jobs import PublishJob, PublishJobStatus, ContentType

    logger = logging.getLogger(__name__)

    job = db.query(PublishJob).filter_by(id=job_id, is_deleted=False).first()
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    if job.content_type != ContentType.news_content:
        raise HTTPException(status_code=400, detail="Re-edit is only available for news_content jobs")
    if job.status != PublishJobStatus.published:
        raise HTTPException(status_code=400, detail=f"Cannot re-edit a job in status: {job.status.value}")

    if job.repliz_schedule_id:
        try:
            from app.services.repliz_client import get_repliz_client_from_db

            with get_repliz_client_from_db(db) as client:
                client.delete_schedule(job.repliz_schedule_id)
        except Exception as exc:
            # Not fatal — proceed with the local reset either way; if the post
            # was already live this can leave a stale Facebook post the admin
            # has to remove by hand, but blocking the re-edit helps no one.
            logger.warning(
                "Repliz delete failed during re-edit for job %d (schedule %s): %s",
                job_id, job.repliz_schedule_id, exc,
            )

    # The owner rejected this image: siblings' copies of it lose their origin, and this job
    # must not take it back from them (edit once).
    from app.services.ai_image_reuse import forget
    forget(job, reject=True)
    job.status = PublishJobStatus.pending_design
    job.repliz_schedule_id = None
    job.repliz_response_json = None
    job.published_at = None
    job.scheduled_for = None
    job.design_image_path = None
    job.design_image_url = None
    job.design_engine = None
    job.design_engine_note = None
    job.last_error = None
    # last_image_marker is deliberately left untouched here — it's what the
    # next select_image_for_job call excludes.
    db.commit()
    db.refresh(job)

    from app.models.target_fanpages import TargetFanpage
    from app.services.engine_router import render_queue_for
    from app.tasks.design_renderer import render_design

    fanpage = db.query(TargetFanpage).filter_by(id=job.fanpage_id).first()
    q = render_queue_for(db, fanpage, "news") if fanpage else None
    if q:
        render_design.apply_async(args=[job.id], queue=q)
    else:
        render_design.delay(job.id)

    return _enrich_job(job, db)
