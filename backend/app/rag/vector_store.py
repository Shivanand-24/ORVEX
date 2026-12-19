import math
import uuid
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple, Union

from sqlalchemy import delete, func, literal, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from app.core.config import settings
from app.db.pgvector import validate_vector_values
from app.db.session import AsyncSessionLocal
from app.embeddings.gateway import EmbeddingGateway, get_embedding_gateway
from app.embeddings.schemas import EmbeddingRequest
from app.models.knowledge import KnowledgeChunkEmbedding, KnowledgeDocument
from app.rag.interfaces import BaseRetriever
from app.rag.schemas import RetrievalChunk, RetrievalRequest, RetrievalResult


def _cosine_similarity_python(vec_a: Sequence[float], vec_b: Sequence[float]) -> float:
    """Compute cosine similarity between two float vectors in Python."""
    if len(vec_a) != len(vec_b):
        raise ValueError(
            f"Vector dimensionality mismatch: {len(vec_a)} vs {len(vec_b)}"
        )
    clean_a = validate_vector_values(vec_a, len(vec_a), label="Vector A")
    clean_b = validate_vector_values(vec_b, len(vec_b), label="Vector B")
    dot = sum(a * b for a, b in zip(clean_a, clean_b))
    norm_a = math.sqrt(sum(a * a for a in clean_a))
    norm_b = math.sqrt(sum(b * b for b in clean_b))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return dot / (norm_a * norm_b)


class PGVectorRepository:
    """Repository managing vector embeddings storage, cascading, and similarity search.

    Strictly enforces tenant isolation by requiring organization_id on every operation.
    Leverages native PostgreSQL pgvector cosine distance operators (<=>) when running
    against PostgreSQL, with automatic deterministic fallback for dialects lacking pgvector.
    """

    def __init__(self, default_dimensions: int = settings.EMBEDDING_DIMENSIONS) -> None:
        if (
            not isinstance(default_dimensions, int)
            or isinstance(default_dimensions, bool)
            or default_dimensions <= 0
        ):
            raise ValueError(
                f"Vector dimensions must be greater than 0, got {default_dimensions}"
            )
        if default_dimensions != settings.EMBEDDING_DIMENSIONS:
            raise ValueError(
                f"Vector dimensions mismatch: configured {settings.EMBEDDING_DIMENSIONS}, got {default_dimensions}"
            )
        self.default_dimensions = default_dimensions

    async def insert_embedding(
        self,
        session: AsyncSession,
        organization_id: uuid.UUID,
        knowledge_document_id: uuid.UUID,
        chunk_id: uuid.UUID,
        embedding: List[float],
        embedding_model: str = "mock-embedding",
        embedding_dimensions: Optional[int] = None,
        chunk_metadata: Optional[Dict[str, Any]] = None,
    ) -> KnowledgeChunkEmbedding:
        """Insert and persist a chunk embedding with strict tenant scoping."""
        if embedding_dimensions is not None:
            if (
                not isinstance(embedding_dimensions, int)
                or isinstance(embedding_dimensions, bool)
                or embedding_dimensions <= 0
            ):
                raise ValueError(
                    f"Invalid embedding_dimensions: expected positive integer, got {embedding_dimensions}"
                )
            if embedding_dimensions != self.default_dimensions:
                raise ValueError(
                    f"Embedding dimension mismatch: expected {self.default_dimensions}, got {embedding_dimensions}"
                )

        validated_embedding = validate_vector_values(
            embedding, self.default_dimensions, label="Embedding"
        )

        # Verify parent document exists and belongs to the same organization
        doc_stmt = select(KnowledgeDocument.id).where(
            KnowledgeDocument.id == knowledge_document_id,
            KnowledgeDocument.organization_id == organization_id,
        )
        doc_res = await session.execute(doc_stmt)
        if doc_res.scalar_one_or_none() is None:
            raise ValueError(
                f"KnowledgeDocument {knowledge_document_id} does not belong to organization {organization_id}"
            )

        chunk_embedding = KnowledgeChunkEmbedding(
            organization_id=organization_id,
            knowledge_document_id=knowledge_document_id,
            chunk_id=chunk_id,
            embedding=validated_embedding,
            embedding_model=embedding_model,
            embedding_dimensions=self.default_dimensions,
            chunk_metadata=chunk_metadata or {},
        )
        session.add(chunk_embedding)
        await session.flush()
        return chunk_embedding

    async def insert_embeddings_batch(
        self,
        session: AsyncSession,
        organization_id: uuid.UUID,
        knowledge_document_id: uuid.UUID,
        items: Sequence[Tuple[uuid.UUID, List[float], Optional[Dict[str, Any]]]],
        embedding_model: str = "mock-embedding",
        embedding_dimensions: Optional[int] = None,
    ) -> List[KnowledgeChunkEmbedding]:
        """Batch-insert validated chunk embeddings with strict tenant scoping."""
        if not items:
            return []

        if embedding_dimensions is not None:
            if (
                not isinstance(embedding_dimensions, int)
                or isinstance(embedding_dimensions, bool)
                or embedding_dimensions <= 0
            ):
                raise ValueError(
                    f"Invalid embedding_dimensions: expected positive integer, got {embedding_dimensions}"
                )
            if embedding_dimensions != self.default_dimensions:
                raise ValueError(
                    f"Embedding dimension mismatch: expected {self.default_dimensions}, got {embedding_dimensions}"
                )

        doc_stmt = select(KnowledgeDocument.id).where(
            KnowledgeDocument.id == knowledge_document_id,
            KnowledgeDocument.organization_id == organization_id,
        )
        doc_res = await session.execute(doc_stmt)
        if doc_res.scalar_one_or_none() is None:
            raise ValueError(
                f"KnowledgeDocument {knowledge_document_id} does not belong to organization {organization_id}"
            )

        records: List[KnowledgeChunkEmbedding] = []
        for chunk_id, embedding, chunk_metadata in items:
            validated_embedding = validate_vector_values(
                embedding, self.default_dimensions, label="Embedding"
            )
            records.append(
                KnowledgeChunkEmbedding(
                    organization_id=organization_id,
                    knowledge_document_id=knowledge_document_id,
                    chunk_id=chunk_id,
                    embedding=validated_embedding,
                    embedding_model=embedding_model,
                    embedding_dimensions=self.default_dimensions,
                    chunk_metadata=chunk_metadata or {},
                )
            )

        session.add_all(records)
        await session.flush()
        return records

    async def get_by_chunk_id(
        self,
        session: AsyncSession,
        organization_id: uuid.UUID,
        chunk_id: uuid.UUID,
    ) -> Optional[KnowledgeChunkEmbedding]:
        """Fetch a specific chunk embedding enforcing tenant scoping."""
        stmt = (
            select(KnowledgeChunkEmbedding)
            .options(joinedload(KnowledgeChunkEmbedding.document))
            .where(
                KnowledgeChunkEmbedding.organization_id == organization_id,
                KnowledgeChunkEmbedding.chunk_id == chunk_id,
            )
        )
        result = await session.execute(stmt)
        return result.scalars().first()

    async def delete_by_document(
        self,
        session: AsyncSession,
        organization_id: uuid.UUID,
        knowledge_document_id: uuid.UUID,
    ) -> int:
        """Delete all chunk embeddings associated with a document within a tenant."""
        stmt = delete(KnowledgeChunkEmbedding).where(
            KnowledgeChunkEmbedding.organization_id == organization_id,
            KnowledgeChunkEmbedding.knowledge_document_id == knowledge_document_id,
        )
        result = await session.execute(stmt)
        await session.flush()
        return result.rowcount

    async def delete_by_chunk(
        self,
        session: AsyncSession,
        organization_id: uuid.UUID,
        chunk_id: uuid.UUID,
    ) -> int:
        """Delete a single chunk embedding within a tenant."""
        stmt = delete(KnowledgeChunkEmbedding).where(
            KnowledgeChunkEmbedding.organization_id == organization_id,
            KnowledgeChunkEmbedding.chunk_id == chunk_id,
        )
        result = await session.execute(stmt)
        await session.flush()
        return result.rowcount

    @staticmethod
    def _apply_scope_filters(
        stmt: Any,
        organization_id: uuid.UUID,
        document_ids: Optional[Sequence[uuid.UUID]],
        source_ids: Optional[Sequence[uuid.UUID]],
    ) -> Any:
        stmt = stmt.join(
            KnowledgeDocument,
            KnowledgeChunkEmbedding.knowledge_document_id == KnowledgeDocument.id,
        ).where(
            KnowledgeDocument.organization_id == organization_id,
            KnowledgeDocument.indexing_status == "indexed",
        )
        if document_ids is not None:
            stmt = stmt.where(
                KnowledgeChunkEmbedding.knowledge_document_id.in_(document_ids)
            )
        if source_ids is not None:
            stmt = stmt.where(
                KnowledgeDocument.source_id.in_(source_ids),
            )
        return stmt

    @staticmethod
    def _validate_similarity_threshold(similarity_threshold: Optional[float]) -> Optional[float]:
        if similarity_threshold is None:
            return None
        if (
            isinstance(similarity_threshold, bool)
            or not isinstance(similarity_threshold, (int, float))
            or not math.isfinite(float(similarity_threshold))
            or float(similarity_threshold) < -1.0
            or float(similarity_threshold) > 1.0
        ):
            raise ValueError(
                f"similarity_threshold must be a finite number within [-1.0, 1.0], got {similarity_threshold}"
            )
        return float(similarity_threshold)

    async def search_similar(
        self,
        session: AsyncSession,
        organization_id: uuid.UUID,
        query_vector: List[float],
        top_k: int = 5,
        similarity_threshold: Optional[float] = None,
        source_ids: Optional[Sequence[uuid.UUID]] = None,
        document_ids: Optional[Sequence[uuid.UUID]] = None,
    ) -> List[Tuple[KnowledgeChunkEmbedding, float]]:
        """Perform dense vector similarity search enforcing tenant isolation.

        Returns tuples of (KnowledgeChunkEmbedding, similarity_score) sorted descending by score.
        """
        if not isinstance(top_k, int) or isinstance(top_k, bool) or top_k <= 0:
            raise ValueError(f"top_k must be greater than 0, got {top_k}")
        similarity_threshold = self._validate_similarity_threshold(similarity_threshold)
        validated_query = validate_vector_values(
            query_vector, self.default_dimensions, label="Query vector"
        )

        # Explicitly empty filter lists match no records (unlike None, which means unfiltered)
        if document_ids is not None and len(document_ids) == 0:
            return []
        if source_ids is not None and len(source_ids) == 0:
            return []

        dialect_name = session.bind.dialect.name if session.bind else ""

        if dialect_name == "postgresql":
            # PostgreSQL pgvector native similarity search using <=> cosine distance operator
            query_vec_str = f"[{','.join(str(x) for x in validated_query)}]"
            distance_expr = KnowledgeChunkEmbedding.embedding.op("<=>")(query_vec_str)
            similarity_expr = (literal(1.0) - distance_expr).label("similarity")

            stmt = (
                select(KnowledgeChunkEmbedding, similarity_expr)
                .options(joinedload(KnowledgeChunkEmbedding.document))
                .where(KnowledgeChunkEmbedding.organization_id == organization_id)
            )
            stmt = self._apply_scope_filters(
                stmt, organization_id, document_ids, source_ids
            )

            if similarity_threshold is not None:
                stmt = stmt.where(similarity_expr >= similarity_threshold)

            stmt = stmt.order_by(distance_expr.asc()).limit(top_k)

            res = await session.execute(stmt)
            return [(row[0], float(row[1])) for row in res.all()]

        else:
            # Deterministic dialect-agnostic in-engine similarity computation (e.g. SQLite test engine)
            stmt = (
                select(KnowledgeChunkEmbedding)
                .options(joinedload(KnowledgeChunkEmbedding.document))
                .where(KnowledgeChunkEmbedding.organization_id == organization_id)
            )
            stmt = self._apply_scope_filters(
                stmt, organization_id, document_ids, source_ids
            )

            res = await session.execute(stmt)
            records = res.scalars().all()

            scored: List[Tuple[KnowledgeChunkEmbedding, float]] = []
            for record in records:
                score = _cosine_similarity_python(validated_query, record.embedding)
                if similarity_threshold is not None and score < similarity_threshold:
                    continue
                scored.append((record, score))

            scored.sort(key=lambda item: (-item[1], str(item[0].chunk_id)))
            return scored[:top_k]

    async def search_and_retrieve(
        self,
        session: AsyncSession,
        request: RetrievalRequest,
        query_vector: List[float],
        similarity_threshold: Optional[float] = None,
    ) -> List[RetrievalChunk]:
        """Search similar chunks and map them to Phase 4A RetrievalChunk schemas."""
        results = await self.search_similar(
            session=session,
            organization_id=request.organization_id,
            query_vector=query_vector,
            top_k=request.top_k,
            similarity_threshold=similarity_threshold,
            source_ids=request.source_ids,
            document_ids=request.document_ids,
        )

        retrieval_chunks: List[RetrievalChunk] = []
        for embedding_record, score in results:
            content = embedding_record.chunk_metadata.get("content", "")
            raw_source_id = embedding_record.chunk_metadata.get("source_id")
            if raw_source_id is None or raw_source_id == "":
                raw_source_id = (
                    embedding_record.document.source_id
                    if embedding_record.document is not None
                    else None
                )

            if raw_source_id is None:
                raise ValueError(
                    f"Missing source_id for chunk {embedding_record.chunk_id} "
                    f"(document {embedding_record.knowledge_document_id})"
                )

            if isinstance(raw_source_id, uuid.UUID):
                source_id = raw_source_id
            elif isinstance(raw_source_id, str):
                try:
                    source_id = uuid.UUID(raw_source_id)
                except ValueError as exc:
                    raise ValueError(
                        f"Invalid source_id {raw_source_id!r} for chunk {embedding_record.chunk_id}"
                    ) from exc
            else:
                raise ValueError(
                    f"Invalid source_id type {type(raw_source_id).__name__} for chunk {embedding_record.chunk_id}"
                )

            clean_meta = {
                k: v
                for k, v in embedding_record.chunk_metadata.items()
                if k not in ("content", "source_id")
            }

            retrieval_chunks.append(
                RetrievalChunk(
                    chunk_id=embedding_record.chunk_id,
                    document_id=embedding_record.knowledge_document_id,
                    source_id=source_id,
                    organization_id=embedding_record.organization_id,
                    content=content,
                    metadata=clean_meta,
                    score=round(score, 4),
                )
            )

        return retrieval_chunks


class VectorRetriever(BaseRetriever):
    """Dense vector retriever implementing BaseRetriever using PGVectorRepository and EmbeddingGateway."""

    def __init__(
        self,
        repository: Optional[PGVectorRepository] = None,
        gateway: Optional[EmbeddingGateway] = None,
        session: Optional[AsyncSession] = None,
        session_factory: Optional[Callable[[], AsyncSession]] = None,
        similarity_threshold: Optional[float] = None,
    ) -> None:
        self.repository = repository or PGVectorRepository()
        self.gateway = gateway or get_embedding_gateway()
        self.session = session
        self.session_factory = session_factory
        self.similarity_threshold = PGVectorRepository._validate_similarity_threshold(
            similarity_threshold
        )

    async def retrieve(self, request: RetrievalRequest) -> RetrievalResult:
        """Execute dense vector retrieval for the given query request."""
        trimmed_query = request.query.strip()
        if not trimmed_query:
            return RetrievalResult(
                chunks=[],
                query=request.query,
                retrieval_count=0,
            )

        embedding_resp = await self.gateway.embed(
            EmbeddingRequest(
                input=trimmed_query,
                dimensions=self.repository.default_dimensions,
            )
        )
        query_vector = embedding_resp.embedding

        if self.session is not None:
            chunks = await self.repository.search_and_retrieve(
                session=self.session,
                request=request,
                query_vector=query_vector,
                similarity_threshold=self.similarity_threshold,
            )
        elif self.session_factory is not None:
            async with self.session_factory() as session:
                chunks = await self.repository.search_and_retrieve(
                    session=session,
                    request=request,
                    query_vector=query_vector,
                    similarity_threshold=self.similarity_threshold,
                )
        else:
            async with AsyncSessionLocal() as session:
                chunks = await self.repository.search_and_retrieve(
                    session=session,
                    request=request,
                    query_vector=query_vector,
                    similarity_threshold=self.similarity_threshold,
                )

        return RetrievalResult(
            chunks=chunks,
            query=request.query,
            retrieval_count=len(chunks),
        )


# Default singleton instance
pg_vector_repository = PGVectorRepository()
