"""Offline unit tests for the PostgreSQL test-database URL safety guard."""

import pytest

from tests.test_postgres_concurrency import validate_pg_test_database_url


def test_accepts_exact_isolated_test_database() -> None:
    url = "postgresql+asyncpg://testuser:secret@localhost:5432/orvex_test_phase_7_4_4"
    assert validate_pg_test_database_url(url) == url


@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "   ",
        "sqlite+aiosqlite:///:memory:",
        "postgresql+psycopg2://u:p@localhost:5432/orvex_test_phase_7_4_4",
        "postgresql+asyncpg://u:SUPER_SECRET@localhost:5432/orvex_db",
        "postgresql+asyncpg://u:SUPER_SECRET@localhost:5432/postgres",
        "postgresql+asyncpg://u:SUPER_SECRET@localhost:5432/orvex_prod",
        "postgresql+asyncpg://u:SUPER_SECRET@localhost:5432/orvex_test_other",
        "postgresql+asyncpg://u:SUPER_SECRET@localhost:5432/",
        "postgresql+asyncpg://u:SUPER_SECRET@[invalid-ipv6/orvex_test_phase_7_4_4",
    ],
)
def test_rejects_unsafe_or_invalid_urls_without_leaking_credentials(bad_url: str) -> None:
    with pytest.raises(ValueError) as exc_info:
        validate_pg_test_database_url(bad_url)
    assert "SUPER_SECRET" not in str(exc_info.value)
