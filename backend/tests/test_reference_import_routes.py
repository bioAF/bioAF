"""TDD: POST /api/references/import, GET /import-status, POST /import-cancel."""

from unittest.mock import patch

import pytest
import pytest_asyncio
from contextlib import nullcontext

from tests.support.reference_transfers import as_pre_upgrade, landed, stub_reference_store
from sqlalchemy import text

from app.services.auth_service import AuthService
from app.services.reference_data_service import ReferenceDataService


@pytest_asyncio.fixture
async def comp_bio_user(session, admin_user):
    from app.models.user import User

    password_hash = AuthService.hash_password("compbiopass123")
    user = User(
        email="compbio_importroute@test.com",
        password_hash=password_hash,
        role_id=admin_user._test_role_map["comp_bio"],
        organization_id=admin_user.organization_id,
        status="active",
    )
    session.add(user)
    await session.flush()
    await session.commit()
    return user


@pytest_asyncio.fixture
async def bench_user(session, admin_user):
    from app.models.user import User

    password_hash = AuthService.hash_password("benchpass123")
    user = User(
        email="bench_importroute@test.com",
        password_hash=password_hash,
        role_id=admin_user._test_role_map["bench"],
        organization_id=admin_user.organization_id,
        status="active",
    )
    session.add(user)
    await session.flush()
    await session.commit()
    return user


@pytest_asyncio.fixture
async def configured_refs_bucket(session):
    await session.execute(
        text(
            "INSERT INTO platform_config (key, value, updated_at) "
            "VALUES ('references_bucket_name', 'bioaf-references-test', NOW()) "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"
        )
    )
    await session.commit()


def _stub_schedule(*, dataset_id, request):
    return f"refimport-{dataset_id}-inproc"


VALID_IMPORT = {
    "name": "GENCODE",
    "category": "annotation",
    "scope": "internal",
    "version": "v45",
    "source_url": "https://ftp.example/gencode.v45.annotation.gtf.gz",
    "extract": "gzip",
}


@pytest.fixture(autouse=True)
def refs_store(monkeypatch):
    """The references bucket and no background runs (stub-only swap, owner-approved 2026-12-04)."""
    monkeypatch.setattr("app.services.reference_imports.ReferenceImports._schedule", staticmethod(lambda op_id: None))
    with stub_reference_store() as store:
        yield store


@pytest.mark.asyncio
async def test_import_route_starts_job(client, comp_bio_token, configured_refs_bucket):
    with patch.object(ReferenceDataService, "_schedule_import", side_effect=_stub_schedule):
        response = await client.post(
            "/api/references/import",
            json=VALID_IMPORT,
            headers={"Authorization": f"Bearer {comp_bio_token}"},
        )
    assert response.status_code == 200, response.text
    body = response.json()
    assert "reference_id" in body
    assert body["status"] == "pending"
    assert body["import_job_id"].startswith("refimport-")


@pytest.mark.asyncio
async def test_import_route_rejects_bench(client, bench_token, configured_refs_bucket):
    response = await client.post(
        "/api/references/import",
        json=VALID_IMPORT,
        headers={"Authorization": f"Bearer {bench_token}"},
    )
    assert response.status_code == 403


@pytest.mark.asyncio
async def test_import_route_409_on_duplicate(client, comp_bio_token, configured_refs_bucket):
    with patch.object(ReferenceDataService, "_schedule_import", side_effect=_stub_schedule):
        first = await client.post(
            "/api/references/import",
            json=VALID_IMPORT,
            headers={"Authorization": f"Bearer {comp_bio_token}"},
        )
        assert first.status_code == 200
        second = await client.post(
            "/api/references/import",
            json=VALID_IMPORT,
            headers={"Authorization": f"Bearer {comp_bio_token}"},
        )
    assert second.status_code == 409


@pytest.mark.asyncio
async def test_import_status_route_returns_progress(client, comp_bio_token, configured_refs_bucket, session):
    with patch.object(ReferenceDataService, "_schedule_import", side_effect=_stub_schedule):
        init = await client.post(
            "/api/references/import",
            json=VALID_IMPORT,
            headers={"Authorization": f"Bearer {comp_bio_token}"},
        )
    ref_id = init.json()["reference_id"]

    response = await client.get(
        f"/api/references/{ref_id}/import-status",
        headers={"Authorization": f"Bearer {comp_bio_token}"},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "pending"
    assert body["reference_id"] == ref_id


@pytest.mark.asyncio
async def test_import_status_404_when_unknown(client, comp_bio_token, configured_refs_bucket):
    response = await client.get(
        "/api/references/999999/import-status",
        headers={"Authorization": f"Bearer {comp_bio_token}"},
    )
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_import_cancel_route_purges(client, comp_bio_token, configured_refs_bucket, session):
    with patch.object(ReferenceDataService, "_schedule_import", side_effect=_stub_schedule):
        init = await client.post(
            "/api/references/import",
            json=VALID_IMPORT,
            headers={"Authorization": f"Bearer {comp_bio_token}"},
        )
    ref_id = init.json()["reference_id"]

    with nullcontext():
        response = await client.post(
            f"/api/references/{ref_id}/import-cancel",
            headers={"Authorization": f"Bearer {comp_bio_token}"},
        )
    assert response.status_code == 204

    result = await session.execute(text("SELECT id FROM reference_datasets WHERE id = :id"), {"id": ref_id})
    assert result.scalar_one_or_none() is None


@pytest.mark.asyncio
async def test_recover_finalize_route_finalizes_stuck_dataset(client, comp_bio_token, configured_refs_bucket, session):
    """POST /api/references/{id}/recover-finalize lists what's in GCS and
    runs finalize_import, returning the refreshed reference detail."""
    with patch.object(ReferenceDataService, "_schedule_import", side_effect=_stub_schedule):
        init = await client.post(
            "/api/references/import",
            json=VALID_IMPORT,
            headers={"Authorization": f"Bearer {comp_bio_token}"},
        )
    ref_id = init.json()["reference_id"]
    await as_pre_upgrade(session, ref_id)

    class _FakeBlob:
        def __init__(self, name, size, md5_hash=None):
            self.name = name
            self.size = size
            self.md5_hash = md5_hash

    # The dataset's gcs_prefix (slugified name+version, then its transfer operation).
    prefix = (
        await session.execute(text("SELECT gcs_prefix FROM reference_datasets WHERE id = :id"), {"id": ref_id})
    ).scalar_one()
    fake_blobs = [_FakeBlob(name=f"{prefix}file.gz", size=10, md5_hash=None)]
    with landed(fake_blobs):
        response = await client.post(
            f"/api/references/{ref_id}/recover-finalize",
            headers={"Authorization": f"Bearer {comp_bio_token}"},
        )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] in ("active", "pending_approval")
    assert body["file_count"] == 1


@pytest.mark.asyncio
async def test_recover_finalize_route_409_when_already_finalized(
    client, comp_bio_token, configured_refs_bucket, session
):
    """If the dataset is no longer 'uploading' the endpoint returns 409
    so the UI can hide the recovery button after a successful run."""
    with patch.object(ReferenceDataService, "_schedule_import", side_effect=_stub_schedule):
        init = await client.post(
            "/api/references/import",
            json=VALID_IMPORT,
            headers={"Authorization": f"Bearer {comp_bio_token}"},
        )
    ref_id = init.json()["reference_id"]

    # Flip the dataset to 'active' directly so the recovery endpoint
    # sees it as already finalized.
    await session.execute(text("UPDATE reference_datasets SET status='active' WHERE id=:id"), {"id": ref_id})
    await session.commit()

    response = await client.post(
        f"/api/references/{ref_id}/recover-finalize",
        headers={"Authorization": f"Bearer {comp_bio_token}"},
    )
    assert response.status_code == 409
