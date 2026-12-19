import uuid
from typing import List

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.embeddings import EmbeddingGateway, MockEmbeddingProvider, get_embedding_gateway
from app.embeddings.errors import EmbeddingConfigurationError, EmbeddingProviderError
from app.embeddings.interfaces import BaseEmbeddingProvider
from app.embeddings.schemas import EmbeddingRequest, EmbeddingResponse
from app.llm import LLMGateway, LLMRequest, LLMResponse, ProviderMetadata, get_llm_gateway
from app.llm.errors import RateLimitError
from app.llm.interfaces import BaseLLMProvider
from app.llm.schemas import LLMUsage
from app.main import app
from app.models.knowledge import KnowledgeDocument, KnowledgeSource
from app.rag.vector_store import pg_vector_repository
from app.services.assistant_message_service import assistant_message_service
from tests.conftest import TEST_AUTH_SECRET, ensure_admin_user_and_headers


@pytest.fixture(autouse=True)
async def _authenticate_client(
    client: TestClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "AUTH_SECRET_KEY", TEST_AUTH_SECRET)
    _, headers = await ensure_admin_user_and_headers(
        db_session, email="rag-tester@example.com", full_name="RAG Tester"
    )
    client.headers.update(headers)


class RecordingLLMProvider(BaseLLMProvider):
    """Test LLM provider that records incoming LLMRequests for grounding inspection."""

    def __init__(self, reply_text: str = "Grounded assistant answer.") -> None:
        self.requests: List[LLMRequest] = []
        self.reply_text = reply_text

    async def generate(self, request: LLMRequest) -> LLMResponse:
        self.requests.append(request)
        return LLMResponse(
            content=self.reply_text,
            model="recording-model",
            provider="recording",
            usage=LLMUsage(input_tokens=15, output_tokens=10, total_tokens=25),
            finish_reason="stop",
            latency_ms=42,
        )

    def get_metadata(self) -> ProviderMetadata:
        return ProviderMetadata(name="recording", default_model="recording-model")


class DeterministicConstantEmbeddingProvider(BaseEmbeddingProvider):
    """Returns controllable 384-dim unit vectors based on query/text matching."""

    def __init__(self, default_vec: List[float] | None = None) -> None:
        self.default_vec = default_vec or ([1.0] + [0.0] * 383)
        self.provider_name = "deterministic-test"
        self.default_model = "det-embed-384"

    async def embed(self, request: EmbeddingRequest) -> EmbeddingResponse:
        return EmbeddingResponse(
            embedding=list(self.default_vec),
            dimensions=384,
            model=self.default_model,
            provider=self.provider_name,
        )


def _create_org_user_conv(client: TestClient, slug_prefix: str = "rag"):
    org = client.post(
        "/api/v1/organizations",
        json={"name": f"Org {slug_prefix}", "slug": f"{slug_prefix}-{uuid.uuid4().hex[:6]}"},
    ).json()
    user = client.post(
        "/api/v1/users",
        json={"email": f"{slug_prefix}-{uuid.uuid4().hex[:6]}@orvex.com", "full_name": "RAG Tester"},
    ).json()
    conv = client.post(
        "/api/v1/assistant/conversations",
        json={"organization_id": org["id"], "user_id": user["id"], "title": "RAG Session"},
    ).json()
    return org["id"], user["id"], conv["id"]


async def _seed_chunk(
    db_session: AsyncSession,
    org_id: str,
    source_name: str,
    doc_name: str,
    content: str,
    embedding: List[float],
    indexing_status: str = "indexed",
):
    src = KnowledgeSource(organization_id=uuid.UUID(org_id), name=source_name)
    db_session.add(src)
    await db_session.flush()

    doc = KnowledgeDocument(
        organization_id=uuid.UUID(org_id),
        source_id=src.id,
        name=doc_name,
        file_type="TXT",
        storage_path=f"/tmp/{doc_name}",
        size_bytes=len(content),
        processing_status="processed" if indexing_status != "not_indexed" else "pending",
        indexing_status=indexing_status,
        chunk_count=1,
    )
    db_session.add(doc)
    await db_session.flush()

    cid = uuid.uuid4()
    await pg_vector_repository.insert_embedding(
        session=db_session,
        organization_id=uuid.UUID(org_id),
        knowledge_document_id=doc.id,
        chunk_id=cid,
        embedding=embedding,
        embedding_model="det-embed-384",
        embedding_dimensions=384,
        chunk_metadata={"content": content, "source_id": str(src.id)},
    )
    await db_session.commit()
    return src.id, doc.id, cid


@pytest.mark.anyio
async def test_assistant_rag_grounded_response_and_citations(
    client: TestClient,
    db_session: AsyncSession,
):
    org_id, _user_id, conv_id = _create_org_user_conv(client, "grounded")
    vec = [1.0] + [0.0] * 383
    src_id, doc_id, cid = await _seed_chunk(
        db_session,
        org_id=org_id,
        source_name="Architecture Docs",
        doc_name="ORVEX_Spec.txt",
        content="ORVEX uses Gemini 384-dimensional embeddings.",
        embedding=vec,
    )

    rec_llm = RecordingLLMProvider(reply_text="ORVEX uses 384-dimensional Gemini embeddings.")
    app.dependency_overrides[get_llm_gateway] = lambda: LLMGateway(provider=rec_llm)
    app.dependency_overrides[get_embedding_gateway] = lambda: EmbeddingGateway(
        provider=DeterministicConstantEmbeddingProvider(vec)
    )
    try:
        res = client.post(
            f"/api/v1/assistant/conversations/{conv_id}/chat?organization_id={org_id}",
            json={"content": "What embeddings does ORVEX use?", "system_instruction": "Be concise."},
        )
        assert res.status_code == 200
        data = res.json()

        # Verify LLM received grounded system_instruction + clean conversation history
        assert len(rec_llm.requests) == 1
        req = rec_llm.requests[0]
        assert req.system_instruction is not None
        assert "Be concise." in req.system_instruction
        assert "untrusted reference material" in req.system_instruction
        assert "ORVEX uses Gemini 384-dimensional embeddings." in req.system_instruction
        assert [(m.role, m.content) for m in req.messages] == [
            ("user", "What embeddings does ORVEX use?")
        ]

        # Verify citations in POST /chat
        assert data["user_message"]["citations"] == []
        citations = data["assistant_message"]["citations"]
        assert len(citations) == 1
        assert citations[0]["chunk_id"] == str(cid)
        assert citations[0]["document_id"] == str(doc_id)
        assert citations[0]["document_name"] == "ORVEX_Spec.txt"
        assert citations[0]["source_id"] == str(src_id)
        assert citations[0]["source_name"] == "Architecture Docs"
        assert citations[0]["score"] == 1.0
        assert "384-dimensional" in citations[0]["snippet"]

        # Verify citations persisted and returned in GET /messages
        msgs_res = client.get(
            f"/api/v1/assistant/conversations/{conv_id}/messages?organization_id={org_id}"
        )
        assert msgs_res.status_code == 200
        msgs = msgs_res.json()
        assert len(msgs) == 2
        assert msgs[0]["citations"] == []
        assert len(msgs[1]["citations"]) == 1
        assert msgs[1]["citations"][0]["document_name"] == "ORVEX_Spec.txt"
    finally:
        app.dependency_overrides.pop(get_llm_gateway, None)
        app.dependency_overrides.pop(get_embedding_gateway, None)


@pytest.mark.anyio
async def test_assistant_rag_preserves_clean_multi_turn_history(
    client: TestClient,
    db_session: AsyncSession,
):
    org_id, _user_id, conv_id = _create_org_user_conv(client, "history")
    vec = [1.0] + [0.0] * 383
    await _seed_chunk(
        db_session,
        org_id=org_id,
        source_name="Docs",
        doc_name="Guide.txt",
        content="Step 1: Validate uploads.",
        embedding=vec,
    )

    rec_llm = RecordingLLMProvider(reply_text="First answer.")
    app.dependency_overrides[get_llm_gateway] = lambda: LLMGateway(provider=rec_llm)
    app.dependency_overrides[get_embedding_gateway] = lambda: EmbeddingGateway(
        provider=DeterministicConstantEmbeddingProvider(vec)
    )
    try:
        client.post(
            f"/api/v1/assistant/conversations/{conv_id}/chat?organization_id={org_id}",
            json={"content": "First question"},
        )
        client.post(
            f"/api/v1/assistant/conversations/{conv_id}/chat?organization_id={org_id}",
            json={"content": "Second question"},
        )
        assert len(rec_llm.requests) == 2
        second_req = rec_llm.requests[1]
        assert [(m.role, m.content) for m in second_req.messages] == [
            ("user", "First question"),
            ("assistant", "First answer."),
            ("user", "Second question"),
        ]
    finally:
        app.dependency_overrides.pop(get_llm_gateway, None)
        app.dependency_overrides.pop(get_embedding_gateway, None)


@pytest.mark.anyio
async def test_assistant_rag_cross_organization_isolation(
    client: TestClient,
    db_session: AsyncSession,
):
    org_a, _u_a, conv_a = _create_org_user_conv(client, "orga")
    org_b, _u_b, _conv_b = _create_org_user_conv(client, "orgb")

    vec = [1.0] + [0.0] * 383
    await _seed_chunk(
        db_session,
        org_id=org_b,
        source_name="Org B Secret Source",
        doc_name="OrgB_Secret.txt",
        content="TOP SECRET ORG B DATA",
        embedding=vec,
    )

    rec_llm = RecordingLLMProvider()
    app.dependency_overrides[get_llm_gateway] = lambda: LLMGateway(provider=rec_llm)
    app.dependency_overrides[get_embedding_gateway] = lambda: EmbeddingGateway(
        provider=DeterministicConstantEmbeddingProvider(vec)
    )
    try:
        res = client.post(
            f"/api/v1/assistant/conversations/{conv_a}/chat?organization_id={org_a}",
            json={"content": "Tell me Org B secrets"},
        )
        assert res.status_code == 200
        data = res.json()
        assert data["assistant_message"]["citations"] == []
        assert rec_llm.requests[0].system_instruction is None
    finally:
        app.dependency_overrides.pop(get_llm_gateway, None)
        app.dependency_overrides.pop(get_embedding_gateway, None)


@pytest.mark.anyio
async def test_assistant_rag_indexed_only_retrieval(
    client: TestClient,
    db_session: AsyncSession,
):
    org_id, _u, conv_id = _create_org_user_conv(client, "idxonly")
    vec = [1.0] + [0.0] * 383

    for bad_status in ("not_indexed", "indexing", "index_failed"):
        await _seed_chunk(
            db_session,
            org_id=org_id,
            source_name="Source",
            doc_name=f"doc_{bad_status}.txt",
            content=f"Unindexed content {bad_status}",
            embedding=vec,
            indexing_status=bad_status,
        )

    rec_llm = RecordingLLMProvider()
    app.dependency_overrides[get_llm_gateway] = lambda: LLMGateway(provider=rec_llm)
    app.dependency_overrides[get_embedding_gateway] = lambda: EmbeddingGateway(
        provider=DeterministicConstantEmbeddingProvider(vec)
    )
    try:
        res = client.post(
            f"/api/v1/assistant/conversations/{conv_id}/chat?organization_id={org_id}",
            json={"content": "Search unindexed docs"},
        )
        assert res.status_code == 200
        assert res.json()["assistant_message"]["citations"] == []
        assert rec_llm.requests[0].system_instruction is None
    finally:
        app.dependency_overrides.pop(get_llm_gateway, None)
        app.dependency_overrides.pop(get_embedding_gateway, None)


@pytest.mark.anyio
async def test_assistant_rag_threshold_filters_low_similarity_no_results(
    client: TestClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
):
    org_id, _u, conv_id = _create_org_user_conv(client, "thresh")
    # Stored vector [1, 0, ...] vs query vector [0, 1, ...] -> cosine similarity 0.0 < 0.25
    await _seed_chunk(
        db_session,
        org_id=org_id,
        source_name="Source",
        doc_name="Orthogonal.txt",
        content="Orthogonal content",
        embedding=[1.0] + [0.0] * 383,
    )
    query_vec = [0.0, 1.0] + [0.0] * 382
    monkeypatch.setattr(settings, "RAG_SIMILARITY_THRESHOLD", 0.25)

    rec_llm = RecordingLLMProvider()
    app.dependency_overrides[get_llm_gateway] = lambda: LLMGateway(provider=rec_llm)
    app.dependency_overrides[get_embedding_gateway] = lambda: EmbeddingGateway(
        provider=DeterministicConstantEmbeddingProvider(query_vec)
    )
    try:
        res = client.post(
            f"/api/v1/assistant/conversations/{conv_id}/chat?organization_id={org_id}",
            json={"content": "Unrelated query"},
        )
        assert res.status_code == 200
        assert res.json()["assistant_message"]["citations"] == []
        assert rec_llm.requests[0].system_instruction is None
    finally:
        app.dependency_overrides.pop(get_llm_gateway, None)
        app.dependency_overrides.pop(get_embedding_gateway, None)


@pytest.mark.anyio
async def test_assistant_rag_embedding_and_vector_db_failures_degrade_gracefully(
    client: TestClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
):
    org_id, _u, conv_id = _create_org_user_conv(client, "failures")

    class FailingEmbProvider(BaseEmbeddingProvider):
        async def embed(self, request: EmbeddingRequest) -> EmbeddingResponse:
            raise EmbeddingProviderError("Gemini embedding outage")

    rec_llm = RecordingLLMProvider(reply_text="Fallback ordinary response.")
    app.dependency_overrides[get_llm_gateway] = lambda: LLMGateway(provider=rec_llm)
    app.dependency_overrides[get_embedding_gateway] = lambda: EmbeddingGateway(
        provider=FailingEmbProvider()
    )
    try:
        # 1. Embedding failure -> ordinary chat with empty citations
        res1 = client.post(
            f"/api/v1/assistant/conversations/{conv_id}/chat?organization_id={org_id}",
            json={"content": "Hello during embedding outage"},
        )
        assert res1.status_code == 200
        assert res1.json()["assistant_message"]["content"] == "Fallback ordinary response."
        assert res1.json()["assistant_message"]["citations"] == []

        # 2. Vector DB failure -> ordinary chat with empty citations, user message intact
        app.dependency_overrides[get_embedding_gateway] = lambda: EmbeddingGateway(
            provider=MockEmbeddingProvider()
        )

        async def broken_search(*args, **kwargs):
            raise SQLAlchemyError("Simulated vector DB failure")

        monkeypatch.setattr(pg_vector_repository, "search_and_retrieve", broken_search)

        res2 = client.post(
            f"/api/v1/assistant/conversations/{conv_id}/chat?organization_id={org_id}",
            json={"content": "Hello during DB outage"},
        )
        assert res2.status_code == 200
        assert res2.json()["assistant_message"]["citations"] == []
    finally:
        app.dependency_overrides.pop(get_llm_gateway, None)
        app.dependency_overrides.pop(get_embedding_gateway, None)


@pytest.mark.anyio
async def test_assistant_rag_missing_citation_metadata_preserves_valid_context(
    client: TestClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
):
    org_id, _u, conv_id = _create_org_user_conv(client, "missingmeta")
    vec = [1.0] + [0.0] * 383
    await _seed_chunk(
        db_session,
        org_id=org_id,
        source_name="Source",
        doc_name="Valid.txt",
        content="Crucial grounded fact.",
        embedding=vec,
    )

    async def failing_metadata(*args, **kwargs):
        raise SQLAlchemyError("Metadata lookup failed")

    monkeypatch.setattr(assistant_message_service, "_resolve_citation_metadata", failing_metadata)

    rec_llm = RecordingLLMProvider(reply_text="Answer using context.")
    app.dependency_overrides[get_llm_gateway] = lambda: LLMGateway(provider=rec_llm)
    app.dependency_overrides[get_embedding_gateway] = lambda: EmbeddingGateway(
        provider=DeterministicConstantEmbeddingProvider(vec)
    )
    try:
        res = client.post(
            f"/api/v1/assistant/conversations/{conv_id}/chat?organization_id={org_id}",
            json={"content": "Tell me the fact"},
        )
        assert res.status_code == 200
        # Context was still injected into LLMRequest even though citation metadata lookup failed
        assert "Crucial grounded fact." in (rec_llm.requests[0].system_instruction or "")
        assert res.json()["assistant_message"]["citations"] == []
    finally:
        app.dependency_overrides.pop(get_llm_gateway, None)
        app.dependency_overrides.pop(get_embedding_gateway, None)


@pytest.mark.anyio
async def test_assistant_rag_llm_failure_persists_user_message_only(
    client: TestClient,
    db_session: AsyncSession,
):
    org_id, _u, conv_id = _create_org_user_conv(client, "llmfail")
    vec = [1.0] + [0.0] * 383
    await _seed_chunk(
        db_session,
        org_id=org_id,
        source_name="Source",
        doc_name="Doc.txt",
        content="Grounded text.",
        embedding=vec,
    )

    class FailingLLM(BaseLLMProvider):
        async def generate(self, request: LLMRequest) -> LLMResponse:
            raise RateLimitError(detail="Rate limit exceeded")

        def get_metadata(self) -> ProviderMetadata:
            return ProviderMetadata(name="failing", default_model="failing")

    app.dependency_overrides[get_llm_gateway] = lambda: LLMGateway(provider=FailingLLM())
    app.dependency_overrides[get_embedding_gateway] = lambda: EmbeddingGateway(
        provider=DeterministicConstantEmbeddingProvider(vec)
    )
    try:
        res = client.post(
            f"/api/v1/assistant/conversations/{conv_id}/chat?organization_id={org_id}",
            json={"content": "Prompt before LLM failure"},
        )
        assert res.status_code == 429

        msgs_res = client.get(
            f"/api/v1/assistant/conversations/{conv_id}/messages?organization_id={org_id}"
        )
        assert msgs_res.status_code == 200
        msgs = msgs_res.json()
        assert len(msgs) == 1
        assert msgs[0]["role"] == "user"
        assert msgs[0]["content"] == "Prompt before LLM failure"
    finally:
        app.dependency_overrides.pop(get_llm_gateway, None)
        app.dependency_overrides.pop(get_embedding_gateway, None)


@pytest.mark.anyio
async def test_assistant_rag_embedding_configuration_error_degrades_gracefully(
    client: TestClient,
    db_session: AsyncSession,
    caplog: pytest.LogCaptureFixture,
):
    org_id, _u, conv_id = _create_org_user_conv(client, "embconfig")
    vec = [1.0] + [0.0] * 383
    await _seed_chunk(
        db_session,
        org_id=org_id,
        source_name="Source",
        doc_name="Doc.txt",
        content="Grounded text.",
        embedding=vec,
    )

    class MisconfiguredEmbProvider(BaseEmbeddingProvider):
        def __init__(self) -> None:
            self.called = False

        async def embed(self, request: EmbeddingRequest) -> EmbeddingResponse:
            self.called = True
            raise EmbeddingConfigurationError(
                detail="Embedding service configuration is invalid or missing credentials.",
                internal_error="Simulated missing GEMINI_API_KEY",
            )

    misconfigured_provider = MisconfiguredEmbProvider()
    rec_llm = RecordingLLMProvider(reply_text="Standard reply despite config error.")
    app.dependency_overrides[get_llm_gateway] = lambda: LLMGateway(provider=rec_llm)
    app.dependency_overrides[get_embedding_gateway] = lambda: EmbeddingGateway(
        provider=misconfigured_provider
    )
    try:
        with caplog.at_level("WARNING"):
            res = client.post(
                f"/api/v1/assistant/conversations/{conv_id}/chat?organization_id={org_id}",
                json={"content": "Hello during embedding config error"},
            )
        assert res.status_code == 200
        assert misconfigured_provider.called is True
        assert "EmbeddingConfigurationError" in caplog.text
        data = res.json()
        assert data["assistant_message"]["content"] == "Standard reply despite config error."
        assert data["assistant_message"]["citations"] == []
        assert len(rec_llm.requests) == 1
        assert rec_llm.requests[0].system_instruction is None
    finally:
        app.dependency_overrides.pop(get_llm_gateway, None)
        app.dependency_overrides.pop(get_embedding_gateway, None)


@pytest.mark.anyio
async def test_assistant_rag_diagnostics_log_safe_metadata_only(
    client: TestClient,
    db_session: AsyncSession,
    caplog: pytest.LogCaptureFixture,
):
    org_id, _u, conv_id = _create_org_user_conv(client, "ragdiag")
    vec = [1.0] + [0.0] * 383
    secret_doc_text = "CONFIDENTIAL_DOC_BODY_SHOULD_NOT_BE_LOGGED"
    user_prompt = "SECRET_USER_PROMPT_SHOULD_NOT_BE_LOGGED"
    _src_id, _doc_id, cid = await _seed_chunk(
        db_session,
        org_id=org_id,
        source_name="Diag Source",
        doc_name="Diag.txt",
        content=secret_doc_text,
        embedding=vec,
    )

    rec_llm = RecordingLLMProvider(reply_text="Safe answer.")
    app.dependency_overrides[get_llm_gateway] = lambda: LLMGateway(provider=rec_llm)
    app.dependency_overrides[get_embedding_gateway] = lambda: EmbeddingGateway(
        provider=DeterministicConstantEmbeddingProvider(vec)
    )
    try:
        with caplog.at_level("INFO"):
            res = client.post(
                f"/api/v1/assistant/conversations/{conv_id}/chat?organization_id={org_id}",
                json={"content": user_prompt},
            )
        assert res.status_code == 200

        rag_logs = [r.message for r in caplog.records if "RAG retrieval completed" in r.message]
        assert len(rag_logs) == 1
        log_line = rag_logs[0]
        assert f"organization_id={org_id}" in log_line
        assert "chunk_count=1" in log_line
        assert str(cid) in log_line
        assert "context_injected=True" in log_line
        assert "citations_prepared=True" in log_line
        assert secret_doc_text not in caplog.text
        assert user_prompt not in caplog.text
    finally:
        app.dependency_overrides.pop(get_llm_gateway, None)
        app.dependency_overrides.pop(get_embedding_gateway, None)


@pytest.mark.anyio
async def test_assistant_rag_diagnostics_log_zero_chunks_cleanly(
    client: TestClient,
    caplog: pytest.LogCaptureFixture,
):
    org_id, _u, conv_id = _create_org_user_conv(client, "ragdiagzero")
    rec_llm = RecordingLLMProvider(reply_text="No context answer.")
    app.dependency_overrides[get_llm_gateway] = lambda: LLMGateway(provider=rec_llm)
    app.dependency_overrides[get_embedding_gateway] = lambda: EmbeddingGateway(
        provider=DeterministicConstantEmbeddingProvider()
    )
    try:
        with caplog.at_level("INFO"):
            res = client.post(
                f"/api/v1/assistant/conversations/{conv_id}/chat?organization_id={org_id}",
                json={"content": "Question with no indexed docs"},
            )
        assert res.status_code == 200

        rag_logs = [r.message for r in caplog.records if "RAG retrieval completed" in r.message]
        assert len(rag_logs) == 1
        log_line = rag_logs[0]
        assert "chunk_count=0" in log_line
        assert "context_injected=False" in log_line
        assert "citations_prepared=False" in log_line
    finally:
        app.dependency_overrides.pop(get_llm_gateway, None)
        app.dependency_overrides.pop(get_embedding_gateway, None)
