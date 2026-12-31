from typing import AsyncGenerator

from fastapi.testclient import TestClient

from app.db.session import get_db_session
from app.main import app

client = TestClient(app)


class _ScalarResult:
    def __init__(self, value):
        self._value = value

    def scalar(self):
        return self._value


class _FakeReadinessSession:
    def __init__(self, *, ping_value=1, ping_error=None, pgvector_value=True, pgvector_error=None):
        self._ping_value = ping_value
        self._ping_error = ping_error
        self._pgvector_value = pgvector_value
        self._pgvector_error = pgvector_error

    async def execute(self, statement, params=None):
        sql = str(statement)
        if "pg_extension" in sql:
            if self._pgvector_error is not None:
                raise self._pgvector_error
            return _ScalarResult(self._pgvector_value)
        if "SELECT 1" in sql:
            if self._ping_error is not None:
                raise self._ping_error
            return _ScalarResult(self._ping_value)
        raise AssertionError(f"Unexpected SQL in readiness check: {sql}")


def test_base_health_endpoint_remains_operational() -> None:
    """Verify GET /api/v1/health returns HTTP 200 OK regardless of DB status."""
    response = client.get("/api/v1/health")
    assert response.status_code == 200
    assert response.json() == {
        "status": "ok",
        "service": "ORVEX API",
        "version": "v1",
    }


def test_database_health_endpoint_response() -> None:
    """Verify GET /api/v1/health/db returns 200 OK if DB connected or 503 if unavailable."""
    response = client.get("/api/v1/health/db")
    assert response.status_code in (200, 503)
    data = response.json()
    assert "status" in data
    assert "database" in data
    assert data["database"] == "PostgreSQL"
    assert "connected" in data


def test_readiness_endpoint_ready_returns_200_with_request_id() -> None:
    fake_db = _FakeReadinessSession(ping_value=1, pgvector_value=True)

    async def _override() -> AsyncGenerator[_FakeReadinessSession, None]:
        yield fake_db

    app.dependency_overrides[get_db_session] = _override
    try:
        response = client.get(
            "/api/v1/health/ready",
            headers={"X-Request-ID": "ready-ok-123"},
        )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200
    assert response.headers["X-Request-ID"] == "ready-ok-123"
    assert response.json() == {
        "status": "ready",
        "checks": {"database": True, "pgvector": True},
        "details": "All required dependencies are ready.",
    }


def test_readiness_endpoint_db_unavailable_returns_sanitized_503() -> None:
    fake_db = _FakeReadinessSession(
        ping_error=RuntimeError("postgresql://admin:SUPER_SECRET@db:5432/orvex_db connection refused")
    )

    async def _override() -> AsyncGenerator[_FakeReadinessSession, None]:
        yield fake_db

    app.dependency_overrides[get_db_session] = _override
    try:
        response = client.get(
            "/api/v1/health/ready",
            headers={"X-Request-ID": "ready-db-fail-1"},
        )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 503
    assert response.headers["X-Request-ID"] == "ready-db-fail-1"
    assert response.json() == {
        "status": "not_ready",
        "checks": {"database": False, "pgvector": False},
        "details": "One or more required dependencies are unavailable.",
    }
    assert "SUPER_SECRET" not in response.text
    assert "postgresql://" not in response.text
    assert "connection refused" not in response.text


def test_readiness_endpoint_pgvector_unavailable_returns_sanitized_503() -> None:
    fake_db = _FakeReadinessSession(ping_value=1, pgvector_value=False)

    async def _override() -> AsyncGenerator[_FakeReadinessSession, None]:
        yield fake_db

    app.dependency_overrides[get_db_session] = _override
    try:
        response = client.get(
            "/api/v1/health/ready",
            headers={"X-Request-ID": "ready-vec-missing-1"},
        )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 503
    assert response.headers["X-Request-ID"] == "ready-vec-missing-1"
    assert response.json() == {
        "status": "not_ready",
        "checks": {"database": True, "pgvector": False},
        "details": "One or more required dependencies are unavailable.",
    }


def test_readiness_endpoint_pgvector_error_returns_sanitized_503() -> None:
    fake_db = _FakeReadinessSession(
        ping_value=1,
        pgvector_error=RuntimeError("SELECT * FROM pg_extension failed: SECRET_DETAIL"),
    )

    async def _override() -> AsyncGenerator[_FakeReadinessSession, None]:
        yield fake_db

    app.dependency_overrides[get_db_session] = _override
    try:
        response = client.get("/api/v1/health/ready")
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 503
    assert response.headers.get("X-Request-ID")
    assert response.json() == {
        "status": "not_ready",
        "checks": {"database": True, "pgvector": False},
        "details": "One or more required dependencies are unavailable.",
    }
    assert "SECRET_DETAIL" not in response.text
    assert "pg_extension" not in response.text
