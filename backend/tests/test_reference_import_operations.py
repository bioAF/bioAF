"""Reference Dataset URL imports end to end, the same contract on every cloud.

A URL import is one transfer operation: the source is staged in bounded chunks, each output file is a
checkpoint bound to the dataset and operation, every stored output's MD5 is verified through the
shared checksum owner, and the dataset is finalized once. Failures, cancellation and restarts never
leave an active dataset built from unverified, mixed or another operation's bytes.

Runs against a GCS-like bucket with and without a native MD5 and the real S3 adapter over FakeS3;
the HTTP source is scripted with the production client's ``stream`` shape.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import tarfile
from dataclasses import dataclass, field

import httpcore
import pytest
import pytest_asyncio
from sqlalchemy import select

from app.models.reference_dataset import ReferenceDataset, ReferenceDatasetFile
from app.models.reference_import_progress import ReferenceImportProgress
from app.models.reference_transfer import ReferenceImportChunk, ReferenceTransferOperation
from app.models.upload_checkpoint import UploadCheckpoint
from tests.support.reference_transfers import (
    BASE,
    PROVIDERS,
    REFS,
    auth,
    configure_refs_bucket,
    data_of,
    import_provider,
    settle_all,
)


@dataclass
class _Resp:
    status_code: int = 200
    body: bytes = b""
    headers: dict = field(default_factory=dict)
    drop_after: int | None = None
    crash_after: int | None = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def iter_bytes(self, chunk_size=None):
        size = chunk_size or 64 * 1024
        end = len(self.body)
        for stop_at, exc in ((self.drop_after, "drop"), (self.crash_after, "crash")):
            if stop_at is not None:
                end = stop_at
        for i in range(0, end, size):
            yield self.body[i : min(i + size, end)]
        if self.drop_after is not None:
            raise httpcore.RemoteProtocolError("peer closed connection")
        if self.crash_after is not None:
            raise _Crash()


class _Crash(BaseException):
    """The backend process stops mid-import (nothing in the worker catches it)."""


class _Source:
    def __init__(self, *responses, on_request=None):
        self.responses = list(responses)
        self.requests: list[tuple[str, dict]] = []
        self.on_request = on_request

    def stream(self, method, url, *, headers=None, follow_redirects=False):
        self.requests.append((url, dict(headers or {})))
        if self.on_request:
            self.on_request(url)
        return self.responses.pop(0)


@pytest_asyncio.fixture
async def refs_bucket(session):
    await configure_refs_bucket(session)


@pytest.fixture(params=PROVIDERS)
def store(request, refs_bucket, mode_adapter_factory, monkeypatch):
    monkeypatch.setattr("time.sleep", lambda *_: None)
    with import_provider(request.param, mode_adapter_factory, monkeypatch) as adapter:
        yield request.param, adapter


@pytest.fixture
def no_schedule(monkeypatch):
    scheduled: list = []

    def schedule_import(*, dataset_id, request):
        scheduled.append(dataset_id)
        return f"refimport-{dataset_id}-inproc"

    monkeypatch.setattr(
        "app.services.reference_data_service.ReferenceDataService._schedule_import", staticmethod(schedule_import)
    )
    monkeypatch.setattr(
        "app.services.reference_imports.ReferenceImports._schedule", staticmethod(lambda op_id: scheduled.append(op_id))
    )
    return scheduled


def _serve(monkeypatch, source):
    monkeypatch.setattr("app.services.public_fetch.PublicHttpClient", lambda **_k: source)


async def _start(client, token, **kw):
    body = {
        "name": kw.pop("name", "GENCODE"),
        "category": "annotation",
        "scope": kw.pop("scope", "internal"),
        "version": "v45",
        "source_url": kw.pop("source_url", "https://ftp.example.org/gencode.v45.gtf"),
        "extract": kw.pop("extract", "none"),
        **kw,
    }
    resp = await client.post(f"{BASE}/import", json=body, headers=auth(token))
    assert resp.status_code == 200, resp.text
    return resp.json()["reference_id"]


async def _op(session, reference_id) -> ReferenceTransferOperation:
    return await session.scalar(
        select(ReferenceTransferOperation)
        .where(ReferenceTransferOperation.reference_dataset_id == reference_id)
        .execution_options(populate_existing=True)
    )


async def _run(session, reference_id):
    from app.services.reference_imports import ReferenceImports

    op = await _op(session, reference_id)
    await ReferenceImports.run(op.id)
    return await _op(session, reference_id)


async def _files(session, reference_id):
    rows = await session.execute(
        select(ReferenceDatasetFile)
        .where(ReferenceDatasetFile.reference_dataset_id == reference_id)
        .execution_options(populate_existing=True)
    )
    return {f.filename: f for f in rows.scalars()}


async def _outputs(session, op_id):
    rows = await session.execute(
        select(UploadCheckpoint)
        .where(UploadCheckpoint.reference_operation == op_id)
        .execution_options(populate_existing=True)
    )
    return {cp.filename: cp for cp in rows.scalars()}


async def _live_chunks(session, op_id):
    rows = await session.execute(
        select(ReferenceImportChunk)
        .where(ReferenceImportChunk.operation_id == op_id, ReferenceImportChunk.state != "removed")
        .execution_options(populate_existing=True)
    )
    return list(rows.scalars())


async def _stored(adapter, uri):
    try:
        return await adapter.read_bytes(uri)
    except Exception:
        return None


def _tgz(members: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, body in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(body)
            tf.addfile(info, io.BytesIO(body))
    return buf.getvalue()


# ---------------------------------------------------------------------------
# Completed imports
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_import_is_saved_with_the_md5_of_exactly_its_stored_file(
    client, comp_bio_token, session, store, no_schedule, monkeypatch
):
    _name, adapter = store
    data = data_of(300_000)
    _serve(monkeypatch, _Source(_Resp(200, data, {"content-length": str(len(data))})))
    reference_id = await _start(client, comp_bio_token)
    op = await _run(session, reference_id)

    assert op.state == "completed"
    dataset = await session.get(ReferenceDataset, reference_id, populate_existing=True)
    assert dataset.status == "active"
    files = await _files(session, reference_id)
    assert set(files) == {"gencode.v45.gtf"}
    assert files["gencode.v45.gtf"].md5_checksum == hashlib.md5(data).hexdigest()
    assert files["gencode.v45.gtf"].size_bytes == len(data)
    assert files["gencode.v45.gtf"].storage_uri.endswith(f"/{op.id}/gencode.v45.gtf")
    assert await _stored(adapter, files["gencode.v45.gtf"].storage_uri) == data
    assert dataset.md5_manifest_json == {"gencode.v45.gtf": hashlib.md5(data).hexdigest()}
    assert {cp.stage for cp in (await _outputs(session, op.id)).values()} == {"filed"}
    assert await _live_chunks(session, op.id) == []
    progress = await session.get(ReferenceImportProgress, reference_id, populate_existing=True)
    assert progress.status == "active"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["gzip", "tar.gz"])
async def test_extracted_files_are_each_verified_and_saved(
    client, comp_bio_token, session, store, no_schedule, monkeypatch, mode
):
    _name, adapter = store
    if mode == "gzip":
        expected = {"genes.gtf": data_of(200_000, seed=3)}
        body = gzip.compress(expected["genes.gtf"])
        url = "https://ftp.example.org/genes.gtf.gz"
    else:
        expected = {"idx/SA": data_of(150_000, seed=1), "genome.fa": data_of(90_000, seed=2)}
        body = _tgz(expected)
        url = "https://ftp.example.org/pack.tar.gz"
    _serve(monkeypatch, _Source(_Resp(200, body, {"content-length": str(len(body))})))
    reference_id = await _start(client, comp_bio_token, source_url=url, extract=mode)
    op = await _run(session, reference_id)
    assert op.state == "completed", op.error_message
    files = await _files(session, reference_id)
    assert {n: f.md5_checksum for n, f in files.items()} == {n: hashlib.md5(d).hexdigest() for n, d in expected.items()}
    for name, data in expected.items():
        assert await _stored(adapter, files[name].storage_uri) == data


# ---------------------------------------------------------------------------
# Failures
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_upstream_md5_mismatch_fails_the_dataset_and_leaves_nothing_staged(
    client, comp_bio_token, session, store, no_schedule, monkeypatch
):
    data = data_of(100_000)
    _serve(
        monkeypatch,
        _Source(_Resp(200, data, {"content-length": str(len(data))}), _Resp(200, b"0" * 32 + b"  x\n", {})),
    )
    reference_id = await _start(client, comp_bio_token, source_md5_url="https://ftp.example.org/x.md5")
    op = await _run(session, reference_id)
    assert op.state == "failed" and "md5" in op.error_message.lower()
    dataset = await session.get(ReferenceDataset, reference_id, populate_existing=True)
    assert dataset.status == "failed"
    assert await _outputs(session, op.id) == {}
    assert await _live_chunks(session, op.id) == []


@pytest.mark.asyncio
async def test_a_refused_destination_fails_the_import_with_a_plain_reason(
    client, comp_bio_token, session, refs_bucket, no_schedule, monkeypatch
):
    from app.services import public_fetch

    monkeypatch.setattr(public_fetch, "_resolve", lambda host, port: ["10.0.0.9"])
    reference_id = await _start(client, comp_bio_token, source_url="https://internal.example/x.fa")
    op = await _run(session, reference_id)
    assert op.state == "failed"
    assert "non-public" in op.error_message
    assert (await session.get(ReferenceDataset, reference_id, populate_existing=True)).status == "failed"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "extra",
    [
        {"source_url": "https://user:pw@ftp.example.org/x.fa"},
        {"source_url": "file:///etc/passwd"},
        {"source_url": "https:no-host"},
        {"source_url": "https://[bad-ipv6/x"},
        {"expected_files": ["../escape"]},
        {"expected_files": ["a.fa", "A.FA"]},
    ],
)
async def test_unsafe_urls_or_names_are_refused_before_anything_is_recorded(
    client, comp_bio_token, session, refs_bucket, no_schedule, extra
):
    body = {
        "name": "Bad",
        "category": "annotation",
        "scope": "internal",
        "version": "v1",
        "source_url": "https://ftp.example.org/x.fa",
        "extract": "none",
        **extra,
    }
    resp = await client.post(f"{BASE}/import", json=body, headers=auth(comp_bio_token))
    assert resp.status_code in (400, 422), resp.text
    session.expire_all()
    assert (await session.execute(select(ReferenceDataset))).scalars().first() is None
    assert no_schedule == []


# ---------------------------------------------------------------------------
# Cancellation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cancelling_during_the_download_stops_the_worker_before_cleanup(
    client, comp_bio_token, session, store, no_schedule, monkeypatch
):
    import asyncio

    from app.services.reference_imports import ReferenceImports

    _name, adapter = store
    loop = asyncio.get_running_loop()
    data = data_of(600_000)
    cancelled = {}

    def cancel_when_requested(url):
        async def cancel():
            resp = await client.post(f"{BASE}/{reference_id}/import-cancel", headers=auth(comp_bio_token))
            cancelled["status"] = resp.status_code

        asyncio.run_coroutine_threadsafe(cancel(), loop).result()

    monkeypatch.setattr("app.workers.reference_importer.CHUNK_BYTES", 64 * 1024)
    source = _Source(_Resp(200, data, {"content-length": str(len(data))}), on_request=cancel_when_requested)
    _serve(monkeypatch, source)
    reference_id = await _start(client, comp_bio_token)
    op = await _op(session, reference_id)
    await ReferenceImports.run(op.id)
    assert cancelled["status"] == 204

    op = await _op(session, reference_id)
    assert op.state == "cancelled"
    assert await session.get(ReferenceDataset, reference_id) is None
    assert await _live_chunks(session, op.id) == []
    await settle_all()
    assert all(cp.stage == "cancelled" for cp in (await _outputs(session, op.id)).values())
    # Nothing of this operation is left in storage.
    listed = await adapter.list_objects(f"{'s3' if _name == 's3' else 'gs'}://{REFS}/")
    assert [o.storage_uri for o in listed if op.id in o.storage_uri] == []


@pytest.mark.asyncio
async def test_a_cancelled_import_with_no_running_worker_is_settled_by_its_next_run(
    client, comp_bio_token, session, store, no_schedule, monkeypatch
):
    from app.services.reference_imports import ReferenceImports

    reference_id = await _start(client, comp_bio_token)
    op = await _op(session, reference_id)
    resp = await client.post(f"{BASE}/{reference_id}/import-cancel", headers=auth(comp_bio_token))
    assert resp.status_code == 204
    assert op.id in no_schedule
    await ReferenceImports.run(op.id)
    assert (await _op(session, reference_id)).state == "cancelled"


# ---------------------------------------------------------------------------
# Restart
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_after_a_restart_the_import_resumes_from_its_durable_offset(
    client, comp_bio_token, session, store, no_schedule, monkeypatch
):
    from app.services.reference_imports import ReferenceImports

    _name, adapter = store
    monkeypatch.setattr("app.workers.reference_importer.CHUNK_BYTES", 64 * 1024)
    data = data_of(400_000)
    headers = {"content-length": str(len(data)), "etag": '"v1"'}
    _serve(monkeypatch, _Source(_Resp(200, data, headers, crash_after=192 * 1024)))
    reference_id = await _start(client, comp_bio_token)
    op = await _op(session, reference_id)
    with pytest.raises(_Crash):
        await ReferenceImports.run(op.id)
    op = await _op(session, reference_id)
    assert op.state == "running" and op.committed_offset == 192 * 1024

    resumed = _Source(
        _Resp(
            206,
            data[192 * 1024 :],
            {"content-range": f"bytes {192 * 1024}-{len(data) - 1}/{len(data)}", "etag": '"v1"'},
        )
    )
    _serve(monkeypatch, resumed)
    scheduled: list[str] = []
    assert await ReferenceImports.resume_due(schedule=scheduled.append) == 1
    await ReferenceImports.run(scheduled[0])
    assert resumed.requests[0][1]["Range"] == f"bytes={192 * 1024}-"
    op = await _op(session, reference_id)
    assert op.state == "completed"
    files = await _files(session, reference_id)
    assert await _stored(adapter, files["gencode.v45.gtf"].storage_uri) == data


@pytest.mark.asyncio
async def test_cancelling_while_stored_md5s_are_read_never_finalizes_and_cleans_up(
    client, comp_bio_token, session, refs_bucket, mode_adapter_factory, no_schedule, monkeypatch
):
    from app.services import upload_digests
    from app.services.reference_imports import ReferenceImports

    with import_provider("gcs_no_native", mode_adapter_factory, monkeypatch) as adapter:
        data = data_of(50_000)
        _serve(monkeypatch, _Source(_Resp(200, data, {"content-length": str(len(data))})))
        reference_id = await _start(client, comp_bio_token)
        op = await _op(session, reference_id)
        op_id = op.id
        real = upload_digests.record_digest

        async def cancel_instead(factory, adapter_, token):
            resp = await client.post(f"{BASE}/{reference_id}/import-cancel", headers=auth(comp_bio_token))
            assert resp.status_code == 204
            return 0

        monkeypatch.setattr(upload_digests, "record_digest", cancel_instead)
        await ReferenceImports.run(op_id)
        monkeypatch.setattr(upload_digests, "record_digest", real)

        assert (await _op_by_id(session, op_id)).state == "cancelled"
        assert await session.get(ReferenceDataset, reference_id, populate_existing=True) is None
        [cp] = (await _outputs(session, op_id)).values()
        await settle_all()
        cp = (await _outputs(session, op_id))["gencode.v45.gtf"]
        assert cp.stage == "cancelled"
        assert not await adapter.exists(cp.source_uri)
        rows = (
            (
                await session.execute(
                    select(ReferenceDatasetFile).where(ReferenceDatasetFile.reference_dataset_id == reference_id)
                )
            )
            .scalars()
            .all()
        )
        assert rows == []


async def _op_by_id(session, op_id):
    return await session.get(ReferenceTransferOperation, op_id, populate_existing=True)
