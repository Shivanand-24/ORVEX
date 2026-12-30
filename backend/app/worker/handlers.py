import logging

from app.core.errors import BadRequestError, ConflictError, NotFoundError
from app.repositories.agent_execution_repository import agent_execution_repository
from app.repositories.knowledge_document_repository import knowledge_document_repository
from app.repositories.workflow_repository import workflow_repository
from app.services.agent_execution_service import agent_execution_service
from app.services.document_ingestion_service import document_ingestion_service
from app.services.workflow_service import workflow_service
from app.worker.registry import JobContext, NonRetryableJobError

logger = logging.getLogger(__name__)

_AGENT_TERMINAL_OR_PAUSED = frozenset(
    {"completed", "failed", "cancelled", "waiting_for_approval"}
)
_WORKFLOW_TERMINAL_OR_PAUSED = frozenset(
    {"completed", "failed", "cancelled", "waiting_approval"}
)


async def _run_document_pipeline(ctx: JobContext) -> None:
    """Shared tenant-validated handler for document_ingest and document_reindex."""
    async with ctx.session_factory() as db:
        document = await knowledge_document_repository.get_by_id(db, ctx.resource_id)
        if document is None or document.organization_id != ctx.organization_id:
            raise NonRetryableJobError(
                "Knowledge document not found for job organization."
            )

        if ctx.cancel_event.is_set():
            logger.info(
                "Skipping %s job %s before execution (cancelled or lease lost)",
                ctx.job_type,
                ctx.job_id,
            )
            return

        try:
            result = await document_ingestion_service.reindex_document(
                db=db,
                document_id=document.id,
                organization_id=ctx.organization_id,
                embedding_gateway=ctx.embedding_gateway,
                cancel_check=ctx.cancel_event.is_set,
            )
        except (NotFoundError, BadRequestError) as exc:
            await db.rollback()
            raise NonRetryableJobError(
                f"Document job rejected ({type(exc).__name__})."
            ) from exc
        except ConflictError as exc:
            await db.rollback()
            raise RuntimeError(
                f"Document is temporarily busy ({type(exc).__name__})."
            ) from exc

        if result.processing_status == "failed":
            raise NonRetryableJobError("Document processing failed permanently.")
        if result.indexing_status == "index_failed":
            raise RuntimeError("Document indexing failed and is eligible for retry.")


async def handle_document_ingest(ctx: JobContext) -> None:
    """Process and index an existing stored KnowledgeDocument for the job's organization.

    NOTE: Expects `ctx.resource_id` to reference a persisted KnowledgeDocument whose
    file is already stored under DOCUMENT_STORAGE_DIR and whose processing_status is
    not currently 'processing'.
    """
    await _run_document_pipeline(ctx)


async def handle_document_reindex(ctx: JobContext) -> None:
    """Re-extract, re-chunk, and atomically re-index an existing KnowledgeDocument."""
    await _run_document_pipeline(ctx)


async def handle_agent_execution(ctx: JobContext) -> None:
    """Execute a persisted AgentExecution owned by the job's organization."""
    async with ctx.session_factory() as db:
        execution = await agent_execution_repository.get_by_id(db, ctx.resource_id)
        if execution is None or execution.organization_id != ctx.organization_id:
            raise NonRetryableJobError(
                "Agent execution not found for job organization."
            )

        if execution.status == "failed":
            raise NonRetryableJobError("Agent execution is already in failed state.")
        if execution.status in _AGENT_TERMINAL_OR_PAUSED:
            logger.info(
                "Agent execution %s skipped by job %s (status=%s)",
                execution.id,
                ctx.job_id,
                execution.status,
            )
            return

        if ctx.cancel_event.is_set():
            logger.info(
                "Skipping agent_execution job %s before execution (cancelled or lease lost)",
                ctx.job_id,
            )
            return

        # Materialize scalar IDs from trusted DB row (never from payload)
        exec_id = execution.id
        org_id = execution.organization_id
        agent_id = execution.agent_id
        actor_id = execution.triggered_by_user_id

        # Release any read transaction before invoking runner/external LLM calls
        await db.commit()

        result = await agent_execution_service.run_existing_execution(
            db,
            execution_id=exec_id,
            organization_id=org_id,
            agent_id=agent_id,
            actor_id=actor_id,
            llm_gateway=ctx.llm_gateway,
            embedding_gateway=ctx.embedding_gateway,
        )
        if result is not None and result.status == "failed":
            raise NonRetryableJobError("Agent execution failed.")


async def handle_workflow_execution(ctx: JobContext) -> None:
    """Execute or safely resume a persisted WorkflowExecution owned by the job's organization."""
    async with ctx.session_factory() as db:
        execution = await workflow_repository.get_execution_by_id(db, ctx.resource_id)
        if execution is None:
            raise NonRetryableJobError(
                "Workflow execution not found for job organization."
            )

        workflow = await workflow_repository.get_by_id(
            db, execution.workflow_id, with_relations=True
        )
        if workflow is None or workflow.organization_id != ctx.organization_id:
            raise NonRetryableJobError(
                "Workflow execution not found for job organization."
            )

        if execution.status == "failed":
            raise NonRetryableJobError("Workflow execution is already in failed state.")
        if execution.status in _WORKFLOW_TERMINAL_OR_PAUSED:
            logger.info(
                "Workflow execution %s skipped by job %s (status=%s)",
                execution.id,
                ctx.job_id,
                execution.status,
            )
            return

        if ctx.cancel_event.is_set():
            logger.info(
                "Skipping workflow_execution job %s before execution (cancelled or lease lost)",
                ctx.job_id,
            )
            return

        exec_id = execution.id
        await db.commit()

        try:
            result = await workflow_service.execute_existing_workflow_run(
                db,
                execution_id=exec_id,
                organization_id=ctx.organization_id,
                llm_gateway=ctx.llm_gateway,
                embedding_gateway=ctx.embedding_gateway,
                cancel_check=ctx.cancel_event.is_set,
            )
        except (NotFoundError, BadRequestError) as exc:
            await db.rollback()
            raise NonRetryableJobError(
                f"Workflow job rejected ({type(exc).__name__})."
            ) from exc

        if result is not None and result.status == "failed":
            raise NonRetryableJobError("Workflow execution failed.")
