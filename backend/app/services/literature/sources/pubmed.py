"""PubMed (NCBI E-utilities) adapter."""

from __future__ import annotations

import logging
import xml.etree.ElementTree as ET
from datetime import date

import httpx

from app.services.literature import source_policy, source_xml
from app.services.literature.sources import PaperRecord, RateLimit, sanitize_source_text

logger = logging.getLogger("bioaf.literature.pubmed")

name = "pubmed"

_BASE = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
_TIMEOUT = 30.0
# The key identifies this deployment's quota with NCBI.
CREDENTIAL_SCOPED_QUOTA = True
# efetch takes PMIDs in its query string: NCBI asks for POST beyond 200 UIDs and
# answered 414 at 400 (measured 2026-11-30), so IDs go out in fixed batches.
EFETCH_BATCH_IDS = 200
# Per efetch response, read while streaming. Measured 2026-11-30: 200-record
# batches 4.8-9.1 MB, largest single record 276 KB (plan 07A status).
EFETCH_MAX_BYTES = 32 * 1024 * 1024


def get_rate_limit(has_api_key: bool) -> RateLimit:
    # Checked 2026-11-09 (NCBI E-utilities, NBK25497): 3 requests/second per
    # site without a key, 10 with one, summed across everything using the key.
    return RateLimit(requests_per_second=10.0 if has_api_key else 3.0)


async def search(query: str, max_results: int, api_key: str | None) -> list[PaperRecord]:
    params = {"db": "pubmed", "term": query, "retmode": "json", "retmax": str(max_results)}
    if api_key:
        params["api_key"] = api_key
    async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
        r = await _get(client, "esearch", params, api_key)
        r.raise_for_status()
        data = r.json()
        ids = data.get("esearchresult", {}).get("idlist", [])
        if not ids:
            return []
        # Fetch metadata for the returned PMIDs, batch by batch. Any failed batch
        # fails the whole source attempt: no records from earlier batches escape.
        records: list[PaperRecord] = []
        for start in range(0, len(ids), EFETCH_BATCH_IDS):
            records.extend(await _efetch(client, ids[start : start + EFETCH_BATCH_IDS], api_key))
        return records


async def fetch_by_doi(doi: str, api_key: str | None) -> PaperRecord | None:
    params = {"db": "pubmed", "term": f"{doi}[doi]", "retmode": "json"}
    if api_key:
        params["api_key"] = api_key
    async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
        r = await _get(client, "esearch", params, api_key)
        r.raise_for_status()
        ids = r.json().get("esearchresult", {}).get("idlist", [])
        if not ids:
            return None
        try:
            results = await _efetch(client, ids[:1], api_key)
        except source_xml.REJECTIONS as e:
            logger.warning("PubMed efetch rejected: reason=%s", source_xml.rejection_reason(e))
            return None
        return results[0] if results else None


async def _get(client: httpx.AsyncClient, utility: str, params: dict, api_key: str | None, **kwargs) -> httpx.Response:
    """Every E-utilities request is its own paced dispatch: one search is at least two."""
    return await source_policy.get(
        client,
        f"{_BASE}/{utility}.fcgi",
        source=name,
        api_key=api_key,
        label=f"pubmed.{utility}",
        params=params,
        **kwargs,
    )


async def _efetch(client: httpx.AsyncClient, ids: list[str], api_key: str | None) -> list[PaperRecord]:
    """One bounded efetch. Raises HTTP/transport errors and source_xml.REJECTIONS."""
    fetch_params = {"db": "pubmed", "id": ",".join(ids), "retmode": "xml"}
    if api_key:
        fetch_params["api_key"] = api_key
    fr = await _get(client, "efetch", fetch_params, api_key, max_bytes=EFETCH_MAX_BYTES)
    fr.raise_for_status()
    return _parse_efetch_xml(fr.content)


def _text(el: ET.Element | None) -> str | None:
    if el is None:
        return None
    text = "".join(el.itertext()).strip()
    return text or None


def _parse_efetch_xml(xml: bytes | str) -> list[PaperRecord]:
    """Raises ET.ParseError on unreadable XML and DefusedXmlException on unsafe
    XML, so search() callers classify it as a failed attempt rather than a
    search that found nothing."""
    results: list[PaperRecord] = []
    root = source_xml.parse(xml.encode() if isinstance(xml, str) else xml)
    for article in root.findall(".//PubmedArticle"):
        title = sanitize_source_text(_text(article.find(".//ArticleTitle"))) or ""
        if not title:
            continue
        pmid = _text(article.find(".//PMID"))
        doi = None
        for aid in article.findall(".//ArticleId"):
            if aid.get("IdType", "").lower() == "doi":
                doi = (aid.text or "").strip().lower() or None
                break
        abstract_parts = []
        for ab in article.findall(".//Abstract/AbstractText"):
            t = sanitize_source_text(_text(ab))
            if t:
                abstract_parts.append(t)
        abstract = "\n".join(abstract_parts) or None

        authors: list[dict] = []
        for au in article.findall(".//AuthorList/Author"):
            family = _text(au.find("LastName")) or ""
            given = _text(au.find("ForeName")) or _text(au.find("Initials")) or ""
            if family or given:
                authors.append({"family": family, "given": given})

        journal = sanitize_source_text(
            _text(article.find(".//Journal/Title")) or _text(article.find(".//ISOAbbreviation"))
        )
        pub_date = _parse_pubmed_date(article)
        results.append(
            PaperRecord(
                source=name,
                title=title,
                authors=authors,
                doi=doi,
                pmid=pmid,
                journal=journal,
                publication_date=pub_date,
                abstract=abstract,
            )
        )
    return results


def _parse_pubmed_date(article: ET.Element) -> date | None:
    pub = article.find(".//PubDate")
    if pub is None:
        return None
    year = _text(pub.find("Year"))
    if not year:
        return None
    try:
        y = int(year)
    except ValueError:
        return None
    month_name = _text(pub.find("Month")) or "1"
    day = _text(pub.find("Day")) or "1"
    months = {
        "jan": 1,
        "feb": 2,
        "mar": 3,
        "apr": 4,
        "may": 5,
        "jun": 6,
        "jul": 7,
        "aug": 8,
        "sep": 9,
        "oct": 10,
        "nov": 11,
        "dec": 12,
    }
    try:
        month = int(month_name)
    except ValueError:
        month = months.get(month_name[:3].lower(), 1)
    try:
        return date(y, month, int(day))
    except ValueError:
        return date(y, 1, 1)
