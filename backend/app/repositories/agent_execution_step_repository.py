import hashlib
import hmac
import json
from datetime import datetime, timezone
from typing import Any, Sequence
from uuid import UUID

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import NotFoundError
from app.models.agent_execution import AgentExecution, AgentExecutionStep

VALID_STEP_TYPES = frozenset(
    {"llm_reasoning", "knowledge_retrieval", "tool_call", "approval_gate", "final_answer"}
)
VALID_STEP_STATUSES = frozenset(
    {"completed", "waiting_for_approval", "failed", "skipped"}
)


def compute_action_digest(tool_name: str, payload: dict[str, Any] | None) -> str:
    """Compute a deterministic SHA-256 hex digest binding a tool name to its exact validated arguments."""
    canonical = json.dumps(
        {"tool_name": tool_name, "arguments": payload or {}},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def verify_action_digest(
    step: AgentExecutionStep,
    tool_name: str,
    payload: dict[str, Any] | None,
) -> bool:
    """Verify in constant time that a persisted approval_gate step matches the exact action & arguments."""
    if not step.action_digest or step.tool_name != tool_name:
        return False
    expected = compute_action_digest(tool_name, payload)
    return hmac.compare_digest(step.action_digest, expected)


class AgentExecutionStepRepository:
    """Encapsulates tenant-scoped database access and safe step numbering for AgentExecutionStep."""

    async def _next_step_number(
        self,
        db: AsyncSession,
        execution_id: UUID,
        organization_id: UUID,
    ) -> int:
        # Lock parent execution row on PostgreSQL to serialize concurrent step numbering.
        dialect_name = db.bind.dialect.name if db.bind is not None else ""
        parent_stmt = select(AgentExecution.id).where(
            AgentExecution.id == execution_id,
            AgentExecution.organization_id == organization_id,
        )
        if dialect_name == "postgresql":
            parent_stmt = parent_stmt.with_for_update()

        parent_row = (await db.execute(parent_stmt)).scalar_one_or_none()
        if parent_row is None:
            raise NotFoundError(f"Agent execution with ID '{execution_id}' not found.")

        max_stmt = select(func.coalesce(func.max(AgentExecutionStep.step_number), 0)).where(
            AgentExecutionStep.execution_id == execution_id,
            AgentExecutionStep.organization_id == organization_id,
        )
        current_max = (await db.execute(max_stmt)).scalar_one()
        return int(current_max) + 1

    async def create_step(
        self,
        db: AsyncSession,
        *,
        execution_id: UUID,
        organization_id: UUID,
        step_type: str,
        status: str,
        tool_name: str | None = None,
        input_summary: dict[str, Any] | None = None,
        output_summary: dict[str, Any] | None = None,
        pending_action_payload: dict[str, Any] | None = None,
        action_digest: str | None = None,
        tokens_used: int = 0,
        latency_ms: int = 0,
        error_message: str | None = None,
    ) -> AgentExecutionStep:
        if step_type not in VALID_STEP_TYPES:
            raise ValueError(f"Invalid step_type '{step_type}'.")
        if status not in VALID_STEP_STATUSES:
            raise ValueError(f"Invalid step status '{status}'.")
        if tokens_used < 0:
            raise ValueError("tokens_used cannot be negative.")
        if latency_ms < 0:
            raise ValueError("latency_ms cannot be negative.")

        resolved_digest = action_digest
        if step_type == "approval_gate" and tool_name is not None and resolved_digest is None:
            resolved_digest = compute_action_digest(tool_name, pending_action_payload)

        step_number = await self._next_step_number(db, execution_id, organization_id)

        step = AgentExecutionStep(
            execution_id=execution_id,
            organization_id=organization_id,
            step_number=step_number,
            step_type=step_type,
            tool_name=tool_name,
            status=status,
            input_summary=input_summary,
            output_summary=output_summary,
            pending_action_payload=pending_action_payload,
            action_digest=resolved_digest,
            tokens_used=tokens_used,
            latency_ms=latency_ms,
            error_message=error_message,
            created_at=datetime.now(timezone.utc),
        )
        db.add(step)
        await db.flush()
        return step

    async def list_by_execution(
        self,
        db: AsyncSession,
        execution_id: UUID,
        organization_id: UUID,
    ) -> Sequence[AgentExecutionStep]:
        stmt = (
            select(AgentExecutionStep)
            .where(
                AgentExecutionStep.execution_id == execution_id,
                AgentExecutionStep.organization_id == organization_id,
            )
            .order_by(AgentExecutionStep.step_number.asc())
        )
        result = await db.execute(stmt)
        return result.scalars().all()

    async def get_latest_pending_approval_step(
        self,
        db: AsyncSession,
        execution_id: UUID,
        organization_id: UUID,
    ) -> AgentExecutionStep | None:
        stmt = (
            select(AgentExecutionStep)
            .where(
                AgentExecutionStep.execution_id == execution_id,
                AgentExecutionStep.organization_id == organization_id,
                AgentExecutionStep.step_type == "approval_gate",
                AgentExecutionStep.status == "waiting_for_approval",
            )
            .order_by(AgentExecutionStep.step_number.desc())
            .limit(1)
        )
        result = await db.execute(stmt)
        return result.scalar_one_or_none()

    async def mark_step_approved(
        self,
        db: AsyncSession,
        *,
        step_id: UUID,
        organization_id: UUID,
        approved_by_user_id: UUID,
        expected_digest: str,
    ) -> bool:
        """Atomically approve an exact waiting approval_gate step matching expected_digest."""
        stmt = (
            update(AgentExecutionStep)
            .where(
                AgentExecutionStep.id == step_id,
                AgentExecutionStep.organization_id == organization_id,
                AgentExecutionStep.step_type == "approval_gate",
                AgentExecutionStep.status == "waiting_for_approval",
                AgentExecutionStep.approved_by_user_id.is_(None),
                AgentExecutionStep.action_digest == expected_digest,
            )
            .values(
                status="completed",
                approved_by_user_id=approved_by_user_id,
                approved_at=datetime.now(timezone.utc),
            )
        )
        result = await db.execute(stmt)
        await db.flush()
        return result.rowcount == 1


agent_execution_step_repository = AgentExecutionStepRepository()
