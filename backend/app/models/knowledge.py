import uuid
from typing import List, TYPE_CHECKING
from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    JSON,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.pgvector import PGVector
from app.models.base import Base, TimestampMixin

# Dialect-agnostic JSON type that compiles as JSONB on PostgreSQL and JSON on SQLite
JSONType = JSON().with_variant(JSONB, "postgresql")

if TYPE_CHECKING:
    from app.models.organization import Organization


class KnowledgeSource(Base, TimestampMixin):
    """Knowledge Source entity representing a document collection."""

    __tablename__ = "knowledge_sources"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Table constraints and indexes
    __table_args__ = (
        UniqueConstraint("id", "organization_id", name="uq_knowledge_sources_id_org"),
    )

    # Relationships
    organization: Mapped["Organization"] = relationship("Organization", back_populates="knowledge_sources")
    documents: Mapped[List["KnowledgeDocument"]] = relationship(
        "KnowledgeDocument",
        back_populates="knowledge_source",
        foreign_keys="[KnowledgeDocument.source_id]",
        cascade="all, delete-orphan",
    )


class KnowledgeDocument(Base, TimestampMixin):
    """Knowledge Document entity storing file metadata and processing lifecycle status."""

    __tablename__ = "knowledge_documents"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    source_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("knowledge_sources.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    file_type: Mapped[str] = mapped_column(String(50), nullable=False)
    storage_path: Mapped[str] = mapped_column(String(512), nullable=False)
    size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    processing_status: Mapped[str] = mapped_column(
        String(50), nullable=False, default="pending"
    )
    indexing_status: Mapped[str] = mapped_column(
        String(50), nullable=False, default="not_indexed"
    )
    summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    content_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    chunk_count: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default=text("0")
    )

    # Table constraints and indexes
    __table_args__ = (
        UniqueConstraint("id", "organization_id", name="uq_knowledge_documents_id_org"),
        ForeignKeyConstraint(
            ["source_id", "organization_id"],
            ["knowledge_sources.id", "knowledge_sources.organization_id"],
            ondelete="CASCADE",
            name="fk_knowledge_documents_source_org",
        ),
        Index("idx_documents_status", "source_id", "processing_status", "indexing_status"),
        Index(
            "uq_documents_source_hash_not_null",
            "source_id",
            "content_hash",
            unique=True,
            sqlite_where=text("content_hash IS NOT NULL"),
            postgresql_where=text("content_hash IS NOT NULL"),
        ),
    )

    # Relationships
    organization: Mapped["Organization"] = relationship("Organization", back_populates="knowledge_documents")
    knowledge_source: Mapped["KnowledgeSource"] = relationship(
        "KnowledgeSource",
        back_populates="documents",
        foreign_keys="[KnowledgeDocument.source_id]",
        overlaps="organization",
    )
    chunk_embeddings: Mapped[List["KnowledgeChunkEmbedding"]] = relationship(
        "KnowledgeChunkEmbedding",
        back_populates="document",
        foreign_keys="[KnowledgeChunkEmbedding.knowledge_document_id]",
        cascade="all, delete-orphan",
    )


class KnowledgeChunkEmbedding(Base, TimestampMixin):
    """Represents a persisted vector embedding for a document chunk within PostgreSQL/pgvector."""

    __tablename__ = "knowledge_chunk_embeddings"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    knowledge_document_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("knowledge_documents.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    chunk_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        nullable=False,
        index=True,
    )
    embedding: Mapped[list[float]] = mapped_column(
        PGVector(dimensions=384),
        nullable=False,
    )
    embedding_model: Mapped[str] = mapped_column(
        String(100),
        nullable=False,
        default="mock-embedding",
    )
    embedding_dimensions: Mapped[int] = mapped_column(
        BigInteger,
        nullable=False,
        default=384,
    )
    chunk_metadata: Mapped[dict] = mapped_column(
        JSONType,
        nullable=False,
        server_default=text("'{}'"),
        default=dict,
    )

    # Table constraints and indexes
    __table_args__ = (
        CheckConstraint(
            "embedding_dimensions = 384",
            name="chk_chunk_embeddings_dimensions_384",
        ),
        ForeignKeyConstraint(
            ["knowledge_document_id", "organization_id"],
            ["knowledge_documents.id", "knowledge_documents.organization_id"],
            ondelete="CASCADE",
            name="fk_chunk_embeddings_doc_org",
        ),
        Index("idx_chunk_embeddings_org_doc", "organization_id", "knowledge_document_id"),
        Index("idx_chunk_embeddings_org_chunk", "organization_id", "chunk_id"),
    )

    # Relationships
    organization: Mapped["Organization"] = relationship("Organization")
    document: Mapped["KnowledgeDocument"] = relationship(
        "KnowledgeDocument",
        back_populates="chunk_embeddings",
        foreign_keys="[KnowledgeChunkEmbedding.knowledge_document_id]",
        overlaps="organization",
    )
