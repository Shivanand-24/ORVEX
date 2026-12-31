import uuid
from datetime import datetime, timezone

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    Index,
    Integer,
    String,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin


class WorkerHeartbeat(Base, TimestampMixin):
    """Durable, tenant-independent worker liveness and aggregate counter record."""

    __tablename__ = "worker_heartbeats"

    worker_id: Mapped[str] = mapped_column(
        String(100),
        primary_key=True,
    )
    public_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        nullable=False,
        default=uuid.uuid4,
    )
    status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default="starting",
    )
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
    )
    last_heartbeat_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
    )
    last_poll_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    stopped_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    jobs_completed: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
    )
    jobs_failed: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
    )
    jobs_retried: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
    )

    __table_args__ = (
        CheckConstraint(
            "status IN ('starting', 'running', 'stopping', 'stopped')",
            name="chk_worker_hb_status",
        ),
        CheckConstraint(
            "jobs_completed >= 0",
            name="chk_worker_hb_jobs_completed_nonneg",
        ),
        CheckConstraint(
            "jobs_failed >= 0",
            name="chk_worker_hb_jobs_failed_nonneg",
        ),
        CheckConstraint(
            "jobs_retried >= 0",
            name="chk_worker_hb_jobs_retried_nonneg",
        ),
        UniqueConstraint(
            "public_id",
            name="uq_worker_heartbeats_public_id",
        ),
        Index(
            "idx_worker_heartbeats_status_hb",
            "status",
            "last_heartbeat_at",
        ),
    )
