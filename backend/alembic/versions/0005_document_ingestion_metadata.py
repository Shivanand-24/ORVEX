"""Add document ingestion metadata columns (content_hash, error_message, chunk_count)

Revision ID: 0005_document_ingestion_metadata
Revises: 0004_tenant_ownership_integrity
Create Date: 2026-12-05 19:25:00.000000

"""
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa

revision: str = "0005_document_ingestion_metadata"
down_revision: Union[str, None] = "0004_tenant_ownership_integrity"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "knowledge_documents",
        sa.Column("content_hash", sa.String(length=64), nullable=True),
    )
    op.add_column(
        "knowledge_documents",
        sa.Column("error_message", sa.Text(), nullable=True),
    )
    op.add_column(
        "knowledge_documents",
        sa.Column(
            "chunk_count",
            sa.BigInteger(),
            server_default=sa.text("0"),
            nullable=False,
        ),
    )
    op.create_index(
        "uq_documents_source_hash_not_null",
        "knowledge_documents",
        ["source_id", "content_hash"],
        unique=True,
        postgresql_where=sa.text("content_hash IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("uq_documents_source_hash_not_null", table_name="knowledge_documents")
    op.drop_column("knowledge_documents", "chunk_count")
    op.drop_column("knowledge_documents", "error_message")
    op.drop_column("knowledge_documents", "content_hash")
