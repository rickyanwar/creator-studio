from sqlalchemy import Column, DateTime, Float, Integer, String, func

from app.database import Base


class MediaLibraryItem(Base):
    """Owner-uploaded royalty-free audio or green-screen video overlay for Mode 7 clips."""

    __tablename__ = "media_library_items"

    id = Column(Integer, primary_key=True, index=True)
    kind = Column(String(16), nullable=False, index=True)  # "music" | "overlay"
    name = Column(String(120), nullable=False)
    file_path = Column(String(512), nullable=False)
    url = Column(String(512), nullable=False)
    duration_s = Column(Float, nullable=False)
    size_bytes = Column(Integer, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
