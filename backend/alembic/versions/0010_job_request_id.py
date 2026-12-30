"""Add nullable request_id column to background_jobs for correlation propagation

Revision ID: 0010_job_request_id
Revises: 0009_background_jobs
Create Date: 2026-12-30 20:46:30.000000

"""
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa

revision: str = "0010_job_request_id"
down_revision: Union[str, None] = "0009_background_jobs"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "background_jobs",
        sa.Column("request_id", sa.String(length=64), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("background_jobs", "request_id")
