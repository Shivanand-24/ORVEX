from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ConflictError, UnauthorizedError
from app.core.jwt import create_access_token
from app.core.security import (
    hash_password,
    verify_dummy_password,
    verify_password,
)
from app.models.user import User
from app.repositories.user_repository import user_repository
from app.schemas.auth import LoginRequest, RegisterRequest, TokenResponse

_GENERIC_INVALID_CREDENTIALS = "Invalid email or password."


class AuthService:
    """Business logic for user registration and password-based JWT authentication."""

    async def register_user(self, db: AsyncSession, payload: RegisterRequest) -> User:
        email = payload.email.lower().strip()

        existing = await user_repository.get_by_email(db, email)
        if existing is not None:
            raise ConflictError(f"User with email '{email}' already exists.")

        password_hash = hash_password(payload.password)
        try:
            user = await user_repository.create(
                db,
                email=email,
                full_name=payload.full_name,
                password_hash=password_hash,
                is_active=True,
            )
            await db.commit()
            await db.refresh(user)
            return user
        except IntegrityError:
            await db.rollback()
            raise ConflictError(f"User with email '{email}' already exists.")

    async def login_user(
        self, db: AsyncSession, payload: LoginRequest
    ) -> TokenResponse:
        email = payload.email.lower().strip()
        user = await user_repository.get_by_email(db, email)

        if user is None or not user.password_hash:
            verify_dummy_password(payload.password)
            raise UnauthorizedError(_GENERIC_INVALID_CREDENTIALS)

        password_ok = verify_password(payload.password, user.password_hash)
        if not password_ok or not user.is_active:
            raise UnauthorizedError(_GENERIC_INVALID_CREDENTIALS)

        access_token, expires_in = create_access_token(user.id)
        return TokenResponse(
            access_token=access_token,
            token_type="bearer",
            expires_in=expires_in,
        )


auth_service = AuthService()
