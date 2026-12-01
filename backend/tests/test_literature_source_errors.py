"""Literature Source adapters report search failures instead of hiding them.

A source that is down, rate limited, or returns an unreadable body must raise
from search(), so the AI Literature Review and interactive search classify it
as a failed attempt rather than a successful search that found nothing. All
HTTP is mocked; no live egress.
"""

import httpx
import pytest
import respx

from app.services.literature.sources import biorxiv, europepmc, get_adapter, semanticscholar

SEARCH_ROUTES = {
    "europepmc": f"{europepmc._BASE}/search",
    "semanticscholar": f"{semanticscholar._BASE}/paper/search",
    "biorxiv": f"{biorxiv._BASE}/details/biorxiv/",
}


def _route(name: str):
    url = SEARCH_ROUTES[name]
    return respx.get(url__startswith=url) if name == "biorxiv" else respx.get(url)


@pytest.mark.parametrize("name", sorted(SEARCH_ROUTES))
@pytest.mark.parametrize("status", [429, 500, 503])
@pytest.mark.asyncio
async def test_search_raises_on_http_error_status(name, status):
    with respx.mock:
        _route(name).respond(status_code=status)
        with pytest.raises(httpx.HTTPStatusError):
            await get_adapter(name).search("tgf-beta", 5, None)


@pytest.mark.parametrize("name", sorted(SEARCH_ROUTES))
@pytest.mark.asyncio
async def test_search_raises_on_transport_error(name):
    with respx.mock:
        _route(name).mock(side_effect=httpx.ConnectError("unreachable"))
        with pytest.raises(httpx.ConnectError):
            await get_adapter(name).search("tgf-beta", 5, None)


@pytest.mark.parametrize("name", sorted(SEARCH_ROUTES))
@pytest.mark.asyncio
async def test_search_raises_on_unreadable_body(name):
    with respx.mock:
        _route(name).respond(status_code=200, text="<html>maintenance</html>")
        with pytest.raises(ValueError):
            await get_adapter(name).search("tgf-beta", 5, None)


@pytest.mark.parametrize(
    ("name", "body"),
    [
        ("europepmc", {"resultList": {"result": []}}),
        ("semanticscholar", {"data": []}),
        ("biorxiv", {"collection": []}),
    ],
)
@pytest.mark.asyncio
async def test_search_with_no_matches_still_returns_empty(name, body):
    with respx.mock:
        _route(name).respond(json=body)
        assert await get_adapter(name).search("tgf-beta", 5, None) == []


@pytest.mark.parametrize(
    ("name", "url"),
    [
        ("europepmc", f"{europepmc._BASE}/search"),
        ("semanticscholar", f"{semanticscholar._BASE}/paper/DOI:10.1/x"),
        ("biorxiv", f"{biorxiv._BASE}/details/biorxiv/10.1/x"),
    ],
)
@pytest.mark.asyncio
async def test_fetch_by_doi_still_returns_none_on_failure(name, url):
    with respx.mock:
        respx.get(url).respond(status_code=429)
        assert await get_adapter(name).fetch_by_doi("10.1/x", None) is None


# PubMed: esearch (JSON) then efetch (XML).

_ESEARCH = {"esearchresult": {"idlist": ["123"]}}


@pytest.mark.asyncio
async def test_pubmed_search_raises_on_unreadable_efetch_xml():
    from xml.etree.ElementTree import ParseError

    from app.services.literature.sources import pubmed

    with respx.mock:
        respx.get(f"{pubmed._BASE}/esearch.fcgi").respond(json=_ESEARCH)
        respx.get(f"{pubmed._BASE}/efetch.fcgi").respond(status_code=200, text="<html>maintenance")
        with pytest.raises(ParseError):
            await get_adapter("pubmed").search("tgf-beta", 5, None)


@pytest.mark.asyncio
async def test_pubmed_search_raises_on_unreadable_esearch_json():
    from app.services.literature.sources import pubmed

    with respx.mock:
        respx.get(f"{pubmed._BASE}/esearch.fcgi").respond(status_code=200, text="<html>maintenance</html>")
        with pytest.raises(ValueError):
            await get_adapter("pubmed").search("tgf-beta", 5, None)


@pytest.mark.asyncio
async def test_pubmed_search_with_no_ids_still_returns_empty():
    from app.services.literature.sources import pubmed

    with respx.mock:
        respx.get(f"{pubmed._BASE}/esearch.fcgi").respond(json={"esearchresult": {"idlist": []}})
        assert await get_adapter("pubmed").search("tgf-beta", 5, None) == []


@pytest.mark.asyncio
async def test_pubmed_search_with_valid_xml_and_no_articles_returns_empty():
    from app.services.literature.sources import pubmed

    with respx.mock:
        respx.get(f"{pubmed._BASE}/esearch.fcgi").respond(json=_ESEARCH)
        respx.get(f"{pubmed._BASE}/efetch.fcgi").respond(text="<PubmedArticleSet></PubmedArticleSet>")
        assert await get_adapter("pubmed").search("tgf-beta", 5, None) == []


@pytest.mark.asyncio
async def test_pubmed_fetch_by_doi_still_returns_none_on_unreadable_xml():
    from app.services.literature.sources import pubmed

    with respx.mock:
        respx.get(f"{pubmed._BASE}/esearch.fcgi").respond(json=_ESEARCH)
        respx.get(f"{pubmed._BASE}/efetch.fcgi").respond(status_code=200, text="<html>maintenance")
        assert await get_adapter("pubmed").fetch_by_doi("10.1/x", None) is None


# --- PubMed efetch XML boundary (plan 07A) ---------------------------------------
#
# Real NCBI efetch responses (tests/fixtures/literature_xml, see manifest.json) carry
# an XML declaration and an external public DOCTYPE. They must parse; entity
# declarations and external references must not; bodies are capped while read and
# accepted uncompressed only. IDs go out in fixed 200-ID batches.

import gzip  # noqa: E402
import json  # noqa: E402
from pathlib import Path  # noqa: E402
from xml.etree.ElementTree import ParseError  # noqa: E402

from defusedxml import DefusedXmlException  # noqa: E402

from app.services import http_policy  # noqa: E402
from app.services.literature.sources import pubmed  # noqa: E402

_FIXTURES = Path(__file__).parent / "fixtures" / "literature_xml"
_MANIFEST = json.loads((_FIXTURES / "manifest.json").read_text())

_ENTITY_EXPANSION = (
    b'<?xml version="1.0"?><!DOCTYPE PubmedArticleSet [<!ENTITY a "aaaaaaaaaa">'
    b'<!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;&a;&a;">]>'
    b"<PubmedArticleSet><PubmedArticle><MedlineCitation><PMID>1</PMID><Article>"
    b"<ArticleTitle>&b;</ArticleTitle></Article></MedlineCitation></PubmedArticle></PubmedArticleSet>"
)


def _external_entity(target: str) -> bytes:
    return (
        f'<?xml version="1.0"?><!DOCTYPE PubmedArticleSet [<!ENTITY x SYSTEM "{target}">]>'
        "<PubmedArticleSet><PubmedArticle><MedlineCitation><PMID>1</PMID><Article>"
        "<ArticleTitle>&x;</ArticleTitle></Article></MedlineCitation></PubmedArticle></PubmedArticleSet>"
    ).encode()


def _article(pmid: str) -> str:
    return (
        f"<PubmedArticle><MedlineCitation><PMID>{pmid}</PMID><Article>"
        f"<ArticleTitle>Paper {pmid}</ArticleTitle></Article></MedlineCitation></PubmedArticle>"
    )


def _article_set(pmids) -> str:
    return "<PubmedArticleSet>" + "".join(_article(p) for p in pmids) + "</PubmedArticleSet>"


def _esearch(ids):
    return {"esearchresult": {"idlist": list(ids)}}


def _fixture(name: str) -> bytes:
    data = (_FIXTURES / name).read_bytes()
    assert len(data) == _MANIFEST["files"][name]["bytes"]
    return data


def test_the_agreed_pubmed_limits():
    assert pubmed.EFETCH_BATCH_IDS == 200
    assert pubmed.EFETCH_MAX_BYTES == 32 * 1024 * 1024


@pytest.mark.asyncio
async def test_pubmed_search_parses_a_real_efetch_batch_with_its_doctype():
    with respx.mock:
        respx.get(f"{pubmed._BASE}/esearch.fcgi").respond(json=_esearch(["33953220", "35431527"]))
        respx.get(f"{pubmed._BASE}/efetch.fcgi").respond(content=_fixture("pubmed_efetch_batch.xml"))
        records = await get_adapter("pubmed").search("visual snow", 5, None)
    assert [r.pmid for r in records] == ["33953220", "35431527"]
    assert [r.doi for r in records] == ["10.1038/s41598-021-88788-2", "10.1177/10497315211056246"]
    assert records[0].title.startswith("Eye movement characteristics provide an objective measure")
    assert records[0].abstract and records[0].authors and records[0].publication_date


@pytest.mark.asyncio
async def test_pubmed_doi_lookup_parses_a_real_single_record():
    with respx.mock:
        respx.get(f"{pubmed._BASE}/esearch.fcgi").respond(json=_esearch(["33953220"]))
        respx.get(f"{pubmed._BASE}/efetch.fcgi").respond(content=_fixture("pubmed_efetch_single.xml"))
        record = await get_adapter("pubmed").fetch_by_doi("10.1038/s41598-021-88788-2", None)
    assert record is not None and record.pmid == "33953220"


@pytest.mark.parametrize(
    "body",
    [_ENTITY_EXPANSION, _external_entity("file:///etc/passwd"), _external_entity("http://169.254.169.254/x")],
    ids=["entity-expansion", "external-file", "external-http"],
)
@pytest.mark.asyncio
async def test_pubmed_search_refuses_entity_declarations_and_external_references(body):
    with respx.mock(assert_all_called=False) as router:
        router.get(f"{pubmed._BASE}/esearch.fcgi").respond(json=_ESEARCH)
        router.get(f"{pubmed._BASE}/efetch.fcgi").respond(content=body)
        outbound = router.route(host="169.254.169.254").respond(text="secret")
        with pytest.raises(DefusedXmlException):
            await get_adapter("pubmed").search("tgf-beta", 5, None)
    assert not outbound.called


@pytest.mark.asyncio
async def test_pubmed_search_rejects_an_efetch_body_over_the_cap():
    oversized = b"<PubmedArticleSet>" + b" " * pubmed.EFETCH_MAX_BYTES + b"</PubmedArticleSet>"
    with respx.mock:
        respx.get(f"{pubmed._BASE}/esearch.fcgi").respond(json=_ESEARCH)
        respx.get(f"{pubmed._BASE}/efetch.fcgi").respond(content=oversized)
        with pytest.raises(http_policy.BodyTooLarge):
            await get_adapter("pubmed").search("tgf-beta", 5, None)


@pytest.mark.asyncio
async def test_pubmed_search_admits_an_efetch_body_of_exactly_the_cap():
    head, tail = _article_set(["7"]).split("</PubmedArticleSet>")[0].encode(), b"</PubmedArticleSet>"
    padding = pubmed.EFETCH_MAX_BYTES - len(head) - len(tail)
    exact = head + b" " * padding + tail
    assert len(exact) == pubmed.EFETCH_MAX_BYTES
    with respx.mock:
        respx.get(f"{pubmed._BASE}/esearch.fcgi").respond(json=_esearch(["7"]))
        respx.get(f"{pubmed._BASE}/efetch.fcgi").respond(content=exact)
        records = await get_adapter("pubmed").search("tgf-beta", 5, None)
    assert [r.pmid for r in records] == ["7"]


@pytest.mark.asyncio
async def test_pubmed_search_rejects_compressed_efetch_xml():
    with respx.mock:
        respx.get(f"{pubmed._BASE}/esearch.fcgi").respond(json=_ESEARCH)
        efetch = respx.get(f"{pubmed._BASE}/efetch.fcgi").respond(
            content=gzip.compress(_article_set(["123"]).encode()), headers={"Content-Encoding": "gzip"}
        )
        with pytest.raises(http_policy.UnsupportedContentEncoding):
            await get_adapter("pubmed").search("tgf-beta", 5, None)
    assert efetch.calls.last.request.headers["Accept-Encoding"] == "identity"


@pytest.mark.parametrize(
    ("body", "headers"),
    [
        (_ENTITY_EXPANSION, {}),
        (_external_entity("file:///etc/passwd"), {}),
        (b"<html>maintenance", {}),
        (gzip.compress(b"<PubmedArticleSet/>"), {"Content-Encoding": "gzip"}),
        (b"<PubmedArticleSet>" + b" " * (32 * 1024 * 1024) + b"</PubmedArticleSet>", {}),
    ],
    ids=["entity-expansion", "external-file", "malformed", "compressed", "oversized"],
)
@pytest.mark.asyncio
async def test_pubmed_doi_lookup_returns_none_for_rejected_xml(body, headers):
    with respx.mock:
        respx.get(f"{pubmed._BASE}/esearch.fcgi").respond(json=_ESEARCH)
        respx.get(f"{pubmed._BASE}/efetch.fcgi").respond(content=body, headers=headers)
        assert await get_adapter("pubmed").fetch_by_doi("10.1/x", None) is None


@pytest.mark.asyncio
async def test_pubmed_doi_lookup_still_raises_transport_failures():
    with respx.mock:
        respx.get(f"{pubmed._BASE}/esearch.fcgi").respond(json=_ESEARCH)
        respx.get(f"{pubmed._BASE}/efetch.fcgi").mock(side_effect=httpx.ConnectError("unreachable"))
        with pytest.raises(httpx.ConnectError):
            await get_adapter("pubmed").fetch_by_doi("10.1/x", None)


def _batching_upstream(router, *, fail_on_batch=None):
    """efetch answers each batch with one article per requested PMID; records the batches."""
    batches: list[list[str]] = []

    def efetch(request):
        ids = request.url.params["id"].split(",")
        batches.append(ids)
        if fail_on_batch is not None and len(batches) == fail_on_batch:
            return httpx.Response(200, content=b"<PubmedArticleSet><PubmedArticle>")
        return httpx.Response(200, content=_article_set(ids).encode())

    router.get(f"{pubmed._BASE}/efetch.fcgi").mock(side_effect=efetch)
    return batches


@pytest.mark.parametrize(("count", "sizes"), [(1, [1]), (200, [200]), (201, [200, 1]), (450, [200, 200, 50])])
@pytest.mark.asyncio
async def test_pubmed_search_fetches_ids_in_200_id_batches_in_order(count, sizes):
    ids = [str(1000 + i) for i in range(count)]
    with respx.mock as router:
        router.get(f"{pubmed._BASE}/esearch.fcgi").respond(json=_esearch(ids))
        batches = _batching_upstream(router)
        records = await get_adapter("pubmed").search("tgf-beta", count, None)
    assert [len(b) for b in batches] == sizes
    assert [i for b in batches for i in b] == ids
    assert [r.pmid for r in records] == ids


@pytest.mark.asyncio
async def test_a_failed_later_batch_admits_no_records_from_pubmed():
    ids = [str(1000 + i) for i in range(450)]
    with respx.mock as router:
        router.get(f"{pubmed._BASE}/esearch.fcgi").respond(json=_esearch(ids))
        batches = _batching_upstream(router, fail_on_batch=2)
        with pytest.raises(ParseError):
            await get_adapter("pubmed").search("tgf-beta", 450, None)
    assert len(batches) == 2  # nothing fetched after the failure


@pytest.mark.asyncio
async def test_a_single_record_over_the_cap_fails_the_search():
    huge = _article_set(["1"]).replace("Paper 1", "Paper 1" + "x" * pubmed.EFETCH_MAX_BYTES)
    with respx.mock:
        respx.get(f"{pubmed._BASE}/esearch.fcgi").respond(json=_esearch(["1"]))
        respx.get(f"{pubmed._BASE}/efetch.fcgi").respond(content=huge.encode())
        with pytest.raises(http_policy.BodyTooLarge):
            await get_adapter("pubmed").search("tgf-beta", 1, None)


_BAD_CHARSETS = ["bogus-charset", "rot13", "idna", "utf-7", "undefined"]


def _declared(encoding: str) -> bytes:
    return (f'<?xml version="1.0" encoding="{encoding}"?>' + _article_set(["1"])).encode()


@pytest.mark.parametrize("encoding", _BAD_CHARSETS)
@pytest.mark.asyncio
async def test_pubmed_search_classifies_an_unusable_declared_charset_as_unreadable_xml(encoding):
    with respx.mock:
        respx.get(f"{pubmed._BASE}/esearch.fcgi").respond(json=_ESEARCH)
        respx.get(f"{pubmed._BASE}/efetch.fcgi").respond(content=_declared(encoding))
        with pytest.raises(ParseError):
            await get_adapter("pubmed").search("tgf-beta", 5, None)


@pytest.mark.parametrize("encoding", _BAD_CHARSETS)
@pytest.mark.asyncio
async def test_pubmed_doi_lookup_returns_none_for_an_unusable_declared_charset(encoding):
    with respx.mock:
        respx.get(f"{pubmed._BASE}/esearch.fcgi").respond(json=_ESEARCH)
        respx.get(f"{pubmed._BASE}/efetch.fcgi").respond(content=_declared(encoding))
        assert await get_adapter("pubmed").fetch_by_doi("10.1/x", None) is None
