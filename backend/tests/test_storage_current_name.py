"""Reading an object's current bytes with the condition that names them, and deleting the current name
only while that condition holds.

Terraform state locks are released through these two calls. On a versioned store the current name must
become absent without any older version (an older lock) becoming current again, so the delete never
targets a stored version. The provider enforces the condition: a replacement between read and delete is
refused, a lost reply is reported as unknown, and a refused permission is distinct from an absent object.
"""

from __future__ import annotations

import pytest
from app.adapters.models import (
    ObjectChanged,
    ObjectTooLarge,
    StorageAccessDenied,
    StorageObjectNotFound,
    StorageOutcomeUnknown,
)
from app.adapters.storage.gcs import GcsStorageProvider
from app.adapters.storage.s3 import S3StorageProvider
from app.settings_contract import ComputeMode
from tests.support.fake_gcs import FakeClient, FakeGcs
from tests.support.fake_s3 import FakeS3

pytestmark = pytest.mark.asyncio

BUCKET = "bioaf-tfstate-123456789012-us-east-1"
KEY = "storage/terraform.tfstate.tflock"


def _s3(mode_adapter_factory, monkeypatch, *, versioning=True):
    adapter = mode_adapter_factory(S3StorageProvider, org_slug="t", mode=ComputeMode.KUBERNETES)
    adapter._region = "us-east-1"
    fake = FakeS3(versioning=versioning)

    async def creds():
        return None

    monkeypatch.setattr(adapter, "_get_credentials", creds)
    monkeypatch.setattr(adapter, "_get_s3_client", lambda credentials=None, **_: fake)
    return adapter, fake


def _gcs(mode_adapter_factory, monkeypatch, *, versioning=True):
    adapter = mode_adapter_factory(GcsStorageProvider, mode=ComputeMode.KUBERNETES)
    fake = FakeGcs(versioning=versioning)

    async def creds():
        return None

    monkeypatch.setattr(adapter, "_get_credentials", creds)
    monkeypatch.setattr(adapter, "_get_gcs_client", lambda credentials=None: FakeClient(fake))
    return adapter, fake


def _local(monkeypatch, tmp_path):
    from app.adapters.storage import gcs

    monkeypatch.setenv("BIOAF_COMPUTE_MODE", "local")
    monkeypatch.setattr(gcs, "LOCAL_DATA_ROOT", str(tmp_path))
    return GcsStorageProvider(), None


@pytest.fixture(params=["s3", "gcs", "local"])
def store(request, mode_adapter_factory, monkeypatch, tmp_path):
    if request.param == "s3":
        return _s3(mode_adapter_factory, monkeypatch)
    if request.param == "gcs":
        return _gcs(mode_adapter_factory, monkeypatch)
    return _local(monkeypatch, tmp_path)


@pytest.fixture(params=["s3", "gcs"])
def cloud(request, mode_adapter_factory, monkeypatch):
    make = _s3 if request.param == "s3" else _gcs
    return make(mode_adapter_factory, monkeypatch)


def _uri(adapter) -> str:
    return adapter.build_uri(BUCKET, KEY)


async def _write(adapter, data: bytes) -> None:
    await adapter.write_bytes_create_only(_uri(adapter), data, content_type="application/json")


async def test_the_current_bytes_come_with_a_condition_that_names_that_version(store):
    adapter, _ = store
    await _write(adapter, b'{"ID":"one"}')

    first = await adapter.read_current(_uri(adapter), max_bytes=1024)
    assert first.data == b'{"ID":"one"}'

    assert await adapter.delete_current(_uri(adapter), first.condition) is True
    await _write(adapter, b'{"ID":"two"}')
    second = await adapter.read_current(_uri(adapter), max_bytes=1024)
    assert second.data == b'{"ID":"two"}'
    assert second.condition != first.condition


async def test_an_absent_object_is_not_found(store):
    adapter, _ = store
    with pytest.raises(StorageObjectNotFound):
        await adapter.read_current(_uri(adapter), max_bytes=1024)


async def test_an_object_larger_than_the_bound_is_refused_unread(store):
    adapter, _ = store
    await _write(adapter, b"x" * 2048)
    with pytest.raises(ObjectTooLarge):
        await adapter.read_current(_uri(adapter), max_bytes=1024)


async def test_deleting_an_absent_name_reports_it_absent(store):
    adapter, _ = store
    await _write(adapter, b"lock")
    seen = await adapter.read_current(_uri(adapter), max_bytes=1024)
    assert await adapter.delete_current(_uri(adapter), seen.condition) is True
    assert await adapter.delete_current(_uri(adapter), seen.condition) is False


async def test_a_replacement_after_the_read_is_never_deleted(store):
    adapter, _ = store
    await _write(adapter, b'{"ID":"ours"}')
    seen = await adapter.read_current(_uri(adapter), max_bytes=1024)
    assert await adapter.delete_current(_uri(adapter), seen.condition) is True
    await _write(adapter, b'{"ID":"new writer"}')

    with pytest.raises(ObjectChanged):
        await adapter.delete_current(_uri(adapter), seen.condition)
    assert (await adapter.read_current(_uri(adapter), max_bytes=1024)).data == b'{"ID":"new writer"}'


async def test_on_a_versioned_store_no_older_lock_becomes_current_again(cloud):
    adapter, fake = cloud
    for n in range(3):
        await _write(adapter, f'{{"ID":"lock-{n}"}}'.encode())
        seen = await adapter.read_current(_uri(adapter), max_bytes=1024)
        assert await adapter.delete_current(_uri(adapter), seen.condition) is True
        with pytest.raises(StorageObjectNotFound):
            await adapter.read_current(_uri(adapter), max_bytes=1024)
    # Every older lock is still stored, but none of them is current.
    assert len([entry for entry in fake.noncurrent if entry[1] == KEY]) == 3


async def test_s3_deletes_the_current_name_conditioned_on_its_etag_never_a_version(mode_adapter_factory, monkeypatch):
    adapter, fake = _s3(mode_adapter_factory, monkeypatch)
    await _write(adapter, b'{"ID":"ours"}')
    seen = await adapter.read_current(_uri(adapter), max_bytes=1024)
    await adapter.delete_current(_uri(adapter), seen.condition)

    deletes = [call for name, call in fake.calls if name == "delete_object"]
    assert deletes == [{"Key": KEY, "VersionId": None, "IfMatch": fake.noncurrent[-1][2].etag}]


async def test_s3_unversioned_buckets_use_the_same_condition(mode_adapter_factory, monkeypatch):
    adapter, fake = _s3(mode_adapter_factory, monkeypatch, versioning=False)
    await _write(adapter, b'{"ID":"ours"}')
    seen = await adapter.read_current(_uri(adapter), max_bytes=1024)
    assert await adapter.delete_current(_uri(adapter), seen.condition) is True
    assert (BUCKET, KEY) not in fake.objects


async def test_a_condition_from_another_provider_is_never_coerced(cloud):
    adapter, _ = cloud
    await _write(adapter, b"lock")
    with pytest.raises(ObjectChanged):
        await adapter.delete_current(_uri(adapter), "local:1:2:3:4")


async def test_a_lost_delete_reply_is_unknown_and_the_name_is_then_seen_absent(cloud):
    adapter, fake = cloud
    await _write(adapter, b'{"ID":"ours"}')
    seen = await adapter.read_current(_uri(adapter), max_bytes=1024)
    if isinstance(fake, FakeS3):
        fake.lose_delete_replies = 1
    else:
        fake.lose_current_delete_replies = 1

    with pytest.raises(StorageOutcomeUnknown):
        await adapter.delete_current(_uri(adapter), seen.condition)
    with pytest.raises(StorageObjectNotFound):
        await adapter.read_current(_uri(adapter), max_bytes=1024)


async def test_a_refused_read_or_delete_is_denied_not_absent(cloud):
    adapter, fake = cloud
    await _write(adapter, b'{"ID":"ours"}')
    seen = await adapter.read_current(_uri(adapter), max_bytes=1024)
    if isinstance(fake, FakeS3):
        fake.denied = {"GetObject", "DeleteObject"}
    else:
        fake.denied = {"read", "delete"}

    with pytest.raises(StorageAccessDenied):
        await adapter.read_current(_uri(adapter), max_bytes=1024)
    with pytest.raises(StorageAccessDenied):
        await adapter.delete_current(_uri(adapter), seen.condition)
