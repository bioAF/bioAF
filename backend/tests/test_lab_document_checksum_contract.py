"""One saved-document contract on every provider: a document or version is saved only with its MD5.

Storage may report a trustworthy MD5 when the upload lands (GCS ``md5Hash``) or not (an S3
multipart object, a GCS object without ``md5Hash``). That is an adapter detail. The user contract
is the same everywhere:

- Completion answers 200 with ``checksum: "verified"`` only once bioAF knows the MD5 of exactly the
  stored bytes. Until then it answers 409 ``upload_verifying`` and the page keeps checking.
- Filing an upload whose MD5 is not known yet creates nothing and answers 409 ``upload_verifying``.
- A saved document and version always carry the MD5. No later job fills it in.
- When the stored bytes cannot be read back as the upload that was received (replaced, removed, or
  unreadable after bounded retries), nothing is saved: 422 ``upload_checksum_failed`` and the bytes
  are removed.

Each test runs on GCS with a native MD5, GCS without one, and S3 (whose browser uploads are always
multipart). Small objects are read inline at completion; larger ones by the background job, so the
tests lower the inline bound to exercise both.
"""

from __future__ import annotations

import hashlib

import pytest
import pytest_asyncio
from unittest.mock import patch

from app.models.lab_document import LabDocument
from app.models.upload_checkpoint import UploadCheckpoint
from tests.support.document_uploads import GcsSessionStore, browser_send_parts
from tests.test_lab_document_uploads import (
    BASE,
    WORKING,
    _auth,
    _bytes,
    _checkpoint,
    _complete,
    _file_new,
    _file_version,
    _initiate,
    _versions,
    working_bucket,  # noqa: F401 - fixture
)

SERVICE = "app.services.lab_document_upload_service"
PROVIDERS = ["gcs_native", "gcs_no_native", "s3"]


@pytest_asyncio.fixture(params=PROVIDERS)
async def store(request, working_bucket, mode_adapter_factory, monkeypatch):  # noqa: F811
    """(provider name, adapter, browser) where browser(init_body, data) sends the bytes and returns
    the completion body the page would send."""
    if request.param.startswith("gcs"):
        adapter = GcsSessionStore(WORKING)
        adapter.reports_md5 = request.param == "gcs_native"

        async def send_chunks(client, token, init, data):
            adapter.send_file(init["upload"]["url"], data)
            return None

        with patch("app.adapters.registry.get_storage_adapter", return_value=adapter):
            yield request.param, adapter, send_chunks
        return

    from app.adapters.storage.s3 import S3StorageProvider
    from app.settings_contract import ComputeMode
    from tests.support.fake_s3 import FakeS3

    adapter = mode_adapter_factory(S3StorageProvider, org_slug="t", mode=ComputeMode.KUBERNETES)
    adapter._region = "us-east-1"
    fake = FakeS3(versioning=True)

    async def creds():
        return None

    monkeypatch.setattr(adapter, "_get_credentials", creds)
    monkeypatch.setattr(adapter, "_get_s3_client", lambda credentials=None: fake)
    adapter.fake = fake

    async def send(client, token, init, data):
        part_size = init["upload"]["part_size"]
        numbers = list(range(1, max(1, -(-len(data) // part_size)) + 1))
        signed = await client.post(
            f"{BASE}/documents/uploads/{init['upload_token']}/parts",
            json={"part_numbers": numbers},
            headers=_auth(token),
        )
        assert signed.status_code == 200, signed.text
        return browser_send_parts(fake, signed.json()["urls"], data, part_size)

    with patch("app.adapters.registry.get_storage_adapter", return_value=adapter):
        yield request.param, adapter, send


def _needs_read(provider: str) -> bool:
    return provider != "gcs_native"


async def _send(client, token, store, data):
    _provider, _adapter, send = store
    init = await _initiate(client, token, len(data))
    assert init.status_code == 200, init.text
    body = init.json()
    parts = await send(client, token, body, data)
    return body["upload_token"], parts


async def _status(client, token, upload_token):
    resp = await client.get(f"{BASE}/documents/uploads/{upload_token}", headers=_auth(token))
    assert resp.status_code == 200, resp.text
    return resp.json()


async def _run_digests():
    from app import database
    from app.services.lab_document_upload_service import LabDocumentUploadService

    return await LabDocumentUploadService.record_due_digests(database.async_session_factory)


async def _ready(client, token, store, data):
    """Upload and complete until bioAF reports the checksum verified (running the background job
    when completion says it is still verifying). Returns the token."""
    upload_token, parts = await _send(client, token, store, data)
    for _ in range(3):
        done = await _complete(client, token, upload_token, parts)
        if done.status_code == 200:
            assert done.json()["checksum"] == "verified"
            return upload_token
        assert done.status_code == 409 and done.json()["code"] == "upload_verifying", done.text
        await _run_digests()
    raise AssertionError("the checksum was never verified")


# ---------------------------------------------------------------------------
# Readiness: completion and filing answer the same way on every provider
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_small_upload_is_ready_at_completion_with_its_md5_on_every_provider(
    client, admin_token, session, store
):
    data = _bytes(5 * 1024 * 1024 + 11)
    upload_token, parts = await _send(client, admin_token, store, data)
    done = await _complete(client, admin_token, upload_token, parts)
    assert done.status_code == 200, done.text
    assert (done.json()["stage"], done.json()["checksum"]) == ("received", "verified")
    assert done.json()["md5"] == hashlib.md5(data).hexdigest()


@pytest.mark.asyncio
async def test_a_large_upload_is_verifying_until_its_md5_is_read_and_nothing_is_saved_meanwhile(
    client, admin_token, session, store, monkeypatch
):
    provider, _adapter, _send_fn = store
    monkeypatch.setattr(f"{SERVICE}.INLINE_DIGEST_MAX_BYTES", 1024)
    data = _bytes(4096)
    upload_token, parts = await _send(client, admin_token, store, data)
    done = await _complete(client, admin_token, upload_token, parts)
    if not _needs_read(provider):
        assert done.status_code == 200, done.text
        return
    assert done.status_code == 409, done.text
    assert done.json()["code"] == "upload_verifying"
    status = await _status(client, admin_token, upload_token)
    assert (status["stage"], status["checksum"], status["md5"]) == ("received", "pending", None)

    early = await _file_new(client, admin_token, upload_token)
    assert early.status_code == 409, early.text
    assert early.json()["code"] == "upload_verifying"
    assert (await session.execute(LabDocument.__table__.select())).first() is None

    assert await _run_digests() == 1
    again = await _complete(client, admin_token, upload_token, parts)
    assert again.status_code == 200, again.text
    assert again.json()["checksum"] == "verified"
    filed = await _file_new(client, admin_token, upload_token)
    assert filed.status_code == 200, filed.text
    assert filed.json()["md5_checksum"] == hashlib.md5(data).hexdigest()


@pytest.mark.asyncio
async def test_a_new_document_is_saved_with_its_md5_on_every_provider(client, admin_token, session, store):
    data = _bytes(9 * 1024 * 1024)
    upload_token = await _ready(client, admin_token, store, data)
    filed = await _file_new(client, admin_token, upload_token)
    assert filed.status_code == 200, filed.text
    expected = hashlib.md5(data).hexdigest()
    assert filed.json()["md5_checksum"] == expected
    [version] = await _versions(session, filed.json()["id"])
    assert version.md5_checksum == expected
    # Nothing is left for a later job to fill in.
    assert (await _checkpoint(session, upload_token)).digest_due_at is None


@pytest.mark.asyncio
async def test_a_new_version_is_saved_with_its_md5_on_every_provider(client, admin_token, session, store, monkeypatch):
    monkeypatch.setattr(f"{SERVICE}.INLINE_DIGEST_MAX_BYTES", 1024)
    first = await _file_new(client, admin_token, await _ready(client, admin_token, store, _bytes(2048)))
    document_id = first.json()["id"]
    data = _bytes(6000)
    second = await _file_version(client, admin_token, document_id, await _ready(client, admin_token, store, data))
    assert second.status_code == 200, second.text
    expected = hashlib.md5(data).hexdigest()
    assert (second.json()["current_version"], second.json()["md5_checksum"]) == (2, expected)
    versions = await _versions(session, document_id)
    assert [v.md5_checksum for v in versions] == [hashlib.md5(_bytes(2048)).hexdigest(), expected]


@pytest.mark.asyncio
async def test_a_version_filed_before_its_md5_is_known_is_not_saved(client, admin_token, session, store, monkeypatch):
    provider, _adapter, _send_fn = store
    if not _needs_read(provider):
        pytest.skip("storage reports the MD5 on arrival")
    first = await _file_new(client, admin_token, await _ready(client, admin_token, store, _bytes(2048)))
    document_id = first.json()["id"]
    monkeypatch.setattr(f"{SERVICE}.INLINE_DIGEST_MAX_BYTES", 1024)
    upload_token, parts = await _send(client, admin_token, store, _bytes(6000))
    assert (await _complete(client, admin_token, upload_token, parts)).status_code == 409
    early = await _file_version(client, admin_token, document_id, upload_token)
    assert early.status_code == 409 and early.json()["code"] == "upload_verifying", early.text
    session.expire_all()
    assert (await session.get(LabDocument, document_id)).current_version == 1


# ---------------------------------------------------------------------------
# Retry and restart
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_failed_read_is_retried_and_the_upload_is_still_saved(client, admin_token, session, store, monkeypatch):
    provider, adapter, _send_fn = store
    if not _needs_read(provider):
        pytest.skip("storage reports the MD5 on arrival")
    monkeypatch.setattr(f"{SERVICE}.INLINE_DIGEST_MAX_BYTES", 1024)
    data = _bytes(4096)
    upload_token, parts = await _send(client, admin_token, store, data)
    assert (await _complete(client, admin_token, upload_token, parts)).status_code == 409

    original = adapter.stream_md5
    calls = {"n": 0}

    async def flaky(identity, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            raise ConnectionError("storage read dropped")
        return await original(identity, **kw)

    monkeypatch.setattr(adapter, "stream_md5", flaky)
    assert await _run_digests() == 0
    cp = await _checkpoint(session, upload_token)
    assert cp.stage == "received" and cp.digest_due_at is not None
    assert (await _status(client, admin_token, upload_token))["checksum"] == "pending"

    # The retry is due later; a restart (a fresh run of the job) picks it up once it is.
    cp.digest_due_at = cp.created_at
    await session.commit()
    assert await _run_digests() == 1
    assert (await _complete(client, admin_token, upload_token, parts)).json()["checksum"] == "verified"
    assert (await _file_new(client, admin_token, upload_token)).json()["md5_checksum"] == hashlib.md5(data).hexdigest()


@pytest.mark.asyncio
async def test_running_the_digest_job_again_changes_nothing(client, admin_token, session, store, monkeypatch):
    monkeypatch.setattr(f"{SERVICE}.INLINE_DIGEST_MAX_BYTES", 1024)
    upload_token = await _ready(client, admin_token, store, _bytes(4096))
    assert await _run_digests() == 0
    filed = await _file_new(client, admin_token, upload_token)
    assert filed.status_code == 200
    assert await _run_digests() == 0


# ---------------------------------------------------------------------------
# Checksum failure and cancellation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bytes_replaced_or_removed_before_they_are_read_are_never_saved(
    client, admin_token, session, store, monkeypatch
):
    provider, adapter, _send_fn = store
    if not _needs_read(provider):
        pytest.skip("storage reports the MD5 on arrival")
    monkeypatch.setattr(f"{SERVICE}.INLINE_DIGEST_MAX_BYTES", 1024)
    data = _bytes(4096)
    upload_token, parts = await _send(client, admin_token, store, data)
    assert (await _complete(client, admin_token, upload_token, parts)).status_code == 409
    cp = await _checkpoint(session, upload_token)
    if provider == "s3":
        # S3 reads the pinned version, so a newer write is not a change; removing that version is.
        bucket, key = cp.source_uri.removeprefix("s3://").split("/", 1)
        adapter.fake.delete_object(Bucket=bucket, Key=key, VersionId=cp.source_version.removeprefix("versionid:"))
    else:
        adapter.put(cp.source_uri, _bytes(4096)[::-1])

    await _run_digests()
    done = await _complete(client, admin_token, upload_token, parts)
    assert done.status_code == 422, done.text
    assert done.json()["code"] == "upload_checksum_failed"
    filed = await _file_new(client, admin_token, upload_token)
    assert filed.status_code == 422, filed.text
    assert filed.json()["code"] == "upload_checksum_failed"
    assert (await _status(client, admin_token, upload_token))["checksum"] == "failed"
    assert (await session.execute(LabDocument.__table__.select())).first() is None


@pytest.mark.asyncio
async def test_a_read_that_keeps_failing_ends_the_upload_without_saving_it(
    client, admin_token, session, store, monkeypatch
):
    provider, adapter, _send_fn = store
    if not _needs_read(provider):
        pytest.skip("storage reports the MD5 on arrival")
    from app.services import lab_document_upload_service as svc

    monkeypatch.setattr(f"{SERVICE}.INLINE_DIGEST_MAX_BYTES", 1024)
    upload_token, parts = await _send(client, admin_token, store, _bytes(4096))
    assert (await _complete(client, admin_token, upload_token, parts)).status_code == 409

    async def broken(identity, **kw):
        raise ConnectionError("storage read dropped")

    monkeypatch.setattr(adapter, "stream_md5", broken)
    for _ in range(svc.MAX_DIGEST_ATTEMPTS):
        cp = await _checkpoint(session, upload_token)
        if cp.digest_due_at is not None:
            cp.digest_due_at = cp.created_at
            await session.commit()
        await _run_digests()
    cp = await _checkpoint(session, upload_token)
    assert cp.stage in ("cancelling", "cancelled")
    assert cp.last_error_category == "checksum_failed"
    done = await _complete(client, admin_token, upload_token, parts)
    assert (done.status_code, done.json()["code"]) == (422, "upload_checksum_failed")


@pytest.mark.asyncio
async def test_cancelling_while_verifying_removes_the_bytes_and_the_job_leaves_it_alone(
    client, admin_token, session, store, monkeypatch
):
    provider, adapter, _send_fn = store
    if not _needs_read(provider):
        pytest.skip("storage reports the MD5 on arrival")
    monkeypatch.setattr(f"{SERVICE}.INLINE_DIGEST_MAX_BYTES", 1024)
    upload_token, parts = await _send(client, admin_token, store, _bytes(4096))
    assert (await _complete(client, admin_token, upload_token, parts)).status_code == 409
    cancelled = await client.post(
        f"{BASE}/documents/uploads/{upload_token}/cancel", json={"reason": "cancelled"}, headers=_auth(admin_token)
    )
    assert cancelled.status_code == 200, cancelled.text
    assert cancelled.json()["stage"] == "cancelled"
    assert await _run_digests() == 0
    cp = await _checkpoint(session, upload_token)
    assert cp.stage == "cancelled" and cp.source_streamed_md5 is None
    filed = await _file_new(client, admin_token, upload_token)
    assert filed.status_code in (409, 422), filed.text
    assert (await session.execute(LabDocument.__table__.select())).first() is None


@pytest.mark.asyncio
async def test_a_published_copy_whose_md5_disagrees_is_not_saved(client, admin_token, session, store, monkeypatch):
    provider, adapter, _send_fn = store
    upload_token = await _ready(client, admin_token, store, _bytes(4096))
    original = adapter.copy_create_only

    async def corrupting_copy(src, dst, **kwargs):
        published = await original(src, dst, **kwargs)
        return published.model_copy(update={"native_md5": "0" * 32})

    monkeypatch.setattr(adapter, "copy_create_only", corrupting_copy)
    filed = await _file_new(client, admin_token, upload_token)
    assert filed.status_code == 422, filed.text
    assert filed.json()["code"] == "upload_checksum_failed"
    assert (await session.execute(LabDocument.__table__.select())).first() is None


# ---------------------------------------------------------------------------
# URL import follows the same rule
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("reports_md5", [True, False])
@pytest.mark.asyncio
async def test_a_url_import_is_saved_with_its_md5_whether_or_not_storage_reports_one(
    client,
    admin_token,
    admin_user,
    session,
    working_bucket,  # noqa: F811
    reports_md5,
):
    from app import database
    from app.models.lab_document import LabDocumentUrlImport
    from app.services.lab_document_upload_service import LabDocumentUploadService

    adapter = GcsSessionStore(WORKING)
    adapter.reports_md5 = reports_md5
    data = b"%PDF-1.4 imported policy"
    row = LabDocumentUrlImport(
        organization_id=admin_user.organization_id,
        initiated_by_user_id=admin_user.id,
        url="https://files.example/policy.pdf",
        status="pending",
    )
    session.add(row)
    await session.commit()
    import_id = row.id

    async def fetch(url):
        return data, "policy.pdf", "application/pdf"

    with patch("app.adapters.registry.get_storage_adapter", return_value=adapter):
        await LabDocumentUploadService.run_url_import(
            database.async_session_factory, import_id=import_id, fetch_override=fetch
        )
    session.expire_all()
    row = await session.get(LabDocumentUrlImport, import_id, populate_existing=True)
    assert row.status == "complete", row.error_message
    doc_id = row.document_id
    doc = await session.get(LabDocument, doc_id)
    assert doc.md5_checksum == hashlib.md5(data).hexdigest()
    [version] = await _versions(session, doc_id)
    assert version.md5_checksum == hashlib.md5(data).hexdigest()
    cp = (
        await session.execute(UploadCheckpoint.__table__.select().where(UploadCheckpoint.document_id == doc_id))
    ).first()
    assert cp.digest_due_at is None


# ---------------------------------------------------------------------------
# The saved bytes are the verified bytes; retries keep their schedule; status tells the truth
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bytes_replaced_after_verification_are_never_saved_under_the_verified_md5(
    client, admin_token, session, store, monkeypatch
):
    provider, adapter, _send_fn = store
    # The published copy reports no MD5 of its own, so nothing downstream would notice a swap.
    monkeypatch.setattr("app.adapters.storage.s3._SINGLE_COPY_MAX", 1)
    data = _bytes(4096)
    upload_token = await _ready(client, admin_token, store, data)
    cp = await _checkpoint(session, upload_token)
    replacement = b"Z" * len(data)
    if provider == "s3":
        bucket, key = cp.source_uri.removeprefix("s3://").split("/", 1)
        adapter.fake.put_object(Bucket=bucket, Key=key, Body=replacement)
    else:
        adapter.put(cp.source_uri, replacement)

    filed = await _file_new(client, admin_token, upload_token)
    assert filed.status_code == 422, filed.text
    assert filed.json()["code"] == "upload_checksum_failed"
    assert (await session.execute(LabDocument.__table__.select())).first() is None
    assert (await _status(client, admin_token, upload_token))["checksum"] == "failed"


@pytest.mark.asyncio
async def test_confirming_again_does_not_read_before_the_scheduled_retry(
    client, admin_token, session, store, monkeypatch
):
    provider, adapter, _send_fn = store
    if not _needs_read(provider):
        pytest.skip("storage reports the MD5 on arrival")
    reads = {"n": 0}

    async def unavailable(identity, **kw):
        reads["n"] += 1
        raise ConnectionError("storage read dropped")

    monkeypatch.setattr(adapter, "stream_md5", unavailable)
    upload_token, parts = await _send(client, admin_token, store, _bytes(4096))
    for _ in range(3):
        done = await _complete(client, admin_token, upload_token, parts)
        assert (done.status_code, done.json()["code"]) == (409, "upload_verifying")
    assert reads["n"] == 1
    cp = await _checkpoint(session, upload_token)
    assert (cp.stage, cp.attempts) == ("received", 1)


@pytest.mark.asyncio
async def test_status_reports_failed_after_publication_refuses_a_mismatching_copy(
    client, admin_token, session, store, monkeypatch
):
    _provider, adapter, _send_fn = store
    upload_token = await _ready(client, admin_token, store, _bytes(4096))
    original = adapter.copy_create_only

    async def corrupting_copy(src, dst, **kwargs):
        published = await original(src, dst, **kwargs)
        return published.model_copy(update={"native_md5": "0" * 32})

    monkeypatch.setattr(adapter, "copy_create_only", corrupting_copy)
    assert (await _file_new(client, admin_token, upload_token)).status_code == 422
    status = await _status(client, admin_token, upload_token)
    assert (status["checksum"], status["md5"]) == ("failed", None)


# ---------------------------------------------------------------------------
# One reader at a time; a stale reader never undoes a verified result
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_completion_does_not_read_while_the_background_job_owns_the_read(
    client, admin_token, session, store, monkeypatch
):
    import asyncio

    provider, adapter, _send_fn = store
    if not _needs_read(provider):
        pytest.skip("storage reports the MD5 on arrival")
    monkeypatch.setattr(f"{SERVICE}.INLINE_DIGEST_MAX_BYTES", 1)
    upload_token, parts = await _send(client, admin_token, store, _bytes(4096))
    assert (await _complete(client, admin_token, upload_token, parts)).status_code == 409
    monkeypatch.setattr(f"{SERVICE}.INLINE_DIGEST_MAX_BYTES", 64 * 1024 * 1024)
    original = adapter.stream_md5
    reading, finish = asyncio.Event(), asyncio.Event()
    reads = {"n": 0}

    async def slow_read(identity, **kw):
        reads["n"] += 1
        reading.set()
        await finish.wait()
        return await original(identity, **kw)

    monkeypatch.setattr(adapter, "stream_md5", slow_read)
    job = asyncio.create_task(_run_digests())
    try:
        await asyncio.wait_for(reading.wait(), 5)
        meanwhile = await _complete(client, admin_token, upload_token, parts)
        assert (meanwhile.status_code, meanwhile.json()["code"]) == (409, "upload_verifying")
        assert reads["n"] == 1
        finish.set()
        assert await asyncio.wait_for(job, 5) == 1
    finally:
        finish.set()
        await asyncio.gather(job, return_exceptions=True)
    assert (await _complete(client, admin_token, upload_token, parts)).json()["checksum"] == "verified"


@pytest.mark.asyncio
async def test_a_stale_readers_last_failure_never_cancels_an_upload_another_reader_verified(
    client, admin_token, session, store, monkeypatch
):
    import asyncio

    from app import database
    from app.services import lab_document_upload_service as svc
    from app.services.lab_document_upload_service import LabDocumentUploadService

    provider, adapter, _send_fn = store
    if not _needs_read(provider):
        pytest.skip("storage reports the MD5 on arrival")
    monkeypatch.setattr(f"{SERVICE}.INLINE_DIGEST_MAX_BYTES", 1)
    data = _bytes(4096)
    upload_token, parts = await _send(client, admin_token, store, data)
    assert (await _complete(client, admin_token, upload_token, parts)).status_code == 409
    cp = await _checkpoint(session, upload_token)
    cp.attempts = svc.MAX_DIGEST_ATTEMPTS - 1  # the next claim is the last permitted attempt
    cp.digest_due_at = cp.created_at
    await session.commit()

    original = adapter.stream_md5
    stalled, fail_now = asyncio.Event(), asyncio.Event()
    calls = {"n": 0}

    async def first_stalls_then_fails(identity, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            stalled.set()
            await fail_now.wait()
            raise ConnectionError("late failure from a reader whose lease lapsed")
        return await original(identity, **kw)

    monkeypatch.setattr(adapter, "stream_md5", first_stalls_then_fails)
    stale = asyncio.create_task(
        LabDocumentUploadService._record_digest(database.async_session_factory, adapter, upload_token)
    )
    try:
        await asyncio.wait_for(stalled.wait(), 5)
        # The first reader's lease lapses (its process stalled); another reader takes over and verifies.
        cp = await _checkpoint(session, upload_token)
        cp.digest_due_at = cp.created_at
        await session.commit()
        assert await _run_digests() == 1
        fail_now.set()
        assert await asyncio.wait_for(stale, 5) == 0
    finally:
        fail_now.set()
        await asyncio.gather(stale, return_exceptions=True)
    status = await _status(client, admin_token, upload_token)
    assert (status["stage"], status["checksum"]) == ("received", "verified"), status
    filed = await _file_new(client, admin_token, upload_token)
    assert filed.status_code == 200, filed.text
    assert filed.json()["md5_checksum"] == hashlib.md5(data).hexdigest()
