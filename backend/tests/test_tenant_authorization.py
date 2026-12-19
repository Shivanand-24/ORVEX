import uuid
import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.authorization import (
    get_current_membership,
    require_org_member,
    require_org_roles,
    verify_org_membership,
)
from app.core.config import settings
from app.core.errors import ForbiddenError, setup_exception_handlers
from app.core.jwt import create_access_token
from app.db.session import get_db_session
from app.models.membership import OrganizationMembership
from app.models.organization import Organization
from app.models.user import User

TEST_SECRET = "test-tenant-authz-signing-key-with-more-than-32-chars!"


def _build_test_app(db_session: AsyncSession) -> FastAPI:
    app = FastAPI()
    setup_exception_handlers(app)

    async def _override_get_db():
        yield db_session

    app.dependency_overrides[get_db_session] = _override_get_db

    @app.get("/orgs/{organization_id}/member-check")
    async def member_check_path(
        membership: OrganizationMembership = Depends(require_org_member),
    ) -> dict[str, str]:
        return {
            "organization_id": str(membership.organization_id),
            "user_id": str(membership.user_id),
            "role": membership.role,
        }

    @app.get("/resources/member-check")
    async def member_check_query(
        membership: OrganizationMembership = Depends(get_current_membership),
    ) -> dict[str, str]:
        return {
            "organization_id": str(membership.organization_id),
            "user_id": str(membership.user_id),
            "role": membership.role,
        }

    @app.get("/orgs/{organization_id}/admin-only")
    async def admin_only(
        membership: OrganizationMembership = Depends(require_org_roles("admin")),
    ) -> dict[str, str]:
        return {"role": membership.role}

    @app.get("/orgs/{organization_id}/analyst-or-admin")
    async def analyst_or_admin(
        membership: OrganizationMembership = Depends(
            require_org_roles("analyst", "admin")
        ),
    ) -> dict[str, str]:
        return {"role": membership.role}

    return app


def _auth_header(user_id: uuid.UUID) -> dict[str, str]:
    token, _ = create_access_token(user_id, secret_key=TEST_SECRET)
    return {"Authorization": f"Bearer {token}"}


def test_require_org_roles_validates_role_arguments() -> None:
    with pytest.raises(ValueError):
        require_org_roles()
    with pytest.raises(ValueError):
        require_org_roles("superadmin")
    with pytest.raises(ValueError):
        require_org_roles("admin", "owner")


@pytest.mark.anyio
async def test_tenant_authorization_matrix(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "AUTH_SECRET_KEY", TEST_SECRET)

    org_a = Organization(name="Org Alpha", slug="org-alpha")
    org_b = Organization(name="Org Beta", slug="org-beta")
    admin_user = User(email="admin@alpha.test", full_name="Alpha Admin", is_active=True)
    member_user = User(email="member@alpha.test", full_name="Alpha Member", is_active=True)
    analyst_user = User(email="analyst@alpha.test", full_name="Alpha Analyst", is_active=True)
    outsider_user = User(email="outsider@other.test", full_name="Outsider User", is_active=True)
    db_session.add_all(
        [org_a, org_b, admin_user, member_user, analyst_user, outsider_user]
    )
    await db_session.flush()

    db_session.add_all(
        [
            OrganizationMembership(
                organization_id=org_a.id, user_id=admin_user.id, role="admin"
            ),
            OrganizationMembership(
                organization_id=org_a.id, user_id=member_user.id, role="member"
            ),
            OrganizationMembership(
                organization_id=org_a.id, user_id=analyst_user.id, role="analyst"
            ),
        ]
    )
    await db_session.commit()

    app = _build_test_app(db_session)
    with TestClient(app) as client:
        # 1. Unauthenticated access -> 401 (both with org_id and without org_id)
        assert client.get(f"/orgs/{org_a.id}/member-check").status_code == 401
        assert client.get("/resources/member-check").status_code == 401
        assert (
            client.get(
                f"/orgs/{org_a.id}/admin-only",
                headers={"Authorization": "Bearer malformed-token"},
            ).status_code
            == 401
        )

        # 2. Authenticated organization members (path param & query param)
        for user, expected_role in (
            (admin_user, "admin"),
            (member_user, "member"),
            (analyst_user, "analyst"),
        ):
            path_resp = client.get(
                f"/orgs/{org_a.id}/member-check",
                headers=_auth_header(user.id),
            )
            assert path_resp.status_code == 200
            assert path_resp.json()["role"] == expected_role
            assert path_resp.json()["user_id"] == str(user.id)

            query_resp = client.get(
                f"/resources/member-check?organization_id={org_a.id}",
                headers=_auth_header(user.id),
            )
            assert query_resp.status_code == 200
            assert query_resp.json()["role"] == expected_role

        # 3. Non-member access -> 403
        outsider_resp = client.get(
            f"/orgs/{org_a.id}/member-check",
            headers=_auth_header(outsider_user.id),
        )
        assert outsider_resp.status_code == 403

        # Client-supplied user_id cannot impersonate an org member
        spoof_resp = client.get(
            f"/orgs/{org_a.id}/member-check?user_id={admin_user.id}",
            headers=_auth_header(outsider_user.id),
        )
        assert spoof_resp.status_code == 403

        # 4. Admin-only endpoint
        assert (
            client.get(
                f"/orgs/{org_a.id}/admin-only",
                headers=_auth_header(admin_user.id),
            ).status_code
            == 200
        )
        # Member attempting admin operation -> 403
        assert (
            client.get(
                f"/orgs/{org_a.id}/admin-only",
                headers=_auth_header(member_user.id),
            ).status_code
            == 403
        )
        # Analyst attempting admin operation -> 403
        assert (
            client.get(
                f"/orgs/{org_a.id}/admin-only",
                headers=_auth_header(analyst_user.id),
            ).status_code
            == 403
        )

        # 5. Analyst role handling (analyst & admin allowed; member rejected)
        assert (
            client.get(
                f"/orgs/{org_a.id}/analyst-or-admin",
                headers=_auth_header(analyst_user.id),
            ).status_code
            == 200
        )
        assert (
            client.get(
                f"/orgs/{org_a.id}/analyst-or-admin",
                headers=_auth_header(admin_user.id),
            ).status_code
            == 200
        )
        assert (
            client.get(
                f"/orgs/{org_a.id}/analyst-or-admin",
                headers=_auth_header(member_user.id),
            ).status_code
            == 403
        )

        # 6. Cross-organization IDOR attempts (Org A admin accessing Org B) -> 403
        assert (
            client.get(
                f"/orgs/{org_b.id}/member-check",
                headers=_auth_header(admin_user.id),
            ).status_code
            == 403
        )
        assert (
            client.get(
                f"/resources/member-check?organization_id={org_b.id}",
                headers=_auth_header(admin_user.id),
            ).status_code
            == 403
        )
        assert (
            client.get(
                f"/orgs/{org_b.id}/admin-only",
                headers=_auth_header(admin_user.id),
            ).status_code
            == 403
        )

        # Conflicting path and query organization_id -> 400
        assert (
            client.get(
                f"/orgs/{org_a.id}/member-check?organization_id={org_b.id}",
                headers=_auth_header(admin_user.id),
            ).status_code
            == 400
        )

        # 7. Missing / blank / malformed organization_id -> 400 (never bypasses)
        assert (
            client.get(
                "/resources/member-check",
                headers=_auth_header(admin_user.id),
            ).status_code
            == 400
        )
        assert (
            client.get(
                "/resources/member-check?organization_id=",
                headers=_auth_header(admin_user.id),
            ).status_code
            == 400
        )
        assert (
            client.get(
                "/resources/member-check?organization_id=not-a-uuid",
                headers=_auth_header(admin_user.id),
            ).status_code
            == 400
        )

    # 8. Direct helper check (for request-body organization_id endpoints in Step 4)
    verified = await verify_org_membership(
        db_session,
        organization_id=org_a.id,
        current_user=analyst_user,
        allowed_roles=frozenset({"analyst", "admin"}),
    )
    assert verified.role == "analyst"

    with pytest.raises(ForbiddenError):
        await verify_org_membership(
            db_session,
            organization_id=org_b.id,
            current_user=admin_user,
        )
