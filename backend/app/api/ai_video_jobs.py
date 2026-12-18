"""Admin API endpoints for AI video jobs and accounts."""

from typing import Optional, List
from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from fastapi.responses import FileResponse
from pathlib import Path
import tempfile
from datetime import datetime, timezone
from pydantic import BaseModel, Field
from sqlalchemy import func

from app.api.deps import DB, CurrentUser, get_current_user
from app.models.ai_video import VideoIdea, VideoJob, GflowAccount, GflowWorker, VideoClipQc
from app.models.target_fanpages import TargetFanpage
from app.services import ai_video_dispatch
from app.services.ai_video_dispatch import ConflictError
from app.schemas.fanpage import FanpageUpdate
from app.services.fb_share.lanes import lane_fanpage_ids

router = APIRouter(prefix="/ai-video", tags=["ai_video_admin"])


class AccountUpdate(BaseModel):
    enabled: Optional[bool] = None
    label: Optional[str] = Field(None, max_length=100)
    terms_accepted: Optional[bool] = None


class OverlayPreviewRequest(BaseModel):
    ai_video_logo_enabled: bool = True
    ai_video_logo_size_pct: int = Field(14, ge=5, le=30)
    ai_video_logo_position: str = Field("top_right", pattern=r"^(top_right|top_left|bottom_right|bottom_left)$")
    ai_video_logo_margin_pct: int = Field(3, ge=0, le=10)
    ai_video_captions_enabled: bool = True
    ai_video_caption_size: int = Field(76, ge=40, le=140)
    ai_video_caption_bottom_pct: int = Field(29, ge=5, le=70)
    ai_video_caption_highlight: str = Field("#FFE500", pattern=r"^#[0-9A-Fa-f]{6}$")


_preview_bearer = HTTPBearer()


def _preview_auth(db: DB, credentials: HTTPAuthorizationCredentials = Depends(_preview_bearer)):
    return get_current_user(credentials, db)


@router.post("/fanpages/{fanpage_id}/overlay-preview")
def overlay_preview(fanpage_id: int, body: OverlayPreviewRequest, db: DB, user: str = Depends(_preview_auth)):
    from app.models.ai_video import VideoJob
    from app.services.ai_video_overlay import preview_frame
    fanpage = db.query(TargetFanpage).filter_by(id=fanpage_id).first()
    if not fanpage:
        raise HTTPException(status_code=404, detail="Fanpage not found")
    job = db.query(VideoJob).filter_by(fanpage_id=fanpage_id, status="done").order_by(VideoJob.finished_at.desc()).first()
    source = job.video_path if job and job.video_path and Path(job.video_path).exists() else None
    workdir = Path(tempfile.mkdtemp(prefix="ai-video-preview-"))
    settings = body.model_dump()
    from app.services.design_images import watermark_datauri
    uri = watermark_datauri(fanpage) if body.ai_video_logo_enabled else None
    if uri:
        logo = workdir / "logo.png"
        import base64
        logo.write_bytes(base64.b64decode(uri.split(",", 1)[1]))
        settings["watermark_image_path"] = str(logo)
    settings["watermark_text"] = fanpage.watermark_text
    out = workdir / "preview.png"
    preview_frame(settings, source, out)
    return FileResponse(out, media_type="image/png", filename="ai-video-overlay-preview.png")


def _serialize_job(job: VideoJob, fanpage_name: Optional[str], account: Optional[GflowAccount], clip_qc_summary: Optional[dict] = None) -> dict:
    clips_total = len(job.clips) if job.clips else 0
    clips_done_count = len(job.clips_done) if job.clips_done else 0
    account_dict = None
    if account:
        account_dict = {
            "id": account.id,
            "profile": account.profile,
            "email": account.email,
        }

    return {
        "id": job.id,
        "fanpage_id": job.fanpage_id,
        "fanpage_name": fanpage_name or "",
        "idea_id": job.idea_id,
        "template_key": job.template_key,
        "title": job.title,
        "status": job.status,
        "clips_total": clips_total,
        "clips_done": clips_done_count,
        "credits_estimate": job.credits_estimate,
        "account": account_dict,
        "worker_id": job.worker_id,
        "generation": job.generation,
        "restarts": job.restarts,
        "error": job.error,
        "qc": job.qc,
        "video_url": job.video_url,
        "thumbnail_url": job.thumbnail_url,
        "publish_job_id": job.publish_job_id,
        "created_at": job.created_at,
        "started_at": job.started_at,
        "finished_at": job.finished_at,
        "clip_qc_summary": clip_qc_summary,
    }


@router.get("/counts")
def get_counts(
    db: DB,
    user: CurrentUser,
    fanpage_id: Optional[int] = None,
):
    from sqlalchemy import case

    job_q = db.query(VideoJob)
    idea_q = db.query(VideoIdea)
    if fanpage_id is not None:
        job_q = job_q.filter(VideoJob.fanpage_id == fanpage_id)
        idea_q = idea_q.filter(VideoIdea.fanpage_id == fanpage_id)
    else:
        job_q = job_q.filter(VideoJob.fanpage_id.notin_(lane_fanpage_ids()))
        idea_q = idea_q.filter(VideoIdea.fanpage_id.notin_(lane_fanpage_ids()))

    jobs_total = job_q.count()

    jobs_by_status_rows = (
        job_q.with_entities(VideoJob.status, func.count(VideoJob.id))
        .group_by(VideoJob.status)
        .all()
    )
    jobs_by_status = {s: n for s, n in jobs_by_status_rows}

    ideas_by_status_rows = (
        idea_q.with_entities(VideoIdea.status, func.count(VideoIdea.id))
        .group_by(VideoIdea.status)
        .all()
    )
    ideas_by_status = {s: n for s, n in ideas_by_status_rows}

    active_statuses = ("pilot", "proposed", "approved")
    ideas_active = sum(ideas_by_status.get(s, 0) for s in active_statuses)

    return {
        "jobs_total": jobs_total,
        "jobs_by_status": jobs_by_status,
        "ideas_by_status": ideas_by_status,
        "ideas_active": ideas_active,
    }


@router.get("/jobs")
def list_jobs(
    db: DB,
    user: CurrentUser,
    status: Optional[str] = None,
    fanpage_id: Optional[int] = None,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
):
    query = db.query(VideoJob)
    if status:
        query = query.filter(VideoJob.status == status)
    if fanpage_id is not None:
        query = query.filter(VideoJob.fanpage_id == fanpage_id)
    else:
        query = query.filter(VideoJob.fanpage_id.notin_(lane_fanpage_ids()))

    jobs = query.order_by(VideoJob.created_at.desc(), VideoJob.id.desc()).offset(offset).limit(limit).all()

    # Pre-fetch fanpage names and accounts
    fp_ids = list({j.fanpage_id for j in jobs})
    acc_ids = list({j.account_id for j in jobs if j.account_id})

    fanpages = {fp.id: fp.name for fp in db.query(TargetFanpage).filter(TargetFanpage.id.in_(fp_ids)).all()} if fp_ids else {}
    accounts = {acc.id: acc for acc in db.query(GflowAccount).filter(GflowAccount.id.in_(acc_ids)).all()} if acc_ids else {}

    job_ids = [j.id for j in jobs]
    qc_rows = db.query(VideoClipQc).filter(VideoClipQc.video_job_id.in_(job_ids)).all() if job_ids else []

    job_gen_map = {j.id: j.generation for j in jobs}
    qc_by_job: dict[int, list[VideoClipQc]] = {}
    for r in qc_rows:
        if r.generation == job_gen_map.get(r.video_job_id):
            qc_by_job.setdefault(r.video_job_id, []).append(r)

    summaries: dict[int, dict] = {}
    for jid, rows in qc_by_job.items():
        distinct_clips = len({r.clip_index for r in rows})
        retries = sum(1 for r in rows if r.attempt > 1)
        kept_best = sum(1 for r in rows if r.verdict == "use_attempt")
        summaries[jid] = {
            "clips_checked": distinct_clips,
            "retries": retries,
            "kept_best": kept_best,
        }

    return [_serialize_job(j, fanpages.get(j.fanpage_id), accounts.get(j.account_id), summaries.get(j.id)) for j in jobs]


@router.post("/jobs/{id}/retry")
def retry_job_endpoint(id: int, db: DB, user: CurrentUser):
    job = db.query(VideoJob).filter(VideoJob.id == id).first()
    if not job:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job not found")

    try:
        ai_video_dispatch.retry_job(db, job)
    except ConflictError as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))

    fp = db.query(TargetFanpage).filter(TargetFanpage.id == job.fanpage_id).first()
    acc = db.query(GflowAccount).filter(GflowAccount.id == job.account_id).first() if job.account_id else None
    return _serialize_job(job, fp.name if fp else None, acc)


@router.post("/jobs/{id}/cancel")
def cancel_job_endpoint(id: int, db: DB, user: CurrentUser):
    job = db.query(VideoJob).filter(VideoJob.id == id).first()
    if not job:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job not found")

    try:
        ai_video_dispatch.cancel_job(db, job)
    except ConflictError as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))

    fp = db.query(TargetFanpage).filter(TargetFanpage.id == job.fanpage_id).first()
    acc = db.query(GflowAccount).filter(GflowAccount.id == job.account_id).first() if job.account_id else None
    return _serialize_job(job, fp.name if fp else None, acc)


@router.get("/jobs/{id}/clip-qc")
def get_job_clip_qc(id: int, db: DB, user: CurrentUser):
    job = db.query(VideoJob).filter(VideoJob.id == id).first()
    if not job:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Video job not found")
    from app.services.ai_video_clip_qc import clip_qc_history
    return clip_qc_history(db, job)


@router.get("/accounts")
def list_accounts(db: DB, user: CurrentUser):
    accounts = db.query(GflowAccount).order_by(GflowAccount.id.asc()).all()

    # Find busy job per account
    busy_jobs = (
        db.query(VideoJob.account_id, VideoJob.id)
        .filter(
            VideoJob.account_id.isnot(None),
            VideoJob.status.in_(("claimed", "generating")),
        )
        .all()
    )
    busy_map = {acc_id: job_id for acc_id, job_id in busy_jobs}

    result = []
    for acc in accounts:
        result.append({
            "id": acc.id,
            "worker_id": acc.worker_id,
            "profile": acc.profile,
            "email": acc.email,
            "label": acc.label,
            "enabled": acc.enabled,
            "authenticated": acc.authenticated,
            "status": acc.status,
            "credits": acc.credits,
            "credits_checked_at": acc.credits_checked_at,
            "last_error": acc.last_error,
            "cooldown_until": acc.cooldown_until.isoformat() if acc.cooldown_until else None,
            "last_seen_at": acc.last_seen_at,
            "last_used_at": acc.last_used_at,
            "busy_job_id": busy_map.get(acc.id),
        })
    return result


@router.patch("/accounts/{id}")
def update_account(id: int, req: AccountUpdate, db: DB, user: CurrentUser):
    account = db.query(GflowAccount).filter(GflowAccount.id == id).first()
    if not account:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Account not found")

    if req.enabled is not None:
        account.enabled = req.enabled
    if req.label is not None:
        account.label = req.label
    if req.terms_accepted and account.status == "needs_terms":
        account.status = "ok"
        account.last_error = None

    db.commit()
    db.refresh(account)

    busy_job = (
        db.query(VideoJob.id)
        .filter(
            VideoJob.account_id == account.id,
            VideoJob.status.in_(("claimed", "generating")),
        )
        .first()
    )

    return {
        "id": account.id,
        "worker_id": account.worker_id,
        "profile": account.profile,
        "email": account.email,
        "label": account.label,
        "enabled": account.enabled,
        "authenticated": account.authenticated,
        "status": account.status,
        "credits": account.credits,
        "credits_checked_at": account.credits_checked_at,
        "last_error": account.last_error,
        "cooldown_until": account.cooldown_until.isoformat() if account.cooldown_until else None,
        "last_seen_at": account.last_seen_at,
        "last_used_at": account.last_used_at,
        "busy_job_id": busy_job.id if busy_job else None,
    }


@router.get("/workers")
def list_workers(db: DB, user: CurrentUser):
    """
    List workers and their activity states:
    offline | working | stalled | checking | resting | waiting | idle
    """
    workers = db.query(GflowWorker).all()
    now = ai_video_dispatch._utcnow()
    threshold = now - ai_video_dispatch.timedelta(seconds=ai_video_dispatch.WORKER_ONLINE_SECONDS)

    queued_count = (
        db.query(func.count(VideoJob.id))
        .filter(VideoJob.status == "queued")
        .scalar()
        or 0
    )

    result = []
    for w in workers:
        online = bool(w.last_seen_at and w.last_seen_at >= threshold)
        job_dict = None
        resting_until = None
        next_account_free_at = None
        checking_info = None
        retry_at = None

        if not online:
            state = "offline"
        else:
            working_job = (
                db.query(VideoJob)
                .filter(
                    VideoJob.worker_id == w.worker_id,
                    VideoJob.status.in_(["claimed", "generating", "uploaded"]),
                )
                .order_by(
                    VideoJob.last_progress_at.is_(None),
                    VideoJob.last_progress_at.desc(),
                    VideoJob.id.desc(),
                )
                .first()
            )

            if working_job:
                fanpage = (
                    db.query(TargetFanpage)
                    .filter(TargetFanpage.id == working_job.fanpage_id)
                    .first()
                    if working_job.fanpage_id
                    else None
                )
                account = (
                    db.query(GflowAccount)
                    .filter(GflowAccount.id == working_job.account_id)
                    .first()
                    if working_job.account_id
                    else None
                )
                clips_total = len(working_job.clips) if working_job.clips else 0
                clips_done = len(working_job.clips_done) if working_job.clips_done else 0
                job_dict = {
                    "id": working_job.id,
                    "title": working_job.title,
                    "fanpage_name": fanpage.name if fanpage else "",
                    "account": account.profile if account else None,
                    "status": working_job.status,
                    "clips_done": clips_done,
                    "clips_total": clips_total,
                    "started_at": working_job.started_at,
                    "last_progress_at": working_job.last_progress_at,
                }
                running_ids = w.running_job_ids or []
                # The worker heartbeats BEFORE it claims, so a job claimed (or reporting progress) in the
                # last 2 minutes may not be in running_job_ids yet: that is still "working", not stalled.
                last_touch = working_job.last_progress_at or working_job.started_at
                recently_active = bool(last_touch and last_touch >= now - ai_video_dispatch.timedelta(seconds=120))
                if working_job.id in running_ids or str(working_job.id) in [str(x) for x in running_ids] or recently_active:
                    state = "working"
                else:
                    state = "stalled"
                    retry_at = working_job.lease_until
            elif w.phase and isinstance(w.phase, dict) and w.phase.get("kind") == "checking_credits":
                state = "checking"
                checking_info = {
                    "done": w.phase.get("done"),
                    "total": w.phase.get("total"),
                }
            elif w.paused_until and (
                w.paused_until.replace(tzinfo=None) if w.paused_until.tzinfo else w.paused_until
            ) > now:
                state = "resting"
                resting_until = w.paused_until
            elif queued_count > 0:
                state = "waiting"
                earliest_cooldown = (
                    db.query(func.min(GflowAccount.cooldown_until))
                    .filter(
                        GflowAccount.worker_id == w.worker_id,
                        GflowAccount.enabled.is_(True),
                        GflowAccount.authenticated.is_(True),
                        GflowAccount.cooldown_until > now,
                    )
                    .scalar()
                )
                next_account_free_at = earliest_cooldown
            else:
                state = "idle"

        activity = {
            "state": state,
            "job": job_dict,
            "resting_until": resting_until,
            "queued": queued_count,
            "next_account_free_at": next_account_free_at,
            "retry_at": retry_at,
        }
        if checking_info is not None:
            activity["checking"] = checking_info

        result.append({
            "worker_id": w.worker_id,
            "last_seen_at": w.last_seen_at,
            "online": online,
            "version": w.version,
            "max_concurrent": w.max_concurrent,
            "mem_available_mb": w.mem_available_mb,
            "running_job_ids": w.running_job_ids or [],
            "paused_until": w.paused_until,
            "activity": activity,
        })
    return result
