import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.organization import Organization
from tests.conftest import TEST_AUTH_SECRET, ensure_admin_user_and_headers


@pytest.fixture
async def admin_setup(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> dict:
    monkeypatch.setattr(settings, "AUTH_SECRET_KEY", TEST_AUTH_SECRET)
    org = Organization(name="Users Test Org", slug="users-test-org")
    db_session.add(org)
    await db_session.flush()
    admin, headers = await ensure_admin_user_and_headers(
        db_session,
        email="users-admin@example.com",
        full_name="Users Admin",
        organization_id=org.id,
    )
    return {"org_id": str(org.id), "admin_id": str(admin.id), "headers": headers}


@pytest.mark.anyio
async def test_create_user_success(client: TestClient, admin_setup: dict) -> None:
    """Verify an organization admin can create a global user identity (HTTP 201)."""
    response = client.post(
        "/api/v1/users",
        json={"email": "alice@example.com", "full_name": "Alice Smith"},
        headers=admin_setup["headers"],
    )
    assert response.status_code == 201
    data = response.json()
    assert data["email"] == "alice@example.com"
    assert data["full_name"] == "Alice Smith"
    assert "id" in data


@pytest.mark.anyio
async def test_create_user_invalid_email(client: TestClient, admin_setup: dict) -> None:
    """Verify creating a user with an invalid email returns HTTP 422 Unprocessable Entity."""
    response = client.post(
        "/api/v1/users",
        json={"email": "invalid-email-string", "full_name": "Bob Jones"},
        headers=admin_setup["headers"],
    )
    assert response.status_code == 422


@pytest.mark.anyio
async def test_create_user_duplicate_email_conflict(client: TestClient, admin_setup: dict) -> None:
    """Verify creating a user with an existing email returns HTTP 409 Conflict."""
    headers = admin_setup["headers"]
    client.post("/api/v1/users", json={"email": "duplicate@example.com", "full_name": "User 1"}, headers=headers)
    response = client.post(
        "/api/v1/users",
        json={"email": "DUPLICATE@EXAMPLE.COM", "full_name": "User 2"},
        headers=headers,
    )
    assert response.status_code == 409
    assert "already exists" in response.json()["detail"]


@pytest.mark.anyio
async def test_list_users(client: TestClient, admin_setup: dict) -> None:
    """Verify admin sees self and members in their administered organization."""
    headers = admin_setup["headers"]
    org_id = admin_setup["org_id"]
    u1 = client.post("/api/v1/users", json={"email": "u1@example.com", "full_name": "User One"}, headers=headers).json()
    u2 = client.post("/api/v1/users", json={"email": "u2@example.com", "full_name": "User Two"}, headers=headers).json()
    client.post(f"/api/v1/organizations/{org_id}/members", json={"user_id": u1["id"], "role": "member"}, headers=headers)
    client.post(f"/api/v1/organizations/{org_id}/members", json={"user_id": u2["id"], "role": "analyst"}, headers=headers)

    response = client.get("/api/v1/users", headers=headers)
    assert response.status_code == 200
    data = response.json()
    emails = {u["email"] for u in data}
    assert {"users-admin@example.com", "u1@example.com", "u2@example.com"}.issubset(emails)


@pytest.mark.anyio
async def test_get_user_by_id(client: TestClient, admin_setup: dict) -> None:
    """Verify admin can retrieve a member belonging to their organization."""
    headers = admin_setup["headers"]
    org_id = admin_setup["org_id"]
    created = client.post(
        "/api/v1/users",
        json={"email": "fetch@example.com", "full_name": "Fetch User"},
        headers=headers,
    ).json()
    client.post(
        f"/api/v1/organizations/{org_id}/members",
        json={"user_id": created["id"], "role": "member"},
        headers=headers,
    )

    response = client.get(f"/api/v1/users/{created['id']}", headers=headers)
    assert response.status_code == 200
    assert response.json()["email"] == "fetch@example.com"


@pytest.mark.anyio
async def test_get_user_not_found(client: TestClient, admin_setup: dict) -> None:
    """Verify requesting a non-existent user ID returns HTTP 403 without leaking existence."""
    fake_id = "00000000-0000-0000-0000-000000000000"
    response = client.get(f"/api/v1/users/{fake_id}", headers=admin_setup["headers"])
    assert response.status_code == 403
