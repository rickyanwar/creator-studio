import logging

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker, DeclarativeBase
from app.config import get_settings

logger = logging.getLogger(__name__)
settings = get_settings()

engine = create_engine(
    settings.database_url,
    pool_pre_ping=True,
    pool_size=10,
    max_overflow=20,
)

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


class Base(DeclarativeBase):
    pass


def release_read_tx(db) -> bool:
    """End the current transaction before slow network work, but only when it holds no pending ORM changes. Returns True when released."""
    if db is None or not callable(getattr(db, "in_transaction", None)):
        return False
    if not db.in_transaction():
        return False
    if getattr(db, "new", None) or getattr(db, "dirty", None) or getattr(db, "deleted", None):
        logger.debug("Skipping release_read_tx: session has pending ORM changes")
        return False
    db.commit()  # read-only transaction: commit just ends it; loaded objects are expired and reload on next access
    return True


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
