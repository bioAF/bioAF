"""Decrypted copies of encrypted PDFs that open without a password, for the cases PDFium cannot handle itself.

Many published PDFs carry an owner password only: anyone can open them, but their content is encrypted. PDFium opens
most of them, but refuses documents whose string and stream crypt filters differ (``/StrF /Identity`` with
``/StmF /StdCF``), and the TeX font repair (pdf_font_encodings) is simpler and safer on unencrypted bytes. pypdf
(BSD-3-Clause) decrypts such documents with the empty user password and writes an unencrypted copy. A document that
needs a real password stays unreadable. Runs inside the PDF worker processes, on untrusted PDFs.
"""

from __future__ import annotations

import io
import logging

logger = logging.getLogger("bioaf.pdf_compat")


def decrypted_copy(pdf_bytes: bytes) -> bytes | None:
    """An unencrypted copy of a PDF that is encrypted but opens with the empty user password; None for a PDF that
    is not encrypted, needs a password, or cannot be read."""
    from pypdf import PdfReader, PdfWriter

    try:
        reader = PdfReader(io.BytesIO(pdf_bytes))
        if not reader.is_encrypted or not reader.decrypt(""):
            return None
        out = io.BytesIO()
        PdfWriter(clone_from=reader).write(out)
        return out.getvalue()
    except Exception as exc:  # untrusted input
        logger.info("Encrypted PDF not decrypted: %s", exc)
        return None
