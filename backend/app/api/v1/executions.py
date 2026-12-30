from typing import List, Union
from uuid import UUID
from fastapi import APIRouter, Depends, Header, Query, status
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import get_current_user
from app.core.authorization import (
    require_org_member,
    require_org_roles,
    verify_org_membership,
)
from app.db.session import get_db_session
from app.embeddings import EmbeddingGateway, get_embedding_gateway
from app.llm import LLMGateway, get_llm_gateway
from app.models.membership import OrganizationMembership
from app.models.user import User
from app.schemas.agent_execution import (
    AgentExecutionCreate,
    AgentExecutionResponse,
    AgentExecutionStepResponse,
    ApprovalRequest,
    CancellationRequest,
)
from app.schemas.job import JobAcceptedResponse, JobResponse
from app.services.agent_execution_service import agent_execution_service
from app.services.job_service import normalize_idempotency_key

router = APIRouter()

_EXECUTION_WRITE_ROLES = frozenset({"admin", "member"})


# ==========================================
# Agent Execution Lifecycle Endpoints
# ==========================================

@router.post(
    "/agents/{agent_id}/executions",
    response_model=Union[AgentExecutionResponse, JobAcceptedResponse],
    status_code=status.HTTP_201_CREATED,
    summary="Trigger Agent Execution",
    description="Trigger an execution run for an active agent within an organization (admin/member). Set async_mode=true to enqueue a background job (HTTP 202) unless waiting for approval.",
)
async def create_agent_execution(
    agent_id: UUID,
    payload: AgentExecutionCreate,
    async_mode: bool = Query(False, description="Enqueue execution asynchronously (HTTP 202)"),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db_session),
    gateway: LLMGateway = Depends(get_llm_gateway),
    embedding_gateway: EmbeddingGateway = Depends(get_embedding_gateway),
) -> Union[AgentExecutionResponse, JSONResponse]:
    cleaned_key = normalize_idempotency_key(idempotency_key)
    await verify_org_membership(
        db,
        organization_id=payload.organization_id,
        current_user=current_user,
        allowed_roles=_EXECUTION_WRITE_ROLES,
    )
    # Always derive triggering actor from authenticated caller, never client payload.
    verified_payload = payload.model_copy(update={"triggered_by_user_id": current_user.id})
    if async_mode:
        exec_res, job, created = await agent_execution_service.create_execution_and_enqueue(
            db=db,
            agent_id=agent_id,
            schema=verified_payload,
            idempotency_key=cleaned_key,
        )
        if job is None:
            # Waiting for approval: do NOT return a job envelope
            return exec_res
        envelope = JobAcceptedResponse(
            job=JobResponse.model_validate(job),
            duplicate=not created,
        )
        return JSONResponse(
            status_code=status.HTTP_202_ACCEPTED,
            content=envelope.model_dump(mode="json"),
        )

    return await agent_execution_service.create_execution(
        db=db,
        agent_id=agent_id,
        schema=verified_payload,
        run_immediately=True,
        llm_gateway=gateway,
        embedding_gateway=embedding_gateway,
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


@router.get(
    "/executions/{execution_id}/steps",
    response_model=List[AgentExecutionStepResponse],
    status_code=status.HTTP_200_OK,
    summary="List Execution Steps",
    description="Retrieve bounded, sanitized execution step summaries (admin or execution owner only).",
)
async def list_execution_steps(
    execution_id: UUID,
    organization_id: UUID = Query(..., description="Tenant organization ID (required)"),
    membership: OrganizationMembership = Depends(require_org_member),
    db: AsyncSession = Depends(get_db_session),
) -> List[AgentExecutionStepResponse]:
    return await agent_execution_service.list_execution_steps(
        db=db,
        execution_id=execution_id,
        organization_id=membership.organization_id,
        membership=membership,
    )


@router.post(
    "/executions/{execution_id}/approve",
    response_model=Union[AgentExecutionResponse, JobAcceptedResponse],
    status_code=status.HTTP_200_OK,
    summary="Approve Execution",
    description="Grant human approval to an execution waiting in 'waiting_for_approval' state and execute it (admin/member). Set async_mode=true to enqueue a background job (HTTP 202).",
)
async def approve_execution(
    execution_id: UUID,
    payload: ApprovalRequest,
    organization_id: UUID = Query(..., description="Tenant organization ID (required)"),
    async_mode: bool = Query(False, description="Enqueue execution asynchronously (HTTP 202)"),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key"),
    membership: OrganizationMembership = Depends(require_org_roles("admin", "member")),
    db: AsyncSession = Depends(get_db_session),
    gateway: LLMGateway = Depends(get_llm_gateway),
    embedding_gateway: EmbeddingGateway = Depends(get_embedding_gateway),
) -> Union[AgentExecutionResponse, JSONResponse]:
    cleaned_key = normalize_idempotency_key(idempotency_key)
    # Always derive approver from authenticated membership, never client payload.
    verified_payload = payload.model_copy(update={"user_id": membership.user_id})
    if async_mode:
        _exec_res, job, created = await agent_execution_service.approve_execution_and_enqueue(
            db=db,
            execution_id=execution_id,
            payload=verified_payload,
            organization_id=membership.organization_id,
            idempotency_key=cleaned_key,
        )
        envelope = JobAcceptedResponse(
            job=JobResponse.model_validate(job),
            duplicate=not created,
        )
        return JSONResponse(
            status_code=status.HTTP_202_ACCEPTED,
            content=envelope.model_dump(mode="json"),
        )

    return await agent_execution_service.approve_execution(
        db=db,
        execution_id=execution_id,
        payload=verified_payload,
        organization_id=membership.organization_id,
        run_immediately=True,
        llm_gateway=gateway,
        embedding_gateway=embedding_gateway,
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
