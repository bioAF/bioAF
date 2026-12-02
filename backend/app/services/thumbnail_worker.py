"""Render one Plot Archive thumbnail in its own process: PDF bytes on stdin, PNG bytes on stdout.

Empty output means the document has no renderable first page. thumbnail_service.ThumbnailService.render_in_worker
runs this module through a bounded pool (app/services/pdf_worker.py) that kills it on overrun or cancellation.
Imports stay light (no application settings): only the PDFium helpers."""

import os
import sys

from app.services.pdfium_access import render_first_page_png

# The thumbnail size contract (thumbnail_service re-exports these): 150 DPI, longest edge at most 1280 pixels.
THUMBNAIL_MAX_DIM = 1280
THUMBNAIL_DPI = 150

if __name__ == "__main__":
    # Native PDF code may print notices to stdout; only the PNG may go there.
    result_out = os.fdopen(os.dup(1), "wb")
    os.dup2(2, 1)
    data = sys.stdin.buffer.read()
    try:
        png = render_first_page_png(data, max_dim=THUMBNAIL_MAX_DIM, dpi=THUMBNAIL_DPI)
    except Exception as exc:  # unreadable or unrenderable document: no thumbnail
        print(f"thumbnail not rendered: {exc}", file=sys.stderr)
        png = None
    result_out.write(png or b"")
    result_out.close()
