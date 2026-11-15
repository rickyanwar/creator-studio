"""Per-brand AI engine configuration API."""

from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app.api.deps import CurrentUser, DB
from app.models.target_fanpages import TargetFanpage
from app.services.ai_video_engines import get_engines, set_engines

router = APIRouter(prefix="/fanpages", tags=["ai-video-engines"])


class AiVideoEnginesIn(BaseModel):
    check_engine: Literal["antigravity", "codex"]
    prompt_engine: Literal["antigravity", "chatgpt_codex", "codex_chatgpt"]


def _fanpage(db, fanpage_id: int):
    fanpage = db.get(TargetFanpage, fanpage_id)
    if fanpage is None:
        raise HTTPException(404, "Fanpage not found")
    return fanpage


@router.get("/{fanpage_id}/ai-video-engines")
def get_brand_engines(fanpage_id: int, db: DB, _: CurrentUser):
    _fanpage(db, fanpage_id)
    return get_engines(db, fanpage_id)


@router.put("/{fanpage_id}/ai-video-engines")
def put_brand_engines(fanpage_id: int, body: AiVideoEnginesIn, db: DB, _: CurrentUser):
    _fanpage(db, fanpage_id)
    set_engines(db, fanpage_id, body.check_engine, body.prompt_engine)
    db.commit()
    return get_engines(db, fanpage_id)
