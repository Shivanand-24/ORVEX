from datetime import datetime, timezone
from typing import List
from uuid import UUID
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import BadRequestError, ForbiddenError, NotFoundError
from app.embeddings import EmbeddingGateway, get_embedding_gateway
from app.execution.approval import approval_manager
from app.execution.knowledge_provider import RAGKnowledgeProvider
from app.execution.lifecycle import ExecutionStatus, validate_transition
from app.execution.limits import ExecutionLimits
from app.execution.resolver import agent_resolver
from app.execution.runner import AgentRunner
from app.llm import LLMGateway, get_llm_gateway
from app.models.agent_execution import AgentExecution, AgentExecutionStep
from app.models.audit import AuditLog
from app.models.job import BackgroundJob
from app.models.membership import OrganizationMembership
from app.repositories.agent_execution_repository import agent_execution_repository
from app.repositories.agent_execution_step_repository import agent_execution_step_repository
from app.repositories.agent_repository import agent_repository
from app.repositories.job_repository import job_repository
from app.repositories.membership_repository import membership_repository
from app.repositories.organization_repository import organization_repository
from app.repositories.user_repository import user_repository
from app.schemas.agent_execution import (
    AgentExecutionCreate,
    AgentExecutionResponse,
    AgentExecutionStepResponse,
    ApprovalRequest,
    CancellationRequest,
)


class AgentExecutionService:
    """Orchestrates Agent Execution lifecycle, validation, approval, and audit logging."""

    @staticmethod
    def _to_response(execution: AgentExecution) -> AgentExecutionResponse:
        return AgentExecutionResponse(
            id=execution.id,
            organization_id=execution.organization_id,
            agent_id=execution.agent_id,
            triggered_by_user_id=execution.triggered_by_user_id,
            source=execution.source,
            source_reference_id=execution.source_reference_id,
            input_prompt=execution.input_prompt,
            status=execution.status,
            require_approval=execution.require_approval,
            approved_by_user_id=execution.approved_by_user_id,
            output_result=execution.output_result,
            error_message=execution.error_message,
            tokens_used=execution.tokens_used,
            latency_ms=execution.latency_ms,
            started_at=execution.started_at,
            completed_at=execution.completed_at,
            created_at=execution.created_at,
            updated_at=execution.updated_at,
        )

    async def _emit_audit_event(
        self,
        db: AsyncSession,
        organization_id: UUID,
        actor_id: UUID | None,
        action: str,
        execution_id: UUID,
        details: dict,
    ) -> None:
        """Helper to record sanitized metadata-only audit logs."""
        audit_log = AuditLog(
            organization_id=organization_id,
            actor_id=actor_id,
            action=action,
            resource_type="agent_execution",
            resource_id=execution_id,
            details=details,
        )
        db.add(audit_log)
        await db.flush()

    async def _run_and_audit(
        self,
        db: AsyncSession,
        *,
        execution_id: UUID,
        organization_id: UUID,
        agent_id: UUID,
        actor_id: UUID | None,
        llm_gateway: LLMGateway | None = None,
        embedding_gateway: EmbeddingGateway | None = None,
    ) -> AgentExecution:
        """Invoke AgentRunner and emit sanitized terminal audit event if completed or failed."""
        active_llm = llm_gateway or get_llm_gateway()
        active_emb = embedding_gateway or get_embedding_gateway()
        limits = ExecutionLimits.from_settings()
        knowledge_provider = RAGKnowledgeProvider(
            session=db,
            gateway=active_emb,
            max_results=limits.max_knowledge_results,
        )
        runner = AgentRunner(
            llm_gateway=active_llm,
            knowledge_provider=knowledge_provider,
            limits=limits,
        )
        result = await runner.run(
            db,
            execution_id=execution_id,
            organization_id=organization_id,
        )
        final_status = result.status
        final_tokens = int(result.tokens_used or 0)
        final_latency = int(result.latency_ms or 0)
        final_output_len = len(result.output_result or "")
        final_error = result.error_message

        if final_status == ExecutionStatus.COMPLETED.value:
            await self._emit_audit_event(
                db=db,
                organization_id=organization_id,
                actor_id=actor_id,
                action="agent.execution.completed",
                execution_id=execution_id,
                details={
                    "agent_id": str(agent_id),
                    "status": final_status,
                    "tokens_used": final_tokens,
                    "latency_ms": final_latency,
                    "output_length": final_output_len,
                },
            )
            await db.commit()
        elif final_status == ExecutionStatus.FAILED.value:
            await self._emit_audit_event(
                db=db,
                organization_id=organization_id,
                actor_id=actor_id,
                action="agent.execution.failed",
                execution_id=execution_id,
                details={
                    "agent_id": str(agent_id),
                    "status": final_status,
                    "tokens_used": final_tokens,
                    "latency_ms": final_latency,
                    "error_message": (final_error or "Execution failed.")[:500],
                },
            )
            await db.commit()

        await db.refresh(result)
        return result

    async def run_existing_execution(
        self,
        db: AsyncSession,
        *,
        execution_id: UUID,
        organization_id: UUID,
        agent_id: UUID,
        actor_id: UUID | None,
        llm_gateway: LLMGateway | None = None,
        embedding_gateway: EmbeddingGateway | None = None,
    ) -> AgentExecution:
        """Public entry point for workers to execute an already-persisted running AgentExecution."""
        return await self._run_and_audit(
            db,
            execution_id=execution_id,
            organization_id=organization_id,
            agent_id=agent_id,
            actor_id=actor_id,
            llm_gateway=llm_gateway,
            embedding_gateway=embedding_gateway,
        )

    async def create_execution(
        self,
        db: AsyncSession,
        agent_id: UUID,
        schema: AgentExecutionCreate,
        *,
        run_immediately: bool = False,
        llm_gateway: LLMGateway | None = None,
        embedding_gateway: EmbeddingGateway | None = None,
    ) -> AgentExecutionResponse:
        # Validate organization exists
        org = await organization_repository.get_by_id(db, schema.organization_id)
        if not org:
            raise NotFoundError(f"Organization with ID '{schema.organization_id}' not found.")

        # Resolve and validate active agent with tenant isolation
        agent = await agent_resolver.resolve_for_execution(
            db, agent_id=agent_id, organization_id=schema.organization_id
        )

        # Validate triggered_by_user_id if provided
        triggered_by = schema.triggered_by_user_id
        if triggered_by is not None:
            user = await user_repository.get_by_id(db, triggered_by)
            if not user:
                raise NotFoundError(f"User with ID '{triggered_by}' not found.")

            # Validate membership in organization
            membership = await membership_repository.find_by_organization_and_user(
                db, organization_id=schema.organization_id, user_id=triggered_by
            )
            if not membership:
                raise BadRequestError(
                    f"User '{triggered_by}' is not a member of organization '{schema.organization_id}'."
                )

        # Evaluate approval requirement from existing agent model
        require_approval = approval_manager.should_require_approval(agent)
        initial_status = (
            ExecutionStatus.WAITING_FOR_APPROVAL.value
            if require_approval
            else ExecutionStatus.RUNNING.value
        )

        # Create persistent database record
        execution = await agent_execution_repository.create(
            db=db,
            organization_id=schema.organization_id,
            agent_id=agent.id,
            triggered_by_user_id=triggered_by,
            source=schema.source,
            source_reference_id=schema.source_reference_id,
            input_prompt=schema.input_prompt,
            status=initial_status,
            require_approval=require_approval,
        )

        # Emit audit: agent.execution.created
        await self._emit_audit_event(
            db=db,
            organization_id=execution.organization_id,
            actor_id=triggered_by,
            action="agent.execution.created",
            execution_id=execution.id,
            details={
                "agent_id": str(agent.id),
                "agent_name": agent.name,
                "domain": agent.domain,
                "source": schema.source,
                "prompt_length": len(schema.input_prompt),
                "require_approval": require_approval,
                "initial_status": initial_status,
            },
        )

        # Emit audit: approval_requested or started
        if require_approval:
            await self._emit_audit_event(
                db=db,
                organization_id=execution.organization_id,
                actor_id=triggered_by,
                action="agent.execution.approval_requested",
                execution_id=execution.id,
                details={
                    "agent_id": str(agent.id),
                    "status": "waiting_for_approval",
                },
            )
        else:
            await self._emit_audit_event(
                db=db,
                organization_id=execution.organization_id,
                actor_id=triggered_by,
                action="agent.execution.started",
                execution_id=execution.id,
                details={
                    "agent_id": str(agent.id),
                    "status": "running",
                },
            )

        await db.commit()
        await db.refresh(execution)

        execution_id = execution.id
        org_id = execution.organization_id
        resolved_agent_id = execution.agent_id

        if run_immediately and not require_approval:
            execution = await self._run_and_audit(
                db,
                execution_id=execution_id,
                organization_id=org_id,
                agent_id=resolved_agent_id,
                actor_id=triggered_by,
                llm_gateway=llm_gateway,
                embedding_gateway=embedding_gateway,
            )

        return self._to_response(execution)

    async def create_execution_and_enqueue(
        self,
        db: AsyncSession,
        agent_id: UUID,
        schema: AgentExecutionCreate,
        *,
        idempotency_key: str | None = None,
    ) -> tuple[AgentExecutionResponse, BackgroundJob | None, bool]:
        """Create an AgentExecution and enqueue its background job atomically.

        If `require_approval` is True, NO job is enqueued and `(response, None, True)` is returned.
        Checks `idempotency_key` before creating a new execution row.
        """
        if idempotency_key is not None:
            existing_job = await job_repository.find_by_idempotency_key(
                db,
                organization_id=schema.organization_id,
                job_type="agent_execution",
                idempotency_key=idempotency_key,
            )
            if existing_job is not None:
                existing_exec = await agent_execution_repository.get_by_id(
                    db, existing_job.resource_id
                )
                if existing_exec is not None and existing_exec.organization_id == schema.organization_id:
                    return self._to_response(existing_exec), existing_job, False

        org = await organization_repository.get_by_id(db, schema.organization_id)
        if not org:
            raise NotFoundError(f"Organization with ID '{schema.organization_id}' not found.")

        agent = await agent_resolver.resolve_for_execution(
            db, agent_id=agent_id, organization_id=schema.organization_id
        )

        triggered_by = schema.triggered_by_user_id
        if triggered_by is not None:
            user = await user_repository.get_by_id(db, triggered_by)
            if not user:
                raise NotFoundError(f"User with ID '{triggered_by}' not found.")
            membership = await membership_repository.find_by_organization_and_user(
                db, organization_id=schema.organization_id, user_id=triggered_by
            )
            if not membership:
                raise BadRequestError(
                    f"User '{triggered_by}' is not a member of organization '{schema.organization_id}'."
                )

        require_approval = approval_manager.should_require_approval(agent)
        initial_status = (
            ExecutionStatus.WAITING_FOR_APPROVAL.value
            if require_approval
            else ExecutionStatus.RUNNING.value
        )

        try:
            execution = await agent_execution_repository.create(
                db=db,
                organization_id=schema.organization_id,
                agent_id=agent.id,
                triggered_by_user_id=triggered_by,
                source=schema.source,
                source_reference_id=schema.source_reference_id,
                input_prompt=schema.input_prompt,
                status=initial_status,
                require_approval=require_approval,
            )
            await self._emit_audit_event(
                db=db,
                organization_id=execution.organization_id,
                actor_id=triggered_by,
                action="agent.execution.created",
                execution_id=execution.id,
                details={
                    "agent_id": str(agent.id),
                    "agent_name": agent.name,
                    "domain": agent.domain,
                    "source": schema.source,
                    "prompt_length": len(schema.input_prompt),
                    "require_approval": require_approval,
                    "initial_status": initial_status,
                },
            )
            if require_approval:
                await self._emit_audit_event(
                    db=db,
                    organization_id=execution.organization_id,
                    actor_id=triggered_by,
                    action="agent.execution.approval_requested",
                    execution_id=execution.id,
                    details={"agent_id": str(agent.id), "status": "waiting_for_approval"},
                )
                await db.commit()
                await db.refresh(execution)
                return self._to_response(execution), None, True

            await self._emit_audit_event(
                db=db,
                organization_id=execution.organization_id,
                actor_id=triggered_by,
                action="agent.execution.started",
                execution_id=execution.id,
                details={"agent_id": str(agent.id), "status": "running"},
            )
            effective_key = idempotency_key or f"agent-exec:{execution.id}"
            org_id = execution.organization_id
            job, created = await job_repository.enqueue(
                db,
                organization_id=org_id,
                job_type="agent_execution",
                resource_id=execution.id,
                idempotency_key=effective_key,
                payload={"agent_id": str(agent.id)},
            )
            if not created:
                winning_exec_id = job.resource_id
                await db.rollback()
                winning_job = await job_repository.find_by_idempotency_key(
                    db,
                    organization_id=org_id,
                    job_type="agent_execution",
                    idempotency_key=effective_key,
                )
                target_exec_id = winning_job.resource_id if winning_job is not None else winning_exec_id
                winning_exec = await agent_execution_repository.get_by_id(db, target_exec_id)
                if (
                    winning_job is None
                    or winning_exec is None
                    or winning_exec.organization_id != org_id
                ):
                    raise NotFoundError(
                        f"Existing agent execution for idempotency key could not be loaded."
                    )
                return self._to_response(winning_exec), winning_job, False

            await db.commit()
            await db.refresh(execution)
            await db.refresh(job)
            return self._to_response(execution), job, created
        except Exception:
            await db.rollback()
            raise

    async def approve_execution_and_enqueue(
        self,
        db: AsyncSession,
        execution_id: UUID,
        payload: ApprovalRequest,
        organization_id: UUID,
        *,
        idempotency_key: str | None = None,
    ) -> tuple[AgentExecutionResponse, BackgroundJob, bool]:
        """Atomically approve a waiting AgentExecution and enqueue its background job."""
        execution = await agent_execution_repository.get_by_id(db, execution_id)
        if not execution or execution.organization_id != organization_id:
            raise NotFoundError(f"Agent execution with ID '{execution_id}' not found.")

        validate_transition(execution.status, ExecutionStatus.RUNNING)
        await approval_manager.validate_approver(
            db, organization_id=execution.organization_id, approver_user_id=payload.user_id
        )

        try:
            won = await agent_execution_repository.atomic_transition(
                db=db,
                execution_id=execution.id,
                organization_id=execution.organization_id,
                expected_statuses=(ExecutionStatus.WAITING_FOR_APPROVAL.value,),
                target_status=ExecutionStatus.RUNNING.value,
                approved_by_user_id=payload.user_id,
            )
            if not won:
                await db.refresh(execution)
                validate_transition(execution.status, ExecutionStatus.RUNNING)
                raise BadRequestError(
                    "Execution approval could not be applied due to concurrent update."
                )

            await self._emit_audit_event(
                db=db,
                organization_id=execution.organization_id,
                actor_id=payload.user_id,
                action="agent.execution.approved",
                execution_id=execution.id,
                details={
                    "agent_id": str(execution.agent_id),
                    "approver_user_id": str(payload.user_id),
                    "status": "running",
                },
            )
            await self._emit_audit_event(
                db=db,
                organization_id=execution.organization_id,
                actor_id=execution.triggered_by_user_id,
                action="agent.execution.started",
                execution_id=execution.id,
                details={"agent_id": str(execution.agent_id), "status": "running"},
            )
            job, created = await job_repository.enqueue(
                db,
                organization_id=execution.organization_id,
                job_type="agent_execution",
                resource_id=execution.id,
                idempotency_key=idempotency_key or f"agent-exec:{execution.id}",
                payload={"agent_id": str(execution.agent_id)},
            )
            await db.commit()
            await db.refresh(execution)
            await db.refresh(job)
            return self._to_response(execution), job, created
        except Exception:
            await db.rollback()
            raise

    async def get_execution(
        self,
        db: AsyncSession,
        execution_id: UUID,
        organization_id: UUID | None = None,
    ) -> AgentExecutionResponse:
        execution = await agent_execution_repository.get_by_id(db, execution_id)
        if not execution:
            raise NotFoundError(f"Agent execution with ID '{execution_id}' not found.")

        # Enforce multi-tenant isolation (404 masking)
        if organization_id is not None and execution.organization_id != organization_id:
            raise NotFoundError(f"Agent execution with ID '{execution_id}' not found.")

        return self._to_response(execution)

    async def list_executions_by_agent(
        self,
        db: AsyncSession,
        agent_id: UUID,
        organization_id: UUID | None = None,
        status: str | None = None,
        skip: int = 0,
        limit: int = 100,
    ) -> List[AgentExecutionResponse]:
        # Validate agent exists and matches tenant
        agent = await agent_repository.get_by_id(db, agent_id, load_relationships=False)
        if not agent:
            raise NotFoundError(f"Agent with ID '{agent_id}' not found.")

        if organization_id is not None and agent.organization_id != organization_id:
            raise NotFoundError(f"Agent with ID '{agent_id}' not found.")

        normalized_status = status.strip().lower() if status else None
        executions = await agent_execution_repository.list_by_agent(
            db=db,
            agent_id=agent_id,
            organization_id=organization_id,
            status=normalized_status,
            skip=skip,
            limit=limit,
        )
        return [self._to_response(e) for e in executions]

    async def list_execution_steps(
        self,
        db: AsyncSession,
        execution_id: UUID,
        organization_id: UUID,
        membership: OrganizationMembership,
    ) -> List[AgentExecutionStepResponse]:
        """List sanitized execution steps for an execution (tenant-scoped, admin or owner only)."""
        execution = await agent_execution_repository.get_by_id(db, execution_id)
        if not execution or execution.organization_id != organization_id:
            raise NotFoundError(f"Agent execution with ID '{execution_id}' not found.")

        if membership.role != "admin" and execution.triggered_by_user_id != membership.user_id:
            raise ForbiddenError("Access to this execution's steps is denied.")

        steps = await agent_execution_step_repository.list_by_execution(
            db, execution_id=execution.id, organization_id=organization_id
        )
        return [AgentExecutionStepResponse.model_validate(s) for s in steps]

    async def approve_execution(
        self,
        db: AsyncSession,
        execution_id: UUID,
        payload: ApprovalRequest,
        organization_id: UUID | None = None,
        *,
        run_immediately: bool = False,
        llm_gateway: LLMGateway | None = None,
        embedding_gateway: EmbeddingGateway | None = None,
    ) -> AgentExecutionResponse:
        execution = await agent_execution_repository.get_by_id(db, execution_id)
        if not execution:
            raise NotFoundError(f"Agent execution with ID '{execution_id}' not found.")

        if organization_id is not None and execution.organization_id != organization_id:
            raise NotFoundError(f"Agent execution with ID '{execution_id}' not found.")

        # Validate that current status allows transition to RUNNING
        validate_transition(execution.status, ExecutionStatus.RUNNING)

        # Validate approver belongs to the tenant organization
        await approval_manager.validate_approver(
            db, organization_id=execution.organization_id, approver_user_id=payload.user_id
        )

        # Concurrency-safe atomic transition: waiting_for_approval -> running
        won = await agent_execution_repository.atomic_transition(
            db=db,
            execution_id=execution.id,
            organization_id=execution.organization_id,
            expected_statuses=(ExecutionStatus.WAITING_FOR_APPROVAL.value,),
            target_status=ExecutionStatus.RUNNING.value,
            approved_by_user_id=payload.user_id,
        )
        if not won:
            await db.refresh(execution)
            validate_transition(execution.status, ExecutionStatus.RUNNING)
            raise BadRequestError("Execution approval could not be applied due to concurrent update.")

        await db.refresh(execution)
        updated = execution

        # Emit audit: agent.execution.approved
        await self._emit_audit_event(
            db=db,
            organization_id=execution.organization_id,
            actor_id=payload.user_id,
            action="agent.execution.approved",
            execution_id=execution.id,
            details={
                "agent_id": str(execution.agent_id),
                "approver_user_id": str(payload.user_id),
                "status": "running",
            },
        )

        # Emit audit: agent.execution.started
        await self._emit_audit_event(
            db=db,
            organization_id=execution.organization_id,
            actor_id=execution.triggered_by_user_id,
            action="agent.execution.started",
            execution_id=execution.id,
            details={
                "agent_id": str(execution.agent_id),
                "status": "running",
            },
        )

        await db.commit()
        await db.refresh(updated)

        resolved_exec_id = updated.id
        resolved_org_id = updated.organization_id
        resolved_agent_id = updated.agent_id
        resolved_actor_id = updated.triggered_by_user_id

        if run_immediately:
            updated = await self._run_and_audit(
                db,
                execution_id=resolved_exec_id,
                organization_id=resolved_org_id,
                agent_id=resolved_agent_id,
                actor_id=resolved_actor_id,
                llm_gateway=llm_gateway,
                embedding_gateway=embedding_gateway,
            )

        return self._to_response(updated)

    async def cancel_execution(
        self,
        db: AsyncSession,
        execution_id: UUID,
        payload: CancellationRequest,
        organization_id: UUID | None = None,
    ) -> AgentExecutionResponse:
        execution = await agent_execution_repository.get_by_id(db, execution_id)
        if not execution:
            raise NotFoundError(f"Agent execution with ID '{execution_id}' not found.")

        if organization_id is not None and execution.organization_id != organization_id:
            raise NotFoundError(f"Agent execution with ID '{execution_id}' not found.")

        previous_status = execution.status
        validate_transition(previous_status, ExecutionStatus.CANCELLED)

        # If user_id provided, validate membership
        if payload.user_id is not None:
            await approval_manager.validate_approver(
                db, organization_id=execution.organization_id, approver_user_id=payload.user_id
            )

        reason = payload.reason.strip() if payload.reason else "Cancelled by user"
        won = await agent_execution_repository.atomic_transition(
            db=db,
            execution_id=execution.id,
            organization_id=execution.organization_id,
            expected_statuses=(previous_status,),
            target_status=ExecutionStatus.CANCELLED.value,
            error_message=reason,
            completed_at=datetime.now(timezone.utc),
        )
        if not won:
            await db.refresh(execution)
            validate_transition(execution.status, ExecutionStatus.CANCELLED)
            raise BadRequestError("Execution cancellation could not be applied due to concurrent update.")

        await db.refresh(execution)
        updated = execution

        # If previous status was waiting_for_approval, this is an approval rejection
        audit_action = (
            "agent.execution.rejected"
            if previous_status == ExecutionStatus.WAITING_FOR_APPROVAL.value
            else "agent.execution.cancelled"
        )

        await self._emit_audit_event(
            db=db,
            organization_id=execution.organization_id,
            actor_id=payload.user_id,
            action=audit_action,
            execution_id=execution.id,
            details={
                "agent_id": str(execution.agent_id),
                "previous_status": previous_status,
                "status": "cancelled",
                "reason": reason,
            },
        )

        await job_repository.cancel_by_resource(
            db,
            organization_id=execution.organization_id,
            job_type="agent_execution",
            resource_id=execution.id,
        )

        await db.commit()
        await db.refresh(updated)
        return self._to_response(updated)

    async def complete_execution(
        self,
        db: AsyncSession,
        execution_id: UUID,
        output_result: str,
        tokens_used: int = 0,
        latency_ms: int = 0,
        organization_id: UUID | None = None,
    ) -> AgentExecutionResponse:
        """Completes an active execution run."""
        execution = await agent_execution_repository.get_by_id(db, execution_id)
        if not execution:
            raise NotFoundError(f"Agent execution with ID '{execution_id}' not found.")

        if organization_id is not None and execution.organization_id != organization_id:
            raise NotFoundError(f"Agent execution with ID '{execution_id}' not found.")

        previous_status = execution.status
        validate_transition(previous_status, ExecutionStatus.COMPLETED)

        won = await agent_execution_repository.atomic_transition(
            db=db,
            execution_id=execution.id,
            organization_id=execution.organization_id,
            expected_statuses=(previous_status,),
            target_status=ExecutionStatus.COMPLETED.value,
            output_result=output_result,
            tokens_used=tokens_used,
            latency_ms=latency_ms,
            completed_at=datetime.now(timezone.utc),
        )
        if not won:
            await db.refresh(execution)
            validate_transition(execution.status, ExecutionStatus.COMPLETED)
            raise BadRequestError("Execution completion could not be applied due to concurrent update.")

        await db.refresh(execution)
        updated = execution

        await self._emit_audit_event(
            db=db,
            organization_id=execution.organization_id,
            actor_id=execution.triggered_by_user_id,
            action="agent.execution.completed",
            execution_id=execution.id,
            details={
                "agent_id": str(execution.agent_id),
                "status": "completed",
                "tokens_used": tokens_used,
                "latency_ms": latency_ms,
                "output_length": len(output_result),
            },
        )

        await db.commit()
        await db.refresh(updated)
        return self._to_response(updated)

    async def fail_execution(
        self,
        db: AsyncSession,
        execution_id: UUID,
        error_message: str,
        tokens_used: int = 0,
        latency_ms: int = 0,
        organization_id: UUID | None = None,
    ) -> AgentExecutionResponse:
        """Fails an active execution run."""
        execution = await agent_execution_repository.get_by_id(db, execution_id)
        if not execution:
            raise NotFoundError(f"Agent execution with ID '{execution_id}' not found.")

        if organization_id is not None and execution.organization_id != organization_id:
            raise NotFoundError(f"Agent execution with ID '{execution_id}' not found.")

        previous_status = execution.status
        validate_transition(previous_status, ExecutionStatus.FAILED)

        won = await agent_execution_repository.atomic_transition(
            db=db,
            execution_id=execution.id,
            organization_id=execution.organization_id,
            expected_statuses=(previous_status,),
            target_status=ExecutionStatus.FAILED.value,
            error_message=error_message,
            tokens_used=tokens_used,
            latency_ms=latency_ms,
            completed_at=datetime.now(timezone.utc),
        )
        if not won:
            await db.refresh(execution)
            validate_transition(execution.status, ExecutionStatus.FAILED)
            raise BadRequestError("Execution failure transition could not be applied due to concurrent update.")

        await db.refresh(execution)
        updated = execution

        await self._emit_audit_event(
            db=db,
            organization_id=execution.organization_id,
            actor_id=execution.triggered_by_user_id,
            action="agent.execution.failed",
            execution_id=execution.id,
            details={
                "agent_id": str(execution.agent_id),
                "status": "failed",
                "tokens_used": tokens_used,
                "latency_ms": latency_ms,
                "error_message": error_message,
            },
        )

        await db.commit()
        await db.refresh(updated)
        return self._to_response(updated)

    async def recover_stale_executions(
        self,
        db: AsyncSession,
        *,
        max_age_seconds: int = 180,
        organization_id: UUID | None = None,
    ) -> list[AgentExecutionResponse]:
        """Recover executions abandoned in 'running' state and emit audit events."""
        recovered = await agent_execution_repository.recover_stale_executions(
            db=db,
            max_age_seconds=max_age_seconds,
            organization_id=organization_id,
        )
        for execution in recovered:
            await self._emit_audit_event(
                db=db,
                organization_id=execution.organization_id,
                actor_id=execution.triggered_by_user_id,
                action="agent.execution.recovered_stale",
                execution_id=execution.id,
                details={
                    "agent_id": str(execution.agent_id),
                    "previous_status": ExecutionStatus.RUNNING.value,
                    "status": ExecutionStatus.FAILED.value,
                    "max_age_seconds": max_age_seconds,
                },
            )
        if recovered:
            await db.commit()
        return [self._to_response(e) for e in recovered]


agent_execution_service = AgentExecutionService()
