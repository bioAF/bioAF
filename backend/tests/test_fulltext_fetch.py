"""B1 full-text acquisition (lit_validation).

The reproduction extractor needs the article body (methods, accessions, data-availability), which the
lit-review sources do not return. FullTextFetchService pulls it from the Europe PMC REST backbone:
resolve the identifier to an open-access PMC record, fetch JATS fullTextXML, normalize to plain text.
These tests pin the resolve -> fetch -> normalize path and the "not openly reachable -> None" contract
(so the caller falls back to a pasted body). All HTTP is mocked; no live egress.
"""

import pytest
import respx

from app.services.literature.fulltext_service import FullTextFetchService, _BASE

# JATS with a namespace, to prove the body is found regardless of namespace and tags are stripped.
_JATS = (
    '<?xml version="1.0"?>'
    '<article xmlns="http://jats.nlm.nih.gov">'
    "<front><article-meta><title-group><article-title>A study</article-title></title-group></article-meta></front>"
    "<body><sec><title>Methods</title>"
    "<p>We aligned reads with STAR. Raw data are available at GSE12345.</p></sec></body>"
    "</article>"
)

_OPEN_ACCESS_SEARCH = {
    "resultList": {"result": [{"pmcid": "PMC3258391", "inEPMC": "Y", "source": "PMC", "id": "3258391"}]}
}

# Real full-text prose is riddled with statistical inequalities (P < 0.05, Q-value < 1E-10,
# enrichment scores > 1.5). Encoded as JATS text, these are `&lt;` / `&gt;` that ElementTree decodes
# back to literal `<` / `>`. The data-availability accession routinely sits between two such symbols.
_JATS_WITH_INEQUALITIES = (
    '<?xml version="1.0"?>'
    '<article xmlns="http://jats.nlm.nih.gov"><body><sec><title>Methods</title>'
    "<p>Differentially expressed genes had Q-value &lt;1E-10. Raw sequencing data are deposited at "
    "GEO under accession GSE52778. Enrichment scores &gt;1.5 were considered significant.</p>"
    "</sec></body></article>"
)


@pytest.mark.asyncio
async def test_fetch_returns_normalized_body_text():
    with respx.mock:
        respx.get(f"{_BASE}/search").respond(json=_OPEN_ACCESS_SEARCH)
        respx.get(f"{_BASE}/PMC3258391/fullTextXML").respond(text=_JATS)

        result = await FullTextFetchService.fetch(doi="10.1/abc")

    assert result is not None
    assert result.source == "europepmc"
    assert result.external_id == "PMC3258391"
    assert "STAR" in result.text
    assert "GSE12345" in result.text
    assert "<p>" not in result.text  # tags stripped


@pytest.mark.asyncio
async def test_fetch_requests_the_bare_pmcid_full_text_url():
    """Regression: the JATS full-text path is ``{BASE}/{PMCID}/fullTextXML`` (the PMCID already carries
    its ``PMC`` prefix, and there is NO extra source path segment). Europe PMC 404s on
    ``{BASE}/PMC/{PMCID}/fullTextXML``, so the earlier shape silently failed on every live fetch while
    the mocks (which encoded the wrong shape) stayed green."""
    with respx.mock:
        respx.get(f"{_BASE}/search").respond(json=_OPEN_ACCESS_SEARCH)
        full = respx.get(f"{_BASE}/PMC3258391/fullTextXML").respond(text=_JATS)

        result = await FullTextFetchService.fetch(doi="10.1/abc")

    assert result is not None
    assert full.called
    assert str(full.calls.last.request.url) == f"{_BASE}/PMC3258391/fullTextXML"


@pytest.mark.asyncio
async def test_fetch_preserves_prose_with_inequalities_and_accession():
    """Regression: full text must NOT be run through the abstract/title HTML sanitizer. Its
    ``<[^>]+>`` tag-stripper treats the span between a literal ``<`` (e.g. Q-value <1E-10) and the next
    ``>`` (e.g. scores >1.5) as a tag and deletes it, which in real papers swallows the very
    data-availability accession the reproduction extractor exists to read. ``itertext`` already yields
    tag-free plain text, so only whitespace needs normalizing."""
    with respx.mock:
        respx.get(f"{_BASE}/search").respond(json=_OPEN_ACCESS_SEARCH)
        respx.get(f"{_BASE}/PMC3258391/fullTextXML").respond(text=_JATS_WITH_INEQUALITIES)

        result = await FullTextFetchService.fetch(doi="10.1/abc")

    assert result is not None
    assert "GSE52778" in result.text  # the accession survives (would be eaten by the tag-stripper)
    assert "Q-value <1E-10" in result.text
    assert "scores >1.5" in result.text


@pytest.mark.asyncio
async def test_fetch_by_pmcid_skips_the_search_step():
    with respx.mock:
        search = respx.get(f"{_BASE}/search").respond(json={"resultList": {"result": []}})
        respx.get(f"{_BASE}/PMC3258391/fullTextXML").respond(text=_JATS)

        result = await FullTextFetchService.fetch(pmcid="PMC3258391")

    assert result is not None
    assert not search.called  # a known PMCID goes straight to full text


@pytest.mark.asyncio
async def test_fetch_returns_none_when_not_open_access():
    """An indexed-but-abstract-only paper (no PMC full text) resolves to None."""
    with respx.mock:
        respx.get(f"{_BASE}/search").respond(
            json={"resultList": {"result": [{"pmid": "9", "source": "MED", "inEPMC": "N"}]}}
        )
        full = respx.get(f"{_BASE}/PMC0/fullTextXML").respond(text=_JATS)

        result = await FullTextFetchService.fetch(doi="10.1/closed")

    assert result is None
    assert not full.called  # never attempted a full-text pull


@pytest.mark.asyncio
async def test_fetch_returns_none_when_search_has_no_result():
    with respx.mock:
        respx.get(f"{_BASE}/search").respond(json={"resultList": {"result": []}})
        result = await FullTextFetchService.fetch(doi="10.1/missing")
    assert result is None


@pytest.mark.asyncio
async def test_fetch_returns_none_on_http_error():
    with respx.mock:
        respx.get(f"{_BASE}/search").respond(json=_OPEN_ACCESS_SEARCH)
        respx.get(f"{_BASE}/PMC3258391/fullTextXML").respond(status_code=404)
        result = await FullTextFetchService.fetch(doi="10.1/abc")
    assert result is None


@pytest.mark.asyncio
async def test_fetch_returns_none_without_any_identifier():
    # No network should be touched when there is nothing to resolve.
    result = await FullTextFetchService.fetch()
    assert result is None


# --- Bounded, hardened JATS (plan 07A) --------------------------------------------
#
# The JATS body is read under a 16 MiB streamed cap, identity encoding only, and
# parsed with entity declarations and external references refused. Every failure
# keeps the result-or-None contract (the caller offers a pasted body) and logs one
# fixed reason code, never the payload.

import asyncio  # noqa: E402
import gzip  # noqa: E402
import logging  # noqa: E402
from pathlib import Path  # noqa: E402

import httpx  # noqa: E402

from app.services.literature import fulltext_service  # noqa: E402

_FIXTURE = Path(__file__).parent / "fixtures" / "literature_xml" / "europepmc_fulltext_PMC8099863.xml"
_FULLTEXT_URL = f"{_BASE}/PMC3258391/fullTextXML"
_SECRET = "PAYLOAD-MARKER-7f3a"

_ENTITY_JATS = (
    f'<?xml version="1.0"?><!DOCTYPE article [<!ENTITY a "{_SECRET}"><!ENTITY b "&a;&a;&a;&a;">]>'
    "<article><body><p>&b;</p></body></article>"
).encode()
_EXTERNAL_JATS = (
    '<?xml version="1.0"?><!DOCTYPE article [<!ENTITY x SYSTEM "file:///etc/passwd">]>'
    f"<article><body><p>{_SECRET} &x;</p></body></article>"
).encode()


async def _fetch_with_fulltext(**respond):
    with respx.mock:
        respx.get(f"{_BASE}/search").respond(json=_OPEN_ACCESS_SEARCH)
        route = respx.get(_FULLTEXT_URL)
        if "side_effect" in respond:
            route.mock(side_effect=respond["side_effect"])
        else:
            route.respond(**respond)
        result = await FullTextFetchService.fetch(doi="10.1/abc")
    return result, route


def _reasons(caplog):
    return [r.getMessage() for r in caplog.records if r.name == "bioaf.literature.fulltext"]


def test_the_agreed_full_text_limit():
    assert fulltext_service.FULLTEXT_MAX_BYTES == 16 * 1024 * 1024


@pytest.mark.asyncio
async def test_a_real_europe_pmc_article_with_its_doctype_is_normalized():
    result, _ = await _fetch_with_fulltext(content=_FIXTURE.read_bytes())
    assert result is not None
    assert result.text.startswith("Introduction Visual snow syndrome (VSS) is a poorly understood neurological")
    assert "An alpha-level of p < 0.05 was set" in result.text


@pytest.mark.asyncio
async def test_the_full_text_request_asks_for_an_uncompressed_body():
    _, route = await _fetch_with_fulltext(content=_FIXTURE.read_bytes())
    assert route.calls.last.request.headers["Accept-Encoding"] == "identity"


@pytest.mark.parametrize(
    ("respond", "reason"),
    [
        ({"content": _ENTITY_JATS}, "xml_unsafe"),
        ({"content": _EXTERNAL_JATS}, "xml_unsafe"),
        ({"content": f"<article><body><p>{_SECRET}".encode()}, "xml_malformed"),
        ({"content": b"<article>" + b" " * (16 * 1024 * 1024) + b"</article>"}, "xml_too_large"),
        (
            {
                "content": gzip.compress(b"<article><body><p>x</p></body></article>"),
                "headers": {"Content-Encoding": "gzip"},
            },
            "xml_encoding_unsupported",
        ),
        ({"status_code": 500}, "http_status"),
        ({"side_effect": httpx.ConnectError("unreachable")}, "transport_failed"),
        ({"content": b"<article><body></body></article>"}, "xml_empty"),
    ],
    ids=["entity", "external", "malformed", "oversized", "compressed", "http-500", "transport", "empty"],
)
@pytest.mark.asyncio
async def test_a_rejected_full_text_is_none_with_a_safe_reason(caplog, respond, reason):
    caplog.set_level(logging.INFO, logger="bioaf.literature.fulltext")
    result, _ = await _fetch_with_fulltext(**respond)
    assert result is None
    messages = _reasons(caplog)
    assert f"reason={reason}" in " ".join(messages)
    assert not any(_SECRET in m or "/etc/passwd" in m or "fullTextXML" in m for m in messages)


@pytest.mark.asyncio
async def test_an_article_that_is_not_open_access_logs_not_available(caplog):
    caplog.set_level(logging.INFO, logger="bioaf.literature.fulltext")
    with respx.mock:
        respx.get(f"{_BASE}/search").respond(json={"resultList": {"result": []}})
        assert await FullTextFetchService.fetch(doi="10.1/missing") is None
    assert "reason=not_available" in " ".join(_reasons(caplog))


@pytest.mark.asyncio
async def test_a_full_text_body_of_exactly_the_cap_is_admitted():
    head, tail = b"<article><body><p>whole</p>", b"</body></article>"
    exact = head + b" " * (fulltext_service.FULLTEXT_MAX_BYTES - len(head) - len(tail)) + tail
    result, _ = await _fetch_with_fulltext(content=exact)
    assert result is not None and result.text == "whole"


@pytest.mark.asyncio
async def test_cancelling_a_full_text_fetch_is_not_turned_into_none():
    started = asyncio.Event()

    async def stall(request):
        started.set()
        await asyncio.sleep(30)

    with respx.mock:
        respx.get(f"{_BASE}/search").respond(json=_OPEN_ACCESS_SEARCH)
        respx.get(_FULLTEXT_URL).mock(side_effect=stall)
        task = asyncio.create_task(FullTextFetchService.fetch(doi="10.1/abc"))
        await asyncio.wait_for(started.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


@pytest.mark.parametrize("encoding", ["bogus-charset", "rot13", "idna", "utf-7", "undefined"])
@pytest.mark.asyncio
async def test_an_unusable_declared_charset_is_none_as_malformed_xml(caplog, encoding):
    caplog.set_level(logging.INFO, logger="bioaf.literature.fulltext")
    body = f'<?xml version="1.0" encoding="{encoding}"?><article><body><p>text</p></body></article>'.encode()
    result, _ = await _fetch_with_fulltext(content=body)
    assert result is None
    assert "reason=xml_malformed" in " ".join(_reasons(caplog))
