import uuid
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.jwt import create_access_token
from app.models.agent import Agent
from app.models.assistant import Conversation
from app.models.knowledge import KnowledgeDocument, KnowledgeSource
from app.models.membership import OrganizationMembership
from app.models.organization import Organization
from app.models.user import User
from app.models.workflow import Workflow

TEST_SECRET = "test-api-security-signing-key-with-more-than-32-chars!"


def _headers(user_id: uuid.UUID) -> dict[str, str]:
    token, _ = create_access_token(user_id, secret_key=TEST_SECRET)
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.anyio
async def test_unauthenticated_access_blocked_on_all_protected_routers(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "AUTH_SECRET_KEY", TEST_SECRET)
    rand_id = uuid.uuid4()

    protected_requests = [
        ("GET", "/api/v1/organizations"),
        ("POST", "/api/v1/organizations"),
        ("GET", f"/api/v1/organizations/{rand_id}"),
        ("PATCH", f"/api/v1/organizations/{rand_id}"),
        ("GET", "/api/v1/users"),
        ("POST", "/api/v1/users"),
        ("GET", f"/api/v1/users/{rand_id}"),
        ("GET", f"/api/v1/organizations/{rand_id}/members"),
        ("POST", f"/api/v1/organizations/{rand_id}/members"),
        ("PATCH", f"/api/v1/organizations/{rand_id}/members/{rand_id}"),
        ("DELETE", f"/api/v1/organizations/{rand_id}/members/{rand_id}"),
        ("GET", f"/api/v1/knowledge/sources?organization_id={rand_id}"),
        ("POST", "/api/v1/knowledge/sources"),
        ("GET", f"/api/v1/knowledge/documents/{rand_id}?organization_id={rand_id}"),
        ("DELETE", f"/api/v1/knowledge/documents/{rand_id}?organization_id={rand_id}"),
        ("GET", f"/api/v1/assistant/conversations?organization_id={rand_id}"),
        ("POST", "/api/v1/assistant/conversations"),
        ("GET", f"/api/v1/assistant/conversations/{rand_id}?organization_id={rand_id}"),
        ("POST", f"/api/v1/assistant/conversations/{rand_id}/chat?organization_id={rand_id}"),
        ("GET", f"/api/v1/agents?organization_id={rand_id}"),
        ("POST", "/api/v1/agents"),
        ("GET", f"/api/v1/agents/{rand_id}?organization_id={rand_id}"),
        ("GET", f"/api/v1/workflows?organization_id={rand_id}"),
        ("POST", "/api/v1/workflows"),
        ("GET", f"/api/v1/workflows/{rand_id}?organization_id={rand_id}"),
        ("GET", f"/api/v1/agents/{rand_id}/executions?organization_id={rand_id}"),
        ("GET", f"/api/v1/executions/{rand_id}?organization_id={rand_id}"),
    ]

    for method, url in protected_requests:
        resp = client.request(method, url)
        assert resp.status_code == 401, f"Expected 401 for {method} {url}, got {resp.status_code}"

    # Intentionally public health endpoint remains reachable
    assert client.get("/api/v1/health").status_code == 200


@pytest.mark.anyio
async def test_organization_creation_assigns_creator_admin_and_scopes_listing(
    client: TestClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "AUTH_SECRET_KEY", TEST_SECRET)

    alice = User(email="alice@sec.test", full_name="Alice Sec", is_active=True)
    bob = User(email="bob@sec.test", full_name="Bob Sec", is_active=True)
    db_session.add_all([alice, bob])
    await db_session.commit()

    # Alice creates Org A -> automatically admin
    create_resp = client.post(
        "/api/v1/organizations",
        json={"name": "Alice Org", "slug": "alice-org"},
        headers=_headers(alice.id),
    )
    assert create_resp.status_code == 201
    org_a_id = create_resp.json()["id"]

    # Alice sees her org; Bob sees empty list (no global org enumeration)
    alice_orgs = client.get("/api/v1/organizations", headers=_headers(alice.id))
    assert alice_orgs.status_code == 200
    assert [o["id"] for o in alice_orgs.json()] == [org_a_id]

    bob_orgs = client.get("/api/v1/organizations", headers=_headers(bob.id))
    assert bob_orgs.status_code == 200
    assert bob_orgs.json() == []

    # Bob cannot read or update Alice's org
    assert client.get(f"/api/v1/organizations/{org_a_id}", headers=_headers(bob.id)).status_code == 403
    assert (
        client.patch(
            f"/api/v1/organizations/{org_a_id}",
            json={"name": "Hijacked"},
            headers=_headers(bob.id),
        ).status_code
        == 403
    )

    # User enumeration restricted: Bob sees only himself and cannot fetch Alice or create users
    bob_users = client.get("/api/v1/users", headers=_headers(bob.id))
    assert bob_users.status_code == 200
    assert [u["id"] for u in bob_users.json()] == [str(bob.id)]
    assert client.get(f"/api/v1/users/{alice.id}", headers=_headers(bob.id)).status_code == 403
    assert (
        client.post(
            "/api/v1/users",
            json={"email": "evil@example.com", "full_name": "Evil User"},
            headers=_headers(bob.id),
        ).status_code
        == 403
    )

    # Alice (admin) adds Bob as member; Bob still cannot add members or promote himself
    add_resp = client.post(
        f"/api/v1/organizations/{org_a_id}/members",
        json={"user_id": str(bob.id), "role": "member"},
        headers=_headers(alice.id),
    )
    assert add_resp.status_code == 201
    bob_membership_id = add_resp.json()["id"]

    # Bob (member) cannot update org, promote himself, or add users
    assert (
        client.patch(
            f"/api/v1/organizations/{org_a_id}",
            json={"name": "Member Rename"},
            headers=_headers(bob.id),
        ).status_code
        == 403
    )
    assert (
        client.patch(
            f"/api/v1/organizations/{org_a_id}/members/{bob_membership_id}",
            json={"role": "admin"},
            headers=_headers(bob.id),
        ).status_code
        == 403
    )
    assert (
        client.delete(
            f"/api/v1/organizations/{org_a_id}/members/{bob_membership_id}",
            headers=_headers(bob.id),
        ).status_code
        == 403
    )


@pytest.mark.anyio
async def test_cross_tenant_resource_idor_and_missing_org_blocked(
    client: TestClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "AUTH_SECRET_KEY", TEST_SECRET)

    org_a = Organization(name="Tenant A", slug="tenant-a")
    org_b = Organization(name="Tenant B", slug="tenant-b")
    admin_a = User(email="admin@a.test", full_name="Admin A", is_active=True)
    analyst_a = User(email="analyst@a.test", full_name="Analyst A", is_active=True)
    admin_b = User(email="admin@b.test", full_name="Admin B", is_active=True)
    db_session.add_all([org_a, org_b, admin_a, analyst_a, admin_b])
    await db_session.flush()

    db_session.add_all(
        [
            OrganizationMembership(organization_id=org_a.id, user_id=admin_a.id, role="admin"),
            OrganizationMembership(organization_id=org_a.id, user_id=analyst_a.id, role="analyst"),
            OrganizationMembership(organization_id=org_b.id, user_id=admin_b.id, role="admin"),
        ]
    )
    source_b = KnowledgeSource(organization_id=org_b.id, name="Tenant B Secret Source")
    agent_b = Agent(
        organization_id=org_b.id,
        created_by_user_id=admin_b.id,
        name="Tenant B Agent",
        description="Tenant B agent",
        domain="ops",
        system_instructions="Stay scoped.",
    )
    workflow_b = Workflow(
        organization_id=org_b.id,
        created_by_user_id=admin_b.id,
        name="Tenant B Workflow",
        description="Tenant B workflow",
        trigger_type="manual",
    )
    conv_a_admin = Conversation(organization_id=org_a.id, user_id=admin_a.id, title="Admin A Private")
    conv_b = Conversation(organization_id=org_b.id, user_id=admin_b.id, title="Tenant B Conv")
    db_session.add_all([source_b, agent_b, workflow_b, conv_a_admin, conv_b])
    await db_session.flush()

    doc_b = KnowledgeDocument(
        organization_id=org_b.id,
        source_id=source_b.id,
        name="Secret B Doc",
        file_type="txt",
        storage_path="tenant-b/secret.txt",
        size_bytes=128,
        processing_status="indexed",
    )
    db_session.add(doc_b)
    await db_session.commit()

    # Cross-org resource ID access using Org A credentials -> 404 (no data leakage)
    assert (
        client.get(
            f"/api/v1/knowledge/sources/{source_b.id}?organization_id={org_a.id}",
            headers=_headers(admin_a.id),
        ).status_code
        == 404
    )
    assert (
        client.get(
            f"/api/v1/knowledge/documents/{doc_b.id}?organization_id={org_a.id}",
            headers=_headers(admin_a.id),
        ).status_code
        == 404
    )
    assert (
        client.get(
            f"/api/v1/assistant/conversations/{conv_b.id}?organization_id={org_a.id}",
            headers=_headers(admin_a.id),
        ).status_code
        == 404
    )
    assert (
        client.get(
            f"/api/v1/agents/{agent_b.id}?organization_id={org_a.id}",
            headers=_headers(admin_a.id),
        ).status_code
        == 404
    )
    assert (
        client.get(
            f"/api/v1/workflows/{workflow_b.id}?organization_id={org_a.id}",
            headers=_headers(admin_a.id),
        ).status_code
        == 404
    )

    # Cross-org access using Org B's organization_id with Admin A's token -> 403
    assert (
        client.get(
            f"/api/v1/knowledge/documents/{doc_b.id}?organization_id={org_b.id}",
            headers=_headers(admin_a.id),
        ).status_code
        == 403
    )

    # Missing organization_id cannot bypass authorization (422 FastAPI required query / 400 dependency)
    assert (
        client.get(
            f"/api/v1/knowledge/documents/{doc_b.id}",
            headers=_headers(admin_a.id),
        ).status_code
        in (400, 422)
    )
    assert (
        client.get(
            f"/api/v1/assistant/conversations/{conv_b.id}",
            headers=_headers(admin_a.id),
        ).status_code
        in (400, 422)
    )

    # Request-body organization_id cannot bypass membership checks
    assert (
        client.post(
            "/api/v1/knowledge/sources",
            json={"organization_id": str(org_b.id), "name": "Sneaky"},
            headers=_headers(admin_a.id),
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/api/v1/agents",
            json={
                "organization_id": str(org_b.id),
                "created_by_user_id": str(admin_a.id),
                "name": "Sneaky",
                "description": "desc",
                "domain": "ops",
                "system_instructions": "inst",
            },
            headers=_headers(admin_a.id),
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/api/v1/workflows",
            json={
                "organization_id": str(org_b.id),
                "created_by_user_id": str(admin_a.id),
                "name": "Sneaky",
                "description": "desc",
                "trigger_type": "manual",
            },
            headers=_headers(admin_a.id),
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/api/v1/assistant/conversations",
            json={"organization_id": str(org_b.id), "title": "Sneaky"},
            headers=_headers(admin_a.id),
        ).status_code
        == 403
    )

    # Analyst role: can READ in Org A, cannot MUTATE knowledge/agents/workflows
    assert (
        client.get(
            f"/api/v1/knowledge/sources?organization_id={org_a.id}",
            headers=_headers(analyst_a.id),
        ).status_code
        == 200
    )
    assert (
        client.post(
            "/api/v1/knowledge/sources",
            json={"organization_id": str(org_a.id), "name": "Analyst Write Attempt"},
            headers=_headers(analyst_a.id),
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/api/v1/agents",
            json={
                "organization_id": str(org_a.id),
                "created_by_user_id": str(analyst_a.id),
                "name": "Analyst Agent",
                "description": "desc",
                "domain": "ops",
                "system_instructions": "inst",
            },
            headers=_headers(analyst_a.id),
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/api/v1/workflows",
            json={
                "organization_id": str(org_a.id),
                "created_by_user_id": str(analyst_a.id),
                "name": "Analyst WF",
                "description": "desc",
                "trigger_type": "manual",
            },
            headers=_headers(analyst_a.id),
        ).status_code
        == 403
    )

    # Same-org conversation ownership isolation: analyst cannot access admin's private conversation
    assert (
        client.get(
            f"/api/v1/assistant/conversations/{conv_a_admin.id}?organization_id={org_a.id}",
            headers=_headers(analyst_a.id),
        ).status_code
        == 403
    )
    # Analyst listing conversations only sees their own
    analyst_convs = client.get(
        f"/api/v1/assistant/conversations?organization_id={org_a.id}",
        headers=_headers(analyst_a.id),
    )
    assert analyst_convs.status_code == 200
    assert analyst_convs.json() == []

    # Creating a conversation ignores client-supplied user_id and binds to caller
    created_conv = client.post(
        "/api/v1/assistant/conversations",
        json={
            "organization_id": str(org_a.id),
            "user_id": str(admin_a.id),
            "title": "Analyst Own Conv",
        },
        headers=_headers(analyst_a.id),
    )
    assert created_conv.status_code == 201
    assert created_conv.json()["user_id"] == str(analyst_a.id)


@pytest.mark.anyio
async def test_actor_identity_spoofing_prevented_on_agents_workflows_and_executions(
    client: TestClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "AUTH_SECRET_KEY", TEST_SECRET)

    org = Organization(name="Spoof Org", slug="spoof-org")
    admin = User(email="admin@spoof.com", full_name="Real Admin", is_active=True)
    member = User(email="member@spoof.com", full_name="Real Member", is_active=True)
    db_session.add_all([org, admin, member])
    await db_session.flush()
    db_session.add_all(
        [
            OrganizationMembership(organization_id=org.id, user_id=admin.id, role="admin"),
            OrganizationMembership(organization_id=org.id, user_id=member.id, role="member"),
        ]
    )
    await db_session.commit()

    # Member creates agent attempting to spoof admin as created_by_user_id
    agent_resp = client.post(
        "/api/v1/agents",
        json={
            "organization_id": str(org.id),
            "created_by_user_id": str(admin.id),
            "name": "Member Agent",
            "description": "Spoof test",
            "domain": "ops",
            "system_instructions": "Help",
        },
        headers=_headers(member.id),
    )
    assert agent_resp.status_code == 201
    assert agent_resp.json()["created_by_user_id"] == str(member.id)
    agent_id = agent_resp.json()["id"]

    # Member creates workflow attempting to spoof admin as created_by_user_id
    wf_resp = client.post(
        "/api/v1/workflows",
        json={
            "organization_id": str(org.id),
            "created_by_user_id": str(admin.id),
            "name": "Member Workflow",
            "description": "Spoof test",
            "trigger_type": "manual",
        },
        headers=_headers(member.id),
    )
    assert wf_resp.status_code == 201
    assert wf_resp.json()["created_by_user_id"] == str(member.id)

    # Member triggers agent execution attempting to spoof admin as triggered_by_user_id
    exec_resp = client.post(
        f"/api/v1/agents/{agent_id}/executions",
        json={
            "organization_id": str(org.id),
            "triggered_by_user_id": str(admin.id),
            "input_prompt": "Run task",
        },
        headers=_headers(member.id),
    )
    assert exec_resp.status_code == 201
    assert exec_resp.json()["triggered_by_user_id"] == str(member.id)


@pytest.mark.anyio
async def test_organization_creation_rolls_back_on_membership_failure(
    db_session: AsyncSession,
) -> None:
    from sqlalchemy import select
    from sqlalchemy.exc import SQLAlchemyError
    from app.schemas.organization import OrganizationCreate
    from app.services.organization_service import organization_service

    creator = User(email="rollback@example.com", full_name="Rollback Creator", is_active=True)
    db_session.add(creator)
    await db_session.commit()

    original_commit = db_session.commit

    async def _failing_commit() -> None:
        raise SQLAlchemyError("Simulated membership commit failure")

    db_session.commit = _failing_commit  # type: ignore[method-assign]
    try:
        with pytest.raises(SQLAlchemyError):
            await organization_service.create_organization(
                db_session,
                OrganizationCreate(name="Atomic Org", slug="atomic-org-rollback"),
                creator_user_id=creator.id,
            )
    finally:
        db_session.commit = original_commit  # type: ignore[method-assign]

    # Verify NO orphan organization was left behind
    org_res = await db_session.execute(
        select(Organization).where(Organization.slug == "atomic-org-rollback")
    )
    assert org_res.scalar_one_or_none() is None

