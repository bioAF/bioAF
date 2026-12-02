"""Serialized access to PDFium (pypdfium2) for literature extraction and plot thumbnails.

PDFium is not thread-safe: two threads in one process may not call it at the same time, even on different
documents. Thumbnails render in worker threads while uploads extract on the event loop thread, so every use goes
through ``open_pdf``, which holds one process-wide lock from opening the document until it and everything derived
from it (pages, text pages, bitmaps) are closed. Callers finish with PDFium inside the ``with`` block.
"""

from __future__ import annotations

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
