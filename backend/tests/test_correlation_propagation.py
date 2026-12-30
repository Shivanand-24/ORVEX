import asyncio
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.logging import bind_log_context, get_log_context
from app.models import BackgroundJob, Organization
from app.repositories.job_repository import job_repository
from app.schemas.job import JobResponse
from app.worker import (
    BackgroundWorker,
    JobContext,
    JobHandlerRegistry,
    NonRetryableJobError,
    WorkerConfig,
)


def _make_session_factory(db_session: AsyncSession) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(
        bind=db_session.bind,
        class_=AsyncSession,
        expire_on_commit=False,
        autocommit=False,
        autoflush=False,
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    "job_type",
    ["document_ingest", "document_reindex", "agent_execution", "workflow_execution"],
)
async def test_all_four_enqueue_paths_store_dedicated_request_id_column(
    db_session: AsyncSession,
    job_type: str,
) -> None:
    org = Organization(name=f"Corr {job_type}", slug=f"corr-{job_type}-{uuid.uuid4().hex[:6]}")
    db_session.add(org)
    await db_session.commit()

    expected_rid = f"req-{job_type}-01"
    with bind_log_context(request_id=expected_rid):
        job, created = await job_repository.enqueue(
            db_session,
            organization_id=org.id,
            job_type=job_type,
            resource_id=uuid.uuid4(),
            payload={"request_id": "spoofed-caller-id"},
        )
    assert created is True
    assert job.request_id == expected_rid

    # Public JobResponse must not expose internal payload
    public = JobResponse.model_validate(job).model_dump()
    assert "payload" not in public

    # Without active request_id, column is None even if payload carries a spoofed value
    job_no_rid, _ = await job_repository.enqueue(
        db_session,
        organization_id=org.id,
        job_type=job_type,
        resource_id=uuid.uuid4(),
        payload={"request_id": "spoofed-when-absent"},
    )
    assert job_no_rid.request_id is None


@pytest.mark.anyio
async def test_worker_ignores_spoofed_payload_request_id_and_resets_context(
    db_session: AsyncSession,
) -> None:
    org = Organization(name="Spoof Guard Org", slug="spoof-guard-org")
    db_session.add(org)
    await db_session.commit()

    seen: dict[str, dict[str, str]] = {}

    async def ok_handler(_ctx: JobContext) -> None:
        seen["ok"] = get_log_context()

    async def spoof_handler(_ctx: JobContext) -> None:
        seen["spoof"] = get_log_context()
        raise NonRetryableJobError("Stop")

    registry = JobHandlerRegistry()
    registry.register("document_reindex", ok_handler)
    registry.register("document_ingest", spoof_handler)

    with bind_log_context(request_id="trusted-req-1"):
        j_ok, _ = await job_repository.enqueue(
            db_session,
            organization_id=org.id,
            job_type="document_reindex",
            resource_id=uuid.uuid4(),
        )
    # No trusted column request_id, only spoofed payload request_id
    j_spoof, _ = await job_repository.enqueue(
        db_session,
        organization_id=org.id,
        job_type="document_ingest",
        resource_id=uuid.uuid4(),
        payload={"request_id": "spoofed-req-999"},
    )
    await db_session.commit()

    worker = BackgroundWorker(
        session_factory=_make_session_factory(db_session),
        config=WorkerConfig(worker_id="w-spoof-guard", heartbeat_interval_seconds=5.0),
        registry=registry,
    )

    assert await worker.run_once() is True
    assert get_log_context() == {}
    assert await worker.run_once() is True
    assert get_log_context() == {}

    assert seen["ok"] == {
        "request_id": "trusted-req-1",
        "organization_id": str(org.id),
        "job_id": str(j_ok.id),
        "worker_id": "w-spoof-guard",
        "job_type": "document_reindex",
    }
    # Spoofed payload request_id must NEVER enter ContextVar
    assert "request_id" not in seen["spoof"]
    assert seen["spoof"]["job_id"] == str(j_spoof.id)


@pytest.mark.anyio
async def test_request_id_preserved_across_retry_and_stale_recovery(
    db_session: AsyncSession,
) -> None:
    org = Organization(name="Retry Stale Corr Org", slug="retry-stale-corr-org")
    db_session.add(org)
    await db_session.commit()

    attempt_rids: list[str | None] = []

    async def flaky_handler(_ctx: JobContext) -> None:
        attempt_rids.append(get_log_context().get("request_id"))
        if len(attempt_rids) == 1:
            raise RuntimeError("Transient failure on attempt 1")

    registry = JobHandlerRegistry()
    registry.register("document_reindex", flaky_handler)

    # 1. Retry preservation
    with bind_log_context(request_id="req-survives-retry"):
        retry_job, _ = await job_repository.enqueue(
            db_session,
            organization_id=org.id,
            job_type="document_reindex",
            resource_id=uuid.uuid4(),
            max_attempts=3,
        )
    await db_session.commit()

    worker = BackgroundWorker(
        session_factory=_make_session_factory(db_session),
        config=WorkerConfig(worker_id="w-retry-corr", heartbeat_interval_seconds=5.0),
        registry=registry,
    )

    assert await worker.run_once() is True
    await db_session.refresh(retry_job)
    assert retry_job.status == "pending"
    assert retry_job.request_id == "req-survives-retry"

    # Make retry eligible immediately
    await db_session.execute(
        update(BackgroundJob)
        .where(BackgroundJob.id == retry_job.id)
        .values(run_after=datetime.now(timezone.utc) - timedelta(seconds=1))
    )
    await db_session.commit()

    assert await worker.run_once() is True
    await db_session.refresh(retry_job)
    assert retry_job.status == "completed"
    assert attempt_rids == ["req-survives-retry", "req-survives-retry"]

    # 2. Stale-job recovery preservation
    stale_time = datetime.now(timezone.utc) - timedelta(minutes=10)
    with bind_log_context(request_id="req-survives-stale"):
        stale_job, _ = await job_repository.enqueue(
            db_session,
            organization_id=org.id,
            job_type="document_reindex",
            resource_id=uuid.uuid4(),
            max_attempts=3,
        )
    await db_session.execute(
        update(BackgroundJob)
        .where(BackgroundJob.id == stale_job.id)
        .values(
            status="running",
            worker_id="dead-worker",
            attempt_count=1,
            locked_at=stale_time,
            heartbeat_at=stale_time,
        )
    )
    await db_session.commit()

    recovered = await job_repository.recover_stale_jobs(
        db_session, max_age_seconds=180, organization_id=org.id
    )
    await db_session.commit()
    assert recovered == [(stale_job.id, "pending")]

    await db_session.refresh(stale_job)
    assert stale_job.request_id == "req-survives-stale"

    await db_session.execute(
        update(BackgroundJob)
        .where(BackgroundJob.id == stale_job.id)
        .values(run_after=datetime.now(timezone.utc) - timedelta(seconds=1))
    )
    await db_session.commit()

    recovery_worker = BackgroundWorker(
        session_factory=_make_session_factory(db_session),
        config=WorkerConfig(worker_id="w-recovery-corr", heartbeat_interval_seconds=5.0),
        registry=registry,
    )
    assert await recovery_worker.run_once() is True
    assert attempt_rids == [
        "req-survives-retry",
        "req-survives-retry",
        "req-survives-stale",
    ]
    assert get_log_context() == {}


@pytest.mark.anyio
async def test_worker_correlation_isolated_across_concurrent_executions(
    db_session: AsyncSession,
) -> None:
    org = Organization(name="Worker Iso Org", slug="worker-iso-org")
    db_session.add(org)
    await db_session.commit()

    observed: dict[str, dict[str, str]] = {}

    async def slow_handler(ctx: JobContext) -> None:
        await asyncio.sleep(0.02)
        observed[ctx.worker_id] = get_log_context()

    registry = JobHandlerRegistry()
    registry.register("document_reindex", slow_handler)
    factory = _make_session_factory(db_session)

    ctx_a = JobContext(
        job_id=uuid.uuid4(),
        organization_id=org.id,
        job_type="document_reindex",
        resource_id=uuid.uuid4(),
        worker_id="w-a",
        attempt_count=1,
        max_attempts=3,
        payload={},
        request_id="req-iso-a",
        session_factory=factory,
    )
    ctx_b = JobContext(
        job_id=uuid.uuid4(),
        organization_id=org.id,
        job_type="document_reindex",
        resource_id=uuid.uuid4(),
        worker_id="w-b",
        attempt_count=1,
        max_attempts=3,
        payload={},
        request_id="req-iso-b",
        session_factory=factory,
    )

    w_a = BackgroundWorker(session_factory=factory, config=WorkerConfig(worker_id="w-a"), registry=registry)
    w_b = BackgroundWorker(session_factory=factory, config=WorkerConfig(worker_id="w-b"), registry=registry)

    await asyncio.gather(w_a._execute_snapshot(ctx_a), w_b._execute_snapshot(ctx_b))

    assert observed["w-a"]["request_id"] == "req-iso-a"
    assert observed["w-b"]["request_id"] == "req-iso-b"
    assert observed["w-a"]["job_id"] == str(ctx_a.job_id)
    assert observed["w-b"]["job_id"] == str(ctx_b.job_id)
    assert get_log_context() == {}
