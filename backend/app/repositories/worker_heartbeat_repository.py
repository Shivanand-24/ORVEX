from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.worker_heartbeat import WorkerHeartbeat

VALID_WORKER_STATUSES = frozenset({"starting", "running", "stopping", "stopped"})
DEFAULT_STALE_AFTER_SECONDS = 90

# Atomic SQL source-status guards for strict lifecycle transitions (update_status).
_STRICT_SOURCE_STATUSES: dict[str, frozenset[str]] = {
    "starting": frozenset(),
    "running": frozenset({"starting"}),
    "stopping": frozenset({"starting", "running"}),
    "stopped": frozenset({"starting", "running", "stopping"}),
}

# Atomic SQL source-status guards for heartbeats (allows same-status refresh, never backward/from stopped).
_HEARTBEAT_SOURCE_STATUSES: dict[str, frozenset[str]] = {
    "starting": frozenset({"starting"}),
    "running": frozenset({"starting", "running"}),
    "stopping": frozenset({"starting", "running", "stopping"}),
    "stopped": frozenset({"starting", "running", "stopping"}),
}


class DuplicateWorkerError(ValueError):
    """Raised when attempting to register a worker_id that already exists."""


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _validate_worker_id(worker_id: str) -> str:
    cleaned = (worker_id or "").strip()
    if not cleaned or len(cleaned) > 100:
        raise ValueError("worker_id must be non-empty and at most 100 characters.")
    return cleaned


def _validate_status(status: str) -> str:
    cleaned = (status or "").strip().lower()
    if cleaned not in VALID_WORKER_STATUSES:
        raise ValueError(
            f"status must be one of: {', '.join(sorted(VALID_WORKER_STATUSES))}."
        )
    return cleaned


def _validate_nonneg_int(value: int, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{field_name} must be a non-negative integer.")
    return value


def _validate_stale_after(stale_after_seconds: int) -> int:
    if (
        isinstance(stale_after_seconds, bool)
        or not isinstance(stale_after_seconds, int)
        or stale_after_seconds <= 0
    ):
        raise ValueError("stale_after_seconds must be a positive integer.")
    return stale_after_seconds


def classify_worker_liveness(
    status: str,
    last_heartbeat_at: datetime,
    *,
    now: datetime | None = None,
    stale_after_seconds: int = DEFAULT_STALE_AFTER_SECONDS,
) -> str:
    """Classify worker liveness as 'live', 'stale', or 'stopped' at read time."""
    validated_status = _validate_status(status)
    window = _validate_stale_after(stale_after_seconds)
    if validated_status == "stopped":
        return "stopped"
    ts = _as_utc(now or datetime.now(timezone.utc))
    cutoff = ts - timedelta(seconds=window)
    if _as_utc(last_heartbeat_at) >= cutoff:
        return "live"
    return "stale"


def _to_public_view(
    row: WorkerHeartbeat,
    *,
    now: datetime,
    stale_after_seconds: int,
) -> dict[str, Any]:
    """Build a sanitized worker status view that never exposes internal worker_id."""
    ts = _as_utc(now)
    hb_utc = _as_utc(row.last_heartbeat_at)
    liveness = classify_worker_liveness(
        row.status,
        hb_utc,
        now=ts,
        stale_after_seconds=stale_after_seconds,
    )
    heartbeat_age_seconds = round(max(0.0, (ts - hb_utc).total_seconds()), 3)
    return {
        "public_id": row.public_id,
        "status": row.status,
        "liveness": liveness,
        "started_at": _as_utc(row.started_at),
        "last_heartbeat_at": hb_utc,
        "heartbeat_age_seconds": heartbeat_age_seconds,
        "last_poll_at": _as_utc(row.last_poll_at) if row.last_poll_at else None,
        "stopped_at": _as_utc(row.stopped_at) if row.stopped_at else None,
        "jobs_completed": int(row.jobs_completed),
        "jobs_failed": int(row.jobs_failed),
        "jobs_retried": int(row.jobs_retried),
    }


class WorkerHeartbeatRepository:
    """Repository for durable, tenant-independent worker heartbeat records."""

    async def _get_db_now(self, db: AsyncSession) -> datetime:
        """Fetch current UTC timestamp from the database clock."""
        db_now = (await db.execute(select(func.now()))).scalar_one()
        if isinstance(db_now, datetime):
            return _as_utc(db_now)
        # SQLite func.now() may return an ISO string ('YYYY-MM-DD HH:MM:SS')
        return _as_utc(datetime.fromisoformat(str(db_now)))

    async def register(
        self,
        db: AsyncSession,
        *,
        worker_id: str,
        public_id: UUID | None = None,
        status: str = "starting",
        started_at: datetime | None = None,
        now: datetime | None = None,
    ) -> WorkerHeartbeat:
        """Create a new worker heartbeat record for this worker instance.

        Duplicate worker_id registration is explicitly rejected with DuplicateWorkerError
        without overwriting the existing record's public_id, start time, counters, or state.
        """
        cleaned_id = _validate_worker_id(worker_id)
        validated_status = _validate_status(status)
        if now is not None:
            ts_val: Any = _as_utc(now)
            started_val: Any = _as_utc(started_at) if started_at is not None else ts_val
            stopped_val: Any = ts_val if validated_status == "stopped" else None
        else:
            ts_val = func.now()
            started_val = _as_utc(started_at) if started_at is not None else func.now()
            stopped_val = func.now() if validated_status == "stopped" else None

        record = WorkerHeartbeat(
            worker_id=cleaned_id,
            public_id=public_id or uuid4(),
            status=validated_status,
            started_at=started_val,
            last_heartbeat_at=ts_val,
            stopped_at=stopped_val,
            jobs_completed=0,
            jobs_failed=0,
            jobs_retried=0,
            created_at=ts_val,
            updated_at=ts_val,
        )
        try:
            async with db.begin_nested():
                db.add(record)
                await db.flush()
        except IntegrityError as exc:
            existing = await self.get_by_worker_id(db, cleaned_id)
            if existing is not None:
                raise DuplicateWorkerError(
                    "Worker is already registered; duplicate registration refused."
                ) from exc
            raise

        if now is None or started_at is None:
            await db.refresh(record)
        return record

    async def get_by_worker_id(
        self,
        db: AsyncSession,
        worker_id: str,
    ) -> WorkerHeartbeat | None:
        cleaned_id = _validate_worker_id(worker_id)
        stmt = select(WorkerHeartbeat).where(WorkerHeartbeat.worker_id == cleaned_id)
        result = await db.execute(stmt)
        return result.scalar_one_or_none()

    async def get_by_public_id(
        self,
        db: AsyncSession,
        public_id: UUID,
    ) -> WorkerHeartbeat | None:
        stmt = select(WorkerHeartbeat).where(WorkerHeartbeat.public_id == public_id)
        result = await db.execute(stmt)
        return result.scalar_one_or_none()

    async def _apply_update(
        self,
        db: AsyncSession,
        *,
        worker_id: str,
        status: str | None = None,
        source_statuses: dict[str, frozenset[str]],
        last_poll_at: datetime | None = None,
        jobs_completed: int | None = None,
        jobs_failed: int | None = None,
        jobs_retried: int | None = None,
        now: datetime | None = None,
    ) -> bool:
        cleaned_id = _validate_worker_id(worker_id)
        ts_expr: Any = _as_utc(now) if now is not None else func.now()
        values: dict[str, Any] = {
            "last_heartbeat_at": ts_expr,
            "updated_at": ts_expr,
        }
        conditions = [WorkerHeartbeat.worker_id == cleaned_id]

        if status is not None:
            validated_status = _validate_status(status)
            allowed_from = source_statuses[validated_status]
            if not allowed_from:
                return False
            values["status"] = validated_status
            if validated_status == "stopped":
                values["stopped_at"] = ts_expr
            conditions.append(WorkerHeartbeat.status.in_(tuple(allowed_from)))
        else:
            conditions.append(WorkerHeartbeat.status != "stopped")

        if last_poll_at is not None:
            values["last_poll_at"] = _as_utc(last_poll_at)
        if jobs_completed is not None:
            values["jobs_completed"] = _validate_nonneg_int(
                jobs_completed, "jobs_completed"
            )
        if jobs_failed is not None:
            values["jobs_failed"] = _validate_nonneg_int(jobs_failed, "jobs_failed")
        if jobs_retried is not None:
            values["jobs_retried"] = _validate_nonneg_int(jobs_retried, "jobs_retried")

        stmt = update(WorkerHeartbeat).where(*conditions).values(**values)
        result = await db.execute(stmt)
        await db.flush()
        return result.rowcount == 1

    async def update_heartbeat(
        self,
        db: AsyncSession,
        *,
        worker_id: str,
        status: str | None = None,
        last_poll_at: datetime | None = None,
        jobs_completed: int | None = None,
        jobs_failed: int | None = None,
        jobs_retried: int | None = None,
        now: datetime | None = None,
    ) -> bool:
        """Atomically update a non-stopped worker's heartbeat timestamp and counters."""
        return await self._apply_update(
            db,
            worker_id=worker_id,
            status=status,
            source_statuses=_HEARTBEAT_SOURCE_STATUSES,
            last_poll_at=last_poll_at,
            jobs_completed=jobs_completed,
            jobs_failed=jobs_failed,
            jobs_retried=jobs_retried,
            now=now,
        )

    async def update_status(
        self,
        db: AsyncSession,
        *,
        worker_id: str,
        status: str,
        last_poll_at: datetime | None = None,
        jobs_completed: int | None = None,
        jobs_failed: int | None = None,
        jobs_retried: int | None = None,
        now: datetime | None = None,
    ) -> bool:
        """Atomically enforce strict forward lifecycle transitions.

        Allowed transitions:
        - starting -> running, stopping, stopped
        - running -> stopping, stopped
        - stopping -> stopped
        - stopped -> (none)
        """
        validated_status = _validate_status(status)
        return await self._apply_update(
            db,
            worker_id=worker_id,
            status=validated_status,
            source_statuses=_STRICT_SOURCE_STATUSES,
            last_poll_at=last_poll_at,
            jobs_completed=jobs_completed,
            jobs_failed=jobs_failed,
            jobs_retried=jobs_retried,
            now=now,
        )

    async def get_status_view(
        self,
        db: AsyncSession,
        *,
        worker_id: str,
        now: datetime | None = None,
        stale_after_seconds: int = DEFAULT_STALE_AFTER_SECONDS,
    ) -> dict[str, Any] | None:
        """Return a sanitized status view for a single worker (excludes worker_id)."""
        window = _validate_stale_after(stale_after_seconds)
        row = await self.get_by_worker_id(db, worker_id)
        if row is None:
            return None
        ts = _as_utc(now) if now is not None else await self._get_db_now(db)
        return _to_public_view(row, now=ts, stale_after_seconds=window)

    async def get_status_view_by_public_id(
        self,
        db: AsyncSession,
        *,
        public_id: UUID,
        now: datetime | None = None,
        stale_after_seconds: int = DEFAULT_STALE_AFTER_SECONDS,
    ) -> dict[str, Any] | None:
        """Return a sanitized status view looked up by opaque public_id."""
        window = _validate_stale_after(stale_after_seconds)
        row = await self.get_by_public_id(db, public_id)
        if row is None:
            return None
        ts = _as_utc(now) if now is not None else await self._get_db_now(db)
        return _to_public_view(row, now=ts, stale_after_seconds=window)

    async def list_workers(
        self,
        db: AsyncSession,
        *,
        now: datetime | None = None,
        stale_after_seconds: int = DEFAULT_STALE_AFTER_SECONDS,
        include_stopped: bool = True,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """List sanitized worker status views ordered by most recent heartbeat."""
        window = _validate_stale_after(stale_after_seconds)
        if limit < 1 or limit > 500:
            raise ValueError("limit must be between 1 and 500.")
        ts = _as_utc(now) if now is not None else await self._get_db_now(db)
        stmt = select(WorkerHeartbeat)
        if not include_stopped:
            stmt = stmt.where(WorkerHeartbeat.status != "stopped")
        stmt = stmt.order_by(WorkerHeartbeat.last_heartbeat_at.desc()).limit(limit)
        rows = (await db.execute(stmt)).scalars().all()
        return [_to_public_view(row, now=ts, stale_after_seconds=window) for row in rows]

    async def get_fleet_summary(
        self,
        db: AsyncSession,
        *,
        now: datetime | None = None,
        stale_after_seconds: int = DEFAULT_STALE_AFTER_SECONDS,
    ) -> dict[str, Any]:
        """Compute aggregate live/stale/stopped counts and counters across workers."""
        window = _validate_stale_after(stale_after_seconds)
        ts = _as_utc(now) if now is not None else await self._get_db_now(db)
        cutoff = ts - timedelta(seconds=window)

        stmt = select(
            func.count(WorkerHeartbeat.worker_id),
            func.coalesce(func.sum(WorkerHeartbeat.jobs_completed), 0),
            func.coalesce(func.sum(WorkerHeartbeat.jobs_failed), 0),
            func.coalesce(func.sum(WorkerHeartbeat.jobs_retried), 0),
        )
        total_workers, total_completed, total_failed, total_retried = (
            await db.execute(stmt)
        ).one()

        counts_by_status: dict[str, int] = {
            "starting": 0,
            "running": 0,
            "stopping": 0,
            "stopped": 0,
        }
        status_rows = (
            await db.execute(
                select(WorkerHeartbeat.status, func.count(WorkerHeartbeat.worker_id)).group_by(
                    WorkerHeartbeat.status
                )
            )
        ).all()
        for status_val, count_val in status_rows:
            if status_val in counts_by_status:
                counts_by_status[status_val] = int(count_val)

        active_stmt = select(WorkerHeartbeat.status, WorkerHeartbeat.last_heartbeat_at).where(
            WorkerHeartbeat.status != "stopped"
        )
        active_rows = (await db.execute(active_stmt)).all()

        live_workers = 0
        stale_workers = 0
        oldest_active_hb: datetime | None = None
        for _status, hb in active_rows:
            hb_utc = _as_utc(hb)
            if hb_utc >= cutoff:
                live_workers += 1
            else:
                stale_workers += 1
            if oldest_active_hb is None or hb_utc < oldest_active_hb:
                oldest_active_hb = hb_utc

        stopped_workers = int(total_workers) - live_workers - stale_workers
        oldest_age = (
            round(max(0.0, (ts - oldest_active_hb).total_seconds()), 3)
            if oldest_active_hb is not None
            else None
        )

        return {
            "total_workers": int(total_workers),
            "live_workers": live_workers,
            "stale_workers": stale_workers,
            "stopped_workers": stopped_workers,
            "counts_by_status": counts_by_status,
            "total_jobs_completed": int(total_completed),
            "total_jobs_failed": int(total_failed),
            "total_jobs_retried": int(total_retried),
            "oldest_active_heartbeat_age_seconds": oldest_age,
            "stale_after_seconds": window,
        }


worker_heartbeat_repository = WorkerHeartbeatRepository()
