import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import BackgroundJob, Organization
from app.repositories.job_repository import compute_backoff_seconds, job_repository


def test_alembic_0009_linear_head_and_revises_0008() -> None:
    backend_dir = Path(__file__).resolve().parents[1]
    alembic_cfg = Config(str(backend_dir / "alembic.ini"))
    alembic_cfg.set_main_option("script_location", str(backend_dir / "alembic"))
    script = ScriptDirectory.from_config(alembic_cfg)

    heads = script.get_heads()
    assert heads == ["0012_user_platform_admin"]

    rev = script.get_revision("0009_background_jobs")
    assert rev is not None
    assert rev.down_revision == "0008_agent_execution_steps"
    assert callable(rev.module.upgrade)
    assert callable(rev.module.downgrade)

    rev10 = script.get_revision("0010_job_request_id")
    assert rev10 is not None
    assert rev10.down_revision == "0009_background_jobs"
    assert callable(rev10.module.upgrade)
    assert callable(rev10.module.downgrade)

    rev11 = script.get_revision("0011_worker_heartbeats")
    assert rev11 is not None
    assert rev11.down_revision == "0010_job_request_id"
    assert callable(rev11.module.upgrade)
    assert callable(rev11.module.downgrade)

    rev12 = script.get_revision("0012_user_platform_admin")
    assert rev12 is not None
    assert rev12.down_revision == "0011_worker_heartbeats"
    assert callable(rev12.module.upgrade)
    assert callable(rev12.module.downgrade)


def test_compute_backoff_seconds_bounded() -> None:
    assert compute_backoff_seconds(1, base_backoff_seconds=15, max_backoff_seconds=300) == 15
    assert compute_backoff_seconds(2, base_backoff_seconds=15, max_backoff_seconds=300) == 30
    assert compute_backoff_seconds(3, base_backoff_seconds=15, max_backoff_seconds=300) == 60
    assert compute_backoff_seconds(10, base_backoff_seconds=15, max_backoff_seconds=300) == 300


@pytest.mark.anyio
async def test_enqueue_idempotency_and_tenant_scoping(db_session: AsyncSession) -> None:
    org1 = Organization(name="Job Org 1", slug="job-org-1")
    org2 = Organization(name="Job Org 2", slug="job-org-2")
    db_session.add_all([org1, org2])
    await db_session.commit()

    resource_id = uuid.uuid4()
    j1, created1 = await job_repository.enqueue(
        db_session,
        organization_id=org1.id,
        job_type="document_ingest",
        resource_id=resource_id,
        idempotency_key="ingest-key-1",
        payload={"source_id": str(uuid.uuid4())},
    )
    assert created1 is True

    # Duplicate key within same org+type returns existing job
    j1_dup, created_dup = await job_repository.enqueue(
        db_session,
        organization_id=org1.id,
        job_type="document_ingest",
        resource_id=resource_id,
        idempotency_key="ingest-key-1",
    )
    assert created_dup is False
    assert j1_dup.id == j1.id

    # Same key in a different organization creates a separate job
    j2, created2 = await job_repository.enqueue(
        db_session,
        organization_id=org2.id,
        job_type="document_ingest",
        resource_id=resource_id,
        idempotency_key="ingest-key-1",
    )
    assert created2 is True
    assert j2.id != j1.id

    await db_session.commit()

    # Cross-tenant get_by_id returns None
    assert await job_repository.get_by_id(db_session, j1.id, organization_id=org2.id) is None
    assert await job_repository.get_by_id(db_session, j1.id, organization_id=org1.id) is not None


@pytest.mark.anyio
async def test_claim_priority_worker_fencing_and_retry_exhaustion(db_session: AsyncSession) -> None:
    org = Organization(name="Claim Org", slug="claim-org")
    db_session.add(org)
    await db_session.flush()

    now = datetime.now(timezone.utc)
    low, _ = await job_repository.enqueue(
        db_session,
        organization_id=org.id,
        job_type="agent_execution",
        resource_id=uuid.uuid4(),
        priority=1,
        max_attempts=2,
        run_after=now,
    )
    high, _ = await job_repository.enqueue(
        db_session,
        organization_id=org.id,
        job_type="workflow_execution",
        resource_id=uuid.uuid4(),
        priority=10,
        max_attempts=2,
        run_after=now,
    )
    future, _ = await job_repository.enqueue(
        db_session,
        organization_id=org.id,
        job_type="agent_execution",
        resource_id=uuid.uuid4(),
        priority=100,
        run_after=now + timedelta(minutes=5),
    )
    await db_session.commit()

    # Highest-priority eligible job claimed first (future job skipped)
    claimed = await job_repository.claim_next(db_session, worker_id="worker-a", now=now)
    assert claimed is not None
    assert claimed.id == high.id
    assert claimed.status == "running"
    assert claimed.attempt_count == 1
    assert claimed.worker_id == "worker-a"

    # Wrong worker cannot heartbeat, complete, or fail it
    assert await job_repository.touch_heartbeat(db_session, job_id=high.id, worker_id="worker-b", now=now) is False
    assert await job_repository.complete(db_session, job_id=high.id, worker_id="worker-b", now=now) is False
    assert await job_repository.fail_or_retry(
        db_session, job_id=high.id, worker_id="worker-b", error_message="hijack", now=now
    ) is None

    # First failure re-queues with backoff
    st1 = await job_repository.fail_or_retry(
        db_session,
        job_id=high.id,
        worker_id="worker-a",
        error_message="Transient timeout",
        base_backoff_seconds=15,
        now=now,
    )
    assert st1 == "pending"
    await db_session.commit()

    # Before backoff elapses, next claim picks `low` instead of `high`
    claimed_low = await job_repository.claim_next(db_session, worker_id="worker-a", now=now)
    assert claimed_low is not None and claimed_low.id == low.id
    assert await job_repository.complete(db_session, job_id=low.id, worker_id="worker-a", now=now) is True
    await db_session.commit()

    # After backoff elapses, `high` is reclaimed (attempt 2 of 2) and fails terminally
    later = now + timedelta(seconds=20)
    reclaimed = await job_repository.claim_next(db_session, worker_id="worker-b", now=later)
    assert reclaimed is not None and reclaimed.id == high.id
    assert reclaimed.attempt_count == 2
    st2 = await job_repository.fail_or_retry(
        db_session, job_id=high.id, worker_id="worker-b", error_message="Permanent failure", now=later
    )
    assert st2 == "failed"
    await db_session.commit()

    refetched = await job_repository.get_by_id(db_session, high.id)
    assert refetched is not None
    assert refetched.status == "failed"
    assert refetched.completed_at is not None

    # Future job remains pending
    refetched_future = await job_repository.get_by_id(db_session, future.id)
    assert refetched_future is not None and refetched_future.status == "pending"


@pytest.mark.anyio
async def test_recover_stale_jobs_and_cancellation(db_session: AsyncSession) -> None:
    org = Organization(name="Recover Org", slug="recover-org")
    db_session.add(org)
    await db_session.flush()

    now = datetime.now(timezone.utc)
    stale_time = now - timedelta(minutes=10)

    # Stale job with attempts remaining -> re-queued
    retry_job = BackgroundJob(
        organization_id=org.id,
        job_type="document_reindex",
        resource_id=uuid.uuid4(),
        status="running",
        attempt_count=1,
        max_attempts=3,
        run_after=stale_time,
        locked_at=stale_time,
        heartbeat_at=stale_time,
        worker_id="dead-worker-1",
    )
    # Stale job at max attempts -> terminally failed
    dead_job = BackgroundJob(
        organization_id=org.id,
        job_type="agent_execution",
        resource_id=uuid.uuid4(),
        status="running",
        attempt_count=3,
        max_attempts=3,
        run_after=stale_time,
        locked_at=stale_time,
        heartbeat_at=stale_time,
        worker_id="dead-worker-2",
    )
    # Active fresh job -> untouched
    fresh_job = BackgroundJob(
        organization_id=org.id,
        job_type="workflow_execution",
        resource_id=uuid.uuid4(),
        status="running",
        attempt_count=1,
        max_attempts=3,
        run_after=stale_time,
        locked_at=stale_time,
        heartbeat_at=now - timedelta(seconds=10),
        worker_id="live-worker-1",
    )
    db_session.add_all([retry_job, dead_job, fresh_job])
    await db_session.commit()

    recovered = dict(
        await job_repository.recover_stale_jobs(db_session, max_age_seconds=180, now=now)
    )
    await db_session.commit()

    assert recovered == {retry_job.id: "pending", dead_job.id: "failed"}
    assert await job_repository.cancel(db_session, job_id=fresh_job.id, organization_id=org.id, now=now) is True
    # Complete from live worker cannot overwrite cancelled
    assert await job_repository.complete(db_session, job_id=fresh_job.id, worker_id="live-worker-1", now=now) is False


@pytest.mark.anyio
async def test_recover_stale_jobs_handles_null_worker_id(db_session: AsyncSession) -> None:
    org = Organization(name="Null Worker Org", slug="null-worker-org")
    db_session.add(org)
    await db_session.flush()

    now = datetime.now(timezone.utc)
    stale_time = now - timedelta(minutes=10)

    orphan_retry = BackgroundJob(
        organization_id=org.id,
        job_type="document_ingest",
        resource_id=uuid.uuid4(),
        status="running",
        attempt_count=1,
        max_attempts=3,
        run_after=stale_time,
        locked_at=stale_time,
        heartbeat_at=None,
        worker_id=None,
    )
    orphan_exhausted = BackgroundJob(
        organization_id=org.id,
        job_type="agent_execution",
        resource_id=uuid.uuid4(),
        status="running",
        attempt_count=3,
        max_attempts=3,
        run_after=stale_time,
        locked_at=stale_time,
        heartbeat_at=None,
        worker_id=None,
    )
    db_session.add_all([orphan_retry, orphan_exhausted])
    await db_session.commit()

    recovered = dict(
        await job_repository.recover_stale_jobs(db_session, max_age_seconds=180, now=now)
    )
    await db_session.commit()

    assert recovered == {orphan_retry.id: "pending", orphan_exhausted.id: "failed"}
    refetched_retry = await job_repository.get_by_id(db_session, orphan_retry.id)
    refetched_exhausted = await job_repository.get_by_id(db_session, orphan_exhausted.id)
    assert refetched_retry is not None and refetched_retry.status == "pending"
    assert refetched_exhausted is not None and refetched_exhausted.status == "failed"
    assert refetched_exhausted.completed_at is not None


@pytest.mark.anyio
async def test_fail_or_retry_rejects_stale_attempt_count(db_session: AsyncSession) -> None:
    from types import SimpleNamespace
    from unittest.mock import patch
    from sqlalchemy import update

    org = Organization(name="Attempt Drift Org", slug="attempt-drift-org")
    db_session.add(org)
    await db_session.flush()

    now = datetime.now(timezone.utc)
    job = BackgroundJob(
        organization_id=org.id,
        job_type="agent_execution",
        resource_id=uuid.uuid4(),
        status="running",
        attempt_count=1,
        max_attempts=3,
        run_after=now,
        locked_at=now,
        heartbeat_at=now,
        worker_id="worker-same",
    )
    db_session.add(job)
    await db_session.commit()

    async def _stale_get_then_bump(db, jid, organization_id=None):
        # Return stale snapshot (attempt_count=1) while DB advances to attempt_count=2
        stale_snapshot = SimpleNamespace(
            id=jid,
            status="running",
            worker_id="worker-same",
            attempt_count=1,
            max_attempts=3,
        )
        await db.execute(
            update(BackgroundJob)
            .where(BackgroundJob.id == jid)
            .values(attempt_count=2)
        )
        await db.flush()
        return stale_snapshot

    with patch.object(job_repository, "get_by_id", side_effect=_stale_get_then_bump):
        outcome = await job_repository.fail_or_retry(
            db_session,
            job_id=job.id,
            worker_id="worker-same",
            error_message="Stale failure",
            now=now,
        )
    assert outcome is None
    await db_session.refresh(job)
    assert job.status == "running"
    assert job.attempt_count == 2


@pytest.mark.anyio
async def test_resolve_now_uses_db_clock_and_normalizes_iso_strings(
    db_session: AsyncSession,
) -> None:
    from unittest.mock import MagicMock

    explicit = datetime(2027, 1, 2, 12, 0, 0, tzinfo=timezone.utc)

    # Explicit `now` is returned unchanged without querying DB clock
    exec_calls = 0
    orig_execute = db_session.execute

    async def _counting_execute(*args, **kwargs):
        nonlocal exec_calls
        exec_calls += 1
        return await orig_execute(*args, **kwargs)

    db_session.execute = _counting_execute  # type: ignore[method-assign]
    try:
        resolved_explicit = await job_repository._resolve_now(db_session, explicit)
    finally:
        db_session.execute = orig_execute  # type: ignore[method-assign]
    assert resolved_explicit is explicit
    assert exec_calls == 0

    # `now=None` queries DB clock via select(func.now()) and returns UTC-aware datetime
    db_calls = 0

    async def _counting_db_execute(*args, **kwargs):
        nonlocal db_calls
        db_calls += 1
        return await orig_execute(*args, **kwargs)

    db_session.execute = _counting_db_execute  # type: ignore[method-assign]
    try:
        resolved_db = await job_repository._resolve_now(db_session, None)
    finally:
        db_session.execute = orig_execute  # type: ignore[method-assign]
    assert db_calls == 1
    assert isinstance(resolved_db, datetime)
    assert resolved_db.tzinfo == timezone.utc

    # SQLite ISO-string normalization
    class _FakeIsoResult:
        def scalar_one(self) -> str:
            return "2027-01-02 12:34:56"

    fake_db = MagicMock()

    async def _fake_exec(*_args, **_kwargs):
        return _FakeIsoResult()

    fake_db.execute = _fake_exec
    normalized = await job_repository._resolve_now(fake_db, None)
    assert normalized == datetime(2027, 1, 2, 12, 34, 56, tzinfo=timezone.utc)
    assert normalized.tzinfo == timezone.utc


@pytest.mark.anyio
async def test_recover_stale_and_queue_summary_default_to_db_clock(
    db_session: AsyncSession,
) -> None:
    from unittest.mock import patch

    org = Organization(name="DB Clock Org", slug="db-clock-org")
    db_session.add(org)
    await db_session.commit()

    fixed_db_now = datetime(2027, 1, 2, 12, 0, 0, tzinfo=timezone.utc)
    stale_ts = fixed_db_now - timedelta(minutes=10)
    stale_job = BackgroundJob(
        organization_id=org.id,
        job_type="document_reindex",
        resource_id=uuid.uuid4(),
        status="running",
        attempt_count=1,
        max_attempts=3,
        run_after=stale_ts,
        locked_at=stale_ts,
        heartbeat_at=stale_ts,
        worker_id="db-clock-worker",
    )
    db_session.add(stale_job)
    await db_session.commit()

    with patch.object(
        job_repository, "_resolve_now", wraps=job_repository._resolve_now
    ) as spy_resolve:
        summary = await job_repository.get_queue_summary(
            db_session, organization_id=org.id
        )
        assert summary["organization_id"] == org.id
        assert spy_resolve.await_count == 1
        assert spy_resolve.await_args.args[1] is None

    with patch.object(
        job_repository, "_resolve_now", return_value=fixed_db_now
    ) as mock_resolve:
        recovered = await job_repository.recover_stale_jobs(
            db_session, max_age_seconds=180, organization_id=org.id
        )
        await db_session.commit()
        assert mock_resolve.await_count == 1
        assert mock_resolve.await_args.args[1] is None
        assert recovered == [(stale_job.id, "pending")]
