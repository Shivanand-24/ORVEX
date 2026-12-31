from collections.abc import Awaitable, Callable
from uuid import UUID
from fastapi import Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import get_current_user
from app.core.errors import BadRequestError, ForbiddenError
from app.db.session import get_db_session
from app.models.membership import OrganizationMembership
from app.models.user import User
from app.repositories.membership_repository import membership_repository

ALLOWED_ORG_ROLES: frozenset[str] = frozenset({"admin", "member", "analyst"})

_ORG_ACCESS_DENIED_MSG = "Access to this organization is denied."
_INSUFFICIENT_ROLE_MSG = "Insufficient organization permissions."
_PLATFORM_ACCESS_DENIED_MSG = "Platform administrator privileges required."


def _parse_organization_id(raw_value: str | None) -> UUID:
    """Parse and validate a required organization_id UUID string."""
    if raw_value is None or not raw_value.strip():
        raise BadRequestError("organization_id is required.")
    try:
        return UUID(raw_value.strip())
    except (ValueError, TypeError):
        raise BadRequestError("Invalid organization_id format.")


async def resolve_request_organization_id(request: Request) -> UUID:
    """Extract and validate organization_id from FastAPI path or query parameters.

    Rejects missing, blank, malformed, or conflicting path/query values so
    authorization can never be bypassed or confused.
    """
    path_raw = request.path_params.get("organization_id")
    query_raw = request.query_params.get("organization_id")

    path_str = str(path_raw) if path_raw is not None else None
    query_str = str(query_raw) if query_raw is not None else None

    if path_str is not None and query_str is not None:
        path_uuid = _parse_organization_id(path_str)
        query_uuid = _parse_organization_id(query_str)
        if path_uuid != query_uuid:
            raise BadRequestError("Conflicting organization_id values.")
        return path_uuid

    if path_str is not None:
        return _parse_organization_id(path_str)

    return _parse_organization_id(query_str)


async def verify_org_membership(
    db: AsyncSession,
    *,
    organization_id: UUID,
    current_user: User,
    allowed_roles: frozenset[str] | None = None,
) -> OrganizationMembership:
    """Verify an authenticated user's membership (and optional role) in an organization.

    Always queries using both organization_id and current_user.id.
    Returns HTTP 403 for non-members or insufficient roles without revealing
    whether the organization exists.
    """
    membership = await membership_repository.find_by_organization_and_user(
        db, organization_id, current_user.id
    )
    if membership is None:
        raise ForbiddenError(_ORG_ACCESS_DENIED_MSG)

    if allowed_roles is not None and membership.role not in allowed_roles:
        raise ForbiddenError(_INSUFFICIENT_ROLE_MSG)

    return membership


async def get_current_membership(
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db_session),
) -> OrganizationMembership:
    """Authenticate the caller and load their membership for the requested organization.

    Authentication (401) is always evaluated before organization_id validation (400)
    and membership verification (403). Never trusts client-supplied user_id.
    """
    organization_id = await resolve_request_organization_id(request)
    return await verify_org_membership(
        db,
        organization_id=organization_id,
        current_user=current_user,
    )


async def require_org_member(
    membership: OrganizationMembership = Depends(get_current_membership),
) -> OrganizationMembership:
    """Require that the authenticated user belongs to the target organization (any role)."""
    return membership


def require_org_roles(
    *roles: str,
) -> Callable[..., Awaitable[OrganizationMembership]]:
    """Create a FastAPI dependency enforcing membership with one of the allowed roles."""
    if not roles:
        raise ValueError("At least one organization role must be specified.")

    normalized_roles = frozenset(role.strip().lower() for role in roles)
    invalid_roles = normalized_roles - ALLOWED_ORG_ROLES
    if invalid_roles:
        raise ValueError(
            f"Invalid organization role(s): {sorted(invalid_roles)}. "
            f"Allowed roles are: {sorted(ALLOWED_ORG_ROLES)}."
        )

    async def _require_roles(
        membership: OrganizationMembership = Depends(get_current_membership),
    ) -> OrganizationMembership:
        if membership.role not in normalized_roles:
            raise ForbiddenError(_INSUFFICIENT_ROLE_MSG)
        return membership

    return _require_roles


async def require_platform_admin(
    current_user: User = Depends(get_current_user),
) -> User:
    """Require an authenticated, active user with platform-admin privileges.

    Always evaluates against the live database user record loaded by
    `get_current_user` — never trusts JWT role claims or client headers.
    """
    if not current_user.is_active or not bool(current_user.is_platform_admin):
        raise ForbiddenError(_PLATFORM_ACCESS_DENIED_MSG)
    return current_user
