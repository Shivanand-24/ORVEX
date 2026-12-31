import importlib.util
import pathlib
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import CheckConstraint, Index, UniqueConstraint
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.worker_heartbeat import WorkerHeartbeat
from app.repositories.worker_heartbeat_repository import (
    DuplicateWorkerError,
    classify_worker_liveness,
    worker_heartbeat_repository,
)


@pytest.mark.anyio
async def test_register_and_update_worker_heartbeat(db_session: AsyncSession) -> None:
    t0 = datetime(2026, 12, 31, 10, 0, 0, tzinfo=timezone.utc)
    t1 = t0 + timedelta(seconds=30)
    poll_ts = t0 + timedelta(seconds=25)

    record = await worker_heartbeat_repository.register(
        db_session,
        worker_id="orvex-worker-hosta-100-aaa",
        started_at=t0,
        now=t0,
    )
    await db_session.commit()

    assert record.status == "starting"
    assert record.public_id is not None
    assert record.jobs_completed == 0
    assert record.jobs_failed == 0
    assert record.jobs_retried == 0
    assert record.stopped_at is None

    updated = await worker_heartbeat_repository.update_heartbeat(
        db_session,
        worker_id="orvex-worker-hosta-100-aaa",
        status="running",
        last_poll_at=poll_ts,
        jobs_completed=4,
        jobs_failed=1,
        jobs_retried=2,
        now=t1,
    )
    await db_session.commit()
    assert updated is True

    fetched = await worker_heartbeat_repository.get_by_public_id(
        db_session, record.public_id
    )
    assert fetched is not None
    assert fetched.status == "running"
    assert fetched.jobs_completed == 4
    assert fetched.jobs_failed == 1
    assert fetched.jobs_retried == 2
    assert fetched.last_poll_at is not None


@pytest.mark.anyio
async def test_worker_heartbeat_isolation(db_session: AsyncSession) -> None:
    t0 = datetime(2026, 12, 31, 10, 0, 0, tzinfo=timezone.utc)
    t1 = t0 + timedelta(seconds=20)

    await worker_heartbeat_repository.register(
        db_session, worker_id="worker-alpha", now=t0
    )
    await worker_heartbeat_repository.register(
        db_session, worker_id="worker-beta", now=t0
    )
    await db_session.commit()

    assert (
        await worker_heartbeat_repository.update_heartbeat(
            db_session,
            worker_id="worker-alpha",
            status="running",
            jobs_completed=7,
            now=t1,
        )
        is True
    )
    await db_session.commit()

    beta = await worker_heartbeat_repository.get_by_worker_id(db_session, "worker-beta")
    assert beta is not None
    assert beta.status == "starting"
    assert beta.jobs_completed == 0


@pytest.mark.anyio
async def test_worker_heartbeat_counter_and_input_validation(
    db_session: AsyncSession,
) -> None:
    await worker_heartbeat_repository.register(
        db_session, worker_id="worker-val", status="running"
    )
    await db_session.commit()

    with pytest.raises(ValueError, match="jobs_completed"):
        await worker_heartbeat_repository.update_heartbeat(
            db_session, worker_id="worker-val", jobs_completed=-1
        )
    with pytest.raises(ValueError, match="jobs_failed"):
        await worker_heartbeat_repository.update_heartbeat(
            db_session, worker_id="worker-val", jobs_failed=-2
        )
    with pytest.raises(ValueError, match="jobs_retried"):
        await worker_heartbeat_repository.update_heartbeat(
            db_session, worker_id="worker-val", jobs_retried=-3
        )
    with pytest.raises(ValueError, match="worker_id"):
        await worker_heartbeat_repository.register(db_session, worker_id="   ")
    with pytest.raises(ValueError, match="status"):
        await worker_heartbeat_repository.update_status(
            db_session, worker_id="worker-val", status="invalid"
        )
    with pytest.raises(ValueError, match="stale_after_seconds"):
        classify_worker_liveness(
            "running",
            datetime.now(timezone.utc),
            stale_after_seconds=0,
        )

    # DB-level CHECK constraint also rejects negative counters
    bad = WorkerHeartbeat(
        worker_id="worker-bad-db",
        public_id=uuid.uuid4(),
        status="running",
        jobs_completed=-1,
    )
    db_session.add(bad)
    with pytest.raises(IntegrityError):
        await db_session.flush()
    await db_session.rollback()


@pytest.mark.anyio
async def test_stopped_worker_cannot_revert_or_accept_heartbeats(
    db_session: AsyncSession,
) -> None:
    t0 = datetime(2026, 12, 31, 10, 0, 0, tzinfo=timezone.utc)
    t1 = t0 + timedelta(seconds=10)
    t2 = t0 + timedelta(seconds=20)

    await worker_heartbeat_repository.register(
        db_session, worker_id="worker-stop", status="running", now=t0
    )
    await db_session.commit()

    assert (
        await worker_heartbeat_repository.update_status(
            db_session, worker_id="worker-stop", status="stopping", now=t1
        )
        is True
    )
    assert (
        await worker_heartbeat_repository.update_status(
            db_session,
            worker_id="worker-stop",
            status="stopped",
            jobs_completed=3,
            now=t2,
        )
        is True
    )
    await db_session.commit()

    # Subsequent attempts to revert or update heartbeat must be rejected
    assert (
        await worker_heartbeat_repository.update_status(
            db_session,
            worker_id="worker-stop",
            status="running",
            now=t2 + timedelta(seconds=5),
        )
        is False
    )
    assert (
        await worker_heartbeat_repository.update_heartbeat(
            db_session,
            worker_id="worker-stop",
            jobs_completed=99,
            now=t2 + timedelta(seconds=10),
        )
        is False
    )
    await db_session.commit()

    row = await worker_heartbeat_repository.get_by_worker_id(db_session, "worker-stop")
    assert row is not None
    assert row.status == "stopped"
    assert row.stopped_at is not None
    assert row.jobs_completed == 3


def test_liveness_classification_and_boundary_timestamps() -> None:
    now = datetime(2026, 12, 31, 12, 0, 0, tzinfo=timezone.utc)
    exact_cutoff = now - timedelta(seconds=90)
    just_before_cutoff = exact_cutoff - timedelta(microseconds=1)
    naive_live = exact_cutoff.replace(tzinfo=None)

    assert (
        classify_worker_liveness("running", exact_cutoff, now=now, stale_after_seconds=90)
        == "live"
    )
    assert (
        classify_worker_liveness("starting", naive_live, now=now, stale_after_seconds=90)
        == "live"
    )
    assert (
        classify_worker_liveness(
            "running", just_before_cutoff, now=now, stale_after_seconds=90
        )
        == "stale"
    )
    assert (
        classify_worker_liveness("stopping", just_before_cutoff, now=now, stale_after_seconds=90)
        == "stale"
    )
    assert (
        classify_worker_liveness("stopped", now, now=now, stale_after_seconds=90)
        == "stopped"
    )


@pytest.mark.anyio
async def test_status_views_fleet_summary_and_no_worker_id_exposure(
    db_session: AsyncSession,
) -> None:
    now = datetime(2026, 12, 31, 12, 0, 0, tzinfo=timezone.utc)
    await worker_heartbeat_repository.register(
        db_session,
        worker_id="internal-host-111-live",
        status="running",
        started_at=now - timedelta(minutes=5),
        now=now - timedelta(seconds=30),
    )
    await worker_heartbeat_repository.update_heartbeat(
        db_session,
        worker_id="internal-host-111-live",
        jobs_completed=10,
        jobs_failed=1,
        jobs_retried=2,
        now=now - timedelta(seconds=30),
    )
    await worker_heartbeat_repository.register(
        db_session,
        worker_id="internal-host-222-stale",
        status="running",
        started_at=now - timedelta(minutes=10),
        now=now - timedelta(seconds=120),
    )
    await worker_heartbeat_repository.update_heartbeat(
        db_session,
        worker_id="internal-host-222-stale",
        jobs_completed=5,
        jobs_failed=2,
        jobs_retried=0,
        now=now - timedelta(seconds=120),
    )
    await worker_heartbeat_repository.register(
        db_session,
        worker_id="internal-host-333-stopped",
        status="stopped",
        started_at=now - timedelta(minutes=20),
        now=now - timedelta(minutes=2),
    )
    await db_session.commit()

    view = await worker_heartbeat_repository.get_status_view(
        db_session,
        worker_id="internal-host-111-live",
        now=now,
        stale_after_seconds=90,
    )
    assert view is not None
    assert "worker_id" not in view
    assert view["liveness"] == "live"
    assert view["heartbeat_age_seconds"] == 30.0
    assert view["jobs_completed"] == 10

    listed = await worker_heartbeat_repository.list_workers(
        db_session, now=now, stale_after_seconds=90, include_stopped=True
    )
    assert len(listed) == 3
    assert all("worker_id" not in item for item in listed)

    active_only = await worker_heartbeat_repository.list_workers(
        db_session, now=now, stale_after_seconds=90, include_stopped=False
    )
    assert len(active_only) == 2

    summary = await worker_heartbeat_repository.get_fleet_summary(
        db_session, now=now, stale_after_seconds=90
    )
    assert summary == {
        "total_workers": 3,
        "live_workers": 1,
        "stale_workers": 1,
        "stopped_workers": 1,
        "counts_by_status": {
            "starting": 0,
            "running": 2,
            "stopping": 0,
            "stopped": 1,
        },
        "total_jobs_completed": 15,
        "total_jobs_failed": 3,
        "total_jobs_retried": 2,
        "oldest_active_heartbeat_age_seconds": 120.0,
        "stale_after_seconds": 90,
    }


@pytest.mark.anyio
async def test_public_id_uniqueness_constraint(db_session: AsyncSession) -> None:
    shared_public_id = uuid.uuid4()
    await worker_heartbeat_repository.register(
        db_session,
        worker_id="worker-uniq-1",
        public_id=shared_public_id,
    )
    await db_session.commit()

    with pytest.raises(IntegrityError):
        await worker_heartbeat_repository.register(
            db_session,
            worker_id="worker-uniq-2",
            public_id=shared_public_id,
        )
        await db_session.flush()
    await db_session.rollback()


def test_migration_0011_lineage_and_model_constraints() -> None:
    mig_path = (
        pathlib.Path(__file__).resolve().parents[1]
        / "alembic"
        / "versions"
        / "0011_worker_heartbeats.py"
    )
    spec = importlib.util.spec_from_file_location("mig_0011", mig_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    assert mod.revision == "0011_worker_heartbeats"
    assert mod.down_revision == "0010_job_request_id"
    assert callable(mod.upgrade)
    assert callable(mod.downgrade)

    table = WorkerHeartbeat.__table__
    assert table.name == "worker_heartbeats"
    check_names = {
        c.name for c in table.constraints if isinstance(c, CheckConstraint)
    }
    assert {
        "chk_worker_hb_status",
        "chk_worker_hb_jobs_completed_nonneg",
        "chk_worker_hb_jobs_failed_nonneg",
        "chk_worker_hb_jobs_retried_nonneg",
    }.issubset(check_names)
    unique_names = {
        c.name for c in table.constraints if isinstance(c, UniqueConstraint)
    }
    assert "uq_worker_heartbeats_public_id" in unique_names
    index_names = {idx.name for idx in table.indexes if isinstance(idx, Index)}
    assert "idx_worker_heartbeats_status_hb" in index_names


@pytest.mark.anyio
@pytest.mark.parametrize(
    "start_status,target_status",
    [
        ("starting", "running"),
        ("starting", "stopping"),
        ("starting", "stopped"),
        ("running", "stopping"),
        ("running", "stopped"),
        ("stopping", "stopped"),
    ],
)
async def test_all_allowed_lifecycle_transitions(
    db_session: AsyncSession,
    start_status: str,
    target_status: str,
) -> None:
    wid = f"worker-allow-{start_status}-{target_status}"
    t0 = datetime(2026, 12, 31, 10, 0, 0, tzinfo=timezone.utc)
    t1 = t0 + timedelta(seconds=10)

    await worker_heartbeat_repository.register(
        db_session, worker_id=wid, status=start_status, now=t0
    )
    await db_session.commit()

    ok = await worker_heartbeat_repository.update_status(
        db_session, worker_id=wid, status=target_status, now=t1
    )
    await db_session.commit()
    assert ok is True

    row = await worker_heartbeat_repository.get_by_worker_id(db_session, wid)
    assert row is not None
    assert row.status == target_status
    if target_status == "stopped":
        assert row.stopped_at is not None


@pytest.mark.anyio
@pytest.mark.parametrize(
    "start_status,target_status",
    [
        ("starting", "starting"),
        ("running", "starting"),
        ("running", "running"),
        ("stopping", "starting"),
        ("stopping", "running"),
        ("stopping", "stopping"),
        ("stopped", "starting"),
        ("stopped", "running"),
        ("stopped", "stopping"),
        ("stopped", "stopped"),
    ],
)
async def test_all_rejected_lifecycle_transitions(
    db_session: AsyncSession,
    start_status: str,
    target_status: str,
) -> None:
    wid = f"worker-reject-{start_status}-{target_status}"
    t0 = datetime(2026, 12, 31, 10, 0, 0, tzinfo=timezone.utc)
    t1 = t0 + timedelta(seconds=10)

    await worker_heartbeat_repository.register(
        db_session, worker_id=wid, status=start_status, now=t0
    )
    await db_session.commit()

    ok = await worker_heartbeat_repository.update_status(
        db_session, worker_id=wid, status=target_status, now=t1
    )
    await db_session.commit()
    assert ok is False

    row = await worker_heartbeat_repository.get_by_worker_id(db_session, wid)
    assert row is not None
    assert row.status == start_status


@pytest.mark.anyio
async def test_heartbeat_allows_same_status_but_rejects_backward_and_stopped(
    db_session: AsyncSession,
) -> None:
    t0 = datetime(2026, 12, 31, 10, 0, 0, tzinfo=timezone.utc)
    await worker_heartbeat_repository.register(
        db_session, worker_id="worker-hb-guard", status="running", now=t0
    )
    await db_session.commit()

    # Same-status refresh is allowed for active workers
    assert (
        await worker_heartbeat_repository.update_heartbeat(
            db_session,
            worker_id="worker-hb-guard",
            status="running",
            jobs_completed=2,
            now=t0 + timedelta(seconds=5),
        )
        is True
    )
    # Backward transition rejected even via update_heartbeat
    assert (
        await worker_heartbeat_repository.update_heartbeat(
            db_session,
            worker_id="worker-hb-guard",
            status="starting",
            jobs_completed=99,
            now=t0 + timedelta(seconds=10),
        )
        is False
    )
    await db_session.commit()

    row = await worker_heartbeat_repository.get_by_worker_id(
        db_session, "worker-hb-guard"
    )
    assert row is not None
    assert row.status == "running"
    assert row.jobs_completed == 2


@pytest.mark.anyio
async def test_duplicate_worker_registration_preserves_existing_record(
    db_session: AsyncSession,
) -> None:
    orig_public_id = uuid.uuid4()
    t0 = datetime(2026, 12, 31, 10, 0, 0, tzinfo=timezone.utc)
    t1 = t0 + timedelta(seconds=30)

    await worker_heartbeat_repository.register(
        db_session,
        worker_id="worker-dup",
        public_id=orig_public_id,
        status="running",
        started_at=t0,
        now=t0,
    )
    await worker_heartbeat_repository.update_heartbeat(
        db_session,
        worker_id="worker-dup",
        status="stopped",
        jobs_completed=12,
        jobs_failed=3,
        jobs_retried=1,
        now=t1,
    )
    await db_session.commit()

    with pytest.raises(DuplicateWorkerError):
        await worker_heartbeat_repository.register(
            db_session,
            worker_id="worker-dup",
            public_id=uuid.uuid4(),
            status="starting",
            started_at=t1 + timedelta(minutes=5),
            now=t1 + timedelta(minutes=5),
        )

    # Existing record must be completely untouched
    row = await worker_heartbeat_repository.get_by_worker_id(db_session, "worker-dup")
    assert row is not None
    assert row.public_id == orig_public_id
    assert row.status == "stopped"
    assert row.stopped_at is not None
    assert row.jobs_completed == 12
    assert row.jobs_failed == 3
    assert row.jobs_retried == 1
    assert row.started_at.replace(tzinfo=timezone.utc) == t0


@pytest.mark.anyio
async def test_database_generated_timestamps_when_now_omitted(
    db_session: AsyncSession,
) -> None:
    record = await worker_heartbeat_repository.register(
        db_session,
        worker_id="worker-db-clock",
        status="starting",
    )
    await db_session.commit()
    assert record.started_at is not None
    assert record.last_heartbeat_at is not None
    assert record.created_at is not None
    assert record.updated_at is not None

    assert (
        await worker_heartbeat_repository.update_heartbeat(
            db_session,
            worker_id="worker-db-clock",
            status="running",
            jobs_completed=1,
        )
        is True
    )
    await db_session.commit()

    view = await worker_heartbeat_repository.get_status_view(
        db_session,
        worker_id="worker-db-clock",
        stale_after_seconds=90,
    )
    assert view is not None
    assert view["liveness"] == "live"
    assert view["jobs_completed"] == 1

    summary = await worker_heartbeat_repository.get_fleet_summary(
        db_session,
        stale_after_seconds=90,
    )
    assert summary["live_workers"] >= 1


@pytest.mark.anyio
async def test_competing_transitions_only_one_wins_stop(
    db_session: AsyncSession,
) -> None:
    t0 = datetime(2026, 12, 31, 10, 0, 0, tzinfo=timezone.utc)
    await worker_heartbeat_repository.register(
        db_session, worker_id="worker-race", status="stopping", now=t0
    )
    await db_session.commit()

    first = await worker_heartbeat_repository.update_status(
        db_session, worker_id="worker-race", status="stopped", now=t0 + timedelta(seconds=1)
    )
    second = await worker_heartbeat_repository.update_status(
        db_session, worker_id="worker-race", status="stopped", now=t0 + timedelta(seconds=2)
    )
    await db_session.commit()

    assert first is True
    assert second is False
    row = await worker_heartbeat_repository.get_by_worker_id(db_session, "worker-race")
    assert row is not None
    assert row.status == "stopped"
