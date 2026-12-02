"""PDF thumbnail generation and GCS storage.

Renders page 1 of a PDF to a PNG thumbnail and uploads it to a
dedicated _thumbnails/ prefix in the results bucket so the scanner
does not re-index it.

Rendering runs native PDFium code on the PDF, so the service renders in a
bounded, killable worker process (app/services/thumbnail_worker.py via
app/services/pdf_worker.py), never in the API process.
"""

import logging

from sqlalchemy.ext.asyncio import AsyncSession

from app.platform.platform_config_service import PlatformConfigService
from app.services.pdf_worker import PdfWorkerBusy, PdfWorkerError, PdfWorkerPool
from app.services.pdfium_access import render_first_page_png
from app.services.thumbnail_worker import THUMBNAIL_DPI, THUMBNAIL_MAX_DIM

logger = logging.getLogger("bioaf.thumbnail_service")

THUMBNAIL_PREFIX = "_thumbnails/"

# Renders wait up to queue_wait_seconds for one of max_concurrent workers, then the thumbnail is skipped (None).
THUMBNAIL_RENDERS = PdfWorkerPool(
    name="plot-thumbnail",
    args=("-m", "app.services.thumbnail_worker"),
    max_concurrent=2,
    queue_wait_seconds=60,
    timeout_seconds=60,
    max_output_bytes=16 * 1024 * 1024,
)


class ThumbnailService:
    @staticmethod
    def render_pdf_thumbnail(pdf_bytes: bytes) -> bytes | None:
        """Render page 1 of a PDF to a PNG image, fit within THUMBNAIL_MAX_DIM.

        Returns PNG bytes, or None if rendering fails. Runs in the calling process; the
        application uses render_in_worker, whose worker process runs this.
        """
        try:
            return render_first_page_png(pdf_bytes, max_dim=THUMBNAIL_MAX_DIM, dpi=THUMBNAIL_DPI)
        except Exception as e:
            logger.warning("Failed to render PDF thumbnail: %s", e)
            return None

    @staticmethod
    async def render_in_worker(pdf_bytes: bytes) -> bytes | None:
        """render_pdf_thumbnail's result, computed in a bounded worker process.

        None when the document has no renderable first page or the worker fails, overruns or cannot start in
        time. Cancelling the caller kills the worker."""
        try:
            png = await THUMBNAIL_RENDERS.run(pdf_bytes)
        except (PdfWorkerBusy, PdfWorkerError) as e:
            logger.warning("Failed to render PDF thumbnail: %s", e)
            return None
        return png or None

    @staticmethod
    async def generate_and_upload(
        session: AsyncSession,
        source_gcs_uri: str,
        plot_entry_id: int,
    ) -> str | None:
        """Download a PDF from storage, render thumbnail, upload to _thumbnails/.

        Object I/O goes through the storage adapter (which offloads blocking SDK
        calls); the PDF is rendered in a worker process (render_in_worker).
        Returns the thumbnail URI, or None.
        """
        from app.adapters.registry import get_storage_adapter

        try:
            adapter = get_storage_adapter()
            pdf_bytes = await adapter.read_bytes(source_gcs_uri)

            png_bytes = await ThumbnailService.render_in_worker(pdf_bytes)
            if not png_bytes:
                return None

            bucket_name, _ = adapter.parse_uri(source_gcs_uri)
            thumb_uri = adapter.build_uri(bucket_name, f"{THUMBNAIL_PREFIX}plot_{plot_entry_id}.png")
            from app.services.storage_write_admission import background_write

            # Refused (and logged below) while storage writes are paused; generated again later.
            async with background_write("thumbnail"):
                await adapter.write_bytes(thumb_uri, png_bytes, content_type="image/png")

            logger.info("Generated thumbnail for plot %d: %s", plot_entry_id, thumb_uri)
            return thumb_uri
        except Exception as e:
            logger.warning("Failed to generate thumbnail for plot %d: %s", plot_entry_id, e)
            return None

    @staticmethod
    async def delete_thumbnail(session: AsyncSession, thumbnail_gcs_uri: str) -> bool:
        """Delete a thumbnail object from storage."""
        from app.adapters.registry import get_storage_adapter

        try:
            await get_storage_adapter().delete(thumbnail_gcs_uri)
            logger.info("Deleted thumbnail: %s", thumbnail_gcs_uri)
            return True
        except Exception as e:
            logger.warning("Failed to delete thumbnail %s: %s", thumbnail_gcs_uri, e)
            return False

    @staticmethod
    async def get_results_bucket(session: AsyncSession) -> str | None:
        """Read results_bucket_name from platform_config."""
        val = await PlatformConfigService.get(session, "results_bucket_name")
        if not val or val == "null":
            return None
        return val
