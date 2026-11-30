"""Add composite tenant ownership constraints and embedding dimension check constraint

Revision ID: 0004_tenant_ownership_integrity
Revises: 0003_pgvector_storage
Create Date: 2026-11-30 19:50:00.000000

"""
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa

revision: str = "0004_tenant_ownership_integrity"
down_revision: Union[str, None] = "0003_pgvector_storage"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _verify_existing_data(bind: sa.engine.Connection) -> None:
    """Abort migration if existing data violates any proposed integrity constraint."""
    bad_docs = bind.execute(
        sa.text(
            """
            SELECT COUNT(*)
            FROM knowledge_documents kd
            LEFT JOIN knowledge_sources ks ON ks.id = kd.source_id
            WHERE ks.id IS NULL OR kd.organization_id <> ks.organization_id
            """
        )
    ).scalar_one()
    if bad_docs:
        raise RuntimeError(
            f"Cannot apply migration 0004: found {bad_docs} knowledge_documents row(s) "
            "referencing a missing or cross-organization knowledge_source."
        )

    bad_embs_org = bind.execute(
        sa.text(
            """
            SELECT COUNT(*)
            FROM knowledge_chunk_embeddings kce
            LEFT JOIN knowledge_documents kd ON kd.id = kce.knowledge_document_id
            WHERE kd.id IS NULL OR kce.organization_id <> kd.organization_id
            """
        )
    ).scalar_one()
    if bad_embs_org:
        raise RuntimeError(
            f"Cannot apply migration 0004: found {bad_embs_org} knowledge_chunk_embeddings row(s) "
            "referencing a missing or cross-organization knowledge_document."
        )

    bad_embs_dim = bind.execute(
        sa.text(
            """
            SELECT COUNT(*)
            FROM knowledge_chunk_embeddings
            WHERE embedding_dimensions <> 384
            """
        )
    ).scalar_one()
    if bad_embs_dim:
        raise RuntimeError(
            f"Cannot apply migration 0004: found {bad_embs_dim} knowledge_chunk_embeddings row(s) "
            "with embedding_dimensions <> 384."
        )


def upgrade() -> None:
    bind = op.get_bind()
    _verify_existing_data(bind)

    # 1. Composite unique keys enabling tenant-scoped composite foreign keys
    op.create_unique_constraint(
        "uq_knowledge_sources_id_org",
        "knowledge_sources",
        ["id", "organization_id"],
    )
    op.create_unique_constraint(
        "uq_knowledge_documents_id_org",
        "knowledge_documents",
        ["id", "organization_id"],
    )

    # 2. Composite FKs enforcing same-organization ownership at the database level
    op.create_foreign_key(
        "fk_knowledge_documents_source_org",
        "knowledge_documents",
        "knowledge_sources",
        ["source_id", "organization_id"],
        ["id", "organization_id"],
        ondelete="CASCADE",
    )
    op.create_foreign_key(
        "fk_chunk_embeddings_doc_org",
        "knowledge_chunk_embeddings",
        "knowledge_documents",
        ["knowledge_document_id", "organization_id"],
        ["id", "organization_id"],
        ondelete="CASCADE",
    )

    # 3. Embedding dimension check constraint matching PGVector(384)
    op.create_check_constraint(
        "chk_chunk_embeddings_dimensions_384",
        "knowledge_chunk_embeddings",
        "embedding_dimensions = 384",
    )


def downgrade() -> None:
    op.drop_constraint(
        "chk_chunk_embeddings_dimensions_384",
        "knowledge_chunk_embeddings",
        type_="check",
    )
    op.drop_constraint(
        "fk_chunk_embeddings_doc_org",
        "knowledge_chunk_embeddings",
        type_="foreignkey",
    )
    op.drop_constraint(
        "fk_knowledge_documents_source_org",
        "knowledge_documents",
        type_="foreignkey",
    )
    op.drop_constraint(
        "uq_knowledge_documents_id_org",
        "knowledge_documents",
        type_="unique",
    )
    op.drop_constraint(
        "uq_knowledge_sources_id_org",
        "knowledge_sources",
        type_="unique",
    )
