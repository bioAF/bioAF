"""Create-only byte writes: publish an object only if nothing exists at its key.

The Terraform state protection commits its durable completion manifest this way, so a second
writer (a concurrent request, a retry after a restart) can never replace a receipt another capture
already committed. Each backend refuses an occupied key with DestinationExists and leaves it as it was.
"""

from __future__ import annotations

import io
import os
import threading

import pytest

from app.adapters.models import DestinationExists
from app.adapters.storage.gcs import GcsStorageProvider
from app.adapters.storage.local_fs import LocalObjectFilesystem
from app.settings_contract import ComputeMode
from tests.support.fake_gcs import FakeClient, FakeGcs


@pytest.fixture
def local_gcs(monkeypatch, tmp_path):
    monkeypatch.setenv("BIOAF_COMPUTE_MODE", "local")
    from app.adapters.storage import gcs

    monkeypatch.setattr(gcs, "LOCAL_DATA_ROOT", str(tmp_path))
    return GcsStorageProvider()


@pytest.fixture
def gcs(mode_adapter_factory, monkeypatch):
    adapter = mode_adapter_factory(GcsStorageProvider, mode=ComputeMode.KUBERNETES)
    fake = FakeGcs()

    async def creds():
        return None

    monkeypatch.setattr(adapter, "_get_credentials", creds)
    monkeypatch.setattr(adapter, "_get_gcs_client", lambda credentials=None: FakeClient(fake))
    return adapter, fake


@pytest.fixture(params=[True, False], ids=["versioned", "unversioned"])
def s3(request, mode_adapter_factory, monkeypatch):
    from app.adapters.storage.s3 import S3StorageProvider
    from tests.support.fake_s3 import FakeS3

    adapter = mode_adapter_factory(S3StorageProvider, org_slug="t", mode=ComputeMode.KUBERNETES)
    adapter._region = "us-east-1"
    fake = FakeS3(versioning=request.param)

    async def creds():
        return None

    monkeypatch.setattr(adapter, "_get_credentials", creds)
    monkeypatch.setattr(adapter, "_get_s3_client", lambda credentials=None: fake)
    return adapter, fake


@pytest.mark.asyncio
async def test_local_create_only_write_publishes_once(local_gcs):
    uri = local_gcs.build_uri("state", "receipts/a.json")
    published = await local_gcs.write_bytes_create_only(uri, b'{"a": 1}', content_type="application/json")

    assert await local_gcs.read_bytes(uri) == b'{"a": 1}'
    assert published == (await local_gcs.inspect_object(uri)).identity
    assert published.size_bytes == 8

    with pytest.raises(DestinationExists):
        await local_gcs.write_bytes_create_only(uri, b"replacement")
    assert await local_gcs.read_bytes(uri) == b'{"a": 1}'


@pytest.mark.asyncio
async def test_local_create_only_write_refuses_a_key_written_by_a_plain_write(local_gcs):
    uri = local_gcs.build_uri("state", "receipts/b.json")
    await local_gcs.upload_file(uri, io.BytesIO(b"first"))
    with pytest.raises(DestinationExists):
        await local_gcs.write_bytes_create_only(uri, b"second")
    assert await local_gcs.read_bytes(uri) == b"first"


def test_concurrent_create_only_writes_publish_exactly_one(tmp_path):
    fs = LocalObjectFilesystem(
        str(tmp_path), lambda u: tuple(u.split("://", 1)[1].split("/", 1)), lambda b, k: f"gs://{b}/{k}"
    )
    uri = "gs://state/receipts/race.json"
    results: list[object] = []
    barrier = threading.Barrier(8)

    def write(n: int) -> None:
        barrier.wait()
        try:
            fs.write_bytes_create_only(uri, f"writer-{n}".encode())
            results.append(n)
        except DestinationExists:
            results.append("refused")

    threads = [threading.Thread(target=write, args=(n,)) for n in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    winners = [r for r in results if r != "refused"]
    assert len(winners) == 1
    assert fs.read_bytes(uri) == f"writer-{winners[0]}".encode()
    leftovers = [n for _d, _s, names in os.walk(tmp_path) for n in names if "partial" in n]
    assert leftovers == []


@pytest.mark.asyncio
async def test_gcs_create_only_write_is_conditional_on_an_absent_object(gcs):
    adapter, fake = gcs
    published = await adapter.write_bytes_create_only("gs://state/r.json", b"{}", content_type="application/json")

    stored = fake.get("state", "r.json")
    assert stored.data == b"{}" and stored.content_type == "application/json"
    assert published.version == f"generation:{stored.generation}" and published.size_bytes == 2

    with pytest.raises(DestinationExists):
        await adapter.write_bytes_create_only("gs://state/r.json", b"other")
    assert fake.get("state", "r.json").data == b"{}"


@pytest.mark.asyncio
async def test_s3_create_only_write_uses_if_none_match(s3):
    adapter, fake = s3
    published = await adapter.write_bytes_create_only("s3://state/r.json", b"{}", content_type="application/json")

    stored = fake.objects[("state", "r.json")]
    assert stored.data == b"{}" and stored.content_type == "application/json"
    assert published.size_bytes == 2
    [call] = [c for c in fake.calls if c[0] == "put_object"]
    assert call[1]["IfNoneMatch"] == "*"

    with pytest.raises(DestinationExists):
        await adapter.write_bytes_create_only("s3://state/r.json", b"other")
    assert fake.objects[("state", "r.json")].data == b"{}"


@pytest.mark.asyncio
async def test_s3_local_mode_create_only_write(monkeypatch, tmp_path):
    from app.adapters.storage import s3 as module
    from app.adapters.storage.s3 import S3StorageProvider

    monkeypatch.setenv("BIOAF_COMPUTE_MODE", "local")
    monkeypatch.setattr(module, "LOCAL_DATA_ROOT", str(tmp_path))
    adapter = S3StorageProvider(org_slug="t")
    uri = adapter.build_uri("state", "r.json")
    published = await adapter.write_bytes_create_only(uri, b"x")
    with pytest.raises(DestinationExists):
        await adapter.write_bytes_create_only(uri, b"y")
    assert (await adapter.inspect_object(uri)).identity == published
