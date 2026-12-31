"""Create worker_heartbeats table for durable worker liveness monitoring

Revision ID: 0011_worker_heartbeats
Revises: 0010_job_request_id
Create Date: 2026-12-31 17:02:00.000000

"""
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "0011_worker_heartbeats"
down_revision: Union[str, None] = "0010_job_request_id"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    is_pg = bind.dialect.name == "postgresql"
    uuid_type = postgresql.UUID(as_uuid=True) if is_pg else sa.CHAR(36)

    op.create_table(
        "worker_heartbeats",
        sa.Column("worker_id", sa.String(length=100), primary_key=True, nullable=False),
        sa.Column("public_id", uuid_type, nullable=False),
        sa.Column(
            "status",
            sa.String(length=20),
            nullable=False,
            server_default=sa.text("'starting'"),
        ),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_heartbeat_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_poll_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("stopped_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "jobs_completed",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column(
            "jobs_failed",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column(
            "jobs_retried",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "status IN ('starting', 'running', 'stopping', 'stopped')",
            name="chk_worker_hb_status",
        ),
        sa.CheckConstraint(
            "jobs_completed >= 0",
            name="chk_worker_hb_jobs_completed_nonneg",
        ),
        sa.CheckConstraint(
            "jobs_failed >= 0",
            name="chk_worker_hb_jobs_failed_nonneg",
        ),
        sa.CheckConstraint(
            "jobs_retried >= 0",
            name="chk_worker_hb_jobs_retried_nonneg",
        ),
        sa.UniqueConstraint(
            "public_id",
            name="uq_worker_heartbeats_public_id",
        ),
    )
    op.create_index(
        "idx_worker_heartbeats_status_hb",
        "worker_heartbeats",
        ["status", "last_heartbeat_at"],
    )


def downgrade() -> None:
    op.drop_index("idx_worker_heartbeats_status_hb", table_name="worker_heartbeats")
    op.drop_table("worker_heartbeats")
