"""Reference Dataset browser uploads through provider sessions, the same contract on every cloud.

Each declared file gets its own purpose-bound upload (GCS resumable session or S3 multipart parts),
recorded before any byte may arrive. A file is confirmed only when storage holds exactly the declared
bytes and bioAF knows the MD5 of exactly the stored version: storage's own trustworthy MD5, or a
read of the pinned version (inline when small, otherwise by the upload-digests job, answering
``upload_verifying`` meanwhile). The dataset becomes active (or pending approval) once, only after
every file is verified. Each test runs on GCS with and without a native MD5, and on the real S3
adapter over FakeS3.
"""

from __future__ import annotations

import hashlib

import pytest
import pytest_asyncio
from sqlalchemy import select

from app.models.reference_dataset import ReferenceDataset, ReferenceDatasetFile
from app.models.upload_checkpoint import UploadCheckpoint
from tests.support.reference_transfers import (
    BASE,
    PROVIDERS,
    auth,
    configure_refs_bucket,
    data_of,
    provider,
    run_digests,
    settle_all,
)


@pytest_asyncio.fixture
async def other_org_token(session):
    from app.models.organization import Organization
    from app.models.user import User
    from app.services.auth_service import AuthService
    from app.services.bootstrap_roles import seed_builtin_roles

    org = Organization(name="Other Org References", setup_complete=True)
    session.add(org)
    await session.flush()
    role_map = await seed_builtin_roles(session, org.id)
    user = User(
        email="other-refs@other.com",
        password_hash=AuthService.hash_password("otherpass"),
        role_id=role_map["admin"],
        organization_id=org.id,
        status="active",
    )
    session.add(user)
    await session.commit()
    return AuthService.create_token(user.id, user.email, user.role_id, org.id, role_name="admin")


@pytest_asyncio.fixture
async def refs_bucket(session):
    await configure_refs_bucket(session)


@pytest.fixture(params=PROVIDERS)
def store(request, refs_bucket, mode_adapter_factory, monkeypatch):
    with provider(request.param, mode_adapter_factory, monkeypatch) as (adapter, send):
        yield request.param, adapter, send


def _payload(files: dict[str, bytes], *, name="GRCh38", version="v1", scope="internal", **extra) -> dict:
    return {
        "name": name,
        "category": "genome",
        "scope": scope,
        "version": version,
        "contract_version": 2,
        "files": [{"filename": n, "size_bytes": len(d), **extra.get(n, {})} for n, d in files.items()],
    }


async def _init(client, token, files, **kw):
    resp = await client.post(f"{BASE}/upload-init", json=_payload(files, **kw), headers=auth(token))
    return resp


async def _complete_file(client, token, reference_id, upload_token, parts):
    body = {} if parts is None else {"parts": parts}
    return await client.post(f"{BASE}/{reference_id}/uploads/{upload_token}/complete", json=body, headers=auth(token))


async def _send_and_confirm(client, token, store, files: dict[str, bytes], **kw) -> int:
    """Initiate, send every file, and confirm each until bioAF reports it verified. Returns the id."""
    _name, _adapter, send = store
    init = await _init(client, token, files, **kw)
    assert init.status_code == 200, init.text
    body = init.json()
    for slot in body["uploads"]:
        parts = await send(client, token, body["reference_id"], slot, files[slot["filename"]])
        for _ in range(3):
            done = await _complete_file(client, token, body["reference_id"], slot["upload_token"], parts)
            if done.status_code == 200:
                assert done.json()["checksum"] == "verified"
                break
            assert done.status_code == 409 and done.json()["code"] == "upload_verifying", done.text
            await run_digests()
        else:
            raise AssertionError("never verified")
    return body["reference_id"]


async def _files(session, reference_id) -> dict[str, ReferenceDatasetFile]:
    session.expire_all()
    rows = await session.execute(
        select(ReferenceDatasetFile).where(ReferenceDatasetFile.reference_dataset_id == reference_id)
    )
    return {f.filename: f for f in rows.scalars()}


async def _dataset(session, reference_id) -> ReferenceDataset | None:
    session.expire_all()
    return await session.get(ReferenceDataset, reference_id)


async def _checkpoints(session, reference_id) -> list[UploadCheckpoint]:
    session.expire_all()
    rows = await session.execute(select(UploadCheckpoint).where(UploadCheckpoint.reference_dataset_id == reference_id))
    return list(rows.scalars())


# ---------------------------------------------------------------------------
# The whole flow, every provider
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_multi_file_reference_is_saved_with_the_md5_of_exactly_its_stored_bytes(
    client, comp_bio_token, session, store
):
    _name, adapter, _send = store
    files = {"genome.fa": data_of(6 * 1024 * 1024 + 3), "index/star/SA": data_of(4099, seed=5)}
    reference_id = await _send_and_confirm(client, comp_bio_token, store, files)

    done = await client.post(f"{BASE}/{reference_id}/upload-complete", headers=auth(comp_bio_token))
    assert done.status_code == 200, done.text
    assert done.json()["status"] == "active"

    rows = await _files(session, reference_id)
    assert set(rows) == set(files)
    for name, data in files.items():
        assert rows[name].md5_checksum == hashlib.md5(data).hexdigest()
        assert rows[name].size_bytes == len(data)
        assert await adapter.read_bytes(rows[name].storage_uri) == data
    dataset = await _dataset(session, reference_id)
    assert dataset.md5_manifest_json == {n: hashlib.md5(d).hexdigest() for n, d in files.items()}
    assert dataset.total_size_bytes == sum(len(d) for d in files.values())
    assert {cp.stage for cp in await _checkpoints(session, reference_id)} == {"filed"}


@pytest.mark.asyncio
async def test_a_public_reference_waits_for_approval_once_every_file_is_verified(
    client, comp_bio_token, session, store
):
    files = {"markers.csv": data_of(2048)}
    reference_id = await _send_and_confirm(client, comp_bio_token, store, files, scope="public")
    done = await client.post(f"{BASE}/{reference_id}/upload-complete", headers=auth(comp_bio_token))
    assert done.status_code == 200, done.text
    assert done.json()["status"] == "pending_approval"


@pytest.mark.asyncio
async def test_a_large_file_waits_for_its_md5_and_the_dataset_never_activates_before_it(
    client, comp_bio_token, session, store, monkeypatch
):
    provider_name, _adapter, send = store
    monkeypatch.setattr("app.services.reference_uploads.INLINE_DIGEST_MAX_BYTES", 1024)
    files = {"genome.fa": data_of(5000)}
    init = (await _init(client, comp_bio_token, files)).json()
    slot = init["uploads"][0]
    reference_id = init["reference_id"]
    parts = await send(client, comp_bio_token, reference_id, slot, files["genome.fa"])

    first = await _complete_file(client, comp_bio_token, reference_id, slot["upload_token"], parts)
    dataset_early = await client.post(f"{BASE}/{reference_id}/upload-complete", headers=auth(comp_bio_token))
    if provider_name == "gcs_native":
        assert first.status_code == 200
        assert dataset_early.status_code == 200
        return
    assert (first.status_code, first.json()["code"]) == (409, "upload_verifying")
    assert (dataset_early.status_code, dataset_early.json()["code"]) == (409, "upload_verifying")
    assert (await _dataset(session, reference_id)).status == "uploading"

    assert await run_digests() == 1
    done = await client.post(f"{BASE}/{reference_id}/upload-complete", headers=auth(comp_bio_token))
    assert done.status_code == 200, done.text
    assert (await _files(session, reference_id))["genome.fa"].md5_checksum == hashlib.md5(
        files["genome.fa"]
    ).hexdigest()


@pytest.mark.asyncio
async def test_a_legacy_page_without_per_file_confirmation_still_finalizes(client, comp_bio_token, session, store):
    """An older page calls only upload-complete after sending: bioAF confirms each file itself."""
    provider_name, _adapter, send = store
    if provider_name == "s3":
        pytest.skip("an S3 upload needs its parts manifest; covered by the per-file route")
    files = {"genome.fa": data_of(3000)}
    init = (await _init(client, comp_bio_token, files)).json()
    for slot in init["uploads"]:
        await send(client, comp_bio_token, init["reference_id"], slot, files[slot["filename"]])
    done = await client.post(f"{BASE}/{init['reference_id']}/upload-complete", headers=auth(comp_bio_token))
    assert done.status_code == 200, done.text


# ---------------------------------------------------------------------------
# Integrity failures
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_declared_md5_that_differs_fails_the_dataset_and_settlement_removes_its_bytes(
    client, comp_bio_token, session, store
):
    _name, adapter, _send = store
    files = {"markers.csv": data_of(2048)}
    reference_id = await _send_and_confirm(
        client, comp_bio_token, store, files, **{"markers.csv": {"md5_checksum": "0" * 32}}
    )
    uri = (await _files(session, reference_id))["markers.csv"].storage_uri
    done = await client.post(f"{BASE}/{reference_id}/upload-complete", headers=auth(comp_bio_token))
    assert done.status_code == 422, done.text
    assert done.json()["code"] == "upload_checksum_failed"
    dataset = await _dataset(session, reference_id)
    assert dataset.status == "failed" and "md5" in dataset.deprecation_note.lower()
    assert {cp.stage for cp in await _checkpoints(session, reference_id)} == {"cancelling"}
    await settle_all()
    assert {cp.stage for cp in await _checkpoints(session, reference_id)} == {"cancelled"}
    assert not await adapter.exists(uri)


@pytest.mark.asyncio
async def test_bytes_replaced_after_verification_are_never_saved_as_the_verified_file(
    client, comp_bio_token, session, store
):
    _name, adapter, _send = store
    files = {"genome.fa": data_of(2048)}
    reference_id = await _send_and_confirm(client, comp_bio_token, store, files)
    uri = (await _files(session, reference_id))["genome.fa"].storage_uri
    await adapter.write_bytes(uri, b"replaced")
    done = await client.post(f"{BASE}/{reference_id}/upload-complete", headers=auth(comp_bio_token))
    assert done.status_code == 422, done.text
    assert done.json()["code"] == "upload_checksum_failed"
    assert (await _dataset(session, reference_id)).status == "failed"


@pytest.mark.asyncio
async def test_a_file_storage_never_received_keeps_the_dataset_uploading(client, comp_bio_token, session, store):
    provider_name, _adapter, send = store
    files = {"a.fa": data_of(1000), "b.fa": data_of(1000, seed=1)}
    init = (await _init(client, comp_bio_token, files)).json()
    sent = init["uploads"][0]
    await send(client, comp_bio_token, init["reference_id"], sent, files[sent["filename"]])
    done = await client.post(f"{BASE}/{init['reference_id']}/upload-complete", headers=auth(comp_bio_token))
    assert done.status_code in (400, 409), done.text
    assert (await _dataset(session, init["reference_id"])).status == "uploading"


# ---------------------------------------------------------------------------
# Names and binding
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("names", [["genome.fa", "genome.fa"], ["Genome.fa", "genome.FA"], ["../escape.fa"], ["/abs"]])
async def test_unsafe_or_duplicate_names_create_nothing(client, comp_bio_token, session, store, names):
    payload = _payload({n: b"x" for n in ["placeholder"]})
    payload["files"] = [{"filename": n, "size_bytes": 1} for n in names]
    resp = await client.post(f"{BASE}/upload-init", json=payload, headers=auth(comp_bio_token))
    assert resp.status_code in (400, 422), resp.text
    session.expire_all()
    assert (await session.execute(select(ReferenceDataset))).scalars().first() is None
    assert (
        await session.execute(select(UploadCheckpoint).where(UploadCheckpoint.purpose == "reference"))
    ).scalars().first() is None


@pytest.mark.asyncio
async def test_an_upload_is_reachable_only_through_its_own_dataset_and_uploader(
    client, comp_bio_token, admin_token, session, store
):
    _name, _adapter, _send = store
    first = (await _init(client, comp_bio_token, {"a.fa": b"a"})).json()
    second = (await _init(client, comp_bio_token, {"b.fa": b"b"}, name="Other")).json()
    token = first["uploads"][0]["upload_token"]

    wrong_dataset = f"{BASE}/{second['reference_id']}/uploads/{token}"
    for method, suffix, body in (
        ("post", "/parts", {"part_numbers": [1]}),
        ("post", "/complete", {}),
        ("get", "", None),
        ("post", "/cancel", {}),
    ):
        resp = await getattr(client, method)(
            wrong_dataset + suffix, headers=auth(comp_bio_token), **({"json": body} if body is not None else {})
        )
        assert resp.status_code == 404, (suffix, resp.text)
        other_user = await getattr(client, method)(
            f"{BASE}/{first['reference_id']}/uploads/{token}{suffix}",
            headers=auth(admin_token),
            **({"json": body} if body is not None else {}),
        )
        assert other_user.status_code == 404, (suffix, other_user.text)


@pytest.mark.asyncio
async def test_a_lab_document_or_data_file_upload_id_is_not_a_reference_upload(client, comp_bio_token, session, store):
    init = (await _init(client, comp_bio_token, {"a.fa": b"a"})).json()
    cp = (await _checkpoints(session, init["reference_id"]))[0]
    cp.purpose = "lab_document"
    await session.commit()
    resp = await client.get(f"{BASE}/{init['reference_id']}/uploads/{cp.id}", headers=auth(comp_bio_token))
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_another_organization_cannot_reach_a_reference_upload(
    client, comp_bio_token, other_org_token, session, store
):
    init = (await _init(client, comp_bio_token, {"a.fa": b"a"})).json()
    token = init["uploads"][0]["upload_token"]
    resp = await client.get(f"{BASE}/{init['reference_id']}/uploads/{token}", headers=auth(other_org_token))
    assert resp.status_code == 404
    abort = await client.post(f"{BASE}/{init['reference_id']}/abort", headers=auth(other_org_token))
    assert abort.status_code in (204, 404)
    assert (await _dataset(session, init["reference_id"])).status == "uploading"


# ---------------------------------------------------------------------------
# Abort and settlement
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_abort_removes_only_this_datasets_bytes_through_settlement(client, comp_bio_token, session, store):
    _name, adapter, _send = store
    keep = await _send_and_confirm(client, comp_bio_token, store, {"genome.fa": data_of(1500)}, name="Keep")
    assert (await client.post(f"{BASE}/{keep}/upload-complete", headers=auth(comp_bio_token))).status_code == 200
    gone = await _send_and_confirm(client, comp_bio_token, store, {"genome.fa": data_of(1500, seed=2)}, name="Gone")
    keep_uri = (await _files(session, keep))["genome.fa"].storage_uri
    gone_uri = (await _files(session, gone))["genome.fa"].storage_uri

    resp = await client.post(f"{BASE}/{gone}/abort", headers=auth(comp_bio_token))
    assert resp.status_code == 204
    assert await _dataset(session, gone) is None
    await settle_all()
    assert not await adapter.exists(gone_uri)
    assert await adapter.exists(keep_uri)
    assert {cp.stage for cp in await _checkpoints(session, gone)} == {"cancelled"}


@pytest.mark.asyncio
async def test_an_out_of_date_page_on_s3_gets_no_reference_upload(client, comp_bio_token, session, store):
    provider_name, adapter, _send = store
    payload = _payload({"genome.fa": b"x"})
    del payload["contract_version"]
    resp = await client.post(f"{BASE}/upload-init", json=payload, headers=auth(comp_bio_token))
    if provider_name != "s3":
        assert resp.status_code == 200, resp.text
        assert resp.json()["uploads"][0]["session_url"]
        return
    assert resp.status_code == 409 and resp.json()["code"] == "client_upgrade_required", resp.text
    session.expire_all()
    assert (await session.execute(select(ReferenceDataset))).scalars().first() is None
    assert adapter.fake.uploads == {}


@pytest.mark.asyncio
async def test_a_file_that_vanishes_before_its_md5_is_read_fails_the_dataset(
    client, comp_bio_token, session, store, monkeypatch
):
    provider_name, adapter, send = store
    if provider_name == "gcs_native":
        pytest.skip("storage reported the MD5 at receipt: nothing left to read")
    monkeypatch.setattr("app.services.reference_uploads.INLINE_DIGEST_MAX_BYTES", 10)
    files = {"genome.fa": data_of(4000)}
    init = (await _init(client, comp_bio_token, files)).json()
    slot, reference_id = init["uploads"][0], init["reference_id"]
    parts = await send(client, comp_bio_token, reference_id, slot, files["genome.fa"])
    first = await _complete_file(client, comp_bio_token, reference_id, slot["upload_token"], parts)
    assert first.status_code == 409
    uri = (await _files(session, reference_id))["genome.fa"].storage_uri
    await adapter.delete(uri)  # the pinned version is gone before bioAF reads it
    await run_digests()
    done = await client.post(f"{BASE}/{reference_id}/upload-complete", headers=auth(comp_bio_token))
    assert (done.status_code, done.json()["code"]) == (422, "upload_checksum_failed"), done.text
    assert (await _dataset(session, reference_id)).status == "failed"


@pytest.mark.asyncio
async def test_two_racing_finalizations_save_the_dataset_once(client, comp_bio_token, session, store, monkeypatch):
    import asyncio

    from app.models.audit_log import AuditLog

    _name, adapter, _send = store
    files = {"genome.fa": data_of(4099)}
    reference_id = await _send_and_confirm(client, comp_bio_token, store, files)

    real_identity = adapter.object_identity
    both_checked = asyncio.Event()
    arrivals = 0

    async def meet_then_continue(uri):
        nonlocal arrivals
        value = await real_identity(uri)
        arrivals += 1
        if arrivals >= 2:
            both_checked.set()
        await asyncio.wait_for(both_checked.wait(), timeout=10)
        return value

    monkeypatch.setattr(adapter, "object_identity", meet_then_continue)
    replies = await asyncio.gather(
        *(client.post(f"{BASE}/{reference_id}/upload-complete", headers=auth(comp_bio_token)) for _ in range(2))
    )

    assert all(r.status_code in (200, 409) for r in replies), [r.text for r in replies]
    assert any(r.status_code == 200 for r in replies)
    session.expire_all()
    saved = (
        await session.execute(
            select(AuditLog).where(
                AuditLog.entity_type == "reference_dataset",
                AuditLog.entity_id == reference_id,
                AuditLog.action == "upload_completed",
            )
        )
    ).scalars()
    assert len(list(saved)) == 1
    assert (await _dataset(session, reference_id)).status == "active"


# ---------------------------------------------------------------------------
# Recovery (Finalize import) of a browser upload follows the upload's own completion rules
# ---------------------------------------------------------------------------


async def _send_one(client, token, store, body, filename, data):
    _name, _adapter, send = store
    slot = next(s for s in body["uploads"] if s["filename"] == filename)
    parts = await send(client, token, body["reference_id"], slot, data)
    for _ in range(3):
        done = await _complete_file(client, token, body["reference_id"], slot["upload_token"], parts)
        if done.status_code == 200:
            return
        assert done.status_code == 409 and done.json()["code"] == "upload_verifying", done.text
        await run_digests()
    raise AssertionError("never verified")


@pytest.mark.asyncio
async def test_recovery_never_saves_a_browser_upload_missing_a_declared_file(client, comp_bio_token, session, store):
    files = {"first.fa": b"AAAA", "second.gtf": b"required annotation"}
    init = await _init(client, comp_bio_token, files)
    body = init.json()
    await _send_one(client, comp_bio_token, store, body, "first.fa", files["first.fa"])

    reply = await client.post(f"{BASE}/{body['reference_id']}/recover-finalize", headers=auth(comp_bio_token))

    assert reply.status_code in (400, 409, 422), reply.text
    assert (await _dataset(session, body["reference_id"])).status == "uploading"
    assert set(await _files(session, body["reference_id"])) == set(files)  # the declared rows, nothing added


@pytest.mark.asyncio
async def test_recovery_refuses_a_browser_upload_whose_declared_md5_differs(client, comp_bio_token, session, store):
    data = b"AAAA"
    init = await _init(client, comp_bio_token, {"first.fa": data}, **{"first.fa": {"md5_checksum": "0" * 32}})
    body = init.json()
    await _send_one(client, comp_bio_token, store, body, "first.fa", data)

    reply = await client.post(f"{BASE}/{body['reference_id']}/recover-finalize", headers=auth(comp_bio_token))

    assert reply.status_code == 422 and reply.json()["code"] == "upload_checksum_failed", reply.text
    assert (await _dataset(session, body["reference_id"])).status == "failed"


@pytest.mark.asyncio
async def test_recovery_of_a_complete_browser_upload_saves_each_declared_file_once(
    client, comp_bio_token, session, store
):
    files = {"first.fa": b"AAAA", "second.gtf": b"required annotation"}
    reference_id = await _send_and_confirm(client, comp_bio_token, store, files)

    reply = await client.post(f"{BASE}/{reference_id}/recover-finalize", headers=auth(comp_bio_token))

    assert reply.status_code == 200, reply.text
    assert (await _dataset(session, reference_id)).status == "active"
    rows = (
        (
            await session.execute(
                select(ReferenceDatasetFile).where(ReferenceDatasetFile.reference_dataset_id == reference_id)
            )
        )
        .scalars()
        .all()
    )
    assert sorted(f.filename for f in rows) == sorted(files)
    assert {f.filename: f.md5_checksum for f in rows} == {n: hashlib.md5(d).hexdigest() for n, d in files.items()}
