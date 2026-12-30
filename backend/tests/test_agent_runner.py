import asyncio
import json
import uuid
from datetime import datetime, timezone
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.errors import NotFoundError
from app.embeddings.errors import EmbeddingProviderError
from app.embeddings.gateway import EmbeddingGateway
from app.embeddings.interfaces import BaseEmbeddingProvider
from app.embeddings.providers.mock import MockEmbeddingProvider
from app.embeddings.schemas import EmbeddingRequest
from app.execution.knowledge_provider import RAGKnowledgeProvider
from app.execution.limits import ExecutionLimits
from app.execution.runner import AgentRunner
from app.execution.tool_registry import DefaultToolRegistry
from app.llm.errors import ProviderUnavailableError
from app.llm.gateway import LLMGateway
from app.llm.interfaces import BaseLLMProvider
from app.llm.schemas import LLMRequest, LLMResponse, LLMUsage, ProviderMetadata
from app.models import (
    Agent,
    AgentExecution,
    AgentKnowledgeSource,
    AgentTool,
    KnowledgeDocument,
    KnowledgeSource,
    Organization,
    OrganizationMembership,
    User,
)
from app.rag.vector_store import pg_vector_repository
from app.repositories.agent_execution_repository import agent_execution_repository
from app.repositories.agent_execution_step_repository import agent_execution_step_repository


class _ScriptedLLMProvider(BaseLLMProvider):
    """Deterministic scripted LLM provider returning queued responses or raising errors."""

    def __init__(self, responses: list[Any], *, delay_seconds: float = 0.0) -> None:
        self._responses = list(responses)
        self._delay_seconds = delay_seconds
        self.calls: list[LLMRequest] = []

    async def generate(self, request: LLMRequest) -> LLMResponse:
        self.calls.append(request)
        if self._delay_seconds > 0:
            await asyncio.sleep(self._delay_seconds)
        if not self._responses:
            raise AssertionError("ScriptedLLMProvider received unexpected extra call.")
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def get_metadata(self) -> ProviderMetadata:
        return ProviderMetadata(name="mock", default_model="scripted-mock", supported_models=["scripted-mock"])


def _llm_resp(content: str, *, tokens: int = 100, latency_ms: int = 50) -> LLMResponse:
    half = tokens // 2
    return LLMResponse(
        content=content,
        model="scripted-mock",
        provider="mock",
        usage=LLMUsage(input_tokens=half, output_tokens=tokens - half, total_tokens=tokens),
        finish_reason="stop",
        latency_ms=latency_ms,
    )


class _FailingEmbeddingProvider(BaseEmbeddingProvider):
    async def embed(self, request):
        raise EmbeddingProviderError(detail="Embedding unavailable.", internal_error="hidden")

    async def embed_batch(self, request):
        raise EmbeddingProviderError(detail="Embedding unavailable.", internal_error="hidden")


def _make_gateway(provider: BaseLLMProvider) -> LLMGateway:
    return LLMGateway(
        provider=provider,
        settings=Settings(_env_file=None, LLM_PROVIDER="mock", LLM_MODEL="scripted-mock"),
    )


def _mock_emb_gateway() -> EmbeddingGateway:
    return EmbeddingGateway(
        provider=MockEmbeddingProvider(default_model="mock-embedding", default_dimensions=384),
        settings=Settings(_env_file=None, EMBEDDING_PROVIDER="mock", EMBEDDING_DIMENSIONS=384),
    )


async def _seed_agent_env(
    db: AsyncSession,
    *,
    slug: str,
    require_approval: bool = False,
    status: str = "running",
    tools: list[str] | None = None,
    attach_source: bool = True,
):
    org1 = Organization(name=f"Runner Org {slug}", slug=f"r-{slug}")
    org2 = Organization(name=f"Foreign Org {slug}", slug=f"f-{slug}")
    user = User(email=f"runner-{slug}@example.com", full_name="Runner User", is_active=True)
    db.add_all([org1, org2, user])
    await db.flush()

    db.add(OrganizationMembership(organization_id=org1.id, user_id=user.id, role="admin"))

    ks1 = KnowledgeSource(organization_id=org1.id, name="Org1 Docs", description="Internal")
    ks2 = KnowledgeSource(organization_id=org2.id, name="Org2 Secret", description="Foreign")
    db.add_all([ks1, ks2])
    await db.flush()

    doc1 = KnowledgeDocument(
        organization_id=org1.id,
        source_id=ks1.id,
        name="handbook.txt",
        file_type="TXT",
        storage_path="storage://handbook.txt",
        size_bytes=120,
        processing_status="processed",
        indexing_status="indexed",
    )
    doc2 = KnowledgeDocument(
        organization_id=org2.id,
        source_id=ks2.id,
        name="secret.txt",
        file_type="TXT",
        storage_path="storage://secret.txt",
        size_bytes=120,
        processing_status="processed",
        indexing_status="indexed",
    )
    db.add_all([doc1, doc2])
    await db.flush()

    emb_gw = _mock_emb_gateway()
    vec = (await emb_gw.embed(EmbeddingRequest(input="expense reimbursement"))).embedding
    await pg_vector_repository.insert_embedding(
        session=db,
        organization_id=org1.id,
        knowledge_document_id=doc1.id,
        chunk_id=uuid.uuid4(),
        embedding=vec,
        chunk_metadata={
            "content": "Expenses under $100 are auto-approved within 5 business days.",
            "source_id": str(ks1.id),
        },
    )
    await pg_vector_repository.insert_embedding(
        session=db,
        organization_id=org2.id,
        knowledge_document_id=doc2.id,
        chunk_id=uuid.uuid4(),
        embedding=vec,
        chunk_metadata={
            "content": "FOREIGN TENANT SECRET DATA.",
            "source_id": str(ks2.id),
        },
    )

    agent = Agent(
        organization_id=org1.id,
        created_by_user_id=user.id,
        name="Ops Agent",
        description="Handles ops questions.",
        domain="Operations",
        status="Active",
        system_instructions="Answer concisely using only verified organization data.",
        require_approval=require_approval,
    )
    db.add(agent)
    await db.flush()

    if attach_source:
        db.add(AgentKnowledgeSource(agent_id=agent.id, source_id=ks1.id))
    for t in tools or []:
        db.add(AgentTool(agent_id=agent.id, tool_name=t))

    execution = AgentExecution(
        organization_id=org1.id,
        agent_id=agent.id,
        triggered_by_user_id=user.id,
        source="direct_api",
        input_prompt="What is the expense reimbursement rule?",
        status="waiting_for_approval" if require_approval else status,
        require_approval=require_approval,
        started_at=datetime.now(timezone.utc),
    )
    db.add(execution)
    await db.commit()
    await db.refresh(execution)
    return org1, org2, ks1, ks2, agent, execution, emb_gw


@pytest.mark.anyio
async def test_llm_only_execution_completes_with_steps_and_metrics(db_session: AsyncSession) -> None:
    org1, _, _, _, _, execution, emb_gw = await _seed_agent_env(db_session, slug="llm-only", attach_source=False)
    scripted = _ScriptedLLMProvider([
        _llm_resp('{"type": "final_answer", "content": "Done safely."}', tokens=120, latency_ms=45)
    ])
    runner = AgentRunner(
        llm_gateway=_make_gateway(scripted),
        knowledge_provider=RAGKnowledgeProvider(db_session, gateway=emb_gw, similarity_threshold=0.0),
    )

    result = await runner.run(db_session, execution_id=execution.id, organization_id=org1.id)
    assert result.status == "completed"
    assert result.output_result == "Done safely."
    assert result.tokens_used == 120
    assert result.latency_ms == 45
    assert result.completed_at is not None
    assert result.heartbeat_at is not None

    steps = await agent_execution_step_repository.list_by_execution(db_session, execution.id, org1.id)
    assert [s.step_type for s in steps] == ["llm_reasoning", "final_answer"]
    assert steps[0].tokens_used == 120


@pytest.mark.anyio
async def test_llm_tool_llm_execution_uses_unified_rag_provider(db_session: AsyncSession) -> None:
    org1, _, _, _, _, execution, emb_gw = await _seed_agent_env(
        db_session, slug="tool-loop", tools=["knowledge_search"]
    )
    scripted = _ScriptedLLMProvider([
        _llm_resp(
            json.dumps({
                "type": "tool_call",
                "tool_name": "knowledge_search",
                "arguments": {"query": "expense reimbursement", "top_k": 3},
            }),
            tokens=80,
            latency_ms=30,
        ),
        _llm_resp(
            json.dumps({
                "type": "final_answer",
                "content": "Expenses under $100 are auto-approved within 5 business days.",
            }),
            tokens=140,
            latency_ms=55,
        ),
    ])
    runner = AgentRunner(
        llm_gateway=_make_gateway(scripted),
        knowledge_provider=RAGKnowledgeProvider(db_session, gateway=emb_gw, similarity_threshold=0.0),
    )

    result = await runner.run(db_session, execution_id=execution.id, organization_id=org1.id)
    assert result.status == "completed"
    assert result.tokens_used == 220
    assert result.latency_ms == 85
    assert "auto-approved" in (result.output_result or "")
    assert "FOREIGN TENANT SECRET" not in str(scripted.calls[1].messages)

    steps = await agent_execution_step_repository.list_by_execution(db_session, execution.id, org1.id)
    assert [s.step_type for s in steps] == [
        "knowledge_retrieval",
        "llm_reasoning",
        "tool_call",
        "llm_reasoning",
        "final_answer",
    ]
    assert steps[2].tool_name == "knowledge_search"
    assert steps[2].status == "completed"


@pytest.mark.anyio
async def test_unknown_unauthorized_and_invalid_args_rejected_safely(db_session: AsyncSession) -> None:
    org1, org2, _, _, _, execution, emb_gw = await _seed_agent_env(
        db_session, slug="bad-tools", tools=["knowledge_search", "Legacy Unregistered"], attach_source=False
    )
    scripted = _ScriptedLLMProvider([
        _llm_resp('{"type": "tool_call", "tool_name": "Legacy Unregistered", "arguments": {}}', tokens=50),
        _llm_resp('{"type": "tool_call", "tool_name": "list_knowledge_sources", "arguments": {}}', tokens=50),
        _llm_resp(
            json.dumps({
                "type": "tool_call",
                "tool_name": "knowledge_search",
                "arguments": {"query": "test", "organization_id": str(org2.id)},
            }),
            tokens=50,
        ),
        _llm_resp('{"type": "final_answer", "content": "Recovered gracefully."}', tokens=60),
    ])
    runner = AgentRunner(
        llm_gateway=_make_gateway(scripted),
        knowledge_provider=RAGKnowledgeProvider(db_session, gateway=emb_gw, similarity_threshold=0.0),
    )

    result = await runner.run(db_session, execution_id=execution.id, organization_id=org1.id)
    assert result.status == "completed"
    assert result.output_result == "Recovered gracefully."

    steps = await agent_execution_step_repository.list_by_execution(db_session, execution.id, org1.id)
    tool_steps = [s for s in steps if s.step_type == "tool_call"]
    assert len(tool_steps) == 3
    assert all(s.status == "failed" for s in tool_steps)


@pytest.mark.anyio
async def test_token_budget_exceeded_blocks_tool_execution(db_session: AsyncSession) -> None:
    org1, _, _, _, _, execution, emb_gw = await _seed_agent_env(
        db_session, slug="token-cap", tools=["knowledge_search"], attach_source=False
    )
    scripted = _ScriptedLLMProvider([
        _llm_resp(
            '{"type": "tool_call", "tool_name": "knowledge_search", "arguments": {"query": "secret"}}',
            tokens=500,
        )
    ])
    runner = AgentRunner(
        llm_gateway=_make_gateway(scripted),
        knowledge_provider=RAGKnowledgeProvider(db_session, gateway=emb_gw),
        limits=ExecutionLimits(max_total_tokens=200),
    )

    result = await runner.run(db_session, execution_id=execution.id, organization_id=org1.id)
    assert result.status == "failed"
    assert result.tokens_used == 500
    assert "token budget" in (result.error_message or "").lower()

    steps = await agent_execution_step_repository.list_by_execution(db_session, execution.id, org1.id)
    assert [s.step_type for s in steps] == ["llm_reasoning"]


@pytest.mark.anyio
async def test_step_limit_and_timeout_fail_safely(db_session: AsyncSession) -> None:
    org1, _, _, _, _, exec_steps, emb_gw = await _seed_agent_env(
        db_session, slug="step-cap", tools=["list_knowledge_sources"], attach_source=False
    )
    scripted_loop = _ScriptedLLMProvider([
        _llm_resp('{"type": "tool_call", "tool_name": "list_knowledge_sources", "arguments": {}}', tokens=10),
        _llm_resp('{"type": "tool_call", "tool_name": "list_knowledge_sources", "arguments": {}}', tokens=10),
    ])
    runner_steps = AgentRunner(
        llm_gateway=_make_gateway(scripted_loop),
        knowledge_provider=RAGKnowledgeProvider(db_session, gateway=emb_gw),
        limits=ExecutionLimits(max_steps=2),
    )
    res_steps = await runner_steps.run(db_session, execution_id=exec_steps.id, organization_id=org1.id)
    assert res_steps.status == "failed"
    assert "steps" in (res_steps.error_message or "").lower()

    org_t, _, _, _, _, exec_timeout, emb_gw_t = await _seed_agent_env(
        db_session, slug="timeout-cap", attach_source=False
    )
    slow_llm = _ScriptedLLMProvider(
        [_llm_resp('{"type": "final_answer", "content": "Too late"}', tokens=10)],
        delay_seconds=0.3,
    )
    runner_timeout = AgentRunner(
        llm_gateway=_make_gateway(slow_llm),
        knowledge_provider=RAGKnowledgeProvider(db_session, gateway=emb_gw_t),
        limits=ExecutionLimits(timeout_seconds=0.05),
    )
    res_timeout = await runner_timeout.run(db_session, execution_id=exec_timeout.id, organization_id=org_t.id)
    assert res_timeout.status == "failed"
    assert "duration" in (res_timeout.error_message or "").lower()


@pytest.mark.anyio
async def test_knowledge_degraded_and_llm_failure_handled_safely(db_session: AsyncSession) -> None:
    org1, _, _, _, _, exec_rag, _ = await _seed_agent_env(db_session, slug="rag-fail")
    org1_id = org1.id
    exec_rag_id = exec_rag.id
    failing_emb = EmbeddingGateway(
        provider=_FailingEmbeddingProvider(),
        settings=Settings(_env_file=None, EMBEDDING_PROVIDER="mock", EMBEDDING_DIMENSIONS=384),
    )
    scripted_ok = _ScriptedLLMProvider([
        _llm_resp('{"type": "final_answer", "content": "No knowledge available right now."}', tokens=50)
    ])
    runner_rag = AgentRunner(
        llm_gateway=_make_gateway(scripted_ok),
        knowledge_provider=RAGKnowledgeProvider(db_session, gateway=failing_emb),
    )
    res_rag = await runner_rag.run(db_session, execution_id=exec_rag_id, organization_id=org1_id)
    assert res_rag.status == "completed"
    steps_rag = await agent_execution_step_repository.list_by_execution(db_session, exec_rag_id, org1_id)
    assert steps_rag[0].step_type == "knowledge_retrieval"
    assert steps_rag[0].status == "failed"

    org_llm, _, _, _, _, exec_llm, emb_gw = await _seed_agent_env(db_session, slug="llm-fail", attach_source=False)
    failing_llm = _ScriptedLLMProvider([
        ProviderUnavailableError(detail="Upstream down", internal_error="secret-key")
    ])
    runner_llm = AgentRunner(
        llm_gateway=_make_gateway(failing_llm),
        knowledge_provider=RAGKnowledgeProvider(db_session, gateway=emb_gw),
    )
    res_llm = await runner_llm.run(db_session, execution_id=exec_llm.id, organization_id=org_llm.id)
    assert res_llm.status == "failed"
    assert "secret-key" not in (res_llm.error_message or "")


@pytest.mark.anyio
async def test_cancellation_approval_boundary_and_tenant_isolation(db_session: AsyncSession) -> None:
    # 1. Approval-required makes ZERO LLM calls
    org_a, org_b, _, _, _, exec_approve, emb_gw = await _seed_agent_env(
        db_session, slug="approval", require_approval=True, attach_source=False
    )
    llm_unused = _ScriptedLLMProvider([])
    runner_a = AgentRunner(
        llm_gateway=_make_gateway(llm_unused),
        knowledge_provider=RAGKnowledgeProvider(db_session, gateway=emb_gw),
    )
    res_a = await runner_a.run(db_session, execution_id=exec_approve.id, organization_id=org_a.id)
    assert res_a.status == "waiting_for_approval"
    assert llm_unused.calls == []

    # 2. Cross-tenant run raises NotFoundError
    with pytest.raises(NotFoundError):
        await runner_a.run(db_session, execution_id=exec_approve.id, organization_id=org_b.id)

    # 3. Cancelled mid-execution is never overwritten by late completion
    org_c, _, _, _, _, exec_cancel, emb_gw_c = await _seed_agent_env(
        db_session, slug="cancel", attach_source=False
    )

    class _CancellingLLM(BaseLLMProvider):
        async def generate(self, request: LLMRequest) -> LLMResponse:
            await agent_execution_repository.atomic_transition(
                db_session,
                execution_id=exec_cancel.id,
                organization_id=org_c.id,
                expected_statuses=("running",),
                target_status="cancelled",
                error_message="Cancelled concurrently",
                completed_at=datetime.now(timezone.utc),
            )
            await db_session.commit()
            return _llm_resp('{"type": "final_answer", "content": "Late answer"}', tokens=40)

        def get_metadata(self) -> ProviderMetadata:
            return ProviderMetadata(name="mock", default_model="cancel-mock", supported_models=["cancel-mock"])

    runner_c = AgentRunner(
        llm_gateway=_make_gateway(_CancellingLLM()),
        knowledge_provider=RAGKnowledgeProvider(db_session, gateway=emb_gw_c),
    )
    res_c = await runner_c.run(db_session, execution_id=exec_cancel.id, organization_id=org_c.id)
    assert res_c.status == "cancelled"
    assert res_c.output_result is None
    cancel_steps = await agent_execution_step_repository.list_by_execution(db_session, exec_cancel.id, org_c.id)
    assert cancel_steps == []
