from sqlalchemy import Column, Integer, String, Text, Boolean, DateTime, ForeignKey, UniqueConstraint, func
from sqlalchemy.orm import relationship
from app.database import Base


class FanpageSource(Base):
    __tablename__ = "fanpage_sources"
    __table_args__ = (UniqueConstraint("fanpage_id", "ig_source_id", name="uq_fanpage_source"),)

    id = Column(Integer, primary_key=True, index=True)
    fanpage_id = Column(Integer, ForeignKey("target_fanpages.id", ondelete="CASCADE"), nullable=False)
    ig_source_id = Column(Integer, ForeignKey("ig_sources.id", ondelete="CASCADE"), nullable=False)
    is_active = Column(Boolean, default=True, nullable=False)
    # Per-source override of the fanpage's Mode-3 ig_recreate_enabled: NULL
    # inherits the fanpage setting, True/False pins this source regardless.
    # Let's a fanpage recreate/redesign some sources' posts while reposting
    # others plain (caption-only) — see app/tasks/fan_out.py.
    ig_recreate_enabled = Column(Boolean, nullable=True)
    # Per-source override of recreate engine: 'template' | 'chatgpt' | NULL
    visual_engine_override = Column(String(16), nullable=True)
    chatgpt_edit_prompt = Column(Text, nullable=True)  # owner prompt: ChatGPT edits the original IG photo (format chatgpt)
    minimum_likes = Column(Integer, nullable=True)
    trigger = Column(String(16), default="every_post", nullable=False, server_default="every_post")
    created_at = Column(DateTime, server_default=func.now(), nullable=False)

    fanpage = relationship("TargetFanpage", back_populates="source_links")
    ig_source = relationship("IGSource", back_populates="fanpage_links")
