from datetime import datetime, timedelta, timezone
from typing import Sequence
from uuid import UUID
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.agent_execution import AgentExecution


class AgentExecutionRepository:
    """Encapsulates database access for AgentExecution entities."""

    async def create(
        self,
        db: AsyncSession,
        organization_id: UUID,
        agent_id: UUID,
        triggered_by_user_id: UUID | None,
        source: str,
        source_reference_id: UUID | None,
        input_prompt: str,
        status: str,
        require_approval: bool,
    ) -> AgentExecution:
        execution = AgentExecution(
            organization_id=organization_id,
            agent_id=agent_id,
            triggered_by_user_id=triggered_by_user_id,
            source=source,
            source_reference_id=source_reference_id,
            input_prompt=input_prompt,
            status=status,
            require_approval=require_approval,
            started_at=datetime.now(timezone.utc),
        )
        db.add(execution)
        await db.flush()
        return execution

    async def get_by_id(
        self,
        db: AsyncSession,
        execution_id: UUID,
    ) -> AgentExecution | None:
        stmt = select(AgentExecution).where(AgentExecution.id == execution_id)
        result = await db.execute(stmt)
        return result.scalar_one_or_none()

    async def list_by_agent(
        self,
        db: AsyncSession,
        agent_id: UUID,
        organization_id: UUID | None = None,
        status: str | None = None,
        skip: int = 0,
        limit: int = 100,
    ) -> Sequence[AgentExecution]:
        stmt = select(AgentExecution).where(AgentExecution.agent_id == agent_id)
        if organization_id is not None:
            stmt = stmt.where(AgentExecution.organization_id == organization_id)
        if status is not None:
            stmt = stmt.where(AgentExecution.status == status)

        stmt = stmt.order_by(AgentExecution.started_at.desc()).offset(skip).limit(limit)
        result = await db.execute(stmt)
        return result.scalars().all()

    async def list_by_organization(
        self,
        db: AsyncSession,
        organization_id: UUID,
        status: str | None = None,
        skip: int = 0,
        limit: int = 100,
    ) -> Sequence[AgentExecution]:
        stmt = select(AgentExecution).where(AgentExecution.organization_id == organization_id)
        if status is not None:
            stmt = stmt.where(AgentExecution.status == status)

        stmt = stmt.order_by(AgentExecution.started_at.desc()).offset(skip).limit(limit)
        result = await db.execute(stmt)
        return result.scalars().all()

    async def update_status(
        self,
        db: AsyncSession,
        execution: AgentExecution,
        status: str,
        error_message: str | None = None,
        tokens_used: int | None = None,
        latency_ms: int | None = None,
        completed_at: datetime | None = None,
    ) -> AgentExecution:
        execution.status = status
        if error_message is not None:
            execution.error_message = error_message
        if tokens_used is not None:
            execution.tokens_used = tokens_used
        if latency_ms is not None:
            execution.latency_ms = latency_ms
        if completed_at is not None:
            execution.completed_at = completed_at
        execution.updated_at = datetime.now(timezone.utc)
        await db.flush()
        return execution


    async def update_result(
        self,
        db: AsyncSession,
        execution: AgentExecution,
        output_result: str,
        tokens_used: int = 0,
        latency_ms: int = 0,
        completed_at: datetime | None = None,
    ) -> AgentExecution:
        execution.output_result = output_result
        execution.tokens_used = tokens_used
        execution.latency_ms = latency_ms
        if completed_at is not None:
            execution.completed_at = completed_at
        execution.updated_at = datetime.now(timezone.utc)
        await db.flush()
        return execution

    async def update_approval(
        self,
        db: AsyncSession,
        execution: AgentExecution,
        approved_by_user_id: UUID,
        status: str = "running",
    ) -> AgentExecution:
        execution.approved_by_user_id = approved_by_user_id
        execution.status = status
        execution.updated_at = datetime.now(timezone.utc)
        await db.flush()
        return execution

    async def atomic_transition(
        self,
        db: AsyncSession,
        *,
        execution_id: UUID,
        organization_id: UUID,
        expected_statuses: Sequence[str],
        target_status: str,
        output_result: str | None = None,
        error_message: str | None = None,
        tokens_used: int | None = None,
        latency_ms: int | None = None,
        approved_by_user_id: UUID | None = None,
        completed_at: datetime | None = None,
        heartbeat_at: datetime | None = None,
    ) -> bool:
        """Conditionally transition execution status only if current status is in expected_statuses.

        Returns True when this caller won the transition (rowcount == 1), False otherwise.
        """
        if not expected_statuses:
            return False

        now = datetime.now(timezone.utc)
        values: dict[str, object] = {
            "status": target_status,
            "updated_at": now,
        }
        if output_result is not None:
            values["output_result"] = output_result
        if error_message is not None:
            values["error_message"] = error_message
        if tokens_used is not None:
            values["tokens_used"] = tokens_used
        if latency_ms is not None:
            values["latency_ms"] = latency_ms
        if approved_by_user_id is not None:
            values["approved_by_user_id"] = approved_by_user_id
        if completed_at is not None:
            values["completed_at"] = completed_at
        if heartbeat_at is not None:
            values["heartbeat_at"] = heartbeat_at
        elif target_status == "running":
            values["heartbeat_at"] = now

        stmt = (
            update(AgentExecution)
            .where(
                AgentExecution.id == execution_id,
                AgentExecution.organization_id == organization_id,
                AgentExecution.status.in_(list(expected_statuses)),
            )
            .values(**values)
        )
        result = await db.execute(stmt)
        await db.flush()
        return result.rowcount == 1

    async def touch_heartbeat(
        self,
        db: AsyncSession,
        *,
        execution_id: UUID,
        organization_id: UUID,
        now: datetime | None = None,
    ) -> bool:
        """Update heartbeat_at only if the execution is still in 'running' state."""
        ts = now or datetime.now(timezone.utc)
        stmt = (
            update(AgentExecution)
            .where(
                AgentExecution.id == execution_id,
                AgentExecution.organization_id == organization_id,
                AgentExecution.status == "running",
            )
            .values(heartbeat_at=ts, updated_at=ts)
        )
        result = await db.execute(stmt)
        await db.flush()
        return result.rowcount == 1

    async def recover_stale_executions(
        self,
        db: AsyncSession,
        *,
        max_age_seconds: int = 180,
        organization_id: UUID | None = None,
        now: datetime | None = None,
    ) -> list[AgentExecution]:
        """Atomically mark abandoned 'running' executions older than max_age_seconds as 'failed'."""
        if max_age_seconds <= 0:
            raise ValueError("max_age_seconds must be greater than 0.")

        ref_now = now or datetime.now(timezone.utc)
        cutoff = ref_now - timedelta(seconds=max_age_seconds)
        last_alive = func.coalesce(AgentExecution.heartbeat_at, AgentExecution.started_at)

        select_stmt = select(AgentExecution).where(
            AgentExecution.status == "running",
            last_alive < cutoff,
        )
        if organization_id is not None:
            select_stmt = select_stmt.where(AgentExecution.organization_id == organization_id)

        candidates = list((await db.execute(select_stmt)).scalars().all())
        recovered: list[AgentExecution] = []
        for candidate in candidates:
            won = await self.atomic_transition(
                db,
                execution_id=candidate.id,
                organization_id=candidate.organization_id,
                expected_statuses=("running",),
                target_status="failed",
                error_message="Execution abandoned after worker timeout.",
                completed_at=ref_now,
            )
            if won:
                await db.refresh(candidate)
                recovered.append(candidate)
        return recovered

    async def delete(self, db: AsyncSession, execution: AgentExecution) -> None:
        await db.delete(execution)
        await db.flush()


agent_execution_repository = AgentExecutionRepository()
