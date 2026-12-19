
import importlib.util
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.assistant import AssistantMessage, Conversation
from app.models.organization import Organization
from app.models.user import User
from app.repositories.message_repository import message_repository
from app.schemas.assistant import ChatResponse, CitationResponse, MessageResponse
from app.core.config import settings
from tests.conftest import TEST_AUTH_SECRET, ensure_admin_user_and_headers


@pytest.fixture
async def _authenticate_client(
    client: TestClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "AUTH_SECRET_KEY", TEST_AUTH_SECRET)
    _, headers = await ensure_admin_user_and_headers(
        db_session, email="citations-tester@example.com", full_name="Citations Tester"
    )
    client.headers.update(headers)


def _load_migration_0006():
    mig_path = (
        Path(__file__).resolve().parents[1]
        / "alembic"
        / "versions"
        / "0006_assistant_message_citations.py"
    )
    spec = importlib.util.spec_from_file_location("mig_0006", mig_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_citation_and_message_schema_serialization():
    cid = uuid.uuid4()
    did = uuid.uuid4()
    sid = uuid.uuid4()
    conv_id = uuid.uuid4()
    now = datetime.now(timezone.utc)

    citation = CitationResponse(
        chunk_id=cid,
        document_id=did,
        document_name="Policy.pdf",
        source_id=sid,
        source_name="Handbook",
        score=0.875,
        snippet="All employees must...",
    )

    msg_default = MessageResponse(
        id=uuid.uuid4(),
        conversation_id=conv_id,
        role="assistant",
        content="Hello",
        tokens_used=10,
        latency_ms=50,
        created_at=now,
    )
    msg_other = MessageResponse(
        id=uuid.uuid4(),
        conversation_id=conv_id,
        role="assistant",
        content="World",
        tokens_used=12,
        latency_ms=60,
        created_at=now,
    )
    assert msg_default.citations == []
    assert msg_default.citations is not msg_other.citations

    msg_with_cit = MessageResponse(
        id=uuid.uuid4(),
        conversation_id=conv_id,
        role="assistant",
        content="Grounded reply",
        tokens_used=20,
        latency_ms=120,
        citations=[citation],
        created_at=now,
    )
    chat_resp = ChatResponse(
        conversation_id=conv_id,
        user_message=msg_default,
        assistant_message=msg_with_cit,
        provider="mock",
        model="mock-model",
    )
    dumped = chat_resp.model_dump()
    assert dumped["user_message"]["citations"] == []
    assert len(dumped["assistant_message"]["citations"]) == 1
    assert dumped["assistant_message"]["citations"][0]["document_name"] == "Policy.pdf"


@pytest.mark.anyio
async def test_message_repository_default_and_persisted_citations(db_session: AsyncSession):
    org = Organization(name="Cit Org", slug=f"cit-org-{uuid.uuid4().hex[:6]}")
    user = User(email=f"cit-{uuid.uuid4().hex[:6]}@orvex.com", full_name="Cit User")
    db_session.add_all([org, user])
    await db_session.flush()

    conv = Conversation(organization_id=org.id, user_id=user.id, title="Citation Test")
    db_session.add(conv)
    await db_session.flush()

    # 1. Default empty citations
    msg_empty = await message_repository.create(
        db=db_session,
        conversation_id=conv.id,
        role="assistant",
        content="No citations here",
    )
    await db_session.commit()
    await db_session.refresh(msg_empty)
    assert msg_empty.citations == []

    # 2. Message with persisted citations
    sample_citations = [
        {
            "chunk_id": str(uuid.uuid4()),
            "document_id": str(uuid.uuid4()),
            "document_name": "Architecture.txt",
            "source_id": str(uuid.uuid4()),
            "source_name": "Engineering",
            "score": 0.9123,
            "snippet": "ORVEX uses 384-dimensional vectors.",
        }
    ]
    msg_cited = await message_repository.create(
        db=db_session,
        conversation_id=conv.id,
        role="assistant",
        content="Grounded answer",
        tokens_used=42,
        latency_ms=110,
        citations=sample_citations,
    )
    await db_session.commit()
    await db_session.refresh(msg_cited)

    fetched = await message_repository.get_by_id(db_session, msg_cited.id)
    assert fetched is not None
    assert len(fetched.citations) == 1
    assert fetched.citations[0]["document_name"] == "Architecture.txt"

    # Mutating caller list does not mutate persisted copy
    sample_citations.clear()
    assert len(fetched.citations) == 1

    # Schema validation from ORM model
    serialized = MessageResponse.model_validate(fetched)
    assert len(serialized.citations) == 1
    assert serialized.citations[0].source_name == "Engineering"
    assert serialized.citations[0].score == 0.9123


@pytest.mark.anyio
async def test_existing_messages_without_explicit_citations_remain_readable(
    db_session: AsyncSession,
    client: TestClient,
    _authenticate_client,
):
    org_res = client.post("/api/v1/organizations", json={"name": "Legacy Msg Org", "slug": f"leg-{uuid.uuid4().hex[:6]}"})
    org_id = org_res.json()["id"]
    user_res = client.post("/api/v1/users", json={"email": f"leg-{uuid.uuid4().hex[:6]}@orvex.com", "full_name": "Legacy User"})
    user_id = user_res.json()["id"]
    conv_res = client.post(
        "/api/v1/assistant/conversations",
        json={"organization_id": org_id, "user_id": user_id, "title": "Legacy Conv"},
    )
    conv_id = conv_res.json()["id"]

    # Simulate an existing row inserted via raw SQL relying on server_default '[]'
    raw_msg_id = uuid.uuid4().hex
    await db_session.execute(
        text(
            "INSERT INTO messages (id, conversation_id, role, content, tokens_used, latency_ms, created_at) "
            "VALUES (:id, :cid, 'assistant', 'Pre-migration message', 5, 10, CURRENT_TIMESTAMP)"
        ),
        {"id": raw_msg_id, "cid": uuid.UUID(conv_id).hex},
    )
    await db_session.commit()

    list_res = client.get(f"/api/v1/assistant/conversations/{conv_id}/messages?organization_id={org_id}")
    assert list_res.status_code == 200
    items = list_res.json()
    assert len(items) == 1
    assert items[0]["content"] == "Pre-migration message"
    assert items[0]["citations"] == []


def test_migration_0006_upgrade_and_downgrade_sqlite(tmp_path: Path):
    mig = _load_migration_0006()
    assert mig.revision == "0006_assistant_message_citations"
    assert mig.down_revision == "0005_document_ingestion_metadata"

    db_url = f"sqlite:///{tmp_path / 'mig_0006_test.db'}"
    engine = sa.create_engine(db_url)
    try:
        with engine.begin() as conn:
            conn.execute(
                sa.text(
                    "CREATE TABLE messages ("
                    "id TEXT PRIMARY KEY, "
                    "conversation_id TEXT NOT NULL, "
                    "role TEXT NOT NULL, "
                    "content TEXT NOT NULL, "
                    "tokens_used INTEGER NOT NULL DEFAULT 0, "
                    "latency_ms INTEGER NOT NULL DEFAULT 0, "
                    "created_at TEXT NOT NULL)"
                )
            )
            conn.execute(
                sa.text(
                    "INSERT INTO messages (id, conversation_id, role, content, created_at) "
                    "VALUES ('m1', 'c1', 'assistant', 'Existing row', '2026-12-01T00:00:00Z')"
                )
            )

        with engine.begin() as conn:
            ctx = MigrationContext.configure(conn)
            with Operations.context(ctx):
                mig.upgrade()

        with engine.connect() as conn:
            cols = [r[1] for r in conn.execute(sa.text("PRAGMA table_info(messages)")).fetchall()]
            assert "citations" in cols
            val = conn.execute(sa.text("SELECT citations FROM messages WHERE id = 'm1'")).scalar_one()
            assert val == "[]"

        with engine.begin() as conn:
            ctx = MigrationContext.configure(conn)
            with Operations.context(ctx):
                mig.downgrade()

        with engine.connect() as conn:
            cols_after = [r[1] for r in conn.execute(sa.text("PRAGMA table_info(messages)")).fetchall()]
            assert "citations" not in cols_after
    finally:
        engine.dispose()
