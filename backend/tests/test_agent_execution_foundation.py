import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import event, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.errors import NotFoundError
from app.execution.lifecycle import InvalidStateTransitionError
from app.models import (
    Agent,
    AgentExecution,
    AgentExecutionStep,
    AuditLog,
    Base,
    Organization,
    OrganizationMembership,
    User,
)
from app.repositories.agent_execution_repository import agent_execution_repository
from app.repositories.agent_execution_step_repository import (
    agent_execution_step_repository,
    compute_action_digest,
    verify_action_digest,
)
from app.services.agent_execution_service import agent_execution_service


async def _seed_org_agent_execution(
    db: AsyncSession,
    *,
    slug: str,
    email: str,
    status: str = "running",
    started_at: datetime | None = None,
    heartbeat_at: datetime | None = None,
) -> tuple[Organization, User, Agent, AgentExecution]:
    org = Organization(name=f"Org {slug}", slug=slug)
    user = User(email=email, full_name=f"User {slug}", is_active=True)
    db.add_all([org, user])
    await db.flush()

    db.add(OrganizationMembership(organization_id=org.id, user_id=user.id, role="admin"))
    agent = Agent(
        organization_id=org.id,
        created_by_user_id=user.id,
        name=f"Agent {slug}",
        description="Test agent",
        domain="Operations",
        status="Active",
        system_instructions="Be helpful.",
        require_approval=False,
    )
    db.add(agent)
    await db.flush()

    execution = AgentExecution(
        organization_id=org.id,
        agent_id=agent.id,
        triggered_by_user_id=user.id,
        source="direct_api",
        input_prompt="Test task",
        status=status,
        require_approval=(status == "waiting_for_approval"),
        started_at=started_at or datetime.now(timezone.utc),
        heartbeat_at=heartbeat_at,
    )
    db.add(execution)
    await db.commit()
    await db.refresh(execution)
    return org, user, agent, execution


# =========================================================
# 1. Migration Structure & Lineage
# =========================================================


def test_alembic_0008_linear_head_and_revises_0007() -> None:
    backend_dir = Path(__file__).resolve().parents[1]
    alembic_cfg = Config(str(backend_dir / "alembic.ini"))
    alembic_cfg.set_main_option("script_location", str(backend_dir / "alembic"))
    script = ScriptDirectory.from_config(alembic_cfg)

    heads = script.get_heads()
    assert len(heads) == 1
    assert "0008_agent_execution_steps" in [
        r.revision for r in script.walk_revisions(base="0007_user_auth_fields", head=heads[0])
    ]

    rev = script.get_revision("0008_agent_execution_steps")
    assert rev is not None
    assert rev.down_revision == "0007_user_auth_fields"
    assert callable(rev.module.upgrade)
    assert callable(rev.module.downgrade)


# =========================================================
# 2. Composite Tenant FK & Step Numbering
# =========================================================


@pytest.mark.anyio
async def test_execution_step_composite_fk_blocks_cross_tenant_reference() -> None:
    local_engine = create_async_engine("sqlite+aiosqlite:///:memory:", future=True)

    @event.listens_for(local_engine.sync_engine, "connect")
    def _enable_sqlite_fk(dbapi_conn, _conn_record):
        cursor = dbapi_conn.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    async with local_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_factory = async_sessionmaker(local_engine, class_=AsyncSession, expire_on_commit=False)
    try:
        async with session_factory() as db:
            org1, _, _, exec1 = await _seed_org_agent_execution(
                db, slug="step-fk-1", email="step-fk-1@example.com"
            )
            org2, _, _, _ = await _seed_org_agent_execution(
                db, slug="step-fk-2", email="step-fk-2@example.com"
            )

            # Valid same-org step succeeds
            good = AgentExecutionStep(
                execution_id=exec1.id,
                organization_id=org1.id,
                step_number=1,
                step_type="llm_reasoning",
                status="completed",
            )
            db.add(good)
            await db.commit()

            # Cross-org step referencing Org 1 execution with Org 2 organization_id must fail
            bad = AgentExecutionStep(
                execution_id=exec1.id,
                organization_id=org2.id,
                step_number=2,
                step_type="llm_reasoning",
                status="completed",
            )
            db.add(bad)
            with pytest.raises(IntegrityError):
                await db.commit()
            await db.rollback()
    finally:
        await local_engine.dispose()


@pytest.mark.anyio
async def test_step_repository_sequential_numbering_and_tenant_scoping(
    db_session: AsyncSession,
) -> None:
    org1, _, _, exec1 = await _seed_org_agent_execution(
        db_session, slug="seq-org-1", email="seq-1@example.com"
    )
    org2, _, _, _ = await _seed_org_agent_execution(
        db_session, slug="seq-org-2", email="seq-2@example.com"
    )

    s1 = await agent_execution_step_repository.create_step(
        db_session,
        execution_id=exec1.id,
        organization_id=org1.id,
        step_type="knowledge_retrieval",
        status="completed",
        input_summary={"query_len": 12},
        output_summary={"chunk_count": 2},
    )
    s2 = await agent_execution_step_repository.create_step(
        db_session,
        execution_id=exec1.id,
        organization_id=org1.id,
        step_type="llm_reasoning",
        status="completed",
        tokens_used=150,
        latency_ms=420,
    )
    await db_session.commit()

    assert s1.step_number == 1
    assert s2.step_number == 2

    # Tenant-scoped read
    org1_steps = await agent_execution_step_repository.list_by_execution(
        db_session, exec1.id, org1.id
    )
    assert [s.step_number for s in org1_steps] == [1, 2]

    org2_steps = await agent_execution_step_repository.list_by_execution(
        db_session, exec1.id, org2.id
    )
    assert org2_steps == []

    # Cross-tenant creation is rejected
    with pytest.raises(NotFoundError):
        await agent_execution_step_repository.create_step(
            db_session,
            execution_id=exec1.id,
            organization_id=org2.id,
            step_type="llm_reasoning",
            status="completed",
        )


# =========================================================
# 3. Exact Pending Action Digest & Atomic Step Approval
# =========================================================


@pytest.mark.anyio
async def test_pending_action_digest_and_atomic_approval(
    db_session: AsyncSession,
) -> None:
    org, user, _, execution = await _seed_org_agent_execution(
        db_session, slug="digest-org", email="digest@example.com", status="waiting_for_approval"
    )
    payload = {"source_id": str(uuid.uuid4()), "query": "security policy"}

    step = await agent_execution_step_repository.create_step(
        db_session,
        execution_id=execution.id,
        organization_id=org.id,
        step_type="approval_gate",
        status="waiting_for_approval",
        tool_name="knowledge_search",
        pending_action_payload=payload,
    )
    await db_session.commit()

    assert step.action_digest == compute_action_digest("knowledge_search", payload)
    assert verify_action_digest(step, "knowledge_search", payload) is True
    assert verify_action_digest(step, "knowledge_search", {"query": "tampered"}) is False
    assert verify_action_digest(step, "other_tool", payload) is False

    # Wrong digest cannot approve
    bad_approve = await agent_execution_step_repository.mark_step_approved(
        db_session,
        step_id=step.id,
        organization_id=org.id,
        approved_by_user_id=user.id,
        expected_digest="0" * 64,
    )
    assert bad_approve is False

    # Matching digest approves once
    ok = await agent_execution_step_repository.mark_step_approved(
        db_session,
        step_id=step.id,
        organization_id=org.id,
        approved_by_user_id=user.id,
        expected_digest=step.action_digest,
    )
    assert ok is True

    # Double approval rejected
    second = await agent_execution_step_repository.mark_step_approved(
        db_session,
        step_id=step.id,
        organization_id=org.id,
        approved_by_user_id=user.id,
        expected_digest=step.action_digest,
    )
    assert second is False


# =========================================================
# 4. Atomic Execution Transitions & Race Protection
# =========================================================


@pytest.mark.anyio
async def test_atomic_transition_prevents_cancel_vs_complete_overwrite(
    db_session: AsyncSession,
) -> None:
    org, _, _, execution = await _seed_org_agent_execution(
        db_session, slug="race-org", email="race@example.com", status="running"
    )

    won_cancel = await agent_execution_repository.atomic_transition(
        db_session,
        execution_id=execution.id,
        organization_id=org.id,
        expected_statuses=("running",),
        target_status="cancelled",
        error_message="User cancelled",
        completed_at=datetime.now(timezone.utc),
    )
    assert won_cancel is True

    # Stale completion worker cannot overwrite cancelled status
    won_complete = await agent_execution_repository.atomic_transition(
        db_session,
        execution_id=execution.id,
        organization_id=org.id,
        expected_statuses=("running",),
        target_status="completed",
        output_result="Should not win",
        tokens_used=999,
    )
    assert won_complete is False

    await db_session.commit()
    await db_session.refresh(execution)
    assert execution.status == "cancelled"
    assert execution.output_result is None
    assert execution.tokens_used == 0


@pytest.mark.anyio
async def test_service_complete_execution_rejects_already_cancelled(
    db_session: AsyncSession,
) -> None:
    org, _, _, execution = await _seed_org_agent_execution(
        db_session, slug="svc-race-org", email="svc-race@example.com", status="cancelled"
    )
    with pytest.raises(InvalidStateTransitionError):
        await agent_execution_service.complete_execution(
            db=db_session,
            execution_id=execution.id,
            output_result="Late result",
            organization_id=org.id,
        )


# =========================================================
# 5. Heartbeat & Stale Execution Recovery
# =========================================================


@pytest.mark.anyio
async def test_touch_heartbeat_and_recover_stale_executions(
    db_session: AsyncSession,
) -> None:
    now = datetime.now(timezone.utc)
    stale_time = now - timedelta(minutes=10)
    fresh_time = now - timedelta(seconds=15)

    org, _, _, stale_exec = await _seed_org_agent_execution(
        db_session,
        slug="stale-org",
        email="stale@example.com",
        status="running",
        started_at=stale_time,
        heartbeat_at=stale_time,
    )
    _, _, _, fresh_exec = await _seed_org_agent_execution(
        db_session,
        slug="fresh-org",
        email="fresh@example.com",
        status="running",
        started_at=stale_time,
        heartbeat_at=fresh_time,
    )
    _, _, _, waiting_exec = await _seed_org_agent_execution(
        db_session,
        slug="wait-org",
        email="wait@example.com",
        status="waiting_for_approval",
        started_at=stale_time,
    )

    # Touch heartbeat on fresh_exec succeeds; on waiting_exec does nothing
    assert await agent_execution_repository.touch_heartbeat(
        db_session, execution_id=fresh_exec.id, organization_id=fresh_exec.organization_id
    ) is True
    assert await agent_execution_repository.touch_heartbeat(
        db_session, execution_id=waiting_exec.id, organization_id=waiting_exec.organization_id
    ) is False
    await db_session.commit()

    recovered = await agent_execution_service.recover_stale_executions(
        db_session,
        max_age_seconds=180,
    )
    recovered_ids = {r.id for r in recovered}
    assert stale_exec.id in recovered_ids
    assert fresh_exec.id not in recovered_ids
    assert waiting_exec.id not in recovered_ids

    await db_session.refresh(stale_exec)
    assert stale_exec.status == "failed"
    assert stale_exec.completed_at is not None
    assert "abandoned" in (stale_exec.error_message or "").lower()

    logs = (
        await db_session.execute(
            select(AuditLog).where(
                AuditLog.organization_id == org.id,
                AuditLog.action == "agent.execution.recovered_stale",
                AuditLog.resource_id == stale_exec.id,
            )
        )
    ).scalars().all()
    assert len(logs) == 1
