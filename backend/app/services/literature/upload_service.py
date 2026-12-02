"""PDF upload + async metadata extraction.

The endpoint path: accept the PDF, extract its metadata in a worker process
(DOI + title from the PDF metadata) so the user lands on a pre-filled form, then
queue the full-text extraction as an asyncio background task that updates
the literature_papers row when it completes.

GCS writes happen synchronously in the upload path because v1 does not have
chunked upload for Papers. The PDF is held in memory; PDFium reads it from
a bytes buffer.
"""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

import app.database as _database
from app.models.literature import (
    EXTRACTION_COMPLETE,
    EXTRACTION_FAILED,
    EXTRACTION_PENDING,
    LiteraturePaper,
)
from app.services import audit_service
from app.services.literature import extraction, storage
from app.services.pdf_worker import PdfWorkerBusy, PdfWorkerError, PdfWorkerPool
from app import runtime

from app.services.storage_write_admission import admits_writes  # noqa: E402

logger = logging.getLogger("bioaf.literature.upload_service")

# Uploaded PDFs are parsed in worker processes (app/services/pdf_worker.py). The upload form waits up to
# queue_wait_seconds for a slot; background extraction waits up to BACKGROUND_PARSE_WAIT_SECONDS.
UPLOAD_PARSES_ARGS: tuple[str, ...] = ("-m", "app.services.literature.pdf_parse_worker")
UPLOAD_PARSES = PdfWorkerPool(
    name="literature-upload",
    args=UPLOAD_PARSES_ARGS,
    max_concurrent=2,
    queue_wait_seconds=30,
    timeout_seconds=60,
    max_output_bytes=16 * 1024 * 1024,
)
BACKGROUND_PARSE_WAIT_SECONDS = 300


async def parse_in_worker(pdf_bytes: bytes, *, queue_wait_seconds: float | None = None) -> dict[str, Any]:
    """extract_pdf_metadata's result for ``pdf_bytes``, computed in a worker process.

    Raises PdfWorkerBusy, PdfWorkerError, or ValueError for unusable worker output."""
    raw = await UPLOAD_PARSES.run(pdf_bytes, queue_wait_seconds=queue_wait_seconds)
    return extraction.metadata_from_worker(raw)


@admits_writes
async def upload_pdf_to_gcs(
    session: AsyncSession,
    *,
    paper_id: int,
    pdf_bytes: bytes,
) -> str | None:
    """Upload the PDF bytes to the Literature bucket at papers/{paper_id}/original.pdf.

    Returns the storage URI on success. Returns None when the Literature bucket
    is not provisioned yet (e.g., dev install without storage stack); the
    caller leaves gcs_pdf_uri NULL but proceeds with extraction-from-bytes."""
    # Admitted (registered, then refused while storage writes are paused) before any byte is stored (D5).
    bucket = await storage.get_literature_bucket(session)
    if not bucket:
        return None
    from app.services.storage_write_admission import require_store_usable

    await require_store_usable(session, "literature")
    path = storage.pdf_blob_path(paper_id)

    from app.adapters.registry import get_storage_adapter

    adapter = get_storage_adapter()
    uri = adapter.build_uri(bucket, path)
    try:
        await adapter.write_bytes(uri, pdf_bytes, content_type="application/pdf")
        return uri
    except Exception as e:
        logger.warning("Failed to upload paper %s PDF to storage: %s", paper_id, e)
        return None


async def delete_paper_files(session: AsyncSession, *, paper_id: int) -> bool:
    """Best-effort deletion of every object under papers/{paper_id}/.

    Returns True when a delete pass ran against a provisioned bucket, False
    when no Literature bucket is configured (dev install / storage stack not
    deployed). Never raises: a storage failure is logged and the caller proceeds,
    so a paper is never left undeletable because storage is unavailable."""
    bucket = await storage.get_literature_bucket(session)
    if not bucket:
        return False
    prefix = storage.paper_blob_prefix(paper_id)
    from app.adapters.registry import get_storage_adapter

    try:
        adapter = get_storage_adapter()
        objs = await adapter.list_objects(adapter.build_uri(bucket, prefix))
        for obj in objs:
            await adapter.delete(obj.storage_uri)
        return True
    except Exception as e:
        logger.warning("Failed to delete storage objects for paper %s: %s", paper_id, e)
        return False


async def upload_extracted_text_to_gcs(
    session: AsyncSession,
    *,
    paper_id: int,
    text: str,
) -> str | None:
    bucket = await storage.get_literature_bucket(session)
    if not bucket:
        return None
    path = storage.extracted_text_blob_path(paper_id)
    from app.adapters.registry import get_storage_adapter

    adapter = get_storage_adapter()
    uri = adapter.build_uri(bucket, path)
    try:
        await adapter.write_text(uri, text, content_type="text/plain; charset=utf-8")
        return uri
    except Exception as e:
        logger.warning("Failed to upload paper %s extracted text to storage: %s", paper_id, e)
        return None


async def schedule_extraction(*, paper_id: int, pdf_bytes: bytes, user_id: int, api_key_id: int | None = None) -> None:
    """Spawn an asyncio task that re-extracts and persists in a fresh session."""
    runtime.spawn(_extract_and_persist(paper_id, pdf_bytes, user_id, api_key_id), role="paper-extraction")


async def _extract_and_persist(paper_id: int, pdf_bytes: bytes, user_id: int, api_key_id: int | None) -> None:
    factory = _database.async_session_factory
    if factory is None:
        return
    async with factory() as s:  # type: ignore[misc]
        try:
            result = await parse_in_worker(pdf_bytes, queue_wait_seconds=BACKGROUND_PARSE_WAIT_SECONDS)
        except Exception as e:  # pragma: no cover
            logger.exception("Extraction failed for paper %s", paper_id)
            await _mark_failed(s, paper_id, user_id, str(e), api_key_id)
            return

        rs = await s.execute(select(LiteraturePaper).where(LiteraturePaper.id == paper_id))
        paper = rs.scalar_one_or_none()
        if paper is None:
            return

        full_text = result.get("full_text")
        if full_text:
            uri = await upload_extracted_text_to_gcs(s, paper_id=paper_id, text=full_text)
            if uri:
                paper.extracted_text_uri = uri
                paper.has_full_text = True

        # Fill in any metadata fields that were not provided at upload time.
        if not paper.abstract and result.get("abstract"):
            paper.abstract = result["abstract"]
        if not paper.publication_date and result.get("publication_date"):
            paper.publication_date = result["publication_date"]
        if not paper.doi and result.get("doi"):
            paper.doi = result["doi"]

        paper.extraction_status = EXTRACTION_COMPLETE
        paper.extraction_error = None

        await audit_service.log_action(
            s,
            user_id=user_id,
            api_key_id=api_key_id,
            entity_type="literature_paper",
            entity_id=paper_id,
            action="update",
            details={"extraction_status": EXTRACTION_COMPLETE},
        )
        await s.commit()


async def _mark_failed(
    session: AsyncSession,
    paper_id: int,
    user_id: int,
    error: str,
    api_key_id: int | None,
) -> None:
    rs = await session.execute(select(LiteraturePaper).where(LiteraturePaper.id == paper_id))
    paper = rs.scalar_one_or_none()
    if paper is None:
        return
    paper.extraction_status = EXTRACTION_FAILED
    paper.extraction_error = error[:500]
    await audit_service.log_action(
        session,
        user_id=user_id,
        api_key_id=api_key_id,
        entity_type="literature_paper",
        entity_id=paper_id,
        action="update",
        details={"extraction_status": EXTRACTION_FAILED, "extraction_error": error[:200]},
    )
    await session.commit()


async def extract_basic(pdf_bytes: bytes) -> dict[str, Any]:
    """Return the extracted fields (title, authors, doi, publication_date) for the
    pre-fill form during upload, parsed in a worker process. A parse that fails,
    overruns or cannot get a worker in time yields the empty result, as an
    unreadable PDF does; background extraction tries again."""
    try:
        return await parse_in_worker(pdf_bytes)
    except (PdfWorkerBusy, PdfWorkerError, ValueError) as exc:
        logger.warning("Upload PDF metadata extraction failed: %s", exc)
        return extraction.empty_metadata()


async def mark_extraction_pending(
    session: AsyncSession,
    *,
    paper: LiteraturePaper,
    user_id: int,
    api_key_id: int | None = None,
) -> None:
    paper.extraction_status = EXTRACTION_PENDING
    paper.extraction_error = None
    await audit_service.log_action(
        session,
        user_id=user_id,
        api_key_id=api_key_id,
        entity_type="literature_paper",
        entity_id=paper.id,
        action="update",
        details={"extraction_status": EXTRACTION_PENDING},
    )
