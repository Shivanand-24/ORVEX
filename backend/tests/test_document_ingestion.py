import io
import json
import uuid
from pathlib import Path

import docx
import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.embeddings.errors import EmbeddingProviderError
from app.embeddings.gateway import EmbeddingGateway
from app.embeddings.interfaces import BaseEmbeddingProvider
from app.embeddings.providers.gemini import GeminiEmbeddingProvider
from app.embeddings.schemas import EmbeddingRequest, EmbeddingResponse
from app.rag.extractors import DocumentExtractionError, extract_text_from_bytes
from app.rag.schemas import RetrievalRequest
from app.rag.vector_store import VectorRetriever
from app.repositories.knowledge_document_repository import knowledge_document_repository
from app.services.document_ingestion_service import document_ingestion_service
from tests.conftest import TEST_AUTH_SECRET, ensure_admin_user_and_headers


@pytest.fixture
async def _authenticate_client(
    client: TestClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "AUTH_SECRET_KEY", TEST_AUTH_SECRET)
    _, headers = await ensure_admin_user_and_headers(
        db_session, email="ingest-tester@example.com", full_name="Ingest Tester"
    )
    client.headers.update(headers)


def _make_docx_bytes(paragraphs: list[str], table_rows: list[list[str]] | None = None) -> bytes:
    document = docx.Document()
    for text in paragraphs:
        document.add_paragraph(text)
    if table_rows:
        table = document.add_table(rows=len(table_rows), cols=len(table_rows[0]))
        for r_idx, row in enumerate(table_rows):
            for c_idx, val in enumerate(row):
                table.cell(r_idx, c_idx).text = val
    buf = io.BytesIO()
    document.save(buf)
    return buf.getvalue()


def _make_minimal_pdf_bytes(text: str) -> bytes:
    """Build a minimal valid PDF 1.4 byte stream containing the given ASCII text."""
    stream_data = f"BT\n/F1 12 Tf\n72 720 Td\n({text}) Tj\nET\n".encode("latin-1")
    objects = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>\nendobj\n",
        f"4 0 obj\n<< /Length {len(stream_data)} >>\nstream\n".encode("latin-1") + stream_data + b"endstream\nendobj\n",
        b"5 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for obj in objects:
        offsets.append(len(out))
        out.extend(obj)
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode("latin-1"))
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("latin-1"))
    out.extend(
        f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("latin-1")
    )
    return bytes(out)


@pytest.fixture
def isolated_storage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    storage_dir = tmp_path / "doc_storage"
    monkeypatch.setattr(settings, "DOCUMENT_STORAGE_DIR", str(storage_dir))
    return storage_dir


@pytest.fixture
def org_and_source(client: TestClient, _authenticate_client) -> dict[str, str]:
    org_res = client.post("/api/v1/organizations", json={"name": "Ingest Org", "slug": f"ingest-{uuid.uuid4().hex[:8]}"})
    assert org_res.status_code == 201
    org_id = org_res.json()["id"]

    src_res = client.post(
        "/api/v1/knowledge/sources",
        json={"organization_id": org_id, "name": "Engineering Docs", "description": "Docs for RAG"},
    )
    assert src_res.status_code == 201
    return {"org_id": org_id, "source_id": src_res.json()["id"]}


# ==============================================================================
# 1. Text Extraction Tests
# ==============================================================================

def test_extract_txt_and_md():
    assert extract_text_from_bytes(b"Hello ORVEX", "txt") == "Hello ORVEX"
    assert extract_text_from_bytes(b"# Heading\n\nBody text", "md") == "# Heading\n\nBody text"


def test_extract_valid_pdf():
    pdf_bytes = _make_minimal_pdf_bytes("ORVEX Valid PDF Extraction")
    extracted = extract_text_from_bytes(pdf_bytes, "pdf")
    assert "ORVEX Valid PDF Extraction" in extracted


def test_extract_docx_paragraphs_and_tables():
    raw = _make_docx_bytes(
        paragraphs=["ORVEX Security Policy", "All endpoints require tenant scoping."],
        table_rows=[["Control", "Status"], ["Encryption", "Enabled"]],
    )
    extracted = extract_text_from_bytes(raw, "docx")
    assert "ORVEX Security Policy" in extracted
    assert "All endpoints require tenant scoping." in extracted
    assert "Control | Status" in extracted
    assert "Encryption | Enabled" in extracted


def test_extract_rejects_invalid_inputs():
    with pytest.raises(DocumentExtractionError, match="empty"):
        extract_text_from_bytes(b"", "txt")

    with pytest.raises(DocumentExtractionError, match="Unsupported"):
        extract_text_from_bytes(b"binary", "exe")

    with pytest.raises(DocumentExtractionError, match="binary"):
        extract_text_from_bytes(b"hello\x00world", "txt")

    with pytest.raises(DocumentExtractionError, match="PDF signature"):
        extract_text_from_bytes(b"not a pdf", "pdf")

    with pytest.raises(DocumentExtractionError, match="DOCX archive signature"):
        extract_text_from_bytes(b"not a docx", "docx")

    with pytest.raises(DocumentExtractionError, match="no extractable text"):
        extract_text_from_bytes(b"   \n\t  ", "txt")


# ==============================================================================
# 2. Upload, Streaming Size Limit, Indexing, Retrieval, and Cleanup Tests
# ==============================================================================

@pytest.mark.anyio
async def test_upload_txt_indexes_and_retrieves(
    client: TestClient,
    db_session: AsyncSession,
    org_and_source: dict[str, str],
    isolated_storage: Path,
):
    org_id = org_and_source["org_id"]
    source_id = org_and_source["source_id"]

    content = ("ORVEX Phase 4D supports Gemini 384-dimensional embeddings and pgvector retrieval. " * 12).encode("utf-8")
    res = client.post(
        f"/api/v1/knowledge/sources/{source_id}/documents/upload?organization_id={org_id}",
        files={"file": ("architecture.txt", content, "text/plain")},
        data={"title": "Phase 4D Architecture"},
    )
    assert res.status_code == 201
    doc = res.json()
    assert doc["name"] == "Phase 4D Architecture"
    assert doc["file_type"] == "TXT"
    assert doc["processing_status"] == "processed"
    assert doc["indexing_status"] == "indexed"
    assert doc["status"] == "Processed"
    assert doc["readiness"] == "Indexed"
    assert doc["chunk_count"] >= 2
    assert doc["content_hash"] is not None
    assert doc["error_message"] is None
    assert Path(doc["storage_path"]).is_file()

    retriever = VectorRetriever(session=db_session)
    result = await retriever.retrieve(
        RetrievalRequest(
            organization_id=uuid.UUID(org_id),
            query=content.decode("utf-8")[:500],
            top_k=3,
            source_ids=[uuid.UUID(source_id)],
        )
    )
    assert result.retrieval_count >= 1
    assert result.chunks[0].document_id == uuid.UUID(doc["id"])
    assert "Gemini 384-dimensional embeddings" in result.chunks[0].content


@pytest.mark.anyio
async def test_upload_docx_and_delete_cleans_file_and_vectors(
    client: TestClient,
    org_and_source: dict[str, str],
    isolated_storage: Path,
):
    org_id = org_and_source["org_id"]
    source_id = org_and_source["source_id"]

    raw_docx = _make_docx_bytes(["Enterprise Runbook", "Rotate API keys every 90 days."])
    res = client.post(
        f"/api/v1/knowledge/sources/{source_id}/documents/upload?organization_id={org_id}",
        files={
            "file": (
                "runbook.docx",
                raw_docx,
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            )
        },
    )
    assert res.status_code == 201
    doc = res.json()
    stored_file = Path(doc["storage_path"])
    assert stored_file.is_file()
    assert doc["indexing_status"] == "indexed"

    del_res = client.delete(f"/api/v1/knowledge/documents/{doc['id']}?organization_id={org_id}")
    assert del_res.status_code == 204
    assert not stored_file.exists()


@pytest.mark.anyio
async def test_delete_source_cleans_up_stored_document_files(
    client: TestClient,
    org_and_source: dict[str, str],
    isolated_storage: Path,
):
    org_id = org_and_source["org_id"]
    source_id = org_and_source["source_id"]

    res1 = client.post(
        f"/api/v1/knowledge/sources/{source_id}/documents/upload?organization_id={org_id}",
        files={"file": ("doc1.txt", b"First document in source.", "text/plain")},
    )
    res2 = client.post(
        f"/api/v1/knowledge/sources/{source_id}/documents/upload?organization_id={org_id}",
        files={"file": ("doc2.txt", b"Second document in source.", "text/plain")},
    )
    assert res1.status_code == 201
    assert res2.status_code == 201

    path1 = Path(res1.json()["storage_path"])
    path2 = Path(res2.json()["storage_path"])
    assert path1.is_file()
    assert path2.is_file()

    del_res = client.delete(f"/api/v1/knowledge/sources/{source_id}?organization_id={org_id}")
    assert del_res.status_code == 204
    assert not path1.exists()
    assert not path2.exists()


@pytest.mark.anyio
async def test_streaming_upload_size_limit_aborts_without_full_buffer(
    client: TestClient,
    org_and_source: dict[str, str],
    isolated_storage: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    org_id = org_and_source["org_id"]
    source_id = org_and_source["source_id"]

    # 100 KB limit with > 200 KB upload; 64 KB chunks must abort on the 2nd chunk
    monkeypatch.setattr(settings, "MAX_UPLOAD_SIZE_BYTES", 100 * 1024)
    oversized = b"A" * (220 * 1024)

    res = client.post(
        f"/api/v1/knowledge/sources/{source_id}/documents/upload?organization_id={org_id}",
        files={"file": ("huge.txt", oversized, "text/plain")},
    )
    assert res.status_code == 413
    assert not list(isolated_storage.rglob("*"))


@pytest.mark.anyio
async def test_upload_validation_and_tenant_isolation(
    client: TestClient,
    org_and_source: dict[str, str],
    isolated_storage: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    org_id = org_and_source["org_id"]
    source_id = org_and_source["source_id"]

    res_no_org = client.post(
        f"/api/v1/knowledge/sources/{source_id}/documents/upload",
        files={"file": ("note.txt", b"hello", "text/plain")},
    )
    assert res_no_org.status_code in (400, 422)

    other_org = str(uuid.uuid4())
    res_wrong_org = client.post(
        f"/api/v1/knowledge/sources/{source_id}/documents/upload?organization_id={other_org}",
        files={"file": ("note.txt", b"hello", "text/plain")},
    )
    assert res_wrong_org.status_code == 403

    res_empty = client.post(
        f"/api/v1/knowledge/sources/{source_id}/documents/upload?organization_id={org_id}",
        files={"file": ("empty.txt", b"", "text/plain")},
    )
    assert res_empty.status_code == 400

    res_ext = client.post(
        f"/api/v1/knowledge/sources/{source_id}/documents/upload?organization_id={org_id}",
        files={"file": ("malware.exe", b"MZ...", "application/octet-stream")},
    )
    assert res_ext.status_code == 400

    monkeypatch.setattr(settings, "MAX_UPLOAD_SIZE_BYTES", 10)
    res_big = client.post(
        f"/api/v1/knowledge/sources/{source_id}/documents/upload?organization_id={org_id}",
        files={"file": ("big.txt", b"0123456789ABCDEF", "text/plain")},
    )
    assert res_big.status_code == 413


@pytest.mark.anyio
async def test_upload_duplicate_content_is_idempotent(
    client: TestClient,
    org_and_source: dict[str, str],
    isolated_storage: Path,
):
    org_id = org_and_source["org_id"]
    source_id = org_and_source["source_id"]
    payload = b"Identical policy document content."

    res1 = client.post(
        f"/api/v1/knowledge/sources/{source_id}/documents/upload?organization_id={org_id}",
        files={"file": ("policy_v1.txt", payload, "text/plain")},
    )
    assert res1.status_code == 201

    res2 = client.post(
        f"/api/v1/knowledge/sources/{source_id}/documents/upload?organization_id={org_id}",
        files={"file": ("policy_v2.txt", payload, "text/plain")},
    )
    assert res2.status_code == 201
    assert res2.json()["id"] == res1.json()["id"]


@pytest.mark.anyio
async def test_concurrent_duplicate_upload_integrity_error_returns_existing(
    db_session: AsyncSession,
    client: TestClient,
    org_and_source: dict[str, str],
    isolated_storage: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    org_id = uuid.UUID(org_and_source["org_id"])
    source_id = uuid.UUID(org_and_source["source_id"])
    payload = b"Concurrent duplicate document content."

    first_doc = await document_ingestion_service.ingest_upload(
        db=db_session,
        source_id=source_id,
        organization_id=org_id,
        filename="first.txt",
        file_bytes=payload,
    )

    # Simulate a race where the pre-check returns None, then DB raises IntegrityError on insert
    call_count = 0
    original_get = knowledge_document_repository.get_by_source_and_hash

    async def raced_get(db, source_id, content_hash):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return None
        return await original_get(db, source_id=source_id, content_hash=content_hash)

    async def raise_integrity(*args, **kwargs):
        raise IntegrityError("INSERT", {}, Exception("UNIQUE constraint failed"))

    monkeypatch.setattr(knowledge_document_repository, "get_by_source_and_hash", raced_get)
    monkeypatch.setattr(knowledge_document_repository, "create", raise_integrity)

    second_doc = await document_ingestion_service.ingest_upload(
        db=db_session,
        source_id=source_id,
        organization_id=org_id,
        filename="second.txt",
        file_bytes=payload,
    )
    assert second_doc.id == first_doc.id
    # Only the first document's file remains on disk
    assert len(list(isolated_storage.rglob("*.txt"))) == 1


@pytest.mark.anyio
async def test_corrupt_pdf_marks_processing_failed_and_cleans_file(
    client: TestClient,
    org_and_source: dict[str, str],
    isolated_storage: Path,
):
    org_id = org_and_source["org_id"]
    source_id = org_and_source["source_id"]

    res = client.post(
        f"/api/v1/knowledge/sources/{source_id}/documents/upload?organization_id={org_id}",
        files={"file": ("broken.pdf", b"not-a-real-pdf", "application/pdf")},
    )
    assert res.status_code == 201
    doc = res.json()
    assert doc["processing_status"] == "failed"
    assert doc["indexing_status"] == "not_indexed"
    assert doc["chunk_count"] == 0
    assert doc["storage_path"].startswith("storage://failed/")
    assert "PDF signature" in (doc["error_message"] or "")
    assert not list(isolated_storage.rglob("*.pdf"))


@pytest.mark.anyio
async def test_embedding_failure_marks_index_failed_without_partial_vectors(
    client: TestClient,
    org_and_source: dict[str, str],
    isolated_storage: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    class FailingEmbedProvider(BaseEmbeddingProvider):
        async def embed(self, request: EmbeddingRequest) -> EmbeddingResponse:
            raise EmbeddingProviderError("Simulated Gemini outage")

    monkeypatch.setattr(
        "app.services.document_ingestion_service.get_embedding_gateway",
        lambda: EmbeddingGateway(provider=FailingEmbedProvider()),
    )

    org_id = org_and_source["org_id"]
    source_id = org_and_source["source_id"]

    res = client.post(
        f"/api/v1/knowledge/sources/{source_id}/documents/upload?organization_id={org_id}",
        files={"file": ("outage.md", b"# Outage Test\n\nContent to index.", "text/markdown")},
    )
    assert res.status_code == 201
    doc = res.json()
    assert doc["processing_status"] == "processed"
    assert doc["indexing_status"] == "index_failed"
    assert doc["chunk_count"] == 0
    assert doc["error_message"] is not None
    # File is retained on disk for index_failed so re-index can retry
    assert Path(doc["storage_path"]).is_file()


@pytest.mark.anyio
async def test_reindex_missing_or_legacy_storage_path_rejected(
    client: TestClient,
    org_and_source: dict[str, str],
    isolated_storage: Path,
):
    org_id = org_and_source["org_id"]
    source_id = org_and_source["source_id"]

    # Legacy metadata-only document with storage:// path
    create_res = client.post(
        f"/api/v1/knowledge/sources/{source_id}/documents?organization_id={org_id}",
        json={"name": "Legacy Doc", "file_type": "PDF", "size_bytes": 100},
    )
    assert create_res.status_code == 201
    legacy_id = create_res.json()["id"]

    reindex_legacy = client.post(
        f"/api/v1/knowledge/documents/{legacy_id}/reindex?organization_id={org_id}"
    )
    assert reindex_legacy.status_code == 400

    # Uploaded document whose file was removed from disk
    up_res = client.post(
        f"/api/v1/knowledge/sources/{source_id}/documents/upload?organization_id={org_id}",
        files={"file": ("vanished.txt", b"Vanished file content.", "text/plain")},
    )
    assert up_res.status_code == 201
    vanished = up_res.json()
    Path(vanished["storage_path"]).unlink()

    reindex_missing = client.post(
        f"/api/v1/knowledge/documents/{vanished['id']}/reindex?organization_id={org_id}"
    )
    assert reindex_missing.status_code == 400


@pytest.mark.anyio
async def test_reindex_overlapping_rejected_with_409(
    client: TestClient,
    org_and_source: dict[str, str],
    isolated_storage: Path,
):
    org_id = org_and_source["org_id"]
    source_id = org_and_source["source_id"]

    up_res = client.post(
        f"/api/v1/knowledge/sources/{source_id}/documents/upload?organization_id={org_id}",
        files={"file": ("busy.txt", b"Busy document content.", "text/plain")},
    )
    assert up_res.status_code == 201
    doc_id = up_res.json()["id"]

    # Mark document as actively indexing
    patch_res = client.patch(
        f"/api/v1/knowledge/documents/{doc_id}?organization_id={org_id}",
        json={"indexing_status": "indexing"},
    )
    assert patch_res.status_code == 200

    conflict_res = client.post(
        f"/api/v1/knowledge/documents/{doc_id}/reindex?organization_id={org_id}"
    )
    assert conflict_res.status_code == 409


@pytest.mark.anyio
async def test_failed_reindex_excludes_stale_embeddings_from_retrieval(
    client: TestClient,
    db_session: AsyncSession,
    org_and_source: dict[str, str],
    isolated_storage: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    org_id = org_and_source["org_id"]
    source_id = org_and_source["source_id"]

    # Initial successful index
    text = "Stale embedding exclusion verification text."
    up_res = client.post(
        f"/api/v1/knowledge/sources/{source_id}/documents/upload?organization_id={org_id}",
        files={"file": ("stale_check.txt", text.encode("utf-8"), "text/plain")},
    )
    assert up_res.status_code == 201
    doc_id = up_res.json()["id"]

    # Re-index fails during embedding
    class FailingEmbedProvider(BaseEmbeddingProvider):
        async def embed(self, request: EmbeddingRequest) -> EmbeddingResponse:
            raise EmbeddingProviderError("Upstream failure during re-index")

    monkeypatch.setattr(
        "app.services.document_ingestion_service.get_embedding_gateway",
        lambda: EmbeddingGateway(provider=FailingEmbedProvider()),
    )

    reindex_res = client.post(
        f"/api/v1/knowledge/documents/{doc_id}/reindex?organization_id={org_id}"
    )
    assert reindex_res.status_code == 200
    assert reindex_res.json()["indexing_status"] == "index_failed"

    # Retrieval must exclude index_failed document even though prior vectors remain
    retriever = VectorRetriever(session=db_session)
    retrieval_res = await retriever.retrieve(
        RetrievalRequest(
            organization_id=uuid.UUID(org_id),
            query=text,
            top_k=5,
            source_ids=[uuid.UUID(source_id)],
        )
    )
    assert retrieval_res.retrieval_count == 0


@pytest.mark.anyio
async def test_upload_and_reindex_with_mocked_gemini_gateway(
    client: TestClient,
    org_and_source: dict[str, str],
    isolated_storage: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    def gemini_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        count = len(body["requests"])
        assert all(item["taskType"] == "RETRIEVAL_DOCUMENT" for item in body["requests"])
        assert all(item["outputDimensionality"] == 384 for item in body["requests"])
        return httpx.Response(
            200,
            json={"embeddings": [{"values": [0.05] * 384} for _ in range(count)]},
        )

    transport = httpx.MockTransport(gemini_handler)
    async with httpx.AsyncClient(transport=transport) as http_client:
        gemini_provider = GeminiEmbeddingProvider(api_key="test-key", client=http_client)
        monkeypatch.setattr(
            "app.services.document_ingestion_service.get_embedding_gateway",
            lambda: EmbeddingGateway(provider=gemini_provider),
        )

        org_id = org_and_source["org_id"]
        source_id = org_and_source["source_id"]

        res = client.post(
            f"/api/v1/knowledge/sources/{source_id}/documents/upload?organization_id={org_id}",
            files={"file": ("gemini_doc.txt", b"Gemini indexed document body.", "text/plain")},
        )
        assert res.status_code == 201
        doc = res.json()
        assert doc["indexing_status"] == "indexed"
        assert doc["chunk_count"] == 1

        reindex_res = client.post(
            f"/api/v1/knowledge/documents/{doc['id']}/reindex?organization_id={org_id}"
        )
        assert reindex_res.status_code == 200
        reindexed = reindex_res.json()
        assert reindexed["indexing_status"] == "indexed"
        assert reindexed["chunk_count"] == 1

        cross_res = client.post(
            f"/api/v1/knowledge/documents/{doc['id']}/reindex?organization_id={uuid.uuid4()}"
        )
        assert cross_res.status_code == 403
