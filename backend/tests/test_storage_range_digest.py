"""One typed range read for the storage BAL (step 11, stage 6): SHA-256 of exactly one range of one version."""

import hashlib
from unittest.mock import MagicMock, patch

import pytest

from app.adapters.models import ObjectChanged, ObjectIdentity
from app.settings_contract import ComputeMode

DATA = bytes(range(256)) * 40


@pytest.mark.asyncio
async def test_s3_reads_exactly_the_range_of_the_pinned_version():
    from app.adapters.storage.s3 import S3StorageProvider

    store = S3StorageProvider(mode=ComputeMode.KUBERNETES)
    client = MagicMock()
    body = MagicMock()
    chunks = [DATA[100:300], b""]
    body.read.side_effect = lambda n: chunks.pop(0)
    client.get_object.return_value = {"Body": body}
    identity = ObjectIdentity(uri="s3://b/k", size_bytes=len(DATA), version="versionid:v7")
    with (
        patch.object(store, "_get_credentials", return_value=None),
        patch.object(store, "_get_s3_client", return_value=client),
    ):
        got = await store.range_sha256(identity, 100, 200)
    assert got == hashlib.sha256(DATA[100:300]).hexdigest()
    assert client.get_object.call_args.kwargs == {
        "Bucket": "b",
        "Key": "k",
        "VersionId": "v7",
        "Range": "bytes=100-299",
    }


@pytest.mark.asyncio
async def test_gcs_reads_exactly_the_range_of_the_pinned_generation():
    from app.adapters.storage.gcs import GcsStorageProvider

    store = GcsStorageProvider(mode=ComputeMode.KUBERNETES)
    blob = MagicMock()
    blob.download_as_bytes.side_effect = lambda start, end, **kw: DATA[start : end + 1]
    client = MagicMock()
    client.bucket.return_value.blob.return_value = blob
    identity = ObjectIdentity(uri="gs://b/k", size_bytes=len(DATA), version="generation:42")
    with (
        patch.object(store, "_get_credentials", return_value=None),
        patch.object(store, "_get_gcs_client", return_value=client),
    ):
        got = await store.range_sha256(identity, 1000, 2000)
    assert got == hashlib.sha256(DATA[1000:3000]).hexdigest()
    client.bucket.return_value.blob.assert_called_with("k", generation=42)


@pytest.mark.asyncio
async def test_a_short_range_or_a_range_outside_the_object_is_refused(tmp_path):
    from app.adapters.storage.gcs import GcsStorageProvider
    from app.adapters.storage.local_fs import LocalObjectFilesystem

    store = GcsStorageProvider(mode=ComputeMode.LOCAL)
    fs = LocalObjectFilesystem(str(tmp_path), store._parse_uri, store.build_uri)
    with patch.object(store, "_local_fs", lambda: fs):
        await store.write_bytes("gs://b/k", DATA)
        identity = await store.object_identity("gs://b/k")
        assert await store.range_sha256(identity, 10, 20) == hashlib.sha256(DATA[10:30]).hexdigest()
        with pytest.raises(ValueError):
            await store.range_sha256(identity, len(DATA) - 5, 10)
        await store.write_bytes("gs://b/k", DATA[:100])  # replaced: another version
        with pytest.raises(ObjectChanged):
            await store.range_sha256(identity, 10, 20)
