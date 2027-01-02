from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field

WorkerLifecycleStatus = Literal["starting", "running", "stopping", "stopped"]
WorkerLiveness = Literal["live", "stale", "stopped"]
JobTypeKey = Literal[
    "agent_execution",
    "document_ingest",
    "document_reindex",
    "workflow_execution",
]


class WorkerStatusResponse(BaseModel):
    """Sanitized platform-admin view of a single worker instance.

    Deliberately excludes internal `worker_id`, hostnames, PIDs, tenant IDs,
    payloads, and credentials.
    """

    public_id: UUID
    status: WorkerLifecycleStatus
    liveness: WorkerLiveness
    started_at: datetime
    last_heartbeat_at: datetime
    heartbeat_age_seconds: float = Field(ge=0.0)
    last_poll_at: datetime | None = None
    stopped_at: datetime | None = None
    jobs_completed: int = Field(ge=0)
    jobs_failed: int = Field(ge=0)
    jobs_retried: int = Field(ge=0)


class WorkerFleetSummaryResponse(BaseModel):
    """Aggregate platform-admin overview of the ORVEX background worker fleet."""

    total_workers: int = Field(ge=0)
    live_workers: int = Field(ge=0)
    stale_workers: int = Field(ge=0)
    stopped_workers: int = Field(ge=0)
    counts_by_status: dict[WorkerLifecycleStatus, int]
    total_jobs_completed: int = Field(ge=0)
    total_jobs_failed: int = Field(ge=0)
    total_jobs_retried: int = Field(ge=0)
    oldest_active_heartbeat_age_seconds: float | None = Field(default=None, ge=0.0)
    stale_after_seconds: int = Field(gt=0)


class GlobalQueueDiagnosticsResponse(BaseModel):
    """Aggregate platform-admin view of global background job queue health.

    `counts_by_type` includes only active jobs (`pending` and `running`).
    Deliberately excludes tenant IDs, job IDs, resource IDs, payloads,
    error messages, request IDs, worker IDs, and idempotency keys.
    """

    total_pending: int = Field(ge=0)
    total_running: int = Field(ge=0)
    retry_eligible_count: int = Field(ge=0)
    stale_running_count: int = Field(ge=0)
    total_failed_last_24h: int = Field(ge=0)
    oldest_pending_age_seconds: float | None = Field(default=None, ge=0.0)
    oldest_running_age_seconds: float | None = Field(default=None, ge=0.0)
    stale_job_max_age_seconds: int = Field(gt=0)
    counts_by_type: dict[JobTypeKey, int]
