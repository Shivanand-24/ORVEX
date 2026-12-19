from typing import List
from uuid import UUID
from fastapi import APIRouter, Depends, Query, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import get_current_user
from app.core.errors import ForbiddenError
from app.db.session import get_db_session
from app.models.membership import OrganizationMembership
from app.models.user import User
from app.schemas.user import UserCreate, UserResponse
from app.services.user_service import user_service

router = APIRouter()


async def _get_admin_org_ids(db: AsyncSession, user_id: UUID) -> list[UUID]:
    stmt = select(OrganizationMembership.organization_id).where(
        OrganizationMembership.user_id == user_id,
        OrganizationMembership.role == "admin",
    )
    result = await db.execute(stmt)
    return list(result.scalars().all())


@router.post(
    "",
    response_model=UserResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create User",
    description="Create a global user identity (restricted to organization admins; use /auth/register for self-registration).",
)
async def create_user(
    payload: UserCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db_session),
) -> UserResponse:
    admin_org_ids = await _get_admin_org_ids(db, current_user.id)
    if not admin_org_ids:
        raise ForbiddenError("Insufficient permissions to create user accounts.")
    return await user_service.create_user(db, payload)


@router.get(
    "",
    response_model=List[UserResponse],
    status_code=status.HTTP_200_OK,
    summary="List Users",
    description="Retrieve the authenticated user and, for organization admins, users within organizations they administer.",
)
async def list_users(
    skip: int = Query(0, ge=0, description="Pagination skip offset"),
    limit: int = Query(100, ge=1, le=1000, description="Pagination page size"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db_session),
) -> List[UserResponse]:
    admin_org_ids = await _get_admin_org_ids(db, current_user.id)
    if not admin_org_ids:
        return [current_user] if skip == 0 else []

    admin_visible_user_ids = select(OrganizationMembership.user_id).where(
        OrganizationMembership.organization_id.in_(admin_org_ids)
    )
    stmt = (
        select(User)
        .where(
            (User.id == current_user.id) | (User.id.in_(admin_visible_user_ids))
        )
        .order_by(User.full_name)
        .offset(skip)
        .limit(limit)
    )
    result = await db.execute(stmt)
    return list(result.scalars().all())


@router.get(
    "/{user_id}",
    response_model=UserResponse,
    status_code=status.HTTP_200_OK,
    summary="Get User",
    description="Retrieve your own user profile, or a member of an organization you administer.",
)
async def get_user(
    user_id: UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db_session),
) -> UserResponse:
    if user_id == current_user.id:
        return current_user

    admin_org_ids = await _get_admin_org_ids(db, current_user.id)
    if not admin_org_ids:
        raise ForbiddenError("Access to this user profile is denied.")

    stmt = select(OrganizationMembership.id).where(
        OrganizationMembership.organization_id.in_(admin_org_ids),
        OrganizationMembership.user_id == user_id,
    )
    result = await db.execute(stmt)
    if result.scalar_one_or_none() is None:
        raise ForbiddenError("Access to this user profile is denied.")

    return await user_service.get_user(db, user_id)
