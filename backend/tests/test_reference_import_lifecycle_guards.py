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
            try:  # meet the other request if it can get here; with recovery serialized it cannot
                await asyncio.wait_for(both_checked.wait(), timeout=1)
            except TimeoutError:
                pass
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


@pytest.mark.asyncio
async def test_recovery_never_saves_an_import_whose_recorded_output_is_missing(
    client, comp_bio_token, session, store, no_schedule
):
    _name, adapter = store
    reference_id = await _start(client, comp_bio_token, extract="tar.gz")
    op = await _op(session, reference_id)
    op.state = "verifying"
    await session.commit()
    await _stored_output(session, adapter, reference_id, op.id, "first.fa", b"AAAA", f"guard-a-{_name}")
    uri = await _stored_output(session, adapter, reference_id, op.id, "second.gtf", b"required", f"guard-b-{_name}")
    await adapter.delete_if_unchanged(await adapter.object_identity(uri))

    reply = await client.post(f"{BASE}/{reference_id}/recover-finalize", headers=auth(comp_bio_token))

    assert reply.status_code in (400, 409, 422), reply.text
    assert (await _dataset(session, reference_id)).status == "uploading"
    assert await _files(session, reference_id) == {}


@pytest.mark.asyncio
async def test_recovery_of_an_import_saves_its_recorded_outputs_not_whatever_is_listed(
    client, comp_bio_token, session, store, no_schedule
):
    _name, adapter = store
    reference_id = await _start(client, comp_bio_token, extract="tar.gz")
    op = await _op(session, reference_id)
    op.state = "verifying"
    await session.commit()
    await _stored_output(session, adapter, reference_id, op.id, "first.fa", b"AAAA", f"guard-c-{_name}")
    dataset = await _dataset(session, reference_id)
    await adapter.write_bytes_create_only(
        adapter.build_uri("bioaf-references-test", dataset.gcs_prefix + "stray.txt"), b"not from this import"
    )

    reply = await client.post(f"{BASE}/{reference_id}/recover-finalize", headers=auth(comp_bio_token))

    assert reply.status_code == 200, reply.text
    assert set(await _files(session, reference_id)) == {"first.fa"}
    assert (await _op(session, reference_id)).state == "completed"


@pytest.mark.asyncio
async def test_a_worker_that_lost_its_lease_stops_without_touching_the_new_owners_source(
    client, comp_bio_token, session, store, no_schedule, monkeypatch
):
    from datetime import UTC, datetime, timedelta

    from sqlalchemy import update

    from app import database
    from app.models.reference_transfer import ReferenceTransferOperation

    _name, adapter = store
    data = b"AAAABBBBCCCC"
    monkeypatch.setattr("app.workers.reference_importer.CHUNK_BYTES", 4)
    _serve(monkeypatch, _Source(_Resp(200, data, {"content-length": str(len(data))})))
    reference_id = await _start(client, comp_bio_token)
    op_id = (await _op(session, reference_id)).id

    real_progress = ReferenceImports._progress
    takeover: dict = {}

    async def lease_expires_and_another_worker_claims(dataset_id, **payload):
        await real_progress(dataset_id, **payload)
        if payload.get("status") == "downloading" and payload.get("bytes_downloaded") == 4 and not takeover:
            async with database.async_session_factory() as fresh:
                await fresh.execute(
                    update(ReferenceTransferOperation)
                    .where(ReferenceTransferOperation.id == op_id)
                    .values(lease_until=datetime.now(UTC) - timedelta(seconds=1))
                )
                await fresh.commit()
            takeover["token"] = await ReferenceImports._claim(op_id)
            assert takeover["token"] is not None

    monkeypatch.setattr(ReferenceImports, "_progress", staticmethod(lease_expires_and_another_worker_claims))
    await ReferenceImports.run(op_id)  # the old worker

    after_old = await _op(session, reference_id)
    assert after_old.state == "running"  # neither failed nor cancelled by the worker that lost its lease
    assert len(await _live_chunks(session, op_id)) == 1  # the committed chunk is still there

    monkeypatch.setattr(ReferenceImports, "_progress", staticmethod(real_progress))
    await ReferenceImports._release(op_id, takeover["token"])
    _serve(monkeypatch, _Source(_Resp(206, data[4:], {"content-range": "bytes 4-11/12", "content-length": "8"})))
    op = await _run(session, reference_id)

    assert op.state == "completed", op.error_message
    rows = await _files(session, reference_id)
    assert await adapter.read_bytes(next(iter(rows.values())).storage_uri) == data


@pytest.mark.asyncio
async def test_a_resume_whose_committed_chunks_no_longer_cover_the_offset_starts_again(
    client, comp_bio_token, session, store, no_schedule, monkeypatch
):
    """However the staged source lost a chunk, a resume never continues past a gap."""
    from app.models.reference_transfer import ReferenceImportChunk

    _name, adapter = store
    data = b"AAAABBBBCCCC"
    monkeypatch.setattr("app.workers.reference_importer.CHUNK_BYTES", 4)
    _serve(monkeypatch, _Source(_Resp(200, data, {"content-length": str(len(data))}, crash_after=8)))
    reference_id = await _start(client, comp_bio_token)
    op_id = (await _op(session, reference_id)).id
    with pytest.raises(_Crash):
        await ReferenceImports.run(op_id)  # the process stops with 8 bytes staged
    first = await session.scalar(
        select(ReferenceImportChunk).where(
            ReferenceImportChunk.operation_id == op_id, ReferenceImportChunk.ordinal == 0
        )
    )
    first.state = "removed"  # the first chunk is gone
    await session.commit()
    source = _Source(_Resp(200, data, {"content-length": str(len(data))}))
    _serve(monkeypatch, source)

    op = await _run(session, reference_id)

    assert op.state == "completed", op.error_message
    assert "Range" not in source.requests[0][1]
    rows = await _files(session, reference_id)
    assert await adapter.read_bytes(next(iter(rows.values())).storage_uri) == data


@pytest.mark.asyncio
async def test_a_source_of_many_chunks_imports_with_the_manifest_read_in_small_pages(
    client, comp_bio_token, session, store, no_schedule, monkeypatch
):
    data = bytes(range(40))
    monkeypatch.setattr("app.workers.reference_importer.CHUNK_BYTES", 4)
    monkeypatch.setattr("app.services.reference_imports.CHUNK_PAGE", 3)
    _serve(monkeypatch, _Source(_Resp(200, data, {"content-length": str(len(data))})))
    reference_id = await _start(client, comp_bio_token)

    op = await _run(session, reference_id)

    assert op.state == "completed", op.error_message
    _name, adapter = store
    rows = await _files(session, reference_id)
    assert await adapter.read_bytes(next(iter(rows.values())).storage_uri) == data
    assert not await _live_chunks(session, op.id)


# ---------------------------------------------------------------------------
# An S3 multipart upload an import output started is owned durably
# ---------------------------------------------------------------------------


@pytest.fixture
def s3_store(refs_bucket, mode_adapter_factory, monkeypatch):
    from app.adapters.storage import s3

    monkeypatch.setattr("time.sleep", lambda *_: None)
    monkeypatch.setattr(s3, "STREAM_FIRST_PART_BYTES", 4)  # a 12-byte output is a 3-part upload
    with import_provider("s3", mode_adapter_factory, monkeypatch) as adapter:
        yield adapter


def _fail_part(fake, number: int, error: BaseException):
    real = fake.upload_part

    def upload_part(**kw):
        if kw["PartNumber"] == number:
            raise error
        return real(**kw)

    return real, upload_part


@pytest.mark.asyncio
async def test_a_multipart_upload_whose_abort_failed_is_aborted_by_settlement(
    client, comp_bio_token, session, s3_store, no_schedule, monkeypatch
):
    from tests.support.reference_transfers import settle_all

    fake = s3_store.fake
    data = b"AAAABBBBCCCC"
    _serve(monkeypatch, _Source(_Resp(200, data, {"content-length": str(len(data))})))
    real_part, failing = _fail_part(fake, 2, ConnectionError("network dropped"))
    monkeypatch.setattr(fake, "upload_part", failing)
    real_abort = fake.abort_multipart_upload

    def abort_refused(**kw):
        raise ConnectionError("abort refused")

    monkeypatch.setattr(fake, "abort_multipart_upload", abort_refused)
    reference_id = await _start(client, comp_bio_token)

    op = await _run(session, reference_id)

    assert op.state == "failed"
    assert len(fake.uploads) == 1  # left open: the abort failed
    (open_id,) = fake.uploads
    monkeypatch.setattr(fake, "abort_multipart_upload", real_abort)
    monkeypatch.setattr(fake, "upload_part", real_part)

    await settle_all()

    assert fake.uploads == {}
    assert open_id in fake.aborted
    (cp,) = (
        (await session.execute(select(UploadCheckpoint).where(UploadCheckpoint.reference_operation == op.id)))
        .scalars()
        .all()
    )
    await session.refresh(cp)
    assert cp.stage == "cancelled" and cp.session_handle is None


@pytest.mark.asyncio
async def test_after_a_crash_mid_upload_the_next_run_aborts_the_open_upload_before_writing_again(
    client, comp_bio_token, session, s3_store, no_schedule, monkeypatch
):
    fake = s3_store.fake
    data = b"AAAABBBBCCCC"
    _serve(monkeypatch, _Source(_Resp(200, data, {"content-length": str(len(data))})))
    real_part, crashing = _fail_part(fake, 2, _Crash())
    monkeypatch.setattr(fake, "upload_part", crashing)
    real_abort = fake.abort_multipart_upload
    monkeypatch.setattr(fake, "abort_multipart_upload", lambda **kw: (_ for _ in ()).throw(_Crash()))
    reference_id = await _start(client, comp_bio_token)
    op_id = (await _op(session, reference_id)).id

    with pytest.raises(_Crash):
        await ReferenceImports.run(op_id)  # the process stops mid-upload; nothing is aborted
    (open_id,) = fake.uploads
    monkeypatch.setattr(fake, "upload_part", real_part)
    monkeypatch.setattr(fake, "abort_multipart_upload", real_abort)

    op = await _run(session, reference_id)  # the next run, after the restart

    assert op.state == "completed", op.error_message
    assert open_id in fake.aborted and fake.uploads == {}
    rows = await _files(session, reference_id)
    assert await s3_store.read_bytes(next(iter(rows.values())).storage_uri) == data
