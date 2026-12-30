from typing import List, Union
from uuid import UUID
from fastapi import APIRouter, Depends, File, Form, Header, Query, Response, UploadFile, status
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import get_current_user
from app.core.authorization import (
    require_org_member,
    require_org_roles,
    verify_org_membership,
)
from app.core.config import settings
from app.core.errors import AppException
from app.db.session import get_db_session
from app.models.membership import OrganizationMembership
from app.models.user import User
from app.schemas.job import JobAcceptedResponse, JobResponse
from app.schemas.knowledge import (
    KnowledgeDocumentCreate,
    KnowledgeDocumentResponse,
    KnowledgeDocumentUpdate,
    KnowledgeSourceCreate,
    KnowledgeSourceResponse,
    KnowledgeSourceUpdate,
)
from app.services.document_ingestion_service import document_ingestion_service
from app.services.job_service import normalize_idempotency_key
from app.services.knowledge_document_service import knowledge_document_service
from app.services.knowledge_source_service import knowledge_source_service

router = APIRouter()

_KNOWLEDGE_WRITE_ROLES = frozenset({"admin", "member"})


# ==========================================
# Knowledge Sources Endpoints
# ==========================================

@router.post(
    "/sources",
    response_model=KnowledgeSourceResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create Knowledge Source",
    description="Create a new knowledge source collection for an organization (admin/member).",
)
async def create_knowledge_source(
    payload: KnowledgeSourceCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db_session),
) -> KnowledgeSourceResponse:
    await verify_org_membership(
        db,
        organization_id=payload.organization_id,
        current_user=current_user,
        allowed_roles=_KNOWLEDGE_WRITE_ROLES,
    )
    source = await knowledge_source_service.create_source(db, payload)
    return KnowledgeSourceResponse(
        id=source.id,
        organization_id=source.organization_id,
        name=source.name,
        description=source.description,
        created_at=source.created_at,
        updated_at=source.updated_at,
        document_count=0,
    )


@router.get(
    "/sources",
    response_model=List[KnowledgeSourceResponse],
    status_code=status.HTTP_200_OK,
    summary="List Knowledge Sources",
    description="List knowledge sources belonging to an organization.",
)
async def list_knowledge_sources(
    organization_id: UUID = Query(..., description="Tenant organization ID (required)"),
    skip: int = Query(0, ge=0, description="Pagination skip offset"),
    limit: int = Query(100, ge=1, le=1000, description="Pagination limit"),
    membership: OrganizationMembership = Depends(require_org_member),
    db: AsyncSession = Depends(get_db_session),
) -> List[KnowledgeSourceResponse]:
    return await knowledge_source_service.list_sources(
        db, organization_id=membership.organization_id, skip=skip, limit=limit
    )


@router.get(
    "/sources/{source_id}",
    response_model=KnowledgeSourceResponse,
    status_code=status.HTTP_200_OK,
    summary="Get Knowledge Source",
    description="Retrieve a single knowledge source by ID.",
)
async def get_knowledge_source(
    source_id: UUID,
    organization_id: UUID = Query(..., description="Tenant organization ID (required)"),
    membership: OrganizationMembership = Depends(require_org_member),
    db: AsyncSession = Depends(get_db_session),
) -> KnowledgeSourceResponse:
    return await knowledge_source_service.get_source(
        db, source_id, organization_id=membership.organization_id
    )


@router.patch(
    "/sources/{source_id}",
    response_model=KnowledgeSourceResponse,
    status_code=status.HTTP_200_OK,
    summary="Update Knowledge Source",
    description="Update a knowledge source's name or description (admin/member).",
)
async def update_knowledge_source(
    source_id: UUID,
    payload: KnowledgeSourceUpdate,
    organization_id: UUID = Query(..., description="Tenant organization ID (required)"),
    membership: OrganizationMembership = Depends(require_org_roles("admin", "member")),
    db: AsyncSession = Depends(get_db_session),
) -> KnowledgeSourceResponse:
    return await knowledge_source_service.update_source(
        db, source_id, payload, organization_id=membership.organization_id
    )


@router.delete(
    "/sources/{source_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete Knowledge Source",
    description="Delete a knowledge source and cascade delete all its documents (admin/member).",
)
async def delete_knowledge_source(
    source_id: UUID,
    organization_id: UUID = Query(..., description="Tenant organization ID (required)"),
    membership: OrganizationMembership = Depends(require_org_roles("admin", "member")),
    db: AsyncSession = Depends(get_db_session),
) -> None:
    await knowledge_source_service.delete_source(
        db, source_id, organization_id=membership.organization_id
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ==========================================
# Knowledge Documents Endpoints
# ==========================================

@router.post(
    "/sources/{source_id}/documents",
    response_model=KnowledgeDocumentResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create Knowledge Document",
    description="Create document metadata under a specific knowledge source (admin/member).",
)
async def create_knowledge_document(
    source_id: UUID,
    payload: KnowledgeDocumentCreate,
    organization_id: UUID = Query(..., description="Tenant organization ID (required)"),
    membership: OrganizationMembership = Depends(require_org_roles("admin", "member")),
    db: AsyncSession = Depends(get_db_session),
) -> KnowledgeDocumentResponse:
    document = await knowledge_document_service.create_document(
        db, source_id, payload, organization_id=membership.organization_id
    )
    return KnowledgeDocumentResponse.model_validate(document)


@router.get(
    "/sources/{source_id}/documents",
    response_model=List[KnowledgeDocumentResponse],
    status_code=status.HTTP_200_OK,
    summary="List Knowledge Documents for Source",
    description="Retrieve all documents belonging to a specific knowledge source.",
)
async def list_knowledge_documents(
    source_id: UUID,
    organization_id: UUID = Query(..., description="Tenant organization ID (required)"),
    skip: int = Query(0, ge=0, description="Pagination skip offset"),
    limit: int = Query(100, ge=1, le=1000, description="Pagination limit"),
    membership: OrganizationMembership = Depends(require_org_member),
    db: AsyncSession = Depends(get_db_session),
) -> List[KnowledgeDocumentResponse]:
    docs = await knowledge_document_service.list_documents_by_source(
        db, source_id, organization_id=membership.organization_id, skip=skip, limit=limit
    )
    return [KnowledgeDocumentResponse.model_validate(d) for d in docs]


@router.get(
    "/documents/{document_id}",
    response_model=KnowledgeDocumentResponse,
    status_code=status.HTTP_200_OK,
    summary="Get Knowledge Document",
    description="Retrieve a single knowledge document by ID.",
)
async def get_knowledge_document(
    document_id: UUID,
    organization_id: UUID = Query(..., description="Tenant organization ID (required)"),
    membership: OrganizationMembership = Depends(require_org_member),
    db: AsyncSession = Depends(get_db_session),
) -> KnowledgeDocumentResponse:
    doc = await knowledge_document_service.get_document(
        db, document_id, organization_id=membership.organization_id
    )
    return KnowledgeDocumentResponse.model_validate(doc)


@router.patch(
    "/documents/{document_id}",
    response_model=KnowledgeDocumentResponse,
    status_code=status.HTTP_200_OK,
    summary="Update Knowledge Document",
    description="Update a knowledge document's metadata or lifecycle status (admin/member).",
)
async def update_knowledge_document(
    document_id: UUID,
    payload: KnowledgeDocumentUpdate,
    organization_id: UUID = Query(..., description="Tenant organization ID (required)"),
    membership: OrganizationMembership = Depends(require_org_roles("admin", "member")),
    db: AsyncSession = Depends(get_db_session),
) -> KnowledgeDocumentResponse:
    doc = await knowledge_document_service.update_document(
        db, document_id, payload, organization_id=membership.organization_id
    )
    return KnowledgeDocumentResponse.model_validate(doc)


@router.post(
    "/sources/{source_id}/documents/upload",
    response_model=Union[KnowledgeDocumentResponse, JobAcceptedResponse],
    status_code=status.HTTP_201_CREATED,
    summary="Upload and Index Knowledge Document",
    description="Upload a document file, extract text, chunk, generate embeddings, and index into pgvector (admin/member). Set async_mode=true to enqueue a background job and return HTTP 202.",
)
async def upload_knowledge_document(
    source_id: UUID,
    organization_id: UUID = Query(..., description="Tenant organization ID (required)"),
    async_mode: bool = Query(False, description="Enqueue document ingestion asynchronously (HTTP 202)"),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key"),
    file: UploadFile = File(..., description="Document file (.txt, .md, .pdf, .docx)"),
    title: str | None = Form(None, description="Optional document display title"),
    membership: OrganizationMembership = Depends(require_org_roles("admin", "member")),
    db: AsyncSession = Depends(get_db_session),
) -> Union[KnowledgeDocumentResponse, JSONResponse]:
    cleaned_key = normalize_idempotency_key(idempotency_key)
    chunk_size = 64 * 1024
    max_bytes = settings.MAX_UPLOAD_SIZE_BYTES
    buffer = bytearray()
    total_bytes = 0
    try:
        while True:
            chunk = await file.read(chunk_size)
            if not chunk:
                break
            total_bytes += len(chunk)
            if total_bytes > max_bytes:
                raise AppException(
                    status_code=413,
                    detail=f"File size exceeds maximum allowed limit ({max_bytes} bytes).",
                )
            buffer.extend(chunk)
        file_bytes = bytes(buffer)
    finally:
        buffer.clear()
        await file.close()

    if async_mode:
        _document, job, created = await document_ingestion_service.create_pending_upload_and_enqueue(
            db=db,
            source_id=source_id,
            organization_id=membership.organization_id,
            filename=file.filename or "",
            file_bytes=file_bytes,
            title=title,
            idempotency_key=cleaned_key,
        )
        envelope = JobAcceptedResponse(
            job=JobResponse.model_validate(job),
            duplicate=not created,
        )
        return JSONResponse(
            status_code=status.HTTP_202_ACCEPTED,
            content=envelope.model_dump(mode="json"),
        )

    document = await document_ingestion_service.ingest_upload(
        db=db,
        source_id=source_id,
        organization_id=membership.organization_id,
        filename=file.filename or "",
        file_bytes=file_bytes,
        title=title,
    )
    return KnowledgeDocumentResponse.model_validate(document)


@router.post(
    "/documents/{document_id}/reindex",
    response_model=Union[KnowledgeDocumentResponse, JobAcceptedResponse],
    status_code=status.HTTP_200_OK,
    summary="Re-index Knowledge Document",
    description="Re-extract, re-chunk, and atomically re-index a stored knowledge document (admin/member). Set async_mode=true to enqueue a background job and return HTTP 202.",
)
async def reindex_knowledge_document(
    document_id: UUID,
    organization_id: UUID = Query(..., description="Tenant organization ID (required)"),
    async_mode: bool = Query(False, description="Enqueue document reindex asynchronously (HTTP 202)"),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key"),
    membership: OrganizationMembership = Depends(require_org_roles("admin", "member")),
    db: AsyncSession = Depends(get_db_session),
) -> Union[KnowledgeDocumentResponse, JSONResponse]:
    cleaned_key = normalize_idempotency_key(idempotency_key)
    if async_mode:
        job, created = await document_ingestion_service.enqueue_reindex(
            db=db,
            document_id=document_id,
            organization_id=membership.organization_id,
            idempotency_key=cleaned_key,
        )
        envelope = JobAcceptedResponse(
            job=JobResponse.model_validate(job),
            duplicate=not created,
        )
        return JSONResponse(
            status_code=status.HTTP_202_ACCEPTED,
            content=envelope.model_dump(mode="json"),
        )

    document = await document_ingestion_service.reindex_document(
        db=db,
        document_id=document_id,
        organization_id=membership.organization_id,
    )
    return KnowledgeDocumentResponse.model_validate(document)


@router.delete(
    "/documents/{document_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete Knowledge Document",
    description="Delete a knowledge document (admin/member).",
)
async def delete_knowledge_document(
    document_id: UUID,
    organization_id: UUID = Query(..., description="Tenant organization ID (required)"),
    membership: OrganizationMembership = Depends(require_org_roles("admin", "member")),
    db: AsyncSession = Depends(get_db_session),
) -> None:
    await knowledge_document_service.delete_document(
        db, document_id, organization_id=membership.organization_id
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)
