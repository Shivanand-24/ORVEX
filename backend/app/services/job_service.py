from datetime import datetime, timezone
from uuid import UUID

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.errors import BadRequestError, ConflictError, NotFoundError
from app.models.audit import AuditLog
from app.models.workflow import WorkflowExecution
from app.repositories.agent_execution_repository import agent_execution_repository
from app.repositories.job_repository import (
    VALID_JOB_STATUSES,
    VALID_JOB_TYPES,
    job_repository,
)
from app.repositories.workflow_repository import workflow_repository
from app.schemas.job import JobQueueSummaryResponse, JobResponse


def normalize_idempotency_key(raw: str | None) -> str | None:
    """Trim and validate an optional Idempotency-Key header."""
    if raw is None:
        return None
    cleaned = raw.strip()
    if not cleaned:
        raise BadRequestError("Idempotency-Key header cannot be empty.")
    if len(cleaned) > 128:
        raise BadRequestError("Idempotency-Key header cannot exceed 128 characters.")
    return cleaned


class JobService:
    """Tenant-scoped business logic for inspecting and cancelling durable background jobs."""

    async def get_job(
        self,
        db: AsyncSession,
        *,
        job_id: UUID,
        organization_id: UUID,
    ) -> JobResponse:
        job = await job_repository.get_by_id(
            db, job_id, organization_id=organization_id
        )
        if job is None:
            raise NotFoundError(f"Job with ID '{job_id}' not found.")
        return JobResponse.model_validate(job)

    async def list_jobs(
        self,
        db: AsyncSession,
        *,
        organization_id: UUID,
        status: str | None = None,
        job_type: str | None = None,
        skip: int = 0,
        limit: int = 100,
    ) -> list[JobResponse]:
        normalized_status: str | None = None
        if status is not None:
            cleaned = status.strip().lower()
            if not cleaned or cleaned not in VALID_JOB_STATUSES:
                allowed = ", ".join(sorted(VALID_JOB_STATUSES))
                raise BadRequestError(
                    f"Invalid status filter '{status}'. Allowed values: {allowed}."
                )
            normalized_status = cleaned

        normalized_type: str | None = None
        if job_type is not None:
            cleaned_type = job_type.strip().lower()
            if not cleaned_type or cleaned_type not in VALID_JOB_TYPES:
                allowed = ", ".join(sorted(VALID_JOB_TYPES))
                raise BadRequestError(
                    f"Invalid job_type filter '{job_type}'. Allowed values: {allowed}."
                )
            normalized_type = cleaned_type

        jobs = await job_repository.list_by_organization(
            db,
            organization_id=organization_id,
            status=normalized_status,
            job_type=normalized_type,
            skip=skip,
            limit=limit,
        )
        return [JobResponse.model_validate(j) for j in jobs]

    async def get_queue_summary(
        self,
        db: AsyncSession,
        *,
        organization_id: UUID,
    ) -> JobQueueSummaryResponse:
        summary = await job_repository.get_queue_summary(
            db,
            organization_id=organization_id,
            stale_max_age_seconds=int(settings.WORKER_STALE_JOB_MAX_AGE_SECONDS),
        )
        return JobQueueSummaryResponse(**summary)

    async def _propagate_domain_cancellation(
        self,
        db: AsyncSession,
        *,
        job_id: UUID,
        job_type: str,
        resource_id: UUID,
        organization_id: UUID,
        actor_user_id: UUID | None,
        now: datetime,
    ) -> None:
        """Atomically propagate job cancellation to linked agent/workflow execution."""
        if job_type == "agent_execution":
            execution = await agent_execution_repository.get_by_id(db, resource_id)
            if execution is None or execution.organization_id != organization_id:
                return
            previous_status = execution.status
            won = await agent_execution_repository.atomic_transition(
                db=db,
                execution_id=execution.id,
                organization_id=organization_id,
                expected_statuses=("pending", "running", "waiting_for_approval"),
                target_status="cancelled",
                error_message="Cancelled via background job API",
                completed_at=now,
            )
            if won:
                db.add(
                    AuditLog(
                        organization_id=organization_id,
                        actor_id=actor_user_id,
                        action="agent.execution.cancelled",
                        resource_type="agent_execution",
                        resource_id=execution.id,
                        details={
                            "agent_id": str(execution.agent_id),
                            "previous_status": previous_status,
                            "status": "cancelled",
                            "job_id": str(job_id),
                            "reason": "Cancelled via background job API",
                        },
                    )
                )
                await db.flush()
            return

        if job_type == "workflow_execution":
            execution = await workflow_repository.get_execution_by_id(
                db, resource_id, for_update=True
            )
            if execution is None:
                return
            workflow = await workflow_repository.get_by_id(
                db, execution.workflow_id, with_relations=False
            )
            if workflow is None or workflow.organization_id != organization_id:
                return
            if execution.status in ("completed", "failed", "cancelled"):
                return

            updated_log = [dict(e) for e in (execution.execution_log or [])]
            updated_log.append(
                {
                    "action": "cancelled",
                    "cancelled_by_user_id": str(actor_user_id) if actor_user_id else None,
                    "job_id": str(job_id),
                    "reason": "Cancelled via background job API",
                    "timestamp": now.isoformat(),
                }
            )
            stmt = (
                update(WorkflowExecution)
                .where(
                    WorkflowExecution.id == execution.id,
                    WorkflowExecution.status.in_(
                        ["pending", "running", "waiting_approval"]
                    ),
                )
                .values(
                    status="cancelled",
                    completed_at=now,
                    execution_log=updated_log,
                )
            )
            result = await db.execute(stmt)
            await db.flush()
            if (result.rowcount or 0) == 1:
                db.add(
                    AuditLog(
                        organization_id=organization_id,
                        actor_id=actor_user_id or execution.triggered_by_user_id,
                        action="workflow.execution.cancelled",
                        resource_type="workflow_execution",
                        resource_id=execution.id,
                        details={
                            "workflow_id": str(workflow.id),
                            "job_id": str(job_id),
                            "reason": "Cancelled via background job API",
                        },
                    )
                )
                await db.flush()

    async def cancel_job(
        self,
        db: AsyncSession,
        *,
        job_id: UUID,
        organization_id: UUID,
        actor_user_id: UUID | None = None,
    ) -> JobResponse:
        now = datetime.now(timezone.utc)
        cancelled = await job_repository.cancel(
            db, job_id=job_id, organization_id=organization_id, now=now
        )
        if not cancelled:
            existing = await job_repository.get_by_id(
                db, job_id, organization_id=organization_id
            )
            if existing is None:
                raise NotFoundError(f"Job with ID '{job_id}' not found.")
            raise ConflictError(
                f"Job '{job_id}' cannot be cancelled in status '{existing.status}'."
            )

        job = await job_repository.get_by_id(
            db, job_id, organization_id=organization_id
        )
        if job is not None:
            await self._propagate_domain_cancellation(
                db,
                job_id=job.id,
                job_type=job.job_type,
                resource_id=job.resource_id,
                organization_id=organization_id,
                actor_user_id=actor_user_id,
                now=now,
            )

        await db.commit()
        refetched = await job_repository.get_by_id(
            db, job_id, organization_id=organization_id
        )
        if refetched is None:
            raise NotFoundError(f"Job with ID '{job_id}' not found.")
        return JobResponse.model_validate(refetched)


job_service = JobService()
