import uuid
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from tests.conftest import TEST_AUTH_SECRET, ensure_admin_user_and_headers


@pytest.fixture(autouse=True)
async def _authenticate_client(
    client: TestClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> dict[str, str]:
    monkeypatch.setattr(settings, "AUTH_SECRET_KEY", TEST_AUTH_SECRET)
    admin, headers = await ensure_admin_user_and_headers(
        db_session, email="assistant-tester@example.com", full_name="Assistant Tester"
    )
    client.headers.update(headers)
    return {"actor_id": str(admin.id)}


@pytest.fixture
def setup_org_and_user(client: TestClient, _authenticate_client):
    org_res = client.post("/api/v1/organizations", json={"name": "Assistant Org", "slug": "assistant-org"})
    org_id = org_res.json()["id"]

    user_res = client.post("/api/v1/users", json={"email": "assistant_user@orvex.com", "full_name": "Assistant Tester"})
    user_id = user_res.json()["id"]

    return {"org_id": org_id, "user_id": user_id, "actor_id": _authenticate_client["actor_id"]}


@pytest.mark.anyio
async def test_create_conversation_success(client: TestClient, setup_org_and_user):
    org_id = setup_org_and_user["org_id"]
    actor_id = setup_org_and_user["actor_id"]

    payload = {
        "organization_id": org_id,
        "user_id": setup_org_and_user["user_id"],
        "title": "Onboarding Architecture Discussion",
    }
    res = client.post("/api/v1/assistant/conversations", json=payload)
    assert res.status_code == 201
    data = res.json()
    assert data["title"] == "Onboarding Architecture Discussion"
    assert data["organization_id"] == org_id
    # Server binds conversation to authenticated caller, never client-supplied user_id
    assert data["user_id"] == actor_id
    assert data["message_count"] == 0


@pytest.mark.anyio
async def test_create_conversation_nonexistent_org(client: TestClient, setup_org_and_user):
    random_org_id = str(uuid.uuid4())
    res = client.post(
        "/api/v1/assistant/conversations",
        json={"organization_id": random_org_id, "user_id": setup_org_and_user["user_id"], "title": "Orphan Chat"},
    )
    assert res.status_code == 403


@pytest.mark.anyio
async def test_create_conversation_nonexistent_user(client: TestClient, setup_org_and_user):
    org_id = setup_org_and_user["org_id"]
    actor_id = setup_org_and_user["actor_id"]
    random_user_id = str(uuid.uuid4())

    res = client.post(
        "/api/v1/assistant/conversations",
        json={"organization_id": org_id, "user_id": random_user_id, "title": "Ghost User Chat"},
    )
    assert res.status_code == 201
    assert res.json()["user_id"] == actor_id


@pytest.mark.anyio
async def test_create_conversation_blank_title_rejected(client: TestClient, setup_org_and_user):
    org_id = setup_org_and_user["org_id"]
    res = client.post(
        "/api/v1/assistant/conversations",
        json={"organization_id": org_id, "title": "   "},
    )
    assert res.status_code in (400, 422)


@pytest.mark.anyio
async def test_list_conversations(client: TestClient, setup_org_and_user):
    org1_id = setup_org_and_user["org_id"]
    org2 = client.post("/api/v1/organizations", json={"name": "Org 2", "slug": "org-2-chat"}).json()
    org2_id = org2["id"]

    client.post("/api/v1/assistant/conversations", json={"organization_id": org1_id, "title": "Org 1 Chat A"})
    client.post("/api/v1/assistant/conversations", json={"organization_id": org1_id, "title": "Org 1 Chat B"})
    client.post("/api/v1/assistant/conversations", json={"organization_id": org2_id, "title": "Org 2 Chat A"})

    # Omitting organization_id is rejected
    assert client.get("/api/v1/assistant/conversations").status_code == 400

    org1_res = client.get(f"/api/v1/assistant/conversations?organization_id={org1_id}")
    assert org1_res.status_code == 200
    org1_titles = [c["title"] for c in org1_res.json()]
    assert "Org 1 Chat A" in org1_titles
    assert "Org 1 Chat B" in org1_titles
    assert "Org 2 Chat A" not in org1_titles


@pytest.mark.anyio
async def test_get_conversation_by_id(client: TestClient, setup_org_and_user):
    org_id = setup_org_and_user["org_id"]
    conv = client.post(
        "/api/v1/assistant/conversations",
        json={"organization_id": org_id, "title": "Specific Chat"},
    ).json()
    conv_id = conv["id"]

    res = client.get(f"/api/v1/assistant/conversations/{conv_id}?organization_id={org_id}")
    assert res.status_code == 200
    assert res.json()["id"] == conv_id
    assert res.json()["title"] == "Specific Chat"


@pytest.mark.anyio
async def test_get_conversation_not_found(client: TestClient, setup_org_and_user):
    org_id = setup_org_and_user["org_id"]
    random_id = str(uuid.uuid4())
    res = client.get(f"/api/v1/assistant/conversations/{random_id}?organization_id={org_id}")
    assert res.status_code == 404


@pytest.mark.anyio
async def test_update_conversation_title(client: TestClient, setup_org_and_user):
    org_id = setup_org_and_user["org_id"]
    conv = client.post(
        "/api/v1/assistant/conversations",
        json={"organization_id": org_id, "title": "Old Title"},
    ).json()
    conv_id = conv["id"]

    patch_res = client.patch(
        f"/api/v1/assistant/conversations/{conv_id}?organization_id={org_id}",
        json={"title": "Updated Title"},
    )
    assert patch_res.status_code == 200
    assert patch_res.json()["title"] == "Updated Title"


@pytest.mark.anyio
async def test_delete_conversation(client: TestClient, setup_org_and_user):
    org_id = setup_org_and_user["org_id"]
    conv = client.post(
        "/api/v1/assistant/conversations",
        json={"organization_id": org_id, "title": "To Delete"},
    ).json()
    conv_id = conv["id"]

    del_res = client.delete(f"/api/v1/assistant/conversations/{conv_id}?organization_id={org_id}")
    assert del_res.status_code == 204

    get_res = client.get(f"/api/v1/assistant/conversations/{conv_id}?organization_id={org_id}")
    assert get_res.status_code == 404


@pytest.mark.anyio
async def test_delete_conversation_nonexistent_returns_404(client: TestClient, setup_org_and_user):
    random_id = str(uuid.uuid4())
    org_id = setup_org_and_user["org_id"]

    # Missing organization_id is rejected
    res1 = client.delete(f"/api/v1/assistant/conversations/{random_id}")
    assert res1.status_code == 400

    res2 = client.delete(f"/api/v1/assistant/conversations/{random_id}?organization_id={org_id}")
    assert res2.status_code == 404


@pytest.mark.anyio
async def test_repeated_deletion_returns_404(client: TestClient, setup_org_and_user):
    org_id = setup_org_and_user["org_id"]
    conv = client.post(
        "/api/v1/assistant/conversations",
        json={"organization_id": org_id, "title": "Double Delete"},
    ).json()
    conv_id = conv["id"]

    del1 = client.delete(f"/api/v1/assistant/conversations/{conv_id}?organization_id={org_id}")
    assert del1.status_code == 204

    del2 = client.delete(f"/api/v1/assistant/conversations/{conv_id}?organization_id={org_id}")
    assert del2.status_code == 404


@pytest.mark.anyio
async def test_cross_organization_conversation_isolation(client: TestClient, setup_org_and_user):
    org_a_id = setup_org_and_user["org_id"]
    conv_a = client.post(
        "/api/v1/assistant/conversations",
        json={"organization_id": org_a_id, "title": "Conversation A"},
    ).json()
    conv_a_id = conv_a["id"]

    org_b = client.post("/api/v1/organizations", json={"name": "Org B", "slug": "org-b-chat-iso"}).json()
    org_b_id = org_b["id"]

    assert client.get(f"/api/v1/assistant/conversations/{conv_a_id}?organization_id={org_b_id}").status_code == 404
    assert client.patch(
        f"/api/v1/assistant/conversations/{conv_a_id}?organization_id={org_b_id}",
        json={"title": "Hijacked"},
    ).status_code == 404
    assert client.delete(f"/api/v1/assistant/conversations/{conv_a_id}?organization_id={org_b_id}").status_code == 404

    verify = client.get(f"/api/v1/assistant/conversations/{conv_a_id}?organization_id={org_a_id}")
    assert verify.status_code == 200
    assert verify.json()["title"] == "Conversation A"


@pytest.fixture
def setup_conversation(client: TestClient, setup_org_and_user):
    org_id = setup_org_and_user["org_id"]
    conv = client.post(
        "/api/v1/assistant/conversations",
        json={"organization_id": org_id, "title": "Chat for Messages"},
    ).json()
    return {"org_id": org_id, "conv_id": conv["id"]}


@pytest.mark.anyio
async def test_create_user_message(client: TestClient, setup_conversation):
    org_id = setup_conversation["org_id"]
    conv_id = setup_conversation["conv_id"]

    res = client.post(
        f"/api/v1/assistant/conversations/{conv_id}/messages?organization_id={org_id}",
        json={"role": "user", "content": "What can ORVEX help me automate?"},
    )
    assert res.status_code == 201
    data = res.json()
    assert data["role"] == "user"
    assert data["conversation_id"] == conv_id


@pytest.mark.anyio
async def test_create_assistant_message(client: TestClient, setup_conversation):
    org_id = setup_conversation["org_id"]
    conv_id = setup_conversation["conv_id"]

    res = client.post(
        f"/api/v1/assistant/conversations/{conv_id}/messages?organization_id={org_id}",
        json={
            "role": "assistant",
            "content": "ORVEX provides workflow automation and intelligent agent orchestration.",
            "tokens_used": 150,
            "latency_ms": 420,
        },
    )
    assert res.status_code == 201
    data = res.json()
    assert data["role"] == "assistant"
    assert data["tokens_used"] == 150
    assert data["latency_ms"] == 420


@pytest.mark.anyio
async def test_list_conversation_messages(client: TestClient, setup_conversation):
    org_id = setup_conversation["org_id"]
    conv_id = setup_conversation["conv_id"]

    client.post(f"/api/v1/assistant/conversations/{conv_id}/messages?organization_id={org_id}", json={"role": "user", "content": "Question 1"})
    client.post(f"/api/v1/assistant/conversations/{conv_id}/messages?organization_id={org_id}", json={"role": "assistant", "content": "Answer 1"})

    res = client.get(f"/api/v1/assistant/conversations/{conv_id}/messages?organization_id={org_id}")
    assert res.status_code == 200
    messages = res.json()
    assert len(messages) == 2
    assert messages[0]["content"] == "Question 1"
    assert messages[1]["content"] == "Answer 1"


@pytest.mark.anyio
async def test_get_message_by_id(client: TestClient, setup_conversation):
    org_id = setup_conversation["org_id"]
    conv_id = setup_conversation["conv_id"]

    msg = client.post(
        f"/api/v1/assistant/conversations/{conv_id}/messages?organization_id={org_id}",
        json={"role": "user", "content": "Fetch me"},
    ).json()
    msg_id = msg["id"]

    res = client.get(f"/api/v1/assistant/messages/{msg_id}?organization_id={org_id}")
    assert res.status_code == 200
    assert res.json()["id"] == msg_id
    assert res.json()["content"] == "Fetch me"


@pytest.mark.anyio
async def test_create_message_nonexistent_conversation(client: TestClient, setup_org_and_user):
    org_id = setup_org_and_user["org_id"]
    random_conv_id = str(uuid.uuid4())
    res = client.post(
        f"/api/v1/assistant/conversations/{random_conv_id}/messages?organization_id={org_id}",
        json={"role": "user", "content": "Lost message"},
    )
    assert res.status_code == 404


@pytest.mark.anyio
async def test_get_nonexistent_message(client: TestClient, setup_org_and_user):
    org_id = setup_org_and_user["org_id"]
    random_msg_id = str(uuid.uuid4())
    res = client.get(f"/api/v1/assistant/messages/{random_msg_id}?organization_id={org_id}")
    assert res.status_code == 404


@pytest.mark.anyio
async def test_create_message_blank_content_rejected(client: TestClient, setup_conversation):
    org_id = setup_conversation["org_id"]
    conv_id = setup_conversation["conv_id"]

    res = client.post(
        f"/api/v1/assistant/conversations/{conv_id}/messages?organization_id={org_id}",
        json={"role": "user", "content": "   "},
    )
    assert res.status_code in (400, 422)


@pytest.mark.anyio
async def test_create_message_invalid_role_rejected(client: TestClient, setup_conversation):
    org_id = setup_conversation["org_id"]
    conv_id = setup_conversation["conv_id"]

    res = client.post(
        f"/api/v1/assistant/conversations/{conv_id}/messages?organization_id={org_id}",
        json={"role": "superadmin", "content": "Hello"},
    )
    assert res.status_code in (400, 422)


@pytest.mark.anyio
async def test_cross_organization_message_isolation(client: TestClient, setup_conversation):
    org_id = setup_conversation["org_id"]
    conv_id = setup_conversation["conv_id"]

    msg = client.post(
        f"/api/v1/assistant/conversations/{conv_id}/messages?organization_id={org_id}",
        json={"role": "user", "content": "Secret query in Org A"},
    ).json()
    msg_id = msg["id"]

    org_b = client.post("/api/v1/organizations", json={"name": "Org B Isolated", "slug": "org-b-isolated-msg"}).json()
    org_b_id = org_b["id"]

    assert client.get(f"/api/v1/assistant/conversations/{conv_id}/messages?organization_id={org_b_id}").status_code == 404
    assert client.get(f"/api/v1/assistant/messages/{msg_id}?organization_id={org_b_id}").status_code == 404
    assert client.post(
        f"/api/v1/assistant/conversations/{conv_id}/messages?organization_id={org_b_id}",
        json={"role": "user", "content": "Intruder message"},
    ).status_code == 404


@pytest.mark.anyio
async def test_cascade_delete_conversation_removes_messages(client: TestClient, setup_conversation):
    org_id = setup_conversation["org_id"]
    conv_id = setup_conversation["conv_id"]

    msg = client.post(
        f"/api/v1/assistant/conversations/{conv_id}/messages?organization_id={org_id}",
        json={"role": "user", "content": "I will be deleted"},
    ).json()
    msg_id = msg["id"]

    del_res = client.delete(f"/api/v1/assistant/conversations/{conv_id}?organization_id={org_id}")
    assert del_res.status_code == 204

    msg_get = client.get(f"/api/v1/assistant/messages/{msg_id}?organization_id={org_id}")
    assert msg_get.status_code == 404
