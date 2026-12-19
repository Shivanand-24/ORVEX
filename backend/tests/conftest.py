import uuid
import pytest
from typing import AsyncGenerator
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.core.config import settings
from app.core.jwt import create_access_token
from app.main import app
from app.db.base import Base
from app.db.session import get_db_session
from app.llm import LLMGateway, MockLLMProvider, get_llm_gateway
from app.models.membership import OrganizationMembership
from app.models.organization import Organization
from app.models.user import User

TEST_AUTH_SECRET = "test-suite-auth-signing-key-with-more-than-32-chars!"


def make_auth_headers(user_id: uuid.UUID) -> dict[str, str]:
    """Generate real HS256 Bearer JWT headers for tests."""
    token, _ = create_access_token(user_id, secret_key=TEST_AUTH_SECRET)
    return {"Authorization": f"Bearer {token}"}


async def ensure_admin_user_and_headers(
    db_session: AsyncSession,
    *,
    email: str = "test-admin@example.com",
    full_name: str = "Test Admin",
    organization_id: uuid.UUID | None = None,
) -> tuple[User, dict[str, str]]:
    """Create or reuse an active test user (optionally admin of an org) with real JWT headers."""
    from sqlalchemy import select

    result = await db_session.execute(select(User).where(User.email == email))
    user = result.scalar_one_or_none()
    if user is None:
        user = User(email=email, full_name=full_name, is_active=True)
        db_session.add(user)
        await db_session.flush()

    if organization_id is not None:
        m_res = await db_session.execute(
            select(OrganizationMembership).where(
                OrganizationMembership.organization_id == organization_id,
                OrganizationMembership.user_id == user.id,
            )
        )
        if m_res.scalar_one_or_none() is None:
            db_session.add(
                OrganizationMembership(
                    organization_id=organization_id,
                    user_id=user.id,
                    role="admin",
                )
            )
            await db_session.flush()

    await db_session.commit()
    return user, make_auth_headers(user.id)

# In-memory SQLite for fast, isolated async testing
TEST_DATABASE_URL = "sqlite+aiosqlite:///:memory:"


@pytest.fixture(name="db_session")
async def db_session_fixture() -> AsyncGenerator[AsyncSession, None]:
    engine = create_async_engine(
        TEST_DATABASE_URL,
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    AsyncTestSession = async_sessionmaker(
        bind=engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autocommit=False,
        autoflush=False,
    )

    async with AsyncTestSession() as session:
        yield session

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
    await engine.dispose()


@pytest.fixture(name="client")
async def client_fixture(db_session: AsyncSession) -> AsyncGenerator[TestClient, None]:
    async def override_get_db_session() -> AsyncGenerator[AsyncSession, None]:
        yield db_session

    app.dependency_overrides[get_db_session] = override_get_db_session
    from app.core.config import Settings
    test_settings = Settings(LLM_PROVIDER="mock", LLM_MODEL="gpt-4o-mini")
    mock_gateway = LLMGateway(provider=MockLLMProvider(default_model="gpt-4o-mini"), settings=test_settings)
    app.dependency_overrides[get_llm_gateway] = lambda: mock_gateway
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()
