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
    assert source.largest <= 8 * 1024 * 1024  # one part at a time, never the whole stream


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


# --- the real provider SDKs, not fakes --------------------------------------------------------
#
# The SDKs read a forward-only stream with plain ``read(n)`` calls and treat a short read as the end
# of the object (S3 sends what it has as the last part; GCS finalizes the resumable session), and
# GCS asks the stream for ``tell()``. A decompressor, an archive member, or the staged-chunk reader
# returns short reads whenever a read crosses its own internal boundary.


class _ShortReads(_Stream):
    """Forward-only, no ``tell``, and never returns more than ``step`` bytes per read."""

    def __init__(self, data: bytes, step: int = 100_000):
        super().__init__(data)
        self._step = step

    def read(self, n=-1):
        n = len(self._data) - self._pos if n is None or n < 0 else n
        return super().read(min(n, self._step))

    def tell(self):  # io.RawIOBase.tell would seek; a forward-only reader has no position API
        raise io.UnsupportedOperation("tell")


_LARGE = bytes(range(256)) * 80_000  # ~20 MB: three 8 MiB parts / resumable chunks


@pytest.mark.asyncio
async def test_the_real_boto3_transfer_stores_every_byte_of_a_short_reading_stream(mode_adapter_factory, monkeypatch):
    import boto3

    from app.adapters.storage.s3 import S3StorageProvider

    adapter = mode_adapter_factory(S3StorageProvider, org_slug="t", mode=ComputeMode.KUBERNETES)
    adapter._region = "us-east-1"
    client = boto3.client("s3", region_name="us-east-1", aws_access_key_id="k", aws_secret_access_key="s")
    sent: dict[int, bytes] = {}

    def _bytes(body):
        return body.read() if hasattr(body, "read") else body

    def put_object(**kw):
        sent[1] = _bytes(kw["Body"])
        return {"ETag": '"e"'}

    def upload_part(**kw):
        sent[kw["PartNumber"]] = _bytes(kw["Body"])
        return {"ETag": f'"e{kw["PartNumber"]}"'}

    client.put_object = put_object
    client.create_multipart_upload = lambda **kw: {"UploadId": "u"}
    client.upload_part = upload_part
    client.complete_multipart_upload = lambda **kw: {}
    client.abort_multipart_upload = lambda **kw: {}

    async def creds():
        return None

    monkeypatch.setattr(adapter, "_get_credentials", creds)
    monkeypatch.setattr(adapter, "_get_s3_client", lambda credentials=None: client)
    await adapter.upload_file("s3://refs/g.fa", _ShortReads(_LARGE))
    assert b"".join(sent[k] for k in sorted(sent)) == _LARGE


def _gcs_transport(received: bytearray):
    """The resumable-upload HTTP exchange, answered as Cloud Storage answers it."""
    import json as _json

    import requests

    def reply(status, *, headers=None, body=b""):
        r = requests.Response()
        r.status_code, r._content = status, body
        r.headers.update(headers or {})
        return r

    class Transport(requests.Session):
        is_mtls = False

        def request(self, method, url, data=None, headers=None, timeout=None, **_k):
            if method == "POST":
                return reply(200, headers={"Location": "https://storage.example/upload?upload_id=1"})
            payload = data.read() if hasattr(data, "read") else (data or b"")
            received.extend(payload)
            total = (headers or {}).get("content-range", "").rsplit("/", 1)[-1]
            if total == "*":
                return reply(308, headers={"Range": f"bytes=0-{len(received) - 1}"})
            import base64

            import google_crc32c

            crc = base64.b64encode(google_crc32c.Checksum(bytes(received)).digest()).decode()
            body = {"name": "g.fa", "bucket": "refs", "generation": "1", "size": str(len(received)), "crc32c": crc}
            return reply(200, body=_json.dumps(body).encode())

    return Transport()


@pytest.mark.asyncio
async def test_the_real_gcs_resumable_upload_stores_every_byte_of_a_short_reading_stream(gcs_adapter):
    from google.auth.credentials import AnonymousCredentials
    from google.cloud import storage

    received = bytearray()
    client = storage.Client(project="p", credentials=AnonymousCredentials(), _http=_gcs_transport(received))
    with patch.object(gcs_adapter, "_get_gcs_client", return_value=client):
        await gcs_adapter.upload_file("gs://refs/g.fa", _ShortReads(_LARGE))
    assert bytes(received) == _LARGE


def _recording_boto3_client(sent: dict, calls: list):
    import boto3

    client = boto3.client("s3", region_name="us-east-1", aws_access_key_id="k", aws_secret_access_key="s")

    def put_object(**kw):
        calls.append(("put_object", kw))
        sent[1] = kw["Body"].read() if hasattr(kw["Body"], "read") else kw["Body"]
        return {"ETag": '"e"'}

    def create_multipart_upload(**kw):
        calls.append(("create_multipart_upload", kw))
        return {"UploadId": "u"}

    def upload_part(**kw):
        if kw["PartNumber"] > 10_000:
            raise AssertionError(f"S3 refuses part {kw['PartNumber']}: at most 10,000 parts")
        body = kw["Body"]
        sent[kw["PartNumber"]] = body.read() if hasattr(body, "read") else body
        return {"ETag": f'"e{kw["PartNumber"]}"'}

    def complete_multipart_upload(**kw):
        calls.append(("complete_multipart_upload", kw))
        return {}

    def abort_multipart_upload(**kw):
        calls.append(("abort_multipart_upload", kw))
        return {}

    client.put_object = put_object
    client.create_multipart_upload = create_multipart_upload
    client.upload_part = upload_part
    client.complete_multipart_upload = complete_multipart_upload
    client.abort_multipart_upload = abort_multipart_upload
    return client


def _s3_with_client(mode_adapter_factory, monkeypatch, client):
    from app.adapters.storage.s3 import S3StorageProvider

    adapter = mode_adapter_factory(S3StorageProvider, org_slug="t", mode=ComputeMode.KUBERNETES)
    adapter._region = "us-east-1"

    async def creds():
        return None

    monkeypatch.setattr(adapter, "_get_credentials", creds)
    monkeypatch.setattr(adapter, "_get_s3_client", lambda credentials=None: client)
    return adapter


@pytest.mark.asyncio
async def test_a_forward_only_s3_upload_grows_its_parts_to_stay_within_the_part_limit(
    mode_adapter_factory, monkeypatch
):
    """S3 allows 10,000 parts. A stream of unknown size starts with small parts and grows them, so a
    file far larger than 10,000 first-size parts still fits (scaled down: 1-byte first parts)."""
    from app.adapters.storage import s3

    monkeypatch.setattr(s3, "STREAM_FIRST_PART_BYTES", 1)
    sent: dict[int, bytes] = {}
    calls: list = []
    adapter = _s3_with_client(mode_adapter_factory, monkeypatch, _recording_boto3_client(sent, calls))
    data = bytes(range(256)) * 3_900  # 998,400 bytes: ~100x more than 10,000 first-size parts
    await adapter.upload_file(
        "s3://refs/g.fa", _ShortReads(data, step=777), content_type="text/plain", metadata={"bioaf-upload-id": "u1"}
    )

    assert max(sent) <= 10_000
    assert b"".join(sent[k] for k in sorted(sent)) == data
    created = next(kw for name, kw in calls if name == "create_multipart_upload")
    assert created["Metadata"] == {"bioaf-upload-id": "u1"} and created["ContentType"] == "text/plain"
    done = next(kw for name, kw in calls if name == "complete_multipart_upload")
    assert [p["PartNumber"] for p in done["MultipartUpload"]["Parts"]] == sorted(sent)


@pytest.mark.asyncio
async def test_a_small_forward_only_s3_upload_is_one_object_write(mode_adapter_factory, monkeypatch):
    sent: dict[int, bytes] = {}
    calls: list = []
    adapter = _s3_with_client(mode_adapter_factory, monkeypatch, _recording_boto3_client(sent, calls))
    await adapter.upload_file("s3://refs/g.fa", _ShortReads(b"small", step=2), metadata={"bioaf-upload-id": "u1"})
    assert [name for name, _ in calls] == ["put_object"]
    assert sent[1] == b"small"


@pytest.mark.asyncio
async def test_a_forward_only_s3_upload_that_fails_mid_stream_is_aborted(mode_adapter_factory, monkeypatch):
    from app.adapters.storage import s3

    monkeypatch.setattr(s3, "STREAM_FIRST_PART_BYTES", 4)
    sent: dict[int, bytes] = {}
    calls: list = []
    adapter = _s3_with_client(mode_adapter_factory, monkeypatch, _recording_boto3_client(sent, calls))

    class Failing(_ShortReads):
        def read(self, n=-1):
            if self._pos >= 10:
                raise ConnectionError("source dropped")
            return super().read(n)

    with pytest.raises(ConnectionError):
        await adapter.upload_file("s3://refs/g.fa", Failing(b"x" * 40, step=4))
    assert "abort_multipart_upload" in [name for name, _ in calls]
    assert "complete_multipart_upload" not in [name for name, _ in calls]
