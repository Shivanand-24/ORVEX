import pytest
from uuid import UUID
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.user import User
from tests.conftest import TEST_AUTH_SECRET, ensure_admin_user_and_headers


@pytest.fixture
async def admin_headers(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> dict[str, str]:
    monkeypatch.setattr(settings, "AUTH_SECRET_KEY", TEST_AUTH_SECRET)
    _, headers = await ensure_admin_user_and_headers(
        db_session, email="members-admin@example.com", full_name="Members Admin"
    )
    return headers


@pytest.mark.anyio
async def test_add_member_success(client: TestClient, admin_headers: dict[str, str]) -> None:
    """Verify adding a user to an organization returns HTTP 201 Created."""
    org = client.post("/api/v1/organizations", json={"name": "Org Corp"}, headers=admin_headers).json()
    user = client.post("/api/v1/users", json={"email": "m1@example.com", "full_name": "Member One"}, headers=admin_headers).json()

    response = client.post(
        f"/api/v1/organizations/{org['id']}/members",
        json={"user_id": user["id"], "role": "admin"},
        headers=admin_headers,
    )
    assert response.status_code == 201
    data = response.json()
    assert data["organization_id"] == org["id"]
    assert data["user_id"] == user["id"]
    assert data["role"] == "admin"
    assert data["user"]["email"] == "m1@example.com"


@pytest.mark.anyio
async def test_add_member_duplicate_conflict(client: TestClient, admin_headers: dict[str, str]) -> None:
    """Verify adding the same user to the same organization twice returns HTTP 409 Conflict."""
    org = client.post("/api/v1/organizations", json={"name": "Dup Org"}, headers=admin_headers).json()
    user = client.post("/api/v1/users", json={"email": "dup@example.com", "full_name": "Dup User"}, headers=admin_headers).json()

    client.post(
        f"/api/v1/organizations/{org['id']}/members",
        json={"user_id": user["id"], "role": "member"},
        headers=admin_headers,
    )

    response = client.post(
        f"/api/v1/organizations/{org['id']}/members",
        json={"user_id": user["id"], "role": "analyst"},
        headers=admin_headers,
    )
    assert response.status_code == 409
    assert "already a member" in response.json()["detail"]


@pytest.mark.anyio
async def test_add_member_nonexistent_org(client: TestClient, admin_headers: dict[str, str]) -> None:
    """Verify adding a member to a non-existent organization returns HTTP 403 without leaking existence."""
    org = client.post("/api/v1/organizations", json={"name": "Seed Org"}, headers=admin_headers).json()
    assert org["id"]
    user = client.post("/api/v1/users", json={"email": "noorg@example.com", "full_name": "No Org"}, headers=admin_headers).json()
    fake_org_id = "00000000-0000-0000-0000-000000000000"

    response = client.post(
        f"/api/v1/organizations/{fake_org_id}/members",
        json={"user_id": user["id"], "role": "member"},
        headers=admin_headers,
    )
    assert response.status_code == 403


@pytest.mark.anyio
async def test_add_member_nonexistent_user(client: TestClient, admin_headers: dict[str, str]) -> None:
    """Verify adding a non-existent user to an organization returns HTTP 404 Not Found."""
    org = client.post("/api/v1/organizations", json={"name": "No User Org"}, headers=admin_headers).json()
    fake_user_id = "00000000-0000-0000-0000-000000000000"

    response = client.post(
        f"/api/v1/organizations/{org['id']}/members",
        json={"user_id": fake_user_id, "role": "member"},
        headers=admin_headers,
    )
    assert response.status_code == 404


@pytest.mark.anyio
async def test_add_member_invalid_role(client: TestClient, admin_headers: dict[str, str]) -> None:
    """Verify providing an invalid role returns HTTP 422 Unprocessable Entity."""
    org = client.post("/api/v1/organizations", json={"name": "Role Org"}, headers=admin_headers).json()
    user = client.post("/api/v1/users", json={"email": "badrole@example.com", "full_name": "Bad Role"}, headers=admin_headers).json()

    response = client.post(
        f"/api/v1/organizations/{org['id']}/members",
        json={"user_id": user["id"], "role": "superadmin"},
        headers=admin_headers,
    )
    assert response.status_code == 422


@pytest.mark.anyio
async def test_list_members(client: TestClient, admin_headers: dict[str, str]) -> None:
    """Verify listing organization members includes creator admin and added members."""
    org = client.post("/api/v1/organizations", json={"name": "List Org"}, headers=admin_headers).json()
    u1 = client.post("/api/v1/users", json={"email": "l1@example.com", "full_name": "L1"}, headers=admin_headers).json()
    u2 = client.post("/api/v1/users", json={"email": "l2@example.com", "full_name": "L2"}, headers=admin_headers).json()

    client.post(f"/api/v1/organizations/{org['id']}/members", json={"user_id": u1["id"], "role": "admin"}, headers=admin_headers)
    client.post(f"/api/v1/organizations/{org['id']}/members", json={"user_id": u2["id"], "role": "analyst"}, headers=admin_headers)

    response = client.get(f"/api/v1/organizations/{org['id']}/members", headers=admin_headers)
    assert response.status_code == 200
    members = response.json()
    assert len(members) == 3


@pytest.mark.anyio
async def test_update_member_role(client: TestClient, admin_headers: dict[str, str]) -> None:
    """Verify updating a member's role returns HTTP 200 OK."""
    org = client.post("/api/v1/organizations", json={"name": "Update Org"}, headers=admin_headers).json()
    user = client.post("/api/v1/users", json={"email": "upd@example.com", "full_name": "Upd"}, headers=admin_headers).json()
    mem = client.post(
        f"/api/v1/organizations/{org['id']}/members",
        json={"user_id": user["id"], "role": "member"},
        headers=admin_headers,
    ).json()

    response = client.patch(
        f"/api/v1/organizations/{org['id']}/members/{mem['id']}",
        json={"role": "admin"},
        headers=admin_headers,
    )
    assert response.status_code == 200
    assert response.json()["role"] == "admin"


@pytest.mark.anyio
async def test_delete_member_preserves_user_and_organization(
    client: TestClient,
    db_session: AsyncSession,
    admin_headers: dict[str, str],
) -> None:
    """Verify deleting a membership deletes ONLY the membership row, leaving user and org intact."""
    org = client.post("/api/v1/organizations", json={"name": "Del Org"}, headers=admin_headers).json()
    user = client.post("/api/v1/users", json={"email": "del@example.com", "full_name": "Del User"}, headers=admin_headers).json()
    mem = client.post(
        f"/api/v1/organizations/{org['id']}/members",
        json={"user_id": user["id"], "role": "member"},
        headers=admin_headers,
    ).json()

    # Delete membership
    del_resp = client.delete(f"/api/v1/organizations/{org['id']}/members/{mem['id']}", headers=admin_headers)
    assert del_resp.status_code == 204

    # Only creator admin remains in org
    list_resp = client.get(f"/api/v1/organizations/{org['id']}/members", headers=admin_headers)
    assert len(list_resp.json()) == 1

    # Verify user and organization still exist in DB
    user_check = await db_session.execute(select(User).where(User.id == UUID(user["id"])))
    assert user_check.scalar_one_or_none() is not None
    assert client.get(f"/api/v1/organizations/{org['id']}", headers=admin_headers).status_code == 200


@pytest.mark.anyio
async def test_cross_organization_membership_access_rejection(client: TestClient, admin_headers: dict[str, str]) -> None:
    """Verify modifying Org B's membership via Org A's URL path is rejected with HTTP 404 Not Found."""
    org_a = client.post("/api/v1/organizations", json={"name": "Org A"}, headers=admin_headers).json()
    org_b = client.post("/api/v1/organizations", json={"name": "Org B"}, headers=admin_headers).json()

    user = client.post("/api/v1/users", json={"email": "cross@example.com", "full_name": "Cross User"}, headers=admin_headers).json()
    mem_b = client.post(
        f"/api/v1/organizations/{org_b['id']}/members",
        json={"user_id": user["id"], "role": "member"},
        headers=admin_headers,
    ).json()

    # Attempt to update Org B's membership through Org A's endpoint
    response = client.patch(
        f"/api/v1/organizations/{org_a['id']}/members/{mem_b['id']}",
        json={"role": "admin"},
        headers=admin_headers,
    )
    assert response.status_code == 404
    assert "does not belong to organization" in response.json()["detail"]

    # Attempt to delete Org B's membership through Org A's endpoint
    del_response = client.delete(f"/api/v1/organizations/{org_a['id']}/members/{mem_b['id']}", headers=admin_headers)
    assert del_response.status_code == 404
