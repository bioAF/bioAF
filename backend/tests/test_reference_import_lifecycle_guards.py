"""Reference Dataset import lifecycle guards, the same on every cloud.

- Recovery never publishes an import that is still downloading or extracting.
- A dataset is finalized exactly once, even when two finalizations race.
- A restart after extraction but before verification still completes the import (the staged source
  is removed only after the operation records that extraction finished).
- Cancel never deletes a saved dataset.
- Staged chunks that could not be removed are retried after the import completed or failed.
"""

from __future__ import annotations

import asyncio
import hashlib

import pytest
import pytest_asyncio
from sqlalchemy import select

from app.models.reference_dataset import ReferenceDataset, ReferenceDatasetFile
from app.models.upload_checkpoint import UploadCheckpoint
from app.services.reference_imports import ReferenceImports
from tests.support.reference_transfers import BASE, PROVIDERS, auth, configure_refs_bucket, import_provider
from tests.test_reference_import_operations import (
    _Crash,
    _files,
    _live_chunks,
    _op,
    _Resp,
    _run,
    _serve,
    _Source,
    _start,
    _tgz,
)


@pytest_asyncio.fixture
async def refs_bucket(session):
    await configure_refs_bucket(session)


@pytest.fixture(params=PROVIDERS)
def store(request, refs_bucket, mode_adapter_factory, monkeypatch):
    monkeypatch.setattr("time.sleep", lambda *_: None)
    with import_provider(request.param, mode_adapter_factory, monkeypatch) as adapter:
        yield request.param, adapter


@pytest.fixture
def no_schedule(monkeypatch):
    """Imports run only when a test runs them."""
    monkeypatch.setattr(
        "app.services.reference_data_service.ReferenceDataService._schedule_import",
        staticmethod(lambda *, dataset_id, request: f"refimport-{dataset_id}-inproc"),
    )
    monkeypatch.setattr("app.services.reference_imports.ReferenceImports._schedule", staticmethod(lambda op_id: None))


async def _stored_output(session, adapter, reference_id, op_id, filename: str, data: bytes, cp_id: str):
    """One output of the operation, stored and recorded with its trusted MD5 (as the worker leaves it)."""
    dataset = await session.get(ReferenceDataset, reference_id)
    uri = adapter.build_uri("bioaf-references-test", dataset.gcs_prefix + filename)
    identity = await adapter.write_bytes_create_only(uri, data)
    session.add(
        UploadCheckpoint(
            id=cp_id,
            organization_id=dataset.organization_id,
            user_id=dataset.uploaded_by_user_id,
            purpose="reference",
            kind="proxied",
            stage="received",
            filename=filename,
            source_uri=uri,
            reference="UPL-GUARD",
            reference_dataset_id=reference_id,
            reference_operation=op_id,
            received_size=identity.size_bytes,
            source_observed_size=identity.size_bytes,
            source_version=identity.version,
            source_native_md5=hashlib.md5(data).hexdigest(),
        )
    )
    await session.commit()
    return uri


async def _dataset(session, reference_id):
    return await session.get(ReferenceDataset, reference_id, populate_existing=True)


@pytest.mark.asyncio
async def test_recovery_refuses_an_import_that_is_still_extracting(client, comp_bio_token, session, store, no_schedule):
    _name, adapter = store
    reference_id = await _start(client, comp_bio_token, extract="tar.gz")
    op = await _op(session, reference_id)
    assert op.state == "running"
    await _stored_output(session, adapter, reference_id, op.id, "first.fa", b"first member", f"guard-run-{_name}")

    reply = await client.post(f"{BASE}/{reference_id}/recover-finalize", headers=auth(comp_bio_token))

    assert reply.status_code == 409, reply.text
    dataset = await _dataset(session, reference_id)
    assert dataset.status == "uploading"
    assert await _files(session, reference_id) == {}


@pytest.mark.asyncio
async def test_two_racing_recoveries_finalize_the_dataset_once(
    client, comp_bio_token, session, store, no_schedule, monkeypatch
):
    _name, adapter = store
    reference_id = await _start(client, comp_bio_token)
    op = await _op(session, reference_id)
    op.state = "verifying"  # extraction finished; the outputs are all stored
    await session.commit()
    uri = await _stored_output(
        session, adapter, reference_id, op.id, "genome.fa", b"complete reference", f"guard-race-{_name}"
    )

    real_identity = adapter.object_identity
    both_checked = asyncio.Event()
    arrivals = 0

    async def meet_then_continue(key):
        nonlocal arrivals
        value = await real_identity(key)
        if key == uri:
            arrivals += 1
            if arrivals >= 2:
                both_checked.set()
            await asyncio.wait_for(both_checked.wait(), timeout=10)
        return value

    monkeypatch.setattr(adapter, "object_identity", meet_then_continue)
    replies = await asyncio.gather(
        *(client.post(f"{BASE}/{reference_id}/recover-finalize", headers=auth(comp_bio_token)) for _ in range(2))
    )

    assert all(r.status_code in (200, 409) for r in replies), [r.text for r in replies]
    rows = (
        (
            await session.execute(
                select(ReferenceDatasetFile).where(ReferenceDatasetFile.reference_dataset_id == reference_id)
            )
        )
        .scalars()
        .all()
    )
    assert len(rows) == 1
    dataset = await _dataset(session, reference_id)
    assert dataset.status == "active" and dataset.file_count == 1


@pytest.mark.asyncio
async def test_a_restart_after_extraction_but_before_verification_completes_the_import(
    client, comp_bio_token, session, store, no_schedule, monkeypatch
):
    _name, _adapter = store
    body = _tgz({"first.fa": b"AAAA", "second.gtf": b"genes"})
    _serve(monkeypatch, _Source(_Resp(200, body, {"content-length": str(len(body))})))
    reference_id = await _start(client, comp_bio_token, extract="tar.gz")
    op = await _op(session, reference_id)

    real_progress = ReferenceImports._progress

    async def stop_after_extraction(dataset_id, **payload):
        if payload.get("status") == "finalizing":
            raise _Crash()  # the process stops once extraction and staging cleanup are done
        return await real_progress(dataset_id, **payload)

    monkeypatch.setattr(ReferenceImports, "_progress", staticmethod(stop_after_extraction))
    with pytest.raises(_Crash):
        await ReferenceImports.run(op.id)
    monkeypatch.setattr(ReferenceImports, "_progress", staticmethod(real_progress))

    op = await _run(session, reference_id)

    assert op.state == "completed", op.error_message
    assert set(await _files(session, reference_id)) == {"first.fa", "second.gtf"}
    assert not await _live_chunks(session, op.id)


@pytest.mark.asyncio
async def test_cancel_is_refused_for_a_saved_import_and_keeps_the_dataset(
    client, comp_bio_token, session, store, no_schedule, monkeypatch
):
    data = b"verified completed reference"
    _serve(monkeypatch, _Source(_Resp(200, data, {"content-length": str(len(data))})))
    reference_id = await _start(client, comp_bio_token)
    op = await _run(session, reference_id)
    assert op.state == "completed"

    reply = await client.post(f"{BASE}/{reference_id}/import-cancel", headers=auth(comp_bio_token))

    assert reply.status_code == 409, reply.text
    dataset = await _dataset(session, reference_id)
    assert dataset is not None and dataset.status == "active"
    assert set(await _files(session, reference_id)) == {"gencode.v45.gtf"}
    assert (await _op(session, reference_id)).state == "completed"


@pytest.mark.parametrize("outcome", ["completed", "failed"])
@pytest.mark.asyncio
async def test_staging_cleanup_that_failed_is_retried_after_the_import_ended(
    client, comp_bio_token, session, store, no_schedule, monkeypatch, outcome
):
    _name, adapter = store
    real_delete = adapter.delete_if_unchanged

    async def refuse_staged(identity):
        if "/_staging/" in identity.uri:
            raise PermissionError("storage refused the delete")
        return await real_delete(identity)

    monkeypatch.setattr(adapter, "delete_if_unchanged", refuse_staged)
    data = b"reference with temporarily undeletable staging"
    _serve(monkeypatch, _Source(_Resp(200, data, {"content-length": str(len(data))})))
    md5_url = {"source_md5_url": "https://ftp.example.org/gencode.v45.gtf.md5"} if outcome == "failed" else {}
    if outcome == "failed":
        _serve(
            monkeypatch,
            _Source(
                _Resp(200, data, {"content-length": str(len(data))}),
                _Resp(200, b"00000000000000000000000000000000  gencode.v45.gtf\n"),
            ),
        )
    reference_id = await _start(client, comp_bio_token, **md5_url)
    op = await _run(session, reference_id)
    assert op.state == outcome
    assert await _live_chunks(session, op.id)

    monkeypatch.setattr(adapter, "delete_if_unchanged", real_delete)  # storage permissions restored
    scheduled: list[str] = []
    await ReferenceImports.resume_due(schedule=scheduled.append)
    assert op.id in scheduled

    await ReferenceImports.run(op.id)

    assert not await _live_chunks(session, op.id)
    assert (await _op(session, reference_id)).state == outcome
    scheduled.clear()
    await ReferenceImports.resume_due(schedule=scheduled.append)
    assert op.id not in scheduled
