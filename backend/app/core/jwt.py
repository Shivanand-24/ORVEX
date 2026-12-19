from datetime import datetime, timedelta, timezone
from typing import Any
import uuid
import jwt

from app.core.config import settings
from app.core.errors import AppException, UnauthorizedError

JWT_ALGORITHM = "HS256"
ALLOWED_JWT_ALGORITHMS = (JWT_ALGORITHM,)
REQUIRED_JWT_CLAIMS = ("sub", "exp", "iat", "jti")


class AuthConfigurationError(AppException):
    """Raised when server-side authentication signing settings are missing or invalid."""

    def __init__(
        self, detail: str = "Authentication is not properly configured."
    ) -> None:
        super().__init__(status_code=500, detail=detail)


def _resolve_signing_key(secret_key: str | None = None) -> str:
    raw_key = settings.AUTH_SECRET_KEY if secret_key is None else secret_key
    key = (raw_key or "").strip()
    if not key:
        raise AuthConfigurationError()
    return key


def create_access_token(
    user_id: uuid.UUID,
    *,
    secret_key: str | None = None,
    expires_minutes: int | None = None,
) -> tuple[str, int]:
    """Create a signed HS256 JWT access token and return (token, expires_in_seconds)."""
    key = _resolve_signing_key(secret_key)
    ttl_minutes = (
        settings.ACCESS_TOKEN_EXPIRE_MINUTES
        if expires_minutes is None
        else expires_minutes
    )
    if ttl_minutes <= 0:
        raise AuthConfigurationError("Token expiration must be greater than 0 minutes.")

    now = datetime.now(timezone.utc)
    expires_at = now + timedelta(minutes=ttl_minutes)
    payload: dict[str, Any] = {
        "sub": str(user_id),
        "iat": int(now.timestamp()),
        "exp": int(expires_at.timestamp()),
        "jti": str(uuid.uuid4()),
    }
    token = jwt.encode(payload, key, algorithm=JWT_ALGORITHM)
    return token, ttl_minutes * 60


def decode_access_token(
    token: str,
    *,
    secret_key: str | None = None,
) -> dict[str, Any]:
    """Verify and decode an HS256 JWT access token, enforcing required claims."""
    key = _resolve_signing_key(secret_key)
    if not isinstance(token, str) or not token.strip():
        raise UnauthorizedError("Invalid or expired authentication token.")

    try:
        payload = jwt.decode(
            token.strip(),
            key,
            algorithms=list(ALLOWED_JWT_ALGORITHMS),
            options={"require": list(REQUIRED_JWT_CLAIMS)},
        )
        # Validate claim formats strictly
        uuid.UUID(str(payload["sub"]))
        jti = str(payload["jti"]).strip()
        if not jti:
            raise ValueError("Missing jti claim")
        uuid.UUID(jti)
        return payload
    except (jwt.PyJWTError, ValueError, TypeError):
        raise UnauthorizedError("Invalid or expired authentication token.")
