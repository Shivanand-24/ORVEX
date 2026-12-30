"""Create durable background_jobs table for PostgreSQL-backed job queue

Revision ID: 0009_background_jobs
Revises: 0008_agent_execution_steps
Create Date: 2026-12-29 11:42:00.000000

"""
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "0009_background_jobs"
down_revision: Union[str, None] = "0008_agent_execution_steps"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    is_pg = bind.dialect.name == "postgresql"
    json_type = postgresql.JSONB() if is_pg else sa.JSON()
    uuid_type = postgresql.UUID(as_uuid=True) if is_pg else sa.CHAR(36)
    empty_json_default = sa.text("'{}'::jsonb") if is_pg else sa.text("'{}'")

    op.create_table(
        "background_jobs",
        sa.Column("id", uuid_type, primary_key=True, nullable=False),
        sa.Column("organization_id", uuid_type, nullable=False),
        sa.Column("job_type", sa.String(length=60), nullable=False),
        sa.Column("resource_id", uuid_type, nullable=False),
        sa.Column("idempotency_key", sa.String(length=128), nullable=True),
        sa.Column("status", sa.String(length=30), nullable=False, server_default=sa.text("'pending'")),
        sa.Column("priority", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("attempt_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("max_attempts", sa.Integer(), nullable=False, server_default=sa.text("3")),
        sa.Column("run_after", sa.DateTime(timezone=True), nullable=False),
        sa.Column("locked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("heartbeat_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("worker_id", sa.String(length=100), nullable=True),
        sa.Column("payload", json_type, nullable=False, server_default=empty_json_default),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            ondelete="CASCADE",
        ),
        sa.CheckConstraint(
            "job_type IN ('document_ingest', 'document_reindex', 'agent_execution', 'workflow_execution')",
            name="chk_bg_jobs_job_type",
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'running', 'completed', 'failed', 'cancelled')",
            name="chk_bg_jobs_status",
        ),
        sa.CheckConstraint(
            "attempt_count >= 0",
            name="chk_bg_jobs_attempt_nonneg",
        ),
        sa.CheckConstraint(
            "max_attempts >= 1",
            name="chk_bg_jobs_max_attempts_positive",
        ),
        sa.UniqueConstraint(
            "organization_id",
            "job_type",
            "idempotency_key",
            name="uq_bg_jobs_org_type_idempotency",
        ),
    )
    op.create_index(
        "idx_bg_jobs_poll",
        "background_jobs",
        ["status", "run_after", "priority", "created_at"],
    )
    op.create_index(
        "idx_bg_jobs_status_heartbeat",
        "background_jobs",
        ["status", "heartbeat_at"],
    )
    op.create_index(
        "idx_bg_jobs_org_created",
        "background_jobs",
        ["organization_id", "created_at"],
    )
    op.create_index(
        "idx_bg_jobs_resource",
        "background_jobs",
        ["job_type", "resource_id"],
    )


def downgrade() -> None:
    op.drop_index("idx_bg_jobs_resource", table_name="background_jobs")
    op.drop_index("idx_bg_jobs_org_created", table_name="background_jobs")
    op.drop_index("idx_bg_jobs_status_heartbeat", table_name="background_jobs")
    op.drop_index("idx_bg_jobs_poll", table_name="background_jobs")
    op.drop_table("background_jobs")
