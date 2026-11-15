"""Per-brand AI engine storage, defaults, and clip QC engine audit."""

import logging
from sqlalchemy.orm import Session

from app.models.ai_video_engines import AiVideoEngineSettings, VideoClipQcEngine

logger = logging.getLogger(__name__)

CHECK_ENGINES = ("antigravity", "codex")
PROMPT_ENGINES = ("antigravity", "chatgpt_codex", "codex_chatgpt")
DEFAULT_CHECK_ENGINE = "antigravity"
DEFAULT_PROMPT_ENGINE = "chatgpt_codex"


def get_engines(db: Session, fanpage_id: int | None) -> dict:
    if fanpage_id is None:
        return {"check_engine": DEFAULT_CHECK_ENGINE, "prompt_engine": DEFAULT_PROMPT_ENGINE}
    try:
        row = db.get(AiVideoEngineSettings, fanpage_id)
    except Exception as exc:
        logger.warning("Failed to get ai_video_engine_settings for fanpage_id=%s: %s", fanpage_id, exc)
        return {"check_engine": DEFAULT_CHECK_ENGINE, "prompt_engine": DEFAULT_PROMPT_ENGINE}

    if row is None:
        return {"check_engine": DEFAULT_CHECK_ENGINE, "prompt_engine": DEFAULT_PROMPT_ENGINE}

    check = row.check_engine if row.check_engine in CHECK_ENGINES else DEFAULT_CHECK_ENGINE
    prompt = row.prompt_engine if row.prompt_engine in PROMPT_ENGINES else DEFAULT_PROMPT_ENGINE
    return {"check_engine": check, "prompt_engine": prompt}


def set_engines(db: Session, fanpage_id: int, check_engine: str, prompt_engine: str) -> dict:
    if check_engine not in CHECK_ENGINES:
        raise ValueError(f"Invalid check_engine: {check_engine}. Allowed: {CHECK_ENGINES}")
    if prompt_engine not in PROMPT_ENGINES:
        raise ValueError(f"Invalid prompt_engine: {prompt_engine}. Allowed: {PROMPT_ENGINES}")

    row = db.get(AiVideoEngineSettings, fanpage_id)
    if row is None:
        row = AiVideoEngineSettings(
            fanpage_id=fanpage_id,
            check_engine=check_engine,
            prompt_engine=prompt_engine,
        )
        db.add(row)
    else:
        row.check_engine = check_engine
        row.prompt_engine = prompt_engine
    db.flush()
    return get_engines(db, fanpage_id)


def record_qc_engines(
    db: Session,
    qc_id: int,
    *,
    check_engine: str | None = None,
    prompt_engine: str | None = None,
) -> None:
    row = db.get(VideoClipQcEngine, qc_id)
    if row is None:
        row = VideoClipQcEngine(
            qc_id=qc_id,
            check_engine=check_engine,
            prompt_engine=prompt_engine,
        )
        db.add(row)
    else:
        if check_engine is not None:
            row.check_engine = check_engine
        if prompt_engine is not None:
            row.prompt_engine = prompt_engine
    db.flush()


def qc_engines_for(db: Session, qc_ids) -> dict[int, dict]:
    ids = list(qc_ids) if qc_ids else []
    if not ids:
        return {}
    rows = db.query(VideoClipQcEngine).filter(VideoClipQcEngine.qc_id.in_(ids)).all()
    return {
        row.qc_id: {
            "check_engine": row.check_engine,
            "prompt_engine": row.prompt_engine,
        }
        for row in rows
    }
