"""Serialized access to PDFium (pypdfium2) for literature extraction and plot thumbnails.

The application runs these helpers inside PDF worker processes (app/services/pdf_worker.py), never in the API
process. PDFium is still not thread-safe within a process, even across documents, so every use goes through
``open_pdf``, which holds one process-wide lock from opening the document until it and everything derived
from it (pages, text pages, bitmaps) are closed. Callers finish with PDFium inside the ``with`` block.
"""

from __future__ import annotations

import ctypes
import io
import threading
from collections.abc import Iterator
from contextlib import contextmanager

import pypdfium2

from app.services.pdf_font_encodings import program_digest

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


def _font_digest(font: object) -> str | None:
    """program_digest of the font's embedded program, or None when PDFium has no program for it."""
    size = ctypes.c_size_t()
    if not pypdfium2.raw.FPDFFont_GetFontData(font, None, 0, ctypes.byref(size)) or not size.value:
        return None
    buffer = (ctypes.c_uint8 * size.value)()
    if not pypdfium2.raw.FPDFFont_GetFontData(font, buffer, size.value, ctypes.byref(size)):
        return None
    return program_digest(bytes(buffer))


def _apply_font_encodings(textpage: pypdfium2.PdfTextPage, text: str, encodings: dict[str, dict[int, str]]) -> str:
    """The page text with characters of fonts that have a built-in encoding (pdf_font_encodings) corrected.

    Only characters drawn in a font whose embedded program is one of ``encodings`` change; the same code in any
    other font (including a same-named subset) is kept. Built
    from PDFium's per-character codes, because get_text_range drops NUL characters and counts characters outside
    the BMP once where PDFium counts two, so its indexes do not line up with PDFium's."""
    candidates = {code for mapping in encodings.values() for code in mapping}
    units = [pypdfium2.raw.FPDFText_GetUnicode(textpage.raw, index) for index in range(textpage.count_chars())]
    if not candidates.intersection(units):
        return text
    digests: dict[int | None, str | None] = {}
    pieces: list[str] = []
    for index, unit in enumerate(units):
        replacement = None
        if unit in candidates:
            text_object = pypdfium2.raw.FPDFText_GetTextObject(textpage.raw, index)
            if text_object:  # PDFium-generated spaces and line breaks have none
                font = pypdfium2.raw.FPDFTextObj_GetFont(text_object)
                key = ctypes.cast(font, ctypes.c_void_p).value
                if key not in digests:
                    digests[key] = _font_digest(font) if font else None
                digest = digests[key]
                replacement = encodings.get(digest, {}).get(unit) if digest else None
        if replacement:
            pieces.append(replacement)
        elif 0 < unit <= 0x10FFFF:  # NUL and out-of-range codes from malformed fonts carry no text
            pieces.append(chr(unit))
    # Join UTF-16 surrogate halves PDFium reports as separate characters.
    return "".join(pieces).encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")


def page_text(
    document: pypdfium2.PdfDocument, index: int, font_encodings: dict[str, dict[int, str]] | None = None
) -> str:
    """The text of one page in reading order, with plain newlines. Call inside ``open_pdf``.

    ``font_encodings`` (pdf_font_encodings.builtin_encodings) corrects characters of fonts PDFium cannot map."""
    page = document[index]
    try:
        textpage = page.get_textpage()
        try:
            text = textpage.get_text_range()
            if font_encodings:
                text = _apply_font_encodings(textpage, text, font_encodings)
            return text.replace("\r\n", "\n").translate(_TEXT_REPAIRS)
        finally:
            textpage.close()
    finally:
        page.close()


def render_first_page_png(pdf_bytes: bytes, *, max_dim: int, dpi: int) -> bytes | None:
    """Page 1 as an opaque PNG at ``dpi``, scaled down so its longest edge is at most ``max_dim`` pixels.

    None for a document without pages. Raises for data PDFium cannot open or render."""
    with open_pdf(pdf_bytes) as document:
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
