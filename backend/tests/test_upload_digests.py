"""One checksum owner for every upload saved only with its MD5: Lab Documents and Reference Datasets.

The MD5 of a received object storage reported none for is read from exactly the received version,
by one reader at a time (claim + lease), with bounded retries. The same rules apply whatever the
purpose; only the purposes that require an MD5 before saving are admitted (a data file never is).
A long read for one purpose never holds up the other: each purpose has its own lane.
"""

from __future__ import annotations

import asyncio
import hashlib
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest

from app.adapters.models import DIGEST_CHUNK_BYTES, ObjectDigest
from app.models.upload_checkpoint import UploadCheckpoint
from tests.support.document_uploads import GcsSessionStore

BUCKET = "bioaf-refs-test"


async def _received(session, org_id, *, purpose, store, data: bytes, key: str, **extra) -> str:
    uri = f"gs://{BUCKET}/{key}"
    store.put(uri, data)
    identity = await store.object_identity(uri)
    cp_id = str(uuid.uuid4())
    session.add(
        UploadCheckpoint(
            id=cp_id,
            organization_id=org_id,
            purpose=purpose,
            kind="session",
            stage="received",
            filename=key.rsplit("/", 1)[-1],
            source_uri=uri,
            reference=f"UPL-{cp_id[:6]}",
            expected_size=len(data),
            received_size=len(data),
            source_observed_size=identity.size_bytes,
            source_version=identity.version,
            digest_due_at=datetime.now(UTC) - timedelta(seconds=1),
            **extra,
        )
    )
    await session.commit()
    return cp_id


async def _cp(session, cp_id) -> UploadCheckpoint:
    session.expire_all()
    return await session.get(UploadCheckpoint, cp_id)


async def _run():
    from app import database
    from app.services.upload_digests import record_due_digests

    return await record_due_digests(database.async_session_factory)


@pytest.fixture
def store():
    adapter = GcsSessionStore(BUCKET)
    adapter.reports_md5 = False
    with patch("app.adapters.registry.get_storage_adapter", return_value=adapter):
        yield adapter


@pytest.mark.asyncio
async def test_a_reference_file_gets_the_md5_of_exactly_its_stored_version(session, admin_user, store):
    data = b"ACGT" * 1000
    cp_id = await _received(
        session, admin_user.organization_id, purpose="reference", store=store, data=data, key="genome/op/genome.fa"
    )
    assert await _run() == 1
    cp = await _cp(session, cp_id)
    assert cp.source_streamed_md5 == hashlib.md5(data).hexdigest()
    assert cp.source_native_md5 is None
    assert (cp.stage, cp.digest_due_at) == ("received", None)


@pytest.mark.asyncio
async def test_a_data_file_upload_is_never_read_by_the_checksum_owner(session, admin_user, store):
    cp_id = await _received(
        session, admin_user.organization_id, purpose="file", store=store, data=b"x" * 10, key="uploads/a/x.csv"
    )
    assert await _run() == 0
    cp = await _cp(session, cp_id)
    assert cp.source_streamed_md5 is None and cp.attempts == 0


@pytest.mark.asyncio
async def test_a_reference_whose_bytes_changed_ends_checksum_failed_like_a_document(session, admin_user, store):
    cp_id = await _received(
        session, admin_user.organization_id, purpose="reference", store=store, data=b"A" * 64, key="g/op/a.fa"
    )
    store.put(f"gs://{BUCKET}/g/op/a.fa", b"B" * 64)  # replaced after it was received
    assert await _run() == 0
    cp = await _cp(session, cp_id)
    assert (cp.stage, cp.last_error_category, cp.source_streamed_md5) == ("cancelling", "checksum_failed", None)


@pytest.mark.asyncio
async def test_a_long_reference_read_never_holds_up_a_document(session, admin_user, store):
    """Each purpose has its own lane: a document due after a slow reference read is still read."""
    from sqlalchemy import update
    from app.services import upload_digests

    org = admin_user.organization_id
    # Only this test's uploads are due (earlier tests on this worker may leave due rows behind).
    await session.execute(update(UploadCheckpoint).values(digest_due_at=None))
    await session.commit()
    ref_id = await _received(session, org, purpose="reference", store=store, data=b"R" * 100, key="g/op/big.fa")
    doc_id = await _received(
        session,
        org,
        purpose="lab_document",
        store=store,
        data=b"D" * 100,
        key="lab-knowledge/documents/uploads/d/a.pdf",
    )
    release = asyncio.Event()
    document_done = asyncio.Event()
    real = GcsSessionStore.stream_md5
    real_record = upload_digests.record_digest

    async def stream_md5(self, identity, *, chunk_size=DIGEST_CHUNK_BYTES, on_progress=None):
        if identity.uri.endswith("big.fa"):
            await release.wait()  # a very large reference read still in progress
        digest: ObjectDigest = await real(self, identity, chunk_size=chunk_size, on_progress=on_progress)
        return digest

    async def record_digest(factory, adapter, token):
        recorded = await real_record(factory, adapter, token)
        if token == doc_id:
            document_done.set()  # the digest is committed, not merely read from storage
        return recorded

    with (
        patch.object(GcsSessionStore, "stream_md5", stream_md5),
        patch.object(upload_digests, "record_digest", record_digest),
    ):
        job = asyncio.create_task(_run())
        try:
            await asyncio.wait_for(document_done.wait(), timeout=10)
            doc = await _cp(session, doc_id)
            assert doc.source_streamed_md5 == hashlib.md5(b"D" * 100).hexdigest()
            assert (await _cp(session, ref_id)).source_streamed_md5 is None
        finally:
            release.set()
            recorded = await asyncio.wait_for(job, timeout=10)
        assert recorded >= 2
    assert (await _cp(session, ref_id)).source_streamed_md5 == hashlib.md5(b"R" * 100).hexdigest()
