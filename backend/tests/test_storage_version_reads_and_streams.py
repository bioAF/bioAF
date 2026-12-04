"""Two storage operations the Reference Dataset URL import relies on, on every backend:

- ``read_version``: exactly the bytes of one pinned object version (a staged source chunk), bounded
  in size; a replaced object or a different size is ObjectChanged, never other bytes.
- ``upload_file`` from a stream that cannot seek (a decompressor, an archive member): streamed in
  bounded pieces, never rewound, with its owner metadata.
"""

from __future__ import annotations

import io
from unittest.mock import MagicMock, patch

import pytest

from app.adapters.models import ObjectChanged, ObjectIdentity
from app.adapters.storage.gcs import GcsStorageProvider
from app.settings_contract import ComputeMode
from tests.support.reference_transfers import s3_adapter


class _Stream(io.RawIOBase):
    """A forward-only source, like a gzip or tar member reader."""

    def __init__(self, data: bytes):
        self._data, self._pos, self.largest = data, 0, 0

    def readable(self):
        return True

    def seekable(self):
        return False

    def read(self, n=-1):
        n = len(self._data) - self._pos if n is None or n < 0 else n
        self.largest = max(self.largest, n)
        piece = self._data[self._pos : self._pos + n]
        self._pos += len(piece)
        return piece


# --- S3 ---------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_s3_reads_exactly_the_pinned_version(mode_adapter_factory, monkeypatch):
    adapter = s3_adapter(mode_adapter_factory, monkeypatch)
    first = await adapter.write_bytes_create_only("s3://refs/stage/0", b"chunk-one")
    assert await adapter.read_version(first, max_bytes=1024) == b"chunk-one"

    # A newer version at the key never changes what the pinned version reads as.
    await adapter.write_bytes("s3://refs/stage/0", b"replaced!")
    assert await adapter.read_version(first, max_bytes=1024) == b"chunk-one"

    gone = first.model_copy(update={"version": "versionid:does-not-exist"})
    with pytest.raises(ObjectChanged):
        await adapter.read_version(gone, max_bytes=1024)


@pytest.mark.asyncio
async def test_a_version_larger_than_the_bound_is_never_read(mode_adapter_factory, monkeypatch):
    adapter = s3_adapter(mode_adapter_factory, monkeypatch)
    identity = await adapter.write_bytes_create_only("s3://refs/stage/1", b"x" * 100)
    with pytest.raises(ValueError):
        await adapter.read_version(identity, max_bytes=10)


@pytest.mark.asyncio
async def test_s3_streams_a_forward_only_source_with_its_metadata(mode_adapter_factory, monkeypatch):
    adapter = s3_adapter(mode_adapter_factory, monkeypatch)
    data = bytes(range(256)) * 50_000  # ~12.8 MB, multipart
    source = _Stream(data)
    await adapter.upload_file("s3://refs/genome/op/g.fa", source, metadata={"bioaf-upload-id": "u1"})
    assert await adapter.read_bytes("s3://refs/genome/op/g.fa") == data
    observed = await adapter.inspect_object("s3://refs/genome/op/g.fa")
    assert observed.metadata["bioaf-upload-id"] == "u1"
    call = next(c for c in adapter.fake.calls if c[0] == "upload_fileobj")
    config = call[1]["Config"]
    assert config is not None and config.max_concurrency <= 2
    assert source.largest <= 8 * 1024 * 1024


# --- GCS --------------------------------------------------------------------------------------


@pytest.fixture
def gcs_adapter(mode_adapter_factory, monkeypatch):
    adapter = mode_adapter_factory(GcsStorageProvider, org_slug="t", mode=ComputeMode.KUBERNETES)

    async def none(*_a, **_k):
        return None

    monkeypatch.setattr(adapter, "_get_credentials", none)
    return adapter


def _client_with(blob):
    client, bucket = MagicMock(), MagicMock()
    client.bucket.return_value = bucket
    bucket.blob.return_value = blob
    return client, bucket


@pytest.mark.asyncio
async def test_gcs_streams_a_forward_only_source_in_bounded_resumable_chunks(gcs_adapter):
    blob = MagicMock()
    client, _ = _client_with(blob)
    with patch.object(gcs_adapter, "_get_gcs_client", return_value=client):
        await gcs_adapter.upload_file("gs://refs/g.fa", _Stream(b"abc"), metadata={"bioaf-upload-id": "u1"})
    _, kwargs = blob.upload_from_file.call_args
    assert kwargs.get("rewind") is False
    assert blob.chunk_size % (256 * 1024) == 0 and 256 * 1024 <= blob.chunk_size <= 16 * 1024 * 1024
    assert blob.metadata == {"bioaf-upload-id": "u1"}


@pytest.mark.asyncio
async def test_gcs_reads_exactly_the_pinned_generation(gcs_adapter):
    data = b"0123456789" * 3
    blob = MagicMock()
    blob.download_as_bytes.side_effect = lambda start, end, **_k: data[start : end + 1]
    client, bucket = _client_with(blob)
    identity = ObjectIdentity(uri="gs://refs/stage/0", size_bytes=len(data), version="generation:42")
    with patch.object(gcs_adapter, "_get_gcs_client", return_value=client):
        assert await gcs_adapter.read_version(identity, max_bytes=1024) == data
    assert bucket.blob.call_args.kwargs.get("generation") == 42


# --- local mode (development) -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_local_mode_reads_a_pinned_version_and_refuses_a_replaced_one(monkeypatch, tmp_path):
    monkeypatch.setenv("BIOAF_COMPUTE_MODE", "local")
    from app.adapters.storage import gcs

    monkeypatch.setattr(gcs, "LOCAL_DATA_ROOT", str(tmp_path))
    adapter = GcsStorageProvider(org_slug="t")
    identity = await adapter.write_bytes_create_only("gs://refs/stage/0", b"local-chunk")
    assert await adapter.read_version(identity, max_bytes=1024) == b"local-chunk"
    await adapter.write_bytes("gs://refs/stage/0", b"other bytes")
    with pytest.raises(ObjectChanged):
        await adapter.read_version(identity, max_bytes=1024)
