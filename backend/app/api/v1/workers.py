from typing import List
from uuid import UUID

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.authorization import require_platform_admin
from app.core.errors import NotFoundError
from app.db.session import get_db_session
from app.models.user import User
from app.repositories.worker_heartbeat_repository import (
    DEFAULT_STALE_AFTER_SECONDS,
    worker_heartbeat_repository,
)
from app.schemas.worker import WorkerFleetSummaryResponse, WorkerStatusResponse

router = APIRouter()


@router.get(
    "/summary",
    response_model=WorkerFleetSummaryResponse,
    status_code=status.HTTP_200_OK,
    summary="Worker Fleet Summary",
    description="Aggregate live, stale, stopped, and lifecycle counts for background workers (platform admin only).",
)
async def get_worker_fleet_summary(
    stale_after_seconds: int = Query(
        DEFAULT_STALE_AFTER_SECONDS,
        ge=10,
        le=3600,
        description="Age threshold (seconds) after which an active worker is classified stale.",
    ),
    _platform_admin: User = Depends(require_platform_admin),
    db: AsyncSession = Depends(get_db_session),
) -> WorkerFleetSummaryResponse:
    summary = await worker_heartbeat_repository.get_fleet_summary(
        db,
        stale_after_seconds=stale_after_seconds,
    )
    return WorkerFleetSummaryResponse(**summary)


@router.get(
    "",
    response_model=List[WorkerStatusResponse],
    status_code=status.HTTP_200_OK,
    summary="List Workers",
    description="List sanitized worker heartbeat views ordered by most recent heartbeat (platform admin only).",
)
async def list_workers(
    include_stopped: bool = Query(True, description="Include stopped worker records."),
    limit: int = Query(50, ge=1, le=200, description="Maximum number of workers to return."),
    stale_after_seconds: int = Query(
        DEFAULT_STALE_AFTER_SECONDS,
        ge=10,
        le=3600,
        description="Age threshold (seconds) after which an active worker is classified stale.",
    ),
    _platform_admin: User = Depends(require_platform_admin),
    db: AsyncSession = Depends(get_db_session),
) -> List[WorkerStatusResponse]:
    rows = await worker_heartbeat_repository.list_workers(
        db,
        stale_after_seconds=stale_after_seconds,
        include_stopped=include_stopped,
        limit=limit,
    )
    return [WorkerStatusResponse(**row) for row in rows]


@router.get(
    "/{public_id}",
    response_model=WorkerStatusResponse,
    status_code=status.HTTP_200_OK,
    summary="Get Worker Status",
    description="Retrieve a sanitized worker heartbeat view by opaque public ID (platform admin only).",
)
async def get_worker_status(
    public_id: UUID,
    stale_after_seconds: int = Query(
        DEFAULT_STALE_AFTER_SECONDS,
        ge=10,
        le=3600,
        description="Age threshold (seconds) after which an active worker is classified stale.",
    ),
    _platform_admin: User = Depends(require_platform_admin),
    db: AsyncSession = Depends(get_db_session),
) -> WorkerStatusResponse:
    row = await worker_heartbeat_repository.get_status_view_by_public_id(
        db,
        public_id=public_id,
        stale_after_seconds=stale_after_seconds,
    )
    if row is None:
        raise NotFoundError("Worker not found.")
    return WorkerStatusResponse(**row)
