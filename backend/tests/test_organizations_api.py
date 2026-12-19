import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from tests.conftest import TEST_AUTH_SECRET, ensure_admin_user_and_headers


@pytest.fixture
async def authed_headers(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> dict[str, str]:
    monkeypatch.setattr(settings, "AUTH_SECRET_KEY", TEST_AUTH_SECRET)
    _, headers = await ensure_admin_user_and_headers(
        db_session, email="org-tester@example.com", full_name="Org Tester"
    )
    return headers


@pytest.mark.anyio
async def test_create_organization_success(client: TestClient, authed_headers: dict[str, str]) -> None:
    """Verify creating a valid organization returns HTTP 201 Created."""
    response = client.post(
        "/api/v1/organizations",
        json={"name": "Acme Corp", "slug": "acme-corp"},
        headers=authed_headers,
    )
    assert response.status_code == 201
    data = response.json()
    assert data["name"] == "Acme Corp"
    assert data["slug"] == "acme-corp"
    assert "id" in data
    assert "created_at" in data


@pytest.mark.anyio
async def test_create_organization_auto_slug(client: TestClient, authed_headers: dict[str, str]) -> None:
    """Verify creating an organization generates an auto-slug if omitted."""
    response = client.post(
        "/api/v1/organizations",
        json={"name": "Stark Industries & Co."},
        headers=authed_headers,
    )
    assert response.status_code == 201
    data = response.json()
    assert data["slug"] == "stark-industries-co"


@pytest.mark.anyio
async def test_create_organization_blank_name_rejected(client: TestClient, authed_headers: dict[str, str]) -> None:
    """Verify creating an organization with a blank name returns HTTP 422 Unprocessable Entity."""
    response = client.post(
        "/api/v1/organizations",
        json={"name": "   "},
        headers=authed_headers,
    )
    assert response.status_code == 422


@pytest.mark.anyio
async def test_create_organization_duplicate_slug_conflict(client: TestClient, authed_headers: dict[str, str]) -> None:
    """Verify creating an organization with a duplicate slug returns HTTP 409 Conflict."""
    client.post(
        "/api/v1/organizations",
        json={"name": "Org One", "slug": "shared-slug"},
        headers=authed_headers,
    )
    response = client.post(
        "/api/v1/organizations",
        json={"name": "Org Two", "slug": "shared-slug"},
        headers=authed_headers,
    )
    assert response.status_code == 409
    assert "already exists" in response.json()["detail"]


@pytest.mark.anyio
async def test_list_organizations(client: TestClient, authed_headers: dict[str, str]) -> None:
    """Verify retrieving list of caller's organizations returns HTTP 200 OK."""
    client.post("/api/v1/organizations", json={"name": "Alpha Inc", "slug": "alpha-inc"}, headers=authed_headers)
    client.post("/api/v1/organizations", json={"name": "Beta LLC", "slug": "beta-llc"}, headers=authed_headers)

    response = client.get("/api/v1/organizations", headers=authed_headers)
    assert response.status_code == 200
    data = response.json()
    assert len(data) >= 2


@pytest.mark.anyio
async def test_get_organization_by_id(client: TestClient, authed_headers: dict[str, str]) -> None:
    """Verify retrieving a single organization by ID returns HTTP 200 OK for a member."""
    created = client.post(
        "/api/v1/organizations",
        json={"name": "Gamma Corp", "slug": "gamma-corp"},
        headers=authed_headers,
    ).json()

    response = client.get(f"/api/v1/organizations/{created['id']}", headers=authed_headers)
    assert response.status_code == 200
    assert response.json()["name"] == "Gamma Corp"


@pytest.mark.anyio
async def test_get_organization_not_found(client: TestClient, authed_headers: dict[str, str]) -> None:
    """Verify requesting a non-existent organization ID returns HTTP 403 without leaking existence."""
    fake_id = "00000000-0000-0000-0000-000000000000"
    response = client.get(f"/api/v1/organizations/{fake_id}", headers=authed_headers)
    assert response.status_code == 403


@pytest.mark.anyio
async def test_update_organization(client: TestClient, authed_headers: dict[str, str]) -> None:
    """Verify updating organization name and slug returns HTTP 200 OK for an admin."""
    created = client.post(
        "/api/v1/organizations",
        json={"name": "Original Name", "slug": "original-slug"},
        headers=authed_headers,
    ).json()

    response = client.patch(
        f"/api/v1/organizations/{created['id']}",
        json={"name": "Updated Name", "slug": "updated-slug"},
        headers=authed_headers,
    )
    assert response.status_code == 200
    data = response.json()
    assert data["name"] == "Updated Name"
    assert data["slug"] == "updated-slug"
