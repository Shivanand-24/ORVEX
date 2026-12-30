import hashlib
import logging
import os
import uuid
from pathlib import Path
from typing import Callable, Optional
from uuid import UUID

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.errors import AppException, BadRequestError, ConflictError, NotFoundError
from app.embeddings.errors import EmbeddingError
from app.embeddings.gateway import EmbeddingGateway, get_embedding_gateway
from app.embeddings.schemas import EmbeddingBatchRequest
from app.models.job import BackgroundJob
from app.models.knowledge import KnowledgeDocument
from app.rag.chunking import TextChunker
from app.rag.extractors import (
    DocumentExtractionError,
    extract_text_from_bytes,
    normalize_file_extension,
    validate_file_type,
)
from app.rag.vector_store import pg_vector_repository
from app.repositories.job_repository import job_repository
from app.repositories.knowledge_document_repository import knowledge_document_repository
from app.repositories.knowledge_source_repository import knowledge_source_repository

logger = logging.getLogger(__name__)


class DocumentIngestionService:
    """Orchestrates document upload validation, text extraction, chunking, embedding, and pgvector indexing."""

    @staticmethod
    def _storage_root() -> Path:
        return Path(settings.DOCUMENT_STORAGE_DIR).resolve()

    @classmethod
    def _build_storage_path(cls, organization_id: UUID, document_id: UUID, ext: str) -> Path:
        root = cls._storage_root()
        target_dir = (root / str(organization_id) / str(document_id)).resolve()
        # Guard against any path traversal
        if root not in target_dir.parents:
            raise BadRequestError("Invalid document storage path.")
        return target_dir / f"{document_id}.{ext}"

    @classmethod
    def delete_stored_file(cls, storage_path: str) -> None:
        """Safely delete a stored document file if it resides under DOCUMENT_STORAGE_DIR."""
        if not storage_path or storage_path.startswith("storage://"):
            return
        try:
            root = cls._storage_root()
            target = Path(storage_path).resolve()
            if root not in target.parents:
                return
            if target.is_file():
                target.unlink()
            parent = target.parent
            if parent != root and parent.is_dir() and not any(parent.iterdir()):
                parent.rmdir()
        except OSError as exc:
            logger.warning("Failed to clean up stored document file (%s)", type(exc).__name__)

    async def ingest_upload(
        self,
        db: AsyncSession,
        source_id: UUID,
        organization_id: UUID,
        filename: str,
        file_bytes: bytes,
        title: Optional[str] = None,
        embedding_gateway: Optional[EmbeddingGateway] = None,
    ) -> KnowledgeDocument:
        """Validate, persist, extract, chunk, embed, and index an uploaded document."""
        source = await knowledge_source_repository.get_by_id(db, source_id)
        if not source:
            raise NotFoundError(f"Knowledge source with ID '{source_id}' not found.")
        if source.organization_id != organization_id:
            raise NotFoundError(f"Knowledge source with ID '{source_id}' not found.")

        if not file_bytes:
            raise BadRequestError("Uploaded file cannot be empty.")
        if len(file_bytes) > settings.MAX_UPLOAD_SIZE_BYTES:
            raise AppException(
                status_code=413,
                detail=f"File size ({len(file_bytes)} bytes) exceeds maximum allowed limit ({settings.MAX_UPLOAD_SIZE_BYTES} bytes).",
            )

        raw_ext = normalize_file_extension(filename)
        try:
            ext = validate_file_type(raw_ext, allowed_extensions=settings.ALLOWED_DOCUMENT_EXTENSIONS)
        except DocumentExtractionError as exc:
            raise BadRequestError(str(exc)) from exc

        resolved_source_id = source.id
        resolved_org_id = source.organization_id

        content_hash = hashlib.sha256(file_bytes).hexdigest()
        existing = await knowledge_document_repository.get_by_source_and_hash(
            db, source_id=resolved_source_id, content_hash=content_hash
        )
        if existing is not None:
            return existing

        safe_basename = os.path.basename(filename or "").strip()
        display_name = (title.strip() if title and title.strip() else safe_basename) or f"document.{ext}"
        display_name = display_name[:255]

        document_id = uuid.uuid4()
        stored_path = self._build_storage_path(resolved_org_id, document_id, ext)
        stored_path.parent.mkdir(parents=True, exist_ok=True)
        stored_path.write_bytes(file_bytes)

        try:
            document = await knowledge_document_repository.create(
                db=db,
                document_id=document_id,
                organization_id=resolved_org_id,
                source_id=resolved_source_id,
                name=display_name,
                file_type=ext.upper(),
                storage_path=str(stored_path),
                size_bytes=len(file_bytes),
                processing_status="processing",
                indexing_status="not_indexed",
                content_hash=content_hash,
                error_message=None,
                chunk_count=0,
            )
            await db.commit()
            await db.refresh(document)
        except IntegrityError:
            await db.rollback()
            self.delete_stored_file(str(stored_path))
            existing = await knowledge_document_repository.get_by_source_and_hash(
                db, source_id=resolved_source_id, content_hash=content_hash
            )
            if existing is not None:
                return existing
            raise
        except Exception:
            await db.rollback()
            self.delete_stored_file(str(stored_path))
            raise

        return await self._process_and_index(
            db=db,
            document=document,
            file_bytes=file_bytes,
            ext=ext,
            embedding_gateway=embedding_gateway,
        )

    async def create_pending_upload_and_enqueue(
        self,
        db: AsyncSession,
        source_id: UUID,
        organization_id: UUID,
        filename: str,
        file_bytes: bytes,
        title: Optional[str] = None,
        idempotency_key: Optional[str] = None,
    ) -> tuple[KnowledgeDocument, BackgroundJob, bool]:
        """Persist a pending document and enqueue document_ingest in one transaction.

        Returns `(document, job, created)`. Cleans up ONLY a newly written file if
        DB persistence or job enqueueing fails; never deletes an existing deduplicated file.
        """
        source = await knowledge_source_repository.get_by_id(db, source_id)
        if not source or source.organization_id != organization_id:
            raise NotFoundError(f"Knowledge source with ID '{source_id}' not found.")

        if not file_bytes:
            raise BadRequestError("Uploaded file cannot be empty.")
        if len(file_bytes) > settings.MAX_UPLOAD_SIZE_BYTES:
            raise AppException(
                status_code=413,
                detail=f"File size ({len(file_bytes)} bytes) exceeds maximum allowed limit ({settings.MAX_UPLOAD_SIZE_BYTES} bytes).",
            )

        raw_ext = normalize_file_extension(filename)
        try:
            ext = validate_file_type(raw_ext, allowed_extensions=settings.ALLOWED_DOCUMENT_EXTENSIONS)
        except DocumentExtractionError as exc:
            raise BadRequestError(str(exc)) from exc

        resolved_source_id = source.id
        resolved_org_id = source.organization_id

        # Check caller idempotency key BEFORE creating any file or document row
        if idempotency_key is not None:
            existing_job = await job_repository.find_by_idempotency_key(
                db,
                organization_id=resolved_org_id,
                job_type="document_ingest",
                idempotency_key=idempotency_key,
            )
            if existing_job is not None:
                existing_doc = await knowledge_document_repository.get_by_id(
                    db, existing_job.resource_id
                )
                if existing_doc is not None and existing_doc.organization_id == resolved_org_id:
                    return existing_doc, existing_job, False

        content_hash = hashlib.sha256(file_bytes).hexdigest()
        existing = await knowledge_document_repository.get_by_source_and_hash(
            db, source_id=resolved_source_id, content_hash=content_hash
        )
        if existing is not None:
            effective_key = idempotency_key or f"doc-ingest:{existing.id}"
            job, created = await job_repository.enqueue(
                db,
                organization_id=resolved_org_id,
                job_type="document_ingest",
                resource_id=existing.id,
                idempotency_key=effective_key,
                payload={"source_id": str(resolved_source_id)},
            )
            await db.commit()
            return existing, job, created

        safe_basename = os.path.basename(filename or "").strip()
        display_name = (title.strip() if title and title.strip() else safe_basename) or f"document.{ext}"
        display_name = display_name[:255]

        document_id = uuid.uuid4()
        stored_path = self._build_storage_path(resolved_org_id, document_id, ext)
        stored_path.parent.mkdir(parents=True, exist_ok=True)
        stored_path.write_bytes(file_bytes)
        wrote_new_file = True

        try:
            document = await knowledge_document_repository.create(
                db=db,
                document_id=document_id,
                organization_id=resolved_org_id,
                source_id=resolved_source_id,
                name=display_name,
                file_type=ext.upper(),
                storage_path=str(stored_path),
                size_bytes=len(file_bytes),
                processing_status="pending",
                indexing_status="not_indexed",
                content_hash=content_hash,
                error_message=None,
                chunk_count=0,
            )
            effective_key = idempotency_key or f"doc-ingest:{document.id}"
            job, created = await job_repository.enqueue(
                db,
                organization_id=resolved_org_id,
                job_type="document_ingest",
                resource_id=document.id,
                idempotency_key=effective_key,
                payload={"source_id": str(resolved_source_id)},
            )
            if not created:
                winning_doc_id = job.resource_id
                await db.rollback()
                if wrote_new_file:
                    self.delete_stored_file(str(stored_path))
                winning_job = await job_repository.find_by_idempotency_key(
                    db,
                    organization_id=resolved_org_id,
                    job_type="document_ingest",
                    idempotency_key=effective_key,
                )
                target_doc_id = winning_job.resource_id if winning_job is not None else winning_doc_id
                winning_doc = await knowledge_document_repository.get_by_id(db, target_doc_id)
                if (
                    winning_job is None
                    or winning_doc is None
                    or winning_doc.organization_id != resolved_org_id
                ):
                    raise NotFoundError(
                        "Existing knowledge document for idempotency key could not be loaded."
                    )
                return winning_doc, winning_job, False

            await db.commit()
            await db.refresh(document)
            await db.refresh(job)
            return document, job, created
        except IntegrityError:
            await db.rollback()
            if wrote_new_file:
                self.delete_stored_file(str(stored_path))
            if idempotency_key is not None:
                existing_job = await job_repository.find_by_idempotency_key(
                    db,
                    organization_id=resolved_org_id,
                    job_type="document_ingest",
                    idempotency_key=idempotency_key,
                )
                if existing_job is not None:
                    existing_doc = await knowledge_document_repository.get_by_id(
                        db, existing_job.resource_id
                    )
                    if existing_doc is not None and existing_doc.organization_id == resolved_org_id:
                        return existing_doc, existing_job, False
            existing = await knowledge_document_repository.get_by_source_and_hash(
                db, source_id=resolved_source_id, content_hash=content_hash
            )
            if existing is not None:
                job, _ = await job_repository.enqueue(
                    db,
                    organization_id=resolved_org_id,
                    job_type="document_ingest",
                    resource_id=existing.id,
                    idempotency_key=idempotency_key or f"doc-ingest:{existing.id}",
                    payload={"source_id": str(resolved_source_id)},
                )
                await db.commit()
                return existing, job, False
            raise
        except Exception:
            await db.rollback()
            if wrote_new_file:
                self.delete_stored_file(str(stored_path))
            raise

    async def enqueue_reindex(
        self,
        db: AsyncSession,
        document_id: UUID,
        organization_id: UUID,
        idempotency_key: Optional[str] = None,
    ) -> tuple[BackgroundJob, bool]:
        """Validate a stored document and enqueue a durable document_reindex job."""
        document = await knowledge_document_repository.get_by_id(db, document_id)
        if not document or document.organization_id != organization_id:
            raise NotFoundError(f"Knowledge document with ID '{document_id}' not found.")
        if not document.storage_path or document.storage_path.startswith("storage://"):
            raise BadRequestError("Document has no stored file available for re-indexing.")

        if idempotency_key is not None:
            existing_job = await job_repository.find_by_idempotency_key(
                db,
                organization_id=organization_id,
                job_type="document_reindex",
                idempotency_key=idempotency_key,
            )
            if existing_job is not None:
                return existing_job, False

        job, created = await job_repository.enqueue(
            db,
            organization_id=organization_id,
            job_type="document_reindex",
            resource_id=document.id,
            idempotency_key=idempotency_key,
            payload={"source_id": str(document.source_id)},
        )
        await db.commit()
        await db.refresh(job)
        return job, created

    async def reindex_document(
        self,
        db: AsyncSession,
        document_id: UUID,
        organization_id: UUID,
        embedding_gateway: Optional[EmbeddingGateway] = None,
        cancel_check: Optional[Callable[[], bool]] = None,
    ) -> KnowledgeDocument:
        """Re-extract, re-chunk, and atomically re-index an existing KnowledgeDocument."""
        dialect_name = db.bind.dialect.name if db.bind else ""
        document = await knowledge_document_repository.get_by_id(
            db, document_id, for_update=(dialect_name == "postgresql")
        )
        if not document or document.organization_id != organization_id:
            raise NotFoundError(f"Knowledge document with ID '{document_id}' not found.")

        if document.processing_status == "processing" or document.indexing_status == "indexing":
            raise ConflictError("Document is already being processed or indexed.")

        if not document.storage_path or document.storage_path.startswith("storage://"):
            raise BadRequestError("Document has no stored file available for re-indexing.")

        root = self._storage_root()
        file_path = Path(document.storage_path).resolve()
        if root not in file_path.parents or not file_path.is_file():
            raise BadRequestError("Stored document file could not be located for re-indexing.")

        claimed = await knowledge_document_repository.claim_for_reindex(
            db, document_id=document.id, organization_id=organization_id
        )
        if not claimed:
            raise ConflictError("Document is already being processed or indexed.")

        file_bytes = file_path.read_bytes()
        ext = normalize_file_extension(str(file_path), explicit_type=document.file_type)

        await db.commit()
        await db.refresh(document)

        return await self._process_and_index(
            db=db,
            document=document,
            file_bytes=file_bytes,
            ext=ext,
            embedding_gateway=embedding_gateway,
            cancel_check=cancel_check,
        )

    async def _process_and_index(
        self,
        db: AsyncSession,
        document: KnowledgeDocument,
        file_bytes: bytes,
        ext: str,
        embedding_gateway: Optional[EmbeddingGateway] = None,
        cancel_check: Optional[Callable[[], bool]] = None,
    ) -> KnowledgeDocument:
        # 1. Extract text
        try:
            extracted_text = extract_text_from_bytes(
                file_bytes,
                file_ext=ext,
                allowed_extensions=settings.ALLOWED_DOCUMENT_EXTENSIONS,
            )
        except Exception as exc:
            logger.warning("Text extraction failed for document %s: %s", document.id, exc)
            # Corrupt/unextractable files cannot be retried via re-index, so remove the stored blob.
            # (Files that pass extraction but fail indexing are retained on disk for re-index retries.)
            self.delete_stored_file(document.storage_path)
            document.storage_path = f"storage://failed/{document.id}"
            document.processing_status = "failed"
            document.indexing_status = "not_indexed"
            document.error_message = str(exc)
            await db.commit()
            await db.refresh(document)
            return document

        # 2. Mark processed and start indexing
        document.processing_status = "processed"
        document.indexing_status = "indexing"
        document.error_message = None
        if not document.summary:
            snippet = " ".join(extracted_text.split())
            document.summary = snippet[:280]
        await db.commit()
        await db.refresh(document)

        # 3. Chunk text
        try:
            chunks = TextChunker().chunk_text(extracted_text)
            if not chunks:
                raise ValueError("Text chunker produced zero chunks.")
        except Exception as exc:
            logger.warning("Chunking failed for document %s: %s", document.id, exc)
            document.indexing_status = "index_failed"
            document.error_message = str(exc)
            await db.commit()
            await db.refresh(document)
            return document

        # 4. Generate embeddings (outside DB write transaction)
        gateway = embedding_gateway or get_embedding_gateway()
        try:
            batch_resp = await gateway.embed_batch(
                EmbeddingBatchRequest(
                    inputs=[chunk.content for chunk in chunks],
                    task_type="RETRIEVAL_DOCUMENT",
                )
            )
            if len(batch_resp.embeddings) != len(chunks):
                raise ValueError(
                    f"Embedding count mismatch: expected {len(chunks)}, got {len(batch_resp.embeddings)}."
                )
        except EmbeddingError as exc:
            logger.warning("Embedding generation failed for document %s: %s", document.id, exc.detail)
            document.indexing_status = "index_failed"
            document.error_message = exc.detail
            await db.commit()
            await db.refresh(document)
            return document
        except Exception as exc:
            logger.exception("Unexpected embedding error for document %s: %s", document.id, exc)
            document.indexing_status = "index_failed"
            document.error_message = "Embedding generation failed unexpectedly."
            await db.commit()
            await db.refresh(document)
            return document

        # 5. Atomic vector swap + status update (check cancellation first to preserve existing vectors)
        if cancel_check is not None and cancel_check():
            logger.info("Skipping vector replacement for cancelled document %s", document.id)
            document.indexing_status = "indexed" if (document.chunk_count or 0) > 0 else "not_indexed"
            document.error_message = "Indexing cancelled before vector swap."
            await db.commit()
            await db.refresh(document)
            return document

        try:
            await pg_vector_repository.delete_by_document(
                session=db,
                organization_id=document.organization_id,
                knowledge_document_id=document.id,
            )

            items = [
                (
                    chunk.chunk_id,
                    vector,
                    {
                        "content": chunk.content,
                        "source_id": str(document.source_id),
                        "chunk_index": chunk.chunk_index,
                        "character_start": chunk.character_start,
                        "character_end": chunk.character_end,
                    },
                )
                for chunk, vector in zip(chunks, batch_resp.embeddings)
            ]

            await pg_vector_repository.insert_embeddings_batch(
                session=db,
                organization_id=document.organization_id,
                knowledge_document_id=document.id,
                items=items,
                embedding_model=batch_resp.model,
                embedding_dimensions=batch_resp.dimensions,
            )

            document.indexing_status = "indexed"
            document.chunk_count = len(chunks)
            document.error_message = None
            await db.commit()
            await db.refresh(document)
            return document
        except Exception as exc:
            await db.rollback()
            logger.exception("Vector storage failed for document %s: %s", document.id, exc)
            document.indexing_status = "index_failed"
            document.error_message = "Failed to store document chunk embeddings."
            await db.commit()
            await db.refresh(document)
            return document


document_ingestion_service = DocumentIngestionService()
