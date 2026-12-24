"""Stage 3a: production read paths must source the object-store URI from the
neutral ``storage_uri`` column, not the legacy ``gcs_uri`` column.

During the expand/contract transition BOTH columns exist and the ORM sync shim
(``app.models._storage_uri_sync``) keeps them equal on every write, so a
black-box test of two equal columns cannot tell which one a reader uses. Each
test here DIVERGES the columns with a raw ``UPDATE`` (which bypasses the ORM
shim, since core SQL fires no ``before_update`` event) and asserts the reader
returns the ``storage_uri`` value. A test goes red while a path still reads
``gcs_uri`` and green once that path is repointed at ``storage_uri``.

The wire/API field stays named ``gcs_uri`` (the frontend contract is unchanged
this stage); only its SOURCE moves to the neutral column. The legacy ``gcs_uri``
column is kept and the sync shim left in place; dropping it is deferred to the
end-of-project cleanup sweep.
"""

from datetime import datetime
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio
from sqlalchemy import text


@pytest_asyncio.fixture
async def sample_file(session, admin_user):
    """A persisted files row to read back through the API (storage_uri starts equal
    to gcs_uri via the sync shim; the tests then diverge them with raw SQL)."""
    from app.models.file import File

    f = File(
        organization_id=admin_user.organization_id,
        gcs_uri="gs://test-bucket/storage-uri-read.fastq.gz",
        filename="storage-uri-read.fastq.gz",
        size_bytes=2048000,
        md5_checksum="def456",
        file_type="fastq",
        uploader_user_id=admin_user.id,
    )
    session.add(f)
    await session.flush()
    await session.commit()
    return f


def test_file_response_exposes_storage_uri_alias():
    """The FileResponse serializes a neutral storage_uri mirroring gcs_uri (DB-free)."""
    from app.schemas.file import FileResponse

    r = FileResponse(
        id=1,
        filename="x.bam",
        gcs_uri="gs://bucket/x.bam",
        size_bytes=None,
        md5_checksum=None,
        file_type="bam",
        upload_timestamp=datetime(2020, 1, 1),
        created_at=datetime(2020, 1, 1),
    )
    dumped = r.model_dump()
    assert dumped["gcs_uri"] == "gs://bucket/x.bam"
    assert dumped["storage_uri"] == "gs://bucket/x.bam"


async def _diverge_file_storage_uri(session, file_id: int, storage_uri: str) -> None:
    """Point a ``files`` row's storage_uri at a value different from its gcs_uri,
    bypassing the ORM sync shim (raw SQL fires no before_update event)."""
    await session.execute(
        text("UPDATE files SET storage_uri = :s WHERE id = :fid").bindparams(s=storage_uri, fid=file_id)
    )
    await session.commit()


@pytest.mark.asyncio
async def test_file_response_sources_uri_from_storage_uri(client, admin_token, sample_file, session):
    """GET /api/files/{id} returns the storage_uri value in its gcs_uri field."""
    neutral = "gs://neutral-bucket/from-storage-uri.fastq.gz"
    await _diverge_file_storage_uri(session, sample_file.id, neutral)

    resp = await client.get(
        f"/api/files/{sample_file.id}",
        headers={"Authorization": f"Bearer {admin_token}"},
    )

    assert resp.status_code == 200
    # Both the legacy wire key and the neutral one carry the storage_uri value.
    assert resp.json()["gcs_uri"] == neutral
    assert resp.json()["storage_uri"] == neutral


@pytest.mark.asyncio
async def test_file_download_signs_storage_uri(client, admin_token, sample_file, session, monkeypatch):
    """The signed-download URL is minted for the storage_uri, not gcs_uri."""
    neutral = "gs://neutral-bucket/from-storage-uri.fastq.gz"
    await _diverge_file_storage_uri(session, sample_file.id, neutral)

    adapter = MagicMock()
    adapter.require_kept_versions = AsyncMock(return_value=None)  # its storage keeps versions
    adapter.generate_signed_url = AsyncMock(side_effect=lambda uri, **_: f"https://signed/{uri}")
    monkeypatch.setattr("app.adapters.registry.get_storage_adapter", lambda: adapter)

    resp = await client.get(
        f"/api/files/{sample_file.id}/download",
        headers={"Authorization": f"Bearer {admin_token}"},
    )

    assert resp.status_code == 200
    assert resp.json()["download_url"] == f"https://signed/{neutral}"
    assert adapter.generate_signed_url.await_args.args[0] == neutral


@pytest.mark.asyncio
@pytest.mark.parametrize("versioning", [False, True], ids=["never_versioned", "versioned"])
async def test_a_legacy_file_downloads_only_from_storage_that_keeps_versions(
    client, admin_token, sample_file, session, monkeypatch, mode_adapter_factory, versioning
):
    """Round 14 item 7: a File with no recorded version is served only from storage that keeps versions (the
    documented support decision), through the real S3 adapter: never from a never-versioned bucket."""
    from app.adapters.storage.s3 import S3StorageProvider
    from app.settings_contract import ComputeMode
    from tests.support.fake_s3 import FakeS3

    uri = "s3://bioaf-raw-t/legacy.fastq.gz"
    await _diverge_file_storage_uri(session, sample_file.id, uri)
    adapter = mode_adapter_factory(S3StorageProvider, org_slug="t", mode=ComputeMode.KUBERNETES)
    adapter._region = "us-east-1"
    fake = FakeS3(versioning=versioning)
    fake.put("bioaf-raw-t", "legacy.fastq.gz", b"reads")

    async def creds():
        return None

    monkeypatch.setattr(adapter, "_get_credentials", creds)
    monkeypatch.setattr(adapter, "_get_s3_client", lambda credentials=None, **_: fake)
    monkeypatch.setattr("app.adapters.registry.get_storage_adapter", lambda: adapter)
    resp = await client.get(f"/api/files/{sample_file.id}/download", headers={"Authorization": f"Bearer {admin_token}"})
    assert resp.status_code == (200 if versioning else 409)


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["content", "download"])
@pytest.mark.parametrize("recorded", ["versionid", "etag"])
@pytest.mark.parametrize("bucket", ["enabled", "suspended"])
async def test_a_recorded_s3_version_is_served_only_while_its_bucket_keeps_versions(
    client, admin_token, admin_user, sample_file, session, monkeypatch, mode_adapter_factory, route, recorded, bucket
):
    """Round 15 item 6: one storage eligibility decision for every reader. A File recorded as an S3 version ID
    or ETag, in a bucket whose versioning was then suspended, is refused by both content and download (as Work
    Node staging refuses it), through the real S3 adapter; served by both while versioning is Enabled."""
    from app.adapters.storage.s3 import S3StorageProvider
    from app.models.file_verification import FileVerification
    from app.settings_contract import ComputeMode
    from tests.support.fake_s3 import FakeS3

    uri = "s3://bioaf-raw-t/recorded.png"
    await _diverge_file_storage_uri(session, sample_file.id, uri)
    adapter = mode_adapter_factory(S3StorageProvider, org_slug="t", mode=ComputeMode.KUBERNETES)
    adapter._region = "us-east-1"
    fake = FakeS3()
    obj = fake.put("bioaf-raw-t", "recorded.png", b"bytes")
    fake.suspended = bucket == "suspended"
    version = f"versionid:{obj.version_id}" if recorded == "versionid" else f"etag:{obj.etag}"
    session.add(
        FileVerification(
            organization_id=admin_user.organization_id,
            file_id=sample_file.id,
            status="not_required",
            discovery_context={"resolved_identity": {"uri": uri, "version": version, "size_bytes": 5}},
        )
    )
    await session.commit()

    async def creds():
        return None

    monkeypatch.setattr(adapter, "_get_credentials", creds)
    monkeypatch.setattr(adapter, "_get_s3_client", lambda credentials=None, **_: fake)
    monkeypatch.setattr(adapter, "_s3_presign", lambda *a, **k: "https://signed", raising=False)
    monkeypatch.setattr("app.adapters.registry.get_storage_adapter", lambda: adapter)
    resp = await client.get(f"/api/files/{sample_file.id}/{route}", headers={"Authorization": f"Bearer {admin_token}"})
    if bucket == "suspended":
        assert resp.status_code == 409, resp.text
    else:
        assert resp.status_code == 200, resp.text
        if route == "content":
            assert resp.content == b"bytes"


@pytest.mark.asyncio
@pytest.mark.parametrize("reader", ["download", "staging"])
@pytest.mark.parametrize("recorded", ["versionid", "etag"])
async def test_one_versioning_decision_per_recorded_s3_file(
    client, admin_token, admin_user, sample_file, session, monkeypatch, mode_adapter_factory, reader, recorded
):
    """Round 16 item 7: the storage eligibility policy is decided once per File by its one owner
    (``servable_version``, through the S3 adapter's single versioning check): download and Work Node staging read
    the bucket's versioning exactly once, and still serve the pinned version."""
    from app.adapters.storage.s3 import S3StorageProvider
    from app.models.file_verification import FileVerification
    from app.services.work_node_service import WorkNodeService
    from app.settings_contract import ComputeMode
    from tests.support.fake_s3 import FakeS3

    uri = "s3://bioaf-raw-t/recorded.png"
    await _diverge_file_storage_uri(session, sample_file.id, uri)
    await session.execute(text("UPDATE files SET size_bytes = 5 WHERE id = :id"), {"id": sample_file.id})
    adapter = mode_adapter_factory(S3StorageProvider, org_slug="t", mode=ComputeMode.KUBERNETES)
    adapter._region = "us-east-1"
    fake = FakeS3()
    obj = fake.put("bioaf-raw-t", "recorded.png", b"bytes")
    version = f"versionid:{obj.version_id}" if recorded == "versionid" else f"etag:{obj.etag}"
    session.add(
        FileVerification(
            organization_id=admin_user.organization_id,
            file_id=sample_file.id,
            status="not_required",
            discovery_context={"resolved_identity": {"uri": uri, "version": version, "size_bytes": 5}},
        )
    )
    await session.commit()
    await session.refresh(sample_file)  # its URI and size were changed in SQL above

    async def creds():
        return None

    monkeypatch.setattr(adapter, "_get_credentials", creds)
    monkeypatch.setattr(adapter, "_get_s3_client", lambda credentials=None, **_: fake)
    monkeypatch.setattr("app.adapters.registry.get_storage_adapter", lambda: adapter)
    if reader == "download":
        resp = await client.get(
            f"/api/files/{sample_file.id}/download", headers={"Authorization": f"Bearer {admin_token}"}
        )
        assert resp.status_code == 200, resp.text
        assert f"VersionId={obj.version_id}" in resp.json()["download_url"]
    else:
        (spec,), _ = await WorkNodeService._resolve_inputs(session, admin_user.organization_id, [sample_file.id])
        assert spec["version"] == f"versionid:{obj.version_id}", spec
    assert len([c for c in fake.calls if c[0] == "get_bucket_versioning"]) == 1, fake.calls
