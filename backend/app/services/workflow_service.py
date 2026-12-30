import logging
import uuid
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Sequence, Set
from uuid import UUID
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import BadRequestError, NotFoundError
from app.embeddings import EmbeddingGateway
from app.llm import LLMGateway
from app.models.audit import AuditLog
from app.models.job import BackgroundJob
from app.models.workflow import Workflow, WorkflowStep, WorkflowExecution
from app.repositories.agent_execution_repository import agent_execution_repository
from app.repositories.agent_repository import agent_repository
from app.repositories.job_repository import job_repository
from app.repositories.knowledge_source_repository import knowledge_source_repository
from app.repositories.membership_repository import membership_repository
from app.repositories.organization_repository import organization_repository
from app.repositories.user_repository import user_repository
from app.repositories.workflow_repository import workflow_repository
from app.schemas.agent_execution import ApprovalRequest
from app.schemas.workflow import (
    WorkflowCreate,
    WorkflowUpdate,
    WorkflowResponse,
    WorkflowStepCreate,
    WorkflowStepResponse,
    WorkflowExecutionResponse,
    WorkflowApprovalRequest,
    WorkflowCancellationRequest,
)
from app.services.agent_execution_service import agent_execution_service
from app.workflows.adapters import (
    default_agent_adapter,
    default_knowledge_adapter,
    default_action_adapter,
    default_condition_adapter,
)
from app.workflows.dag import graph_validator, MAX_EXECUTION_STEPS

logger = logging.getLogger(__name__)


class WorkflowService:
    """Business logic and orchestration service for Workflows, Step Graphs, and Executions."""

    # ==========================================
    # Workflow CRUD Operations
    # ==========================================

    async def create_workflow(
        self,
        db: AsyncSession,
        schema: WorkflowCreate,
        *,
        actor_user_id: Optional[UUID] = None,
    ) -> WorkflowResponse:
        """Creates a new Workflow with an optional validated initial steps graph."""
        # 1. Validate organization exists
        org = await organization_repository.get_by_id(db, schema.organization_id)
        if not org:
            raise NotFoundError(f"Organization '{schema.organization_id}' not found.")

        # 2. Always bind creator to authenticated caller
        if actor_user_id is None:
            raise BadRequestError("Authenticated user context is required to create a workflow.")
        creator_id = actor_user_id

        # 3. Handle trigger alias
        trigger_type = schema.trigger_type or schema.trigger or "Manual"

        # 4. Prepare and validate initial steps graph if provided
        initial_steps: List[WorkflowStep] = []
        if schema.steps:
            temp_steps_data = self._normalize_step_items(schema.steps)

            # Validate DAG properties
            graph_validator.validate_graph(temp_steps_data)

            # Validate cross-tenant references in step configs
            await self._validate_step_configs_tenant(
                db=db,
                organization_id=schema.organization_id,
                steps=schema.steps,
            )

            for s_data in temp_steps_data:
                initial_steps.append(
                    WorkflowStep(
                        id=s_data["id"],
                        step_order=s_data["step_order"],
                        type=s_data["type"],
                        title=s_data["title"],
                        description=s_data["description"],
                        config=s_data["config"],
                        next_step_ids=s_data["next_step_ids"],
                    )
                )

        workflow = Workflow(
            id=uuid.uuid4(),
            organization_id=schema.organization_id,
            created_by_user_id=creator_id,
            name=schema.name,
            description=schema.description,
            status=schema.status,
            trigger_type=trigger_type,
            steps=initial_steps,
        )

        created = await workflow_repository.create(db, workflow)

        # Emit audit: workflow.created
        await self._emit_audit_event(
            db=db,
            organization_id=workflow.organization_id,
            actor_id=creator_id,
            action="workflow.created",
            workflow_id=workflow.id,
            details={
                "name": workflow.name,
                "status": workflow.status,
                "trigger_type": workflow.trigger_type,
                "step_count": len(initial_steps),
            },
        )

        await db.commit()
        refetched = await workflow_repository.get_by_id(db, created.id)
        return self._to_response(refetched)

    async def list_workflows(
        self,
        db: AsyncSession,
        organization_id: UUID,
        status: Optional[str] = None,
        skip: int = 0,
        limit: int = 100,
    ) -> List[WorkflowResponse]:
        """Lists workflows for an organization with pagination and computed metrics."""
        org = await organization_repository.get_by_id(db, organization_id)
        if not org:
            raise NotFoundError(f"Organization '{organization_id}' not found.")

        workflows = await workflow_repository.list_by_org(
            db=db,
            organization_id=organization_id,
            status=status,
            skip=skip,
            limit=limit,
        )
        return [self._to_response(w) for w in workflows]

    async def get_workflow(
        self,
        db: AsyncSession,
        workflow_id: UUID,
        organization_id: Optional[UUID] = None,
    ) -> WorkflowResponse:
        """Retrieves a single workflow with full steps graph and execution metrics."""
        workflow = await workflow_repository.get_by_id(db, workflow_id)
        if not workflow:
            raise NotFoundError(f"Workflow '{workflow_id}' not found.")

        if organization_id is not None and workflow.organization_id != organization_id:
            raise NotFoundError(f"Workflow '{workflow_id}' not found.")

        return self._to_response(workflow)

    async def update_workflow(
        self,
        db: AsyncSession,
        workflow_id: UUID,
        schema: WorkflowUpdate,
        organization_id: Optional[UUID] = None,
        *,
        actor_user_id: Optional[UUID] = None,
    ) -> WorkflowResponse:
        """Updates workflow metadata (name, description, status, trigger)."""
        workflow = await workflow_repository.get_by_id(db, workflow_id)
        if not workflow:
            raise NotFoundError(f"Workflow '{workflow_id}' not found.")

        if organization_id is not None and workflow.organization_id != organization_id:
            raise NotFoundError(f"Workflow '{workflow_id}' not found.")

        if schema.name is not None:
            workflow.name = schema.name
        if schema.description is not None:
            workflow.description = schema.description
        if schema.status is not None:
            workflow.status = schema.status
        if schema.trigger_type is not None:
            workflow.trigger_type = schema.trigger_type
        elif schema.trigger is not None:
            workflow.trigger_type = schema.trigger

        updated = await workflow_repository.update(db, workflow)

        await self._emit_audit_event(
            db=db,
            organization_id=workflow.organization_id,
            actor_id=actor_user_id if actor_user_id is not None else workflow.created_by_user_id,
            action="workflow.updated",
            workflow_id=workflow.id,
            details={
                "name": workflow.name,
                "status": workflow.status,
                "trigger_type": workflow.trigger_type,
            },
        )

        await db.commit()
        refetched = await workflow_repository.get_by_id(db, updated.id)
        return self._to_response(refetched)

    async def toggle_status(
        self,
        db: AsyncSession,
        workflow_id: UUID,
        organization_id: Optional[UUID] = None,
        *,
        actor_user_id: Optional[UUID] = None,
    ) -> WorkflowResponse:
        """Toggles workflow status between Active and Paused (or Draft -> Active)."""
        workflow = await workflow_repository.get_by_id(db, workflow_id)
        if not workflow:
            raise NotFoundError(f"Workflow '{workflow_id}' not found.")

        if organization_id is not None and workflow.organization_id != organization_id:
            raise NotFoundError(f"Workflow '{workflow_id}' not found.")

        previous_status = workflow.status
        new_status = "Paused" if previous_status == "Active" else "Active"
        workflow.status = new_status
        updated = await workflow_repository.update(db, workflow)

        await self._emit_audit_event(
            db=db,
            organization_id=workflow.organization_id,
            actor_id=actor_user_id if actor_user_id is not None else workflow.created_by_user_id,
            action="workflow.status_toggled",
            workflow_id=workflow.id,
            details={"previous_status": previous_status, "new_status": new_status},
        )

        await db.commit()
        refetched = await workflow_repository.get_by_id(db, updated.id)
        return self._to_response(refetched)

    async def delete_workflow(
        self,
        db: AsyncSession,
        workflow_id: UUID,
        organization_id: Optional[UUID] = None,
        *,
        actor_user_id: Optional[UUID] = None,
    ) -> None:
        """Deletes a workflow and all associated steps and execution history."""
        workflow = await workflow_repository.get_by_id(db, workflow_id)
        if not workflow:
            raise NotFoundError(f"Workflow '{workflow_id}' not found.")

        if organization_id is not None and workflow.organization_id != organization_id:
            raise NotFoundError(f"Workflow '{workflow_id}' not found.")

        await workflow_repository.delete(db, workflow)

        await self._emit_audit_event(
            db=db,
            organization_id=workflow.organization_id,
            actor_id=actor_user_id if actor_user_id is not None else workflow.created_by_user_id,
            action="workflow.deleted",
            workflow_id=workflow.id,
            details={"name": workflow.name},
        )

        await db.commit()

    async def replace_steps(
        self,
        db: AsyncSession,
        workflow_id: UUID,
        steps: List[WorkflowStepCreate],
        organization_id: Optional[UUID] = None,
    ) -> WorkflowResponse:
        """Atomically replaces the step graph for a workflow after DAG validation."""
        workflow = await workflow_repository.get_by_id(db, workflow_id)
        if not workflow:
            raise NotFoundError(f"Workflow '{workflow_id}' not found.")

        if organization_id is not None and workflow.organization_id != organization_id:
            raise NotFoundError(f"Workflow '{workflow_id}' not found.")

        # Prepare normalized step items with deterministic UUIDs
        step_items_data = self._normalize_step_items(steps)

        # Validate DAG rules
        graph_validator.validate_graph(step_items_data)

        # Validate cross-tenant step references
        await self._validate_step_configs_tenant(
            db=db,
            organization_id=workflow.organization_id,
            steps=steps,
        )

        new_step_entities = [
            WorkflowStep(
                id=s_data["id"],
                workflow_id=workflow.id,
                step_order=s_data["step_order"],
                type=s_data["type"],
                title=s_data["title"],
                description=s_data["description"],
                config=s_data["config"],
                next_step_ids=s_data["next_step_ids"],
            )
            for s_data in step_items_data
        ]

        await workflow_repository.replace_steps(db, workflow, new_step_entities)

        await self._emit_audit_event(
            db=db,
            organization_id=workflow.organization_id,
            actor_id=workflow.created_by_user_id,
            action="workflow.steps_updated",
            workflow_id=workflow.id,
            details={"step_count": len(new_step_entities)},
        )

        await db.commit()
        refetched = await workflow_repository.get_by_id(db, workflow.id)
        return self._to_response(refetched)

    # ==========================================
    # Workflow Orchestration & Execution Engine
    # ==========================================

    async def execute_workflow(
        self,
        db: AsyncSession,
        workflow_id: UUID,
        triggered_by_user_id: Optional[UUID] = None,
        organization_id: Optional[UUID] = None,
        *,
        llm_gateway: Optional[LLMGateway] = None,
        embedding_gateway: Optional[EmbeddingGateway] = None,
    ) -> WorkflowExecutionResponse:
        """Triggers execution of an active workflow."""
        workflow = await workflow_repository.get_by_id(db, workflow_id)
        if not workflow:
            raise NotFoundError(f"Workflow '{workflow_id}' not found.")

        if organization_id is not None and workflow.organization_id != organization_id:
            raise NotFoundError(f"Workflow '{workflow_id}' not found.")

        # Workflow must be Active to execute
        if workflow.status != "Active":
            raise BadRequestError(
                f"Cannot execute workflow '{workflow.name}': status is '{workflow.status}', but must be 'Active'."
            )

        if not workflow.steps:
            raise BadRequestError(
                f"Cannot execute workflow '{workflow.name}': workflow has no configured steps."
            )

        # Validate steps graph before running
        graph_validator.validate_graph(workflow.steps)

        # Initialize execution row
        execution = WorkflowExecution(
            id=uuid.uuid4(),
            workflow_id=workflow.id,
            triggered_by_user_id=triggered_by_user_id,
            status="running",
            started_at=datetime.now(timezone.utc),
            execution_log=[],
        )
        await workflow_repository.create_execution(db, execution)

        await self._emit_audit_event(
            db=db,
            organization_id=workflow.organization_id,
            actor_id=triggered_by_user_id,
            action="workflow.execution.started",
            workflow_id=workflow.id,
            execution_id=execution.id,
            details={"step_count": len(workflow.steps)},
        )

        # Commit initial running record before external adapter calls (no long DB lock held)
        await db.commit()
        workflow = await workflow_repository.get_by_id(db, workflow_id)
        execution = await workflow_repository.get_execution_by_id(db, execution.id)

        # Map steps by ID and locate the unique root Trigger step
        step_map: Dict[str, WorkflowStep] = {str(s.id): s for s in workflow.steps}
        root_step = self._find_root_trigger_step(workflow.steps)

        # Run traversal engine
        await self._run_traversal(
            db=db,
            workflow=workflow,
            execution=execution,
            step_map=step_map,
            start_step_id=str(root_step.id),
            llm_gateway=llm_gateway,
            embedding_gateway=embedding_gateway,
        )

        await db.commit()
        refetched_exec = await workflow_repository.get_execution_by_id(db, execution.id)
        return self._to_execution_response(refetched_exec)

    async def execute_workflow_and_enqueue(
        self,
        db: AsyncSession,
        workflow_id: UUID,
        triggered_by_user_id: Optional[UUID] = None,
        organization_id: Optional[UUID] = None,
        *,
        idempotency_key: Optional[str] = None,
    ) -> tuple[WorkflowExecutionResponse, BackgroundJob, bool]:
        """Create a pending WorkflowExecution and enqueue its background job atomically."""
        if organization_id is not None and idempotency_key is not None:
            existing_job = await job_repository.find_by_idempotency_key(
                db,
                organization_id=organization_id,
                job_type="workflow_execution",
                idempotency_key=idempotency_key,
            )
            if existing_job is not None:
                existing_exec = await workflow_repository.get_execution_by_id(
                    db, existing_job.resource_id
                )
                if existing_exec is not None and existing_exec.workflow_id == workflow_id:
                    return self._to_execution_response(existing_exec), existing_job, False

        workflow = await workflow_repository.get_by_id(db, workflow_id)
        if not workflow:
            raise NotFoundError(f"Workflow '{workflow_id}' not found.")
        if organization_id is not None and workflow.organization_id != organization_id:
            raise NotFoundError(f"Workflow '{workflow_id}' not found.")
        if workflow.status != "Active":
            raise BadRequestError(
                f"Cannot execute workflow '{workflow.name}': status is '{workflow.status}', but must be 'Active'."
            )
        if not workflow.steps:
            raise BadRequestError(
                f"Cannot execute workflow '{workflow.name}': workflow has no configured steps."
            )
        graph_validator.validate_graph(workflow.steps)

        try:
            execution = WorkflowExecution(
                id=uuid.uuid4(),
                workflow_id=workflow.id,
                triggered_by_user_id=triggered_by_user_id,
                status="pending",
                started_at=datetime.now(timezone.utc),
                execution_log=[],
            )
            await workflow_repository.create_execution(db, execution)
            await self._emit_audit_event(
                db=db,
                organization_id=workflow.organization_id,
                actor_id=triggered_by_user_id,
                action="workflow.execution.started",
                workflow_id=workflow.id,
                execution_id=execution.id,
                details={"step_count": len(workflow.steps), "async": True},
            )
            effective_key = idempotency_key or f"wf-exec:{execution.id}"
            wf_org_id = workflow.organization_id
            wf_id = workflow.id
            job, created = await job_repository.enqueue(
                db,
                organization_id=wf_org_id,
                job_type="workflow_execution",
                resource_id=execution.id,
                idempotency_key=effective_key,
                payload={"workflow_id": str(wf_id)},
            )
            if not created:
                winning_exec_id = job.resource_id
                await db.rollback()
                winning_job = await job_repository.find_by_idempotency_key(
                    db,
                    organization_id=wf_org_id,
                    job_type="workflow_execution",
                    idempotency_key=effective_key,
                )
                target_exec_id = winning_job.resource_id if winning_job is not None else winning_exec_id
                winning_exec = await workflow_repository.get_execution_by_id(db, target_exec_id)
                winning_wf = (
                    await workflow_repository.get_by_id(db, winning_exec.workflow_id, with_relations=False)
                    if winning_exec is not None
                    else None
                )
                if (
                    winning_job is None
                    or winning_exec is None
                    or winning_wf is None
                    or winning_wf.organization_id != wf_org_id
                ):
                    raise NotFoundError(
                        "Existing workflow execution for idempotency key could not be loaded."
                    )
                return self._to_execution_response(winning_exec), winning_job, False

            await db.commit()
            refetched_exec = await workflow_repository.get_execution_by_id(db, execution.id)
            await db.refresh(job)
            return self._to_execution_response(refetched_exec), job, created
        except Exception:
            await db.rollback()
            raise

    async def approve_execution_and_enqueue(
        self,
        db: AsyncSession,
        execution_id: UUID,
        payload: WorkflowApprovalRequest,
        organization_id: UUID,
        *,
        idempotency_key: Optional[str] = None,
    ) -> tuple[WorkflowExecutionResponse, BackgroundJob, bool]:
        """Atomically approve a waiting WorkflowExecution (and optional child agent) and enqueue resume."""
        execution = await workflow_repository.get_execution_by_id(db, execution_id, for_update=True)
        if not execution:
            raise NotFoundError(f"Workflow execution '{execution_id}' not found.")

        workflow = await workflow_repository.get_by_id(db, execution.workflow_id, with_relations=False)
        if not workflow or workflow.organization_id != organization_id:
            raise NotFoundError(f"Workflow execution '{execution_id}' not found.")

        membership = await membership_repository.find_by_organization_and_user(
            db, workflow.organization_id, payload.user_id
        )
        if not membership:
            raise BadRequestError("Approver user is not an active member of this organization.")

        if execution.status != "waiting_approval":
            raise BadRequestError(
                f"Workflow execution '{execution_id}' is in status '{execution.status}', not 'waiting_approval'."
            )

        updated_log = [dict(entry) for entry in (execution.execution_log or [])]
        paused_log_entry = None
        for entry in updated_log:
            if entry.get("status") == "waiting_approval":
                paused_log_entry = entry
                break

        child_agent_exec_id_raw = (
            paused_log_entry.get("child_agent_execution_id") if paused_log_entry else None
        )
        if paused_log_entry:
            paused_log_entry["status"] = "approved"
            paused_log_entry["approved_by_user_id"] = str(payload.user_id)
            paused_log_entry["approved_at"] = datetime.now(timezone.utc).isoformat()

        try:
            if child_agent_exec_id_raw:
                child_id = UUID(str(child_agent_exec_id_raw))
                won_child = await agent_execution_repository.atomic_transition(
                    db=db,
                    execution_id=child_id,
                    organization_id=organization_id,
                    expected_statuses=("waiting_for_approval",),
                    target_status="running",
                    approved_by_user_id=payload.user_id,
                )
                if not won_child:
                    raise BadRequestError("Paused child agent execution could not be approved.")

            execution.execution_log = updated_log
            execution.status = "running"
            await workflow_repository.update_execution(db, execution)
            await self._emit_audit_event(
                db=db,
                organization_id=workflow.organization_id,
                actor_id=payload.user_id,
                action="workflow.execution.approved",
                workflow_id=workflow.id,
                execution_id=execution.id,
                details={"approver_user_id": str(payload.user_id), "async": True},
            )
            effective_key = idempotency_key or f"wf-exec-approve:{execution.id}:{len(updated_log)}"
            job, created = await job_repository.enqueue(
                db,
                organization_id=workflow.organization_id,
                job_type="workflow_execution",
                resource_id=execution.id,
                idempotency_key=effective_key,
                payload={"workflow_id": str(workflow.id)},
            )
            await db.commit()
            refetched_exec = await workflow_repository.get_execution_by_id(db, execution.id)
            await db.refresh(job)
            return self._to_execution_response(refetched_exec), job, created
        except Exception:
            await db.rollback()
            raise

    async def approve_execution(
        self,
        db: AsyncSession,
        execution_id: UUID,
        payload: WorkflowApprovalRequest,
        organization_id: Optional[UUID] = None,
        *,
        llm_gateway: Optional[LLMGateway] = None,
        embedding_gateway: Optional[EmbeddingGateway] = None,
    ) -> WorkflowExecutionResponse:
        """Approves a workflow run paused in 'waiting_approval' and resumes traversal."""
        # Row-level lock via with_for_update() prevents concurrent duplicate approval races
        execution = await workflow_repository.get_execution_by_id(db, execution_id, for_update=True)
        if not execution:
            raise NotFoundError(f"Workflow execution '{execution_id}' not found.")

        workflow = await workflow_repository.get_by_id(db, execution.workflow_id, with_relations=True)
        if not workflow:
            raise NotFoundError(f"Workflow '{execution.workflow_id}' not found.")

        if organization_id is not None and workflow.organization_id != organization_id:
            raise NotFoundError(f"Workflow execution '{execution_id}' not found.")

        # Approver must belong to the workflow's owning organization
        membership = await membership_repository.find_by_organization_and_user(
            db, workflow.organization_id, payload.user_id
        )
        if not membership:
            raise BadRequestError("Approver user is not an active member of this organization.")

        # State machine check: must be waiting_approval
        if execution.status != "waiting_approval":
            raise BadRequestError(
                f"Workflow execution '{execution_id}' is in status '{execution.status}', not 'waiting_approval'."
            )

        # Copy log list so SQLAlchemy reliably detects JSON/JSONB mutation
        updated_log = [dict(entry) for entry in (execution.execution_log or [])]
        paused_log_entry = None
        for entry in updated_log:
            if entry.get("status") == "waiting_approval":
                paused_log_entry = entry
                break

        resume_step_id = paused_log_entry.get("resume_step_id") if paused_log_entry else None
        child_agent_exec_id_raw = (
            paused_log_entry.get("child_agent_execution_id") if paused_log_entry else None
        )

        # Update paused log entry with approval details
        if paused_log_entry:
            paused_log_entry["status"] = "approved"
            paused_log_entry["approved_by_user_id"] = str(payload.user_id)
            paused_log_entry["approved_at"] = datetime.now(timezone.utc).isoformat()
        execution.execution_log = updated_log

        # Update execution status back to running
        execution.status = "running"
        await workflow_repository.update_execution(db, execution)

        # Emit audit event: workflow.execution.approved
        await self._emit_audit_event(
            db=db,
            organization_id=workflow.organization_id,
            actor_id=payload.user_id,
            action="workflow.execution.approved",
            workflow_id=workflow.id,
            execution_id=execution.id,
            details={"approver_user_id": str(payload.user_id)},
        )
        await db.commit()

        # Reload fresh ORM instances after commit & materialize scalar IDs before external calls
        workflow = await workflow_repository.get_by_id(db, workflow.id, with_relations=True)
        execution = await workflow_repository.get_execution_by_id(db, execution.id)
        exec_id = execution.id
        workflow_id = workflow.id
        org_id = workflow.organization_id

        # If paused on an approval-gated child AI Agent execution, approve & run it first
        if child_agent_exec_id_raw:
            try:
                child_res = await agent_execution_service.approve_execution(
                    db=db,
                    execution_id=UUID(str(child_agent_exec_id_raw)),
                    payload=ApprovalRequest(user_id=payload.user_id),
                    organization_id=org_id,
                    run_immediately=True,
                    llm_gateway=llm_gateway,
                    embedding_gateway=embedding_gateway,
                )
            except Exception as exc:
                logger.warning(
                    "Child agent approval failed for workflow execution %s (%s)",
                    exec_id,
                    type(exc).__name__,
                )
                try:
                    await db.rollback()
                except Exception:
                    pass
                failed_exec = await workflow_repository.get_execution_by_id(db, exec_id)
                if failed_exec and failed_exec.status == "running":
                    err_log = [dict(e) for e in (failed_exec.execution_log or [])]
                    for e in err_log:
                        if e.get("child_agent_execution_id") == str(child_agent_exec_id_raw):
                            e["status"] = "failed"
                            e["output"] = {
                                "status": "failed",
                                "error": "Approved child agent execution could not be resumed.",
                            }
                    won = await self._atomic_set_execution_status(
                        db,
                        execution_id=exec_id,
                        expected_statuses=("running",),
                        target_status="failed",
                        execution_log=err_log,
                        completed_at=datetime.now(timezone.utc),
                    )
                    if won:
                        await self._emit_audit_event(
                            db=db,
                            organization_id=org_id,
                            actor_id=payload.user_id,
                            action="workflow.execution.failed",
                            workflow_id=workflow_id,
                            execution_id=exec_id,
                            details={"reason": "Approved child agent execution could not be resumed."},
                        )
                        await db.commit()
                refetched_exec = await workflow_repository.get_execution_by_id(db, exec_id)
                return self._to_execution_response(refetched_exec)

            execution = await workflow_repository.get_execution_by_id(db, execution.id)
            if not execution or execution.status != "running":
                return self._to_execution_response(execution)

            refreshed_log = [dict(e) for e in (execution.execution_log or [])]
            for e in refreshed_log:
                if e.get("child_agent_execution_id") == str(child_agent_exec_id_raw):
                    e["output"] = {
                        "agent_id": str(child_res.agent_id),
                        "agent_execution_id": str(child_res.id),
                        "status": child_res.status,
                        "output_result": child_res.output_result,
                        "error_message": child_res.error_message,
                        "tokens_used": int(child_res.tokens_used or 0),
                        "latency_ms": int(child_res.latency_ms or 0),
                    }
                    e["status"] = "completed" if child_res.status == "completed" else "failed"
            if child_res.status != "completed":
                won = await self._atomic_set_execution_status(
                    db,
                    execution_id=execution.id,
                    expected_statuses=("running",),
                    target_status="failed",
                    execution_log=refreshed_log,
                    completed_at=datetime.now(timezone.utc),
                )
                if won:
                    await self._emit_audit_event(
                        db=db,
                        organization_id=workflow.organization_id,
                        actor_id=payload.user_id,
                        action="workflow.execution.failed",
                        workflow_id=workflow.id,
                        execution_id=execution.id,
                        details={"reason": "Approved child agent execution failed."},
                    )
                    await db.commit()
                refetched_exec = await workflow_repository.get_execution_by_id(db, execution.id)
                return self._to_execution_response(refetched_exec)

            won_log = await self._atomic_set_execution_status(
                db,
                execution_id=execution.id,
                expected_statuses=("running",),
                target_status="running",
                execution_log=refreshed_log,
            )
            if not won_log:
                refetched_exec = await workflow_repository.get_execution_by_id(db, execution.id)
                return self._to_execution_response(refetched_exec)
            await db.commit()
            execution = await workflow_repository.get_execution_by_id(db, execution.id)

        # If a downstream step was queued, resume traversal from resume_step_id
        if resume_step_id:
            step_map: Dict[str, WorkflowStep] = {str(s.id): s for s in workflow.steps}
            await self._run_traversal(
                db=db,
                workflow=workflow,
                execution=execution,
                step_map=step_map,
                start_step_id=resume_step_id,
                llm_gateway=llm_gateway,
                embedding_gateway=embedding_gateway,
            )
        else:
            # Approval step was the terminal step
            won = await self._atomic_set_execution_status(
                db,
                execution_id=execution.id,
                expected_statuses=("running",),
                target_status="completed",
                completed_at=datetime.now(timezone.utc),
            )
            if won:
                await self._emit_audit_event(
                    db=db,
                    organization_id=workflow.organization_id,
                    actor_id=execution.triggered_by_user_id,
                    action="workflow.execution.completed",
                    workflow_id=workflow.id,
                    execution_id=execution.id,
                    details={"status": "completed"},
                )

        await db.commit()
        refetched_exec = await workflow_repository.get_execution_by_id(db, execution.id)
        return self._to_execution_response(refetched_exec)

    async def cancel_execution(
        self,
        db: AsyncSession,
        execution_id: UUID,
        payload: WorkflowCancellationRequest,
        organization_id: Optional[UUID] = None,
    ) -> WorkflowExecutionResponse:
        """Cancels a pending or running workflow execution, or rejects one waiting approval."""
        execution = await workflow_repository.get_execution_by_id(db, execution_id, for_update=True)
        if not execution:
            raise NotFoundError(f"Workflow execution '{execution_id}' not found.")

        workflow = await workflow_repository.get_by_id(db, execution.workflow_id, with_relations=False)
        if not workflow:
            raise NotFoundError(f"Workflow '{execution.workflow_id}' not found.")

        if organization_id is not None and workflow.organization_id != organization_id:
            raise NotFoundError(f"Workflow execution '{execution_id}' not found.")

        if execution.status in ("completed", "failed", "cancelled"):
            raise BadRequestError(
                f"Cannot cancel workflow execution: execution is already in terminal state '{execution.status}'."
            )

        execution.status = "cancelled"
        execution.completed_at = datetime.now(timezone.utc)

        current_log = list(execution.execution_log)
        current_log.append({
            "action": "cancelled",
            "cancelled_by_user_id": str(payload.user_id) if payload.user_id else None,
            "reason": payload.reason or "User requested cancellation",
            "timestamp": datetime.now(timezone.utc).isoformat(),
        })
        execution.execution_log = current_log

        await workflow_repository.update_execution(db, execution)

        await self._emit_audit_event(
            db=db,
            organization_id=workflow.organization_id,
            actor_id=payload.user_id or execution.triggered_by_user_id,
            action="workflow.execution.cancelled",
            workflow_id=workflow.id,
            execution_id=execution.id,
            details={"reason": payload.reason or "Cancellation requested"},
        )

        await job_repository.cancel_by_resource(
            db,
            organization_id=workflow.organization_id,
            job_type="workflow_execution",
            resource_id=execution.id,
        )

        await db.commit()
        refetched_exec = await workflow_repository.get_execution_by_id(db, execution.id)
        return self._to_execution_response(refetched_exec)

    async def list_executions(
        self,
        db: AsyncSession,
        workflow_id: UUID,
        organization_id: Optional[UUID] = None,
        skip: int = 0,
        limit: int = 100,
    ) -> List[WorkflowExecutionResponse]:
        """Lists historical execution runs for a specific workflow."""
        workflow = await workflow_repository.get_by_id(db, workflow_id, with_relations=False)
        if not workflow:
            raise NotFoundError(f"Workflow '{workflow_id}' not found.")

        if organization_id is not None and workflow.organization_id != organization_id:
            raise NotFoundError(f"Workflow '{workflow_id}' not found.")

        executions = await workflow_repository.list_executions_by_workflow(
            db=db, workflow_id=workflow_id, skip=skip, limit=limit
        )
        return [self._to_execution_response(e) for e in executions]

    async def get_execution(
        self,
        db: AsyncSession,
        execution_id: UUID,
        organization_id: Optional[UUID] = None,
    ) -> WorkflowExecutionResponse:
        """Retrieves a single execution run with complete step logs."""
        execution = await workflow_repository.get_execution_by_id(db, execution_id)
        if not execution:
            raise NotFoundError(f"Workflow execution '{execution_id}' not found.")

        if organization_id is not None:
            workflow = await workflow_repository.get_by_id(db, execution.workflow_id, with_relations=False)
            if not workflow or workflow.organization_id != organization_id:
                raise NotFoundError(f"Workflow execution '{execution_id}' not found.")

        return self._to_execution_response(execution)

    # ==========================================
    # Internal Traversal & Helper Engine
    # ==========================================

    async def _atomic_set_execution_status(
        self,
        db: AsyncSession,
        *,
        execution_id: UUID,
        expected_statuses: Sequence[str],
        target_status: str,
        execution_log: Optional[List[Dict[str, Any]]] = None,
        completed_at: Optional[datetime] = None,
    ) -> bool:
        """Conditionally update a WorkflowExecution only if current status is in expected_statuses."""
        values: Dict[str, Any] = {"status": target_status}
        if execution_log is not None:
            values["execution_log"] = execution_log
        if completed_at is not None:
            values["completed_at"] = completed_at

        stmt = (
            update(WorkflowExecution)
            .where(
                WorkflowExecution.id == execution_id,
                WorkflowExecution.status.in_(list(expected_statuses)),
            )
            .values(**values)
        )
        result = await db.execute(stmt)
        await db.flush()
        return result.rowcount == 1

    async def _is_execution_running(self, db: AsyncSession, execution_id: UUID) -> bool:
        execution = await workflow_repository.get_execution_by_id(db, execution_id)
        return execution is not None and execution.status == "running"

    async def _fail_workflow_execution(
        self,
        db: AsyncSession,
        *,
        workflow_id: UUID,
        organization_id: UUID,
        execution_id: UUID,
        actor_id: Optional[UUID],
        execution_log: List[Dict[str, Any]],
        step: WorkflowStep,
        safe_error: str,
    ) -> None:
        execution_log.append({
            "step_id": str(step.id),
            "step_order": step.step_order,
            "type": step.type,
            "title": step.title,
            "status": "failed",
            "output": {"status": "failed", "error": safe_error},
            "timestamp": datetime.now(timezone.utc).isoformat(),
        })
        won = await self._atomic_set_execution_status(
            db,
            execution_id=execution_id,
            expected_statuses=("running",),
            target_status="failed",
            execution_log=execution_log,
            completed_at=datetime.now(timezone.utc),
        )
        if not won:
            return
        await self._emit_audit_event(
            db=db,
            organization_id=organization_id,
            actor_id=actor_id,
            action="workflow.execution.failed",
            workflow_id=workflow_id,
            execution_id=execution_id,
            details={
                "step_id": str(step.id),
                "step_type": step.type,
                "reason": safe_error[:300],
            },
        )

    async def execute_existing_workflow_run(
        self,
        db: AsyncSession,
        *,
        execution_id: UUID,
        organization_id: UUID,
        llm_gateway: Optional[LLMGateway] = None,
        embedding_gateway: Optional[EmbeddingGateway] = None,
        cancel_check: Optional[Callable[[], bool]] = None,
    ) -> Optional[WorkflowExecutionResponse]:
        """Public worker entry point to run or safely resume an existing WorkflowExecution.

        Resumes from the step immediately after the last completed entry in `execution_log`,
        never re-executing completed steps. Preserves tenant isolation and approval boundaries.
        """
        execution = await workflow_repository.get_execution_by_id(db, execution_id)
        if not execution:
            raise NotFoundError(f"Workflow execution '{execution_id}' not found.")

        workflow = await workflow_repository.get_by_id(
            db, execution.workflow_id, with_relations=True
        )
        if not workflow or workflow.organization_id != organization_id:
            raise NotFoundError(f"Workflow execution '{execution_id}' not found.")

        if execution.status in ("completed", "failed", "cancelled", "waiting_approval"):
            return self._to_execution_response(execution)

        if cancel_check is not None and cancel_check():
            return self._to_execution_response(execution)

        workflow_id = workflow.id
        exec_id = execution.id

        if execution.status == "pending":
            won = await self._atomic_set_execution_status(
                db,
                execution_id=exec_id,
                expected_statuses=("pending",),
                target_status="running",
            )
            if not won:
                await db.rollback()
                latest = await workflow_repository.get_execution_by_id(db, exec_id)
                return self._to_execution_response(latest) if latest else None

        # Release locks before external adapter calls
        await db.commit()

        workflow = await workflow_repository.get_by_id(db, workflow_id, with_relations=True)
        execution = await workflow_repository.get_execution_by_id(db, exec_id)
        if not workflow or not execution or execution.status != "running":
            return self._to_execution_response(execution) if execution else None

        if not workflow.steps:
            raise BadRequestError(
                f"Cannot execute workflow '{workflow.name}': workflow has no configured steps."
            )

        step_map: Dict[str, WorkflowStep] = {str(s.id): s for s in workflow.steps}
        resume_step_id = self._resolve_resume_step_id(
            step_map=step_map,
            steps=workflow.steps,
            execution_log=execution.execution_log or [],
        )
        if resume_step_id is None:
            # All reachable steps already completed in execution_log; finalize without re-running
            won = await self._atomic_set_execution_status(
                db,
                execution_id=exec_id,
                expected_statuses=("running",),
                target_status="completed",
                completed_at=datetime.now(timezone.utc),
            )
            if won:
                await self._emit_audit_event(
                    db=db,
                    organization_id=workflow.organization_id,
                    actor_id=execution.triggered_by_user_id,
                    action="workflow.execution.completed",
                    workflow_id=workflow.id,
                    execution_id=exec_id,
                    details={"status": "completed", "resumed_terminal": True},
                )
            await db.commit()
            refetched = await workflow_repository.get_execution_by_id(db, exec_id)
            return self._to_execution_response(refetched) if refetched else None

        await self._run_traversal(
            db=db,
            workflow=workflow,
            execution=execution,
            step_map=step_map,
            start_step_id=resume_step_id,
            llm_gateway=llm_gateway,
            embedding_gateway=embedding_gateway,
            cancel_check=cancel_check,
        )
        await db.commit()
        refetched_exec = await workflow_repository.get_execution_by_id(db, exec_id)
        return self._to_execution_response(refetched_exec) if refetched_exec else None

    def _resolve_resume_step_id(
        self,
        *,
        step_map: Dict[str, WorkflowStep],
        steps: Sequence[WorkflowStep],
        execution_log: Sequence[Dict[str, Any]],
    ) -> Optional[str]:
        """Compute the next unexecuted step_id from persisted `execution_log`.

        Returns None when the last completed step has no downstream step to execute.
        """
        last_milestone: Optional[Dict[str, Any]] = None
        for entry in execution_log:
            if entry.get("status") in ("completed", "approved"):
                step_id = str(entry.get("step_id", ""))
                if step_id in step_map:
                    last_milestone = entry

        if last_milestone is None:
            root_step = self._find_root_trigger_step(list(steps))
            return str(root_step.id)

        if last_milestone.get("status") == "approved":
            if "resume_step_id" in last_milestone:
                resume_target = last_milestone.get("resume_step_id")
                return str(resume_target) if resume_target else None

        step = step_map[str(last_milestone.get("step_id", ""))]
        if not step.next_step_ids:
            return None

        if step.type == "Condition":
            output = last_milestone.get("output") or {}
            eval_result = bool(output.get("evaluated", False))
            if eval_result:
                return str(step.next_step_ids[0])
            if len(step.next_step_ids) > 1:
                return str(step.next_step_ids[1])
            return None

        return str(step.next_step_ids[0])

    async def _run_traversal(
        self,
        db: AsyncSession,
        workflow: Workflow,
        execution: WorkflowExecution,
        step_map: Dict[str, WorkflowStep],
        start_step_id: str,
        *,
        llm_gateway: Optional[LLMGateway] = None,
        embedding_gateway: Optional[EmbeddingGateway] = None,
        cancel_check: Optional[Callable[[], bool]] = None,
    ) -> None:
        """Traverses the workflow step graph deterministically using real adapters.

        A workflow reports `completed` ONLY when all required steps genuinely succeed.
        """
        workflow_id = workflow.id
        org_id = workflow.organization_id
        exec_id = execution.id
        actor_id = execution.triggered_by_user_id

        curr_step_id: Optional[str] = start_step_id
        steps_executed = 0
        execution_log = [dict(e) for e in (execution.execution_log or [])]

        # Build runtime context from prior log entries (supports resumption after approval)
        runtime_steps: Dict[str, Any] = {}
        last_step_output: Dict[str, Any] = {}
        for prev in execution_log:
            prev_out = prev.get("output")
            if isinstance(prev_out, dict):
                runtime_steps[str(prev.get("step_id", ""))] = {
                    "type": prev.get("type"),
                    "title": prev.get("title"),
                    "status": prev.get("status"),
                    "output": prev_out,
                    **prev_out,
                }
                last_step_output = prev_out

        while curr_step_id and steps_executed < MAX_EXECUTION_STEPS:
            # Guard against cooperative worker cancellation and concurrent DB cancellation
            if cancel_check is not None and cancel_check():
                return
            if not await self._is_execution_running(db, exec_id):
                return

            step = step_map.get(curr_step_id)
            if not step:
                break

            steps_executed += 1
            step_type = step.type
            cfg = step.config or {}

            runtime_context: Dict[str, Any] = {
                "execution_id": str(exec_id),
                "organization_id": str(org_id),
                "steps": runtime_steps,
                "last_step": last_step_output,
            }

            # Check if this is a Human Approval step
            if step_type == "Human Approval":
                resume_target = str(step.next_step_ids[0]) if step.next_step_ids else None
                execution_log.append({
                    "step_id": str(step.id),
                    "step_order": step.step_order,
                    "type": step.type,
                    "title": step.title,
                    "status": "waiting_approval",
                    "paused_at": datetime.now(timezone.utc).isoformat(),
                    "approver_role": cfg.get("approverRole") or cfg.get("approver_role"),
                    "resume_step_id": resume_target,
                })
                won = await self._atomic_set_execution_status(
                    db,
                    execution_id=exec_id,
                    expected_statuses=("running",),
                    target_status="waiting_approval",
                    execution_log=execution_log,
                )
                if not won:
                    return

                await self._emit_audit_event(
                    db=db,
                    organization_id=org_id,
                    actor_id=actor_id,
                    action="workflow.execution.waiting_approval",
                    workflow_id=workflow_id,
                    execution_id=exec_id,
                    details={"step_id": str(step.id), "step_title": step.title},
                )
                return

            # Execute step types via real adapters (no silent fallbacks or raw exception leaks)
            step_output: Dict[str, Any] = {}
            try:
                if step_type == "AI Agent":
                    agent_id_raw = cfg.get("agent_id") or cfg.get("agentId")
                    if not agent_id_raw:
                        await self._fail_workflow_execution(
                            db,
                            workflow_id=workflow_id,
                            organization_id=org_id,
                            execution_id=exec_id,
                            actor_id=actor_id,
                            execution_log=execution_log,
                            step=step,
                            safe_error="AI Agent step is missing required agent_id.",
                        )
                        return
                    prompt_task = cfg.get("task") or cfg.get("prompt") or f"Execute agent task for step {step.title}"
                    agent_uuid = UUID(str(agent_id_raw))
                    step_output = await default_agent_adapter.execute_agent_step(
                        db=db,
                        agent_id=agent_uuid,
                        prompt=prompt_task,
                        organization_id=org_id,
                        workflow_execution_id=exec_id,
                        step_id=step.id,
                        triggered_by_user_id=actor_id,
                        llm_gateway=llm_gateway,
                        embedding_gateway=embedding_gateway,
                    )
                    # Re-check parent execution status and cooperative cancel immediately after external agent call
                    if cancel_check is not None and cancel_check():
                        return
                    if not await self._is_execution_running(db, exec_id):
                        return
                    if step_output.get("status") == "waiting_for_approval":
                        resume_target = str(step.next_step_ids[0]) if step.next_step_ids else None
                        execution_log.append({
                            "step_id": str(step.id),
                            "step_order": step.step_order,
                            "type": step.type,
                            "title": step.title,
                            "status": "waiting_approval",
                            "paused_at": datetime.now(timezone.utc).isoformat(),
                            "child_agent_execution_id": step_output.get("agent_execution_id"),
                            "resume_step_id": resume_target,
                        })
                        won = await self._atomic_set_execution_status(
                            db,
                            execution_id=exec_id,
                            expected_statuses=("running",),
                            target_status="waiting_approval",
                            execution_log=execution_log,
                        )
                        if not won:
                            return
                        await self._emit_audit_event(
                            db=db,
                            organization_id=org_id,
                            actor_id=actor_id,
                            action="workflow.execution.waiting_approval",
                            workflow_id=workflow_id,
                            execution_id=exec_id,
                            details={
                                "step_id": str(step.id),
                                "step_title": step.title,
                                "child_agent_execution_id": step_output.get("agent_execution_id"),
                            },
                        )
                        return
                    if step_output.get("status") != "completed":
                        await self._fail_workflow_execution(
                            db,
                            workflow_id=workflow_id,
                            organization_id=org_id,
                            execution_id=exec_id,
                            actor_id=actor_id,
                            execution_log=execution_log,
                            step=step,
                            safe_error=step_output.get("error_message") or "AI Agent step failed.",
                        )
                        return

                elif step_type == "Knowledge Retrieval":
                    source_id_raw = (
                        cfg.get("knowledge_source_id")
                        or cfg.get("source_id")
                        or cfg.get("sourceId")
                    )
                    if not source_id_raw:
                        await self._fail_workflow_execution(
                            db,
                            workflow_id=workflow_id,
                            organization_id=org_id,
                            execution_id=exec_id,
                            actor_id=actor_id,
                            execution_log=execution_log,
                            step=step,
                            safe_error="Knowledge Retrieval step is missing required knowledge_source_id.",
                        )
                        return
                    query_text = (
                        str(cfg.get("query") or "").strip()
                        or str(last_step_output.get("output_result") or "").strip()
                        or step.title
                    )
                    top_k = int(cfg.get("top_k", 5))
                    src_uuid = UUID(str(source_id_raw))
                    step_output = await default_knowledge_adapter.execute_retrieval_step(
                        db=db,
                        source_id=src_uuid,
                        query=query_text,
                        organization_id=org_id,
                        embedding_gateway=embedding_gateway,
                        limit=top_k,
                    )
                    # Re-check parent execution status and cooperative cancel immediately after external retrieval call
                    if cancel_check is not None and cancel_check():
                        return
                    if not await self._is_execution_running(db, exec_id):
                        return
                    if step_output.get("status") != "completed":
                        await self._fail_workflow_execution(
                            db,
                            workflow_id=workflow_id,
                            organization_id=org_id,
                            execution_id=exec_id,
                            actor_id=actor_id,
                            execution_log=execution_log,
                            step=step,
                            safe_error=step_output.get("summary") or "Knowledge retrieval failed.",
                        )
                        return

                elif step_type == "Action":
                    action_name = (
                        cfg.get("action")
                        or cfg.get("action_type")
                        or step.title
                    )
                    step_output = await default_action_adapter.execute_action_step(
                        action_name=str(action_name),
                        config=cfg,
                        organization_id=org_id,
                        context=runtime_context,
                    )

                elif step_type == "Condition":
                    condition_expr = str(cfg.get("condition") or "True")
                    eval_result = default_condition_adapter.evaluate_condition(
                        condition_expression=condition_expr,
                        context=runtime_context,
                    )
                    step_output = {"condition": condition_expr, "evaluated": eval_result}
                    runtime_steps[str(step.id)] = {
                        "type": step.type,
                        "title": step.title,
                        "status": "completed",
                        "output": step_output,
                        **step_output,
                    }
                    last_step_output = step_output

                    if step.next_step_ids:
                        if eval_result and len(step.next_step_ids) > 0:
                            curr_step_id = str(step.next_step_ids[0])
                        elif not eval_result and len(step.next_step_ids) > 1:
                            curr_step_id = str(step.next_step_ids[1])
                        else:
                            curr_step_id = None
                    else:
                        curr_step_id = None

                    execution_log.append({
                        "step_id": str(step.id),
                        "step_order": step.step_order,
                        "type": step.type,
                        "title": step.title,
                        "status": "completed",
                        "output": step_output,
                        "timestamp": datetime.now(timezone.utc).isoformat(),
                    })
                    checkpoint_won = await self._atomic_set_execution_status(
                        db,
                        execution_id=exec_id,
                        expected_statuses=("running",),
                        target_status="running",
                        execution_log=execution_log,
                    )
                    if not checkpoint_won:
                        return
                    await db.commit()
                    continue

                elif step_type == "Trigger":
                    step_output = {"trigger": cfg.get("trigger", "Manual"), "status": "fired"}

            except (BadRequestError, NotFoundError) as app_err:
                await self._fail_workflow_execution(
                    db,
                    workflow_id=workflow_id,
                    organization_id=org_id,
                    execution_id=exec_id,
                    actor_id=actor_id,
                    execution_log=execution_log,
                    step=step,
                    safe_error=app_err.detail,
                )
                return
            except Exception as exc:
                logger.warning(
                    "Workflow step failed (workflow_id=%s, execution_id=%s, step_id=%s, error_type=%s)",
                    workflow_id,
                    exec_id,
                    step.id,
                    type(exc).__name__,
                )
                await self._fail_workflow_execution(
                    db,
                    workflow_id=workflow_id,
                    organization_id=org_id,
                    execution_id=exec_id,
                    actor_id=actor_id,
                    execution_log=execution_log,
                    step=step,
                    safe_error="Workflow step execution failed.",
                )
                return

            runtime_steps[str(step.id)] = {
                "type": step.type,
                "title": step.title,
                "status": "completed",
                "output": step_output,
                **step_output,
            }
            last_step_output = step_output

            execution_log.append({
                "step_id": str(step.id),
                "step_order": step.step_order,
                "type": step.type,
                "title": step.title,
                "status": "completed",
                "output": step_output,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            })

            # Durably checkpoint completed step before starting the next step (enables safe retry/resume)
            checkpoint_won = await self._atomic_set_execution_status(
                db,
                execution_id=exec_id,
                expected_statuses=("running",),
                target_status="running",
                execution_log=execution_log,
            )
            if not checkpoint_won:
                return
            await db.commit()

            if step.next_step_ids:
                curr_step_id = str(step.next_step_ids[0])
            else:
                curr_step_id = None

        # Traversal genuinely reached terminal step — commit completion ONLY if still running
        won = await self._atomic_set_execution_status(
            db,
            execution_id=exec_id,
            expected_statuses=("running",),
            target_status="completed",
            execution_log=execution_log,
            completed_at=datetime.now(timezone.utc),
        )
        if not won:
            return

        await self._emit_audit_event(
            db=db,
            organization_id=org_id,
            actor_id=actor_id,
            action="workflow.execution.completed",
            workflow_id=workflow_id,
            execution_id=exec_id,
            details={"steps_executed": steps_executed},
        )

    def _find_root_trigger_step(self, steps: Sequence[WorkflowStep]) -> WorkflowStep:
        """Finds the unique root Trigger step (in-degree == 0)."""
        target_ids: Set[str] = set()
        for s in steps:
            for nxt in s.next_step_ids:
                target_ids.add(str(nxt))

        roots = [s for s in steps if str(s.id) not in target_ids and s.type == "Trigger"]
        if roots:
            return roots[0]
        # Fallback to step_order == 1 or first step
        sorted_steps = sorted(steps, key=lambda s: s.step_order)
        return sorted_steps[0]

    async def _resolve_creator_user(
        self,
        db: AsyncSession,
        organization_id: UUID,
        requested_user_id: Optional[UUID],
    ) -> UUID:
        """Validates creator user or falls back to an organization member."""
        if requested_user_id is not None:
            user = await user_repository.get_by_id(db, requested_user_id)
            if not user:
                raise NotFoundError(f"User '{requested_user_id}' not found.")
            membership = await membership_repository.find_by_organization_and_user(
                db, organization_id, requested_user_id
            )
            if not membership:
                raise BadRequestError(
                    f"User '{requested_user_id}' is not a member of organization '{organization_id}'."
                )
            return requested_user_id

        # Fallback to first active member
        memberships = await membership_repository.list_by_organization(db, organization_id, skip=0, limit=1)
        if memberships:
            return memberships[0].user_id

        raise BadRequestError(
            f"Cannot create workflow: Organization '{organization_id}' has no members."
        )

    @staticmethod
    def _normalize_step_items(steps: Sequence[WorkflowStepCreate]) -> List[Dict[str, Any]]:
        slug_to_uuid: Dict[str, UUID] = {}
        for s in steps:
            raw_id = s.id
            if raw_id:
                if isinstance(raw_id, UUID):
                    slug_to_uuid[str(raw_id)] = raw_id
                else:
                    s_str = str(raw_id).strip()
                    try:
                        slug_to_uuid[s_str] = UUID(s_str)
                    except ValueError:
                        slug_to_uuid[s_str] = uuid.uuid5(uuid.NAMESPACE_OID, s_str)
            else:
                new_uid = uuid.uuid4()
                slug_to_uuid[str(new_uid)] = new_uid

        normalized = []
        for idx, s in enumerate(steps, start=1):
            raw_id = str(s.id).strip() if s.id else None
            step_uuid = slug_to_uuid.get(raw_id) if raw_id else uuid.uuid4()

            remapped_next = []
            for nid in (s.next_step_ids or []):
                nid_str = str(nid).strip()
                if nid_str in slug_to_uuid:
                    remapped_next.append(str(slug_to_uuid[nid_str]))
                else:
                    try:
                        remapped_next.append(str(UUID(nid_str)))
                    except ValueError:
                        remapped_next.append(str(uuid.uuid5(uuid.NAMESPACE_OID, nid_str)))

            step_order = s.step_order if s.step_order is not None else idx
            normalized.append({
                "id": step_uuid,
                "step_order": step_order,
                "type": s.type,
                "title": s.title,
                "description": s.description,
                "config": s.config,
                "next_step_ids": remapped_next,
            })
        return normalized

    async def _validate_step_configs_tenant(
        self,
        db: AsyncSession,
        organization_id: UUID,
        steps: Sequence[WorkflowStepCreate],
    ) -> None:
        """Enforces cross-tenant validation on referenced agents and knowledge sources."""
        for step in steps:
            cfg = step.config or {}
            # Validate agent reference if specified
            agent_id_raw = cfg.get("agent_id") or cfg.get("agentId")
            if agent_id_raw:
                try:
                    agent_uuid = UUID(str(agent_id_raw))
                    agent = await agent_repository.get_by_id(db, agent_uuid, load_relationships=False)
                    if not agent or agent.organization_id != organization_id:
                        raise NotFoundError(
                            f"Step '{step.title}' references Agent '{agent_id_raw}' which does not exist in this organization."
                        )
                except ValueError:
                    pass

            # Validate knowledge source reference if specified
            source_id_raw = (
                cfg.get("knowledge_source_id")
                or cfg.get("source_id")
                or cfg.get("sourceId")
            )
            if source_id_raw:
                try:
                    source_uuid = UUID(str(source_id_raw))
                    source = await knowledge_source_repository.get_by_id(db, source_uuid)
                    if not source or source.organization_id != organization_id:
                        raise NotFoundError(
                            f"Step '{step.title}' references Knowledge Source '{source_id_raw}' which does not exist in this organization."
                        )
                except ValueError:
                    pass

    async def _emit_audit_event(
        self,
        db: AsyncSession,
        organization_id: UUID,
        actor_id: Optional[UUID],
        action: str,
        workflow_id: UUID,
        details: Dict[str, Any],
        execution_id: Optional[UUID] = None,
    ) -> None:
        """Emits privacy-safe metadata audit record."""
        audit = AuditLog(
            id=uuid.uuid4(),
            organization_id=organization_id,
            actor_id=actor_id,
            action=action,
            resource_type="workflow_execution" if execution_id else "workflow",
            resource_id=execution_id or workflow_id,
            details={
                "workflow_id": str(workflow_id),
                **details,
            },
            created_at=datetime.now(timezone.utc),
        )
        db.add(audit)
        await db.flush()

    def _to_response(self, workflow: Workflow) -> WorkflowResponse:
        """Maps Workflow model to API response with calculated execution telemetry."""
        # Calculate executions telemetry
        total_execs = len(workflow.executions) if workflow.executions else 0
        completed_execs = sum(
            1 for e in (workflow.executions or []) if e.status == "completed"
        )
        success_rate = (
            f"{(completed_execs / total_execs) * 100:.1f}%" if total_execs > 0 else "100%"
        )

        last_run = "Never"
        if workflow.executions:
            sorted_execs = sorted(workflow.executions, key=lambda e: e.started_at, reverse=True)
            last_run = sorted_execs[0].started_at.strftime("%b %d, %Y")

        step_responses = [
            WorkflowStepResponse(
                id=s.id,
                workflow_id=s.workflow_id,
                step_order=s.step_order,
                type=s.type,
                title=s.title,
                description=s.description,
                config=s.config,
                next_step_ids=[UUID(str(nid)) for nid in (s.next_step_ids or [])],
                created_at=s.created_at,
                updated_at=s.updated_at,
            )
            for s in (workflow.steps or [])
        ]

        return WorkflowResponse(
            id=workflow.id,
            organization_id=workflow.organization_id,
            created_by_user_id=workflow.created_by_user_id,
            name=workflow.name,
            description=workflow.description,
            status=workflow.status,
            trigger=workflow.trigger_type,
            trigger_type=workflow.trigger_type,
            created_at=workflow.created_at,
            updated_at=workflow.updated_at,
            steps=step_responses,
            executions=total_execs,
            success_rate=success_rate,
            last_run=last_run,
        )

    def _to_execution_response(self, execution: WorkflowExecution) -> WorkflowExecutionResponse:
        return WorkflowExecutionResponse(
            id=execution.id,
            workflow_id=execution.workflow_id,
            triggered_by_user_id=execution.triggered_by_user_id,
            status=execution.status,
            started_at=execution.started_at,
            completed_at=execution.completed_at,
            execution_log=execution.execution_log or [],
        )


workflow_service = WorkflowService()
