from typing import List
from uuid import UUID

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.authorization import require_org_member, require_org_roles
from app.db.session import get_db_session
from app.models.membership import OrganizationMembership
from app.schemas.job import JobQueueSummaryResponse, JobResponse
from app.services.job_service import job_service

router = APIRouter()


@router.get(
    "",
    response_model=List[JobResponse],
    status_code=status.HTTP_200_OK,
    summary="List Background Jobs",
    description="List durable background jobs belonging to an organization.",
)
async def list_jobs(
    organization_id: UUID = Query(..., description="Tenant organization ID (required)"),
    status_filter: str | None = Query(
        None, alias="status", description="Filter by job status"
    ),
    job_type: str | None = Query(None, description="Filter by job type"),
    skip: int = Query(0, ge=0, description="Pagination skip offset"),
    limit: int = Query(100, ge=1, le=1000, description="Pagination limit"),
    membership: OrganizationMembership = Depends(require_org_member),
    db: AsyncSession = Depends(get_db_session),
) -> List[JobResponse]:
    return await job_service.list_jobs(
        db,
        organization_id=membership.organization_id,
        status=status_filter,
        job_type=job_type,
        skip=skip,
        limit=limit,
    )


@router.get(
    "/summary",
    response_model=JobQueueSummaryResponse,
    status_code=status.HTTP_200_OK,
    summary="Get Background Job Queue Summary",
    description="Read-only aggregate overview of background job activity for an organization (admin/analyst).",
)
async def get_job_queue_summary(
    organization_id: UUID = Query(..., description="Tenant organization ID (required)"),
    membership: OrganizationMembership = Depends(require_org_roles("admin", "analyst")),
    db: AsyncSession = Depends(get_db_session),
) -> JobQueueSummaryResponse:
    return await job_service.get_queue_summary(
        db,
        organization_id=membership.organization_id,
    )


@router.get(
    "/{job_id}",
    response_model=JobResponse,
    status_code=status.HTTP_200_OK,
    summary="Get Background Job",
    description="Retrieve a single tenant-scoped background job by ID.",
)
async def get_job(
    job_id: UUID,
    organization_id: UUID = Query(..., description="Tenant organization ID (required)"),
    membership: OrganizationMembership = Depends(require_org_member),
    db: AsyncSession = Depends(get_db_session),
) -> JobResponse:
    return await job_service.get_job(
        db,
        job_id=job_id,
        organization_id=membership.organization_id,
    )


@router.post(
    "/{job_id}/cancel",
    response_model=JobResponse,
    status_code=status.HTTP_200_OK,
    summary="Cancel Background Job",
    description="Atomically cancel a pending or running background job (admin/member).",
)
async def cancel_job(
    job_id: UUID,
    organization_id: UUID = Query(..., description="Tenant organization ID (required)"),
    membership: OrganizationMembership = Depends(require_org_roles("admin", "member")),
    db: AsyncSession = Depends(get_db_session),
) -> JobResponse:
    return await job_service.cancel_job(
        db,
        job_id=job_id,
        organization_id=membership.organization_id,
        actor_user_id=membership.user_id,
    )
