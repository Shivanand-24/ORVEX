import uuid
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, settings
from app.core.errors import BadRequestError
from app.embeddings import EmbeddingGateway, get_embedding_gateway
from app.embeddings.providers.mock import MockEmbeddingProvider
from app.embeddings.schemas import EmbeddingRequest
from app.llm import LLMGateway, get_llm_gateway
from app.llm.errors import ProviderUnavailableError
from app.llm.interfaces import BaseLLMProvider
from app.llm.schemas import LLMRequest, LLMResponse, LLMUsage, ProviderMetadata
from app.main import app
from app.models import (
    AgentExecution,
    AuditLog,
    KnowledgeDocument,
)
from app.rag.vector_store import pg_vector_repository
from app.workflows.actions import WorkflowActionRegistry
from app.workflows.conditions import ConditionEvaluationError, evaluate_condition_expression
from tests.conftest import TEST_AUTH_SECRET, ensure_admin_user_and_headers


class _ScriptedLLM(BaseLLMProvider):
    def __init__(self, responses: list[object]) -> None:
        self._responses = list(responses)
        self.calls: list[LLMRequest] = []

    async def generate(self, request: LLMRequest) -> LLMResponse:
        self.calls.append(request)
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item  # type: ignore[return-value]

    def get_metadata(self) -> ProviderMetadata:
        return ProviderMetadata(name="mock", default_model="wf-mock", supported_models=["wf-mock"])


def _llm_resp(content: str, *, tokens: int = 88, latency_ms: int = 33) -> LLMResponse:
    return LLMResponse(
        content=content,
        model="wf-mock",
        provider="mock",
        usage=LLMUsage(input_tokens=tokens // 2, output_tokens=tokens - tokens // 2, total_tokens=tokens),
        finish_reason="stop",
        latency_ms=latency_ms,
    )


# =========================================================
# 7.3.1 — Safe Condition Evaluator
# =========================================================


def test_condition_evaluator_expressions_and_security() -> None:
    ctx = {
        "last_step": {"status": "completed", "citations_found": 2, "degraded": False},
        "steps": {"s1": {"score": 0.85}},
    }
    assert evaluate_condition_expression("last_step.status == 'completed'", ctx) is True
    assert evaluate_condition_expression("last_step.citations_found > 0 and not last_step.degraded", ctx) is True
    assert evaluate_condition_expression("last_step.citations_found > 5", ctx) is False
    assert evaluate_condition_expression("last_step.status in ['completed', 'ok']", ctx) is True
    assert evaluate_condition_expression("reject", ctx) is False
    assert evaluate_condition_expression("approve", ctx) is True

    # Disallow unsafe constructs & private attributes
    with pytest.raises(ConditionEvaluationError):
        evaluate_condition_expression("__import__('os').system('echo hi')", ctx)
    with pytest.raises(ConditionEvaluationError):
        evaluate_condition_expression("last_step._secret == 'x'", ctx)
    with pytest.raises(ConditionEvaluationError):
        evaluate_condition_expression("", ctx)
    with pytest.raises(ConditionEvaluationError):
        evaluate_condition_expression("a" * 600, ctx)


# =========================================================
# 7.3.2 — Explicit Action Registry
# =========================================================


@pytest.mark.anyio
async def test_action_registry_allowlist_and_sanitized_errors() -> None:
    reg = WorkflowActionRegistry()
    org_id = uuid.uuid4()

    notify_res = await reg.execute("notify", {"message": "Done", "channel": "in_app"}, organization_id=org_id)
    assert notify_res["status"] == "completed"
    assert notify_res["delivery_mode"] == "recorded_only"

    log_res = await reg.execute("log_event", {"message": "Audit ping", "level": "info"}, organization_id=org_id)
    assert log_res["status"] == "completed"

    rec_res = await reg.execute(
        "record_result",
        {"label": "summary"},
        organization_id=org_id,
        context={"last_step": {"output_result": "Real output summary"}},
    )
    assert rec_res["summary"] == "Real output summary"

    with pytest.raises(BadRequestError, match="Unknown or unregistered workflow action"):
        await reg.execute("delete_database", {}, organization_id=org_id)

    with pytest.raises(BadRequestError, match="Invalid arguments") as exc_info:
        await reg.execute(
            "notify",
            {"channel": "SECRET_CHANNEL_VALUE"},
            organization_id=org_id,
        )
    assert "SECRET_CHANNEL_VALUE" not in exc_info.value.detail


# =========================================================
# 7.3.3–7.3.4 — Real Adapters, Approval Resumption & Failure Propagation
# =========================================================


@pytest.fixture
async def setup_wf_env(
    client: TestClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(settings, "AUTH_SECRET_KEY", TEST_AUTH_SECRET)
    admin, headers = await ensure_admin_user_and_headers(
        db_session, email="wf73-admin@example.com", full_name="WF73 Admin"
    )
    client.headers.update(headers)

    org = client.post("/api/v1/organizations", json={"name": "WF73 Org", "slug": "wf73-org"}).json()
    org_id = org["id"]
    ks = client.post(
        "/api/v1/knowledge/sources",
        json={"organization_id": org_id, "name": "Policy KB", "description": "Policies"},
    ).json()
    ks_id = ks["id"]

    # Seed one indexed chunk in Policy KB
    emb_gw = EmbeddingGateway(
        provider=MockEmbeddingProvider(default_model="mock-embedding", default_dimensions=384),
        settings=Settings(_env_file=None, EMBEDDING_PROVIDER="mock", EMBEDDING_DIMENSIONS=384),
    )
    app.dependency_overrides[get_embedding_gateway] = lambda: emb_gw

    doc = KnowledgeDocument(
        organization_id=uuid.UUID(org_id),
        source_id=uuid.UUID(ks_id),
        name="policy.txt",
        file_type="TXT",
        storage_path="storage://wf73.txt",
        size_bytes=100,
        processing_status="processed",
        indexing_status="indexed",
    )
    db_session.add(doc)
    await db_session.flush()
    vec = (await emb_gw.embed(EmbeddingRequest(input="incident escalation"))).embedding
    await pg_vector_repository.insert_embedding(
        session=db_session,
        organization_id=uuid.UUID(org_id),
        knowledge_document_id=doc.id,
        chunk_id=uuid.uuid4(),
        embedding=vec,
        chunk_metadata={
            "content": "Page on-call SRE within 15 minutes for SEV1 incidents.",
            "source_id": ks_id,
        },
    )
    await db_session.commit()

    agent_auto = client.post(
        "/api/v1/agents",
        json={
            "organization_id": org_id,
            "name": "WF Auto Agent",
            "description": "Auto",
            "domain": "Operations",
            "system_instructions": "Answer clearly.",
            "require_approval": False,
        },
    ).json()

    agent_gated = client.post(
        "/api/v1/agents",
        json={
            "organization_id": org_id,
            "name": "WF Gated Agent",
            "description": "Gated",
            "domain": "Security",
            "system_instructions": "Wait for approval.",
            "require_approval": True,
        },
    ).json()

    return {
        "admin": admin,
        "org_id": org_id,
        "ks_id": ks_id,
        "agent_auto_id": agent_auto["id"],
        "agent_gated_id": agent_gated["id"],
    }


@pytest.mark.anyio
async def test_real_knowledge_retrieval_condition_branching_and_agent_execution(
    client: TestClient,
    setup_wf_env,
):
    llm = _ScriptedLLM([
        _llm_resp('{"type": "final_answer", "content": "Real agent output."}', tokens=77, latency_ms=21)
    ])
    app.dependency_overrides[get_llm_gateway] = lambda: LLMGateway(
        provider=llm,
        settings=Settings(_env_file=None, LLM_PROVIDER="mock", LLM_MODEL="wf-mock"),
    )

    org_id = setup_wf_env["org_id"]
    ks_id = setup_wf_env["ks_id"]
    agent_id = setup_wf_env["agent_auto_id"]

    wf = client.post(
        "/api/v1/workflows",
        json={
            "organization_id": org_id,
            "name": "Real KB + Condition + Agent",
            "description": "End-to-end real adapters",
            "status": "Active",
            "trigger_type": "Manual",
            "steps": [
                {"step_id": "t1", "title": "Start", "type": "Trigger", "config": {}, "next_step_ids": ["kb1"]},
                {
                    "step_id": "kb1",
                    "title": "Search Policy",
                    "type": "Knowledge Retrieval",
                    "config": {"knowledge_source_id": ks_id, "query": "incident escalation"},
                    "next_step_ids": ["cond1"],
                },
                {
                    "step_id": "cond1",
                    "title": "Has Chunks",
                    "type": "Condition",
                    "config": {"condition": "last_step.citations_found > 0"},
                    "next_step_ids": ["ag1", "miss1"],
                },
                {
                    "step_id": "ag1",
                    "title": "Run Agent",
                    "type": "AI Agent",
                    "config": {"agent_id": agent_id, "task": "Summarize policy"},
                    "next_step_ids": [],
                },
                {
                    "step_id": "miss1",
                    "title": "Fallback Branch",
                    "type": "Action",
                    "config": {"action_type": "log_event", "message": "No docs"},
                    "next_step_ids": [],
                },
            ],
        },
    ).json()

    exec_res = client.post(f"/api/v1/workflows/{wf['id']}/execute?organization_id={org_id}")
    assert exec_res.status_code == 201
    data = exec_res.json()
    assert data["status"] == "completed"

    by_title = {e["title"]: e for e in data["execution_log"]}
    assert by_title["Search Policy"]["output"]["citations_found"] == 1
    assert "Fallback Branch" not in by_title
    assert by_title["Run Agent"]["output"]["tokens_used"] == 77
    assert by_title["Run Agent"]["output"]["latency_ms"] == 21
    assert by_title["Run Agent"]["output"]["output_result"] == "Real agent output."


@pytest.mark.anyio
async def test_gated_agent_pauses_workflow_and_resumes_on_approval(
    client: TestClient,
    setup_wf_env,
):
    llm = _ScriptedLLM([
        _llm_resp('{"type": "final_answer", "content": "Approved agent ran."}', tokens=64, latency_ms=19)
    ])
    app.dependency_overrides[get_llm_gateway] = lambda: LLMGateway(
        provider=llm,
        settings=Settings(_env_file=None, LLM_PROVIDER="mock", LLM_MODEL="wf-mock"),
    )

    org_id = setup_wf_env["org_id"]
    wf = client.post(
        "/api/v1/workflows",
        json={
            "organization_id": org_id,
            "name": "Gated Agent WF",
            "description": "Pauses for child agent approval",
            "status": "Active",
            "trigger_type": "Manual",
            "steps": [
                {"step_id": "t1", "title": "Start", "type": "Trigger", "config": {}, "next_step_ids": ["ag_gate"]},
                {
                    "step_id": "ag_gate",
                    "title": "Gated Step",
                    "type": "AI Agent",
                    "config": {"agent_id": setup_wf_env["agent_gated_id"], "task": "Perform check"},
                    "next_step_ids": ["act1"],
                },
                {
                    "step_id": "act1",
                    "title": "Notify After",
                    "type": "Action",
                    "config": {"action_type": "notify", "message": "Done"},
                    "next_step_ids": [],
                },
            ],
        },
    ).json()

    exec_res = client.post(f"/api/v1/workflows/{wf['id']}/execute?organization_id={org_id}")
    assert exec_res.status_code == 201
    assert exec_res.json()["status"] == "waiting_approval"
    assert llm.calls == []
    wf_exec_id = exec_res.json()["id"]

    approve_res = client.post(
        f"/api/v1/workflows/executions/{wf_exec_id}/approve?organization_id={org_id}",
        json={"user_id": str(setup_wf_env["admin"].id)},
    )
    assert approve_res.status_code == 200
    assert approve_res.json()["status"] == "completed"
    assert len(llm.calls) == 1
    titles = [e["title"] for e in approve_res.json()["execution_log"]]
    assert "Notify After" in titles


@pytest.mark.anyio
async def test_failed_agent_and_unknown_action_fail_workflow_honestly(
    client: TestClient,
    db_session: AsyncSession,
    setup_wf_env,
):
    org_id = setup_wf_env["org_id"]

    # 1. Unknown action fails workflow honestly (never silent completed)
    wf_bad_action = client.post(
        "/api/v1/workflows",
        json={
            "organization_id": org_id,
            "name": "Bad Action WF",
            "description": "Reject unknown action",
            "status": "Active",
            "trigger_type": "Manual",
            "steps": [
                {"step_id": "t_bad_action", "title": "Start", "type": "Trigger", "config": {}, "next_step_ids": ["a_bad"]},
                {"step_id": "a_bad", "title": "Evil", "type": "Action", "config": {"action_type": "rm_rf"}, "next_step_ids": []},
            ],
        },
    ).json()
    res_action = client.post(f"/api/v1/workflows/{wf_bad_action['id']}/execute?organization_id={org_id}")
    assert res_action.status_code == 201
    assert res_action.json()["status"] == "failed"

    # 2. Failing agent step fails parent workflow with sanitized error & audit event
    llm_fail = _ScriptedLLM([
        ProviderUnavailableError(detail="Down", internal_error="LEAKED_SECRET_999")
    ])
    app.dependency_overrides[get_llm_gateway] = lambda: LLMGateway(
        provider=llm_fail,
        settings=Settings(_env_file=None, LLM_PROVIDER="mock", LLM_MODEL="wf-mock"),
    )
    wf_fail_agent = client.post(
        "/api/v1/workflows",
        json={
            "organization_id": org_id,
            "name": "Fail Agent WF",
            "description": "Propagates agent failure",
            "status": "Active",
            "trigger_type": "Manual",
            "steps": [
                {"step_id": "t_fail_agent", "title": "Start", "type": "Trigger", "config": {}, "next_step_ids": ["ag_fail"]},
                {
                    "step_id": "ag_fail",
                    "title": "Failing Agent",
                    "type": "AI Agent",
                    "config": {"agent_id": setup_wf_env["agent_auto_id"], "task": "Boom"},
                    "next_step_ids": [],
                },
            ],
        },
    ).json()
    res_fail = client.post(f"/api/v1/workflows/{wf_fail_agent['id']}/execute?organization_id={org_id}")
    assert res_fail.status_code == 201
    assert res_fail.json()["status"] == "failed"
    assert "LEAKED_SECRET_999" not in res_fail.text

    logs = (
        await db_session.execute(
            select(AuditLog).where(
                AuditLog.resource_id == uuid.UUID(res_fail.json()["id"]),
                AuditLog.action == "workflow.execution.failed",
            )
        )
    ).scalars().all()
    assert len(logs) == 1


@pytest.mark.anyio
async def test_workflow_cancel_during_agent_step_is_never_overwritten(
    client: TestClient,
    db_session: AsyncSession,
    setup_wf_env,
):
    from sqlalchemy import update
    from app.models.workflow import WorkflowExecution

    org_id = setup_wf_env["org_id"]
    wf = client.post(
        "/api/v1/workflows",
        json={
            "organization_id": org_id,
            "name": "Cancel Race WF",
            "description": "Cancel during child agent call",
            "status": "Active",
            "trigger_type": "Manual",
            "steps": [
                {"step_id": "t_cancel_race", "title": "Start", "type": "Trigger", "config": {}, "next_step_ids": ["ag_cancel"]},
                {
                    "step_id": "ag_cancel",
                    "title": "Slow Agent",
                    "type": "AI Agent",
                    "config": {"agent_id": setup_wf_env["agent_auto_id"], "task": "Run slowly"},
                    "next_step_ids": ["act_after_cancel"],
                },
                {
                    "step_id": "act_after_cancel",
                    "title": "Should Never Run",
                    "type": "Action",
                    "config": {"action_type": "notify", "message": "Oops"},
                    "next_step_ids": [],
                },
            ],
        },
    ).json()

    class _CancellingWorkflowLLM(BaseLLMProvider):
        async def generate(self, request: LLMRequest) -> LLMResponse:
            await db_session.execute(
                update(WorkflowExecution)
                .where(WorkflowExecution.workflow_id == uuid.UUID(wf["id"]))
                .values(status="cancelled")
            )
            await db_session.commit()
            return _llm_resp('{"type": "final_answer", "content": "Late answer"}', tokens=30, latency_ms=10)

        def get_metadata(self) -> ProviderMetadata:
            return ProviderMetadata(name="mock", default_model="cancel-wf", supported_models=["cancel-wf"])

    app.dependency_overrides[get_llm_gateway] = lambda: LLMGateway(
        provider=_CancellingWorkflowLLM(),
        settings=Settings(_env_file=None, LLM_PROVIDER="mock", LLM_MODEL="cancel-wf"),
    )

    exec_res = client.post(f"/api/v1/workflows/{wf['id']}/execute?organization_id={org_id}")
    assert exec_res.status_code == 201
    data = exec_res.json()
    assert data["status"] == "cancelled"
    titles = [e["title"] for e in data["execution_log"]]
    assert "Should Never Run" not in titles


@pytest.mark.anyio
async def test_child_agent_approval_exception_marks_parent_workflow_failed(
    client: TestClient,
    db_session: AsyncSession,
    setup_wf_env,
):
    org_id = setup_wf_env["org_id"]
    wf = client.post(
        "/api/v1/workflows",
        json={
            "organization_id": org_id,
            "name": "Child Approval Error WF",
            "description": "Child cancelled before parent approval",
            "status": "Active",
            "trigger_type": "Manual",
            "steps": [
                {"step_id": "t_child_err", "title": "Start", "type": "Trigger", "config": {}, "next_step_ids": ["ag_child_err"]},
                {
                    "step_id": "ag_child_err",
                    "title": "Gated Child",
                    "type": "AI Agent",
                    "config": {"agent_id": setup_wf_env["agent_gated_id"], "task": "Run check"},
                    "next_step_ids": ["act_child_err"],
                },
                {
                    "step_id": "act_child_err",
                    "title": "Downstream Action",
                    "type": "Action",
                    "config": {"action_type": "notify", "message": "After"},
                    "next_step_ids": [],
                },
            ],
        },
    ).json()

    exec_res = client.post(f"/api/v1/workflows/{wf['id']}/execute?organization_id={org_id}")
    assert exec_res.status_code == 201
    assert exec_res.json()["status"] == "waiting_approval"
    wf_exec_id = exec_res.json()["id"]
    paused = next(e for e in exec_res.json()["execution_log"] if e.get("child_agent_execution_id"))
    child_exec_id = paused["child_agent_execution_id"]

    # Cancel the child agent execution independently before approving the parent workflow
    cancel_child = client.post(
        f"/api/v1/executions/{child_exec_id}/cancel?organization_id={org_id}",
        json={"reason": "Cancelled externally"},
    )
    assert cancel_child.status_code == 200

    # Approving parent workflow must NOT leave it stuck in 'running' — must fail cleanly
    approve_res = client.post(
        f"/api/v1/workflows/executions/{wf_exec_id}/approve?organization_id={org_id}",
        json={"user_id": str(setup_wf_env["admin"].id)},
    )
    assert approve_res.status_code == 200
    assert approve_res.json()["status"] == "failed"
    titles = [e["title"] for e in approve_res.json()["execution_log"]]
    assert "Downstream Action" not in titles

