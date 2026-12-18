import logging
import os
import time
from pathlib import Path
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo
from sqlalchemy import func, cast, String
from app.database import SessionLocal
from app.models.gallery import GalleryImage
from app.models.settings import Settings
from app.services.gallery_labeler import label_image, LabelerError, LabelerUnavailable
from app.services.gallery_f1_cars import reject_f1_car
from app.services.muse_labeler import merge_label_attributes
from app.services.gallery_label_budget import reserve, release
from app.tasks.celery_app import celery_app

logger = logging.getLogger(__name__)

_WIB = ZoneInfo("Asia/Jakarta")
RELABEL_AND_BACKFILL_ENABLED = False  # owner 2026-11-07: no relabel/backfill, saves Antigravity quota


def _is_agy_mode(s: Settings | None) -> bool:
    return s is not None and getattr(s, "gallery_new_labeler", "app") == "agy"


def _get_now() -> datetime:
    return datetime.now(timezone.utc)


def _get_daily_budget(db, s: Settings) -> int:
    """Calculate remaining labeling budget for today (UTC)."""
    now_utc = datetime.now(timezone.utc)
    today_start = datetime(now_utc.year, now_utc.month, now_utc.day)

    labeled_today = (
        db.query(GalleryImage)
        .filter(
            GalleryImage.labeled_at >= today_start,
        )
        .count()
    )
    return max(0, s.gallery_labeling_daily_cap - labeled_today)


def _extract_label_hints(attributes: dict | None) -> dict:
    attrs = attributes or {}
    hints = dict(attrs.get("owner_hints") or {})
    event = attrs.get("event") or {}
    manual_fields = attrs.get("manual_fields") or []
    if "session" in manual_fields or "event.session" in manual_fields:
        hints["session"] = event.get("session")
    for key in ("event_name", "year"):
        if f"event.{key}" in manual_fields:
            hints[key] = event.get(key)
    if "people" in manual_fields:
        hints["people"] = [person.get("name") for person in attrs.get("people", [])]
    return hints


def _refresh_row(db, img: GalleryImage) -> bool:
    from sqlalchemy.exc import InvalidRequestError

    try:
        db.refresh(img)
        return True
    except InvalidRequestError:
        return False


def _is_agy_standalone_ineligible(
    img: GalleryImage,
    s: Settings,
    *,
    force: bool = False,
    relabel: bool = False,
    check_since: bool = False,
) -> bool:
    if img.is_deleted or img.label_pending:
        return True
    if not RELABEL_AND_BACKFILL_ENABLED and (relabel or img.labeled_at is not None):
        return True
    if img.labeled_at is not None and not relabel:
        return True
    if not force and (img.label_attempts or 0) >= 3:
        return True
    if check_since:
        if not img.downloaded_at or (not force and (not s.gallery_labeling_since or img.downloaded_at < s.gallery_labeling_since)):
            return True
    return False


def _is_agy_standalone_stale(
    img: GalleryImage,
    *,
    initial_labeled_at: datetime | None,
    initial_attempts: int,
    force: bool = False,
    relabel: bool = False,
) -> bool:
    if img.is_deleted or img.label_pending:
        return True
    if img.labeled_at != initial_labeled_at or (not relabel and img.labeled_at is not None):
        return True
    attempts = img.label_attempts or 0
    if attempts >= 3 and (not force or attempts != initial_attempts):
        return True
    return False


def _label_agy_standalone_image(
    db,
    s: Settings,
    img: GalleryImage,
    lease_client,
    *,
    force: bool = False,
    relabel: bool = False,
    include_hints: bool = False,
    check_since: bool = False,
    log_label: str = "label_gallery_image",
) -> str:
    """Label one non-pending gallery image in AGY mode under per-photo lease + budget."""
    from app.services import muse_labeler

    img_id = img.id
    if not muse_labeler.acquire_lease(lease_client, img_id, "agy"):
        return "skipped"

    reserved = False
    reserve_at = None
    try:
        if not _refresh_row(db, img):
            return "skipped"
        if _is_agy_standalone_ineligible(
            img,
            s,
            force=force,
            relabel=relabel,
            check_since=check_since,
        ):
            return "skipped"

        local_path = img.local_path
        keyword = img.keyword
        if not local_path:
            return "skipped"

        if not force:
            reserve_at = datetime.now(timezone.utc)
            if not reserve(s.gallery_labeling_daily_cap, db=db, now_utc=reserve_at):
                logger.info("%s: daily cap reached", log_label)
                return "stop"
            reserved = True

        initial_labeled_at = img.labeled_at
        initial_attempts = img.label_attempts or 0
        hints = _extract_label_hints(img.attributes) if include_hints else None

        # End the read transaction before the slow vision call (incident 2026-10-24).
        db.commit()

        try:
            if include_hints:
                norm = label_image(local_path, provider="agy", keyword=keyword, hints=hints or None)
            else:
                norm = label_image(local_path, provider="agy", keyword=keyword)
        except (ValueError, LabelerError) as exc:
            if _refresh_row(db, img) and not _is_agy_standalone_stale(
                img,
                initial_labeled_at=initial_labeled_at,
                initial_attempts=initial_attempts,
                force=force,
                relabel=relabel,
            ):
                img.label_attempts = (img.label_attempts or 0) + 1
                img.label_error = str(exc)[:300]
                db.commit()
            logger.warning("%s: error on image %s: %s", log_label, img_id, exc)
            return "error"
        except LabelerUnavailable as exc:
            logger.warning("%s: labeler unavailable on image %s: %s", log_label, img_id, exc)
            return "stop"

        if not _refresh_row(db, img) or _is_agy_standalone_stale(
            img,
            initial_labeled_at=initial_labeled_at,
            initial_attempts=initial_attempts,
            force=force,
            relabel=relabel,
        ):
            return "skipped"

        img.attributes = merge_label_attributes(img.attributes, norm)
        img.labeled_at = datetime.now(timezone.utc).replace(tzinfo=None)
        img.label_error = None
        if not relabel:
            reject_f1_car(db, img, s)
        db.commit()
        reserved = False
        logger.info("%s: successfully labeled image %s", log_label, img_id)
        return "labeled"
    finally:
        if reserved:
            release(now_utc=reserve_at)
        muse_labeler.release_lease(lease_client, img_id, "agy")


@celery_app.task(name="app.tasks.gallery_labels.label_gallery_image")
def label_gallery_image(image_id: int, force: bool = False, relabel: bool = False):
    """Label one gallery image by ID."""
    db = SessionLocal()
    try:
        s = db.query(Settings).filter_by(id=1).first()
        if not s or (not force and (not s.gallery_labeling_enabled or not s.gallery_labeling_since)):
            return

        img = db.query(GalleryImage).filter_by(id=image_id).first()
        if not img or img.is_deleted or img.label_pending:
            return
        if not RELABEL_AND_BACKFILL_ENABLED and (relabel or img.labeled_at is not None):
            return
        if img.labeled_at is not None and not relabel:
            return
        if not img.downloaded_at or (not force and (not s.gallery_labeling_since or img.downloaded_at < s.gallery_labeling_since)):
            return
        if not img.local_path or not os.path.exists(img.local_path):
            return

        if _is_agy_mode(s):
            from app.services import muse_labeler

            lease_client = muse_labeler.redis_client()
            _label_agy_standalone_image(
                db,
                s,
                img,
                lease_client,
                force=force,
                relabel=relabel,
                include_hints=True,
                check_since=True,
                log_label="label_gallery_image",
            )
            return

        if not force:
            ok = reserve(s.gallery_labeling_daily_cap, db=db)
            if not ok:
                logger.info("label_gallery_image: daily cap reached, skipping image %d", image_id)
                return

        reserved = not force
        try:
            hints = _extract_label_hints(img.attributes)
            norm = label_image(img.local_path, provider="router", keyword=img.keyword, hints=hints or None)
            img.attributes = merge_label_attributes(img.attributes, norm)
            img.labeled_at = datetime.now(timezone.utc).replace(tzinfo=None)
            img.label_error = None
            if not relabel:
                reject_f1_car(db, img, s)
            db.commit()
            logger.info("label_gallery_image: successfully labeled image %d", image_id)
        except (ValueError, LabelerError) as exc:
            img.label_attempts = (img.label_attempts or 0) + 1
            img.label_error = str(exc)[:300]
            db.commit()
            logger.warning("label_gallery_image: error on image %d: %s", image_id, exc)
        except LabelerUnavailable as exc:
            if reserved:
                release()
            logger.warning("label_gallery_image: labeler unavailable for image %d: %s", image_id, exc)
        except Exception:
            if reserved:
                release()
            raise

    finally:
        db.close()


def _is_relabel_candidate(img: GalleryImage) -> bool:
    attrs = img.attributes or {}
    if "keyword_person_visible" in attrs:
        return False
    if "people" in (attrs.get("manual_fields") or []):
        return False
    people = attrs.get("people") or []
    return any(isinstance(p, dict) and p.get("source") == "keyword" for p in people)


def _pick_label_candidates(
    db, s: Settings, limit: int, safety_cutoff: datetime
) -> list[tuple[GalleryImage, str]]:
    """Pick up to limit images in priority order: new, relabel, backfill."""
    candidates: list[tuple[GalleryImage, str]] = []

    # a. NEW (unchanged)
    new_rows = (
        db.query(GalleryImage)
        .filter(
            GalleryImage.is_deleted == False,
            GalleryImage.label_pending.is_(False),
            GalleryImage.labeled_at.is_(None),
            GalleryImage.downloaded_at >= s.gallery_labeling_since,
            GalleryImage.downloaded_at <= safety_cutoff,
            GalleryImage.label_attempts < 3,
        )
        .order_by(GalleryImage.downloaded_at.asc())
        .limit(limit)
        .all()
    )
    for img in new_rows:
        candidates.append((img, "new"))

    # b. RELABEL
    if RELABEL_AND_BACKFILL_ENABLED and len(candidates) < limit:
        needed = limit - len(candidates)
        relabel_batch = (
            db.query(GalleryImage)
            .filter(
                GalleryImage.is_deleted == False,
                GalleryImage.labeled_at.isnot(None),
                GalleryImage.label_attempts < 3,
                cast(GalleryImage.attributes["people"], String).like('%"keyword"%'),
                cast(GalleryImage.attributes, String).notlike("%keyword_person_visible%"),
            )
            .order_by(GalleryImage.labeled_at.asc())
            .limit(limit * 20)
            .all()
        )
        for img in relabel_batch:
            if _is_relabel_candidate(img):
                candidates.append((img, "relabel"))
                if len(candidates) >= limit:
                    break

    # c. BACKFILL
    if RELABEL_AND_BACKFILL_ENABLED and len(candidates) < limit:
        needed = limit - len(candidates)
        backfill_rows = (
            db.query(GalleryImage)
            .filter(
                GalleryImage.is_deleted == False,
                GalleryImage.labeled_at.is_(None),
                GalleryImage.downloaded_at < s.gallery_labeling_since,
                GalleryImage.label_attempts < 3,
            )
            .order_by(GalleryImage.downloaded_at.desc())
            .limit(needed)
            .all()
        )
        for img in backfill_rows:
            attrs = img.attributes or {}
            if "people" in (attrs.get("manual_fields") or []):
                continue
            candidates.append((img, "backfill"))

    return candidates


def _fallback_pending_images(db, s: Settings, now: datetime) -> tuple[int, bool]:
    from app.services import muse_labeler
    from app.services.gallery_labeler import gate_and_label_image

    agy_mode = _is_agy_mode(s)
    if agy_mode and not getattr(s, "gallery_labeling_enabled", False):
        return 0, False

    now = now.astimezone(timezone.utc).replace(tzinfo=None) if now.tzinfo else now
    query = db.query(GalleryImage).filter(
        GalleryImage.label_pending.is_(True),
        GalleryImage.is_deleted.is_(False),
        GalleryImage.label_attempts < 3,
    )
    if not agy_mode:
        fallback_hours = getattr(s, "gallery_muse_fallback_hours", 6) or 6
        query = query.filter(GalleryImage.downloaded_at < now - timedelta(hours=fallback_hours))
    rows = query.order_by(GalleryImage.downloaded_at.asc()).limit(10).all()

    labeled = rejected = errors = 0
    deferred = False
    lease_owner = "agy" if agy_mode else "app-fallback"
    client = muse_labeler.redis_client() if rows else None
    for row in rows:
        row_id = row.id
        if not muse_labeler.acquire_lease(client, row_id, lease_owner):
            continue
        reserved = False
        reserve_at = None
        try:
            if agy_mode:
                db.refresh(row)
                if row.is_deleted or not row.label_pending or (row.label_attempts or 0) >= 3:
                    continue
            local_path, keyword = row.local_path, row.keyword
            attrs = dict(row.attributes or {})
            pending_gate = attrs.get("pending_gate") or {}
            allow_low_quality = pending_gate.get("allow_low_quality", False) if isinstance(pending_gate, dict) else False
            if agy_mode:
                if not local_path or not os.path.exists(local_path):
                    row.label_attempts = 3
                    row.label_error = "file missing"
                    db.commit()
                    continue
                reserve_at = datetime.now(timezone.utc)
                if not reserve(s.gallery_labeling_daily_cap, db=db, now_utc=reserve_at):
                    logger.info("gallery agy pending: daily cap reached")
                    break
                reserved = True

            db.commit()
            try:
                image_bytes = Path(local_path).read_bytes()
                gate_kwargs = {"subject": keyword, "keyword": keyword, "allow_low_quality": allow_low_quality}
                if agy_mode:
                    gate_kwargs["provider"] = "agy"
                label, usable, labels = gate_and_label_image(image_bytes, **gate_kwargs)
            except LabelerUnavailable as exc:
                if reserved:
                    release(now_utc=reserve_at)
                    reserved = False
                deferred = agy_mode
                logger.warning("gallery %s pending: labeler unavailable on image %d: %s", lease_owner, row_id, exc)
                break
            except Exception:
                label, usable, labels = None, False, None

            if agy_mode:
                db.refresh(row)
                if row.is_deleted or not row.label_pending or (row.label_attempts or 0) >= 3:
                    if reserved:
                        release(now_utc=reserve_at)
                        reserved = False
                    continue

            if label is None and usable is False and labels is None:
                if reserved:
                    release(now_utc=reserve_at)
                    reserved = False
                row.label_attempts = (row.label_attempts or 0) + 1
                row.label_error = "agy gate error" if agy_mode else "fallback gate error"
                errors += 1
            elif not usable:
                if reserved:
                    release(now_utc=reserve_at)
                    reserved = False
                Path(local_path).unlink(missing_ok=True)
                row.is_deleted = True
                row.label_pending = False
                row.label_error = "agy gate: not usable" if agy_mode else "app gate: not usable"
                rejected += 1
            else:
                if reserved and labels is None:
                    release(now_utc=reserve_at)
                    reserved = False
                row.label = label
                current_attrs = dict(row.attributes or {})
                current_attrs.pop("pending_gate", None)
                row.attributes = merge_label_attributes(current_attrs, labels or {})
                if labels is not None:
                    row.labeled_at = now
                row.label_pending = False
                row.label_error = None
                if reject_f1_car(db, row, s):
                    rejected += 1
                else:
                    labeled += 1
            db.commit()
        except Exception:
            if reserved:
                release(now_utc=reserve_at)
                reserved = False
            raise
        finally:
            muse_labeler.release_lease(client, row_id, lease_owner)
    logger.info("gallery %s pending: %d labeled, %d rejected, %d errors", lease_owner, labeled, rejected, errors)
    return labeled + rejected, deferred


@celery_app.task(name="app.tasks.gallery_labels.label_new_gallery_images")
def label_new_gallery_images(db=None, *, now: datetime | None = None) -> int:
    """Safety net task: runs sweep at night (00:00-06:00 WIB) up to min(cap, 40).
    Outside night hours, only processes images downloaded in the last 6 hours
    with labeled_at IS NULL (cap 10 per run)."""
    from app.services.gallery_label_budget import reserve_backfill

    close_db = db is None
    db = db or SessionLocal()
    processed = 0
    try:
        s = db.query(Settings).filter_by(id=1).first()
        if s:
            processed, deferred = _fallback_pending_images(db, s, now if now is not None else _get_now())
            if deferred:
                logger.info("label_new_gallery_images: AGY unavailable in pending batch, skipping standalone sweep")
                return processed
        if not s or not s.gallery_labeling_enabled or not s.gallery_labeling_since:
            return processed

        curr_time = now if now is not None else _get_now()
        if curr_time.tzinfo is None:
            now_utc = curr_time.replace(tzinfo=timezone.utc)
            now_wib = now_utc.astimezone(_WIB)
        else:
            now_wib = curr_time.astimezone(_WIB)
            now_utc = curr_time.astimezone(timezone.utc)

        is_night = 0 <= now_wib.hour < 6
        now_naive = now_utc.replace(tzinfo=None)
        six_hours_ago = now_naive - timedelta(hours=6)

        if not is_night:
            limit = min(s.gallery_labeling_daily_cap, 10)
            recent_rows = (
                db.query(GalleryImage)
                .filter(
                    GalleryImage.is_deleted == False,
                    GalleryImage.label_pending.is_(False),
                    GalleryImage.labeled_at.is_(None),
                    GalleryImage.downloaded_at >= six_hours_ago,
                    GalleryImage.label_attempts < 3,
                )
                .order_by(GalleryImage.downloaded_at.asc())
                .limit(limit)
                .all()
            )
            if not recent_rows:
                logger.info(
                    "label_new_gallery_images: daytime outside 00:00-06:00 WIB (hour=%d) "
                    "and no recent unlabeled images in last 6h — skipping sweep",
                    now_wib.hour,
                )
                return processed
            candidates = [(img, "new") for img in recent_rows]
        else:
            limit = min(s.gallery_labeling_daily_cap, 40)
            safety_cutoff = now_naive - timedelta(minutes=15)
            candidates = _pick_label_candidates(db, s, limit, safety_cutoff)

        counts = {"new": 0, "relabel": 0, "backfill": 0}
        backfill_cap_logged = False
        agy_mode = _is_agy_mode(s)
        lease_client = None
        if agy_mode and candidates:
            from app.services import muse_labeler

            lease_client = muse_labeler.redis_client()

        for img, kind in candidates:
            if not os.path.exists(img.local_path):
                img.label_attempts = 3
                img.label_error = "file missing"
                db.commit()
                continue

            if kind in ("relabel", "backfill") and not reserve_backfill():
                if not backfill_cap_logged:
                    logger.info("label_new_gallery_images: backfill daily cap reached")
                    backfill_cap_logged = True
                continue

            if agy_mode:
                outcome = _label_agy_standalone_image(
                    db,
                    s,
                    img,
                    lease_client,
                    relabel=(kind == "relabel"),
                    log_label="label_new_gallery_images",
                )
                if outcome == "labeled":
                    processed += 1
                    counts[kind] += 1
                    time.sleep(0.5)
                elif outcome == "error":
                    time.sleep(0.5)
                elif outcome == "stop":
                    break
                continue

            ok = reserve(s.gallery_labeling_daily_cap, db=db)
            if not ok:
                logger.info("label_new_gallery_images: daily cap reached")
                break

            # End the transaction before the slow vision call; an idle-in-transaction
            # connection blocks every migration ALTER (incident 2026-10-24).
            img_id, local_path, keyword = getattr(img, "id", None), img.local_path, img.keyword
            db.commit()

            try:
                norm = label_image(local_path, provider="router", keyword=keyword)
                img.attributes = merge_label_attributes(img.attributes, norm)
                img.labeled_at = datetime.now(timezone.utc).replace(tzinfo=None)
                img.label_error = None
                if kind != "relabel":
                    reject_f1_car(db, img, s)
                db.commit()
                processed += 1
                counts[kind] += 1
                time.sleep(0.5)
            except (ValueError, LabelerError) as exc:
                img.label_attempts = (img.label_attempts or 0) + 1
                img.label_error = str(exc)[:300]
                db.commit()
                logger.warning("label_new_gallery_images: error on image %s: %s", img_id, exc)
                time.sleep(0.5)
            except LabelerUnavailable as exc:
                # Do not increment attempts, release slot, stop the tick
                release()
                logger.warning("label_new_gallery_images: labeler unavailable on image %s: %s, stopping tick", img_id, exc)
                break
            except Exception:
                release()
                raise

        logger.info(
            "label_new_gallery_images: new=%d relabel=%d backfill=%d",
            counts["new"],
            counts["relabel"],
            counts["backfill"],
        )
        return processed
    finally:
        if close_db:
            db.close()
