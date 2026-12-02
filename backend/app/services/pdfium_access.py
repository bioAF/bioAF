"""Serialized access to PDFium (pypdfium2) for literature extraction and plot thumbnails.

The application runs these helpers inside PDF worker processes (app/services/pdf_worker.py), never in the API
process. PDFium is still not thread-safe within a process, even across documents, so every use goes through
``open_pdf``, which holds one process-wide lock from opening the document until it and everything derived
from it (pages, text pages, bitmaps) are closed. Callers finish with PDFium inside the ``with`` block.
"""

from __future__ import annotations

import io
import threading
from collections.abc import Iterator
from contextlib import contextmanager

import pypdfium2


_PDFIUM_LOCK = threading.Lock()

# PDFium reports a hyphen that ends a line as U+FFFE (some builds use U+0002) with no line break after it, and ends
# lines with CRLF. Restore the visible hyphen and break, and plain newlines, as the text appears on the page.
_TEXT_REPAIRS = str.maketrans({"\ufffe": "-\n", "\x02": "-\n", "\r": "\n", "\x00": None})


@contextmanager
def open_pdf(pdf_bytes: bytes) -> Iterator[pypdfium2.PdfDocument]:
    """Open ``pdf_bytes`` under the process-wide PDFium lock; closes the document on exit.

    Raises ``pypdfium2.PdfiumError`` for data PDFium cannot open (not a PDF, damaged beyond repair, password
    locked, no pages)."""
    with _PDFIUM_LOCK:
        document = pypdfium2.PdfDocument(pdf_bytes)
        try:
            yield document
        finally:
            document.close()


def readable_pdf(pdf_bytes: bytes) -> bytes:
    """``pdf_bytes``, or an unencrypted copy when PDFium cannot open them but the document opens without a password
    (pdf_compat.decrypted_copy: e.g. different string and stream crypt filters)."""
    try:
        with open_pdf(pdf_bytes) as document:
            len(document)
        return pdf_bytes
    except pypdfium2.PdfiumError:
        from app.services.pdf_compat import decrypted_copy

        return decrypted_copy(pdf_bytes) or pdf_bytes


def page_text(document: pypdfium2.PdfDocument, index: int) -> str:
    """The text of one page in reading order, with plain newlines. Call inside ``open_pdf``."""
    page = document[index]
    try:
        textpage = page.get_textpage()
        try:
            return textpage.get_text_range().replace("\r\n", "\n").translate(_TEXT_REPAIRS)
        finally:
            textpage.close()
    finally:
        page.close()


def render_first_page_png(pdf_bytes: bytes, *, max_dim: int, dpi: int) -> bytes | None:
    """Page 1 as an opaque PNG at ``dpi``, scaled down so its longest edge is at most ``max_dim`` pixels.

    None for a document without pages. Raises for data PDFium cannot open (see readable_pdf) or render."""
    with open_pdf(readable_pdf(pdf_bytes)) as document:
        if len(document) == 0:
            return None
        page = document[0]
        try:
            # Displayed size in points (PDFium applies the page's rotation).
            width, height = page.get_size()
            scale = min(max_dim / width, max_dim / height, dpi / 72.0)
            bitmap = page.render(scale=scale, fill_color=(255, 255, 255, 255))
            try:
                out = io.BytesIO()
                bitmap.to_pil().convert("RGB").save(out, format="PNG")
                return out.getvalue()
            finally:
                bitmap.close()
        finally:
            page.close()
