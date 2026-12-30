from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict


class JobResponse(BaseModel):
    """Public tenant-scoped background job representation.

    Deliberately excludes internal execution fields (`payload`, `worker_id`,
    `locked_at`, `heartbeat_at`, `idempotency_key`).
    """

    id: UUID
    organization_id: UUID
    job_type: str
    resource_id: UUID
    status: str
    priority: int
    attempt_count: int
    max_attempts: int
    run_after: datetime
    error_message: str | None = None
    completed_at: datetime | None = None
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class JobAcceptedResponse(BaseModel):
    """Standard HTTP 202 response envelope for asynchronous job enqueueing."""

    job: JobResponse
    duplicate: bool = False


class JobQueueSummaryResponse(BaseModel):
    """Read-only, tenant-scoped overview of background job queue health.

    Never exposes internal worker IDs, payloads, tokens, or request IDs.
    """

    organization_id: UUID
    total: int
    counts_by_status: dict[str, int]
    counts_by_type: dict[str, int]
    retry_eligible_count: int
    oldest_pending_age_seconds: float | None = None
    oldest_running_age_seconds: float | None = None
    most_recent_activity_at: datetime | None = None
    stale_running_count: int
    stale_threshold_seconds: int
