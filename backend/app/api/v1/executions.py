from typing import List
from uuid import UUID
from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import get_current_user
from app.core.authorization import (
    require_org_member,
    require_org_roles,
    verify_org_membership,
)
from app.db.session import get_db_session
from app.models.membership import OrganizationMembership
from app.models.user import User
from app.schemas.agent_execution import (
    AgentExecutionCreate,
    AgentExecutionResponse,
    ApprovalRequest,
    CancellationRequest,
)
from app.services.agent_execution_service import agent_execution_service

router = APIRouter()

_EXECUTION_WRITE_ROLES = frozenset({"admin", "member"})


# ==========================================
# Agent Execution Lifecycle Endpoints
# ==========================================

@router.post(
    "/agents/{agent_id}/executions",
    response_model=AgentExecutionResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Trigger Agent Execution",
    description="Trigger an execution run for an active agent within an organization (admin/member).",
)
async def create_agent_execution(
    agent_id: UUID,
    payload: AgentExecutionCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db_session),
) -> AgentExecutionResponse:
    await verify_org_membership(
        db,
        organization_id=payload.organization_id,
        current_user=current_user,
        allowed_roles=_EXECUTION_WRITE_ROLES,
    )
    # Always derive triggering actor from authenticated caller, never client payload.
    verified_payload = payload.model_copy(update={"triggered_by_user_id": current_user.id})
    return await agent_execution_service.create_execution(
        db=db, agent_id=agent_id, schema=verified_payload
    )


@router.get(
    "/agents/{agent_id}/executions",
    response_model=List[AgentExecutionResponse],
    status_code=status.HTTP_200_OK,
    summary="List Agent Executions",
    description="List execution runs for a specific agent, optionally filtered by status.",
)
async def list_agent_executions(
    agent_id: UUID,
    organization_id: UUID = Query(..., description="Tenant organization ID (required)"),
    status: str | None = Query(None, description="Filter executions by status"),
    skip: int = Query(0, ge=0, description="Pagination skip offset"),
    limit: int = Query(100, ge=1, le=1000, description="Pagination limit"),
    membership: OrganizationMembership = Depends(require_org_member),
    db: AsyncSession = Depends(get_db_session),
) -> List[AgentExecutionResponse]:
    return await agent_execution_service.list_executions_by_agent(
        db=db,
        agent_id=agent_id,
        organization_id=membership.organization_id,
        status=status,
        skip=skip,
        limit=limit,
    )


@router.get(
    "/executions/{execution_id}",
    response_model=AgentExecutionResponse,
    status_code=status.HTTP_200_OK,
    summary="Get Execution Status",
    description="Retrieve execution state, output, and metrics by execution UUID.",
)
async def get_execution(
    execution_id: UUID,
    organization_id: UUID = Query(..., description="Tenant organization ID (required)"),
    membership: OrganizationMembership = Depends(require_org_member),
    db: AsyncSession = Depends(get_db_session),
) -> AgentExecutionResponse:
    return await agent_execution_service.get_execution(
        db=db,
        execution_id=execution_id,
        organization_id=membership.organization_id,
    )


@router.post(
    "/executions/{execution_id}/approve",
    response_model=AgentExecutionResponse,
    status_code=status.HTTP_200_OK,
    summary="Approve Execution",
    description="Grant human approval to an execution waiting in 'waiting_for_approval' state (admin/member).",
)
async def approve_execution(
    execution_id: UUID,
    payload: ApprovalRequest,
    organization_id: UUID = Query(..., description="Tenant organization ID (required)"),
    membership: OrganizationMembership = Depends(require_org_roles("admin", "member")),
    db: AsyncSession = Depends(get_db_session),
) -> AgentExecutionResponse:
    # Always derive approver from authenticated membership, never client payload.
    verified_payload = payload.model_copy(update={"user_id": membership.user_id})
    return await agent_execution_service.approve_execution(
        db=db,
        execution_id=execution_id,
        payload=verified_payload,
        organization_id=membership.organization_id,
    )


@router.post(
    "/executions/{execution_id}/cancel",
    response_model=AgentExecutionResponse,
    status_code=status.HTTP_200_OK,
    summary="Cancel Execution",
    description="Cancel a running or pending execution, or reject one waiting for approval (admin/member).",
)
async def cancel_execution(
    execution_id: UUID,
    payload: CancellationRequest,
    organization_id: UUID = Query(..., description="Tenant organization ID (required)"),
    membership: OrganizationMembership = Depends(require_org_roles("admin", "member")),
    db: AsyncSession = Depends(get_db_session),
) -> AgentExecutionResponse:
    # Always derive canceller from authenticated membership, never client payload.
    verified_payload = payload.model_copy(update={"user_id": membership.user_id})
    return await agent_execution_service.cancel_execution(
        db=db,
        execution_id=execution_id,
        payload=verified_payload,
        organization_id=membership.organization_id,
    )
