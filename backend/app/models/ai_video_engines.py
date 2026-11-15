"""Per-brand AI engine configuration and QC engine execution audit."""

from sqlalchemy import Column, DateTime, Integer, String, func

from app.database import Base


class AiVideoEngineSettings(Base):
    __tablename__ = "ai_video_engine_settings"

    fanpage_id = Column(Integer, primary_key=True, autoincrement=False)
    check_engine = Column(String(16), nullable=False, default="antigravity", server_default="antigravity")
    prompt_engine = Column(String(16), nullable=False, default="chatgpt_codex", server_default="chatgpt_codex")
    updated_at = Column(DateTime, nullable=False, server_default=func.now(), onupdate=func.now())


class VideoClipQcEngine(Base):
    __tablename__ = "video_clip_qc_engines"

    qc_id = Column(Integer, primary_key=True, autoincrement=False)
    check_engine = Column(String(16), nullable=True)
    prompt_engine = Column(String(16), nullable=True)
    created_at = Column(DateTime, nullable=False, server_default=func.now())
