import importlib.util
import pathlib
import uuid

import pytest
from fastapi import APIRouter, Depends
from fastapi.testclient import TestClient
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.authorization import require_platform_admin
from app.core.config import settings
from app.main import app
from app.models import Organization, OrganizationMembership, User
from app.schemas.user import UserCreate, UserResponse
from tests.conftest import TEST_AUTH_SECRET, make_auth_headers


def _make_probe_app_route():
    router = APIRouter()

    @router.get("/__test_platform_probe")
    async def _probe(admin: User = Depends(require_platform_admin)):
        return {"ok": True, "user_id": str(admin.id)}

    return router


@pytest.fixture
def platform_probe_client(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> TestClient:
    monkeypatch.setattr(settings, "AUTH_SECRET_KEY", TEST_AUTH_SECRET)
    router = _make_probe_app_route()
    app.include_router(router)
    original_len = len(app.routes) - len(router.routes)
    try:
        yield client
    finally:
        del app.routes[original_len:]


@pytest.mark.anyio
async def test_platform_admin_default_false_and_hidden_from_user_schemas(
    db_session: AsyncSession,
) -> None:
    user = User(email="default-user@example.com", full_name="Default User")
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)

    assert user.is_platform_admin is False
    assert "is_platform_admin" not in UserCreate.model_fields
    assert "is_platform_admin" not in UserResponse.model_fields

    serialized = UserResponse.model_validate(user).model_dump()
    assert "is_platform_admin" not in serialized


@pytest.mark.anyio
async def test_platform_probe_unauthenticated_returns_401(
    platform_probe_client: TestClient,
) -> None:
    response = platform_probe_client.get("/__test_platform_probe")
    assert response.status_code == 401


@pytest.mark.anyio
async def test_platform_probe_denies_regular_and_org_admin_users(
    db_session: AsyncSession,
    platform_probe_client: TestClient,
) -> None:
    org = Organization(name="Org Admin Test", slug=f"org-admin-{uuid.uuid4().hex[:8]}")
    regular = User(
        email="regular@example.com",
        full_name="Regular User",
        is_active=True,
        is_platform_admin=False,
    )
    org_admin = User(
        email="orgadmin@example.com",
        full_name="Org Admin User",
        is_active=True,
        is_platform_admin=False,
    )
    db_session.add_all([org, regular, org_admin])
    await db_session.flush()
    db_session.add(
        OrganizationMembership(
            organization_id=org.id,
            user_id=org_admin.id,
            role="admin",
        )
    )
    await db_session.commit()

    r_reg = platform_probe_client.get(
        "/__test_platform_probe",
        headers=make_auth_headers(regular.id),
    )
    assert r_reg.status_code == 403

    r_org_admin = platform_probe_client.get(
        "/__test_platform_probe",
        headers=make_auth_headers(org_admin.id),
    )
    assert r_org_admin.status_code == 403


@pytest.mark.anyio
async def test_platform_probe_allows_active_admin_and_immediate_revocation(
    db_session: AsyncSession,
    platform_probe_client: TestClient,
) -> None:
    admin = User(
        email="platadmin@example.com",
        full_name="Platform Admin",
        is_active=True,
        is_platform_admin=True,
    )
    db_session.add(admin)
    await db_session.commit()

    headers = make_auth_headers(admin.id)
    r_ok = platform_probe_client.get("/__test_platform_probe", headers=headers)
    assert r_ok.status_code == 200
    assert r_ok.json() == {"ok": True, "user_id": str(admin.id)}

    # Revoke privilege in DB without issuing a new JWT -> immediate 403
    await db_session.execute(
        update(User).where(User.id == admin.id).values(is_platform_admin=False)
    )
    await db_session.commit()

    r_revoked = platform_probe_client.get("/__test_platform_probe", headers=headers)
    assert r_revoked.status_code == 403


@pytest.mark.anyio
async def test_platform_probe_rejects_inactive_platform_admin(
    db_session: AsyncSession,
    platform_probe_client: TestClient,
) -> None:
    inactive_admin = User(
        email="inactive-plat@example.com",
        full_name="Inactive Platform Admin",
        is_active=False,
        is_platform_admin=True,
    )
    db_session.add(inactive_admin)
    await db_session.commit()

    response = platform_probe_client.get(
        "/__test_platform_probe",
        headers=make_auth_headers(inactive_admin.id),
    )
    assert response.status_code == 401


@pytest.mark.anyio
async def test_public_registration_cannot_assign_platform_admin(
    db_session: AsyncSession,
    client: TestClient,
) -> None:
    email = f"selfreg-{uuid.uuid4().hex[:8]}@example.com"
    response = client.post(
        "/api/v1/auth/register",
        json={
            "email": email,
            "full_name": "Self Registered",
            "password": "StrongPassword!123",
            "organization_name": "Self Org",
            "is_platform_admin": True,
        },
    )
    assert response.status_code in (200, 201, 422)
    if response.status_code in (200, 201):
        from sqlalchemy import select

        created = (
            await db_session.execute(select(User).where(User.email == email))
        ).scalar_one()
        assert created.is_platform_admin is False
        assert "is_platform_admin" not in response.text


def test_migration_0012_lineage_and_reversible() -> None:
    mig_path = (
        pathlib.Path(__file__).resolve().parents[1]
        / "alembic"
        / "versions"
        / "0012_user_platform_admin.py"
    )
    spec = importlib.util.spec_from_file_location("mig_0012", mig_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    assert mod.revision == "0012_user_platform_admin"
    assert mod.down_revision == "0011_worker_heartbeats"
    assert callable(mod.upgrade)
    assert callable(mod.downgrade)

    col = User.__table__.c.is_platform_admin
    assert col.nullable is False
    assert col.server_default is not None
