from pydantic import BaseModel, EmailStr, Field, field_validator

from app.core.security import (
    PASSWORD_MAX_LENGTH,
    PASSWORD_MIN_LENGTH,
    validate_password_policy,
)


class RegisterRequest(BaseModel):
    """Request payload for registering a new user account."""

    email: EmailStr = Field(..., description="User's unique email address")
    full_name: str = Field(..., min_length=1, max_length=255, description="User's full name")
    password: str = Field(
        ...,
        min_length=PASSWORD_MIN_LENGTH,
        max_length=PASSWORD_MAX_LENGTH,
        description="Account password (hashed with Argon2; never stored in plaintext)",
    )

    @field_validator("full_name")
    @classmethod
    def validate_full_name_not_blank(cls, v: str) -> str:
        stripped = v.strip()
        if not stripped:
            raise ValueError("Full name cannot be blank.")
        return stripped

    @field_validator("password")
    @classmethod
    def validate_password(cls, v: str) -> str:
        return validate_password_policy(v)


class LoginRequest(BaseModel):
    """Request payload for email/password authentication."""

    email: EmailStr = Field(..., description="Registered email address")
    password: str = Field(
        ...,
        min_length=1,
        max_length=PASSWORD_MAX_LENGTH,
        description="Account password",
    )


class TokenResponse(BaseModel):
    """Bearer access token response returned on successful authentication."""

    access_token: str
    token_type: str = "bearer"
    expires_in: int = Field(..., description="Token lifetime in seconds")
