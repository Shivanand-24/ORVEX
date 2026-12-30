import uuid
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, settings
from app.core.jwt import create_access_token
from app.embeddings import EmbeddingGateway, get_embedding_gateway
from app.embeddings.providers.mock import MockEmbeddingProvider
from app.llm import LLMGateway, get_llm_gateway
from app.llm.errors import ProviderUnavailableError
from app.llm.interfaces import BaseLLMProvider
from app.llm.schemas import LLMRequest, LLMResponse, LLMUsage, ProviderMetadata
from app.main import app
from app.models import (
    AgentExecutionStep,
    AuditLog,
    OrganizationMembership,
    User,
)
from tests.conftest import TEST_AUTH_SECRET, ensure_admin_user_and_headers


class _FixedLLMProvider(BaseLLMProvider):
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
        return ProviderMetadata(name="mock", default_model="integration-mock", supported_models=["integration-mock"])


def _llm_resp(content: str, *, tokens: int = 90, latency_ms: int = 25) -> LLMResponse:
    return LLMResponse(
        content=content,
        model="integration-mock",
        provider="mock",
        usage=LLMUsage(input_tokens=tokens // 2, output_tokens=tokens - tokens // 2, total_tokens=tokens),
        finish_reason="stop",
        latency_ms=latency_ms,
    )


def _headers(user_id: uuid.UUID) -> dict[str, str]:
    token, _ = create_access_token(user_id, secret_key=TEST_AUTH_SECRET)
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
async def setup_integration(
    client: TestClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(settings, "AUTH_SECRET_KEY", TEST_AUTH_SECRET)

    admin, admin_headers = await ensure_admin_user_and_headers(
        db_session, email="int-admin@example.com", full_name="Integration Admin"
    )
    owner = User(email="int-owner@example.com", full_name="Owner Member", is_active=True)
    other = User(email="int-other@example.com", full_name="Other Member", is_active=True)
    db_session.add_all([owner, other])
    await db_session.commit()
    await db_session.refresh(owner)
    await db_session.refresh(other)

    org1 = client.post(
        "/api/v1/organizations",
        json={"name": "Int Org 1", "slug": "int-org-1"},
        headers=admin_headers,
    ).json()
    org2 = client.post(
        "/api/v1/organizations",
        json={"name": "Int Org 2", "slug": "int-org-2"},
        headers=admin_headers,
    ).json()

    db_session.add_all([
        OrganizationMembership(organization_id=uuid.UUID(org1["id"]), user_id=owner.id, role="member"),
        OrganizationMembership(organization_id=uuid.UUID(org1["id"]), user_id=other.id, role="member"),
    ])
    await db_session.commit()

    agent_auto = client.post(
        "/api/v1/agents",
        json={
            "organization_id": org1["id"],
            "name": "Auto Agent",
            "description": "Runs immediately.",
            "domain": "Operations",
            "system_instructions": "Answer clearly.",
            "require_approval": False,
        },
        headers=admin_headers,
    ).json()

    agent_gated = client.post(
        "/api/v1/agents",
        json={
            "organization_id": org1["id"],
            "name": "Gated Agent",
            "description": "Requires approval.",
            "domain": "Security",
            "system_instructions": "Wait for approval.",
            "require_approval": True,
        },
        headers=admin_headers,
    ).json()

    emb_gw = EmbeddingGateway(
        provider=MockEmbeddingProvider(default_model="mock-embedding", default_dimensions=384),
        settings=Settings(_env_file=None, EMBEDDING_PROVIDER="mock", EMBEDDING_DIMENSIONS=384),
    )
    app.dependency_overrides[get_embedding_gateway] = lambda: emb_gw

    return {
        "admin": admin,
        "admin_headers": admin_headers,
        "owner": owner,
        "owner_headers": _headers(owner.id),
        "other": other,
        "other_headers": _headers(other.id),
        "org1_id": org1["id"],
        "org2_id": org2["id"],
        "agent_auto_id": agent_auto["id"],
        "agent_gated_id": agent_gated["id"],
    }


@pytest.mark.anyio
async def test_direct_execution_steps_endpoint_and_redaction(
    client: TestClient,
    db_session: AsyncSession,
    setup_integration,
):
    llm = _FixedLLMProvider([
        _llm_resp('{"type": "final_answer", "content": "Execution succeeded."}', tokens=110, latency_ms=42)
    ])
    app.dependency_overrides[get_llm_gateway] = lambda: LLMGateway(
        provider=llm,
        settings=Settings(_env_file=None, LLM_PROVIDER="mock", LLM_MODEL="integration-mock"),
    )

    org1_id = setup_integration["org1_id"]
    org2_id = setup_integration["org2_id"]

    res = client.post(
        f"/api/v1/agents/{setup_integration['agent_auto_id']}/executions",
        json={"organization_id": org1_id, "input_prompt": "Summarize status."},
        headers=setup_integration["owner_headers"],
    )
    assert res.status_code == 201
    data = res.json()
    assert data["status"] == "completed"
    assert data["output_result"] == "Execution succeeded."
    assert data["tokens_used"] == 110
    assert data["latency_ms"] == 42
    assert data["triggered_by_user_id"] == str(setup_integration["owner"].id)
    exec_id = uuid.UUID(data["id"])

    # Persist a synthetic approval_gate step containing sensitive-looking pending_action_payload & digest
    # to verify the API response NEVER exposes those fields.
    db_session.add(
        AgentExecutionStep(
            execution_id=exec_id,
            organization_id=uuid.UUID(org1_id),
            step_number=99,
            step_type="approval_gate",
            tool_name="knowledge_search",
            status="waiting_for_approval",
            pending_action_payload={"secret_field": "TOP_SECRET_PAYLOAD"},
            action_digest="a" * 64,
        )
    )
    await db_session.commit()

    # Owner can read steps
    owner_steps = client.get(
        f"/api/v1/executions/{exec_id}/steps?organization_id={org1_id}",
        headers=setup_integration["owner_headers"],
    )
    assert owner_steps.status_code == 200
    body_text = owner_steps.text
    assert "pending_action_payload" not in body_text
    assert "action_digest" not in body_text
    assert "TOP_SECRET_PAYLOAD" not in body_text
    assert [s["step_type"] for s in owner_steps.json()] == ["llm_reasoning", "final_answer", "approval_gate"]

    # Admin can read owner's steps
    admin_steps = client.get(
        f"/api/v1/executions/{exec_id}/steps?organization_id={org1_id}",
        headers=setup_integration["admin_headers"],
    )
    assert admin_steps.status_code == 200

    # Other non-admin member receives 403
    other_steps = client.get(
        f"/api/v1/executions/{exec_id}/steps?organization_id={org1_id}",
        headers=setup_integration["other_headers"],
    )
    assert other_steps.status_code == 403

    # Cross-organization request receives 404 (admin belongs to org2 too)
    cross_steps = client.get(
        f"/api/v1/executions/{exec_id}/steps?organization_id={org2_id}",
        headers=setup_integration["admin_headers"],
    )
    assert cross_steps.status_code == 404


@pytest.mark.anyio
async def test_approval_boundary_zero_premature_calls_and_double_approve_rejected(
    client: TestClient,
    db_session: AsyncSession,
    setup_integration,
):
    llm = _FixedLLMProvider([
        _llm_resp('{"type": "final_answer", "content": "Approved and executed."}', tokens=75, latency_ms=20)
    ])
    app.dependency_overrides[get_llm_gateway] = lambda: LLMGateway(
        provider=llm,
        settings=Settings(_env_file=None, LLM_PROVIDER="mock", LLM_MODEL="integration-mock"),
    )

    org1_id = setup_integration["org1_id"]
    create_res = client.post(
        f"/api/v1/agents/{setup_integration['agent_gated_id']}/executions",
        json={"organization_id": org1_id, "input_prompt": "Run gated check."},
        headers=setup_integration["owner_headers"],
    )
    assert create_res.status_code == 201
    assert create_res.json()["status"] == "waiting_for_approval"
    assert llm.calls == []
    exec_id = create_res.json()["id"]

    # First approve executes and completes
    approve1 = client.post(
        f"/api/v1/executions/{exec_id}/approve?organization_id={org1_id}",
        json={"user_id": str(setup_integration["owner"].id)},  # overridden by admin caller
        headers=setup_integration["admin_headers"],
    )
    assert approve1.status_code == 200
    assert approve1.json()["status"] == "completed"
    assert approve1.json()["approved_by_user_id"] == str(setup_integration["admin"].id)
    assert len(llm.calls) == 1

    # Second approve rejected (400)
    approve2 = client.post(
        f"/api/v1/executions/{exec_id}/approve?organization_id={org1_id}",
        json={"user_id": str(setup_integration["admin"].id)},
        headers=setup_integration["admin_headers"],
    )
    assert approve2.status_code == 400


@pytest.mark.anyio
async def test_llm_failure_persists_failed_status_and_sanitized_audit(
    client: TestClient,
    db_session: AsyncSession,
    setup_integration,
):
    llm = _FixedLLMProvider([
        ProviderUnavailableError(detail="Upstream outage", internal_error="SENSITIVE_API_SECRET")
    ])
    app.dependency_overrides[get_llm_gateway] = lambda: LLMGateway(
        provider=llm,
        settings=Settings(_env_file=None, LLM_PROVIDER="mock", LLM_MODEL="integration-mock"),
    )

    org1_id = setup_integration["org1_id"]
    res = client.post(
        f"/api/v1/agents/{setup_integration['agent_auto_id']}/executions",
        json={"organization_id": org1_id, "input_prompt": "Trigger failure."},
        headers=setup_integration["owner_headers"],
    )
    assert res.status_code == 201
    data = res.json()
    assert data["status"] == "failed"
    assert "SENSITIVE_API_SECRET" not in (data["error_message"] or "")
    exec_id = uuid.UUID(data["id"])

    logs = (
        await db_session.execute(
            select(AuditLog).where(
                AuditLog.resource_id == exec_id,
                AuditLog.action == "agent.execution.failed",
            )
        )
    ).scalars().all()
    assert len(logs) == 1
    assert "SENSITIVE_API_SECRET" not in str(logs[0].details)
