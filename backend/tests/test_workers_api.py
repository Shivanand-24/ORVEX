import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models import Organization, OrganizationMembership, User
from app.repositories.worker_heartbeat_repository import worker_heartbeat_repository
from tests.conftest import TEST_AUTH_SECRET, make_auth_headers

FORBIDDEN_KEYS = frozenset(
    {
        "worker_id",
        "hostname",
        "host",
        "pid",
        "organization_id",
        "payload",
        "request_id",
    }
)


def _assert_no_forbidden_keys_recursive(obj: Any, forbidden_values: tuple[str, ...] = ()) -> None:
    if isinstance(obj, dict):
        for key, value in obj.items():
            assert key not in FORBIDDEN_KEYS, f"Forbidden key leaked: {key}"
            _assert_no_forbidden_keys_recursive(value, forbidden_values)
    elif isinstance(obj, list):
        for item in obj:
            _assert_no_forbidden_keys_recursive(item, forbidden_values)
    elif isinstance(obj, str):
        for marker in forbidden_values:
            assert marker not in obj, f"Forbidden value leaked: {marker}"


@pytest.fixture
def auth_client(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setattr(settings, "AUTH_SECRET_KEY", TEST_AUTH_SECRET)
    return client


async def _create_platform_admin(db_session: AsyncSession) -> User:
    admin = User(
        email=f"plat-{uuid.uuid4().hex[:8]}@example.com",
        full_name="Platform Admin",
        is_active=True,
        is_platform_admin=True,
    )
    db_session.add(admin)
    await db_session.commit()
    return admin


@pytest.mark.anyio
async def test_workers_endpoints_require_authentication(auth_client: TestClient) -> None:
    fake_id = uuid.uuid4()
    for path in ("/api/v1/workers/summary", "/api/v1/workers", f"/api/v1/workers/{fake_id}"):
        resp = auth_client.get(path, headers={"X-Request-ID": "req-unauth-1"})
        assert resp.status_code == 401
        assert resp.headers["X-Request-ID"] == "req-unauth-1"


@pytest.mark.anyio
async def test_workers_endpoints_deny_regular_and_org_admin_users(
    db_session: AsyncSession,
    auth_client: TestClient,
) -> None:
    org = Organization(name="Tenant Only Org", slug=f"tenant-only-{uuid.uuid4().hex[:8]}")
    regular = User(
        email="w-reg@example.com",
        full_name="Regular",
        is_active=True,
        is_platform_admin=False,
    )
    org_admin = User(
        email="w-orgadmin@example.com",
        full_name="Org Admin",
        is_active=True,
        is_platform_admin=False,
    )
    inactive_plat = User(
        email="w-inactive@example.com",
        full_name="Inactive Platform",
        is_active=False,
        is_platform_admin=True,
    )
    db_session.add_all([org, regular, org_admin, inactive_plat])
    await db_session.flush()
    db_session.add(
        OrganizationMembership(
            organization_id=org.id,
            user_id=org_admin.id,
            role="admin",
        )
    )
    await db_session.commit()

    fake_id = uuid.uuid4()
    paths = ("/api/v1/workers/summary", "/api/v1/workers", f"/api/v1/workers/{fake_id}")
    for path in paths:
        assert auth_client.get(path, headers=make_auth_headers(regular.id)).status_code == 403
        assert auth_client.get(path, headers=make_auth_headers(org_admin.id)).status_code == 403
        assert auth_client.get(path, headers=make_auth_headers(inactive_plat.id)).status_code == 401


@pytest.mark.anyio
async def test_workers_empty_fleet_summary_and_list(
    db_session: AsyncSession,
    auth_client: TestClient,
) -> None:
    admin = await _create_platform_admin(db_session)
    headers = {**make_auth_headers(admin.id), "X-Request-ID": "empty-fleet-req"}

    r_sum = auth_client.get("/api/v1/workers/summary", headers=headers)
    assert r_sum.status_code == 200
    assert r_sum.headers["X-Request-ID"] == "empty-fleet-req"
    assert r_sum.json() == {
        "total_workers": 0,
        "live_workers": 0,
        "stale_workers": 0,
        "stopped_workers": 0,
        "counts_by_status": {
            "starting": 0,
            "running": 0,
            "stopping": 0,
            "stopped": 0,
        },
        "total_jobs_completed": 0,
        "total_jobs_failed": 0,
        "total_jobs_retried": 0,
        "oldest_active_heartbeat_age_seconds": None,
        "stale_after_seconds": 90,
    }

    r_list = auth_client.get("/api/v1/workers", headers=headers)
    assert r_list.status_code == 200
    assert r_list.json() == []


@pytest.mark.anyio
async def test_workers_summary_list_detail_filtering_and_privacy(
    db_session: AsyncSession,
    auth_client: TestClient,
) -> None:
    admin = await _create_platform_admin(db_session)
    headers = make_auth_headers(admin.id)

    now = datetime.now(timezone.utc)
    secret_host = "secret-prod-host-99"
    secret_pid = "48291"

    w_live = await worker_heartbeat_repository.register(
        db_session,
        worker_id=f"orvex-worker-{secret_host}-{secret_pid}-live",
        status="running",
        started_at=now - timedelta(minutes=5),
        now=now - timedelta(seconds=15),
    )
    await worker_heartbeat_repository.update_heartbeat(
        db_session,
        worker_id=w_live.worker_id,
        jobs_completed=12,
        jobs_failed=1,
        jobs_retried=3,
        now=now - timedelta(seconds=15),
    )
    w_stopping = await worker_heartbeat_repository.register(
        db_session,
        worker_id=f"orvex-worker-{secret_host}-{secret_pid}-stopping",
        status="stopping",
        started_at=now - timedelta(minutes=4),
        now=now - timedelta(seconds=10),
    )
    w_stale = await worker_heartbeat_repository.register(
        db_session,
        worker_id=f"orvex-worker-{secret_host}-{secret_pid}-stale",
        status="running",
        started_at=now - timedelta(minutes=15),
        now=now - timedelta(seconds=240),
    )
    await worker_heartbeat_repository.update_heartbeat(
        db_session,
        worker_id=w_stale.worker_id,
        jobs_completed=5,
        jobs_failed=2,
        jobs_retried=0,
        now=now - timedelta(seconds=240),
    )
    w_stopped = await worker_heartbeat_repository.register(
        db_session,
        worker_id=f"orvex-worker-{secret_host}-{secret_pid}-stopped",
        status="stopped",
        started_at=now - timedelta(minutes=30),
        now=now - timedelta(minutes=2),
    )
    await db_session.commit()

    forbidden_values = (secret_host, secret_pid, w_live.worker_id, w_stale.worker_id)

    # Summary
    r_sum = auth_client.get("/api/v1/workers/summary?stale_after_seconds=90", headers=headers)
    assert r_sum.status_code == 200
    data_sum = r_sum.json()
    _assert_no_forbidden_keys_recursive(data_sum, forbidden_values)
    assert data_sum["total_workers"] == 4
    assert data_sum["live_workers"] == 2
    assert data_sum["stale_workers"] == 1
    assert data_sum["stopped_workers"] == 1
    assert data_sum["counts_by_status"] == {
        "starting": 0,
        "running": 2,
        "stopping": 1,
        "stopped": 1,
    }
    assert data_sum["total_jobs_completed"] == 17
    assert data_sum["total_jobs_failed"] == 3
    assert data_sum["total_jobs_retried"] == 3
    assert data_sum["stale_after_seconds"] == 90
    assert data_sum["oldest_active_heartbeat_age_seconds"] is not None
    assert data_sum["oldest_active_heartbeat_age_seconds"] >= 230.0

    # List all ordered by most recent heartbeat first
    r_all = auth_client.get("/api/v1/workers", headers=headers)
    assert r_all.status_code == 200
    items = r_all.json()
    _assert_no_forbidden_keys_recursive(items, forbidden_values)
    assert len(items) == 4
    assert [i["public_id"] for i in items] == [
        str(w_stopping.public_id),
        str(w_live.public_id),
        str(w_stopped.public_id),
        str(w_stale.public_id),
    ]
    assert all(i["heartbeat_age_seconds"] >= 0.0 for i in items)

    # Exclude stopped + limit
    r_active = auth_client.get("/api/v1/workers?include_stopped=false&limit=2", headers=headers)
    assert r_active.status_code == 200
    active_items = r_active.json()
    assert len(active_items) == 2
    assert all(i["status"] != "stopped" for i in active_items)

    # Single worker detail by opaque public_id
    r_detail = auth_client.get(
        f"/api/v1/workers/{w_live.public_id}?stale_after_seconds=90",
        headers=headers,
    )
    assert r_detail.status_code == 200
    detail = r_detail.json()
    _assert_no_forbidden_keys_recursive(detail, forbidden_values)
    assert detail["public_id"] == str(w_live.public_id)
    assert detail["status"] == "running"
    assert detail["liveness"] == "live"
    assert detail["jobs_completed"] == 12
    assert detail["heartbeat_age_seconds"] >= 10.0

    # Unknown UUID -> 404
    r_404 = auth_client.get(f"/api/v1/workers/{uuid.uuid4()}", headers=headers)
    assert r_404.status_code == 404


@pytest.mark.anyio
async def test_workers_query_validation_and_revocation(
    db_session: AsyncSession,
    auth_client: TestClient,
) -> None:
    admin = await _create_platform_admin(db_session)
    headers = make_auth_headers(admin.id)

    assert auth_client.get("/api/v1/workers?limit=0", headers=headers).status_code == 422
    assert auth_client.get("/api/v1/workers?limit=201", headers=headers).status_code == 422
    assert auth_client.get("/api/v1/workers/summary?stale_after_seconds=9", headers=headers).status_code == 422
    assert auth_client.get("/api/v1/workers/summary?stale_after_seconds=3601", headers=headers).status_code == 422
    assert auth_client.get("/api/v1/workers/not-a-uuid", headers=headers).status_code == 422

    # Immediate revocation with same valid JWT
    await db_session.execute(
        update(User).where(User.id == admin.id).values(is_platform_admin=False)
    )
    await db_session.commit()

    assert auth_client.get("/api/v1/workers/summary", headers=headers).status_code == 403
    assert auth_client.get("/api/v1/workers", headers=headers).status_code == 403
