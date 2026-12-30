"""Add agent_execution_steps table, composite tenant FK, and agent_executions.heartbeat_at

Revision ID: 0008_agent_execution_steps
Revises: 0007_user_auth_fields
Create Date: 2026-12-22 07:06:00.000000

"""
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "0008_agent_execution_steps"
down_revision: Union[str, None] = "0007_user_auth_fields"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    is_pg = bind.dialect.name == "postgresql"
    json_type = postgresql.JSONB() if is_pg else sa.JSON()
    uuid_type = postgresql.UUID(as_uuid=True) if is_pg else sa.CHAR(36)

    # 1. Add heartbeat_at column & index to agent_executions (nullable, preserves all existing rows)
    op.add_column(
        "agent_executions",
        sa.Column("heartbeat_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        "idx_agent_executions_status_heartbeat",
        "agent_executions",
        ["status", "heartbeat_at"],
    )

    # 2. Composite unique key on agent_executions enabling tenant-scoped composite FK
    op.create_unique_constraint(
        "uq_agent_executions_id_org",
        "agent_executions",
        ["id", "organization_id"],
    )

    # 3. Create agent_execution_steps table
    op.create_table(
        "agent_execution_steps",
        sa.Column("id", uuid_type, primary_key=True, nullable=False),
        sa.Column("execution_id", uuid_type, nullable=False),
        sa.Column("organization_id", uuid_type, nullable=False),
        sa.Column("step_number", sa.Integer(), nullable=False),
        sa.Column("step_type", sa.String(length=40), nullable=False),
        sa.Column("tool_name", sa.String(length=100), nullable=True),
        sa.Column("status", sa.String(length=30), nullable=False),
        sa.Column("input_summary", json_type, nullable=True),
        sa.Column("output_summary", json_type, nullable=True),
        sa.Column("pending_action_payload", json_type, nullable=True),
        sa.Column("action_digest", sa.String(length=64), nullable=True),
        sa.Column("approved_by_user_id", uuid_type, nullable=True),
        sa.Column("approved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("tokens_used", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("latency_ms", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["approved_by_user_id"],
            ["users.id"],
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["execution_id", "organization_id"],
            ["agent_executions.id", "agent_executions.organization_id"],
            ondelete="CASCADE",
            name="fk_agent_exec_steps_exec_org",
        ),
        sa.UniqueConstraint(
            "execution_id",
            "step_number",
            name="uq_agent_exec_steps_exec_step",
        ),
        sa.CheckConstraint(
            "step_type IN ('llm_reasoning', 'knowledge_retrieval', 'tool_call', 'approval_gate', 'final_answer')",
            name="chk_agent_exec_step_type",
        ),
        sa.CheckConstraint(
            "status IN ('completed', 'waiting_for_approval', 'failed', 'skipped')",
            name="chk_agent_exec_step_status",
        ),
        sa.CheckConstraint(
            "step_number >= 1",
            name="chk_agent_exec_step_number_positive",
        ),
        sa.CheckConstraint(
            "tokens_used >= 0",
            name="chk_agent_exec_step_tokens_nonneg",
        ),
        sa.CheckConstraint(
            "latency_ms >= 0",
            name="chk_agent_exec_step_latency_nonneg",
        ),
    )
    op.create_index(
        "idx_agent_exec_steps_exec_step",
        "agent_execution_steps",
        ["execution_id", "step_number"],
    )
    op.create_index(
        "idx_agent_exec_steps_org",
        "agent_execution_steps",
        ["organization_id"],
    )


def downgrade() -> None:
    op.drop_index("idx_agent_exec_steps_org", table_name="agent_execution_steps")
    op.drop_index("idx_agent_exec_steps_exec_step", table_name="agent_execution_steps")
    op.drop_table("agent_execution_steps")
    op.drop_constraint(
        "uq_agent_executions_id_org",
        "agent_executions",
        type_="unique",
    )
    op.drop_index(
        "idx_agent_executions_status_heartbeat",
        table_name="agent_executions",
    )
    op.drop_column("agent_executions", "heartbeat_at")
