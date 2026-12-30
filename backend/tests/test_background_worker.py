import asyncio
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models import (
    Agent,
    AgentExecution,
    BackgroundJob,
    KnowledgeDocument,
    KnowledgeSource,
    Organization,
    User,
    Workflow,
    WorkflowExecution,
    WorkflowStep,
)
from app.repositories.job_repository import job_repository
from app.worker import (
    BackgroundWorker,
    JobContext,
    JobHandlerRegistry,
    NonRetryableJobError,
    WorkerConfig,
    create_default_registry,
    generate_worker_id,
)


def _make_session_factory(db_session: AsyncSession) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(
        bind=db_session.bind,
        class_=AsyncSession,
        expire_on_commit=False,
        autocommit=False,
        autoflush=False,
    )


def test_default_registry_supports_all_four_job_types() -> None:
    registry = create_default_registry()
    assert registry.supported_types == (
        "agent_execution",
        "document_ingest",
        "document_reindex",
        "workflow_execution",
    )


def test_worker_config_validation_and_unique_ids() -> None:
    id1 = generate_worker_id()
    id2 = generate_worker_id()
    assert id1 != id2
    assert len(id1) <= 100

    with pytest.raises(ValueError, match="worker_id"):
        WorkerConfig(worker_id="   ")
    with pytest.raises(ValueError, match="poll_interval_seconds"):
        WorkerConfig(poll_interval_seconds=0)
    with pytest.raises(ValueError, match="max_backoff_seconds"):
        WorkerConfig(poll_interval_seconds=2.0, max_backoff_seconds=1.0)
    with pytest.raises(ValueError, match="heartbeat_interval_seconds"):
        WorkerConfig(heartbeat_interval_seconds=0)
    with pytest.raises(ValueError, match="heartbeat_interval_seconds \\* 2"):
        WorkerConfig(heartbeat_interval_seconds=91.0, stale_job_max_age_seconds=180)
    # Exact boundary (2x) is valid
    cfg = WorkerConfig(heartbeat_interval_seconds=90.0, stale_job_max_age_seconds=180)
    assert cfg.heartbeat_interval_seconds == 90.0


@pytest.mark.anyio
async def test_worker_claims_dispatches_and_completes_job(db_session: AsyncSession) -> None:
    org = Organization(name="Worker Org", slug="worker-org")
    db_session.add(org)
    await db_session.commit()

    resource_id = uuid.uuid4()
    job, _ = await job_repository.enqueue(
        db_session,
        organization_id=org.id,
        job_type="document_reindex",
        resource_id=resource_id,
        payload={"note": "hello"},
    )
    await db_session.commit()

    observed: list[JobContext] = []

    async def fake_handler(ctx: JobContext) -> None:
        observed.append(ctx)

    registry = JobHandlerRegistry()
    registry.register("document_reindex", fake_handler)

    worker = BackgroundWorker(
        session_factory=_make_session_factory(db_session),
        config=WorkerConfig(worker_id="test-worker-1", heartbeat_interval_seconds=5.0),
        registry=registry,
    )
    processed = await worker.run_once()
    assert processed is True
    assert len(observed) == 1
    assert observed[0].job_id == job.id
    assert observed[0].organization_id == org.id
    assert observed[0].resource_id == resource_id
    assert observed[0].worker_id == "test-worker-1"

    await db_session.refresh(job)
    assert job.status == "completed"
    assert job.attempt_count == 1
    assert job.completed_at is not None
    assert job.error_message is None

    # Empty queue returns False
    assert await worker.run_once() is False


@pytest.mark.anyio
async def test_worker_handles_unknown_job_type(db_session: AsyncSession) -> None:
    org = Organization(name="Unknown Type Org", slug="unknown-type-org")
    db_session.add(org)
    await db_session.flush()

    job, _ = await job_repository.enqueue(
        db_session,
        organization_id=org.id,
        job_type="document_reindex",
        resource_id=uuid.uuid4(),
    )
    await db_session.commit()

    # Empty registry treats document_reindex as an unknown/unregistered job type
    worker = BackgroundWorker(
        session_factory=_make_session_factory(db_session),
        config=WorkerConfig(worker_id="test-worker-unknown"),
        registry=JobHandlerRegistry(),
    )
    assert await worker.run_once() is True

    await db_session.refresh(job)
    assert job.status == "failed"
    assert job.completed_at is not None
    assert "Unknown job_type" in (job.error_message or "")


@pytest.mark.anyio
async def test_worker_retry_backoff_and_exhausted_attempts(db_session: AsyncSession) -> None:
    org = Organization(name="Retry Org", slug="retry-org")
    db_session.add(org)
    await db_session.commit()

    job, _ = await job_repository.enqueue(
        db_session,
        organization_id=org.id,
        job_type="document_ingest",
        resource_id=uuid.uuid4(),
        max_attempts=2,
    )
    await db_session.commit()

    async def failing_handler(_ctx: JobContext) -> None:
        raise RuntimeError("transient upstream timeout")

    registry = JobHandlerRegistry()
    registry.register("document_ingest", failing_handler)

    worker = BackgroundWorker(
        session_factory=_make_session_factory(db_session),
        config=WorkerConfig(
            worker_id="test-worker-retry",
            base_retry_backoff_seconds=10,
            max_retry_backoff_seconds=60,
        ),
        registry=registry,
    )

    # Attempt 1 -> requeued to pending with backoff
    assert await worker.run_once() is True
    await db_session.refresh(job)
    assert job.status == "pending"
    assert job.attempt_count == 1
    assert job.worker_id is None
    assert "RuntimeError" in (job.error_message or "")

    # Make eligible immediately and run attempt 2 -> terminal failed
    await db_session.execute(
        update(BackgroundJob)
        .where(BackgroundJob.id == job.id)
        .values(run_after=datetime.now(timezone.utc) - timedelta(seconds=1))
    )
    await db_session.commit()

    assert await worker.run_once() is True
    await db_session.refresh(job)
    assert job.status == "failed"
    assert job.attempt_count == 2
    assert job.completed_at is not None


@pytest.mark.anyio
async def test_worker_heartbeat_and_cancellation_during_execution(
    db_session: AsyncSession,
) -> None:
    org = Organization(name="Cancel Org", slug="cancel-org")
    db_session.add(org)
    await db_session.commit()

    job, _ = await job_repository.enqueue(
        db_session,
        organization_id=org.id,
        job_type="agent_execution",
        resource_id=uuid.uuid4(),
    )
    await db_session.commit()

    session_factory = _make_session_factory(db_session)
    heartbeat_seen = False
    cancel_observed = False

    async def slow_handler(ctx: JobContext) -> None:
        nonlocal heartbeat_seen, cancel_observed
        async with session_factory() as check_db:
            row = await job_repository.get_by_id(check_db, ctx.job_id)
            initial_hb = row.heartbeat_at if row else None

        # Wait long enough for at least one heartbeat tick
        await asyncio.sleep(0.08)
        async with session_factory() as check_db:
            row = await job_repository.get_by_id(check_db, ctx.job_id)
            if row and initial_hb and row.heartbeat_at and row.heartbeat_at >= initial_hb:
                heartbeat_seen = True

        # Externally cancel the job while running
        async with session_factory() as cancel_db:
            assert (
                await job_repository.cancel(
                    cancel_db, job_id=ctx.job_id, organization_id=ctx.organization_id
                )
                is True
            )
            await cancel_db.commit()

        # Wait for next heartbeat to detect cancellation and set cancel_event
        await asyncio.wait_for(ctx.cancel_event.wait(), timeout=1.0)
        cancel_observed = ctx.cancel_event.is_set()

    registry = JobHandlerRegistry()
    registry.register("agent_execution", slow_handler)

    worker = BackgroundWorker(
        session_factory=session_factory,
        config=WorkerConfig(
            worker_id="test-worker-hb",
            heartbeat_interval_seconds=0.03,
        ),
        registry=registry,
    )

    assert await worker.run_once() is True
    assert heartbeat_seen is True
    assert cancel_observed is True

    # Completion must NOT overwrite cancelled status
    await db_session.refresh(job)
    assert job.status == "cancelled"


@pytest.mark.anyio
async def test_worker_ownership_prevents_overwriting_reclaimed_job(
    db_session: AsyncSession,
) -> None:
    org = Organization(name="Owner Org", slug="owner-org")
    db_session.add(org)
    await db_session.commit()

    job, _ = await job_repository.enqueue(
        db_session,
        organization_id=org.id,
        job_type="workflow_execution",
        resource_id=uuid.uuid4(),
    )
    await db_session.commit()

    session_factory = _make_session_factory(db_session)

    async def hijacked_handler(ctx: JobContext) -> None:
        # Simulate another worker reclaiming this job
        async with session_factory() as db:
            await db.execute(
                update(BackgroundJob)
                .where(BackgroundJob.id == ctx.job_id)
                .values(worker_id="new-owner-worker", attempt_count=2)
            )
            await db.commit()

    registry = JobHandlerRegistry()
    registry.register("workflow_execution", hijacked_handler)

    worker = BackgroundWorker(
        session_factory=session_factory,
        config=WorkerConfig(worker_id="stale-worker", heartbeat_interval_seconds=5.0),
        registry=registry,
    )
    assert await worker.run_once() is True

    await db_session.refresh(job)
    assert job.status == "running"
    assert job.worker_id == "new-owner-worker"
    assert job.attempt_count == 2


@pytest.mark.anyio
async def test_worker_graceful_shutdown_stops_claiming_new_jobs(
    db_session: AsyncSession,
) -> None:
    org = Organization(name="Shutdown Org", slug="shutdown-org")
    db_session.add(org)
    await db_session.commit()

    j1, _ = await job_repository.enqueue(
        db_session,
        organization_id=org.id,
        job_type="document_reindex",
        resource_id=uuid.uuid4(),
    )
    j2, _ = await job_repository.enqueue(
        db_session,
        organization_id=org.id,
        job_type="document_reindex",
        resource_id=uuid.uuid4(),
    )
    await db_session.commit()

    processed_ids: list[uuid.UUID] = []
    worker_ref: dict[str, BackgroundWorker] = {}

    async def handler(ctx: JobContext) -> None:
        processed_ids.append(ctx.job_id)
        # Request graceful shutdown while first job is in flight
        worker_ref["w"].request_shutdown()
        await asyncio.sleep(0.02)

    registry = JobHandlerRegistry()
    registry.register("document_reindex", handler)

    worker = BackgroundWorker(
        session_factory=_make_session_factory(db_session),
        config=WorkerConfig(
            worker_id="test-worker-shutdown",
            poll_interval_seconds=0.05,
            max_backoff_seconds=0.2,
            heartbeat_interval_seconds=5.0,
            shutdown_grace_seconds=2.0,
        ),
        registry=registry,
    )
    worker_ref["w"] = worker

    await worker.run_forever()

    assert len(processed_ids) == 1
    await db_session.refresh(j1)
    await db_session.refresh(j2)
    statuses = {j1.status, j2.status}
    assert statuses == {"completed", "pending"}


@pytest.mark.anyio
async def test_default_handlers_enforce_tenant_ownership_and_skip_approval(
    db_session: AsyncSession,
) -> None:
    org_owner = Organization(name="Owner Tenant", slug="owner-tenant")
    org_other = Organization(name="Other Tenant", slug="other-tenant")
    creator = User(
        email="worker-owner@example.com",
        full_name="Worker Owner",
        is_active=True,
    )
    db_session.add_all([org_owner, org_other, creator])
    await db_session.flush()

    source = KnowledgeSource(
        organization_id=org_owner.id,
        name="Owner Source",
    )
    db_session.add(source)
    await db_session.flush()

    doc = KnowledgeDocument(
        organization_id=org_owner.id,
        source_id=source.id,
        name="secret.txt",
        file_type="TXT",
        storage_path="storage://fake/secret.txt",
        size_bytes=10,
        processing_status="pending",
        indexing_status="not_indexed",
    )
    agent = Agent(
        organization_id=org_owner.id,
        created_by_user_id=creator.id,
        name="Owner Agent",
        description="Owner test agent",
        domain="ops",
        system_instructions="Help safely.",
        status="Active",
        require_approval=True,
    )
    workflow = Workflow(
        organization_id=org_owner.id,
        created_by_user_id=creator.id,
        name="Owner Workflow",
        description="Owner test workflow",
        status="Active",
        trigger_type="Manual",
    )
    db_session.add_all([doc, agent, workflow])
    await db_session.flush()

    agent_exec_paused = AgentExecution(
        organization_id=org_owner.id,
        agent_id=agent.id,
        input_prompt="Do something sensitive",
        status="waiting_for_approval",
        require_approval=True,
    )
    wf_exec_paused = WorkflowExecution(
        workflow_id=workflow.id,
        status="waiting_approval",
        execution_log=[],
    )
    db_session.add_all([agent_exec_paused, wf_exec_paused])
    await db_session.commit()

    session_factory = _make_session_factory(db_session)
    registry = create_default_registry()

    # 1. Cross-tenant document_ingest rejected even with spoofed payload org_id
    doc_handler = registry.get("document_ingest")
    assert doc_handler is not None
    with pytest.raises(NonRetryableJobError):
        await doc_handler(
            JobContext(
                job_id=uuid.uuid4(),
                organization_id=org_other.id,
                job_type="document_ingest",
                resource_id=doc.id,
                worker_id="w1",
                attempt_count=1,
                max_attempts=3,
                payload={"organization_id": str(org_owner.id)},
                session_factory=session_factory,
            )
        )

    # 2. Cross-tenant agent_execution rejected
    agent_handler = registry.get("agent_execution")
    assert agent_handler is not None
    with pytest.raises(NonRetryableJobError):
        await agent_handler(
            JobContext(
                job_id=uuid.uuid4(),
                organization_id=org_other.id,
                job_type="agent_execution",
                resource_id=agent_exec_paused.id,
                worker_id="w1",
                attempt_count=1,
                max_attempts=3,
                payload={"organization_id": str(org_owner.id)},
                session_factory=session_factory,
            )
        )

    # 3. Cross-tenant workflow_execution rejected
    wf_handler = registry.get("workflow_execution")
    assert wf_handler is not None
    with pytest.raises(NonRetryableJobError):
        await wf_handler(
            JobContext(
                job_id=uuid.uuid4(),
                organization_id=org_other.id,
                job_type="workflow_execution",
                resource_id=wf_exec_paused.id,
                worker_id="w1",
                attempt_count=1,
                max_attempts=3,
                payload={"organization_id": str(org_owner.id)},
                session_factory=session_factory,
            )
        )

    # 4. Same-tenant waiting_for_approval / waiting_approval skipped without running engines
    with patch(
        "app.worker.handlers.agent_execution_service.run_existing_execution",
        new_callable=AsyncMock,
    ) as mock_agent_run:
        await agent_handler(
            JobContext(
                job_id=uuid.uuid4(),
                organization_id=org_owner.id,
                job_type="agent_execution",
                resource_id=agent_exec_paused.id,
                worker_id="w1",
                attempt_count=1,
                max_attempts=3,
                payload={},
                session_factory=session_factory,
            )
        )
        mock_agent_run.assert_not_called()

    with patch(
        "app.worker.handlers.workflow_service.execute_existing_workflow_run",
        new_callable=AsyncMock,
    ) as mock_wf_run:
        await wf_handler(
            JobContext(
                job_id=uuid.uuid4(),
                organization_id=org_owner.id,
                job_type="workflow_execution",
                resource_id=wf_exec_paused.id,
                worker_id="w1",
                attempt_count=1,
                max_attempts=3,
                payload={},
                session_factory=session_factory,
            )
        )
        mock_wf_run.assert_not_called()


@pytest.mark.anyio
async def test_worker_shutdown_grace_timeout_cancels_hung_job(
    db_session: AsyncSession,
) -> None:
    org = Organization(name="Grace Timeout Org", slug="grace-timeout-org")
    db_session.add(org)
    await db_session.commit()

    job, _ = await job_repository.enqueue(
        db_session,
        organization_id=org.id,
        job_type="document_reindex",
        resource_id=uuid.uuid4(),
    )
    await db_session.commit()

    started = asyncio.Event()
    cancelled = False

    async def hung_handler(_ctx: JobContext) -> None:
        nonlocal cancelled
        started.set()
        try:
            await asyncio.sleep(10.0)
        except asyncio.CancelledError:
            cancelled = True
            raise

    registry = JobHandlerRegistry()
    registry.register("document_reindex", hung_handler)

    worker = BackgroundWorker(
        session_factory=_make_session_factory(db_session),
        config=WorkerConfig(
            worker_id="test-worker-grace",
            poll_interval_seconds=0.05,
            max_backoff_seconds=0.2,
            heartbeat_interval_seconds=1.0,
            stale_job_max_age_seconds=10,
            shutdown_grace_seconds=0.08,
        ),
        registry=registry,
    )

    run_task = asyncio.create_task(worker.run_forever())
    await asyncio.wait_for(started.wait(), timeout=2.0)
    worker.request_shutdown()
    await asyncio.wait_for(run_task, timeout=2.0)

    assert cancelled is True
    await db_session.refresh(job)
    # Must remain running for stale recovery, never falsely completed
    assert job.status == "running"


@pytest.mark.anyio
async def test_worker_external_task_cancellation(db_session: AsyncSession) -> None:
    org = Organization(name="Ext Cancel Org", slug="ext-cancel-org")
    db_session.add(org)
    await db_session.commit()

    job, _ = await job_repository.enqueue(
        db_session,
        organization_id=org.id,
        job_type="document_reindex",
        resource_id=uuid.uuid4(),
    )
    await db_session.commit()

    started = asyncio.Event()
    cancelled = False

    async def slow_handler(_ctx: JobContext) -> None:
        nonlocal cancelled
        started.set()
        try:
            await asyncio.sleep(10.0)
        except asyncio.CancelledError:
            cancelled = True
            raise

    registry = JobHandlerRegistry()
    registry.register("document_reindex", slow_handler)

    worker = BackgroundWorker(
        session_factory=_make_session_factory(db_session),
        config=WorkerConfig(
            worker_id="test-worker-ext-cancel",
            poll_interval_seconds=0.05,
            max_backoff_seconds=0.2,
            heartbeat_interval_seconds=1.0,
            stale_job_max_age_seconds=10,
            shutdown_grace_seconds=0.08,
        ),
        registry=registry,
    )

    run_task = asyncio.create_task(worker.run_forever())
    await asyncio.wait_for(started.wait(), timeout=2.0)
    run_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(run_task, timeout=2.0)

    assert cancelled is True
    await db_session.refresh(job)
    assert job.status == "running"


@pytest.mark.anyio
async def test_worker_error_sanitization_hides_third_party_messages(
    db_session: AsyncSession,
) -> None:
    org = Organization(name="Sanitize Org", slug="sanitize-org")
    db_session.add(org)
    await db_session.commit()

    job, _ = await job_repository.enqueue(
        db_session,
        organization_id=org.id,
        job_type="document_ingest",
        resource_id=uuid.uuid4(),
        max_attempts=1,
    )
    await db_session.commit()

    async def leaky_handler(_ctx: JobContext) -> None:
        raise RuntimeError("https://api.example.com?api_key=SUPER_SECRET_TOKEN_123")

    registry = JobHandlerRegistry()
    registry.register("document_ingest", leaky_handler)

    worker = BackgroundWorker(
        session_factory=_make_session_factory(db_session),
        config=WorkerConfig(worker_id="test-worker-sanitize"),
        registry=registry,
    )
    assert await worker.run_once() is True

    await db_session.refresh(job)
    assert job.status == "failed"
    assert job.error_message == "Job failed (RuntimeError)."
    assert "SUPER_SECRET_TOKEN_123" not in (job.error_message or "")


@pytest.mark.anyio
async def test_workflow_retry_skips_completed_steps_and_preserves_context(
    db_session: AsyncSession,
) -> None:
    org = Organization(name="WF Resume Org", slug="wf-resume-org")
    creator = User(
        email="wf-resume@example.com",
        full_name="WF Resume User",
        is_active=True,
    )
    db_session.add_all([org, creator])
    await db_session.flush()

    workflow = Workflow(
        organization_id=org.id,
        created_by_user_id=creator.id,
        name="Resumable Workflow",
        description="Tests step checkpointing and resume safety",
        status="Active",
        trigger_type="Manual",
    )
    db_session.add(workflow)
    await db_session.flush()

    step1_id = uuid.uuid4()
    step2_id = uuid.uuid4()
    step3_id = uuid.uuid4()

    step1 = WorkflowStep(
        id=step1_id,
        workflow_id=workflow.id,
        step_order=1,
        type="Trigger",
        title="Start Trigger",
        description="",
        config={"trigger": "Manual"},
        next_step_ids=[str(step2_id)],
    )
    step2 = WorkflowStep(
        id=step2_id,
        workflow_id=workflow.id,
        step_order=2,
        type="Action",
        title="First Action",
        description="",
        config={"action": "log_event", "message": "step-2-ran"},
        next_step_ids=[str(step3_id)],
    )
    step3 = WorkflowStep(
        id=step3_id,
        workflow_id=workflow.id,
        step_order=3,
        type="Action",
        title="Second Action",
        description="",
        config={"action": "log_event", "message": "step-3-ran"},
        next_step_ids=[],
    )
    execution = WorkflowExecution(
        workflow_id=workflow.id,
        triggered_by_user_id=creator.id,
        status="running",
        execution_log=[],
    )
    db_session.add_all([step1, step2, step3, execution])
    await db_session.commit()

    called_messages: list[str] = []

    async def flaky_action(action_name: str, config: dict, organization_id, context: dict) -> dict:
        msg = config.get("message", "")
        called_messages.append(msg)
        if msg == "step-3-ran" and len([m for m in called_messages if m == "step-3-ran"]) == 1:
            raise RuntimeError("transient step 3 error")
        return {
            "status": "completed",
            "action": action_name,
            "seen_step2": str(step2_id) in context.get("steps", {}),
        }

    session_factory = _make_session_factory(db_session)
    registry = create_default_registry()
    wf_handler = registry.get("workflow_execution")
    assert wf_handler is not None

    ctx = JobContext(
        job_id=uuid.uuid4(),
        organization_id=org.id,
        job_type="workflow_execution",
        resource_id=execution.id,
        worker_id="wf-worker",
        attempt_count=1,
        max_attempts=3,
        payload={},
        session_factory=session_factory,
    )

    with patch(
        "app.services.workflow_service.default_action_adapter.execute_action_step",
        side_effect=flaky_action,
    ):
        # Attempt 1: runs step 1, step 2 (checkpointed), fails on step 3 -> handler surfaces failure
        with pytest.raises(NonRetryableJobError, match="Workflow execution failed"):
            await wf_handler(ctx)
        await db_session.refresh(execution)
        assert execution.status == "failed"
        assert called_messages == ["step-2-ran", "step-3-ran"]
        completed_step_ids = [
            e["step_id"] for e in execution.execution_log if e.get("status") == "completed"
        ]
        assert completed_step_ids == [str(step1_id), str(step2_id)]

        # Reset execution back to running (simulating retry of unfinished workflow)
        await db_session.execute(
            update(WorkflowExecution)
            .where(WorkflowExecution.id == execution.id)
            .values(status="running")
        )
        await db_session.commit()

        # Attempt 2: must skip step 1 & step 2 and resume directly at step 3
        await wf_handler(ctx)
        await db_session.refresh(execution)
        assert execution.status == "completed"
        # step-2-ran must NOT have been called a second time
        assert called_messages == ["step-2-ran", "step-3-ran", "step-3-ran"]
        step3_entry = next(
            e for e in execution.execution_log
            if e.get("step_id") == str(step3_id) and e.get("status") == "completed"
        )
        # Context from prior completed step 2 was preserved
        assert step3_entry["output"]["seen_step2"] is True


@pytest.mark.anyio
async def test_worker_cooperative_cancel_stops_workflow_between_steps(
    db_session: AsyncSession,
) -> None:
    org = Organization(name="WF Cancel Org", slug="wf-cancel-org")
    creator = User(
        email="wf-cancel@example.com",
        full_name="WF Cancel User",
        is_active=True,
    )
    db_session.add_all([org, creator])
    await db_session.flush()

    workflow = Workflow(
        organization_id=org.id,
        created_by_user_id=creator.id,
        name="Cancellable Workflow",
        description="Stops cooperatively between steps",
        status="Active",
        trigger_type="Manual",
    )
    db_session.add(workflow)
    await db_session.flush()

    step1_id = uuid.uuid4()
    step2_id = uuid.uuid4()
    step1 = WorkflowStep(
        id=step1_id,
        workflow_id=workflow.id,
        step_order=1,
        type="Trigger",
        title="Start",
        description="",
        config={"trigger": "Manual"},
        next_step_ids=[str(step2_id)],
    )
    step2 = WorkflowStep(
        id=step2_id,
        workflow_id=workflow.id,
        step_order=2,
        type="Action",
        title="Should Not Run",
        description="",
        config={"action": "log_event", "message": "should-not-run"},
        next_step_ids=[],
    )
    execution = WorkflowExecution(
        workflow_id=workflow.id,
        triggered_by_user_id=creator.id,
        status="running",
        execution_log=[],
    )
    db_session.add_all([step1, step2, execution])
    await db_session.commit()

    cancel_event = asyncio.Event()
    cancel_event.set()

    with patch(
        "app.services.workflow_service.default_action_adapter.execute_action_step",
        new_callable=AsyncMock,
    ) as mock_action:
        wf_handler = create_default_registry().get("workflow_execution")
        assert wf_handler is not None
        await wf_handler(
            JobContext(
                job_id=uuid.uuid4(),
                organization_id=org.id,
                job_type="workflow_execution",
                resource_id=execution.id,
                worker_id="wf-cancel-worker",
                attempt_count=1,
                max_attempts=3,
                payload={},
                session_factory=_make_session_factory(db_session),
                cancel_event=cancel_event,
            )
        )
        mock_action.assert_not_called()

    await db_session.refresh(execution)
    assert execution.status == "running"


@pytest.mark.anyio
async def test_failed_agent_execution_does_not_complete_job(
    db_session: AsyncSession,
) -> None:
    from types import SimpleNamespace

    org = Organization(name="Fail Agent Job Org", slug="fail-agent-job-org")
    creator = User(
        email="fail-agent-job@example.com",
        full_name="Fail Agent User",
        is_active=True,
    )
    db_session.add_all([org, creator])
    await db_session.flush()

    agent = Agent(
        organization_id=org.id,
        created_by_user_id=creator.id,
        name="Fail Agent",
        description="Always fails",
        domain="ops",
        system_instructions="Fail safely.",
        status="Active",
        require_approval=False,
    )
    db_session.add(agent)
    await db_session.flush()

    exec_row = AgentExecution(
        organization_id=org.id,
        agent_id=agent.id,
        triggered_by_user_id=creator.id,
        input_prompt="Trigger failure",
        status="running",
        require_approval=False,
    )
    db_session.add(exec_row)
    await db_session.flush()

    job, _ = await job_repository.enqueue(
        db_session,
        organization_id=org.id,
        job_type="agent_execution",
        resource_id=exec_row.id,
    )
    await db_session.commit()

    worker = BackgroundWorker(
        session_factory=_make_session_factory(db_session),
        config=WorkerConfig(worker_id="w-fail-agent"),
        registry=create_default_registry(),
    )

    with patch(
        "app.worker.handlers.agent_execution_service.run_existing_execution",
        new_callable=AsyncMock,
        return_value=SimpleNamespace(status="failed"),
    ):
        assert await worker.run_once() is True

    await db_session.refresh(job)
    assert job.status == "failed"
    assert job.attempt_count == 1
    assert "Agent execution failed" in (job.error_message or "")


@pytest.mark.anyio
async def test_failed_workflow_execution_does_not_complete_job(
    db_session: AsyncSession,
) -> None:
    from types import SimpleNamespace

    org = Organization(name="Fail WF Job Org", slug="fail-wf-job-org")
    creator = User(
        email="fail-wf-job@example.com",
        full_name="Fail WF User",
        is_active=True,
    )
    db_session.add_all([org, creator])
    await db_session.flush()

    workflow = Workflow(
        organization_id=org.id,
        created_by_user_id=creator.id,
        name="Fail Workflow",
        description="Returns failed execution status",
        status="Active",
        trigger_type="Manual",
    )
    db_session.add(workflow)
    await db_session.flush()

    wf_exec = WorkflowExecution(
        workflow_id=workflow.id,
        triggered_by_user_id=creator.id,
        status="running",
        execution_log=[],
    )
    db_session.add(wf_exec)
    await db_session.flush()

    job, _ = await job_repository.enqueue(
        db_session,
        organization_id=org.id,
        job_type="workflow_execution",
        resource_id=wf_exec.id,
    )
    await db_session.commit()

    worker = BackgroundWorker(
        session_factory=_make_session_factory(db_session),
        config=WorkerConfig(worker_id="w-fail-wf"),
        registry=create_default_registry(),
    )

    with patch(
        "app.worker.handlers.workflow_service.execute_existing_workflow_run",
        new_callable=AsyncMock,
        return_value=SimpleNamespace(status="failed"),
    ):
        assert await worker.run_once() is True

    await db_session.refresh(job)
    assert job.status == "failed"
    assert job.attempt_count == 1
    assert "Workflow execution failed" in (job.error_message or "")


@pytest.mark.anyio
async def test_workflow_resumes_after_approved_entry_without_repeating_approval(
    db_session: AsyncSession,
) -> None:
    org = Organization(name="Approved Resume Org", slug="approved-resume-org")
    creator = User(
        email="approved-resume@example.com",
        full_name="Approved Resume User",
        is_active=True,
    )
    db_session.add_all([org, creator])
    await db_session.flush()

    workflow = Workflow(
        organization_id=org.id,
        created_by_user_id=creator.id,
        name="Approved Resume Workflow",
        description="Resumes cleanly past approved step",
        status="Active",
        trigger_type="Manual",
    )
    db_session.add(workflow)
    await db_session.flush()

    s1_id, s2_id, s3_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    s1 = WorkflowStep(
        id=s1_id,
        workflow_id=workflow.id,
        step_order=1,
        type="Trigger",
        title="Start",
        description="",
        config={"trigger": "Manual"},
        next_step_ids=[str(s2_id)],
    )
    s2 = WorkflowStep(
        id=s2_id,
        workflow_id=workflow.id,
        step_order=2,
        type="Human Approval",
        title="Approve Action",
        description="",
        config={},
        next_step_ids=[str(s3_id)],
    )
    s3 = WorkflowStep(
        id=s3_id,
        workflow_id=workflow.id,
        step_order=3,
        type="Action",
        title="Downstream Action",
        description="",
        config={"action": "log_event", "message": "after-approval"},
        next_step_ids=[],
    )
    execution = WorkflowExecution(
        workflow_id=workflow.id,
        triggered_by_user_id=creator.id,
        status="running",
        execution_log=[
            {
                "step_id": str(s1_id),
                "step_order": 1,
                "type": "Trigger",
                "title": "Start",
                "status": "completed",
                "output": {"status": "fired"},
            },
            {
                "step_id": str(s2_id),
                "step_order": 2,
                "type": "Human Approval",
                "title": "Approve Action",
                "status": "approved",
                "resume_step_id": str(s3_id),
            },
        ],
    )
    db_session.add_all([s1, s2, s3, execution])
    await db_session.commit()

    called_messages: list[str] = []

    async def fake_action(action_name: str, config: dict, organization_id, context: dict) -> dict:
        called_messages.append(config.get("message", ""))
        return {"status": "completed", "action": action_name}

    with patch(
        "app.services.workflow_service.default_action_adapter.execute_action_step",
        side_effect=fake_action,
    ):
        wf_handler = create_default_registry().get("workflow_execution")
        assert wf_handler is not None
        await wf_handler(
            JobContext(
                job_id=uuid.uuid4(),
                organization_id=org.id,
                job_type="workflow_execution",
                resource_id=execution.id,
                worker_id="w-approved-resume",
                attempt_count=1,
                max_attempts=3,
                payload={},
                session_factory=_make_session_factory(db_session),
            )
        )

    await db_session.refresh(execution)
    assert execution.status == "completed"
    assert called_messages == ["after-approval"]
    # Human Approval step must NOT have been re-entered as waiting_approval
    assert not any(e.get("status") == "waiting_approval" for e in execution.execution_log)


@pytest.mark.anyio
async def test_workflow_resumes_false_condition_branch_only(
    db_session: AsyncSession,
) -> None:
    org = Organization(name="Cond Resume Org", slug="cond-resume-org")
    creator = User(
        email="cond-resume@example.com",
        full_name="Cond Resume User",
        is_active=True,
    )
    db_session.add_all([org, creator])
    await db_session.flush()

    workflow = Workflow(
        organization_id=org.id,
        created_by_user_id=creator.id,
        name="Conditional Resume Workflow",
        description="Resumes down false branch only",
        status="Active",
        trigger_type="Manual",
    )
    db_session.add(workflow)
    await db_session.flush()

    s_cond, s_true, s_false = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    cond_step = WorkflowStep(
        id=s_cond,
        workflow_id=workflow.id,
        step_order=1,
        type="Condition",
        title="Branch Check",
        description="",
        config={"condition": "False"},
        next_step_ids=[str(s_true), str(s_false)],
    )
    true_step = WorkflowStep(
        id=s_true,
        workflow_id=workflow.id,
        step_order=2,
        type="Action",
        title="True Branch",
        description="",
        config={"action": "log_event", "message": "true-branch"},
        next_step_ids=[],
    )
    false_step = WorkflowStep(
        id=s_false,
        workflow_id=workflow.id,
        step_order=3,
        type="Action",
        title="False Branch",
        description="",
        config={"action": "log_event", "message": "false-branch"},
        next_step_ids=[],
    )
    execution = WorkflowExecution(
        workflow_id=workflow.id,
        triggered_by_user_id=creator.id,
        status="running",
        execution_log=[
            {
                "step_id": str(s_cond),
                "step_order": 1,
                "type": "Condition",
                "title": "Branch Check",
                "status": "completed",
                "output": {"condition": "False", "evaluated": False},
            }
        ],
    )
    db_session.add_all([cond_step, true_step, false_step, execution])
    await db_session.commit()

    called_messages: list[str] = []

    async def fake_action(action_name: str, config: dict, organization_id, context: dict) -> dict:
        called_messages.append(config.get("message", ""))
        return {"status": "completed", "action": action_name}

    with patch(
        "app.services.workflow_service.default_action_adapter.execute_action_step",
        side_effect=fake_action,
    ):
        wf_handler = create_default_registry().get("workflow_execution")
        assert wf_handler is not None
        await wf_handler(
            JobContext(
                job_id=uuid.uuid4(),
                organization_id=org.id,
                job_type="workflow_execution",
                resource_id=execution.id,
                worker_id="w-cond-resume",
                attempt_count=1,
                max_attempts=3,
                payload={},
                session_factory=_make_session_factory(db_session),
            )
        )

    await db_session.refresh(execution)
    assert execution.status == "completed"
    assert called_messages == ["false-branch"]


@pytest.mark.anyio
async def test_workflow_already_completed_steps_finalizes_without_rerun(
    db_session: AsyncSession,
) -> None:
    org = Organization(name="All Done Org", slug="all-done-org")
    creator = User(
        email="all-done@example.com",
        full_name="All Done User",
        is_active=True,
    )
    db_session.add_all([org, creator])
    await db_session.flush()

    workflow = Workflow(
        organization_id=org.id,
        created_by_user_id=creator.id,
        name="Already Done Workflow",
        description="All steps already completed in log",
        status="Active",
        trigger_type="Manual",
    )
    db_session.add(workflow)
    await db_session.flush()

    s1_id, s2_id = uuid.uuid4(), uuid.uuid4()
    s1 = WorkflowStep(
        id=s1_id,
        workflow_id=workflow.id,
        step_order=1,
        type="Trigger",
        title="Start",
        description="",
        config={"trigger": "Manual"},
        next_step_ids=[str(s2_id)],
    )
    s2 = WorkflowStep(
        id=s2_id,
        workflow_id=workflow.id,
        step_order=2,
        type="Action",
        title="Final Action",
        description="",
        config={"action": "log_event", "message": "already-ran"},
        next_step_ids=[],
    )
    execution = WorkflowExecution(
        workflow_id=workflow.id,
        triggered_by_user_id=creator.id,
        status="running",
        execution_log=[
            {
                "step_id": str(s1_id),
                "step_order": 1,
                "type": "Trigger",
                "title": "Start",
                "status": "completed",
                "output": {"status": "fired"},
            },
            {
                "step_id": str(s2_id),
                "step_order": 2,
                "type": "Action",
                "title": "Final Action",
                "status": "completed",
                "output": {"status": "completed"},
            },
        ],
    )
    db_session.add_all([s1, s2, execution])
    await db_session.commit()

    with patch(
        "app.services.workflow_service.default_action_adapter.execute_action_step",
        new_callable=AsyncMock,
    ) as mock_action:
        wf_handler = create_default_registry().get("workflow_execution")
        assert wf_handler is not None
        await wf_handler(
            JobContext(
                job_id=uuid.uuid4(),
                organization_id=org.id,
                job_type="workflow_execution",
                resource_id=execution.id,
                worker_id="w-all-done",
                attempt_count=1,
                max_attempts=3,
                payload={},
                session_factory=_make_session_factory(db_session),
            )
        )
        mock_action.assert_not_called()

    await db_session.refresh(execution)
    assert execution.status == "completed"
    assert execution.completed_at is not None
