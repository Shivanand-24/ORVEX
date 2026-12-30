import uuid
import pytest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, settings
from app.core.jwt import create_access_token
from app.db.session import engine, get_db_session
from app.main import app, lifespan
from app.models.audit import AuditLog
from app.models.membership import OrganizationMembership
from app.models.user import User
from tests.conftest import TEST_AUTH_SECRET, ensure_admin_user_and_headers


def _auth_headers(user_id) -> dict[str, str]:
    token, _ = create_access_token(user_id, secret_key=TEST_AUTH_SECRET)
    return {"Authorization": f"Bearer {token}"}


# =========================================================
# TASK 1 — Conversation SQL Pagination & Total Count
# =========================================================


@pytest.mark.anyio
async def test_conversation_pagination_filters_in_sql_and_reports_total(
    client: TestClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(settings, "AUTH_SECRET_KEY", TEST_AUTH_SECRET)

    admin, admin_headers = await ensure_admin_user_and_headers(
        db_session, email="p7-admin@example.com", full_name="P7 Admin"
    )
    member = User(email="p7-member@example.com", full_name="P7 Member", is_active=True)
    db_session.add(member)
    await db_session.commit()
    await db_session.refresh(member)
    member_headers = _auth_headers(member.id)

    org1 = client.post(
        "/api/v1/organizations",
        json={"name": "P7 Org 1", "slug": "p7-org-1"},
        headers=admin_headers,
    ).json()
    org1_id = org1["id"]

    org2 = client.post(
        "/api/v1/organizations",
        json={"name": "P7 Org 2", "slug": "p7-org-2"},
        headers=admin_headers,
    ).json()
    org2_id = org2["id"]

    db_session.add(
        OrganizationMembership(
            organization_id=uuid.UUID(org1["id"]),
            user_id=member.id,
            role="member",
        )
    )
    await db_session.commit()

    # Admin creates 4 conversations in Org 1 and 1 in Org 2
    for i in range(4):
        client.post(
            "/api/v1/assistant/conversations",
            json={"organization_id": org1_id, "title": f"Admin Chat {i}"},
            headers=admin_headers,
        )
    client.post(
        "/api/v1/assistant/conversations",
        json={"organization_id": org2_id, "title": "Org 2 Secret Chat"},
        headers=admin_headers,
    )

    # Member creates 3 conversations in Org 1
    for i in range(3):
        client.post(
            "/api/v1/assistant/conversations",
            json={"organization_id": org1_id, "title": f"Member Chat {i}"},
            headers=member_headers,
        )

    # Admin sees all 7 in Org 1 and never Org 2
    admin_res = client.get(
        f"/api/v1/assistant/conversations?organization_id={org1_id}&skip=0&limit=10",
        headers=admin_headers,
    )
    assert admin_res.status_code == 200
    assert admin_res.headers["X-Total-Count"] == "7"
    assert len(admin_res.json()) == 7
    assert "Org 2 Secret Chat" not in [c["title"] for c in admin_res.json()]

    # Member page 1 (limit=2) returns exactly 2 of member's own conversations, total=3
    page1 = client.get(
        f"/api/v1/assistant/conversations?organization_id={org1_id}&skip=0&limit=2",
        headers=member_headers,
    )
    assert page1.status_code == 200
    assert page1.headers["X-Total-Count"] == "3"
    p1_items = page1.json()
    assert len(p1_items) == 2
    assert all(item["user_id"] == str(member.id) for item in p1_items)

    # Member page 2 (skip=2, limit=2) returns remaining 1 conversation, total=3
    page2 = client.get(
        f"/api/v1/assistant/conversations?organization_id={org1_id}&skip=2&limit=2",
        headers=member_headers,
    )
    assert page2.status_code == 200
    assert page2.headers["X-Total-Count"] == "3"
    p2_items = page2.json()
    assert len(p2_items) == 1
    assert p2_items[0]["user_id"] == str(member.id)
    assert {c["id"] for c in p1_items}.isdisjoint({c["id"] for c in p2_items})

    # Member cannot access Org 2
    denied = client.get(
        f"/api/v1/assistant/conversations?organization_id={org2_id}",
        headers=member_headers,
    )
    assert denied.status_code == 403


# =========================================================
# TASK 2 — Sanitized Database Health Endpoint
# =========================================================


def test_database_health_sanitizes_internal_errors():
    class _FailingSession:
        async def execute(self, *_args, **_kwargs):
            raise RuntimeError(
                "connection failed: postgresql://orvex_user:supersecret@db-internal:5432/orvex_db"
            )

    async def _override_db():
        yield _FailingSession()

    previous = app.dependency_overrides.get(get_db_session)
    app.dependency_overrides[get_db_session] = _override_db
    try:
        test_client = TestClient(app)
        res = test_client.get("/api/v1/health/db")
        assert res.status_code == 503
        data = res.json()
        assert data == {
            "status": "error",
            "database": "PostgreSQL",
            "connected": False,
            "details": "Database connection unavailable.",
        }
        body = res.text
        assert "supersecret" not in body
        assert "db-internal" not in body
        assert "orvex_user" not in body
    finally:
        if previous is not None:
            app.dependency_overrides[get_db_session] = previous
        else:
            app.dependency_overrides.pop(get_db_session, None)


# =========================================================
# TASK 3 — Workflow Audit Actor & Previous Status
# =========================================================


@pytest.mark.anyio
async def test_workflow_audit_records_actual_actor_and_previous_status(
    client: TestClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(settings, "AUTH_SECRET_KEY", TEST_AUTH_SECRET)

    creator, creator_headers = await ensure_admin_user_and_headers(
        db_session, email="wf-creator@example.com", full_name="WF Creator"
    )
    actor = User(email="wf-actor@example.com", full_name="WF Actor", is_active=True)
    db_session.add(actor)
    await db_session.commit()
    await db_session.refresh(actor)
    actor_headers = _auth_headers(actor.id)

    org = client.post(
        "/api/v1/organizations",
        json={"name": "Audit WF Org", "slug": "audit-wf-org"},
        headers=creator_headers,
    ).json()
    org_id = org["id"]

    db_session.add(
        OrganizationMembership(
            organization_id=uuid.UUID(org["id"]),
            user_id=actor.id,
            role="member",
        )
    )
    await db_session.commit()

    wf = client.post(
        "/api/v1/workflows",
        json={
            "organization_id": org_id,
            "name": "Audit Target WF",
            "description": "Initial",
            "status": "Draft",
            "trigger_type": "Manual",
        },
        headers=creator_headers,
    ).json()
    wf_id = wf["id"]

    # Second member updates, toggles twice, and deletes workflow
    upd_res = client.patch(
        f"/api/v1/workflows/{wf_id}?organization_id={org_id}",
        json={"name": "Updated WF Name"},
        headers=actor_headers,
    )
    assert upd_res.status_code == 200

    toggle1 = client.post(
        f"/api/v1/workflows/{wf_id}/toggle-status?organization_id={org_id}",
        headers=actor_headers,
    )
    assert toggle1.status_code == 200
    assert toggle1.json()["status"] == "Active"

    toggle2 = client.post(
        f"/api/v1/workflows/{wf_id}/toggle-status?organization_id={org_id}",
        headers=actor_headers,
    )
    assert toggle2.status_code == 200
    assert toggle2.json()["status"] == "Paused"

    del_res = client.delete(
        f"/api/v1/workflows/{wf_id}?organization_id={org_id}",
        headers=actor_headers,
    )
    assert del_res.status_code == 204

    logs_res = await db_session.execute(
        select(AuditLog)
        .where(AuditLog.organization_id == uuid.UUID(org["id"]))
        .order_by(AuditLog.created_at.asc())
    )
    logs = list(logs_res.scalars().all())
    by_action = {}
    for log in logs:
        by_action.setdefault(log.action, []).append(log)

    assert by_action["workflow.created"][0].actor_id == creator.id
    assert by_action["workflow.updated"][0].actor_id == actor.id
    assert by_action["workflow.deleted"][0].actor_id == actor.id

    toggles = by_action["workflow.status_toggled"]
    assert len(toggles) == 2
    assert toggles[0].actor_id == actor.id
    assert toggles[0].details["previous_status"] == "Draft"
    assert toggles[0].details["new_status"] == "Active"
    assert toggles[1].actor_id == actor.id
    assert toggles[1].details["previous_status"] == "Active"
    assert toggles[1].details["new_status"] == "Paused"


# =========================================================
# TASK 4 — Engine Pool & Lifespan Shutdown
# =========================================================


@pytest.mark.anyio
async def test_lifespan_disposes_database_engine_on_shutdown():
    fake_engine = SimpleNamespace(dispose=AsyncMock())
    with patch("app.main.engine", fake_engine):
        async with lifespan(app):
            fake_engine.dispose.assert_not_awaited()
        fake_engine.dispose.assert_awaited_once()


def test_engine_enables_pool_pre_ping():
    assert getattr(engine.pool, "_pre_ping", False) is True


# =========================================================
# TASK 5 — Production Database Credential Validation
# =========================================================


def test_production_db_credentials_valid_succeeds():
    cfg = Settings(
        _env_file=None,
        APP_ENV="production",
        AUTH_SECRET_KEY="a" * 40,
        DATABASE_URL="postgresql+asyncpg://orvex_prod:StrongProdPass!92@db.internal:5432/orvex",
        SYNC_DATABASE_URL="postgresql+psycopg2://orvex_prod:StrongProdPass!92@db.internal:5432/orvex",
    )
    assert cfg.APP_ENV == "production"


def test_production_rejects_default_dev_db_password_without_leaking():
    with pytest.raises(ValidationError) as exc_info:
        Settings(
            _env_file=None,
            APP_ENV="production",
            AUTH_SECRET_KEY="a" * 40,
            DATABASE_URL="postgresql+asyncpg://orvex_user:orvex_dev_secret@localhost:5432/orvex_db",
            SYNC_DATABASE_URL="postgresql+psycopg2://orvex_prod:StrongProdPass!92@db.internal:5432/orvex",
        )
    assert "orvex_dev_secret" not in str(exc_info.value)


def test_production_rejects_missing_db_credentials():
    with pytest.raises(ValidationError):
        Settings(
            _env_file=None,
            APP_ENV="production",
            AUTH_SECRET_KEY="a" * 40,
            DATABASE_URL="postgresql+asyncpg://localhost:5432/orvex_db",
            SYNC_DATABASE_URL="postgresql+psycopg2://orvex_prod:StrongProdPass!92@db.internal:5432/orvex",
        )


def test_development_mode_allows_default_db_credentials():
    cfg = Settings(
        _env_file=None,
        APP_ENV="development",
    )
    assert cfg.APP_ENV == "development"
