import uuid
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.jwt import create_access_token
from app.models import BackgroundJob, Organization, OrganizationMembership, User
from app.repositories.job_repository import job_repository
from tests.conftest import TEST_AUTH_SECRET

_FORBIDDEN_FIELDS = frozenset(
    {"payload", "worker_id", "locked_at", "heartbeat_at", "idempotency_key"}
)


async def _make_user_headers(
    db_session: AsyncSession,
    *,
    email: str,
    full_name: str,
    organization_id: uuid.UUID | None = None,
    role: str = "member",
) -> tuple[User, dict[str, str]]:
    user = User(email=email, full_name=full_name, is_active=True)
    db_session.add(user)
    await db_session.flush()
    if organization_id is not None:
        db_session.add(
            OrganizationMembership(
                organization_id=organization_id,
                user_id=user.id,
                role=role,
            )
        )
        await db_session.flush()
    token, _ = create_access_token(user.id)
    return user, {"Authorization": f"Bearer {token}"}


@pytest.mark.anyio
async def test_jobs_api_auth_and_authorization(
    client: TestClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "AUTH_SECRET_KEY", TEST_AUTH_SECRET)

    org1 = Organization(name="Jobs Org 1", slug="jobs-org-1")
    org2 = Organization(name="Jobs Org 2", slug="jobs-org-2")
    db_session.add_all([org1, org2])
    await db_session.flush()

    _, admin_headers = await _make_user_headers(
        db_session,
        email="jobs-admin@example.com",
        full_name="Jobs Admin",
        organization_id=org1.id,
        role="admin",
    )
    _, analyst_headers = await _make_user_headers(
        db_session,
        email="jobs-analyst@example.com",
        full_name="Jobs Analyst",
        organization_id=org1.id,
        role="analyst",
    )
    _, outsider_headers = await _make_user_headers(
        db_session,
        email="jobs-outsider@example.com",
        full_name="Jobs Outsider",
        organization_id=org2.id,
        role="admin",
    )

    job1, _ = await job_repository.enqueue(
        db_session,
        organization_id=org1.id,
        job_type="document_reindex",
        resource_id=uuid.uuid4(),
        idempotency_key="secret-idem-key",
        payload={"internal_secret": "must-not-leak"},
    )
    await db_session.commit()

    # Unauthenticated -> 401
    res = client.get(f"/api/v1/jobs?organization_id={org1.id}")
    assert res.status_code == 401

    res = client.get(f"/api/v1/jobs/{job1.id}?organization_id={org1.id}")
    assert res.status_code == 401

    res = client.post(f"/api/v1/jobs/{job1.id}/cancel?organization_id={org1.id}")
    assert res.status_code == 401

    # Non-member requesting org1 -> 403
    res = client.get(
        f"/api/v1/jobs?organization_id={org1.id}", headers=outsider_headers
    )
    assert res.status_code == 403

    # Cross-tenant job lookup using own org2 -> 404 masking
    res = client.get(
        f"/api/v1/jobs/{job1.id}?organization_id={org2.id}", headers=outsider_headers
    )
    assert res.status_code == 404

    res = client.post(
        f"/api/v1/jobs/{job1.id}/cancel?organization_id={org2.id}",
        headers=outsider_headers,
    )
    assert res.status_code == 404

    # Analyst can read but cannot cancel (403)
    res = client.get(
        f"/api/v1/jobs/{job1.id}?organization_id={org1.id}", headers=analyst_headers
    )
    assert res.status_code == 200
    body = res.json()
    assert body["id"] == str(job1.id)
    assert _FORBIDDEN_FIELDS.isdisjoint(body.keys())

    res = client.post(
        f"/api/v1/jobs/{job1.id}/cancel?organization_id={org1.id}",
        headers=analyst_headers,
    )
    assert res.status_code == 403

    # Admin can read
    res = client.get(
        f"/api/v1/jobs?organization_id={org1.id}", headers=admin_headers
    )
    assert res.status_code == 200
    assert len(res.json()) == 1
    assert _FORBIDDEN_FIELDS.isdisjoint(res.json()[0].keys())


@pytest.mark.anyio
async def test_jobs_api_filters_pagination_and_validation(
    client: TestClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "AUTH_SECRET_KEY", TEST_AUTH_SECRET)

    org = Organization(name="Filter Org", slug="filter-org")
    db_session.add(org)
    await db_session.flush()

    _, headers = await _make_user_headers(
        db_session,
        email="filter-member@example.com",
        full_name="Filter Member",
        organization_id=org.id,
        role="member",
    )

    now = datetime.now(timezone.utc)
    j1 = BackgroundJob(
        organization_id=org.id,
        job_type="document_ingest",
        resource_id=uuid.uuid4(),
        status="pending",
        attempt_count=0,
        max_attempts=3,
        run_after=now,
        payload={"secret": "a"},
    )
    j2 = BackgroundJob(
        organization_id=org.id,
        job_type="document_reindex",
        resource_id=uuid.uuid4(),
        status="running",
        worker_id="worker-internal-1",
        attempt_count=1,
        max_attempts=3,
        run_after=now,
        locked_at=now,
        heartbeat_at=now,
        payload={"secret": "b"},
    )
    j3 = BackgroundJob(
        organization_id=org.id,
        job_type="agent_execution",
        resource_id=uuid.uuid4(),
        status="completed",
        attempt_count=1,
        max_attempts=3,
        run_after=now,
        completed_at=now,
        payload={"secret": "c"},
    )
    db_session.add_all([j1, j2, j3])
    await db_session.commit()

    # Filter by status
    res = client.get(
        f"/api/v1/jobs?organization_id={org.id}&status=running", headers=headers
    )
    assert res.status_code == 200
    items = res.json()
    assert len(items) == 1
    assert items[0]["id"] == str(j2.id)
    assert _FORBIDDEN_FIELDS.isdisjoint(items[0].keys())

    # Filter by job_type
    res = client.get(
        f"/api/v1/jobs?organization_id={org.id}&job_type=document_ingest",
        headers=headers,
    )
    assert res.status_code == 200
    items = res.json()
    assert len(items) == 1
    assert items[0]["id"] == str(j1.id)

    # Pagination
    res = client.get(
        f"/api/v1/jobs?organization_id={org.id}&skip=1&limit=1", headers=headers
    )
    assert res.status_code == 200
    assert len(res.json()) == 1

    # Invalid pagination -> 422
    assert (
        client.get(
            f"/api/v1/jobs?organization_id={org.id}&skip=-1", headers=headers
        ).status_code
        == 422
    )
    assert (
        client.get(
            f"/api/v1/jobs?organization_id={org.id}&limit=0", headers=headers
        ).status_code
        == 422
    )
    assert (
        client.get(
            f"/api/v1/jobs?organization_id={org.id}&limit=1001", headers=headers
        ).status_code
        == 422
    )

    # Invalid filters -> 400
    assert (
        client.get(
            f"/api/v1/jobs?organization_id={org.id}&status=bogus", headers=headers
        ).status_code
        == 400
    )
    assert (
        client.get(
            f"/api/v1/jobs?organization_id={org.id}&job_type=bogus", headers=headers
        ).status_code
        == 400
    )


@pytest.mark.anyio
async def test_jobs_api_cancel_lifecycle_and_terminal_conflict(
    client: TestClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "AUTH_SECRET_KEY", TEST_AUTH_SECRET)

    org = Organization(name="Cancel API Org", slug="cancel-api-org")
    db_session.add(org)
    await db_session.flush()

    _, headers = await _make_user_headers(
        db_session,
        email="cancel-member@example.com",
        full_name="Cancel Member",
        organization_id=org.id,
        role="member",
    )

    now = datetime.now(timezone.utc)
    pending_job = BackgroundJob(
        organization_id=org.id,
        job_type="document_reindex",
        resource_id=uuid.uuid4(),
        status="pending",
        attempt_count=0,
        max_attempts=3,
        run_after=now,
        payload={},
    )
    running_job = BackgroundJob(
        organization_id=org.id,
        job_type="agent_execution",
        resource_id=uuid.uuid4(),
        status="running",
        worker_id="w-live",
        attempt_count=1,
        max_attempts=3,
        run_after=now,
        locked_at=now,
        heartbeat_at=now,
        payload={},
    )
    completed_job = BackgroundJob(
        organization_id=org.id,
        job_type="workflow_execution",
        resource_id=uuid.uuid4(),
        status="completed",
        attempt_count=1,
        max_attempts=3,
        run_after=now,
        completed_at=now,
        payload={},
    )
    failed_job = BackgroundJob(
        organization_id=org.id,
        job_type="workflow_execution",
        resource_id=uuid.uuid4(),
        status="failed",
        attempt_count=3,
        max_attempts=3,
        run_after=now,
        completed_at=now,
        payload={},
    )
    db_session.add_all([pending_job, running_job, completed_job, failed_job])
    await db_session.commit()

    # Pending -> cancelled (200)
    res = client.post(
        f"/api/v1/jobs/{pending_job.id}/cancel?organization_id={org.id}",
        headers=headers,
    )
    assert res.status_code == 200
    assert res.json()["status"] == "cancelled"
    assert res.json()["completed_at"] is not None
    assert _FORBIDDEN_FIELDS.isdisjoint(res.json().keys())

    # Running -> cancelled (200)
    res = client.post(
        f"/api/v1/jobs/{running_job.id}/cancel?organization_id={org.id}",
        headers=headers,
    )
    assert res.status_code == 200
    assert res.json()["status"] == "cancelled"

    # Re-cancelling cancelled job -> 409
    res = client.post(
        f"/api/v1/jobs/{pending_job.id}/cancel?organization_id={org.id}",
        headers=headers,
    )
    assert res.status_code == 409

    # Completed / Failed -> 409
    assert (
        client.post(
            f"/api/v1/jobs/{completed_job.id}/cancel?organization_id={org.id}",
            headers=headers,
        ).status_code
        == 409
    )
    assert (
        client.post(
            f"/api/v1/jobs/{failed_job.id}/cancel?organization_id={org.id}",
            headers=headers,
        ).status_code
        == 409
    )

    # Non-existent -> 404
    assert (
        client.post(
            f"/api/v1/jobs/{uuid.uuid4()}/cancel?organization_id={org.id}",
            headers=headers,
        ).status_code
        == 404
    )
