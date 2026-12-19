from datetime import datetime, timedelta, timezone
import uuid
import jwt as pyjwt
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.errors import UnauthorizedError
from app.core.jwt import (
    AuthConfigurationError,
    JWT_ALGORITHM,
    create_access_token,
    decode_access_token,
)
from app.core.security import (
    PASSWORD_MAX_LENGTH,
    hash_password,
    verify_password,
)
from app.models.user import User

TEST_SECRET = "test-only-auth-signing-key-with-more-than-32-chars!"
OTHER_SECRET = "other-test-signing-key-with-more-than-32-characters!"
GENERIC_LOGIN_ERROR = "Invalid email or password."


def test_password_hashing_and_verification() -> None:
    raw = "StrongPass!2026"
    hashed = hash_password(raw)

    assert hashed != raw
    assert hashed.startswith("$argon2")
    assert verify_password(raw, hashed) is True
    assert verify_password("WrongPassword!2026", hashed) is False
    assert verify_password(raw, None) is False
    assert verify_password(raw, "") is False
    assert verify_password(raw, "not-a-valid-hash") is False
    assert verify_password("", hashed) is False
    assert verify_password("x" * (PASSWORD_MAX_LENGTH + 1), hashed) is False


def test_password_policy_validation() -> None:
    with pytest.raises(ValueError):
        hash_password("   ")
    with pytest.raises(ValueError):
        hash_password("short")
    with pytest.raises(ValueError):
        hash_password("a" * (PASSWORD_MAX_LENGTH + 1))


def test_jwt_create_and_decode_valid_token() -> None:
    user_id = uuid.uuid4()
    token, expires_in = create_access_token(
        user_id, secret_key=TEST_SECRET, expires_minutes=30
    )

    assert isinstance(token, str) and len(token) > 20
    assert expires_in == 1800

    payload = decode_access_token(token, secret_key=TEST_SECRET)
    assert payload["sub"] == str(user_id)
    assert "exp" in payload
    assert "iat" in payload
    assert "jti" in payload
    uuid.UUID(payload["jti"])


def test_jwt_rejects_expired_invalid_signature_malformed_and_missing_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_id = uuid.uuid4()
    now = datetime.now(timezone.utc)

    # Expired token
    expired_token = pyjwt.encode(
        {
            "sub": str(user_id),
            "iat": int((now - timedelta(hours=2)).timestamp()),
            "exp": int((now - timedelta(hours=1)).timestamp()),
            "jti": str(uuid.uuid4()),
        },
        TEST_SECRET,
        algorithm=JWT_ALGORITHM,
    )
    with pytest.raises(UnauthorizedError):
        decode_access_token(expired_token, secret_key=TEST_SECRET)

    # Invalid signature
    valid_token, _ = create_access_token(user_id, secret_key=TEST_SECRET)
    with pytest.raises(UnauthorizedError):
        decode_access_token(valid_token, secret_key=OTHER_SECRET)

    # Malformed token
    with pytest.raises(UnauthorizedError):
        decode_access_token("not.a.valid.jwt", secret_key=TEST_SECRET)

    # Disallowed algorithm
    hs512_token = pyjwt.encode(
        {
            "sub": str(user_id),
            "iat": int(now.timestamp()),
            "exp": int((now + timedelta(minutes=15)).timestamp()),
            "jti": str(uuid.uuid4()),
        },
        "h" * 64,
        algorithm="HS512",
    )
    with pytest.raises(UnauthorizedError):
        decode_access_token(hs512_token, secret_key=TEST_SECRET)

    # Missing required claim (jti)
    missing_jti_token = pyjwt.encode(
        {
            "sub": str(user_id),
            "iat": int(now.timestamp()),
            "exp": int((now + timedelta(minutes=15)).timestamp()),
        },
        TEST_SECRET,
        algorithm=JWT_ALGORITHM,
    )
    with pytest.raises(UnauthorizedError):
        decode_access_token(missing_jti_token, secret_key=TEST_SECRET)

    # Missing AUTH_SECRET_KEY fails explicitly (no hardcoded fallback)
    monkeypatch.setattr(settings, "AUTH_SECRET_KEY", None)
    with pytest.raises(AuthConfigurationError):
        create_access_token(user_id)
    with pytest.raises(AuthConfigurationError):
        decode_access_token(valid_token)


@pytest.mark.anyio
async def test_register_success_and_duplicate_email(
    client: TestClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "AUTH_SECRET_KEY", TEST_SECRET)

    resp = client.post(
        "/api/v1/auth/register",
        json={
            "email": "  Alice@Example.com  ",
            "full_name": "  Alice Mercer  ",
            "password": "StrongPassword!1",
        },
    )
    assert resp.status_code == 201
    data = resp.json()
    assert data["email"] == "alice@example.com"
    assert data["full_name"] == "Alice Mercer"
    assert "password_hash" not in data
    assert "password" not in data

    # Verify Argon2 hash persisted and account is active
    result = await db_session.execute(
        select(User).where(User.email == "alice@example.com")
    )
    db_user = result.scalar_one()
    assert db_user.is_active is True
    assert db_user.password_hash is not None
    assert db_user.password_hash.startswith("$argon2")
    assert db_user.password_hash != "StrongPassword!1"

    # Duplicate email (case-insensitive)
    dup_resp = client.post(
        "/api/v1/auth/register",
        json={
            "email": "ALICE@example.com",
            "full_name": "Alice Duplicate",
            "password": "AnotherStrongPassword!2",
        },
    )
    assert dup_resp.status_code == 409


@pytest.mark.anyio
async def test_login_scenarios(
    client: TestClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "AUTH_SECRET_KEY", TEST_SECRET)

    # Register active user
    reg = client.post(
        "/api/v1/auth/register",
        json={
            "email": "bob@example.com",
            "full_name": "Bob Builder",
            "password": "ValidPassword!1",
        },
    )
    assert reg.status_code == 201

    # Successful login
    ok = client.post(
        "/api/v1/auth/login",
        json={"email": "BOB@example.com", "password": "ValidPassword!1"},
    )
    assert ok.status_code == 200
    body = ok.json()
    assert body["token_type"] == "bearer"
    assert isinstance(body["access_token"], str) and len(body["access_token"]) > 20
    assert body["expires_in"] == settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60

    # Incorrect password
    bad_pw = client.post(
        "/api/v1/auth/login",
        json={"email": "bob@example.com", "password": "WrongPassword!9"},
    )
    assert bad_pw.status_code == 401
    assert bad_pw.json()["detail"] == GENERIC_LOGIN_ERROR

    # Unknown email (same generic error)
    unknown = client.post(
        "/api/v1/auth/login",
        json={"email": "nobody@example.com", "password": "WrongPassword!9"},
    )
    assert unknown.status_code == 401
    assert unknown.json()["detail"] == GENERIC_LOGIN_ERROR

    # Existing user with NULL password_hash
    legacy_user = User(
        email="legacy@example.com",
        full_name="Legacy User",
        password_hash=None,
        is_active=True,
    )
    db_session.add(legacy_user)
    await db_session.commit()

    legacy_login = client.post(
        "/api/v1/auth/login",
        json={"email": "legacy@example.com", "password": "AnyPassword!1"},
    )
    assert legacy_login.status_code == 401
    assert legacy_login.json()["detail"] == GENERIC_LOGIN_ERROR

    # Inactive user
    inactive_user = User(
        email="inactive@example.com",
        full_name="Inactive User",
        password_hash=hash_password("InactivePass!1"),
        is_active=False,
    )
    db_session.add(inactive_user)
    await db_session.commit()

    inactive_login = client.post(
        "/api/v1/auth/login",
        json={"email": "inactive@example.com", "password": "InactivePass!1"},
    )
    assert inactive_login.status_code == 401
    assert inactive_login.json()["detail"] == GENERIC_LOGIN_ERROR


@pytest.mark.anyio
async def test_get_me_authentication_and_rejection_cases(
    client: TestClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "AUTH_SECRET_KEY", TEST_SECRET)

    # Register & login
    reg = client.post(
        "/api/v1/auth/register",
        json={
            "email": "carol@example.com",
            "full_name": "Carol Danvers",
            "password": "CarolPassword!1",
        },
    )
    assert reg.status_code == 201
    carol_id = reg.json()["id"]

    login_resp = client.post(
        "/api/v1/auth/login",
        json={"email": "carol@example.com", "password": "CarolPassword!1"},
    )
    token = login_resp.json()["access_token"]

    # Valid Bearer token (client-supplied user_id query param is ignored)
    me = client.get(
        f"/api/v1/auth/me?user_id={uuid.uuid4()}",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert me.status_code == 200
    me_data = me.json()
    assert me_data["id"] == carol_id
    assert me_data["email"] == "carol@example.com"
    assert "password_hash" not in me_data

    # Missing token
    missing = client.get("/api/v1/auth/me")
    assert missing.status_code == 401

    # Malformed token
    malformed = client.get(
        "/api/v1/auth/me",
        headers={"Authorization": "Bearer not-a-jwt"},
    )
    assert malformed.status_code == 401

    # Invalid signature token
    forged, _ = create_access_token(uuid.UUID(carol_id), secret_key=OTHER_SECRET)
    invalid_sig = client.get(
        "/api/v1/auth/me",
        headers={"Authorization": f"Bearer {forged}"},
    )
    assert invalid_sig.status_code == 401

    # Expired token
    now = datetime.now(timezone.utc)
    expired = pyjwt.encode(
        {
            "sub": carol_id,
            "iat": int((now - timedelta(hours=2)).timestamp()),
            "exp": int((now - timedelta(hours=1)).timestamp()),
            "jti": str(uuid.uuid4()),
        },
        TEST_SECRET,
        algorithm=JWT_ALGORITHM,
    )
    exp_resp = client.get(
        "/api/v1/auth/me",
        headers={"Authorization": f"Bearer {expired}"},
    )
    assert exp_resp.status_code == 401

    # Deactivate user after token issuance
    result = await db_session.execute(
        select(User).where(User.id == uuid.UUID(carol_id))
    )
    carol = result.scalar_one()
    carol.is_active = False
    await db_session.commit()

    deactivated = client.get(
        "/api/v1/auth/me",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert deactivated.status_code == 401
