"""Admin-only endpoints for managing gallery_editor accounts."""

import re
from datetime import datetime, timezone
from typing import Optional

import bcrypt as _bcrypt
from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel, field_validator
from sqlalchemy.exc import IntegrityError

from app.api.deps import CurrentUser, DB
from app.models.users import User

router = APIRouter(prefix="/users", tags=["users"])

_USERNAME_RE = re.compile(r"[A-Za-z0-9._-]{3,64}")
_EDITOR_ROLE = "gallery_editor"


def _validate_username(value: str) -> str:
    if not isinstance(value, str) or not _USERNAME_RE.fullmatch(value):
        raise ValueError("Username must be 3-64 characters matching [A-Za-z0-9._-]")
    return value


def _validate_password(value: str) -> str:
    if not isinstance(value, str) or not (10 <= len(value) <= 72):
        raise ValueError("Password must be 10-72 characters")
    if len(value.encode("utf-8")) > 72:
        raise ValueError("Password must be at most 72 bytes")
    return value


def _hash_password(password: str) -> str:
    return _bcrypt.hashpw(password.encode("utf-8"), _bcrypt.gensalt()).decode("utf-8")


def _utc_dt(value: Optional[datetime]) -> Optional[datetime]:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


class UserCreate(BaseModel):
    username: str
    password: str

    @field_validator("username")
    @classmethod
    def check_username(cls, v: str) -> str:
        return _validate_username(v)

    @field_validator("password")
    @classmethod
    def check_password(cls, v: str) -> str:
        return _validate_password(v)


class UserUpdate(BaseModel):
    is_active: Optional[bool] = None
    password: Optional[str] = None

    @field_validator("password")
    @classmethod
    def check_password(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        return _validate_password(v)


class UserOut(BaseModel):
    id: int
    username: str
    role: str
    is_active: bool
    last_login_at: Optional[datetime] = None
    created_at: datetime


def _serialize_user(user: User) -> UserOut:
    return UserOut(
        id=user.id,
        username=user.username,
        role=user.role,
        is_active=user.is_active,
        last_login_at=_utc_dt(user.last_login_at),
        created_at=_utc_dt(user.created_at),
    )


@router.get("", response_model=list[UserOut])
def list_users(db: DB, _: CurrentUser):
    """List gallery_editor accounts only. Admin accounts are never listed here."""
    users = (
        db.query(User)
        .filter(User.role == _EDITOR_ROLE)
        .order_by(User.id.asc())
        .all()
    )
    return [_serialize_user(u) for u in users]


@router.post("", response_model=UserOut)
def create_user(body: UserCreate, db: DB, _: CurrentUser):
    """Create a gallery_editor account. Role is always forced to gallery_editor."""
    if db.query(User).filter(User.username == body.username).first():
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Username already exists")

    user = User(
        username=body.username,
        password_hash=_hash_password(body.password),
        role=_EDITOR_ROLE,
        is_active=True,
    )
    db.add(user)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Username already exists")
    db.refresh(user)
    return _serialize_user(user)


@router.patch("/{user_id}", response_model=UserOut)
def update_user(user_id: int, body: UserUpdate, db: DB, _: CurrentUser):
    """Update a gallery_editor account's active state or password.

    Admin accounts return 404 here. Deactivating a user revokes active tokens
    immediately on the next request; after a password reset, existing JWTs
    remain valid until they expire.
    """
    user = db.query(User).filter(User.id == user_id, User.role == _EDITOR_ROLE).first()
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")

    if "is_active" in body.model_fields_set:
        if body.is_active is None:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="is_active cannot be null")
        user.is_active = body.is_active

    if "password" in body.model_fields_set:
        if body.password is None:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="password cannot be null")
        user.password_hash = _hash_password(body.password)

    db.commit()
    db.refresh(user)
    return _serialize_user(user)
