import uuid
from datetime import datetime, timezone
from typing import TYPE_CHECKING, List
from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    JSON,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, TimestampMixin

JSONType = JSON().with_variant(JSONB, "postgresql")

if TYPE_CHECKING:
    from app.models.organization import Organization
    from app.models.user import User
    from app.models.agent import Agent


class AgentExecution(Base, TimestampMixin):
    """Persisted record of an Agent execution run."""

    __tablename__ = "agent_executions"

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
    agent_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("agents.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    triggered_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    source: Mapped[str] = mapped_column(
        String(50),
        nullable=False,
        default="direct_api",
    )
    # Generic UUID metadata reference (e.g. conversation_id or workflow_execution_id)
    # No direct foreign key constraint to preserve modular decoupling
    source_reference_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        nullable=True,
    )
    input_prompt: Mapped[str] = mapped_column(
        Text,
        nullable=False,
    )
    status: Mapped[str] = mapped_column(
        String(50),
        nullable=False,
        default="pending",
        index=True,
    )
    require_approval: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
    )
    approved_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    output_result: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
    )
    error_message: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
    )
    tokens_used: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
    )
    latency_ms: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
    )
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
    )
    completed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    heartbeat_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    # Table constraints and indexes
    __table_args__ = (
        CheckConstraint(
            "status IN ('pending', 'running', 'waiting_for_approval', 'completed', 'failed', 'cancelled')",
            name="chk_agent_execution_status",
        ),
        CheckConstraint(
            "source IN ('direct_api', 'assistant_chat', 'workflow_step')",
            name="chk_agent_execution_source",
        ),
        UniqueConstraint(
            "id",
            "organization_id",
            name="uq_agent_executions_id_org",
        ),
        Index("idx_agent_executions_org", "organization_id"),
        Index("idx_agent_executions_agent_started", "agent_id", "started_at"),
        Index("idx_agent_executions_status", "status"),
        Index("idx_agent_executions_status_heartbeat", "status", "heartbeat_at"),
    )

    # Relationships
    organization: Mapped["Organization"] = relationship("Organization")
    agent: Mapped["Agent"] = relationship("Agent", back_populates="executions")
    triggered_by_user: Mapped["User | None"] = relationship(
        "User", foreign_keys=[triggered_by_user_id]
    )
    approved_by_user: Mapped["User | None"] = relationship(
        "User", foreign_keys=[approved_by_user_id]
    )
    steps: Mapped[List["AgentExecutionStep"]] = relationship(
        "AgentExecutionStep",
        back_populates="execution",
        primaryjoin=(
            "and_(AgentExecution.id == AgentExecutionStep.execution_id, "
            "AgentExecution.organization_id == AgentExecutionStep.organization_id)"
        ),
        foreign_keys="[AgentExecutionStep.execution_id, AgentExecutionStep.organization_id]",
        cascade="all, delete-orphan",
        order_by="AgentExecutionStep.step_number.asc()",
    )


class AgentExecutionStep(Base):
    """Persisted step-level execution log and exact pending-action record for an AgentExecution."""

    __tablename__ = "agent_execution_steps"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    execution_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        nullable=False,
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=False,
    )
    step_number: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
    )
    step_type: Mapped[str] = mapped_column(
        String(40),
        nullable=False,
    )
    tool_name: Mapped[str | None] = mapped_column(
        String(100),
        nullable=True,
    )
    status: Mapped[str] = mapped_column(
        String(30),
        nullable=False,
    )
    input_summary: Mapped[dict | None] = mapped_column(
        JSONType,
        nullable=True,
    )
    output_summary: Mapped[dict | None] = mapped_column(
        JSONType,
        nullable=True,
    )
    pending_action_payload: Mapped[dict | None] = mapped_column(
        JSONType,
        nullable=True,
    )
    action_digest: Mapped[str | None] = mapped_column(
        String(64),
        nullable=True,
    )
    approved_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    approved_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    tokens_used: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
    )
    latency_ms: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
    )
    error_message: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
    )

    __table_args__ = (
        ForeignKeyConstraint(
            ["execution_id", "organization_id"],
            ["agent_executions.id", "agent_executions.organization_id"],
            ondelete="CASCADE",
            name="fk_agent_exec_steps_exec_org",
        ),
        UniqueConstraint(
            "execution_id",
            "step_number",
            name="uq_agent_exec_steps_exec_step",
        ),
        CheckConstraint(
            "step_type IN ('llm_reasoning', 'knowledge_retrieval', 'tool_call', 'approval_gate', 'final_answer')",
            name="chk_agent_exec_step_type",
        ),
        CheckConstraint(
            "status IN ('completed', 'waiting_for_approval', 'failed', 'skipped')",
            name="chk_agent_exec_step_status",
        ),
        CheckConstraint(
            "step_number >= 1",
            name="chk_agent_exec_step_number_positive",
        ),
        CheckConstraint(
            "tokens_used >= 0",
            name="chk_agent_exec_step_tokens_nonneg",
        ),
        CheckConstraint(
            "latency_ms >= 0",
            name="chk_agent_exec_step_latency_nonneg",
        ),
        Index("idx_agent_exec_steps_exec_step", "execution_id", "step_number"),
        Index("idx_agent_exec_steps_org", "organization_id"),
    )

    # Relationships
    execution: Mapped["AgentExecution"] = relationship(
        "AgentExecution",
        back_populates="steps",
        primaryjoin=(
            "and_(AgentExecutionStep.execution_id == AgentExecution.id, "
            "AgentExecutionStep.organization_id == AgentExecution.organization_id)"
        ),
        foreign_keys=[execution_id, organization_id],
    )
    organization: Mapped["Organization"] = relationship(
        "Organization",
        foreign_keys=[organization_id],
        overlaps="execution,steps",
    )
    approved_by_user: Mapped["User | None"] = relationship(
        "User", foreign_keys=[approved_by_user_id]
    )
