"""Add citations JSONB/JSON column to messages table

Revision ID: 0006_assistant_message_citations
Revises: 0005_document_ingestion_metadata
Create Date: 2026-12-05 20:25:00.000000

"""
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "0006_assistant_message_citations"
down_revision: Union[str, None] = "0005_document_ingestion_metadata"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        col_type = postgresql.JSONB()
        server_def = sa.text("'[]'::jsonb")
    else:
        col_type = sa.JSON()
        server_def = sa.text("'[]'")

    op.add_column(
        "messages",
        sa.Column(
            "citations",
            col_type,
            server_default=server_def,
            nullable=False,
        ),
    )


def downgrade() -> None:
    op.drop_column("messages", "citations")
