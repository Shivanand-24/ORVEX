"""Opt-in PostgreSQL 18 integration and concurrency tests for Phase 7.4.4.

Safety guarantees:
- Requires explicit `ORVEX_PG_TEST_DATABASE_URL` (never falls back to `settings.DATABASE_URL`).
- Absent env var -> skips cleanly.
- Configured URL pointing to anything other than `orvex_test_phase_7_4_4` -> fails immediately.
- Never prints or logs the URL, username, password, or credentials.
- Verifies `SELECT current_database()` == `orvex_test_phase_7_4_4` and Alembic revision == `0012_user_platform_admin`.
- Does NOT run Alembic migrations automatically.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import AsyncGenerator
from unittest.mock import patch
from urllib.parse import urlsplit

import pytest
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.core.errors import BadRequestError
from app.models import (
    Agent,
    AgentExecution,
    AuditLog,
    BackgroundJob,
    Organization,
    OrganizationMembership,
    User,
)
from app.repositories.job_repository import job_repository
from app.schemas.agent_execution import AgentExecutionCreate, ApprovalRequest
from app.services.agent_execution_service import agent_execution_service

PG_TEST_URL_ENV = "ORVEX_PG_TEST_DATABASE_URL"
REQUIRED_TEST_DB_NAME = "orvex_test_phase_7_4_4"
REQUIRED_ALEMBIC_REVISION = "0012_user_platform_admin"
_FORBIDDEN_DB_NAMES = frozenset({"orvex_db", "postgres", "template0", "template1"})


def validate_pg_test_database_url(raw_url: str) -> str:
    """Validate an explicit PostgreSQL test database URL without ever echoing credentials."""
    cleaned = (raw_url or "").strip()
    if not cleaned:
        raise ValueError(
            f"{PG_TEST_URL_ENV} is set but empty. Provide a valid postgresql+asyncpg URL "
            f"targeting '{REQUIRED_TEST_DB_NAME}'."
        )

    try:
        parsed = urlsplit(cleaned)
    except ValueError as exc:
        raise ValueError(
            f"{PG_TEST_URL_ENV} is not a valid database URL."
        ) from exc
    scheme = (parsed.scheme or "").lower()
    if scheme != "postgresql+asyncpg":
        raise ValueError(
            f"{PG_TEST_URL_ENV} must use the 'postgresql+asyncpg' scheme."
        )

    db_name = (parsed.path or "").lstrip("/")
    if not db_name or db_name in _FORBIDDEN_DB_NAMES or db_name != REQUIRED_TEST_DB_NAME:
        raise ValueError(
            f"Refusing to run PostgreSQL integration tests against an unauthorized database. "
            f"Expected exactly '{REQUIRED_TEST_DB_NAME}'."
        )
    return cleaned


def _get_validated_pg_url_or_skip() -> str:
    raw = os.environ.get(PG_TEST_URL_ENV)
    if raw is None:
        pytest.skip(
            f"{PG_TEST_URL_ENV} is not set; skipping PostgreSQL concurrency tests."
        )
    try:
        return validate_pg_test_database_url(raw)
    except ValueError as exc:
        # Fail loudly on unsafe/invalid configured URLs (never silently skip)
        pytest.fail(str(exc), pytrace=False)


async def _verify_pg_connection_and_migration(engine: AsyncEngine) -> None:
    async with engine.connect() as conn:
        if conn.dialect.name != "postgresql":
            raise RuntimeError(
                f"Expected PostgreSQL dialect, got '{conn.dialect.name}'."
            )
        current_db = (await conn.execute(text("SELECT current_database()"))).scalar()
        if current_db != REQUIRED_TEST_DB_NAME:
            raise RuntimeError(
                f"Connected database '{current_db}' does not match required "
                f"test database '{REQUIRED_TEST_DB_NAME}'."
            )
        # Verify server version is accessible
        _server_version = (await conn.execute(text("SHOW server_version"))).scalar()

        try:
            rev = (
                await conn.execute(text("SELECT version_num FROM alembic_version"))
            ).scalar()
        except ProgrammingError as exc:
            raise RuntimeError(
                f"Isolated test database '{REQUIRED_TEST_DB_NAME}' is not migrated yet. "
                f"Apply Alembic migrations up to '{REQUIRED_ALEMBIC_REVISION}' on the "
                f"isolated test database before running these tests."
            ) from exc

        if rev != REQUIRED_ALEMBIC_REVISION:
            raise RuntimeError(
                f"Isolated test database '{REQUIRED_TEST_DB_NAME}' is at Alembic revision "
                f"'{rev}', but '{REQUIRED_ALEMBIC_REVISION}' is required."
            )


@pytest.fixture
async def pg_session_factory() -> AsyncGenerator[async_sessionmaker[AsyncSession], None]:
    url = _get_validated_pg_url_or_skip()
    engine = create_async_engine(
        url,
        echo=False,
        future=True,
        pool_size=8,
        max_overflow=8,
        pool_pre_ping=True,
    )
    try:
        await _verify_pg_connection_and_migration(engine)
        factory = async_sessionmaker(
            bind=engine,
            class_=AsyncSession,
            expire_on_commit=False,
            autocommit=False,
            autoflush=False,
        )
        yield factory
    finally:
        await engine.dispose()


async def _cleanup_org_and_user(
    factory: async_sessionmaker[AsyncSession],
    *,
    org_id: uuid.UUID | None,
    user_id: uuid.UUID | None,
) -> None:
    """Best-effort cleanup that runs even when assertions fail."""
    async with factory() as db:
        if org_id is not None:
            await db.execute(delete(BackgroundJob).where(BackgroundJob.organization_id == org_id))
            await db.execute(delete(AuditLog).where(AuditLog.organization_id == org_id))
            await db.execute(delete(AgentExecution).where(AgentExecution.organization_id == org_id))
            await db.execute(delete(Agent).where(Agent.organization_id == org_id))
            await db.execute(
                delete(OrganizationMembership).where(
                    OrganizationMembership.organization_id == org_id
                )
            )
            await db.execute(delete(Organization).where(Organization.id == org_id))
        if user_id is not None:
            await db.execute(delete(User).where(User.id == user_id))
        await db.commit()


class _StartBarrier:
    """Deterministic asyncio ready-counter barrier so all competing tasks start together."""

    def __init__(self, parties: int) -> None:
        self._parties = parties
        self._ready = 0
        self._event = asyncio.Event()

    async def wait(self) -> None:
        self._ready += 1
        if self._ready >= self._parties:
            self._event.set()
        await self._event.wait()


@pytest.mark.anyio
async def test_pg_concurrent_idempotent_enqueue_and_service_race(
    pg_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    suffix = uuid.uuid4().hex[:10]
    org_id: uuid.UUID | None = None
    user_id: uuid.UUID | None = None
    try:
        async with pg_session_factory() as db:
            org = Organization(name=f"PG Race Org {suffix}", slug=f"pg-race-{suffix}")
            user = User(
                email=f"pg-race-{suffix}@example.com",
                full_name="PG Race User",
                is_active=True,
            )
            db.add_all([org, user])
            await db.flush()
            db.add(
                OrganizationMembership(
                    organization_id=org.id,
                    user_id=user.id,
                    role="admin",
                )
            )
            agent = Agent(
                organization_id=org.id,
                created_by_user_id=user.id,
                name="PG Race Agent",
                description="Concurrent idempotency test",
                domain="ops",
                system_instructions="Answer concisely.",
                status="Active",
                require_approval=False,
            )
            db.add(agent)
            await db.commit()
            org_id, user_id, agent_id = org.id, user.id, agent.id

        # Part A: Concurrent repository-level enqueue with same idempotency key
        repo_key = f"pg-repo-idem-{suffix}"
        shared_resource_id = uuid.uuid4()
        repo_barrier = _StartBarrier(2)

        async def _repo_enqueue() -> tuple[uuid.UUID, bool]:
            async with pg_session_factory() as s:
                await repo_barrier.wait()
                job, created = await job_repository.enqueue(
                    s,
                    organization_id=org_id,
                    job_type="document_reindex",
                    resource_id=shared_resource_id,
                    idempotency_key=repo_key,
                )
                await s.commit()
                return job.id, created

        (id1, c1), (id2, c2) = await asyncio.wait_for(
            asyncio.gather(_repo_enqueue(), _repo_enqueue()), timeout=15.0
        )
        assert id1 == id2
        assert {c1, c2} == {True, False}

        async with pg_session_factory() as check_repo_db:
            repo_jobs = (
                await check_repo_db.execute(
                    select(BackgroundJob).where(
                        BackgroundJob.organization_id == org_id,
                        BackgroundJob.job_type == "document_reindex",
                        BackgroundJob.idempotency_key == repo_key,
                    )
                )
            ).scalars().all()
            assert len(repo_jobs) == 1
            assert repo_jobs[0].id == id1

        # Part B: Concurrent service-level create_execution_and_enqueue
        svc_key = f"pg-svc-idem-{suffix}"
        svc_barrier = _StartBarrier(2)

        async def _svc_enqueue(prompt: str) -> tuple[uuid.UUID, uuid.UUID, bool]:
            async with pg_session_factory() as s:
                await svc_barrier.wait()
                exec_res, job, created = (
                    await agent_execution_service.create_execution_and_enqueue(
                        db=s,
                        agent_id=agent_id,
                        schema=AgentExecutionCreate(
                            organization_id=org_id,
                            triggered_by_user_id=user_id,
                            input_prompt=prompt,
                        ),
                        idempotency_key=svc_key,
                    )
                )
                assert job is not None
                return exec_res.id, job.id, created

        (ex1, j1, sc1), (ex2, j2, sc2) = await asyncio.wait_for(
            asyncio.gather(_svc_enqueue("Prompt A"), _svc_enqueue("Prompt B")),
            timeout=15.0,
        )
        assert ex1 == ex2
        assert j1 == j2
        assert {sc1, sc2} == {True, False}

        async with pg_session_factory() as check_db:
            svc_jobs = (
                await check_db.execute(
                    select(BackgroundJob).where(
                        BackgroundJob.organization_id == org_id,
                        BackgroundJob.job_type == "agent_execution",
                        BackgroundJob.idempotency_key == svc_key,
                    )
                )
            ).scalars().all()
            assert len(svc_jobs) == 1
            assert svc_jobs[0].id == j1
            execs = (
                await check_db.execute(
                    select(AgentExecution).where(AgentExecution.organization_id == org_id)
                )
            ).scalars().all()
            assert len(execs) == 1
            audits = (
                await check_db.execute(
                    select(AuditLog).where(
                        AuditLog.organization_id == org_id,
                        AuditLog.action.in_(
                            ["agent.execution.created", "agent.execution.started"]
                        ),
                    )
                )
            ).scalars().all()
            assert len(audits) == 2
    finally:
        await _cleanup_org_and_user(pg_session_factory, org_id=org_id, user_id=user_id)


@pytest.mark.anyio
async def test_pg_multi_worker_skip_locked_claiming(
    pg_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    suffix = uuid.uuid4().hex[:10]
    org_id: uuid.UUID | None = None
    try:
        job_count = 6
        async with pg_session_factory() as db:
            existing_pending = (
                await db.execute(
                    select(func.count()).select_from(BackgroundJob).where(
                        BackgroundJob.status == "pending"
                    )
                )
            ).scalar_one()
            assert existing_pending == 0, (
                f"Expected empty pending queue in isolated test DB before SKIP LOCKED test, "
                f"found {existing_pending} unrelated pending job(s)."
            )

            org = Organization(name=f"PG Claim Org {suffix}", slug=f"pg-claim-{suffix}")
            db.add(org)
            await db.flush()
            org_id = org.id
            for _ in range(job_count):
                await job_repository.enqueue(
                    db,
                    organization_id=org_id,
                    job_type="document_reindex",
                    resource_id=uuid.uuid4(),
                )
            await db.commit()

        claim_barrier = _StartBarrier(job_count)

        async def _claim(worker_name: str) -> tuple[str, uuid.UUID | None]:
            async with pg_session_factory() as s:
                await claim_barrier.wait()
                job = await job_repository.claim_next(s, worker_id=worker_name)
                await s.commit()
                return worker_name, job.id if job is not None else None

        results = await asyncio.wait_for(
            asyncio.gather(*[_claim(f"pg-worker-{i}") for i in range(job_count)]),
            timeout=15.0,
        )

        claimed_ids = [jid for _w, jid in results if jid is not None]
        assert len(claimed_ids) == job_count
        assert len(set(claimed_ids)) == job_count

        async with pg_session_factory() as check_db:
            for worker_name, jid in results:
                row = await job_repository.get_by_id(check_db, jid, organization_id=org_id)
                assert row is not None
                assert row.status == "running"
                assert row.worker_id == worker_name
    finally:
        await _cleanup_org_and_user(pg_session_factory, org_id=org_id, user_id=None)


@pytest.mark.anyio
async def test_pg_concurrent_approval_exactly_one_winner(
    pg_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    suffix = uuid.uuid4().hex[:10]
    org_id: uuid.UUID | None = None
    user_id: uuid.UUID | None = None
    try:
        async with pg_session_factory() as db:
            org = Organization(name=f"PG Approval Org {suffix}", slug=f"pg-appr-{suffix}")
            user = User(
                email=f"pg-appr-{suffix}@example.com",
                full_name="PG Approver",
                is_active=True,
            )
            db.add_all([org, user])
            await db.flush()
            db.add(
                OrganizationMembership(
                    organization_id=org.id,
                    user_id=user.id,
                    role="admin",
                )
            )
            agent = Agent(
                organization_id=org.id,
                created_by_user_id=user.id,
                name="PG Gated Agent",
                description="Approval race test",
                domain="ops",
                system_instructions="Wait for approval.",
                status="Active",
                require_approval=True,
            )
            db.add(agent)
            await db.flush()
            exec_row = AgentExecution(
                organization_id=org.id,
                agent_id=agent.id,
                triggered_by_user_id=user.id,
                input_prompt="Sensitive action",
                status="waiting_for_approval",
                require_approval=True,
            )
            db.add(exec_row)
            await db.commit()
            org_id, user_id, exec_id = org.id, user.id, exec_row.id

        approval_barrier = _StartBarrier(2)

        async def _approve() -> bool:
            async with pg_session_factory() as s:
                await approval_barrier.wait()
                try:
                    await agent_execution_service.approve_execution_and_enqueue(
                        db=s,
                        execution_id=exec_id,
                        payload=ApprovalRequest(user_id=user_id),
                        organization_id=org_id,
                    )
                    return True
                except BadRequestError:
                    await s.rollback()
                    return False

        outcomes = await asyncio.wait_for(
            asyncio.gather(_approve(), _approve()), timeout=15.0
        )
        assert sorted(outcomes) == [False, True]

        async with pg_session_factory() as check_db:
            exec_ref = await check_db.get(AgentExecution, exec_id)
            assert exec_ref is not None
            assert exec_ref.status == "running"
            assert exec_ref.approved_by_user_id == user_id
            jobs = (
                await check_db.execute(
                    select(BackgroundJob).where(BackgroundJob.resource_id == exec_id)
                )
            ).scalars().all()
            assert len(jobs) == 1
            approvals = (
                await check_db.execute(
                    select(AuditLog).where(
                        AuditLog.resource_id == exec_id,
                        AuditLog.action == "agent.execution.approved",
                    )
                )
            ).scalars().all()
            assert len(approvals) == 1
    finally:
        await _cleanup_org_and_user(pg_session_factory, org_id=org_id, user_id=user_id)


@pytest.mark.anyio
async def test_pg_cancellation_vs_worker_completion(
    pg_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    suffix = uuid.uuid4().hex[:10]
    org_id: uuid.UUID | None = None
    try:
        async with pg_session_factory() as db:
            org = Organization(name=f"PG Cancel Org {suffix}", slug=f"pg-cancel-{suffix}")
            db.add(org)
            await db.flush()
            org_id = org.id
            job, _ = await job_repository.enqueue(
                db,
                organization_id=org_id,
                job_type="document_reindex",
                resource_id=uuid.uuid4(),
            )
            await db.commit()
            claimed = await job_repository.claim_next(db, worker_id="pg-race-worker")
            await db.commit()
            assert claimed is not None
            job_id = claimed.id

        race_barrier = _StartBarrier(2)

        async def _cancel() -> bool:
            async with pg_session_factory() as s:
                await race_barrier.wait()
                won = await job_repository.cancel(s, job_id=job_id, organization_id=org_id)
                await s.commit()
                return won

        async def _complete() -> bool:
            async with pg_session_factory() as s:
                await race_barrier.wait()
                won = await job_repository.complete(
                    s, job_id=job_id, worker_id="pg-race-worker"
                )
                await s.commit()
                return won

        cancel_won, complete_won = await asyncio.wait_for(
            asyncio.gather(_cancel(), _complete()), timeout=15.0
        )
        assert {cancel_won, complete_won} == {True, False}

        async with pg_session_factory() as check_db:
            final_job = await job_repository.get_by_id(
                check_db, job_id, organization_id=org_id
            )
            assert final_job is not None
            expected = "cancelled" if cancel_won else "completed"
            assert final_job.status == expected
    finally:
        await _cleanup_org_and_user(pg_session_factory, org_id=org_id, user_id=None)


@pytest.mark.anyio
async def test_pg_cancellation_vs_heartbeat_and_stale_retry(
    pg_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    suffix = uuid.uuid4().hex[:10]
    org_id: uuid.UUID | None = None
    try:
        async with pg_session_factory() as db:
            org = Organization(name=f"PG HB Org {suffix}", slug=f"pg-hb-{suffix}")
            db.add(org)
            await db.flush()
            org_id = org.id
            job, _ = await job_repository.enqueue(
                db,
                organization_id=org_id,
                job_type="document_reindex",
                resource_id=uuid.uuid4(),
            )
            await db.commit()
            claimed = await job_repository.claim_next(db, worker_id="pg-hb-worker")
            await db.commit()
            assert claimed is not None
            job_id = claimed.id

        # Cancel in independent session
        async with pg_session_factory() as cancel_db:
            assert (
                await job_repository.cancel(
                    cancel_db, job_id=job_id, organization_id=org_id
                )
                is True
            )
            await cancel_db.commit()

        # Worker heartbeat, retry, and stale recovery must all refuse to overwrite cancelled
        async with pg_session_factory() as worker_db:
            assert (
                await job_repository.touch_heartbeat(
                    worker_db, job_id=job_id, worker_id="pg-hb-worker"
                )
                is False
            )
            assert (
                await job_repository.fail_or_retry(
                    worker_db,
                    job_id=job_id,
                    worker_id="pg-hb-worker",
                    error_message="Late failure",
                )
                is None
            )
            recovered = await job_repository.recover_stale_jobs(
                worker_db,
                max_age_seconds=180,
                organization_id=org_id,
                now=datetime.now(timezone.utc) + timedelta(hours=1),
            )
            await worker_db.commit()
            assert recovered == []

            final_job = await job_repository.get_by_id(
                worker_db, job_id, organization_id=org_id
            )
            assert final_job is not None and final_job.status == "cancelled"
    finally:
        await _cleanup_org_and_user(pg_session_factory, org_id=org_id, user_id=None)


@pytest.mark.anyio
async def test_pg_stale_worker_recovery_matrix(
    pg_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    suffix = uuid.uuid4().hex[:10]
    org_id: uuid.UUID | None = None
    try:
        now = datetime.now(timezone.utc)
        stale_ts = now - timedelta(minutes=10)
        fresh_ts = now - timedelta(seconds=15)

        async with pg_session_factory() as db:
            org = Organization(name=f"PG Stale Org {suffix}", slug=f"pg-stale-{suffix}")
            db.add(org)
            await db.flush()
            org_id = org.id

            expired_retry = BackgroundJob(
                organization_id=org_id,
                job_type="document_reindex",
                resource_id=uuid.uuid4(),
                status="running",
                worker_id="dead-pg-worker",
                attempt_count=1,
                max_attempts=3,
                run_after=stale_ts,
                locked_at=stale_ts,
                heartbeat_at=stale_ts,
            )
            orphan_retry = BackgroundJob(
                organization_id=org_id,
                job_type="document_ingest",
                resource_id=uuid.uuid4(),
                status="running",
                worker_id=None,
                attempt_count=1,
                max_attempts=3,
                run_after=stale_ts,
                locked_at=stale_ts,
                heartbeat_at=None,
            )
            orphan_exhausted = BackgroundJob(
                organization_id=org_id,
                job_type="agent_execution",
                resource_id=uuid.uuid4(),
                status="running",
                worker_id=None,
                attempt_count=3,
                max_attempts=3,
                run_after=stale_ts,
                locked_at=stale_ts,
                heartbeat_at=None,
            )
            active_fresh = BackgroundJob(
                organization_id=org_id,
                job_type="workflow_execution",
                resource_id=uuid.uuid4(),
                status="running",
                worker_id="live-pg-worker",
                attempt_count=1,
                max_attempts=3,
                run_after=stale_ts,
                locked_at=stale_ts,
                heartbeat_at=fresh_ts,
            )
            db.add_all([expired_retry, orphan_retry, orphan_exhausted, active_fresh])
            await db.commit()
            ids = {
                "expired_retry": expired_retry.id,
                "orphan_retry": orphan_retry.id,
                "orphan_exhausted": orphan_exhausted.id,
                "active_fresh": active_fresh.id,
            }

        async with pg_session_factory() as recover_db:
            recovered = dict(
                await job_repository.recover_stale_jobs(
                    recover_db,
                    max_age_seconds=180,
                    organization_id=org_id,
                    now=now,
                )
            )
            await recover_db.commit()

        assert recovered == {
            ids["expired_retry"]: "pending",
            ids["orphan_retry"]: "pending",
            ids["orphan_exhausted"]: "failed",
        }

        async with pg_session_factory() as check_db:
            fresh_row = await job_repository.get_by_id(
                check_db, ids["active_fresh"], organization_id=org_id
            )
            assert fresh_row is not None
            assert fresh_row.status == "running"
            assert fresh_row.worker_id == "live-pg-worker"
    finally:
        await _cleanup_org_and_user(pg_session_factory, org_id=org_id, user_id=None)


@pytest.mark.anyio
async def test_pg_fail_or_retry_rejects_stale_attempt_count(
    pg_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    suffix = uuid.uuid4().hex[:10]
    org_id: uuid.UUID | None = None
    try:
        now = datetime.now(timezone.utc)
        async with pg_session_factory() as db:
            org = Organization(name=f"PG Attempt Org {suffix}", slug=f"pg-attempt-{suffix}")
            db.add(org)
            await db.flush()
            org_id = org.id
            job = BackgroundJob(
                organization_id=org_id,
                job_type="agent_execution",
                resource_id=uuid.uuid4(),
                status="running",
                worker_id="pg-attempt-worker",
                attempt_count=1,
                max_attempts=3,
                run_after=now,
                locked_at=now,
                heartbeat_at=now,
            )
            db.add(job)
            await db.commit()
            job_id = job.id

        async def _stale_snapshot_then_advance(db, jid, organization_id=None):
            snapshot = SimpleNamespace(
                id=jid,
                status="running",
                worker_id="pg-attempt-worker",
                attempt_count=1,
                max_attempts=3,
            )
            # Advance the DB row in an independent session to simulate a newer attempt
            async with pg_session_factory() as other_db:
                await other_db.execute(
                    update(BackgroundJob)
                    .where(BackgroundJob.id == jid)
                    .values(attempt_count=2)
                )
                await other_db.commit()
            return snapshot

        async with pg_session_factory() as worker_db:
            with patch.object(
                job_repository, "get_by_id", side_effect=_stale_snapshot_then_advance
            ):
                outcome = await job_repository.fail_or_retry(
                    worker_db,
                    job_id=job_id,
                    worker_id="pg-attempt-worker",
                    error_message="Stale retry attempt",
                    now=now,
                )
            await worker_db.commit()
            assert outcome is None

        async with pg_session_factory() as check_db:
            refetched = await job_repository.get_by_id(
                check_db, job_id, organization_id=org_id
            )
            assert refetched is not None
            assert refetched.status == "running"
            assert refetched.attempt_count == 2
            assert refetched.error_message is None
    finally:
        await _cleanup_org_and_user(pg_session_factory, org_id=org_id, user_id=None)
