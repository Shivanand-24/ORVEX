import uuid
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, settings
from app.core.errors import BadRequestError
from app.embeddings.gateway import EmbeddingGateway
from app.embeddings.providers.mock import MockEmbeddingProvider
from app.embeddings.schemas import EmbeddingRequest
from app.execution.context import ExecutionContext
from app.execution.lifecycle import ExecutionStatus
from app.execution.tool_registry import DefaultToolRegistry, default_tool_registry
from app.models import (
    Agent,
    AgentTool,
    KnowledgeDocument,
    KnowledgeSource,
    Organization,
    OrganizationMembership,
    User,
)
from app.rag.vector_store import pg_vector_repository
from tests.conftest import TEST_AUTH_SECRET, ensure_admin_user_and_headers


@pytest.fixture
async def _auth(
    client: TestClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(settings, "AUTH_SECRET_KEY", TEST_AUTH_SECRET)
    admin, headers = await ensure_admin_user_and_headers(
        db_session, email="tool-reg-tester@example.com", full_name="Tool Registry Tester"
    )
    client.headers.update(headers)
    return admin


# =========================================================
# 1. Registry Allowlist & Legacy Tool Safety
# =========================================================


def test_default_registry_contains_only_read_only_builtin_tools() -> None:
    tools = default_tool_registry.list_registered_tools()
    assert [t.name for t in tools] == ["knowledge_search", "list_knowledge_sources"]
    assert all(t.risk_level == "read_only" for t in tools)
    assert all(t.requires_approval is False for t in tools)


def test_unknown_and_legacy_tool_names_never_authorized() -> None:
    registry = DefaultToolRegistry()
    assert registry.is_registered("SQL Query Tool") is False
    assert registry.is_registered("shell_exec") is False
    assert registry.is_tool_authorized(["SQL Query Tool", "knowledge_search"], "SQL Query Tool") is False
    assert registry.is_tool_authorized(["knowledge_search"], "knowledge_search") is True
    assert registry.is_tool_authorized([], "knowledge_search") is False


@pytest.mark.anyio
async def test_api_rejects_unknown_tools_on_create_and_attach(
    client: TestClient,
    db_session: AsyncSession,
    _auth,
) -> None:
    org_res = client.post(
        "/api/v1/organizations",
        json={"name": "Tool Reg Org", "slug": "tool-reg-org"},
    )
    assert org_res.status_code == 201
    org_id = org_res.json()["id"]

    # Unknown tool rejected on create (400)
    bad_create = client.post(
        "/api/v1/agents",
        json={
            "organization_id": org_id,
            "name": "Bad Tool Agent",
            "description": "Should fail",
            "domain": "Operations",
            "system_instructions": "Help.",
            "tools": ["SQL Query Tool"],
        },
    )
    assert bad_create.status_code == 400
    assert "Unknown or unregistered tool" in bad_create.json()["detail"]

    # Valid tool allowed on create
    good_create = client.post(
        "/api/v1/agents",
        json={
            "organization_id": org_id,
            "name": "Safe Tool Agent",
            "description": "Read-only agent",
            "domain": "Research",
            "system_instructions": "Search safely.",
            "tools": ["knowledge_search"],
        },
    )
    assert good_create.status_code == 201
    agent_id = good_create.json()["id"]

    # Unknown tool rejected on attach (400)
    bad_attach = client.post(
        f"/api/v1/agents/{agent_id}/tools?organization_id={org_id}",
        json={"tool_name": "Chart Generator"},
    )
    assert bad_attach.status_code == 400
    assert "Unknown or unregistered tool" in bad_attach.json()["detail"]

    # Legacy DB row can still be detached for cleanup
    db_session.add(AgentTool(agent_id=uuid.UUID(agent_id), tool_name="Legacy Unregistered"))
    await db_session.commit()
    detach_res = client.delete(
        f"/api/v1/agents/{agent_id}/tools/Legacy%20Unregistered?organization_id={org_id}"
    )
    assert detach_res.status_code == 204


# =========================================================
# 2. Strict Argument Validation (No org_id Override)
# =========================================================


def test_tool_argument_validation_forbids_extra_and_org_id() -> None:
    registry = DefaultToolRegistry()

    with pytest.raises(BadRequestError, match="Invalid arguments") as secret_exc:
        registry.validate_arguments(
            "knowledge_search",
            {"query": "policies", "organization_id": "SENSITIVE_ARG_VALUE_XYZ"},
        )
    assert "SENSITIVE_ARG_VALUE_XYZ" not in secret_exc.value.detail

    with pytest.raises(BadRequestError, match="Invalid arguments") as blank_exc:
        registry.validate_arguments("knowledge_search", {"query": "   "})
    assert "validation" in blank_exc.value.detail or "value_error" in blank_exc.value.detail

    with pytest.raises(BadRequestError, match="Invalid arguments"):
        registry.validate_arguments("knowledge_search", {"query": "ok", "top_k": 500})

    with pytest.raises(BadRequestError, match="Invalid arguments"):
        registry.validate_arguments(
            "list_knowledge_sources",
            {"organization_id": str(uuid.uuid4())},
        )


# =========================================================
# 3. Tenant-Scoped Execution of Built-in Read-Only Tools
# =========================================================


@pytest.mark.anyio
async def test_builtin_tools_enforce_tenant_and_agent_source_isolation(
    db_session: AsyncSession,
) -> None:
    org1 = Organization(name="TR Org 1", slug="tr-org-1")
    org2 = Organization(name="TR Org 2", slug="tr-org-2")
    user = User(email="tr-user@example.com", full_name="TR User", is_active=True)
    db_session.add_all([org1, org2, user])
    await db_session.flush()

    db_session.add(OrganizationMembership(organization_id=org1.id, user_id=user.id, role="admin"))

    ks1_allowed = KnowledgeSource(organization_id=org1.id, name="Org1 Allowed", description="Allowed")
    ks1_other = KnowledgeSource(organization_id=org1.id, name="Org1 Unattached", description="Unattached")
    ks2_foreign = KnowledgeSource(organization_id=org2.id, name="Org2 Secret", description="Secret")
    db_session.add_all([ks1_allowed, ks1_other, ks2_foreign])
    await db_session.flush()

    doc1 = KnowledgeDocument(
        organization_id=org1.id,
        source_id=ks1_allowed.id,
        name="policy.txt",
        file_type="TXT",
        storage_path="storage://policy.txt",
        size_bytes=100,
        processing_status="processed",
        indexing_status="indexed",
    )
    doc2 = KnowledgeDocument(
        organization_id=org2.id,
        source_id=ks2_foreign.id,
        name="secret.txt",
        file_type="TXT",
        storage_path="storage://secret.txt",
        size_bytes=100,
        processing_status="processed",
        indexing_status="indexed",
    )
    db_session.add_all([doc1, doc2])
    await db_session.flush()

    emb_gateway = EmbeddingGateway(
        provider=MockEmbeddingProvider(default_model="mock-embedding", default_dimensions=384),
        settings=Settings(_env_file=None, EMBEDDING_PROVIDER="mock", EMBEDDING_DIMENSIONS=384),
    )
    q_vec = (await emb_gateway.embed(EmbeddingRequest(input="vacation policy"))).embedding

    await pg_vector_repository.insert_embedding(
        session=db_session,
        organization_id=org1.id,
        knowledge_document_id=doc1.id,
        chunk_id=uuid.uuid4(),
        embedding=q_vec,
        chunk_metadata={"content": "Employees receive 20 days PTO.", "source_id": str(ks1_allowed.id)},
    )
    await pg_vector_repository.insert_embedding(
        session=db_session,
        organization_id=org2.id,
        knowledge_document_id=doc2.id,
        chunk_id=uuid.uuid4(),
        embedding=q_vec,
        chunk_metadata={"content": "Top secret Org 2 data.", "source_id": str(ks2_foreign.id)},
    )

    agent = Agent(
        organization_id=org1.id,
        created_by_user_id=user.id,
        name="TR Agent",
        description="Test",
        domain="Research",
        status="Active",
        system_instructions="Search.",
        require_approval=False,
    )
    db_session.add(agent)
    await db_session.commit()

    ctx = ExecutionContext(
        execution_id=uuid.uuid4(),
        organization_id=org1.id,
        agent_id=agent.id,
        input_prompt="Find vacation policy",
        status=ExecutionStatus.RUNNING,
        authorized_tools=["knowledge_search", "list_knowledge_sources"],
        authorized_knowledge_sources=[ks1_allowed.id],
    )

    # list_knowledge_sources returns ONLY the agent's attached source in Org 1
    sources_res = await default_tool_registry.execute_tool(
        "list_knowledge_sources", {}, ctx, db=db_session
    )
    assert sources_res["total_sources"] == 1
    assert sources_res["sources"][0]["id"] == str(ks1_allowed.id)

    # knowledge_search returns Org 1 allowed chunk
    search_res = await default_tool_registry.execute_tool(
        "knowledge_search",
        {"query": "vacation policy", "top_k": 5},
        ctx,
        db=db_session,
        embedding_gateway=emb_gateway,
    )
    assert search_res["total_chunks"] == 1
    assert search_res["chunks"][0]["source_id"] == str(ks1_allowed.id)
    assert "Top secret Org 2 data." not in str(search_res)

    # Explicitly asking for Org 2's or unattached Org 1 source returns empty
    blocked_res = await default_tool_registry.execute_tool(
        "knowledge_search",
        {"query": "vacation policy", "source_ids": [str(ks2_foreign.id), str(ks1_other.id)]},
        ctx,
        db=db_session,
        embedding_gateway=emb_gateway,
    )
    assert blocked_res["total_chunks"] == 0
    assert blocked_res["chunks"] == []

    # Legacy unregistered tool fails even if listed in authorized_tools
    legacy_ctx = ExecutionContext(
        execution_id=uuid.uuid4(),
        organization_id=org1.id,
        agent_id=agent.id,
        input_prompt="Hack",
        status=ExecutionStatus.RUNNING,
        authorized_tools=["SQL Query Tool"],
    )
    with pytest.raises(BadRequestError, match="Unknown or unregistered tool"):
        await default_tool_registry.execute_tool("SQL Query Tool", {}, legacy_ctx, db=db_session)
