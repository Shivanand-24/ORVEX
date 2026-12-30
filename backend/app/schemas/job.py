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
