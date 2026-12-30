from pathlib import Path
import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.errors import (
    AppException,
    ForbiddenError,
    UnauthorizedError,
    setup_exception_handlers,
)
from app.models.user import User
from app.schemas.user import UserResponse


@pytest.mark.anyio
async def test_user_model_auth_foundation_defaults(db_session: AsyncSession) -> None:
    user = User(email="seeded@example.com", full_name="Seeded User")
    db_session.add(user)
    await db_session.flush()
    await db_session.refresh(user)

    assert user.password_hash is None
    assert user.is_active is True

    # Ensure UserResponse never exposes password_hash
    resp = UserResponse.model_validate(user)
    dumped = resp.model_dump()
    assert "password_hash" not in dumped


@pytest.mark.anyio
async def test_user_api_does_not_expose_password_hash(
    client: TestClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.core.config import settings
    from app.models.membership import OrganizationMembership
    from app.models.organization import Organization
    from tests.conftest import TEST_AUTH_SECRET, make_auth_headers

    monkeypatch.setattr(settings, "AUTH_SECRET_KEY", TEST_AUTH_SECRET)
    org = Organization(name="Foundation Org", slug="foundation-org")
    admin = User(email="foundation-admin@example.com", full_name="Foundation Admin", is_active=True)
    db_session.add_all([org, admin])
    await db_session.flush()
    db_session.add(
        OrganizationMembership(organization_id=org.id, user_id=admin.id, role="admin")
    )
    await db_session.commit()

    res = client.post(
        "/api/v1/users",
        json={"email": "api-user@example.com", "full_name": "API User"},
        headers=make_auth_headers(admin.id),
    )
    assert res.status_code == 201
    assert "password_hash" not in res.json()


def test_unauthorized_and_forbidden_error_status_codes() -> None:
    unauth = UnauthorizedError("Invalid token")
    assert isinstance(unauth, AppException)
    assert unauth.status_code == 401
    assert unauth.detail == "Invalid token"

    forbid = ForbiddenError("Not an org member")
    assert isinstance(forbid, AppException)
    assert forbid.status_code == 403
    assert forbid.detail == "Not an org member"

    mini_app = FastAPI()
    setup_exception_handlers(mini_app)

    @mini_app.get("/unauth")
    async def _unauth():
        raise UnauthorizedError()

    @mini_app.get("/forbid")
    async def _forbid():
        raise ForbiddenError()

    with TestClient(mini_app) as test_client:
        r1 = test_client.get("/unauth")
        assert r1.status_code == 401
        assert r1.json() == {"detail": "Authentication required"}

        r2 = test_client.get("/forbid")
        assert r2.status_code == 403
        assert r2.json() == {"detail": "Insufficient permissions"}


def test_auth_settings_foundation_and_production_validation() -> None:
    dev_settings = Settings(_env_file=None)
    assert dev_settings.AUTH_SECRET_KEY is None
    assert dev_settings.ACCESS_TOKEN_EXPIRE_MINUTES == 60

    with pytest.raises(ValidationError, match="ACCESS_TOKEN_EXPIRE_MINUTES"):
        Settings(_env_file=None, ACCESS_TOKEN_EXPIRE_MINUTES=0)

    # Production rejects missing, blank, weak, or short secrets without echoing the secret
    with pytest.raises(ValidationError, match="AUTH_SECRET_KEY"):
        Settings(_env_file=None, APP_ENV="production", AUTH_SECRET_KEY=None)

    weak_secret = "changeme"
    with pytest.raises(ValidationError, match="AUTH_SECRET_KEY") as exc_info:
        Settings(_env_file=None, APP_ENV="production", AUTH_SECRET_KEY=weak_secret)
    assert weak_secret not in exc_info.value.errors()[0]["msg"]

    short_secret = "too-short-secret"
    with pytest.raises(ValidationError, match="AUTH_SECRET_KEY") as exc_info2:
        Settings(_env_file=None, APP_ENV="production", AUTH_SECRET_KEY=short_secret)
    assert short_secret not in exc_info2.value.errors()[0]["msg"]

    strong_prod = Settings(
        _env_file=None,
        APP_ENV="production",
        AUTH_SECRET_KEY="a" * 32,
        DATABASE_URL="postgresql+asyncpg://orvex_prod:StrongProdPass!92@db.internal:5432/orvex",
        SYNC_DATABASE_URL="postgresql+psycopg2://orvex_prod:StrongProdPass!92@db.internal:5432/orvex",
    )
    assert strong_prod.AUTH_SECRET_KEY == "a" * 32


def test_alembic_0007_linear_head_and_revises_0006() -> None:
    backend_dir = Path(__file__).resolve().parents[1]
    alembic_cfg = Config(str(backend_dir / "alembic.ini"))
    alembic_cfg.set_main_option("script_location", str(backend_dir / "alembic"))
    script = ScriptDirectory.from_config(alembic_cfg)

    heads = script.get_heads()
    assert len(heads) == 1
    assert "0007_user_auth_fields" in [
        r.revision for r in script.walk_revisions(base="0006_assistant_message_citations", head=heads[0])
    ]

    rev = script.get_revision("0007_user_auth_fields")
    assert rev is not None
    assert rev.down_revision == "0006_assistant_message_citations"
