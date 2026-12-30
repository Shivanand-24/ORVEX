import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.embeddings import EmbeddingGateway
from app.llm import LLMGateway


class NonRetryableJobError(RuntimeError):
    """Raised when a job fails permanently (validation, ownership, missing resource, corrupt input)."""


@dataclass(frozen=True)
class JobContext:
    """Immutable scalar snapshot passed to job handlers.

    Holds no open ORM instances or database row locks across handler execution.
    Handlers open short-lived sessions from `session_factory` as needed.
    """

    job_id: UUID
    organization_id: UUID
    job_type: str
    resource_id: UUID
    worker_id: str
    attempt_count: int
    max_attempts: int
    payload: dict[str, Any]
    session_factory: async_sessionmaker[AsyncSession]
    request_id: str | None = None
    cancel_event: asyncio.Event = field(default_factory=asyncio.Event)
    llm_gateway: LLMGateway | None = None
    embedding_gateway: EmbeddingGateway | None = None


JobHandler = Callable[[JobContext], Awaitable[None]]


class JobHandlerRegistry:
    """Explicit registry mapping supported background job types to async handlers."""

    def __init__(self) -> None:
        self._handlers: dict[str, JobHandler] = {}

    def register(self, job_type: str, handler: JobHandler) -> None:
        cleaned = (job_type or "").strip()
        if not cleaned:
            raise ValueError("job_type must be non-empty.")
        self._handlers[cleaned] = handler

    def get(self, job_type: str) -> JobHandler | None:
        return self._handlers.get(job_type)

    @property
    def supported_types(self) -> tuple[str, ...]:
        return tuple(sorted(self._handlers.keys()))


def create_default_registry() -> JobHandlerRegistry:
    """Create a JobHandlerRegistry populated with ORVEX's four production job handlers."""
    from app.worker.handlers import (
        handle_agent_execution,
        handle_document_ingest,
        handle_document_reindex,
        handle_workflow_execution,
    )

    registry = JobHandlerRegistry()
    registry.register("document_ingest", handle_document_ingest)
    registry.register("document_reindex", handle_document_reindex)
    registry.register("agent_execution", handle_agent_execution)
    registry.register("workflow_execution", handle_workflow_execution)
    return registry
