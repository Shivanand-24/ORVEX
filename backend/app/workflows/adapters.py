from typing import Any, Dict, Protocol, runtime_checkable
from uuid import UUID
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import NotFoundError
from app.embeddings import EmbeddingGateway
from app.execution.knowledge_provider import RAGKnowledgeProvider
from app.llm import LLMGateway
from app.repositories.knowledge_source_repository import knowledge_source_repository
from app.schemas.agent_execution import AgentExecutionCreate
from app.services.agent_execution_service import agent_execution_service
from app.workflows.actions import default_action_registry
from app.workflows.conditions import evaluate_condition_expression

VALID_ACTIONS = set(default_action_registry.list_actions())


@runtime_checkable
class AgentExecutionAdapter(Protocol):
    """Orchestration contract for executing AI Agent steps."""

    async def execute_agent_step(
        self,
        db: AsyncSession,
        agent_id: UUID,
        prompt: str,
        organization_id: UUID,
        workflow_execution_id: UUID,
        step_id: UUID,
        triggered_by_user_id: UUID | None = None,
        llm_gateway: LLMGateway | None = None,
        embedding_gateway: EmbeddingGateway | None = None,
    ) -> Dict[str, Any]:
        ...


@runtime_checkable
class KnowledgeRetrievalAdapter(Protocol):
    """Orchestration contract for executing Knowledge Retrieval steps."""

    async def execute_retrieval_step(
        self,
        db: AsyncSession,
        source_id: UUID,
        query: str,
        organization_id: UUID,
        embedding_gateway: EmbeddingGateway | None = None,
        limit: int = 5,
    ) -> Dict[str, Any]:
        ...


@runtime_checkable
class ActionExecutionAdapter(Protocol):
    """Orchestration contract for executing Action steps."""

    async def execute_action_step(
        self,
        action_name: str,
        config: Dict[str, Any],
        organization_id: UUID,
        context: Dict[str, Any] | None = None,
    ) -> Dict[str, Any]:
        ...


@runtime_checkable
class ConditionEvaluationAdapter(Protocol):
    """Orchestration contract for evaluating branching Condition steps."""

    def evaluate_condition(
        self,
        condition_expression: str,
        context: Dict[str, Any],
    ) -> bool:
        ...


# ==========================================
# Real Default Implementations (Phase 7.3)
# ==========================================


class DefaultAgentExecutionAdapter:
    """Delegates workflow AI Agent steps to the real AgentExecutionService + AgentRunner."""

    async def execute_agent_step(
        self,
        db: AsyncSession,
        agent_id: UUID,
        prompt: str,
        organization_id: UUID,
        workflow_execution_id: UUID,
        step_id: UUID,
        triggered_by_user_id: UUID | None = None,
        llm_gateway: LLMGateway | None = None,
        embedding_gateway: EmbeddingGateway | None = None,
    ) -> Dict[str, Any]:
        create_schema = AgentExecutionCreate(
            organization_id=organization_id,
            triggered_by_user_id=triggered_by_user_id,
            source="workflow_step",
            source_reference_id=workflow_execution_id,
            input_prompt=prompt,
        )
        agent_exec = await agent_execution_service.create_execution(
            db=db,
            agent_id=agent_id,
            schema=create_schema,
            run_immediately=True,
            llm_gateway=llm_gateway,
            embedding_gateway=embedding_gateway,
        )
        return {
            "agent_id": str(agent_id),
            "agent_execution_id": str(agent_exec.id),
            "status": agent_exec.status,
            "output_result": agent_exec.output_result,
            "error_message": agent_exec.error_message,
            "tokens_used": int(agent_exec.tokens_used or 0),
            "latency_ms": int(agent_exec.latency_ms or 0),
        }


class DefaultKnowledgeRetrievalAdapter:
    """Performs real tenant-scoped retrieval through RAGKnowledgeProvider."""

    async def execute_retrieval_step(
        self,
        db: AsyncSession,
        source_id: UUID,
        query: str,
        organization_id: UUID,
        embedding_gateway: EmbeddingGateway | None = None,
        limit: int = 5,
    ) -> Dict[str, Any]:
        source = await knowledge_source_repository.get_by_id(db, source_id)
        if not source or source.organization_id != organization_id:
            raise NotFoundError(f"Knowledge Source '{source_id}' not found in this organization.")

        provider = RAGKnowledgeProvider(session=db, gateway=embedding_gateway)
        result = await provider.retrieve_structured(
            organization_id=organization_id,
            source_ids=[source.id],
            query=query,
            limit=limit,
        )
        if result.degraded:
            return {
                "source_id": str(source.id),
                "source_name": source.name,
                "query": result.query,
                "status": "failed",
                "degraded": True,
                "citations_found": 0,
                "items": [],
                "summary": "Knowledge retrieval failed due to provider unavailability.",
            }

        items = [
            {
                "chunk_id": str(item.chunk_id),
                "document_id": str(item.document_id),
                "document_name": item.document_name,
                "source_id": str(item.source_id),
                "source_name": item.source_name,
                "score": float(item.score),
                "snippet": item.snippet,
            }
            for item in result.items
        ]
        summary = (
            f"Retrieved {result.total_items} relevant chunk(s) from '{source.name}'."
            if result.total_items > 0
            else f"No relevant chunks found in '{source.name}'."
        )
        return {
            "source_id": str(source.id),
            "source_name": source.name,
            "query": result.query,
            "status": "completed",
            "degraded": False,
            "citations_found": result.total_items,
            "items": items,
            "summary": summary,
        }


class DefaultActionExecutionAdapter:
    """Executes only explicitly registered, safe workflow actions."""

    async def execute_action_step(
        self,
        action_name: str,
        config: Dict[str, Any],
        organization_id: UUID,
        context: Dict[str, Any] | None = None,
    ) -> Dict[str, Any]:
        return await default_action_registry.execute(
            action_name,
            config,
            organization_id=organization_id,
            context=context,
        )


class DefaultConditionEvaluationAdapter:
    """Evaluates workflow branching conditions using the safe AST evaluator."""

    def evaluate_condition(
        self,
        condition_expression: str,
        context: Dict[str, Any],
    ) -> bool:
        return evaluate_condition_expression(condition_expression, context)


default_agent_adapter = DefaultAgentExecutionAdapter()
default_knowledge_adapter = DefaultKnowledgeRetrievalAdapter()
default_action_adapter = DefaultActionExecutionAdapter()
default_condition_adapter = DefaultConditionEvaluationAdapter()
