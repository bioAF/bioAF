"""Lab Document uploads through provider sessions: the saved document holds exactly the bytes sent.

A browser uploads a document straight to storage through the same provider session protocol as
data files (a GCS resumable session or an S3 multipart upload). bioAF files the document only
after the provider has the whole object and its size matches the size the browser declared. A
transfer storage cut short (the simulated endpoint that answers 200 to the first 8 MiB of a
16 MiB file) is refused, and nothing is filed. Everything needed to finish an upload is in its
checkpoint, so a restart loses nothing.

Storage here is stateful: GCS sessions keep the bytes they receive, and S3 runs through the real
adapter against an in-memory S3, so the assertions are about the stored object.
"""

from __future__ import annotations

import hashlib

import pytest
import pytest_asyncio
from sqlalchemy import select, text
from unittest.mock import patch

from app.models.lab_document import LabDocument, LabDocumentVersion
from app.models.upload_checkpoint import UploadCheckpoint
from tests.support.document_uploads import GcsSessionStore, browser_send_parts

MIB = 1024 * 1024
BASE = "/api/lab-knowledge"
WORKING = "bioaf-working-test"


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


def _bytes(size: int) -> bytes:
    return bytes((i * 31 + 7) % 251 for i in range(size)) if size < 4096 else (b"bioAF-doc-" * (size // 10 + 1))[:size]


@pytest_asyncio.fixture
async def working_bucket(session):
    await session.execute(
        text(
            "INSERT INTO platform_config (key, value) VALUES ('working_bucket_name', :v) "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"
        ).bindparams(v=WORKING)
    )
    await session.commit()


@pytest.fixture
def gcs(working_bucket):
    store = GcsSessionStore(WORKING)
    with patch("app.adapters.registry.get_storage_adapter", return_value=store):
        yield store


@pytest_asyncio.fixture
async def s3(working_bucket, mode_adapter_factory, monkeypatch):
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
    with patch("app.adapters.registry.get_storage_adapter", return_value=adapter):
        yield adapter, fake


async def _initiate(client, token, size, *, name="sop.pdf", mime="application/pdf", contract=2, origin=None):
    body = {"file_name": name, "mime_type": mime, "size_bytes": size}
    if contract is not None:
        body["contract_version"] = contract
    headers = _auth(token)
    if origin:
        headers["origin"] = origin
    return await client.post(f"{BASE}/documents/upload-url", json=body, headers=headers)


async def _send_s3(client, token, fake, upload_token, data, part_size, *, numbers=None):
    count = max(1, -(-len(data) // part_size))
    numbers = numbers or list(range(1, count + 1))
    signed = await client.post(
        f"{BASE}/documents/uploads/{upload_token}/parts", json={"part_numbers": numbers}, headers=_auth(token)
    )
    assert signed.status_code == 200, signed.text
    return browser_send_parts(fake, signed.json()["urls"], data, part_size)


async def _complete(client, token, upload_token, parts=None):
    body = {"parts": parts} if parts is not None else {}
    return await client.post(f"{BASE}/documents/uploads/{upload_token}/complete", json=body, headers=_auth(token))


async def _file_new(client, token, upload_token, title="SOP"):
    return await client.post(
        f"{BASE}/documents", json={"upload_token": upload_token, "title": title, "tag_ids": []}, headers=_auth(token)
    )


async def _file_version(client, token, document_id, upload_token, note="v-next"):
    return await client.post(
        f"{BASE}/documents/{document_id}/versions",
        json={"upload_token": upload_token, "change_note": note},
        headers=_auth(token),
    )


async def _checkpoint(session, upload_id) -> UploadCheckpoint:
    session.expire_all()
    return await session.get(UploadCheckpoint, upload_id)


async def _upload_gcs(client, token, gcs, data, **kw):
    init = await _initiate(client, token, len(data), **kw)
    assert init.status_code == 200, init.text
    body = init.json()
    gcs.send_file(body["upload"]["url"], data)
    done = await _complete(client, token, body["upload_token"])
    assert done.status_code == 200, done.text
    return body["upload_token"]


async def _upload_s3(client, token, s3, data):
    _adapter, fake = s3
    init = await _initiate(client, token, len(data))
    assert init.status_code == 200, init.text
    body = init.json()
    parts = await _send_s3(client, token, fake, body["upload_token"], data, body["upload"]["part_size"])
    done = await _complete(client, token, body["upload_token"], parts)
    assert done.status_code == 200, done.text
    return body["upload_token"]


async def _versions(session, document_id):
    session.expire_all()
    rows = await session.execute(
        select(LabDocumentVersion)
        .where(LabDocumentVersion.document_id == document_id)
        .order_by(LabDocumentVersion.version_number)
    )
    return rows.scalars().all()


# ---------------------------------------------------------------------------
# Exact bytes on both providers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("size", [1, 5 * 1024, 8 * MIB, 16 * MIB + 3])
@pytest.mark.asyncio
async def test_gcs_document_is_filed_with_exactly_the_bytes_sent(client, admin_token, session, gcs, size):
    data = _bytes(size)
    upload_token = await _upload_gcs(client, admin_token, gcs, data)
    filed = await _file_new(client, admin_token, upload_token)
    assert filed.status_code == 200, filed.text
    doc = filed.json()
    [version] = await _versions(session, doc["id"])
    assert gcs.objects[version.storage_uri].data == data
    assert version.storage_uri == f"gs://{WORKING}/lab-knowledge/documents/{doc['id']}/v1/{upload_token}/sop.pdf"
    assert (doc["file_size_bytes"], doc["md5_checksum"]) == (size, hashlib.md5(data).hexdigest())


@pytest.mark.parametrize("size", [1, 5 * 1024, 8 * MIB, 16 * MIB + 3])
@pytest.mark.asyncio
async def test_s3_document_is_filed_with_exactly_the_bytes_sent(client, admin_token, session, s3, size):
    adapter, fake = s3
    data = _bytes(size)
    upload_token = await _upload_s3(client, admin_token, s3, data)
    filed = await _file_new(client, admin_token, upload_token)
    assert filed.status_code == 200, filed.text
    doc = filed.json()
    [version] = await _versions(session, doc["id"])
    bucket, key = adapter.parse_uri(version.storage_uri)
    assert fake.objects[(bucket, key)].data == data
    assert key == f"lab-knowledge/documents/{doc['id']}/v1/{upload_token}/sop.pdf"
    assert doc["file_size_bytes"] == size


# ---------------------------------------------------------------------------
# Truncation and incomplete transfers are never filed
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_16_mib_document_cannot_finish_with_an_8_mib_object(client, admin_token, session, gcs):
    data = _bytes(16 * MIB)
    init = (await _initiate(client, admin_token, len(data))).json()
    # The simulated permissive endpoint: 200 for the first chunk, only those bytes stored.
    assert gcs.permissive_put(init["upload"]["url"], data) == 200

    done = await _complete(client, admin_token, init["upload_token"])
    assert done.status_code == 422, done.text
    assert done.json()["code"] == "upload_incomplete"
    assert "8388608" not in done.text and "SESSION" not in done.text

    filed = await _file_new(client, admin_token, init["upload_token"])
    assert filed.status_code in (404, 409, 422), filed.text
    assert (await session.execute(select(LabDocument))).scalars().all() == []
    cp = await _checkpoint(session, init["upload_token"])
    assert cp.stage in ("cancelling", "cancelled")


@pytest.mark.asyncio
async def test_an_s3_manifest_missing_a_part_is_refused_and_not_filed(client, admin_token, session, s3):
    _adapter, fake = s3
    data = _bytes(16 * MIB)
    init = (await _initiate(client, admin_token, len(data))).json()
    part_size = init["upload"]["part_size"]
    parts = await _send_s3(client, admin_token, fake, init["upload_token"], data, part_size, numbers=[1])

    done = await _complete(client, admin_token, init["upload_token"], parts)
    assert done.status_code == 422, done.text
    assert done.json()["code"] == "upload_incomplete"
    assert (await session.execute(select(LabDocument))).scalars().all() == []


@pytest.mark.asyncio
async def test_completion_before_the_last_byte_says_not_finished(client, admin_token, session, gcs):
    data = _bytes(16 * MIB)
    init = (await _initiate(client, admin_token, len(data))).json()
    gcs.put_chunk(init["upload"]["url"], 0, data[: 8 * MIB], len(data))

    done = await _complete(client, admin_token, init["upload_token"])
    assert done.status_code == 409, done.text
    assert done.json()["code"] == "upload_not_finished"
    assert (await _checkpoint(session, init["upload_token"])).stage == "issued"


# ---------------------------------------------------------------------------
# Initiation contract
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("size", [0, -1])
@pytest.mark.asyncio
async def test_empty_or_negative_documents_are_refused_before_any_session(client, admin_token, gcs, size):
    resp = await _initiate(client, admin_token, size)
    assert resp.status_code == 422, resp.text
    assert gcs.begun == []


@pytest.mark.asyncio
async def test_the_current_contract_requires_a_declared_size(client, admin_token, gcs):
    resp = await client.post(
        f"{BASE}/documents/upload-url",
        json={"file_name": "sop.pdf", "contract_version": 2},
        headers=_auth(admin_token),
    )
    assert resp.status_code == 422, resp.text
    assert gcs.begun == []


@pytest.mark.asyncio
async def test_gcs_session_is_typed_and_scoped_to_the_request_origin(client, admin_token, session, gcs):
    resp = await _initiate(client, admin_token, 2048, origin="https://lab.example")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["upload"]["protocol"] == "gcs_resumable"
    assert body["upload"]["url"] == body["signed_url"]
    [begun] = gcs.begun
    assert (begun["origin"], begun["content_type"], begun["size_bytes"]) == (
        "https://lab.example",
        "application/pdf",
        2048,
    )
    cp = await _checkpoint(session, body["upload_token"])
    assert (cp.purpose, cp.kind, cp.stage, cp.session_protocol) == (
        "lab_document",
        "session",
        "issued",
        "gcs_resumable",
    )
    assert (cp.expected_size, cp.mime_type, cp.filename) == (2048, "application/pdf", "sop.pdf")


@pytest.mark.asyncio
async def test_s3_session_is_a_typed_multipart_descriptor_that_hides_the_handle(client, admin_token, session, s3):
    resp = await _initiate(client, admin_token, 20 * MIB)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["upload"]["protocol"] == "s3_multipart"
    assert body["upload"]["url"] is None and body["signed_url"] is None
    assert body["upload"]["part_size"] >= 8 * MIB
    cp = await _checkpoint(session, body["upload_token"])
    assert cp.session_handle and cp.session_handle not in resp.text


@pytest.mark.asyncio
async def test_a_legacy_client_keeps_its_gcs_session(client, admin_token, gcs):
    resp = await _initiate(client, admin_token, 2048, contract=None)
    assert resp.status_code == 200, resp.text
    assert resp.json()["signed_url"].startswith("https://storage.googleapis.test/upload")


@pytest.mark.asyncio
async def test_a_legacy_client_on_s3_is_refused_and_given_no_grant(client, admin_token, session, s3):
    _adapter, fake = s3
    resp = await _initiate(client, admin_token, 2048, contract=None)
    assert resp.status_code == 409, resp.text
    assert resp.json()["code"] == "client_upgrade_required"
    assert "Reload" in resp.json()["detail"]
    assert fake.uploads == {}  # the multipart upload was aborted, never handed out
    rows = (await session.execute(select(UploadCheckpoint))).scalars().all()
    assert [r.stage for r in rows] in ([], ["failed"], ["cancelled"])


# ---------------------------------------------------------------------------
# Filing: idempotent, recoverable, bound once
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_filing_the_same_upload_twice_returns_the_same_document(client, admin_token, session, gcs):
    upload_token = await _upload_gcs(client, admin_token, gcs, _bytes(4096))
    first = await _file_new(client, admin_token, upload_token)
    second = await _file_new(client, admin_token, upload_token)
    assert first.status_code == second.status_code == 200, second.text
    assert first.json()["id"] == second.json()["id"]
    assert len((await session.execute(select(LabDocument))).scalars().all()) == 1


@pytest.mark.asyncio
async def test_a_filed_upload_cannot_be_filed_again_as_another_document_or_version(client, admin_token, session, gcs):
    upload_token = await _upload_gcs(client, admin_token, gcs, _bytes(4096))
    doc = (await _file_new(client, admin_token, upload_token)).json()
    other = (await _file_new(client, admin_token, await _upload_gcs(client, admin_token, gcs, _bytes(10)))).json()

    reused = await _file_version(client, admin_token, other["id"], upload_token)
    assert reused.status_code == 409, reused.text
    assert len(await _versions(session, other["id"])) == 1
    assert len(await _versions(session, doc["id"])) == 1


@pytest.mark.asyncio
async def test_a_version_upload_is_filed_with_its_bytes_and_keeps_the_previous_version(
    client, admin_token, session, gcs
):
    v1 = _bytes(4096)
    v2 = _bytes(9 * MIB)
    doc = (await _file_new(client, admin_token, await _upload_gcs(client, admin_token, gcs, v1))).json()
    filed = await _file_version(client, admin_token, doc["id"], await _upload_gcs(client, admin_token, gcs, v2))
    assert filed.status_code == 200, filed.text
    assert filed.json()["current_version"] == 2
    first, second = await _versions(session, doc["id"])
    assert gcs.objects[first.storage_uri].data == v1
    assert gcs.objects[second.storage_uri].data == v2
    # Filing the same version upload again changes nothing.
    again = await _file_version(client, admin_token, doc["id"], await _checkpoint_for(session, doc["id"], 2))
    assert again.status_code == 200 and again.json()["current_version"] == 2
    assert len(await _versions(session, doc["id"])) == 2


async def _checkpoint_for(session, document_id: int, version_number: int) -> str:
    session.expire_all()
    return (
        await session.execute(
            select(UploadCheckpoint.id).where(
                UploadCheckpoint.document_id == document_id,
                UploadCheckpoint.document_version == version_number,
            )
        )
    ).scalar_one()


@pytest.mark.asyncio
async def test_two_version_uploads_to_one_document_are_both_kept(client, admin_token, session, gcs):
    doc = (await _file_new(client, admin_token, await _upload_gcs(client, admin_token, gcs, _bytes(10)))).json()
    a = await _upload_gcs(client, admin_token, gcs, _bytes(20))
    b = await _upload_gcs(client, admin_token, gcs, _bytes(30))
    assert (await _file_version(client, admin_token, doc["id"], a)).status_code == 200
    assert (await _file_version(client, admin_token, doc["id"], b)).status_code == 200
    versions = await _versions(session, doc["id"])
    assert [v.version_number for v in versions] == [1, 2, 3]
    assert [len(gcs.objects[v.storage_uri].data) for v in versions] == [10, 20, 30]


@pytest.mark.asyncio
async def test_filing_needs_nothing_from_process_memory(client, admin_token, session, gcs):
    """Everything filing needs is in the checkpoint: a restart between upload and filing loses nothing."""
    from app.services import lab_document_upload_service as module

    upload_token = await _upload_gcs(client, admin_token, gcs, _bytes(4096))
    for name in [n for n, v in vars(module).items() if isinstance(v, dict) and not n.startswith("__")]:
        getattr(module, name).clear()
    filed = await _file_new(client, admin_token, upload_token)
    assert filed.status_code == 200, filed.text


@pytest.mark.asyncio
async def test_a_legacy_gcs_client_that_skips_completion_is_still_filed(client, admin_token, session, gcs):
    data = _bytes(4096)
    init = (await _initiate(client, admin_token, len(data), contract=None)).json()
    gcs.send_file(init["signed_url"], data)
    filed = await _file_new(client, admin_token, init["upload_token"])
    assert filed.status_code == 200, filed.text
    [version] = await _versions(session, filed.json()["id"])
    assert gcs.objects[version.storage_uri].data == data


@pytest.mark.asyncio
async def test_a_lost_copy_reply_is_recovered_without_a_second_copy(client, admin_token, session, gcs):
    data = _bytes(4096)
    upload_token = await _upload_gcs(client, admin_token, gcs, data)
    _lose_reply_once(gcs, "copy_create_only")
    with pytest.raises(RuntimeError):
        await _file_new(client, admin_token, upload_token)

    filed = await _file_new(client, admin_token, upload_token)
    assert filed.status_code == 200, filed.text
    [version] = await _versions(session, filed.json()["id"])
    assert gcs.objects[version.storage_uri].data == data
    assert len((await session.execute(select(LabDocument))).scalars().all()) == 1
    assert [uri for uri in gcs.objects if f"/{upload_token}/" in uri] == [version.storage_uri]


@pytest.mark.asyncio
async def test_an_s3_multipart_document_gets_its_md5_streamed_from_the_stored_version(
    client, admin_token, session, s3, monkeypatch
):
    from app import database

    # Above S3's single-copy limit (5 GiB live) the published copy is multipart and has no MD5.
    monkeypatch.setattr("app.adapters.storage.s3._SINGLE_COPY_MAX", MIB)
    from app.services.lab_document_upload_service import LabDocumentUploadService

    data = _bytes(16 * MIB + 3)
    filed = await _file_new(client, admin_token, await _upload_s3(client, admin_token, s3, data))
    assert filed.status_code == 200, filed.text
    assert filed.json()["md5_checksum"] is None  # a multipart object has no native MD5

    recorded = await LabDocumentUploadService.record_due_digests(database.async_session_factory)
    assert recorded == 1
    [version] = await _versions(session, filed.json()["id"])
    assert version.md5_checksum == hashlib.md5(data).hexdigest()
    doc = await session.get(LabDocument, filed.json()["id"])
    assert doc.md5_checksum == hashlib.md5(data).hexdigest()
    assert await LabDocumentUploadService.record_due_digests(database.async_session_factory) == 0


# ---------------------------------------------------------------------------
# Ownership and purpose
# ---------------------------------------------------------------------------


async def _second_admin(session, admin_user, *, same_org=True):
    from app.models.organization import Organization
    from app.models.user import User
    from app.services.auth_service import AuthService
    from app.services.bootstrap_roles import seed_builtin_roles

    org_id = admin_user.organization_id
    role_id = admin_user.role_id
    if not same_org:
        org = Organization(name="Other Org", setup_complete=True)
        session.add(org)
        await session.flush()
        org_id = org.id
        role_id = (await seed_builtin_roles(session, org.id))["admin"]
    user = User(
        email=f"second-{org_id}@test.com",
        password_hash=AuthService.hash_password("testpassword123"),
        role_id=role_id,
        organization_id=org_id,
        status="active",
    )
    session.add(user)
    await session.commit()
    return AuthService.create_token(user.id, user.email, role_id, org_id, role_name="admin")


@pytest.mark.parametrize("same_org", [True, False])
@pytest.mark.asyncio
async def test_another_user_cannot_use_someone_elses_upload(client, admin_token, admin_user, session, s3, same_org):
    _adapter, fake = s3
    data = _bytes(4096)
    init = (await _initiate(client, admin_token, len(data))).json()
    other = await _second_admin(session, admin_user, same_org=same_org)

    signed = await client.post(
        f"{BASE}/documents/uploads/{init['upload_token']}/parts", json={"part_numbers": [1]}, headers=_auth(other)
    )
    assert signed.status_code == 404
    assert (await _complete(client, other, init["upload_token"], [])).status_code == 404
    cancel = await client.post(f"{BASE}/documents/uploads/{init['upload_token']}/cancel", json={}, headers=_auth(other))
    assert cancel.status_code == 404
    status = await client.get(f"{BASE}/documents/uploads/{init['upload_token']}", headers=_auth(other))
    assert status.status_code == 404

    parts = await _send_s3(client, admin_token, fake, init["upload_token"], data, init["upload"]["part_size"])
    assert (await _complete(client, admin_token, init["upload_token"], parts)).status_code == 200
    assert (await _file_new(client, other, init["upload_token"])).status_code in (404, 422)
    assert (await session.execute(select(LabDocument))).scalars().all() == []


@pytest.mark.asyncio
async def test_file_upload_routes_refuse_a_document_upload(client, admin_token, session, s3):
    init = (await _initiate(client, admin_token, 4096)).json()
    token = init["upload_token"]
    parts = await client.post(
        f"/api/files/uploads/{token}/parts", json={"part_numbers": [1]}, headers=_auth(admin_token)
    )
    assert parts.status_code == 404
    complete = await client.post(
        "/api/files/upload/complete", json={"upload_id": token, "parts": []}, headers=_auth(admin_token)
    )
    assert complete.status_code in (400, 404), complete.text
    cancel = await client.post(f"/api/files/uploads/{token}/cancel", json={}, headers=_auth(admin_token))
    assert cancel.status_code == 404
    assert (await _checkpoint(session, token)).stage == "issued"


@pytest.mark.asyncio
async def test_document_routes_refuse_a_data_file_upload(client, admin_token, session, s3):
    from app.models.component import PlatformConfig

    session.add(PlatformConfig(key="ingest_bucket_name", value="bioaf-ingest-test"))
    await session.commit()
    resp = await client.post(
        "/api/files/upload/initiate",
        json={"filename": "a.fastq.gz", "expected_size_bytes": 4},
        headers=_auth(admin_token),
    )
    assert resp.status_code == 200, resp.text
    file_upload = resp.json()["upload_id"]
    signed = await client.post(
        f"{BASE}/documents/uploads/{file_upload}/parts", json={"part_numbers": [1]}, headers=_auth(admin_token)
    )
    assert signed.status_code == 404
    assert (await _complete(client, admin_token, file_upload, [])).status_code == 404
    assert (await _file_new(client, admin_token, file_upload)).status_code in (404, 422)


@pytest.mark.asyncio
async def test_parts_are_refused_once_the_upload_is_finished_or_cancelled(client, admin_token, session, s3):
    _adapter, fake = s3
    data = _bytes(4096)
    init = (await _initiate(client, admin_token, len(data))).json()
    parts = await _send_s3(client, admin_token, fake, init["upload_token"], data, init["upload"]["part_size"])
    assert (await _complete(client, admin_token, init["upload_token"], parts)).status_code == 200
    again = await client.post(
        f"{BASE}/documents/uploads/{init['upload_token']}/parts", json={"part_numbers": [1]}, headers=_auth(admin_token)
    )
    assert again.status_code == 409


# ---------------------------------------------------------------------------
# Cancellation and status
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_cancelled_document_upload_is_never_filed_and_its_bytes_are_removed(client, admin_token, session, gcs):
    from app import database
    from app.services.upload_settlement import reconcile_due

    data = _bytes(4096)
    upload_token = await _upload_gcs(client, admin_token, gcs, data)
    staged = (await _checkpoint(session, upload_token)).source_uri
    assert staged in gcs.objects

    cancel = await client.post(
        f"{BASE}/documents/uploads/{upload_token}/cancel", json={"reason": "cancelled"}, headers=_auth(admin_token)
    )
    assert cancel.status_code == 200, cancel.text
    assert (await _file_new(client, admin_token, upload_token)).status_code in (404, 409, 422)
    await reconcile_due(database.async_session_factory)
    assert (await _checkpoint(session, upload_token)).stage == "cancelled"
    assert staged not in gcs.objects
    assert (await session.execute(select(LabDocument))).scalars().all() == []


@pytest.mark.asyncio
async def test_status_reports_transfer_then_filing_without_the_session(client, admin_token, session, gcs):
    data = _bytes(4096)
    init = (await _initiate(client, admin_token, len(data))).json()
    token = init["upload_token"]

    async def status():
        resp = await client.get(f"{BASE}/documents/uploads/{token}", headers=_auth(admin_token))
        assert resp.status_code == 200, resp.text
        assert "SESSION" not in resp.text
        return resp.json()

    assert (await status())["stage"] == "issued"
    gcs.send_file(init["upload"]["url"], data)
    assert (await _complete(client, admin_token, token)).status_code == 200
    assert (await status())["stage"] == "received"
    doc = (await _file_new(client, admin_token, token)).json()
    final = await status()
    assert (final["stage"], final["document_id"], final["document_version"]) == ("filed", doc["id"], 1)


# ---------------------------------------------------------------------------
# Uploads the previous release started (in flight across the upgrade)
# ---------------------------------------------------------------------------


async def _legacy_checkpoint(session, admin_user, *, kind, handle, uri):
    """What the previous release recorded: no declared size or type, filing data only in memory."""
    from app.services.upload_service import _new_checkpoint

    token = "legacy-" + kind
    await _new_checkpoint(
        id=token,
        organization_id=admin_user.organization_id,
        user_id=admin_user.id,
        purpose="lab_document",
        kind=kind,
        stage="issued",
        filename="sop.pdf",
        source_uri=uri,
        session_protocol="gcs_resumable" if kind == "session" else None,
        session_handle=handle,
    )
    return token


@pytest.mark.asyncio
async def test_a_gcs_upload_started_before_the_upgrade_is_still_filed(client, admin_token, admin_user, session, gcs):
    data = _bytes(4096)
    grant = await gcs.begin_upload_session(f"gs://{WORKING}/lab-knowledge/documents/uploads/legacy-session/sop.pdf")
    token = await _legacy_checkpoint(session, admin_user, kind="session", handle=grant.handle, uri=gcs.begun[0]["uri"])
    gcs.send_file(grant.url, data)

    filed = await _file_new(client, admin_token, token)
    assert filed.status_code == 200, filed.text
    body = filed.json()
    assert (body["file_size_bytes"], body["md5_checksum"]) == (len(data), hashlib.md5(data).hexdigest())
    assert body["mime_type"] is None  # never recorded by the previous release; not invented


@pytest.mark.asyncio
async def test_a_presigned_s3_upload_from_before_the_upgrade_is_never_filed(
    client, admin_token, admin_user, session, s3
):
    adapter, fake = s3
    uri = adapter.build_uri(WORKING, "lab-knowledge/documents/uploads/legacy-signed/sop.pdf")
    token = await _legacy_checkpoint(session, admin_user, kind="signed", handle=None, uri=uri)
    fake.put(WORKING, "lab-knowledge/documents/uploads/legacy-signed/sop.pdf", _bytes(8 * MIB))

    filed = await _file_new(client, admin_token, token)
    assert filed.status_code == 409, filed.text
    assert "Upload the document again" in filed.json()["detail"]
    assert (await session.execute(select(LabDocument))).scalars().all() == []


# ---------------------------------------------------------------------------
# Review findings: ownership, admission, checksum races, cancellation, scheduling
# ---------------------------------------------------------------------------


def _lose_reply_once(store, op):
    """The operation succeeds in storage, then its reply is lost (raised) once."""
    state = {"left": 1}

    def hook(*_args):
        if state["left"]:
            state["left"] -= 1
            raise RuntimeError("connection reset after the storage call")

    store.after[op] = hook


@pytest.mark.asyncio
async def test_recovery_never_adopts_another_uploads_version(client, admin_token, session, gcs):
    doc = (await _file_new(client, admin_token, await _upload_gcs(client, admin_token, gcs, _bytes(10)))).json()
    a_bytes, b_bytes = _bytes(20), _bytes(30)
    a = await _upload_gcs(client, admin_token, gcs, a_bytes)
    b = await _upload_gcs(client, admin_token, gcs, b_bytes)

    # A's bytes are published for v2, then its request fails before the version is saved.
    _lose_reply_once(gcs, "delete_if_unchanged")
    with pytest.raises(RuntimeError):
        await _file_version(client, admin_token, doc["id"], a)
    # B then saves v2.
    assert (await _file_version(client, admin_token, doc["id"], b)).status_code == 200
    # A's retry becomes v3 and never takes B's object.
    assert (await _file_version(client, admin_token, doc["id"], a)).status_code == 200

    versions = await _versions(session, doc["id"])
    assert [v.version_number for v in versions] == [1, 2, 3]
    assert gcs.objects[versions[1].storage_uri].data == b_bytes
    assert gcs.objects[versions[2].storage_uri].data == a_bytes
    assert versions[1].storage_uri != versions[2].storage_uri


@pytest.mark.asyncio
async def test_filing_is_refused_while_storage_writes_are_paused(client, admin_token, session, gcs):
    from app.services import storage_write_admission

    upload_token = await _upload_gcs(client, admin_token, gcs, _bytes(4096))
    staged = (await _checkpoint(session, upload_token)).source_uri
    await storage_write_admission.pause_writes(session, None)
    await session.commit()
    before = dict(gcs.objects)

    filed = await _file_new(client, admin_token, upload_token)
    assert filed.status_code == 409, filed.text
    assert filed.json()["code"] in ("storage_writes_paused", "uploads_paused")
    assert (await session.execute(select(LabDocument))).scalars().all() == []
    assert gcs.objects.keys() == before.keys() and staged in gcs.objects
    assert (await _checkpoint(session, upload_token)).stage == "received"


@pytest.mark.asyncio
async def test_an_old_versions_digest_never_lands_on_the_current_version(client, admin_token, session, s3, monkeypatch):
    from app import database

    monkeypatch.setattr("app.adapters.storage.s3._SINGLE_COPY_MAX", MIB)
    from app.services.lab_document_upload_service import LabDocumentUploadService

    adapter, _fake = s3
    v1 = _bytes(16 * MIB + 1)
    doc = (await _file_new(client, admin_token, await _upload_s3(client, admin_token, s3, v1))).json()
    v2_token = await _upload_s3(client, admin_token, s3, _bytes(9 * MIB))
    original = adapter.stream_md5

    async def stream_while_v2_is_saved(identity, **kw):
        digest = await original(identity, **kw)
        # v2 is saved while v1's digest is being read.
        assert (await _file_version(client, admin_token, doc["id"], v2_token)).status_code == 200
        return digest

    adapter.stream_md5 = stream_while_v2_is_saved
    await LabDocumentUploadService.record_due_digests(database.async_session_factory)
    adapter.stream_md5 = original

    first, second = await _versions(session, doc["id"])
    assert first.md5_checksum == hashlib.md5(v1).hexdigest()
    current = await session.get(LabDocument, doc["id"])
    assert current.current_version == 2
    assert current.md5_checksum != hashlib.md5(v1).hexdigest()


@pytest.mark.asyncio
async def test_cancelling_after_a_failed_filing_removes_every_copy_it_owns(client, admin_token, session, gcs):
    from app import database
    from app.services.upload_settlement import reconcile_due

    upload_token = await _upload_gcs(client, admin_token, gcs, _bytes(4096))
    _lose_reply_once(gcs, "delete_if_unchanged")
    with pytest.raises(RuntimeError):
        await _file_new(client, admin_token, upload_token)
    owned = [uri for uri in gcs.objects if f"/{upload_token}/" in uri]
    assert owned  # the staged bytes and the copy the failed filing published

    cancel = await client.post(f"{BASE}/documents/uploads/{upload_token}/cancel", json={}, headers=_auth(admin_token))
    assert cancel.status_code == 200, cancel.text
    await reconcile_due(database.async_session_factory)
    assert (await _checkpoint(session, upload_token)).stage == "cancelled"
    assert [uri for uri in gcs.objects if f"/{upload_token}/" in uri] == []


def test_document_digests_run_on_their_own_schedule_not_in_upload_settlement():
    import inspect

    from app.tasks import jobs

    by_role = {job.role: job for job in jobs.PERIODIC_JOBS}
    assert (by_role["lab-document-digests"].first_delay, by_role["lab-document-digests"].interval) == (60, 60)
    assert "record_due_digests" not in inspect.getsource(jobs._upload_session_reconcile)


@pytest.mark.asyncio
async def test_a_second_failed_filing_keeps_the_surviving_copy_findable(client, admin_token, session, gcs):
    data = _bytes(4096)
    upload_token = await _upload_gcs(client, admin_token, gcs, data)
    # First attempt: published, staging removed, then the reply is lost.
    _lose_reply_once(gcs, "delete_if_unchanged")
    with pytest.raises(RuntimeError):
        await _file_new(client, admin_token, upload_token)
    cp = await _checkpoint(session, upload_token)
    only_copy = cp.planned_destination
    assert cp.source_uri not in gcs.objects and gcs.objects[only_copy].data == data

    # Second attempt: the copy to its new destination fails before anything is written.
    gcs.fail("copy_create_only", exc=RuntimeError("transport failure before the copy"))
    with pytest.raises(RuntimeError):
        await _file_new(client, admin_token, upload_token)
    assert gcs.objects[only_copy].data == data

    retried = await _file_new(client, admin_token, upload_token)
    assert retried.status_code == 200, retried.text
    [version] = await _versions(session, retried.json()["id"])
    assert gcs.objects[version.storage_uri].data == data
    assert [uri for uri in gcs.objects if f"/{upload_token}/" in uri] == [version.storage_uri]


@pytest.mark.asyncio
async def test_an_s3_version_records_the_digest_its_published_copy_reports(client, admin_token, session, s3):
    from app import database
    from app.services.lab_document_upload_service import LabDocumentUploadService

    adapter, _fake = s3
    data = _bytes(5 * 1024)  # one multipart part: the staged object has no MD5, the published copy does
    filed = await _file_new(client, admin_token, await _upload_s3(client, admin_token, s3, data))
    assert filed.status_code == 200, filed.text
    [version] = await _versions(session, filed.json()["id"])
    assert (await adapter.object_identity(version.storage_uri)).native_md5 == hashlib.md5(data).hexdigest()

    await LabDocumentUploadService.record_due_digests(database.async_session_factory)
    [version] = await _versions(session, filed.json()["id"])
    assert version.md5_checksum == hashlib.md5(data).hexdigest()
    assert (await session.get(LabDocument, filed.json()["id"])).md5_checksum == hashlib.md5(data).hexdigest()


@pytest.mark.asyncio
async def test_cancel_after_repeated_failed_filings_removes_every_published_copy(client, admin_token, session, gcs):
    """Every place a copy may have been published stays tracked until cleanup confirms it is gone."""
    upload_token = await _upload_gcs(client, admin_token, gcs, _bytes(4096))
    # First attempt: the copy is written, its reply is lost before the staged bytes are removed.
    _lose_reply_once(gcs, "copy_create_only")
    with pytest.raises(RuntimeError):
        await _file_new(client, admin_token, upload_token)
    first_copy = (await _checkpoint(session, upload_token)).planned_destination
    assert first_copy in gcs.objects
    # Second attempt (a new document, so a new destination) fails before anything is written.
    gcs.fail("copy_create_only", exc=RuntimeError("transport failure before the copy"))
    with pytest.raises(RuntimeError):
        await _file_new(client, admin_token, upload_token)

    cancel = await client.post(f"{BASE}/documents/uploads/{upload_token}/cancel", json={}, headers=_auth(admin_token))
    assert cancel.status_code == 200, cancel.text
    assert cancel.json()["stage"] == "cancelled"
    assert [uri for uri in gcs.objects if f"/{upload_token}/" in uri] == []


@pytest.mark.asyncio
async def test_a_filing_after_repeated_failures_leaves_only_the_saved_copy(client, admin_token, session, gcs):
    data = _bytes(4096)
    upload_token = await _upload_gcs(client, admin_token, gcs, data)
    _lose_reply_once(gcs, "copy_create_only")
    with pytest.raises(RuntimeError):
        await _file_new(client, admin_token, upload_token)
    gcs.fail("copy_create_only", exc=RuntimeError("transport failure before the copy"))
    with pytest.raises(RuntimeError):
        await _file_new(client, admin_token, upload_token)

    filed = await _file_new(client, admin_token, upload_token)
    assert filed.status_code == 200, filed.text
    [version] = await _versions(session, filed.json()["id"])
    assert gcs.objects[version.storage_uri].data == data
    assert [uri for uri in gcs.objects if f"/{upload_token}/" in uri] == [version.storage_uri]
