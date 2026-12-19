from typing import List
from uuid import UUID
from fastapi import APIRouter, Depends, Query, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import get_current_user
from app.core.authorization import require_org_member, require_org_roles
from app.db.session import get_db_session
from app.models.membership import OrganizationMembership
from app.models.organization import Organization
from app.models.user import User
from app.schemas.organization import (
    OrganizationCreate,
    OrganizationResponse,
    OrganizationUpdate,
)
from app.services.organization_service import organization_service

router = APIRouter()


@router.post(
    "",
    response_model=OrganizationResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create Organization",
    description="Create a new enterprise organization tenant and assign the creator as admin.",
)
async def create_organization(
    payload: OrganizationCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db_session),
) -> OrganizationResponse:
    return await organization_service.create_organization(
        db, payload, creator_user_id=current_user.id
    )


@router.get(
    "",
    response_model=List[OrganizationResponse],
    status_code=status.HTTP_200_OK,
    summary="List Organizations",
    description="Retrieve organizations that the authenticated user belongs to.",
)
async def list_organizations(
    skip: int = Query(0, ge=0, description="Pagination skip offset"),
    limit: int = Query(100, ge=1, le=1000, description="Pagination page size"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db_session),
) -> List[OrganizationResponse]:
    stmt = (
        select(Organization)
        .join(
            OrganizationMembership,
            OrganizationMembership.organization_id == Organization.id,
        )
        .where(OrganizationMembership.user_id == current_user.id)
        .order_by(Organization.name)
        .offset(skip)
        .limit(limit)
    )
    result = await db.execute(stmt)
    return list(result.scalars().all())


@router.get(
    "/{organization_id}",
    response_model=OrganizationResponse,
    status_code=status.HTTP_200_OK,
    summary="Get Organization",
    description="Retrieve a single organization by its UUID (requires membership).",
)
async def get_organization(
    organization_id: UUID,
    membership: OrganizationMembership = Depends(require_org_member),
    db: AsyncSession = Depends(get_db_session),
) -> OrganizationResponse:
    return await organization_service.get_organization(db, membership.organization_id)


@router.patch(
    "/{organization_id}",
    response_model=OrganizationResponse,
    status_code=status.HTTP_200_OK,
    summary="Update Organization",
    description="Update an organization's name or slug (requires admin role).",
)
async def update_organization(
    organization_id: UUID,
    payload: OrganizationUpdate,
    membership: OrganizationMembership = Depends(require_org_roles("admin")),
    db: AsyncSession = Depends(get_db_session),
) -> OrganizationResponse:
    return await organization_service.update_organization(
        db, membership.organization_id, payload
    )
