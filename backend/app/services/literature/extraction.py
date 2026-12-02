"""PDF metadata extraction using PDFium (pypdfium2).

Pure helpers operate on raw PDF bytes. Network I/O lives in upload_service.
Extraction never modifies the input PDF; it returns a dict the caller writes
into the literature_papers row.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import date
from typing import Any

from app.services.pdf_font_encodings import add_unicode_maps
from app.services.pdfium_access import open_pdf, page_text, readable_pdf

logger = logging.getLogger("bioaf.literature.extraction")

# Full text keeps the first MAX_TEXT_PAGES pages; page_count still reports them all.
MAX_TEXT_PAGES = 20


# Match a DOI of the form 10.xxxx/yyyy. We do not chase encoded forms in v1.
_DOI_RE = re.compile(r"\b10\.\d{4,9}/[^\s\"<>]+", re.IGNORECASE)


def _normalize_doi(doi: str) -> str:
    cleaned = doi.strip().rstrip(".,;:)")
    return cleaned.lower()


def find_doi(text: str) -> str | None:
    """First DOI found in the text, or None."""
    m = _DOI_RE.search(text or "")
    if not m:
        return None
    return _normalize_doi(m.group(0))


def find_dois(text: str) -> list[str]:
    """Every distinct DOI in the text, in order of first appearance."""
    return list(dict.fromkeys(_normalize_doi(m.group(0)) for m in _DOI_RE.finditer(text or "")))


def parse_authors(pdf_authors: str | None) -> list[dict]:
    """Convert a free-form 'Doe, John; Smith, Jane' string into ordered author
    dicts. The PDF Author field is unstructured, so we accept
    semicolons or 'and' as separators and split family/given names on commas
    or whitespace."""
    if not pdf_authors:
        return []
    parts = re.split(r"\s*(?:;| and )\s*", pdf_authors)
    authors: list[dict] = []
    for raw in parts:
        if not raw.strip():
            continue
        if "," in raw:
            family, _, given = raw.partition(",")
            authors.append({"given": given.strip(), "family": family.strip()})
        else:
            tokens = raw.strip().split()
            if len(tokens) >= 2:
                authors.append({"given": " ".join(tokens[:-1]), "family": tokens[-1]})
            elif tokens:
                authors.append({"given": "", "family": tokens[0]})
    return authors


def empty_metadata() -> dict[str, Any]:
    """The result for a PDF nothing could be read from (unreadable, locked, or its parse failed)."""
    return {
        "title": None,
        "authors": [],
        "doi": None,
        "journal": None,
        "publication_date": None,
        "abstract": None,
        "full_text": None,
        "page_count": 0,
    }


def metadata_from_worker(raw: bytes) -> dict[str, Any]:
    """Decode pdf_parse_worker's JSON back into extract_pdf_metadata's result types.

    Raises ValueError when the output is not a result object."""
    decoded = json.loads(raw)
    if not isinstance(decoded, dict) or set(decoded) != set(empty_metadata()):
        raise ValueError("parse worker output is not an extraction result")
    if decoded["publication_date"] is not None:
        decoded["publication_date"] = date.fromisoformat(decoded["publication_date"])
    return decoded


def _with_unicode_maps(pdf_bytes: bytes) -> bytes:
    """The PDF PDFium should read: decrypted when only that makes it readable (readable_pdf), with /ToUnicode maps
    for TeX math fonts (pdf_font_encodings); without the maps when they add nothing or PDFium cannot open the
    result."""
    pdf_bytes = readable_pdf(pdf_bytes)
    readable = add_unicode_maps(pdf_bytes, max_pages=MAX_TEXT_PAGES)
    if readable is pdf_bytes:
        return pdf_bytes
    try:
        with open_pdf(readable) as doc:
            len(doc)
    except Exception as e:
        logger.info("Font Unicode update not readable, using the original PDF: %s", e)
        return pdf_bytes
    return readable


def extract_pdf_metadata(pdf_bytes: bytes) -> dict[str, Any]:
    """Open a PDF in-memory and return a metadata dict with the keys this
    feature consumes. All keys are optional; missing fields return None.

    The result dict can include:
      title, authors, doi, journal, publication_date, abstract,
      full_text (the first ~20 pages, each prefixed with a "[Page N]" marker so
      page boundaries survive into the stored blob),
      page_count.
    """
    result = empty_metadata()
    try:
        with open_pdf(_with_unicode_maps(pdf_bytes)) as doc:
            page_count = len(doc)
            result["page_count"] = page_count
            meta = doc.get_metadata_dict()
            if meta.get("Title"):
                result["title"] = meta["Title"].strip()
            if meta.get("Author"):
                result["authors"] = parse_authors(meta["Author"])
            if meta.get("CreationDate"):
                # Format like "D:20240512..."
                m = re.search(r"D:(\d{4})(\d{2})(\d{2})", meta["CreationDate"])
                if m:
                    y, mo, d = (int(x) for x in m.groups())
                    try:
                        result["publication_date"] = date(y, mo, d)
                    except ValueError:
                        pass

            # Scan first two pages for DOI + abstract. Full text from first 20.
            # head_text is the raw concatenation used for DOI/abstract detection;
            # marked_pages carries a "[Page N]" delimiter before each page so the
            # stored full text preserves page boundaries and the Agent Review can
            # cite the page when full text is included (ADR-057 / spec-automation).
            head_pages = []
            marked_pages = []
            for i in range(min(page_count, MAX_TEXT_PAGES)):
                text = page_text(doc, i)
                head_pages.append(text)
                marked_pages.append(f"[Page {i + 1}]\n{text}")
            head_text = "\n".join(head_pages)
            if not result["doi"]:
                doi = find_doi(head_text[:50_000])
                if doi:
                    result["doi"] = doi
            if not result["abstract"]:
                result["abstract"] = _extract_abstract(head_text)
            result["full_text"] = "\n\n".join(marked_pages).strip() or None
    except Exception as e:  # pragma: no cover - defensive
        logger.warning("PDF metadata extraction failed: %s", e)
    return result


# The abstract ends at the next section heading, which may carry a number on the same line ("1 Introduction",
# "2. Background"), or at the end of the scanned text.
_ABSTRACT_RE = re.compile(
    r"\b(?:abstract|summary)\b\s*[:\n]\s*(.{120,3000}?)"
    r"(?:\n\s*(?:\d+\.?\s*)?(?:keywords|introduction|background|1\.|key words)\b|\Z)",
    re.IGNORECASE | re.DOTALL,
)


def _extract_abstract(text: str) -> str | None:
    if not text:
        return None
    m = _ABSTRACT_RE.search(text[:20_000])
    if not m:
        return None
    candidate = m.group(1).strip()
    candidate = re.sub(r"\s+", " ", candidate)
    if len(candidate) < 100:
        return None
    return candidate[:5000]
