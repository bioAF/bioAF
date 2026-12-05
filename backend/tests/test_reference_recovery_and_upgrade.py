"""Recovering a stuck Reference Dataset from what storage holds, and datasets from before the upgrade.

Recovery lists the dataset's prefix through the storage adapter (a denied listing is an error, never
"no files"), passes every name through the reference path policy, binds each object to one
checkpoint (repeated recovery reuses it), verifies every MD5 the same way as uploads (small objects
now, larger ones by the checksum job), and finalizes only verified, unchanged files. A recovered
historical object is never deleted because a checkpoint was created for it.

A dataset and an interrupted GCS upload created before the upgrade (no transfer operation, an
8-character upload segment) remain usable.
"""

from __future__ import annotations

import hashlib
import uuid
from datetime import UTC, datetime

import pytest
import pytest_asyncio
from sqlalchemy import func, select

from app.models.reference_dataset import ReferenceDataset, ReferenceDatasetFile
from app.models.upload_checkpoint import UploadCheckpoint
from tests.support.reference_transfers import (
    BASE,
    PROVIDERS,
    REFS,
    auth,
    configure_refs_bucket,
    data_of,
    import_provider,
    run_digests,
    settle_all,
)


@pytest_asyncio.fixture
async def refs_bucket(session):
    await configure_refs_bucket(session)


@pytest.fixture(params=PROVIDERS)
def store(request, refs_bucket, mode_adapter_factory, monkeypatch):
    with import_provider(request.param, mode_adapter_factory, monkeypatch) as adapter:
        yield request.param, adapter


def _scheme(name: str) -> str:
    return "s3" if name == "s3" else "gs"


async def _legacy_dataset(session, user, *, prefix="genome/grch38/v1/abcd1234/", status="uploading", files=()):
    dataset = ReferenceDataset(
        organization_id=user.organization_id,
        name=f"Legacy {uuid.uuid4().hex[:6]}",
        category="genome",
        scope="internal",
        version="v1",
        gcs_prefix=prefix,
        status=status,
        uploaded_by_user_id=user.id,
    )
    session.add(dataset)
    await session.flush()
    for name, uri in files:
        session.add(ReferenceDatasetFile(reference_dataset_id=dataset.id, filename=name, storage_uri=uri))
    await session.commit()
    return dataset.id


async def _put(adapter, uri, data):
    if hasattr(adapter, "put"):
        adapter.put(uri, data)
    else:
        await adapter.write_bytes(uri, data)


async def _recover(client, token, reference_id):
    return await client.post(f"{BASE}/{reference_id}/recover-finalize", headers=auth(token))


async def _cps(session, reference_id):
    rows = await session.execute(
        select(UploadCheckpoint)
        .where(UploadCheckpoint.reference_dataset_id == reference_id)
        .execution_options(populate_existing=True)
    )
    return list(rows.scalars())


@pytest.mark.asyncio
async def test_recovery_verifies_every_file_and_repeating_it_creates_no_competing_records(
    client, comp_bio_token, comp_bio_user, session, store, monkeypatch
):
    name, adapter = store
    monkeypatch.setattr("app.services.reference_uploads.INLINE_DIGEST_MAX_BYTES", 1000)
    prefix = "genome/grch38/v1/abcd1234/"
    small, large = data_of(500), data_of(5000, seed=4)
    await _put(adapter, f"{_scheme(name)}://{REFS}/{prefix}small.fa", small)
    await _put(adapter, f"{_scheme(name)}://{REFS}/{prefix}idx/large.bin", large)
    reference_id = await _legacy_dataset(session, comp_bio_user, prefix=prefix)

    first = await _recover(client, comp_bio_token, reference_id)
    native = {
        "gcs_native": True,
        "gcs_no_native": False,
        "s3": True,  # a single-part S3 object's ETag is its MD5 (step 01's trusted native MD5)
    }[name]
    if native:
        assert first.status_code == 200, first.text
    else:
        assert (first.status_code, first.json()["code"]) == (409, "upload_verifying"), first.text
        again = await _recover(client, comp_bio_token, reference_id)  # a repeat is not a second record
        assert again.status_code == 409
        assert await run_digests() >= 1
        done = await _recover(client, comp_bio_token, reference_id)
        assert done.status_code == 200, done.text
    assert len(await _cps(session, reference_id)) == 2
    rows = (
        await session.execute(
            select(ReferenceDatasetFile)
            .where(ReferenceDatasetFile.reference_dataset_id == reference_id)
            .execution_options(populate_existing=True)
        )
    ).scalars()
    md5s = {f.filename: f.md5_checksum for f in rows}
    assert md5s == {"small.fa": hashlib.md5(small).hexdigest(), "idx/large.bin": hashlib.md5(large).hexdigest()}
    dataset = await session.get(ReferenceDataset, reference_id, populate_existing=True)
    assert dataset.status == "active"


@pytest.mark.asyncio
async def test_a_denied_listing_is_an_error_and_changes_nothing(
    client, comp_bio_token, comp_bio_user, session, refs_bucket, mode_adapter_factory, monkeypatch
):
    with import_provider("gcs_no_native", mode_adapter_factory, monkeypatch) as adapter:
        prefix = "genome/grch38/v1/abcd1234/"
        adapter.put(f"gs://{REFS}/{prefix}genome.fa", b"ACGT")
        adapter.deny_listing = True
        reference_id = await _legacy_dataset(session, comp_bio_user, prefix=prefix)
        with pytest.raises(PermissionError):
            await _recover(client, comp_bio_token, reference_id)
        assert await adapter.exists(f"gs://{REFS}/{prefix}genome.fa")
    dataset = await session.get(ReferenceDataset, reference_id, populate_existing=True)
    assert dataset.status == "uploading"
    assert await _cps(session, reference_id) == []


@pytest.mark.asyncio
async def test_an_unsafe_name_in_storage_stops_recovery(client, comp_bio_token, comp_bio_user, session, store):
    name, adapter = store
    prefix = "genome/grch38/v1/abcd1234/"
    await _put(adapter, f"{_scheme(name)}://{REFS}/{prefix}ok.fa", b"x")
    await _put(adapter, f"{_scheme(name)}://{REFS}/{prefix}a//b.fa", b"y")
    reference_id = await _legacy_dataset(session, comp_bio_user, prefix=prefix)
    resp = await _recover(client, comp_bio_token, reference_id)
    assert resp.status_code == 400, resp.text
    assert (await session.get(ReferenceDataset, reference_id, populate_existing=True)).status == "uploading"


@pytest.mark.asyncio
async def test_a_failed_recovery_never_deletes_the_historical_objects(
    client, comp_bio_token, comp_bio_user, session, store
):
    name, adapter = store
    prefix = "genome/grch38/v1/abcd1234/"
    uri = f"{_scheme(name)}://{REFS}/{prefix}genome.fa"
    await _put(adapter, uri, data_of(300))
    reference_id = await _legacy_dataset(session, comp_bio_user, prefix=prefix)
    first = await _recover(client, comp_bio_token, reference_id)
    assert first.status_code in (200, 409)
    if first.status_code == 200:
        return  # native MD5: nothing to fail
    # The object changes before its MD5 is read: recovery's checkpoint fails...
    await _put(adapter, uri, b"different bytes now")
    await run_digests()
    [cp] = await _cps(session, reference_id)
    if cp.last_error_category != "checksum_failed":
        cp.stage, cp.cancel_from_stage, cp.last_error_category = "cancelling", "received", "checksum_failed"
        cp.next_reconcile_at = datetime.now(UTC)
        await session.commit()
    await settle_all()
    # ...but settlement never deletes a historical object recovery merely registered.
    assert await adapter.exists(uri)


@pytest.mark.asyncio
async def test_a_dataset_from_before_the_upgrade_stays_readable_and_is_never_aborted_once_saved(
    client, comp_bio_token, comp_bio_user, session, store
):
    name, adapter = store
    uri = f"{_scheme(name)}://{REFS}/genome/old/v1/abcd1234/genome.fa"
    await _put(adapter, uri, b"ACGT")
    reference_id = await _legacy_dataset(
        session, comp_bio_user, status="active", files=(("genome.fa", uri),), prefix="genome/old/v1/abcd1234/"
    )
    detail = await client.get(f"{BASE}/{reference_id}", headers=auth(comp_bio_token))
    assert detail.status_code == 200
    assert detail.json()["files"][0]["storage_uri"] == uri
    aborted = await client.post(f"{BASE}/{reference_id}/abort", headers=auth(comp_bio_token))
    assert aborted.status_code == 409
    assert await adapter.exists(uri)


@pytest.mark.asyncio
async def test_an_interrupted_gcs_upload_from_before_the_upgrade_still_finalizes(
    client, comp_bio_token, comp_bio_user, session, refs_bucket, mode_adapter_factory, monkeypatch
):
    """A dataset begun by the old code: no transfer operation, checkpoints without bindings."""
    with import_provider("gcs_native", mode_adapter_factory, monkeypatch) as adapter:
        prefix = "genome/grch38/v1/abcd1234/"
        uri = f"gs://{REFS}/{prefix}genome.fa"
        reference_id = await _legacy_dataset(session, comp_bio_user, prefix=prefix, files=(("genome.fa", uri),))
        grant = await adapter.begin_upload_session(uri, size_bytes=4)
        session.add(
            UploadCheckpoint(
                id=str(uuid.uuid4()),
                organization_id=comp_bio_user.organization_id,
                user_id=comp_bio_user.id,
                purpose="reference",
                kind="session",
                stage="issued",
                filename="genome.fa",
                source_uri=uri,
                expected_size=4,
                reference="UPL-OLD001",
                session_protocol="gcs_resumable",
                session_handle=grant.handle,
                reference_dataset_id=reference_id,  # migration 157's backfill
            )
        )
        await session.commit()
        adapter.send_file(grant.url, b"ACGT")
        done = await client.post(f"{BASE}/{reference_id}/upload-complete", headers=auth(comp_bio_token))
        assert done.status_code == 200, done.text
        assert done.json()["status"] == "active"
    count = await session.scalar(
        select(func.count(ReferenceDatasetFile.id)).where(ReferenceDatasetFile.reference_dataset_id == reference_id)
    )
    assert count == 1
