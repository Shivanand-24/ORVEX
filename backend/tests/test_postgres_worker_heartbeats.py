"""Opt-in PostgreSQL 18 concurrency and reliability tests for durable worker heartbeats.

Safety guarantees:
- Requires explicit `ORVEX_PG_TEST_DATABASE_URL` targeting `orvex_test_phase_7_4_4`.
- Absent env var -> skips cleanly.
- Never prints or logs the URL, username, password, or credentials.
- Verifies `SELECT current_database()` == `orvex_test_phase_7_4_4` and
  Alembic revision == `0012_user_platform_admin`.
- Never modifies `orvex_db` and never runs migrations automatically.
- Cleans up only rows created by each test.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone
from typing import AsyncGenerator

import pytest
from sqlalchemy import delete, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool

from app.models import BackgroundJob, Organization, WorkerHeartbeat
from app.repositories.job_repository import job_repository
from app.repositories.worker_heartbeat_repository import (
    DuplicateWorkerError,
    worker_heartbeat_repository,
)
from app.worker import (
    BackgroundWorker,
    JobContext,
    JobHandlerRegistry,
    WorkerConfig,
)
from tests.test_postgres_concurrency import (
    REQUIRED_TEST_DB_NAME,
    _get_validated_pg_url_or_skip,
)

REQUIRED_WORKER_HB_REVISION = "0012_user_platform_admin"


async def _wait_barrier(ready_count: list[int], total: int, event: asyncio.Event) -> None:
    ready_count[0] += 1
    if ready_count[0] >= total:
        event.set()
    await event.wait()


@pytest.fixture
async def pg_hb_engine() -> AsyncGenerator[AsyncEngine, None]:
    url = _get_validated_pg_url_or_skip()
    engine = create_async_engine(url, poolclass=NullPool)
    try:
        async with engine.connect() as conn:
            db_name = (await conn.execute(text("SELECT current_database()"))).scalar_one()
            if db_name != REQUIRED_TEST_DB_NAME:
                pytest.fail(
                    f"Refusing to run tests against '{db_name}'; expected '{REQUIRED_TEST_DB_NAME}'.",
                    pytrace=False,
                )
            rev = (
                await conn.execute(text("SELECT version_num FROM alembic_version"))
            ).scalar_one_or_none()
            if rev != REQUIRED_WORKER_HB_REVISION:
                pytest.fail(
                    f"Expected Alembic revision '{REQUIRED_WORKER_HB_REVISION}' on "
                    f"'{REQUIRED_TEST_DB_NAME}', got '{rev}'.",
                    pytrace=False,
                )
        yield engine
    finally:
        await engine.dispose()


@pytest.fixture
def pg_hb_session_factory(
    pg_hb_engine: AsyncEngine,
) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(
        bind=pg_hb_engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autocommit=False,
        autoflush=False,
    )


@pytest.mark.anyio
async def test_pg_graceful_shutdown_concurrent_stopping_and_job_complete(
    pg_hb_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Repeat 3x on real PostgreSQL to prove stopping transition never races job complete()."""
    created_orgs: list[uuid.UUID] = []
    created_workers: list[str] = []
    try:
        for i in range(3):
            suffix = uuid.uuid4().hex[:8]
            worker_id = f"pg-hb-shutdown-{i}-{suffix}"
            created_workers.append(worker_id)

            async with pg_hb_session_factory() as db:
                org = Organization(
                    name=f"PG HB Shutdown {i} {suffix}",
                    slug=f"pg-hb-shutdown-{i}-{suffix}",
                )
                db.add(org)
                await db.flush()
                created_orgs.append(org.id)
                job, _ = await job_repository.enqueue(
                    db,
                    organization_id=org.id,
                    job_type="document_reindex",
                    resource_id=uuid.uuid4(),
                )
                await db.commit()
                job_id = job.id

            worker_ref: dict[str, BackgroundWorker] = {}

            async def handler(_ctx: JobContext) -> None:
                worker_ref["w"].request_shutdown()
                await asyncio.sleep(0.05)

            registry = JobHandlerRegistry()
            registry.register("document_reindex", handler)

            worker = BackgroundWorker(
                session_factory=pg_hb_session_factory,
                config=WorkerConfig(
                    worker_id=worker_id,
                    poll_interval_seconds=0.05,
                    max_backoff_seconds=0.1,
                    heartbeat_interval_seconds=5.0,
                    shutdown_grace_seconds=5.0,
                ),
                registry=registry,
            )
            worker_ref["w"] = worker
            await worker.run_forever()

            async with pg_hb_session_factory() as check_db:
                job_row = (
                    await check_db.execute(
                        select(BackgroundJob).where(BackgroundJob.id == job_id)
                    )
                ).scalar_one()
                hb_row = await worker_heartbeat_repository.get_by_worker_id(
                    check_db, worker_id
                )

            assert job_row.status == "completed"
            assert hb_row is not None
            assert hb_row.status == "stopped"
            assert hb_row.stopped_at is not None
            assert hb_row.jobs_completed == 1
    finally:
        async with pg_hb_session_factory() as cleanup_db:
            if created_workers:
                await cleanup_db.execute(
                    delete(WorkerHeartbeat).where(
                        WorkerHeartbeat.worker_id.in_(created_workers)
                    )
                )
            if created_orgs:
                await cleanup_db.execute(
                    delete(Organization).where(Organization.id.in_(created_orgs))
                )
            await cleanup_db.commit()


@pytest.mark.anyio
async def test_pg_concurrent_multi_worker_heartbeats_isolated(
    pg_hb_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    suffix = uuid.uuid4().hex[:8]
    worker_ids = [f"pg-hb-multi-{i}-{suffix}" for i in range(3)]
    org_id: uuid.UUID | None = None
    try:
        async with pg_hb_session_factory() as db:
            org = Organization(
                name=f"PG HB Multi {suffix}",
                slug=f"pg-hb-multi-{suffix}",
            )
            db.add(org)
            await db.flush()
            org_id = org.id
            job_ids = []
            for _ in range(9):
                j, _ = await job_repository.enqueue(
                    db,
                    organization_id=org.id,
                    job_type="document_reindex",
                    resource_id=uuid.uuid4(),
                )
                job_ids.append(j.id)
            await db.commit()

        async def handler(_ctx: JobContext) -> None:
            await asyncio.sleep(0.02)

        registry = JobHandlerRegistry()
        registry.register("document_reindex", handler)

        workers = [
            BackgroundWorker(
                session_factory=pg_hb_session_factory,
                config=WorkerConfig(
                    worker_id=wid,
                    poll_interval_seconds=0.05,
                    max_backoff_seconds=0.1,
                    heartbeat_interval_seconds=0.05,
                    stale_job_max_age_seconds=1,
                ),
                registry=registry,
            )
            for wid in worker_ids
        ]
        tasks = [asyncio.create_task(w.run_forever()) for w in workers]

        # Wait until all 9 jobs complete
        deadline = asyncio.get_running_loop().time() + 10.0
        while True:
            async with pg_hb_session_factory() as check_db:
                statuses = (
                    await check_db.execute(
                        select(BackgroundJob.status).where(BackgroundJob.id.in_(job_ids))
                    )
                ).scalars().all()
            if all(s == "completed" for s in statuses):
                break
            if asyncio.get_running_loop().time() >= deadline:
                raise AssertionError(f"Jobs did not all complete in time: {statuses}")
            await asyncio.sleep(0.05)

        for w in workers:
            w.request_shutdown()
        await asyncio.gather(*tasks)

        async with pg_hb_session_factory() as check_db:
            rows = (
                await check_db.execute(
                    select(WorkerHeartbeat).where(
                        WorkerHeartbeat.worker_id.in_(worker_ids)
                    )
                )
            ).scalars().all()

        assert len(rows) == 3
        assert len({r.public_id for r in rows}) == 3
        assert all(r.status == "stopped" for r in rows)
        assert sum(r.jobs_completed for r in rows) == 9
    finally:
        async with pg_hb_session_factory() as cleanup_db:
            await cleanup_db.execute(
                delete(WorkerHeartbeat).where(WorkerHeartbeat.worker_id.in_(worker_ids))
            )
            if org_id is not None:
                await cleanup_db.execute(
                    delete(Organization).where(Organization.id == org_id)
                )
            await cleanup_db.commit()


@pytest.mark.anyio
async def test_pg_concurrent_duplicate_registration_race(
    pg_hb_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    worker_id = f"pg-hb-duprace-{uuid.uuid4().hex[:8]}"
    pub_ids = [uuid.uuid4(), uuid.uuid4()]
    ready = [0]
    barrier = asyncio.Event()
    try:
        async def attempt_register(idx: int) -> str:
            async with pg_hb_session_factory() as db:
                await _wait_barrier(ready, 2, barrier)
                try:
                    await worker_heartbeat_repository.register(
                        db,
                        worker_id=worker_id,
                        public_id=pub_ids[idx],
                        status="starting",
                    )
                    await db.commit()
                    return "won"
                except DuplicateWorkerError:
                    await db.rollback()
                    return "duplicate"

        outcomes = await asyncio.gather(attempt_register(0), attempt_register(1))
        assert sorted(outcomes) == ["duplicate", "won"]

        winner_pub = pub_ids[outcomes.index("won")]
        async with pg_hb_session_factory() as check_db:
            row = await worker_heartbeat_repository.get_by_worker_id(
                check_db, worker_id
            )
        assert row is not None
        assert row.public_id == winner_pub
        assert row.status == "starting"
    finally:
        async with pg_hb_session_factory() as cleanup_db:
            await cleanup_db.execute(
                delete(WorkerHeartbeat).where(WorkerHeartbeat.worker_id == worker_id)
            )
            await cleanup_db.commit()


@pytest.mark.anyio
async def test_pg_concurrent_stop_transition_race(
    pg_hb_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    worker_id = f"pg-hb-stoprace-{uuid.uuid4().hex[:8]}"
    ready = [0]
    barrier = asyncio.Event()
    try:
        async with pg_hb_session_factory() as db:
            await worker_heartbeat_repository.register(
                db, worker_id=worker_id, status="stopping"
            )
            await db.commit()

        async def attempt_stop() -> bool:
            async with pg_hb_session_factory() as db:
                await _wait_barrier(ready, 2, barrier)
                won = await worker_heartbeat_repository.update_status(
                    db, worker_id=worker_id, status="stopped"
                )
                await db.commit()
                return won

        results = await asyncio.gather(attempt_stop(), attempt_stop())
        assert sorted(results) == [False, True]

        async with pg_hb_session_factory() as check_db:
            row = await worker_heartbeat_repository.get_by_worker_id(
                check_db, worker_id
            )
        assert row is not None
        assert row.status == "stopped"
        assert row.stopped_at is not None
    finally:
        async with pg_hb_session_factory() as cleanup_db:
            await cleanup_db.execute(
                delete(WorkerHeartbeat).where(WorkerHeartbeat.worker_id == worker_id)
            )
            await cleanup_db.commit()


@pytest.mark.anyio
async def test_pg_check_constraints_and_public_id_uniqueness(
    pg_hb_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    prefix = f"pg-hb-chk-{uuid.uuid4().hex[:8]}"
    shared_pub = uuid.uuid4()
    created_ids = [f"{prefix}-ok", f"{prefix}-dup", f"{prefix}-badstatus", f"{prefix}-negc", f"{prefix}-negf", f"{prefix}-negr"]
    try:
        async with pg_hb_session_factory() as db:
            await worker_heartbeat_repository.register(
                db, worker_id=f"{prefix}-ok", public_id=shared_pub, status="running"
            )
            await db.commit()

        # Duplicate public_id
        async with pg_hb_session_factory() as db:
            db.add(WorkerHeartbeat(worker_id=f"{prefix}-dup", public_id=shared_pub, status="running"))
            with pytest.raises(IntegrityError):
                await db.flush()
            await db.rollback()

        # Invalid status CHECK constraint
        async with pg_hb_session_factory() as db:
            db.add(WorkerHeartbeat(worker_id=f"{prefix}-badstatus", public_id=uuid.uuid4(), status="crashed"))
            with pytest.raises(IntegrityError):
                await db.flush()
            await db.rollback()

        # Negative counter CHECK constraints
        for suffix, kwargs in (
            ("negc", {"jobs_completed": -1}),
            ("negf", {"jobs_failed": -1}),
            ("negr", {"jobs_retried": -1}),
        ):
            async with pg_hb_session_factory() as db:
                db.add(
                    WorkerHeartbeat(
                        worker_id=f"{prefix}-{suffix}",
                        public_id=uuid.uuid4(),
                        status="running",
                        **kwargs,
                    )
                )
                with pytest.raises(IntegrityError):
                    await db.flush()
                await db.rollback()
    finally:
        async with pg_hb_session_factory() as cleanup_db:
            await cleanup_db.execute(
                delete(WorkerHeartbeat).where(WorkerHeartbeat.worker_id.in_(created_ids))
            )
            await cleanup_db.commit()


@pytest.mark.anyio
async def test_pg_db_clock_liveness_classification(
    pg_hb_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    suffix = uuid.uuid4().hex[:8]
    live_id = f"pg-hb-clock-live-{suffix}"
    stale_id = f"pg-hb-clock-stale-{suffix}"
    try:
        async with pg_hb_session_factory() as db:
            await worker_heartbeat_repository.register(
                db, worker_id=live_id, status="running"
            )
            old_ts = datetime.now(timezone.utc) - timedelta(seconds=300)
            await worker_heartbeat_repository.register(
                db, worker_id=stale_id, status="running", started_at=old_ts, now=old_ts
            )
            await db.commit()

        async with pg_hb_session_factory() as check_db:
            live_view = await worker_heartbeat_repository.get_status_view(
                check_db, worker_id=live_id, stale_after_seconds=90
            )
            stale_view = await worker_heartbeat_repository.get_status_view(
                check_db, worker_id=stale_id, stale_after_seconds=90
            )
            summary = await worker_heartbeat_repository.get_fleet_summary(
                check_db, stale_after_seconds=90
            )

        assert live_view is not None and live_view["liveness"] == "live"
        assert stale_view is not None and stale_view["liveness"] == "stale"
        assert "worker_id" not in live_view
        assert "worker_id" not in stale_view
        assert summary["live_workers"] >= 1
        assert summary["stale_workers"] >= 1
    finally:
        async with pg_hb_session_factory() as cleanup_db:
            await cleanup_db.execute(
                delete(WorkerHeartbeat).where(
                    WorkerHeartbeat.worker_id.in_([live_id, stale_id])
                )
            )
            await cleanup_db.commit()
