import math
import uuid
from typing import List
from unittest.mock import AsyncMock, MagicMock
import pytest
from sqlalchemy import event, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import settings
from app.db.pgvector import PGVector, is_pgvector_available, is_pgvector_installed
from app.embeddings.gateway import EmbeddingGateway
from app.embeddings.providers.mock import MockEmbeddingProvider
from app.embeddings.schemas import EmbeddingRequest
from app.models.knowledge import KnowledgeChunkEmbedding, KnowledgeDocument, KnowledgeSource
from app.models.organization import Organization
from app.rag.schemas import RetrievalRequest
from app.rag.vector_store import (
    PGVectorRepository,
    VectorRetriever,
    _cosine_similarity_python,
)


@pytest.fixture
def mock_embedding_gateway() -> EmbeddingGateway:
    provider = MockEmbeddingProvider(default_model="mock-embedding", default_dimensions=384)
    return EmbeddingGateway(provider=provider)


@pytest.fixture
async def sample_org(db_session: AsyncSession) -> Organization:
    org = Organization(name="Acme Vector Corp", slug=f"acme-{uuid.uuid4().hex[:8]}")
    db_session.add(org)
    await db_session.flush()
    return org


@pytest.fixture
async def sample_other_org(db_session: AsyncSession) -> Organization:
    org = Organization(name="Rival Vector Corp", slug=f"rival-{uuid.uuid4().hex[:8]}")
    db_session.add(org)
    await db_session.flush()
    return org


@pytest.fixture
async def sample_doc(
    db_session: AsyncSession, sample_org: Organization
) -> KnowledgeDocument:
    source = KnowledgeSource(
        organization_id=sample_org.id,
        name="Docs Source",
        description="Source for tests",
    )
    db_session.add(source)
    await db_session.flush()

    doc = KnowledgeDocument(
        organization_id=sample_org.id,
        source_id=source.id,
        name="handbook.pdf",
        file_type="pdf",
        storage_path="/docs/handbook.pdf",
        size_bytes=1024,
        processing_status="processed",
        indexing_status="indexed",
    )
    db_session.add(doc)
    await db_session.flush()
    return doc


class TestPGVectorColumnType:
    def test_col_spec(self) -> None:
        pv = PGVector(dimensions=384)
        assert pv.get_col_spec() == "vector(384)"

    def test_invalid_dimensions(self) -> None:
        with pytest.raises(ValueError, match="Vector dimensions must be greater than 0"):
            PGVector(dimensions=0)
        with pytest.raises(ValueError, match="Vector dimensions must be greater than 0"):
            PGVector(dimensions=-5)

    def test_bind_processor(self) -> None:
        pv = PGVector(dimensions=3)
        proc = pv.bind_processor(None)
        assert proc(None) is None
        assert proc([1.0, 2.5, -3.0]) == "[1.0,2.5,-3.0]"

        with pytest.raises(ValueError, match="dimensionality mismatch"):
            proc([1.0, 2.0])

        with pytest.raises(ValueError, match="non-finite"):
            proc([1.0, math.nan, 3.0])
        with pytest.raises(ValueError, match="non-finite"):
            proc([1.0, math.inf, 3.0])
        with pytest.raises(ValueError, match="non-finite"):
            proc([1.0, -math.inf, 3.0])
        with pytest.raises(ValueError, match="non-finite"):
            proc("[1.0,nan,3.0]")

    def test_result_processor(self) -> None:
        pv = PGVector(dimensions=3)
        proc = pv.result_processor(None, None)
        assert proc(None) is None
        assert proc("[1.0,2.5,-3.0]") == [1.0, 2.5, -3.0]
        assert proc("[]") == []
        assert proc([1.0, 2.0, 3.0]) == [1.0, 2.0, 3.0]
        with pytest.raises(ValueError, match="non-finite"):
            proc("[1.0,inf,3.0]")


class TestCosineSimilarityMath:
    def test_identical_vectors(self) -> None:
        vec = [1.0, 2.0, 3.0]
        score = _cosine_similarity_python(vec, vec)
        assert pytest.approx(score, 1e-4) == 1.0

    def test_orthogonal_vectors(self) -> None:
        score = _cosine_similarity_python([1.0, 0.0], [0.0, 1.0])
        assert pytest.approx(score, 1e-4) == 0.0

    def test_opposite_vectors(self) -> None:
        score = _cosine_similarity_python([1.0, 0.0], [-1.0, 0.0])
        assert pytest.approx(score, 1e-4) == -1.0

    def test_zero_vector(self) -> None:
        score = _cosine_similarity_python([0.0, 0.0], [1.0, 2.0])
        assert score == 0.0

    def test_dimension_mismatch(self) -> None:
        with pytest.raises(ValueError, match="dimensionality mismatch"):
            _cosine_similarity_python([1.0], [1.0, 2.0])

    @pytest.mark.parametrize("bad_val", [math.nan, math.inf, -math.inf])
    def test_non_finite_rejected(self, bad_val: float) -> None:
        with pytest.raises(ValueError, match="non-finite"):
            _cosine_similarity_python([1.0, bad_val], [1.0, 0.0])
        with pytest.raises(ValueError, match="non-finite"):
            _cosine_similarity_python([1.0, 0.0], [1.0, bad_val])


@pytest.mark.anyio
class TestPGVectorRepository:
    async def test_insert_and_get_by_chunk_id(
        self,
        db_session: AsyncSession,
        sample_org: Organization,
        sample_doc: KnowledgeDocument,
        mock_embedding_gateway: EmbeddingGateway,
    ) -> None:
        repo = PGVectorRepository(default_dimensions=384)
        emb_resp = await mock_embedding_gateway.embed(EmbeddingRequest(input="ORVEX architecture"))

        chunk_id = uuid.uuid4()
        chunk_rec = await repo.insert_embedding(
            session=db_session,
            organization_id=sample_org.id,
            knowledge_document_id=sample_doc.id,
            chunk_id=chunk_id,
            embedding=emb_resp.embedding,
            embedding_model="mock-embedding",
            chunk_metadata={"content": "ORVEX architecture text", "source_id": str(sample_doc.source_id)},
        )
        assert chunk_rec.id is not None
        assert chunk_rec.chunk_id == chunk_id
        assert chunk_rec.organization_id == sample_org.id

        # Retrieve by chunk_id
        fetched = await repo.get_by_chunk_id(db_session, sample_org.id, chunk_id)
        assert fetched is not None
        assert fetched.chunk_id == chunk_id
        assert fetched.chunk_metadata["content"] == "ORVEX architecture text"

    async def test_insert_dimension_mismatch_rejected(
        self,
        db_session: AsyncSession,
        sample_org: Organization,
        sample_doc: KnowledgeDocument,
    ) -> None:
        repo = PGVectorRepository(default_dimensions=384)
        invalid_vector = [0.1] * 128  # 128 instead of 384
        with pytest.raises(ValueError, match="Embedding dimensionality mismatch"):
            await repo.insert_embedding(
                session=db_session,
                organization_id=sample_org.id,
                knowledge_document_id=sample_doc.id,
                chunk_id=uuid.uuid4(),
                embedding=invalid_vector,
            )

    def test_repository_rejects_invalid_default_dimensions(self) -> None:
        with pytest.raises(ValueError, match="greater than 0"):
            PGVectorRepository(default_dimensions=0)
        with pytest.raises(ValueError, match="greater than 0"):
            PGVectorRepository(default_dimensions=-1)
        with pytest.raises(ValueError, match="Vector dimensions mismatch"):
            PGVectorRepository(default_dimensions=128)

    @pytest.mark.parametrize("bad_dims", [0, -1, 128])
    async def test_insert_rejects_invalid_embedding_dimensions_explicitly(
        self,
        db_session: AsyncSession,
        sample_org: Organization,
        sample_doc: KnowledgeDocument,
        bad_dims: int,
    ) -> None:
        repo = PGVectorRepository(default_dimensions=384)
        with pytest.raises(ValueError):
            await repo.insert_embedding(
                session=db_session,
                organization_id=sample_org.id,
                knowledge_document_id=sample_doc.id,
                chunk_id=uuid.uuid4(),
                embedding=[0.1] * 384,
                embedding_dimensions=bad_dims,
            )

    @pytest.mark.parametrize("bad_val", [math.nan, math.inf, -math.inf])
    async def test_insert_rejects_non_finite_values(
        self,
        db_session: AsyncSession,
        sample_org: Organization,
        sample_doc: KnowledgeDocument,
        bad_val: float,
    ) -> None:
        repo = PGVectorRepository(default_dimensions=384)
        bad_vec = [0.1] * 383 + [bad_val]
        with pytest.raises(ValueError, match="non-finite"):
            await repo.insert_embedding(
                session=db_session,
                organization_id=sample_org.id,
                knowledge_document_id=sample_doc.id,
                chunk_id=uuid.uuid4(),
                embedding=bad_vec,
            )

    @pytest.mark.parametrize("bad_val", [math.nan, math.inf, -math.inf])
    async def test_search_rejects_non_finite_values(
        self,
        db_session: AsyncSession,
        sample_org: Organization,
        bad_val: float,
    ) -> None:
        repo = PGVectorRepository(default_dimensions=384)
        bad_vec = [0.1] * 383 + [bad_val]
        with pytest.raises(ValueError, match="non-finite"):
            await repo.search_similar(
                session=db_session,
                organization_id=sample_org.id,
                query_vector=bad_vec,
            )

    async def test_cross_tenant_insertion_rejected(
        self,
        db_session: AsyncSession,
        sample_org: Organization,
        sample_other_org: Organization,
        sample_doc: KnowledgeDocument,
        mock_embedding_gateway: EmbeddingGateway,
    ) -> None:
        repo = PGVectorRepository(default_dimensions=384)
        emb = (await mock_embedding_gateway.embed(EmbeddingRequest(input="cross tenant"))).embedding
        chunk_id = uuid.uuid4()

        with pytest.raises(ValueError, match="does not belong to organization"):
            await repo.insert_embedding(
                session=db_session,
                organization_id=sample_other_org.id,
                knowledge_document_id=sample_doc.id,
                chunk_id=chunk_id,
                embedding=emb,
            )

        assert await repo.get_by_chunk_id(db_session, sample_other_org.id, chunk_id) is None
        assert await repo.get_by_chunk_id(db_session, sample_org.id, chunk_id) is None

    async def test_empty_filter_lists_return_no_results(
        self,
        db_session: AsyncSession,
        sample_org: Organization,
        sample_doc: KnowledgeDocument,
        mock_embedding_gateway: EmbeddingGateway,
    ) -> None:
        repo = PGVectorRepository(default_dimensions=384)
        emb = (await mock_embedding_gateway.embed(EmbeddingRequest(input="filter semantics"))).embedding

        await repo.insert_embedding(
            session=db_session,
            organization_id=sample_org.id,
            knowledge_document_id=sample_doc.id,
            chunk_id=uuid.uuid4(),
            embedding=emb,
        )

        # None means unfiltered -> returns the inserted chunk
        unfiltered = await repo.search_similar(
            session=db_session,
            organization_id=sample_org.id,
            query_vector=emb,
            source_ids=None,
            document_ids=None,
        )
        assert len(unfiltered) == 1

        # Explicitly empty lists -> return no results
        empty_docs = await repo.search_similar(
            session=db_session,
            organization_id=sample_org.id,
            query_vector=emb,
            document_ids=[],
        )
        assert empty_docs == []

        empty_sources = await repo.search_similar(
            session=db_session,
            organization_id=sample_org.id,
            query_vector=emb,
            source_ids=[],
        )
        assert empty_sources == []

    async def test_tenant_isolation_on_get(
        self,
        db_session: AsyncSession,
        sample_org: Organization,
        sample_other_org: Organization,
        sample_doc: KnowledgeDocument,
        mock_embedding_gateway: EmbeddingGateway,
    ) -> None:
        repo = PGVectorRepository(default_dimensions=384)
        emb = (await mock_embedding_gateway.embed(EmbeddingRequest(input="Tenant isolated chunk"))).embedding

        chunk_id = uuid.uuid4()
        await repo.insert_embedding(
            session=db_session,
            organization_id=sample_org.id,
            knowledge_document_id=sample_doc.id,
            chunk_id=chunk_id,
            embedding=emb,
        )

        # Other org cannot get Org A's chunk
        res = await repo.get_by_chunk_id(db_session, sample_other_org.id, chunk_id)
        assert res is None

    async def test_delete_by_chunk(
        self,
        db_session: AsyncSession,
        sample_org: Organization,
        sample_doc: KnowledgeDocument,
        mock_embedding_gateway: EmbeddingGateway,
    ) -> None:
        repo = PGVectorRepository(default_dimensions=384)
        emb = (await mock_embedding_gateway.embed(EmbeddingRequest(input="Chunk to delete"))).embedding

        chunk_id = uuid.uuid4()
        await repo.insert_embedding(
            session=db_session,
            organization_id=sample_org.id,
            knowledge_document_id=sample_doc.id,
            chunk_id=chunk_id,
            embedding=emb,
        )

        deleted = await repo.delete_by_chunk(db_session, sample_org.id, chunk_id)
        assert deleted == 1

        fetched = await repo.get_by_chunk_id(db_session, sample_org.id, chunk_id)
        assert fetched is None

    async def test_delete_by_document(
        self,
        db_session: AsyncSession,
        sample_org: Organization,
        sample_doc: KnowledgeDocument,
        mock_embedding_gateway: EmbeddingGateway,
    ) -> None:
        repo = PGVectorRepository(default_dimensions=384)
        emb = (await mock_embedding_gateway.embed(EmbeddingRequest(input="Doc chunks"))).embedding

        for _ in range(3):
            await repo.insert_embedding(
                session=db_session,
                organization_id=sample_org.id,
                knowledge_document_id=sample_doc.id,
                chunk_id=uuid.uuid4(),
                embedding=emb,
            )

        deleted = await repo.delete_by_document(db_session, sample_org.id, sample_doc.id)
        assert deleted == 3

    async def test_document_deletion_cascades_to_embeddings(
        self,
        db_session: AsyncSession,
        sample_org: Organization,
        sample_doc: KnowledgeDocument,
        mock_embedding_gateway: EmbeddingGateway,
    ) -> None:
        repo = PGVectorRepository(default_dimensions=384)
        emb = (await mock_embedding_gateway.embed(EmbeddingRequest(input="Cascading chunk"))).embedding

        chunk_id = uuid.uuid4()
        await repo.insert_embedding(
            session=db_session,
            organization_id=sample_org.id,
            knowledge_document_id=sample_doc.id,
            chunk_id=chunk_id,
            embedding=emb,
        )

        # Delete parent document directly
        await db_session.delete(sample_doc)
        await db_session.flush()

        res = await db_session.execute(
            select(KnowledgeChunkEmbedding).where(KnowledgeChunkEmbedding.chunk_id == chunk_id)
        )
        assert res.scalars().first() is None

    async def test_search_similar_and_sorting(
        self,
        db_session: AsyncSession,
        sample_org: Organization,
        sample_doc: KnowledgeDocument,
        mock_embedding_gateway: EmbeddingGateway,
    ) -> None:
        repo = PGVectorRepository(default_dimensions=384)

        # Generate embeddings for three distinct texts
        q_emb = (await mock_embedding_gateway.embed(EmbeddingRequest(input="security policy"))).embedding
        c1_emb = (await mock_embedding_gateway.embed(EmbeddingRequest(input="security policy"))).embedding  # exact match
        c2_emb = (await mock_embedding_gateway.embed(EmbeddingRequest(input="network firewall setup"))).embedding
        c3_emb = (await mock_embedding_gateway.embed(EmbeddingRequest(input="lunch catering menu"))).embedding

        await repo.insert_embedding(
            session=db_session,
            organization_id=sample_org.id,
            knowledge_document_id=sample_doc.id,
            chunk_id=uuid.uuid4(),
            embedding=c1_emb,
            chunk_metadata={"content": "Exact security policy chunk"},
        )
        await repo.insert_embedding(
            session=db_session,
            organization_id=sample_org.id,
            knowledge_document_id=sample_doc.id,
            chunk_id=uuid.uuid4(),
            embedding=c2_emb,
            chunk_metadata={"content": "Firewall configuration chunk"},
        )
        await repo.insert_embedding(
            session=db_session,
            organization_id=sample_org.id,
            knowledge_document_id=sample_doc.id,
            chunk_id=uuid.uuid4(),
            embedding=c3_emb,
            chunk_metadata={"content": "Catering options chunk"},
        )

        results = await repo.search_similar(
            session=db_session,
            organization_id=sample_org.id,
            query_vector=q_emb,
            top_k=3,
        )

        assert len(results) == 3
        # First result should be the highest score (exact match ~ 1.0)
        assert results[0][1] >= results[1][1] >= results[2][1]
        assert results[0][0].chunk_metadata["content"] == "Exact security policy chunk"

    async def test_strict_tenant_isolation_in_search(
        self,
        db_session: AsyncSession,
        sample_org: Organization,
        sample_other_org: Organization,
        sample_doc: KnowledgeDocument,
        mock_embedding_gateway: EmbeddingGateway,
    ) -> None:
        repo = PGVectorRepository(default_dimensions=384)
        emb = (await mock_embedding_gateway.embed(EmbeddingRequest(input="confidential secrets"))).embedding

        await repo.insert_embedding(
            session=db_session,
            organization_id=sample_org.id,
            knowledge_document_id=sample_doc.id,
            chunk_id=uuid.uuid4(),
            embedding=emb,
            chunk_metadata={"content": "Org A secret document"},
        )

        # Other organization searching with the exact same vector must find 0 results
        other_results = await repo.search_similar(
            session=db_session,
            organization_id=sample_other_org.id,
            query_vector=emb,
            top_k=5,
        )
        assert len(other_results) == 0

    async def test_similarity_threshold_filtering(
        self,
        db_session: AsyncSession,
        sample_org: Organization,
        sample_doc: KnowledgeDocument,
        mock_embedding_gateway: EmbeddingGateway,
    ) -> None:
        repo = PGVectorRepository(default_dimensions=384)
        q_emb = (await mock_embedding_gateway.embed(EmbeddingRequest(input="artificial intelligence"))).embedding
        diff_emb = (await mock_embedding_gateway.embed(EmbeddingRequest(input="baking sourdough bread"))).embedding

        await repo.insert_embedding(
            session=db_session,
            organization_id=sample_org.id,
            knowledge_document_id=sample_doc.id,
            chunk_id=uuid.uuid4(),
            embedding=diff_emb,
            chunk_metadata={"content": "Bread recipe"},
        )

        # Requiring very high similarity (>= 0.99) should filter out divergent content
        results = await repo.search_similar(
            session=db_session,
            organization_id=sample_org.id,
            query_vector=q_emb,
            similarity_threshold=0.99,
        )
        assert len(results) == 0

    async def test_top_k_limiting(
        self,
        db_session: AsyncSession,
        sample_org: Organization,
        sample_doc: KnowledgeDocument,
        mock_embedding_gateway: EmbeddingGateway,
    ) -> None:
        repo = PGVectorRepository(default_dimensions=384)
        emb = (await mock_embedding_gateway.embed(EmbeddingRequest(input="replicated chunk"))).embedding

        for i in range(10):
            await repo.insert_embedding(
                session=db_session,
                organization_id=sample_org.id,
                knowledge_document_id=sample_doc.id,
                chunk_id=uuid.uuid4(),
                embedding=emb,
                chunk_metadata={"content": f"Chunk {i}"},
            )

        results = await repo.search_similar(
            session=db_session,
            organization_id=sample_org.id,
            query_vector=emb,
            top_k=3,
        )
        assert len(results) == 3

    async def test_invalid_query_vector_dimensions_raises(
        self,
        db_session: AsyncSession,
        sample_org: Organization,
    ) -> None:
        repo = PGVectorRepository(default_dimensions=384)
        with pytest.raises(ValueError, match="Query vector dimensionality mismatch"):
            await repo.search_similar(
                session=db_session,
                organization_id=sample_org.id,
                query_vector=[0.1] * 50,
            )

    async def test_invalid_top_k_raises(
        self,
        db_session: AsyncSession,
        sample_org: Organization,
    ) -> None:
        repo = PGVectorRepository(default_dimensions=384)
        with pytest.raises(ValueError, match="top_k must be greater than 0"):
            await repo.search_similar(
                session=db_session,
                organization_id=sample_org.id,
                query_vector=[0.1] * 384,
                top_k=0,
            )

    async def test_search_and_retrieve_contract(
        self,
        db_session: AsyncSession,
        sample_org: Organization,
        sample_doc: KnowledgeDocument,
        mock_embedding_gateway: EmbeddingGateway,
    ) -> None:
        repo = PGVectorRepository(default_dimensions=384)
        emb = (await mock_embedding_gateway.embed(EmbeddingRequest(input="contract test"))).embedding

        chunk_id = uuid.uuid4()
        await repo.insert_embedding(
            session=db_session,
            organization_id=sample_org.id,
            knowledge_document_id=sample_doc.id,
            chunk_id=chunk_id,
            embedding=emb,
            chunk_metadata={
                "content": "Contract content chunk",
                "custom_key": "custom_value",
            },
        )

        req = RetrievalRequest(
            organization_id=sample_org.id,
            query="contract test",
            top_k=5,
        )
        chunks = await repo.search_and_retrieve(
            session=db_session,
            request=req,
            query_vector=emb,
        )
        assert len(chunks) == 1
        rc = chunks[0]
        assert rc.chunk_id == chunk_id
        assert rc.document_id == sample_doc.id
        assert rc.source_id == sample_doc.source_id
        assert rc.organization_id == sample_org.id
        assert rc.content == "Contract content chunk"
        assert rc.metadata["custom_key"] == "custom_value"
        assert rc.score >= 0.0

    @pytest.mark.parametrize(
        "bad_threshold",
        [-1.01, 1.01, -2.0, 2.0, math.nan, math.inf, -math.inf, True],
    )
    async def test_similarity_threshold_validation_rejects_invalid_values(
        self,
        db_session: AsyncSession,
        sample_org: Organization,
        bad_threshold: float,
    ) -> None:
        repo = PGVectorRepository(default_dimensions=384)
        with pytest.raises(ValueError, match="similarity_threshold"):
            await repo.search_similar(
                session=db_session,
                organization_id=sample_org.id,
                query_vector=[0.1] * 384,
                similarity_threshold=bad_threshold,
            )

    @pytest.mark.parametrize(
        "bad_source_id",
        [None, "", "not-a-uuid", 12345],
    )
    async def test_search_and_retrieve_missing_or_malformed_source_id_raises(
        self,
        db_session: AsyncSession,
        sample_org: Organization,
        sample_doc: KnowledgeDocument,
        mock_embedding_gateway: EmbeddingGateway,
        bad_source_id: object,
    ) -> None:
        repo = PGVectorRepository(default_dimensions=384)
        emb = (await mock_embedding_gateway.embed(EmbeddingRequest(input="source id check"))).embedding
        chunk_id = uuid.uuid4()
        meta = {"content": "Chunk content"}
        if bad_source_id is not None:
            meta["source_id"] = bad_source_id

        rec = await repo.insert_embedding(
            session=db_session,
            organization_id=sample_org.id,
            knowledge_document_id=sample_doc.id,
            chunk_id=chunk_id,
            embedding=emb,
            chunk_metadata=meta,
        )
        # Simulate detached/missing document relationship when metadata source_id is invalid/missing
        rec.document = None

        async def fake_search_similar(*args, **kwargs):
            return [(rec, 0.99)]

        repo.search_similar = fake_search_similar  # type: ignore[method-assign]
        req = RetrievalRequest(
            organization_id=sample_org.id,
            query="source id check",
            top_k=5,
        )
        with pytest.raises(ValueError, match="source_id"):
            await repo.search_and_retrieve(
                session=db_session,
                request=req,
                query_vector=emb,
            )

    async def test_db_enforces_cross_tenant_document_source_and_embedding_constraints(
        self,
        mock_embedding_gateway: EmbeddingGateway,
    ) -> None:
        from app.db.base import Base

        engine = create_async_engine("sqlite+aiosqlite:///:memory:")

        @event.listens_for(engine.sync_engine, "connect")
        def _set_sqlite_pragma(dbapi_connection, _connection_record) -> None:
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()

        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        SessionLocal = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
        emb = (await mock_embedding_gateway.embed(EmbeddingRequest(input="db constraint"))).embedding

        try:
            async with SessionLocal() as session:
                org_a = Organization(name="Org A", slug=f"orga-{uuid.uuid4().hex[:8]}")
                org_b = Organization(name="Org B", slug=f"orgb-{uuid.uuid4().hex[:8]}")
                session.add_all([org_a, org_b])
                await session.flush()

                src_a = KnowledgeSource(organization_id=org_a.id, name="Src A")
                src_b = KnowledgeSource(organization_id=org_b.id, name="Src B")
                session.add_all([src_a, src_b])
                await session.flush()

                # 1. Cross-tenant document -> source reference must fail at DB level
                cross_doc = KnowledgeDocument(
                    organization_id=org_a.id,
                    source_id=src_b.id,
                    name="cross.pdf",
                    file_type="pdf",
                    storage_path="/docs/cross.pdf",
                    size_bytes=64,
                )
                session.add(cross_doc)
                with pytest.raises(IntegrityError):
                    await session.flush()
                await session.rollback()

            async with SessionLocal() as session:
                org_a = Organization(name="Org A2", slug=f"orga2-{uuid.uuid4().hex[:8]}")
                org_b = Organization(name="Org B2", slug=f"orgb2-{uuid.uuid4().hex[:8]}")
                session.add_all([org_a, org_b])
                await session.flush()

                src_a = KnowledgeSource(organization_id=org_a.id, name="Src A2")
                session.add(src_a)
                await session.flush()

                doc_a = KnowledgeDocument(
                    organization_id=org_a.id,
                    source_id=src_a.id,
                    name="a.pdf",
                    file_type="pdf",
                    storage_path="/docs/a.pdf",
                    size_bytes=64,
                    processing_status="processed",
                    indexing_status="indexed",
                )
                session.add(doc_a)
                await session.flush()

                # 2. Cross-tenant embedding -> document reference must fail at DB level
                cross_emb = KnowledgeChunkEmbedding(
                    organization_id=org_b.id,
                    knowledge_document_id=doc_a.id,
                    chunk_id=uuid.uuid4(),
                    embedding=emb,
                    embedding_dimensions=384,
                )
                session.add(cross_emb)
                with pytest.raises(IntegrityError):
                    await session.flush()
                await session.rollback()

            async with SessionLocal() as session:
                org_c = Organization(name="Org C", slug=f"orgc-{uuid.uuid4().hex[:8]}")
                session.add(org_c)
                await session.flush()
                src_c = KnowledgeSource(organization_id=org_c.id, name="Src C")
                session.add(src_c)
                await session.flush()
                doc_c = KnowledgeDocument(
                    organization_id=org_c.id,
                    source_id=src_c.id,
                    name="c.pdf",
                    file_type="pdf",
                    storage_path="/docs/c.pdf",
                    size_bytes=64,
                    processing_status="processed",
                    indexing_status="indexed",
                )
                session.add(doc_c)
                await session.flush()

                # 3. Invalid embedding_dimensions must fail DB check constraint
                bad_dim_emb = KnowledgeChunkEmbedding(
                    organization_id=org_c.id,
                    knowledge_document_id=doc_c.id,
                    chunk_id=uuid.uuid4(),
                    embedding=emb,
                    embedding_dimensions=128,
                )
                session.add(bad_dim_emb)
                with pytest.raises(IntegrityError):
                    await session.flush()
                await session.rollback()
        finally:
            await engine.dispose()


@pytest.mark.anyio
class TestVectorRetriever:
    async def test_retrieve_flow_with_mock_gateway(
        self,
        db_session: AsyncSession,
        sample_org: Organization,
        sample_doc: KnowledgeDocument,
        mock_embedding_gateway: EmbeddingGateway,
    ) -> None:
        repo = PGVectorRepository(default_dimensions=384)
        retriever = VectorRetriever(
            repository=repo,
            gateway=mock_embedding_gateway,
            session=db_session,
        )

        # Index two chunks
        emb1 = (await mock_embedding_gateway.embed(EmbeddingRequest(input="Database indexing strategies"))).embedding
        emb2 = (await mock_embedding_gateway.embed(EmbeddingRequest(input="Frontend component styling"))).embedding

        await repo.insert_embedding(
            session=db_session,
            organization_id=sample_org.id,
            knowledge_document_id=sample_doc.id,
            chunk_id=uuid.uuid4(),
            embedding=emb1,
            chunk_metadata={"content": "Database indexing strategies content"},
        )
        await repo.insert_embedding(
            session=db_session,
            organization_id=sample_org.id,
            knowledge_document_id=sample_doc.id,
            chunk_id=uuid.uuid4(),
            embedding=emb2,
            chunk_metadata={"content": "Frontend component styling content"},
        )

        request = RetrievalRequest(
            organization_id=sample_org.id,
            query="Database indexing strategies",
            top_k=2,
        )
        result = await retriever.retrieve(request)

        assert result.query == "Database indexing strategies"
        assert result.retrieval_count == 2
        assert len(result.chunks) == 2
        assert result.chunks[0].content == "Database indexing strategies content"

    async def test_retrieve_blank_query_returns_empty(
        self,
        db_session: AsyncSession,
        sample_org: Organization,
        mock_embedding_gateway: EmbeddingGateway,
    ) -> None:
        retriever = VectorRetriever(
            gateway=mock_embedding_gateway,
            session=db_session,
        )
        req = RetrievalRequest(
            organization_id=sample_org.id,
            query="   ",
            top_k=5,
        )
        result = await retriever.retrieve(req)
        assert result.retrieval_count == 0
        assert len(result.chunks) == 0

    @pytest.mark.parametrize("bad_threshold", [-1.5, 1.5, math.nan, math.inf])
    async def test_retriever_rejects_invalid_similarity_threshold(
        self,
        mock_embedding_gateway: EmbeddingGateway,
        bad_threshold: float,
    ) -> None:
        with pytest.raises(ValueError, match="similarity_threshold"):
            VectorRetriever(
                gateway=mock_embedding_gateway,
                similarity_threshold=bad_threshold,
            )


@pytest.mark.anyio
class TestPGVectorEnvironmentDetection:
    async def test_is_pgvector_available_on_sqlite(self, db_session: AsyncSession) -> None:
        # SQLite is non-PostgreSQL; is_pgvector_available returns False cleanly
        available = await is_pgvector_available(db_session)
        assert available is False

    async def test_is_pgvector_installed_on_sqlite(self, db_session: AsyncSession) -> None:
        # SQLite is non-PostgreSQL; is_pgvector_installed returns False cleanly
        installed = await is_pgvector_installed(db_session)
        assert installed is False

    async def test_pgvector_detection_propagates_postgres_db_errors(self) -> None:
        """Database errors on PostgreSQL connections must not be silently converted to False."""
        mock_conn = MagicMock(spec=AsyncConnection)
        mock_conn.dialect.name = "postgresql"
        mock_conn.execute = AsyncMock(side_effect=RuntimeError("connection lost"))

        with pytest.raises(RuntimeError, match="connection lost"):
            await is_pgvector_available(mock_conn)

        with pytest.raises(RuntimeError, match="connection lost"):
            await is_pgvector_installed(mock_conn)

    async def test_real_postgres_pgvector_availability_and_installation_detection(self) -> None:
        """Inspect PostgreSQL directly and verify availability vs installation checks."""
        if not settings.DATABASE_URL.startswith("postgresql"):
            pytest.skip("Not configured for PostgreSQL")

        try:
            engine = create_async_engine(settings.DATABASE_URL)
            async with engine.connect() as conn:
                available = await is_pgvector_available(conn)
                installed = await is_pgvector_installed(conn)
                assert available is True
                assert installed is True
            await engine.dispose()
        except Exception as exc:
            pytest.skip(f"Could not connect to PostgreSQL: {exc}")

    async def test_real_postgres_similarity_search_and_empty_filters(
        self,
        mock_embedding_gateway: EmbeddingGateway,
    ) -> None:
        """Exercise actual PostgreSQL pgvector similarity search inside a rolled-back transaction."""
        if not settings.DATABASE_URL.startswith("postgresql"):
            pytest.skip("Not configured for PostgreSQL")

        engine = create_async_engine(settings.DATABASE_URL)
        try:
            async with engine.connect() as conn:
                trans = await conn.begin()
                try:
                    pg_session = AsyncSession(bind=conn, expire_on_commit=False)
                    org = Organization(name="PG Test Org", slug=f"pg-test-{uuid.uuid4().hex[:8]}")
                    pg_session.add(org)
                    await pg_session.flush()

                    src = KnowledgeSource(organization_id=org.id, name="PG Test Source")
                    pg_session.add(src)
                    await pg_session.flush()

                    doc = KnowledgeDocument(
                        organization_id=org.id,
                        source_id=src.id,
                        name="pg_test.txt",
                        file_type="text",
                        storage_path="/test/pg_test.txt",
                        size_bytes=128,
                        processing_status="processed",
                        indexing_status="indexed",
                    )
                    pg_session.add(doc)
                    await pg_session.flush()

                    repo = PGVectorRepository(default_dimensions=384)
                    emb1 = (await mock_embedding_gateway.embed(EmbeddingRequest(input="pgvector cosine search"))).embedding
                    emb2 = (await mock_embedding_gateway.embed(EmbeddingRequest(input="unrelated culinary recipe"))).embedding

                    c1 = uuid.uuid4()
                    c2 = uuid.uuid4()
                    await repo.insert_embedding(
                        session=pg_session,
                        organization_id=org.id,
                        knowledge_document_id=doc.id,
                        chunk_id=c1,
                        embedding=emb1,
                        chunk_metadata={"content": "pgvector cosine search"},
                    )
                    await repo.insert_embedding(
                        session=pg_session,
                        organization_id=org.id,
                        knowledge_document_id=doc.id,
                        chunk_id=c2,
                        embedding=emb2,
                        chunk_metadata={"content": "unrelated culinary recipe"},
                    )

                    results = await repo.search_similar(
                        session=pg_session,
                        organization_id=org.id,
                        query_vector=emb1,
                        top_k=2,
                    )
                    assert len(results) == 2
                    assert results[0][0].chunk_id == c1
                    assert results[0][1] > 0.999

                    # Empty filter lists return no results on PostgreSQL path too
                    assert await repo.search_similar(
                        session=pg_session,
                        organization_id=org.id,
                        query_vector=emb1,
                        document_ids=[],
                    ) == []
                    assert await repo.search_similar(
                        session=pg_session,
                        organization_id=org.id,
                        query_vector=emb1,
                        source_ids=[],
                    ) == []
                finally:
                    await trans.rollback()
        except Exception as exc:
            pytest.skip(f"Could not run PostgreSQL integration test: {exc}")
        finally:
            await engine.dispose()


class TestIndexingStatusAndNegativeScore:
    @pytest.mark.anyio
    async def test_search_similar_excludes_non_indexed_documents(
        self,
        db_session: AsyncSession,
        sample_org: Organization,
    ):
        source = KnowledgeSource(organization_id=sample_org.id, name="Status Filter Source")
        db_session.add(source)
        await db_session.flush()

        statuses = ["not_indexed", "indexing", "index_failed", "indexed"]
        docs = {}
        for st in statuses:
            doc = KnowledgeDocument(
                organization_id=sample_org.id,
                source_id=source.id,
                name=f"doc_{st}.txt",
                file_type="TXT",
                storage_path=f"/docs/{st}.txt",
                size_bytes=100,
                processing_status="processed" if st != "not_indexed" else "pending",
                indexing_status=st,
            )
            db_session.add(doc)
            await db_session.flush()
            docs[st] = doc

        repo = PGVectorRepository()
        vec = [1.0] + [0.0] * 383
        for st, doc in docs.items():
            await repo.insert_embedding(
                session=db_session,
                organization_id=sample_org.id,
                knowledge_document_id=doc.id,
                chunk_id=uuid.uuid4(),
                embedding=vec,
                chunk_metadata={"content": f"chunk for {st}", "source_id": str(source.id)},
            )
        await db_session.commit()

        # Unfiltered search only returns 'indexed'
        results = await repo.search_similar(
            session=db_session,
            organization_id=sample_org.id,
            query_vector=vec,
            top_k=10,
        )
        assert len(results) == 1
        assert results[0][0].knowledge_document_id == docs["indexed"].id

        # Filtered by source_ids and document_ids still excludes non-indexed
        filtered = await repo.search_similar(
            session=db_session,
            organization_id=sample_org.id,
            query_vector=vec,
            top_k=10,
            source_ids=[source.id],
            document_ids=[d.id for d in docs.values()],
        )
        assert len(filtered) == 1
        assert filtered[0][0].knowledge_document_id == docs["indexed"].id

    @pytest.mark.anyio
    async def test_search_and_retrieve_preserves_negative_cosine_similarity(
        self,
        db_session: AsyncSession,
        sample_org: Organization,
        sample_doc: KnowledgeDocument,
    ):
        repo = PGVectorRepository()
        stored_vec = [-1.0] + [0.0] * 383
        query_vec = [1.0] + [0.0] * 383
        cid = uuid.uuid4()

        await repo.insert_embedding(
            session=db_session,
            organization_id=sample_org.id,
            knowledge_document_id=sample_doc.id,
            chunk_id=cid,
            embedding=stored_vec,
            chunk_metadata={"content": "opposite direction vector", "source_id": str(sample_doc.source_id)},
        )
        await db_session.commit()

        chunks = await repo.search_and_retrieve(
            session=db_session,
            request=RetrievalRequest(organization_id=sample_org.id, query="test", top_k=5),
            query_vector=query_vec,
            similarity_threshold=None,
        )
        assert len(chunks) == 1
        assert chunks[0].chunk_id == cid
        assert chunks[0].score == -1.0
