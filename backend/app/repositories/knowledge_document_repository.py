from typing import Sequence
from uuid import UUID
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.knowledge import KnowledgeDocument


class KnowledgeDocumentRepository:
    """Encapsulates database access for KnowledgeDocument entities."""

    async def create(
        self,
        db: AsyncSession,
        organization_id: UUID,
        source_id: UUID,
        name: str,
        file_type: str,
        storage_path: str,
        size_bytes: int,
        processing_status: str = "pending",
        indexing_status: str = "not_indexed",
        summary: str | None = None,
        content_hash: str | None = None,
        error_message: str | None = None,
        chunk_count: int = 0,
        document_id: UUID | None = None,
    ) -> KnowledgeDocument:
        document = KnowledgeDocument(
            id=document_id,
            organization_id=organization_id,
            source_id=source_id,
            name=name,
            file_type=file_type,
            storage_path=storage_path,
            size_bytes=size_bytes,
            processing_status=processing_status,
            indexing_status=indexing_status,
            summary=summary,
            content_hash=content_hash,
            error_message=error_message,
            chunk_count=chunk_count,
        )
        db.add(document)
        await db.flush()
        return document

    async def get_by_source_and_hash(
        self,
        db: AsyncSession,
        source_id: UUID,
        content_hash: str,
    ) -> KnowledgeDocument | None:
        stmt = select(KnowledgeDocument).where(
            KnowledgeDocument.source_id == source_id,
            KnowledgeDocument.content_hash == content_hash,
        )
        result = await db.execute(stmt)
        return result.scalar_one_or_none()

    async def list_by_source(
        self,
        db: AsyncSession,
        source_id: UUID,
        skip: int = 0,
        limit: int = 100,
    ) -> Sequence[KnowledgeDocument]:
        stmt = (
            select(KnowledgeDocument)
            .where(KnowledgeDocument.source_id == source_id)
            .order_by(KnowledgeDocument.name)
            .offset(skip)
            .limit(limit)
        )
        result = await db.execute(stmt)
        return result.scalars().all()

    async def get_by_id(
        self, db: AsyncSession, document_id: UUID, for_update: bool = False
    ) -> KnowledgeDocument | None:
        stmt = select(KnowledgeDocument).where(KnowledgeDocument.id == document_id)
        if for_update:
            stmt = stmt.with_for_update()
        result = await db.execute(stmt)
        return result.scalar_one_or_none()

    async def claim_for_reindex(
        self, db: AsyncSession, document_id: UUID, organization_id: UUID
    ) -> bool:
        """Atomically transition a document to processing if not already processing/indexing."""
        stmt = (
            update(KnowledgeDocument)
            .where(
                KnowledgeDocument.id == document_id,
                KnowledgeDocument.organization_id == organization_id,
                KnowledgeDocument.processing_status != "processing",
                KnowledgeDocument.indexing_status != "indexing",
            )
            .values(
                processing_status="processing",
                indexing_status="not_indexed",
                error_message=None,
            )
        )
        result = await db.execute(stmt)
        await db.flush()
        return (result.rowcount or 0) == 1

    async def update(
        self,
        db: AsyncSession,
        document: KnowledgeDocument,
        **fields,
    ) -> KnowledgeDocument:
        for key, value in fields.items():
            if value is not None and hasattr(document, key):
                setattr(document, key, value)
        await db.flush()
        return document

    async def delete(self, db: AsyncSession, document: KnowledgeDocument) -> None:
        await db.delete(document)
        await db.flush()


knowledge_document_repository = KnowledgeDocumentRepository()
