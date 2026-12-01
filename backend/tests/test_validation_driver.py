"""A2 orchestration driver for the comprehension half (lit_validation).

read_and_plan advances a requested study through acquiring_text -> reading, runs the extractor, and
then either parks at plan_ready (for the C1 gate) or takes an early-exit terminal classification
(missing_data when no accession, not_reproducible when no nf-core equivalent).
"""

import gzip
from types import SimpleNamespace

import pytest

from app.services import validation_extraction_service as ext
from app.services.validation_driver_service import ValidationDriverService
from app.services.validation_study_service import ValidationStudyService

_GOOD = (
    '```json\n{"accessions": ["GSE52778"], "sample_structure": {"organism": "Homo sapiens"}, '
    '"method": {"assay": "bulk RNA-seq", "tools": ["TopHat"], "reference_build": "GRCh37"}, '
    '"claims": [{"metric_key": "alignment_rate", "value": 83.4, "unit": "%", "source_locator": "Results"}], '
    '"data_availability": "deposited", "blockers": []}\n```'
)
_NO_DATA = (
    '```json\n{"accessions": [], "method": {"assay": "bulk RNA-seq"}, "claims": [], '
    '"data_availability": "none", "blockers": []}\n```'
)
_UNMAPPABLE = (
    '```json\n{"accessions": ["GSE99999"], "method": {"assay": "bespoke spatial assay"}, '
    '"claims": [], "data_availability": "deposited", "blockers": []}\n```'
)
_NO_METHOD = (
    '```json\n{"accessions": ["GSE12345"], "method": {"assay": ""}, "claims": [], '
    '"data_availability": "deposited", "blockers": []}\n```'
)


def _patch_llm(monkeypatch, response):
    async def fake_get_active(sess, org_id):
        return SimpleNamespace(provider="anthropic", model="claude-opus-4-8", api_key=None)

    class _C:
        async def submit(self, prompt, payload, model, api_key, attachments=None):
            return response

    monkeypatch.setattr(ext.llm_provider_config_service, "get_active", fake_get_active)
    monkeypatch.setattr(ext, "get_client", lambda p: _C())


async def _requested(session, admin_user):
    study = await ValidationStudyService.create_study(session, admin_user.organization_id, admin_user.id)
    await session.flush()
    return study


@pytest.mark.asyncio
async def test_read_and_plan_parks_at_plan_ready(session, admin_user, monkeypatch):
    _patch_llm(monkeypatch, _GOOD)
    study = await _requested(session, admin_user)
    study = await ValidationDriverService.read_and_plan(
        session, study, "full text", admin_user.organization_id, admin_user.id
    )
    await session.commit()
    assert study.state == "plan_ready"
    assert study.reproduction_plan_id is not None


@pytest.mark.asyncio
async def test_read_and_plan_early_exits_missing_data(session, admin_user, monkeypatch):
    _patch_llm(monkeypatch, _NO_DATA)
    study = await _requested(session, admin_user)
    study = await ValidationDriverService.read_and_plan(
        session, study, "full text", admin_user.organization_id, admin_user.id
    )
    await session.commit()
    assert study.state == "classified"
    assert study.classification == "missing_data"
    assert study.failure_reason  # the "why" is recorded


@pytest.mark.asyncio
async def test_read_and_plan_early_exits_not_reproducible(session, admin_user, monkeypatch):
    _patch_llm(monkeypatch, _UNMAPPABLE)
    study = await _requested(session, admin_user)
    study = await ValidationDriverService.read_and_plan(
        session, study, "full text", admin_user.organization_id, admin_user.id
    )
    await session.commit()
    assert study.state == "classified"
    assert study.classification == "not_reproducible"


@pytest.mark.asyncio
async def test_read_and_plan_early_exits_missing_methods_when_no_assay(session, admin_user, monkeypatch):
    # Data is deposited, but the paper's methods are too thin to identify an assay -> missing_methods,
    # distinct from not_reproducible (a known assay with no nf-core equivalent).
    _patch_llm(monkeypatch, _NO_METHOD)
    study = await _requested(session, admin_user)
    study = await ValidationDriverService.read_and_plan(
        session, study, "full text", admin_user.organization_id, admin_user.id
    )
    await session.commit()
    assert study.state == "classified"
    assert study.classification == "missing_methods"


@pytest.mark.asyncio
async def test_read_and_plan_fetches_full_text_when_not_supplied(session, admin_user, monkeypatch):
    """When no body is pasted in, B1 fetches the full text from the study's DOI before reading."""
    from app.services.literature.fulltext_service import FullTextFetchService, FullTextResult

    _patch_llm(monkeypatch, _GOOD)

    async def _fake_fetch(*, doi=None, pmid=None, pmcid=None):
        assert doi == "10.1/abc"
        return FullTextResult(text="fetched paper body", source="europepmc", external_id="PMC1")

    monkeypatch.setattr(FullTextFetchService, "fetch", _fake_fetch)

    study = await ValidationStudyService.create_study(
        session, admin_user.organization_id, admin_user.id, source_doi="10.1/abc"
    )
    await session.flush()
    study = await ValidationDriverService.read_and_plan(session, study, None, admin_user.organization_id, admin_user.id)
    await session.commit()
    assert study.state == "plan_ready"


@pytest.mark.asyncio
async def test_read_and_plan_errors_and_stays_requested_when_no_text_available(session, admin_user, monkeypatch):
    """If nothing is pasted and B1 cannot reach full text, the study stays 'requested' (retryable)."""
    from app.services.literature.fulltext_service import FullTextFetchService

    _patch_llm(monkeypatch, _GOOD)

    async def _no_text(*, doi=None, pmid=None, pmcid=None):
        return None

    monkeypatch.setattr(FullTextFetchService, "fetch", _no_text)

    study = await _requested(session, admin_user)
    with pytest.raises(Exception):
        await ValidationDriverService.read_and_plan(session, study, None, admin_user.organization_id, admin_user.id)
    assert study.state == "requested"


@pytest.mark.asyncio
async def test_read_and_plan_requires_requested_state(session, admin_user, monkeypatch):
    _patch_llm(monkeypatch, _GOOD)
    study = await _requested(session, admin_user)
    # Push it out of 'requested' first.
    study = await ValidationStudyService.transition(
        session, study.id, admin_user.organization_id, admin_user.id, "acquiring_text"
    )
    with pytest.raises(Exception):
        await ValidationDriverService.read_and_plan(
            session, study, "full text", admin_user.organization_id, admin_user.id
        )


@pytest.mark.parametrize(
    ("body", "headers"),
    [
        (b'<?xml version="1.0"?><!DOCTYPE article [<!ENTITY a "x">]><article><body><p>&a;</p></body></article>', {}),
        (b"<article><body><p>real text</p>" + b" " * (16 * 1024 * 1024) + b"</body></article>", {}),
        (gzip.compress(b"<article><body><p>x</p></body></article>"), {"Content-Encoding": "gzip"}),
        (b'<?xml version="1.0" encoding="bogus-charset"?><article><body><p>x</p></body></article>', {}),
    ],
    ids=["unsafe", "oversized", "compressed", "unknown-charset"],
)
@pytest.mark.asyncio
async def test_rejected_full_text_xml_keeps_the_study_requested_with_the_paste_hint(
    session, admin_user, monkeypatch, body, headers
):
    """Plan 07A: a rejected Europe PMC body reaches the caller as the existing recoverable error."""
    import respx

    from app.exceptions import ValidationError
    from app.services.literature.fulltext_service import _BASE

    _patch_llm(monkeypatch, _GOOD)
    study = await ValidationStudyService.create_study(
        session, admin_user.organization_id, admin_user.id, source_doi="10.1/abc"
    )
    await session.flush()
    with respx.mock:
        respx.get(f"{_BASE}/search").respond(
            json={"resultList": {"result": [{"pmcid": "PMC1", "inEPMC": "Y", "source": "PMC", "id": "1"}]}}
        )
        respx.get(f"{_BASE}/PMC1/fullTextXML").respond(content=body, headers=headers)
        with pytest.raises(ValidationError, match="Could not acquire full text for this study. Provide full_text"):
            await ValidationDriverService.read_and_plan(session, study, None, admin_user.organization_id, admin_user.id)
    assert study.state == "requested"

    # The pasted-body recovery still works for the same study.
    study = await ValidationDriverService.read_and_plan(
        session, study, "pasted paper body", admin_user.organization_id, admin_user.id
    )
    assert study.state == "plan_ready"
