"""Add PostgreSQL pgvector vector storage foundation for knowledge chunk embeddings

Revision ID: 0003_pgvector_storage
Revises: 0002_agent_executions
Create Date: 2026-10-12 15:00:00.000000

"""
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from app.db.pgvector import PGVector

revision: str = "0003_pgvector_storage"
down_revision: Union[str, None] = "0002_agent_executions"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    # Guard against running migration on an environment lacking the pgvector C-extension
    res = bind.execute(sa.text("SELECT 1 FROM pg_available_extensions WHERE name = 'vector';"))
    if not res.scalar():
        raise RuntimeError(
            "PostgreSQL pgvector extension is not installed on this database server. "
            "Please compile or install the pgvector extension (vector.control, vector.dll) "
            "for PostgreSQL 18.x before applying migration 0003_pgvector_storage."
        )

    # 1. Enable extension if available
    op.execute("CREATE EXTENSION IF NOT EXISTS vector;")

    # 2. Create knowledge_chunk_embeddings table
    op.create_table(
        "knowledge_chunk_embeddings",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("organization_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("knowledge_document_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("chunk_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("embedding", PGVector(dimensions=384), nullable=False),
        sa.Column(
            "embedding_model",
            sa.String(length=100),
            server_default=sa.text("'mock-embedding'"),
            nullable=False,
        ),
        sa.Column(
            "embedding_dimensions",
            sa.BigInteger(),
            server_default=sa.text("384"),
            nullable=False,
        ),
        sa.Column(
            "chunk_metadata",
            postgresql.JSONB(),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("NOW()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("NOW()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"], ["organizations.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["knowledge_document_id"], ["knowledge_documents.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id"),
    )

    # 3. Create relational indexes
    op.create_index(
        "idx_chunk_embeddings_org_doc",
        "knowledge_chunk_embeddings",
        ["organization_id", "knowledge_document_id"],
    )
    op.create_index(
        "idx_chunk_embeddings_org_chunk",
        "knowledge_chunk_embeddings",
        ["organization_id", "chunk_id"],
    )

    # 4. Create HNSW vector similarity search index with cosine distance operator
    op.execute(
        "CREATE INDEX idx_chunk_embeddings_vector_hnsw "
        "ON knowledge_chunk_embeddings "
        "USING hnsw (embedding vector_cosine_ops);"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS idx_chunk_embeddings_vector_hnsw;")
    op.drop_index("idx_chunk_embeddings_org_chunk", table_name="knowledge_chunk_embeddings")
    op.drop_index("idx_chunk_embeddings_org_doc", table_name="knowledge_chunk_embeddings")
    op.drop_table("knowledge_chunk_embeddings")
