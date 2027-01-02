from datetime import datetime, timedelta, timezone
from typing import Any, Sequence
from uuid import UUID

from sqlalchemy import and_, case, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_request_id
from app.core.middleware import _SAFE_REQUEST_ID_RE
from app.models.job import BackgroundJob

VALID_JOB_TYPES = frozenset(
    {"document_ingest", "document_reindex", "agent_execution", "workflow_execution"}
)
VALID_JOB_STATUSES = frozenset(
    {"pending", "running", "completed", "failed", "cancelled"}
)


def compute_backoff_seconds(
    attempt_count: int,
    *,
    base_backoff_seconds: int = 15,
    max_backoff_seconds: int = 300,
) -> int:
    """Compute bounded exponential retry backoff in seconds."""
    exponent = max(0, int(attempt_count) - 1)
    return min(int(base_backoff_seconds) * (2 ** exponent), int(max_backoff_seconds))


class JobRepository:
    """Encapsulates tenant-scoped, concurrency-safe access to durable background_jobs."""

    async def _resolve_now(
        self,
        db: AsyncSession,
        now: datetime | None,
    ) -> datetime:
        """Return explicit `now` unchanged, or resolve current UTC time from DB clock."""
        if now is not None:
            return now
        db_now = (await db.execute(select(func.now()))).scalar_one()
        if isinstance(db_now, datetime):
            return (
                db_now.replace(tzinfo=timezone.utc)
                if db_now.tzinfo is None
                else db_now.astimezone(timezone.utc)
            )
        parsed = datetime.fromisoformat(str(db_now))
        return (
            parsed.replace(tzinfo=timezone.utc)
            if parsed.tzinfo is None
            else parsed.astimezone(timezone.utc)
        )

    async def enqueue(
        self,
        db: AsyncSession,
        *,
        organization_id: UUID,
        job_type: str,
        resource_id: UUID,
        payload: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
        priority: int = 0,
        max_attempts: int = 3,
        run_after: datetime | None = None,
    ) -> tuple[BackgroundJob, bool]:
        """Insert a durable pending job idempotently.

        Returns `(job, created)` where `created` is False if an existing job matched
        `(organization_id, job_type, idempotency_key)`.
        """
        if job_type not in VALID_JOB_TYPES:
            raise ValueError(f"Invalid job_type '{job_type}'.")
        if max_attempts < 1:
            raise ValueError("max_attempts must be >= 1.")

        cleaned_key = idempotency_key.strip() if idempotency_key and idempotency_key.strip() else None
        if cleaned_key is not None and len(cleaned_key) > 128:
            raise ValueError("idempotency_key cannot exceed 128 characters.")

        if cleaned_key is not None:
            existing = await self.find_by_idempotency_key(
                db,
                organization_id=organization_id,
                job_type=job_type,
                idempotency_key=cleaned_key,
            )
            if existing is not None:
                return existing, False

        now = datetime.now(timezone.utc)
        raw_rid = get_request_id()
        safe_request_id: str | None = None
        if isinstance(raw_rid, str):
            cleaned_rid = raw_rid.strip()
            if _SAFE_REQUEST_ID_RE.fullmatch(cleaned_rid):
                safe_request_id = cleaned_rid

        job = BackgroundJob(
            organization_id=organization_id,
            job_type=job_type,
            resource_id=resource_id,
            idempotency_key=cleaned_key,
            request_id=safe_request_id,
            status="pending",
            priority=priority,
            attempt_count=0,
            max_attempts=max_attempts,
            run_after=run_after or now,
            payload=dict(payload or {}),
            created_at=now,
            updated_at=now,
        )
        try:
            async with db.begin_nested():
                db.add(job)
                await db.flush()
            return job, True
        except IntegrityError:
            if cleaned_key is not None:
                existing = await self.find_by_idempotency_key(
                    db,
                    organization_id=organization_id,
                    job_type=job_type,
                    idempotency_key=cleaned_key,
                )
                if existing is not None:
                    return existing, False
            raise

    async def find_by_idempotency_key(
        self,
        db: AsyncSession,
        *,
        organization_id: UUID,
        job_type: str,
        idempotency_key: str,
    ) -> BackgroundJob | None:
        stmt = select(BackgroundJob).where(
            BackgroundJob.organization_id == organization_id,
            BackgroundJob.job_type == job_type,
            BackgroundJob.idempotency_key == idempotency_key,
        )
        return (await db.execute(stmt)).scalar_one_or_none()

    async def get_by_id(
        self,
        db: AsyncSession,
        job_id: UUID,
        *,
        organization_id: UUID | None = None,
    ) -> BackgroundJob | None:
        stmt = select(BackgroundJob).where(BackgroundJob.id == job_id)
        if organization_id is not None:
            stmt = stmt.where(BackgroundJob.organization_id == organization_id)
        return (await db.execute(stmt)).scalar_one_or_none()

    async def list_by_organization(
        self,
        db: AsyncSession,
        *,
        organization_id: UUID,
        status: str | None = None,
        job_type: str | None = None,
        skip: int = 0,
        limit: int = 100,
    ) -> Sequence[BackgroundJob]:
        stmt = select(BackgroundJob).where(BackgroundJob.organization_id == organization_id)
        if status is not None:
            stmt = stmt.where(BackgroundJob.status == status)
        if job_type is not None:
            stmt = stmt.where(BackgroundJob.job_type == job_type)
        stmt = stmt.order_by(BackgroundJob.created_at.desc()).offset(skip).limit(limit)
        return (await db.execute(stmt)).scalars().all()

    async def claim_next(
        self,
        db: AsyncSession,
        *,
        worker_id: str,
        job_types: Sequence[str] | None = None,
        now: datetime | None = None,
    ) -> BackgroundJob | None:
        """Atomically claim the next eligible pending job (FOR UPDATE SKIP LOCKED on PostgreSQL)."""
        cleaned_worker = (worker_id or "").strip()
        if not cleaned_worker or len(cleaned_worker) > 100:
            raise ValueError("worker_id must be non-empty and at most 100 characters.")

        ts = now or datetime.now(timezone.utc)
        dialect_name = db.bind.dialect.name if db.bind is not None else ""

        stmt = select(BackgroundJob.id).where(
            BackgroundJob.status == "pending",
            BackgroundJob.run_after <= ts,
        )
        if job_types is not None:
            if not job_types:
                return None
            stmt = stmt.where(BackgroundJob.job_type.in_(list(job_types)))

        stmt = (
            stmt.order_by(BackgroundJob.priority.desc(), BackgroundJob.created_at.asc())
            .limit(1)
        )
        if dialect_name == "postgresql":
            stmt = stmt.with_for_update(skip_locked=True)

        candidate_id = (await db.execute(stmt)).scalar_one_or_none()
        if candidate_id is None:
            return None

        claim_stmt = (
            update(BackgroundJob)
            .where(
                BackgroundJob.id == candidate_id,
                BackgroundJob.status == "pending",
            )
            .values(
                status="running",
                worker_id=cleaned_worker,
                locked_at=ts,
                heartbeat_at=ts,
                attempt_count=BackgroundJob.attempt_count + 1,
                updated_at=ts,
            )
        )
        result = await db.execute(claim_stmt)
        await db.flush()
        if result.rowcount != 1:
            return None
        return await self.get_by_id(db, candidate_id)

    async def touch_heartbeat(
        self,
        db: AsyncSession,
        *,
        job_id: UUID,
        worker_id: str,
        now: datetime | None = None,
    ) -> bool:
        """Update heartbeat_at only if this worker still owns the running job."""
        ts = now or datetime.now(timezone.utc)
        stmt = (
            update(BackgroundJob)
            .where(
                BackgroundJob.id == job_id,
                BackgroundJob.status == "running",
                BackgroundJob.worker_id == worker_id,
            )
            .values(heartbeat_at=ts, updated_at=ts)
        )
        result = await db.execute(stmt)
        await db.flush()
        return result.rowcount == 1

    async def complete(
        self,
        db: AsyncSession,
        *,
        job_id: UUID,
        worker_id: str,
        now: datetime | None = None,
    ) -> bool:
        """Mark a running job completed only if owned by worker_id."""
        ts = now or datetime.now(timezone.utc)
        stmt = (
            update(BackgroundJob)
            .where(
                BackgroundJob.id == job_id,
                BackgroundJob.status == "running",
                BackgroundJob.worker_id == worker_id,
            )
            .values(
                status="completed",
                error_message=None,
                completed_at=ts,
                updated_at=ts,
            )
        )
        result = await db.execute(stmt)
        await db.flush()
        return result.rowcount == 1

    async def fail_or_retry(
        self,
        db: AsyncSession,
        *,
        job_id: UUID,
        worker_id: str | None,
        error_message: str,
        base_backoff_seconds: int = 15,
        max_backoff_seconds: int = 300,
        now: datetime | None = None,
    ) -> str | None:
        """Transition a running job to retry ('pending') or terminal 'failed'.

        Returns the new status ('pending' or 'failed'), or None if this worker no longer owns it
        or its status/attempt_count changed concurrently.
        """
        ts = now or datetime.now(timezone.utc)
        job = await self.get_by_id(db, job_id)
        if job is None or job.status != "running" or job.worker_id != worker_id:
            return None

        expected_attempt = job.attempt_count
        worker_match = (
            BackgroundJob.worker_id.is_(None)
            if worker_id is None
            else BackgroundJob.worker_id == worker_id
        )
        safe_err = (error_message or "Job failed.")[:1000]
        if expected_attempt < job.max_attempts:
            delay = compute_backoff_seconds(
                expected_attempt,
                base_backoff_seconds=base_backoff_seconds,
                max_backoff_seconds=max_backoff_seconds,
            )
            stmt = (
                update(BackgroundJob)
                .where(
                    BackgroundJob.id == job_id,
                    BackgroundJob.status == "running",
                    worker_match,
                    BackgroundJob.attempt_count == expected_attempt,
                )
                .values(
                    status="pending",
                    run_after=ts + timedelta(seconds=delay),
                    locked_at=None,
                    heartbeat_at=None,
                    worker_id=None,
                    error_message=safe_err,
                    updated_at=ts,
                )
            )
            result = await db.execute(stmt)
            await db.flush()
            return "pending" if result.rowcount == 1 else None

        stmt = (
            update(BackgroundJob)
            .where(
                BackgroundJob.id == job_id,
                BackgroundJob.status == "running",
                worker_match,
                BackgroundJob.attempt_count == expected_attempt,
            )
            .values(
                status="failed",
                error_message=safe_err,
                completed_at=ts,
                updated_at=ts,
            )
        )
        result = await db.execute(stmt)
        await db.flush()
        return "failed" if result.rowcount == 1 else None

    async def cancel(
        self,
        db: AsyncSession,
        *,
        job_id: UUID,
        organization_id: UUID,
        now: datetime | None = None,
    ) -> bool:
        """Atomically cancel a pending or running job belonging to organization_id."""
        ts = now or datetime.now(timezone.utc)
        stmt = (
            update(BackgroundJob)
            .where(
                BackgroundJob.id == job_id,
                BackgroundJob.organization_id == organization_id,
                BackgroundJob.status.in_(["pending", "running"]),
            )
            .values(
                status="cancelled",
                completed_at=ts,
                updated_at=ts,
            )
        )
        result = await db.execute(stmt)
        await db.flush()
        return result.rowcount == 1

    async def cancel_by_resource(
        self,
        db: AsyncSession,
        *,
        organization_id: UUID,
        job_type: str,
        resource_id: UUID,
        now: datetime | None = None,
    ) -> int:
        """Atomically cancel all active (pending/running) jobs for a tenant-scoped resource."""
        ts = now or datetime.now(timezone.utc)
        stmt = (
            update(BackgroundJob)
            .where(
                BackgroundJob.organization_id == organization_id,
                BackgroundJob.job_type == job_type,
                BackgroundJob.resource_id == resource_id,
                BackgroundJob.status.in_(["pending", "running"]),
            )
            .values(
                status="cancelled",
                completed_at=ts,
                updated_at=ts,
            )
        )
        result = await db.execute(stmt)
        await db.flush()
        return int(result.rowcount or 0)

    async def recover_stale_jobs(
        self,
        db: AsyncSession,
        *,
        max_age_seconds: int = 180,
        base_backoff_seconds: int = 15,
        max_backoff_seconds: int = 300,
        organization_id: UUID | None = None,
        now: datetime | None = None,
    ) -> list[tuple[UUID, str]]:
        """Recover running jobs with expired heartbeats by re-queueing or terminally failing them.

        Returns list of `(job_id, new_status)` tuples.
        """
        if max_age_seconds <= 0:
            raise ValueError("max_age_seconds must be > 0.")

        ts = await self._resolve_now(db, now)
        cutoff = ts - timedelta(seconds=max_age_seconds)
        last_alive = func.coalesce(
            BackgroundJob.heartbeat_at,
            BackgroundJob.locked_at,
            BackgroundJob.updated_at,
        )
        stmt = select(BackgroundJob).where(
            BackgroundJob.status == "running",
            last_alive < cutoff,
        )
        if organization_id is not None:
            stmt = stmt.where(BackgroundJob.organization_id == organization_id)

        candidates = list((await db.execute(stmt)).scalars().all())
        recovered: list[tuple[UUID, str]] = []
        for candidate in candidates:
            new_status = await self.fail_or_retry(
                db,
                job_id=candidate.id,
                worker_id=candidate.worker_id,
                error_message="Job abandoned after worker heartbeat timeout.",
                base_backoff_seconds=base_backoff_seconds,
                max_backoff_seconds=max_backoff_seconds,
                now=ts,
            )
            if new_status is not None:
                recovered.append((candidate.id, new_status))
        return recovered

    async def get_queue_summary(
        self,
        db: AsyncSession,
        *,
        organization_id: UUID,
        stale_max_age_seconds: int = 180,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Compute tenant-scoped aggregate queue health metrics without loading job payloads."""
        if stale_max_age_seconds <= 0:
            raise ValueError("stale_max_age_seconds must be > 0.")

        ts = await self._resolve_now(db, now)
        cutoff = ts - timedelta(seconds=stale_max_age_seconds)

        status_rows = (
            await db.execute(
                select(BackgroundJob.status, func.count())
                .where(BackgroundJob.organization_id == organization_id)
                .group_by(BackgroundJob.status)
            )
        ).all()
        counts_by_status = {s: 0 for s in sorted(VALID_JOB_STATUSES)}
        for status_val, cnt in status_rows:
            counts_by_status[str(status_val)] = int(cnt)

        type_rows = (
            await db.execute(
                select(BackgroundJob.job_type, func.count())
                .where(BackgroundJob.organization_id == organization_id)
                .group_by(BackgroundJob.job_type)
            )
        ).all()
        counts_by_type = {t: 0 for t in sorted(VALID_JOB_TYPES)}
        for type_val, cnt in type_rows:
            counts_by_type[str(type_val)] = int(cnt)

        oldest_pending = (
            await db.execute(
                select(func.min(BackgroundJob.created_at)).where(
                    BackgroundJob.organization_id == organization_id,
                    BackgroundJob.status == "pending",
                )
            )
        ).scalar_one_or_none()
        oldest_pending_age_seconds: float | None = None
        if oldest_pending is not None:
            if oldest_pending.tzinfo is None:
                oldest_pending = oldest_pending.replace(tzinfo=timezone.utc)
            oldest_pending_age_seconds = round(
                max(0.0, (ts - oldest_pending).total_seconds()), 2
            )

        retry_eligible_count = int(
            (
                await db.execute(
                    select(func.count())
                    .select_from(BackgroundJob)
                    .where(
                        BackgroundJob.organization_id == organization_id,
                        BackgroundJob.status == "pending",
                        BackgroundJob.attempt_count > 0,
                        BackgroundJob.attempt_count < BackgroundJob.max_attempts,
                        BackgroundJob.run_after <= ts,
                    )
                )
            ).scalar_one()
        )

        oldest_running = (
            await db.execute(
                select(func.min(func.coalesce(BackgroundJob.locked_at, BackgroundJob.updated_at))).where(
                    BackgroundJob.organization_id == organization_id,
                    BackgroundJob.status == "running",
                )
            )
        ).scalar_one_or_none()
        oldest_running_age_seconds: float | None = None
        if oldest_running is not None:
            if oldest_running.tzinfo is None:
                oldest_running = oldest_running.replace(tzinfo=timezone.utc)
            oldest_running_age_seconds = round(
                max(0.0, (ts - oldest_running).total_seconds()), 2
            )

        most_recent_activity_at = (
            await db.execute(
                select(func.max(BackgroundJob.updated_at)).where(
                    BackgroundJob.organization_id == organization_id,
                )
            )
        ).scalar_one_or_none()
        if most_recent_activity_at is not None and most_recent_activity_at.tzinfo is None:
            most_recent_activity_at = most_recent_activity_at.replace(tzinfo=timezone.utc)

        last_alive = func.coalesce(
            BackgroundJob.heartbeat_at,
            BackgroundJob.locked_at,
            BackgroundJob.updated_at,
        )
        stale_running_count = int(
            (
                await db.execute(
                    select(func.count())
                    .select_from(BackgroundJob)
                    .where(
                        BackgroundJob.organization_id == organization_id,
                        BackgroundJob.status == "running",
                        last_alive < cutoff,
                    )
                )
            ).scalar_one()
        )

        total = sum(counts_by_status.values())
        return {
            "organization_id": organization_id,
            "total": total,
            "counts_by_status": counts_by_status,
            "counts_by_type": counts_by_type,
            "retry_eligible_count": retry_eligible_count,
            "oldest_pending_age_seconds": oldest_pending_age_seconds,
            "oldest_running_age_seconds": oldest_running_age_seconds,
            "most_recent_activity_at": most_recent_activity_at,
            "stale_running_count": stale_running_count,
            "stale_threshold_seconds": int(stale_max_age_seconds),
        }

    async def get_global_queue_diagnostics(
        self,
        db: AsyncSession,
        *,
        stale_job_max_age_seconds: int = 180,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Compute platform-wide aggregate queue diagnostics in a single SQL query.

        `counts_by_type` counts only active jobs (`pending` and `running`), never
        terminal historical records. Never selects or exposes tenant IDs, job IDs,
        resource IDs, payloads, error messages, request IDs, or worker IDs.
        """
        if (
            isinstance(stale_job_max_age_seconds, bool)
            or not isinstance(stale_job_max_age_seconds, int)
            or stale_job_max_age_seconds <= 0
        ):
            raise ValueError("stale_job_max_age_seconds must be a positive integer.")

        ts = await self._resolve_now(db, now)
        stale_cutoff = ts - timedelta(seconds=stale_job_max_age_seconds)
        failed_cutoff = ts - timedelta(hours=24)

        last_alive = func.coalesce(
            BackgroundJob.heartbeat_at,
            BackgroundJob.locked_at,
            BackgroundJob.updated_at,
        )
        running_started = func.coalesce(
            BackgroundJob.locked_at,
            BackgroundJob.updated_at,
        )
        failed_at = func.coalesce(
            BackgroundJob.completed_at,
            BackgroundJob.updated_at,
        )
        is_active = BackgroundJob.status.in_(("pending", "running"))

        stmt = select(
            func.coalesce(
                func.sum(case((BackgroundJob.status == "pending", 1), else_=0)), 0
            ),
            func.coalesce(
                func.sum(case((BackgroundJob.status == "running", 1), else_=0)), 0
            ),
            func.coalesce(
                func.sum(
                    case(
                        (
                            and_(
                                BackgroundJob.status == "pending",
                                BackgroundJob.attempt_count > 0,
                                BackgroundJob.attempt_count < BackgroundJob.max_attempts,
                                BackgroundJob.run_after <= ts,
                            ),
                            1,
                        ),
                        else_=0,
                    )
                ),
                0,
            ),
            func.coalesce(
                func.sum(
                    case(
                        (
                            and_(
                                BackgroundJob.status == "running",
                                last_alive < stale_cutoff,
                            ),
                            1,
                        ),
                        else_=0,
                    )
                ),
                0,
            ),
            func.coalesce(
                func.sum(
                    case(
                        (
                            and_(
                                BackgroundJob.status == "failed",
                                failed_at >= failed_cutoff,
                            ),
                            1,
                        ),
                        else_=0,
                    )
                ),
                0,
            ),
            func.min(
                case(
                    (BackgroundJob.status == "pending", BackgroundJob.created_at),
                    else_=None,
                )
            ),
            func.min(
                case(
                    (BackgroundJob.status == "running", running_started),
                    else_=None,
                )
            ),
            func.coalesce(
                func.sum(
                    case(
                        (and_(is_active, BackgroundJob.job_type == "agent_execution"), 1),
                        else_=0,
                    )
                ),
                0,
            ),
            func.coalesce(
                func.sum(
                    case(
                        (and_(is_active, BackgroundJob.job_type == "document_ingest"), 1),
                        else_=0,
                    )
                ),
                0,
            ),
            func.coalesce(
                func.sum(
                    case(
                        (and_(is_active, BackgroundJob.job_type == "document_reindex"), 1),
                        else_=0,
                    )
                ),
                0,
            ),
            func.coalesce(
                func.sum(
                    case(
                        (and_(is_active, BackgroundJob.job_type == "workflow_execution"), 1),
                        else_=0,
                    )
                ),
                0,
            ),
        )
        (
            total_pending,
            total_running,
            retry_eligible_count,
            stale_running_count,
            total_failed_last_24h,
            oldest_pending,
            oldest_running,
            active_agent,
            active_ingest,
            active_reindex,
            active_workflow,
        ) = (await db.execute(stmt)).one()

        def _age_seconds(raw_dt: Any) -> float | None:
            if raw_dt is None:
                return None
            dt = raw_dt if isinstance(raw_dt, datetime) else datetime.fromisoformat(str(raw_dt))
            dt_utc = dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
            return round(max(0.0, (ts - dt_utc).total_seconds()), 3)

        return {
            "total_pending": int(total_pending),
            "total_running": int(total_running),
            "retry_eligible_count": int(retry_eligible_count),
            "stale_running_count": int(stale_running_count),
            "total_failed_last_24h": int(total_failed_last_24h),
            "oldest_pending_age_seconds": _age_seconds(oldest_pending),
            "oldest_running_age_seconds": _age_seconds(oldest_running),
            "stale_job_max_age_seconds": stale_job_max_age_seconds,
            "counts_by_type": {
                "agent_execution": int(active_agent),
                "document_ingest": int(active_ingest),
                "document_reindex": int(active_reindex),
                "workflow_execution": int(active_workflow),
            },
        }


job_repository = JobRepository()
