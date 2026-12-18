from sqlalchemy import Column, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint, func

from app.database import Base


class FacebookPhotoWatch(Base):
    """One photo of a source with ``minimum_likes``, re-checked until 30 hours
    after its first check, also when newer photos pushed it off the page grid
    (see services/facebook_photo_watch.py). Expired and used rows stay: an old
    photo that is still on the grid must not start a new 30 hours."""

    __tablename__ = "facebook_photo_watches"
    __table_args__ = (UniqueConstraint("source_id", "fbid", name="uq_facebook_photo_watches_source_fbid"),)

    id = Column(Integer, primary_key=True)
    source_id = Column(Integer, ForeignKey("facebook_photo_sources.id", ondelete="CASCADE"), nullable=False)
    fbid = Column(String(64), nullable=False)
    image_url = Column(Text, nullable=False)
    alt_text = Column(Text, nullable=False, default="", server_default="")
    viewer_width = Column(Integer, nullable=True)
    viewer_height = Column(Integer, nullable=True)
    first_checked_at = Column(DateTime, nullable=True)  # the 30 hours count from here
    last_checked_at = Column(DateTime, nullable=True)
    last_count = Column(Integer, nullable=True)  # reactions at the last readable check
    created_at = Column(DateTime, server_default=func.now(), nullable=False)
