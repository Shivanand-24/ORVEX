import io
import uuid
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.jwt import create_access_token
from app.embeddings.schemas import EmbeddingBatchResponse
from app.models import (
    Agent,
    AgentExecution,
    AuditLog,
    BackgroundJob,
    KnowledgeDocument,
    KnowledgeSource,
    Organization,
    OrganizationMembership,
    User,
    Workflow,
    WorkflowExecution,
    WorkflowStep,
)
from app.repositories.job_repository import job_repository
from app.services.document_ingestion_service import document_ingestion_service
from tests.conftest import TEST_AUTH_SECRET


async def _setup_org_user(
    db_session: AsyncSession,
    *,
    slug: str,
    email: str,
    role: str = "admin",
) -> tuple[Organization, User, dict[str, str]]:
    org = Organization(name=f"Org {slug}", slug=slug)
    user = User(email=email, full_name=f"User {slug}", is_active=True)
    db_session.add_all([org, user])
    await db_session.flush()
    db_session.add(
        OrganizationMembership(
            organization_id=org.id,
            user_id=user.id,
            role=role,
        )
    )
    await db_session.flush()
    token, _ = create_access_token(user.id)
    return org, user, {"Authorization": f"Bearer {token}"}


@pytest.mark.anyio
async def test_async_document_upload_reindex_idempotency_and_cleanup(
    client: TestClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(settings, "AUTH_SECRET_KEY", TEST_AUTH_SECRET)
    monkeypatch.setattr(settings, "DOCUMENT_STORAGE_DIR", str(tmp_path))

    org, _user, headers = await _setup_org_user(
        db_session, slug="async-doc-org", email="async-doc@example.com"
    )
    source = KnowledgeSource(organization_id=org.id, name="Async Docs")
    db_session.add(source)
    await db_session.commit()
    org_id = org.id
    source_id = source.id

    # Empty and >128 char Idempotency-Key rejected with 400
    assert (
        client.post(
            f"/api/v1/knowledge/sources/{source.id}/documents/upload"
            f"?organization_id={org.id}&async_mode=true",
            headers={**headers, "Idempotency-Key": "   "},
            files={"file": ("a.txt", b"hello world", "text/plain")},
        ).status_code
        == 400
    )
    assert (
        client.post(
            f"/api/v1/knowledge/sources/{source.id}/documents/upload"
            f"?organization_id={org.id}&async_mode=true",
            headers={**headers, "Idempotency-Key": "x" * 129},
            files={"file": ("a.txt", b"hello world", "text/plain")},
        ).status_code
        == 400
    )

    # First async upload -> 202, document persisted as pending
    res1 = client.post(
        f"/api/v1/knowledge/sources/{source.id}/documents/upload"
        f"?organization_id={org.id}&async_mode=true",
        headers={**headers, "Idempotency-Key": "upload-key-1"},
        files={"file": ("handbook.txt", b"ORVEX handbook text", "text/plain")},
    )
    assert res1.status_code == 202
    body1 = res1.json()
    assert body1["duplicate"] is False
    assert body1["job"]["job_type"] == "document_ingest"
    assert body1["job"]["status"] == "pending"

    doc_id = uuid.UUID(body1["job"]["resource_id"])
    doc = await db_session.get(KnowledgeDocument, doc_id)
    assert doc is not None
    assert doc.processing_status == "pending"
    assert doc.indexing_status == "not_indexed"
    doc_storage_path = doc.storage_path
    assert Path(doc_storage_path).is_file()

    # Duplicate Idempotency-Key returns same job, duplicate=True, no extra doc
    res2 = client.post(
        f"/api/v1/knowledge/sources/{source.id}/documents/upload"
        f"?organization_id={org.id}&async_mode=true",
        headers={**headers, "Idempotency-Key": "upload-key-1"},
        files={"file": ("handbook.txt", b"ORVEX handbook text", "text/plain")},
    )
    assert res2.status_code == 202
    body2 = res2.json()
    assert body2["duplicate"] is True
    assert body2["job"]["id"] == body1["job"]["id"]

    # Enqueue failure cleans up newly written file and leaves no orphan doc
    files_before = set(tmp_path.rglob("*"))
    with patch(
        "app.services.document_ingestion_service.job_repository.enqueue",
        new_callable=AsyncMock,
        side_effect=RuntimeError("simulated enqueue failure"),
    ):
        with pytest.raises(RuntimeError, match="simulated enqueue failure"):
            await document_ingestion_service.create_pending_upload_and_enqueue(
                db=db_session,
                source_id=source.id,
                organization_id=org.id,
                filename="orphan.txt",
                file_bytes=b"brand new unique content for rollback test",
            )
    files_after = set(tmp_path.rglob("*"))
    # No newly written file left behind
    assert {p for p in files_after if p.is_file()} == {p for p in files_before if p.is_file()}
    # Existing deduplicated file still intact
    assert Path(doc_storage_path).is_file()

    # Async reindex -> 202
    re_res = client.post(
        f"/api/v1/knowledge/documents/{doc_id}/reindex"
        f"?organization_id={org_id}&async_mode=true",
        headers={**headers, "Idempotency-Key": "reindex-key-1"},
    )
    assert re_res.status_code == 202
    assert re_res.json()["job"]["job_type"] == "document_reindex"
    assert re_res.json()["duplicate"] is False


@pytest.mark.anyio
async def test_document_cancel_check_preserves_existing_vectors(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(settings, "DOCUMENT_STORAGE_DIR", str(tmp_path))

    org, _user, _headers = await _setup_org_user(
        db_session, slug="doc-cancel-vec", email="doc-cancel-vec@example.com"
    )
    source = KnowledgeSource(organization_id=org.id, name="Vec Docs")
    db_session.add(source)
    await db_session.flush()

    doc_id = uuid.uuid4()
    doc_dir = tmp_path / str(org.id) / str(doc_id)
    doc_dir.mkdir(parents=True, exist_ok=True)
    file_path = doc_dir / f"{doc_id}.txt"
    file_path.write_text("Some content to embed safely.", encoding="utf-8")

    doc = KnowledgeDocument(
        id=doc_id,
        organization_id=org.id,
        source_id=source.id,
        name="vec.txt",
        file_type="TXT",
        storage_path=str(file_path),
        size_bytes=file_path.stat().st_size,
        processing_status="processed",
        indexing_status="indexed",
        chunk_count=1,
    )
    db_session.add(doc)
    await db_session.commit()
    org_id = org.id
    source_id = source.id

    fake_gateway = AsyncMock()
    fake_gateway.embed_batch = AsyncMock(
        return_value=EmbeddingBatchResponse(
            embeddings=[[0.0] * 384],
            count=1,
            model="mock-embedding",
            dimensions=384,
            provider="mock",
            usage_tokens=1,
        )
    )

    with (
        patch(
            "app.services.document_ingestion_service.pg_vector_repository.delete_by_document",
            new_callable=AsyncMock,
        ) as mock_del,
        patch(
            "app.services.document_ingestion_service.pg_vector_repository.insert_embeddings_batch",
            new_callable=AsyncMock,
        ) as mock_ins,
    ):
        res = await document_ingestion_service.reindex_document(
            db=db_session,
            document_id=doc.id,
            organization_id=org.id,
            embedding_gateway=fake_gateway,
            cancel_check=lambda: True,
        )
        mock_del.assert_not_called()
        mock_ins.assert_not_called()
        assert res.indexing_status == "indexed"


@pytest.mark.anyio
async def test_async_agent_execution_approval_idempotency_and_bidirectional_cancel(
    client: TestClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "AUTH_SECRET_KEY", TEST_AUTH_SECRET)

    org, user, headers = await _setup_org_user(
        db_session, slug="async-agent-org", email="async-agent@example.com"
    )
    agent_auto = Agent(
        organization_id=org.id,
        created_by_user_id=user.id,
        name="Auto Agent",
        description="Runs immediately",
        domain="ops",
        system_instructions="Be concise.",
        status="Active",
        require_approval=False,
    )
    agent_gated = Agent(
        organization_id=org.id,
        created_by_user_id=user.id,
        name="Gated Agent",
        description="Needs approval",
        domain="ops",
        system_instructions="Wait for approval.",
        status="Active",
        require_approval=True,
    )
    db_session.add_all([agent_auto, agent_gated])
    await db_session.commit()

    # 1. Auto agent async_mode=true -> 202 + duplicate returns same job
    r1 = client.post(
        f"/api/v1/agents/{agent_auto.id}/executions?async_mode=true",
        headers={**headers, "Idempotency-Key": "agent-key-1"},
        json={"organization_id": str(org.id), "input_prompt": "Hello"},
    )
    assert r1.status_code == 202
    job1_id = uuid.UUID(r1.json()["job"]["id"])
    exec1_id = uuid.UUID(r1.json()["job"]["resource_id"])

    r2 = client.post(
        f"/api/v1/agents/{agent_auto.id}/executions?async_mode=true",
        headers={**headers, "Idempotency-Key": "agent-key-1"},
        json={"organization_id": str(org.id), "input_prompt": "Hello"},
    )
    assert r2.status_code == 202
    assert r2.json()["duplicate"] is True
    assert r2.json()["job"]["id"] == str(job1_id)

    # 2. Cancelling job cancels linked AgentExecution + emits audit event
    c_res = client.post(
        f"/api/v1/jobs/{job1_id}/cancel?organization_id={org.id}",
        headers=headers,
    )
    assert c_res.status_code == 200
    assert c_res.json()["status"] == "cancelled"

    exec1 = await db_session.get(AgentExecution, exec1_id)
    assert exec1 is not None and exec1.status == "cancelled"

    audit = (
        await db_session.execute(
            select(AuditLog).where(
                AuditLog.resource_id == exec1_id,
                AuditLog.action == "agent.execution.cancelled",
            )
        )
    ).scalar_one_or_none()
    assert audit is not None

    # 3. Approval-gated agent: NO job created before approval
    rg = client.post(
        f"/api/v1/agents/{agent_gated.id}/executions?async_mode=true",
        headers=headers,
        json={"organization_id": str(org.id), "input_prompt": "Sensitive"},
    )
    assert rg.status_code == 201
    assert rg.json()["status"] == "waiting_for_approval"
    gated_exec_id = uuid.UUID(rg.json()["id"])

    jobs_for_gated = (
        await db_session.execute(
            select(BackgroundJob).where(BackgroundJob.resource_id == gated_exec_id)
        )
    ).scalars().all()
    assert jobs_for_gated == []

    # Approve with async_mode=true -> 202 & job enqueued
    ap = client.post(
        f"/api/v1/executions/{gated_exec_id}/approve?organization_id={org.id}&async_mode=true",
        headers=headers,
        json={"user_id": str(user.id)},
    )
    assert ap.status_code == 202
    gated_job_id = uuid.UUID(ap.json()["job"]["id"])

    # 4. Reverse cancellation: cancel via Agent API cancels active BackgroundJob
    rc = client.post(
        f"/api/v1/executions/{gated_exec_id}/cancel?organization_id={org.id}",
        headers=headers,
        json={"user_id": str(user.id), "reason": "No longer needed"},
    )
    assert rc.status_code == 200
    assert rc.json()["status"] == "cancelled"

    gated_job = await db_session.get(BackgroundJob, gated_job_id)
    assert gated_job is not None and gated_job.status == "cancelled"


@pytest.mark.anyio
async def test_async_workflow_enqueue_approval_and_bidirectional_cancel(
    client: TestClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "AUTH_SECRET_KEY", TEST_AUTH_SECRET)

    org, user, headers = await _setup_org_user(
        db_session, slug="async-wf-org", email="async-wf@example.com"
    )
    wf = Workflow(
        organization_id=org.id,
        created_by_user_id=user.id,
        name="Async WF",
        description="Tests async enqueue and cancel",
        status="Active",
        trigger_type="Manual",
    )
    db_session.add(wf)
    await db_session.flush()
    s1 = WorkflowStep(
        id=uuid.uuid4(),
        workflow_id=wf.id,
        step_order=1,
        type="Trigger",
        title="Start",
        description="",
        config={"trigger": "Manual"},
        next_step_ids=[],
    )
    db_session.add(s1)
    await db_session.commit()

    # 1. Async execute -> 202, execution created as pending
    r1 = client.post(
        f"/api/v1/workflows/{wf.id}/execute?organization_id={org.id}&async_mode=true",
        headers={**headers, "Idempotency-Key": "wf-key-1"},
    )
    assert r1.status_code == 202
    job1_id = uuid.UUID(r1.json()["job"]["id"])
    wf_exec1_id = uuid.UUID(r1.json()["job"]["resource_id"])

    wf_exec1 = await db_session.get(WorkflowExecution, wf_exec1_id)
    assert wf_exec1 is not None and wf_exec1.status == "pending"

    # Duplicate Idempotency-Key returns same job
    r2 = client.post(
        f"/api/v1/workflows/{wf.id}/execute?organization_id={org.id}&async_mode=true",
        headers={**headers, "Idempotency-Key": "wf-key-1"},
    )
    assert r2.status_code == 202
    assert r2.json()["duplicate"] is True
    assert r2.json()["job"]["id"] == str(job1_id)

    # 2. Cancelling job cancels linked WorkflowExecution & preserves log
    cj = client.post(
        f"/api/v1/jobs/{job1_id}/cancel?organization_id={org.id}",
        headers=headers,
    )
    assert cj.status_code == 200
    assert cj.json()["status"] == "cancelled"

    await db_session.refresh(wf_exec1)
    assert wf_exec1.status == "cancelled"
    assert any(e.get("action") == "cancelled" for e in wf_exec1.execution_log)

    # 3. Completed WorkflowExecution is NOT overwritten when cancelling a job
    done_exec = WorkflowExecution(
        workflow_id=wf.id,
        triggered_by_user_id=user.id,
        status="completed",
        execution_log=[{"step_id": str(s1.id), "status": "completed"}],
        completed_at=datetime.now(timezone.utc),
    )
    db_session.add(done_exec)
    await db_session.flush()
    done_job, _ = await job_repository.enqueue(
        db_session,
        organization_id=org.id,
        job_type="workflow_execution",
        resource_id=done_exec.id,
    )
    await db_session.commit()

    assert (
        client.post(
            f"/api/v1/jobs/{done_job.id}/cancel?organization_id={org.id}",
            headers=headers,
        ).status_code
        == 200
    )
    await db_session.refresh(done_exec)
    assert done_exec.status == "completed"

    # 4. Reverse cancellation via Workflow API cancels active BackgroundJob
    r3 = client.post(
        f"/api/v1/workflows/{wf.id}/execute?organization_id={org.id}&async_mode=true",
        headers=headers,
    )
    assert r3.status_code == 202
    job3_id = uuid.UUID(r3.json()["job"]["id"])
    wf_exec3_id = uuid.UUID(r3.json()["job"]["resource_id"])

    rwc = client.post(
        f"/api/v1/workflows/executions/{wf_exec3_id}/cancel?organization_id={org.id}",
        headers=headers,
        json={"user_id": str(user.id), "reason": "Stop workflow"},
    )
    assert rwc.status_code == 200
    assert rwc.json()["status"] == "cancelled"

    job3 = await db_session.get(BackgroundJob, job3_id)
    assert job3 is not None and job3.status == "cancelled"


@pytest.mark.anyio
async def test_concurrent_race_losing_agent_execution_rolls_back_orphan(
    db_session: AsyncSession,
) -> None:
    from app.schemas.agent_execution import AgentExecutionCreate
    from app.services.agent_execution_service import agent_execution_service

    org, user, _headers = await _setup_org_user(
        db_session, slug="race-agent-org", email="race-agent@example.com"
    )
    agent = Agent(
        organization_id=org.id,
        created_by_user_id=user.id,
        name="Race Agent",
        description="Tests losing concurrent idempotency request",
        domain="ops",
        system_instructions="Be concise.",
        status="Active",
        require_approval=False,
    )
    db_session.add(agent)
    await db_session.flush()

    winning_exec = AgentExecution(
        organization_id=org.id,
        agent_id=agent.id,
        triggered_by_user_id=user.id,
        input_prompt="Winning prompt",
        status="running",
        require_approval=False,
    )
    db_session.add(winning_exec)
    await db_session.flush()

    idem_key = "race-agent-key-1"
    winning_job, _ = await job_repository.enqueue(
        db_session,
        organization_id=org.id,
        job_type="agent_execution",
        resource_id=winning_exec.id,
        idempotency_key=idem_key,
    )
    await db_session.commit()

    org_id = org.id
    agent_id = agent.id
    user_id = user.id
    winning_exec_id = winning_exec.id
    winning_job_id = winning_job.id

    # Simulate initial pre-check missing the row (None), then post-rollback re-fetch finding it
    lookup_calls = 0

    async def _fake_find(db, *, organization_id, job_type, idempotency_key):
        nonlocal lookup_calls
        lookup_calls += 1
        if lookup_calls == 1:
            return None
        return await db.get(BackgroundJob, winning_job_id)

    with (
        patch(
            "app.services.agent_execution_service.job_repository.find_by_idempotency_key",
            side_effect=_fake_find,
        ),
        patch(
            "app.services.agent_execution_service.job_repository.enqueue",
            new_callable=AsyncMock,
            return_value=(winning_job, False),
        ),
    ):
        res_exec, res_job, created = await agent_execution_service.create_execution_and_enqueue(
            db=db_session,
            agent_id=agent_id,
            schema=AgentExecutionCreate(
                organization_id=org_id,
                triggered_by_user_id=user_id,
                input_prompt="Losing concurrent prompt",
            ),
            idempotency_key=idem_key,
        )

    assert created is False
    assert res_exec.id == winning_exec_id
    assert res_job is not None and res_job.id == winning_job_id

    all_execs = (
        await db_session.execute(
            select(AgentExecution).where(AgentExecution.organization_id == org_id)
        )
    ).scalars().all()
    assert len(all_execs) == 1
    assert all_execs[0].id == winning_exec_id

    # No duplicate audit events survived the rollback
    all_audits = (
        await db_session.execute(
            select(AuditLog).where(
                AuditLog.organization_id == org_id,
                AuditLog.action.in_(["agent.execution.created", "agent.execution.started"]),
            )
        )
    ).scalars().all()
    assert all_audits == []


@pytest.mark.anyio
async def test_concurrent_race_losing_workflow_execution_rolls_back_orphan(
    db_session: AsyncSession,
) -> None:
    from app.services.workflow_service import workflow_service

    org, user, _headers = await _setup_org_user(
        db_session, slug="race-wf-org", email="race-wf@example.com"
    )
    wf = Workflow(
        organization_id=org.id,
        created_by_user_id=user.id,
        name="Race Workflow",
        description="Tests losing concurrent idempotency request",
        status="Active",
        trigger_type="Manual",
    )
    db_session.add(wf)
    await db_session.flush()

    step = WorkflowStep(
        id=uuid.uuid4(),
        workflow_id=wf.id,
        step_order=1,
        type="Trigger",
        title="Start",
        description="",
        config={"trigger": "Manual"},
        next_step_ids=[],
    )
    winning_exec = WorkflowExecution(
        workflow_id=wf.id,
        triggered_by_user_id=user.id,
        status="pending",
        execution_log=[],
    )
    db_session.add_all([step, winning_exec])
    await db_session.flush()

    idem_key = "race-wf-key-1"
    winning_job, _ = await job_repository.enqueue(
        db_session,
        organization_id=org.id,
        job_type="workflow_execution",
        resource_id=winning_exec.id,
        idempotency_key=idem_key,
    )
    await db_session.commit()

    org_id = org.id
    wf_id = wf.id
    user_id = user.id
    winning_exec_id = winning_exec.id
    winning_job_id = winning_job.id

    lookup_calls = 0

    async def _fake_find(db, *, organization_id, job_type, idempotency_key):
        nonlocal lookup_calls
        lookup_calls += 1
        if lookup_calls == 1:
            return None
        return await db.get(BackgroundJob, winning_job_id)

    with (
        patch(
            "app.services.workflow_service.job_repository.find_by_idempotency_key",
            side_effect=_fake_find,
        ),
        patch(
            "app.services.workflow_service.job_repository.enqueue",
            new_callable=AsyncMock,
            return_value=(winning_job, False),
        ),
    ):
        res_exec, res_job, created = await workflow_service.execute_workflow_and_enqueue(
            db=db_session,
            workflow_id=wf_id,
            triggered_by_user_id=user_id,
            organization_id=org_id,
            idempotency_key=idem_key,
        )

    assert created is False
    assert res_exec.id == winning_exec_id
    assert res_job.id == winning_job_id

    all_execs = (
        await db_session.execute(
            select(WorkflowExecution).where(WorkflowExecution.workflow_id == wf_id)
        )
    ).scalars().all()
    assert len(all_execs) == 1
    assert all_execs[0].id == winning_exec_id

    all_audits = (
        await db_session.execute(
            select(AuditLog).where(
                AuditLog.organization_id == org_id,
                AuditLog.action == "workflow.execution.started",
            )
        )
    ).scalars().all()
    assert all_audits == []


@pytest.mark.anyio
async def test_concurrent_race_losing_upload_rolls_back_and_cleans_only_losing_file(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(settings, "DOCUMENT_STORAGE_DIR", str(tmp_path))

    org, _user, _headers = await _setup_org_user(
        db_session, slug="race-upload-org", email="race-upload@example.com"
    )
    source = KnowledgeSource(organization_id=org.id, name="Race Upload Docs")
    db_session.add(source)
    await db_session.flush()

    idem_key = "race-upload-key-1"
    winning_doc, winning_job, first_created = (
        await document_ingestion_service.create_pending_upload_and_enqueue(
            db=db_session,
            source_id=source.id,
            organization_id=org.id,
            filename="winner.txt",
            file_bytes=b"winning document contents",
            idempotency_key=idem_key,
        )
    )
    assert first_created is True

    org_id = org.id
    source_id = source.id
    winning_doc_id = winning_doc.id
    winning_job_id = winning_job.id
    winning_file_path = Path(winning_doc.storage_path)
    assert winning_file_path.is_file()

    # Simulate initial pre-check missing the row (None), then post-rollback re-fetch finding it
    lookup_calls = 0

    async def _fake_find(db, *, organization_id, job_type, idempotency_key):
        nonlocal lookup_calls
        lookup_calls += 1
        if lookup_calls == 1:
            return None
        return await db.get(BackgroundJob, winning_job_id)

    with (
        patch(
            "app.services.document_ingestion_service.job_repository.find_by_idempotency_key",
            side_effect=_fake_find,
        ),
        patch(
            "app.services.document_ingestion_service.job_repository.enqueue",
            new_callable=AsyncMock,
            return_value=(winning_job, False),
        ),
    ):
        res_doc, res_job, created = (
            await document_ingestion_service.create_pending_upload_and_enqueue(
                db=db_session,
                source_id=source_id,
                organization_id=org_id,
                filename="loser.txt",
                file_bytes=b"losing different document contents",
                idempotency_key=idem_key,
            )
        )

    assert created is False
    assert res_doc.id == winning_doc_id
    assert res_job.id == winning_job_id

    # Only the winning document row survives
    all_docs = (
        await db_session.execute(
            select(KnowledgeDocument).where(KnowledgeDocument.organization_id == org_id)
        )
    ).scalars().all()
    assert len(all_docs) == 1
    assert all_docs[0].id == winning_doc_id

    # Losing file was deleted; winning file is preserved
    remaining_files = [p for p in tmp_path.rglob("*") if p.is_file()]
    assert remaining_files == [winning_file_path]
