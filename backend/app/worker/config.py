import os
import socket
import uuid
from dataclasses import dataclass, field

from app.core.config import settings


def generate_worker_id(prefix: str = "orvex-worker") -> str:
    """Generate a unique, bounded worker identifier (<= 100 chars)."""
    host = (socket.gethostname() or "host").split(".")[0][:32]
    pid = os.getpid()
    suffix = uuid.uuid4().hex[:8]
    return f"{prefix}-{host}-{pid}-{suffix}"[:100]


@dataclass(frozen=True)
class WorkerConfig:
    """Runtime configuration for the PostgreSQL-backed ORVEX background worker."""

    worker_id: str = field(default_factory=generate_worker_id)
    poll_interval_seconds: float = 1.0
    max_backoff_seconds: float = 30.0
    heartbeat_interval_seconds: float = 30.0
    stale_recovery_interval_seconds: float = 60.0
    stale_job_max_age_seconds: int = 180
    shutdown_grace_seconds: float = 30.0
    base_retry_backoff_seconds: int = 15
    max_retry_backoff_seconds: int = 300
    job_types: tuple[str, ...] | None = None

    def __post_init__(self) -> None:
        cleaned_id = (self.worker_id or "").strip()
        if not cleaned_id or len(cleaned_id) > 100:
            raise ValueError("worker_id must be non-empty and at most 100 characters.")
        if self.poll_interval_seconds <= 0:
            raise ValueError("poll_interval_seconds must be > 0.")
        if self.max_backoff_seconds < self.poll_interval_seconds:
            raise ValueError("max_backoff_seconds must be >= poll_interval_seconds.")
        if self.heartbeat_interval_seconds <= 0:
            raise ValueError("heartbeat_interval_seconds must be > 0.")
        if self.stale_recovery_interval_seconds <= 0:
            raise ValueError("stale_recovery_interval_seconds must be > 0.")
        if self.stale_job_max_age_seconds <= 0:
            raise ValueError("stale_job_max_age_seconds must be > 0.")
        if self.heartbeat_interval_seconds * 2 > self.stale_job_max_age_seconds:
            raise ValueError(
                "heartbeat_interval_seconds * 2 must be <= stale_job_max_age_seconds."
            )
        if self.shutdown_grace_seconds < 0:
            raise ValueError("shutdown_grace_seconds must be >= 0.")
        if self.base_retry_backoff_seconds <= 0:
            raise ValueError("base_retry_backoff_seconds must be > 0.")
        if self.max_retry_backoff_seconds < self.base_retry_backoff_seconds:
            raise ValueError("max_retry_backoff_seconds must be >= base_retry_backoff_seconds.")

    @classmethod
    def from_settings(
        cls,
        *,
        worker_id: str | None = None,
        job_types: tuple[str, ...] | None = None,
    ) -> "WorkerConfig":
        """Build WorkerConfig from application settings with safe defaults."""
        poll = float(settings.WORKER_POLL_INTERVAL_SECONDS)
        max_backoff = max(float(settings.WORKER_MAX_BACKOFF_SECONDS), poll)
        retry_base = int(settings.WORKER_RETRY_BASE_BACKOFF_SECONDS)
        retry_max = max(int(settings.WORKER_RETRY_MAX_BACKOFF_SECONDS), retry_base)
        return cls(
            worker_id=worker_id or generate_worker_id(),
            poll_interval_seconds=poll,
            max_backoff_seconds=max_backoff,
            heartbeat_interval_seconds=float(settings.WORKER_HEARTBEAT_INTERVAL_SECONDS),
            stale_recovery_interval_seconds=float(settings.WORKER_STALE_RECOVERY_INTERVAL_SECONDS),
            stale_job_max_age_seconds=int(settings.WORKER_STALE_JOB_MAX_AGE_SECONDS),
            shutdown_grace_seconds=float(settings.WORKER_SHUTDOWN_GRACE_SECONDS),
            base_retry_backoff_seconds=retry_base,
            max_retry_backoff_seconds=retry_max,
            job_types=job_types,
        )
