"""FastAPI dependency injection helpers."""

from datetime import datetime, timezone, timedelta
from typing import Annotated

from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from jose import JWTError, jwt
from sqlalchemy.orm import Session

from app.config import get_settings
from app.database import get_db
from app.services import api_tokens
from app.models.api_tokens import ApiToken
from app.models.users import User

settings = get_settings()
_bearer = HTTPBearer()


def _authenticated_user(
    credentials: HTTPAuthorizationCredentials,
    db: Session,
) -> User:
    """Validate JWT and load the active User row from the database.

    Role and active status are always read from the DB so deactivating a user
    revokes access immediately. Existing JWTs remain valid after a password
    change until their exp timestamp.
    """
    token = credentials.credentials
    try:
        payload = jwt.decode(token, settings.secret_key, algorithms=[settings.jwt_algorithm])
        username: str = payload.get("sub")
        exp: int = payload.get("exp", 0)
        if not username:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token")
        if datetime.now(timezone.utc).timestamp() > exp:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Token expired")
    except JWTError:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token")

    user = db.query(User).filter(User.username == username).first()
    if not user or not user.is_active:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token")
    return user


def get_current_user(
    credentials: Annotated[HTTPAuthorizationCredentials, Depends(_bearer)],
    db: Session = Depends(get_db),
) -> str:
    """Validate JWT and require an active admin user, returning the username."""
    user = _authenticated_user(credentials, db)
    if user.role != "admin":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Admin access required")
    return user.username


def get_gallery_user(
    credentials: Annotated[HTTPAuthorizationCredentials, Depends(_bearer)],
    db: Session = Depends(get_db),
) -> User:
    """Validate JWT and allow active admin or gallery_editor users."""
    user = _authenticated_user(credentials, db)
    if user.role not in ("admin", "gallery_editor"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Gallery access required")
    return user


CurrentUser = Annotated[str, Depends(get_current_user)]
GalleryUser = Annotated[User, Depends(get_gallery_user)]
DB = Annotated[Session, Depends(get_db)]

def require_hermes_scope(*scopes: str):
    """API-token auth; the token needs at least one of the given scopes."""
    def dependency(
        credentials: Annotated[HTTPAuthorizationCredentials, Depends(_bearer)],
        db: Session = Depends(get_db)
    ) -> ApiToken:
        token = api_tokens.verify(db, credentials.credentials)
        if not token:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or revoked token")
        
        if not any(scope in token.scopes for scope in scopes):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Missing required scope")
        
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        if not token.last_used_at or (now - token.last_used_at) > timedelta(minutes=1):
            token.last_used_at = now
            db.commit()
            
        return token
    return dependency

