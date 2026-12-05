"""The URL import worker's safeguards: resume only with proven continuity, bounded and cancellable
staging, safe archive names, a bounded MD5 sidecar, and restart from the durable manifest.

Uses the worker's storage and manifest seams with in-memory fakes; the HTTP client is a scripted
stand-in with the production client's ``stream`` shape.
"""

from __future__ import annotations

import hashlib
import io
import tarfile
from dataclasses import dataclass, field

import httpcore
import pytest

from app.exceptions import ValidationError
from app.workers.reference_importer import (
    Chunk,
    ImportCancelled,
    ImporterConfig,
    InMemoryManifest,
    ReferenceImporter,
)
from tests.support.reference_imports import FakeImportStorage, StorageCrash

URL = "https://ftp.example.org/data/refs/genome.fa"
BUCKET = "bioaf-references-test"
PREFIX = "genome/grch38/v1/op123/"


@dataclass
class _Resp:
    status_code: int = 200
    body: bytes = b""
    headers: dict = field(default_factory=dict)
    drop_after: int | None = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def iter_bytes(self, chunk_size=None):
        size = chunk_size or 64 * 1024
        end = len(self.body) if self.drop_after is None else self.drop_after
        for i in range(0, end, size):
            yield self.body[i : min(i + size, end)]
        if self.drop_after is not None:
            raise httpcore.RemoteProtocolError("peer closed connection")


class _Script:
    """Answers each GET with the next scripted response; records the request headers."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.requests: list[tuple[str, dict]] = []

    def stream(self, method, url, *, headers=None, follow_redirects=False):
        assert follow_redirects is False
        self.requests.append((url, dict(headers or {})))
        nxt = self.responses.pop(0)
        return nxt(url, dict(headers or {})) if callable(nxt) else nxt


def _config(**kw):
    base = dict(
        reference_id=1,
        source_url=URL,
        gcs_bucket=BUCKET,
        gcs_prefix=PREFIX,
        operation_id="op123",
        organization_id=7,
        chunk_bytes=64 * 1024,
    )
    base.update(kw)
    return ImporterConfig(**base)


def _run(http, storage=None, manifest=None, **kw):
    storage = storage or FakeImportStorage()
    events: list[dict] = []
    result = ReferenceImporter(
        _config(**kw), http_client=http, storage=storage, callback=lambda **e: events.append(e), manifest=manifest
    ).run()
    return result, storage, events


def _outputs(storage):
    return {k: v.data for k, v in storage.blobs.get(BUCKET, {}).items() if k.startswith(PREFIX)}


def _staged(storage):
    return [k for k in storage.blobs.get(BUCKET, {}) if k.startswith("_staging/")]


PAYLOAD = bytes(range(256)) * 1024  # 256 KiB


# ---------------------------------------------------------------------------
# Resume with proven continuity only
# ---------------------------------------------------------------------------


def test_a_resume_sends_if_range_with_the_strong_etag_and_completes(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda *_: None)
    http = _Script(
        _Resp(200, PAYLOAD, {"content-length": str(len(PAYLOAD)), "etag": '"v1"'}, drop_after=100_000),
        _Resp(
            206,
            PAYLOAD[100_000:],
            {"content-range": f"bytes 100000-{len(PAYLOAD) - 1}/{len(PAYLOAD)}", "etag": '"v1"'},
        ),
    )
    result, storage, _ = _run(http)
    assert http.requests[1][1]["Range"] == "bytes=100000-"
    assert http.requests[1][1]["If-Range"] == '"v1"'
    assert _outputs(storage) == {f"{PREFIX}genome.fa": PAYLOAD}
    assert _staged(storage) == []
    assert result.files[0].md5 == hashlib.md5(PAYLOAD).hexdigest()


def test_a_weak_etag_is_never_used_to_resume(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda *_: None)
    http = _Script(
        _Resp(200, PAYLOAD, {"content-length": str(len(PAYLOAD)), "etag": 'W/"v1"'}, drop_after=70_000),
        _Resp(206, PAYLOAD[70_000:], {"content-range": f"bytes 70000-{len(PAYLOAD) - 1}/{len(PAYLOAD)}"}),
    )
    _run(http)
    assert "If-Range" not in http.requests[1][1]


def test_a_changed_source_during_resume_restarts_from_zero_and_never_mixes_versions(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda *_: None)
    new = b"N" * len(PAYLOAD)
    http = _Script(
        _Resp(200, PAYLOAD, {"content-length": str(len(PAYLOAD)), "etag": '"v1"'}, drop_after=100_000),
        # If-Range found a different version: the server sends the whole new body.
        _Resp(200, new, {"content-length": str(len(new)), "etag": '"v2"'}),
    )
    _, storage, _ = _run(http)
    assert _outputs(storage) == {f"{PREFIX}genome.fa": new}
    assert _staged(storage) == []


@pytest.mark.parametrize(
    "content_range",
    ["bytes 0-99999/262144", "bytes 100000-262143/999999", "garbage", None],
)
def test_a_resume_whose_range_does_not_continue_the_staged_bytes_starts_over(monkeypatch, content_range):
    monkeypatch.setattr("time.sleep", lambda *_: None)
    bad_headers = {"content-range": content_range} if content_range else {}
    http = _Script(
        _Resp(200, PAYLOAD, {"content-length": str(len(PAYLOAD))}, drop_after=100_000),
        _Resp(206, PAYLOAD[100_000:], bad_headers),
        _Resp(200, PAYLOAD, {"content-length": str(len(PAYLOAD))}),
    )
    _, storage, _ = _run(http)
    assert "Range" not in http.requests[2][1]  # a fresh attempt from byte zero
    assert _outputs(storage) == {f"{PREFIX}genome.fa": PAYLOAD}


def test_a_response_shorter_than_its_declared_length_is_resumed(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda *_: None)
    http = _Script(
        _Resp(200, PAYLOAD[:150_000], {"content-length": str(len(PAYLOAD))}),  # ends early, no error
        _Resp(206, PAYLOAD[150_000:], {"content-range": f"bytes 150000-{len(PAYLOAD) - 1}/{len(PAYLOAD)}"}),
    )
    _, storage, _ = _run(http)
    assert http.requests[1][1]["Range"] == "bytes=150000-"
    assert _outputs(storage) == {f"{PREFIX}genome.fa": PAYLOAD}


def test_a_source_of_unknown_length_imports(monkeypatch):
    http = _Script(_Resp(200, PAYLOAD, {}))
    _, storage, _ = _run(http)
    assert _outputs(storage) == {f"{PREFIX}genome.fa": PAYLOAD}


def test_retries_are_exhausted_and_the_import_fails_with_nothing_staged(monkeypatch):
    sleeps: list[float] = []
    monkeypatch.setattr("time.sleep", lambda s: sleeps.append(s))
    http = _Script(*[_Resp(200, PAYLOAD, {}, drop_after=0) for _ in range(3)])
    with pytest.raises(ConnectionError):
        _run(http)
    assert sleeps == [5.0, 10.0]


# ---------------------------------------------------------------------------
# Upstream MD5 sidecar
# ---------------------------------------------------------------------------


def test_an_oversized_md5_file_is_refused_and_nothing_is_written(monkeypatch):
    storage = FakeImportStorage()
    http = _Script(
        _Resp(200, PAYLOAD, {"content-length": str(len(PAYLOAD))}),
        _Resp(200, b"0" * 200_000, {}),
    )
    with pytest.raises(ValidationError, match="too large"):
        _run(http, storage, source_md5_url=URL + ".md5", auth_header="Bearer secret")
    assert storage.blobs == {}
    assert "Authorization" not in http.requests[1][1]


# ---------------------------------------------------------------------------
# Archive members
# ---------------------------------------------------------------------------


def _tar(entries) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        for name, kind, data in entries:
            info = tarfile.TarInfo(name)
            info.type = kind
            if kind in (tarfile.SYMTYPE, tarfile.LNKTYPE, tarfile.CHRTYPE):
                info.linkname = "/etc/passwd" if kind != tarfile.CHRTYPE else ""
                tf.addfile(info)
            else:
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


@pytest.mark.parametrize(
    "bad",
    [
        ("../../escape.txt", tarfile.REGTYPE, b"x"),
        ("/abs.txt", tarfile.REGTYPE, b"x"),
        ("link.txt", tarfile.SYMTYPE, b""),
        ("A.txt", tarfile.REGTYPE, b"dup"),  # collides with "a.txt" after case folding
        ("a.txt", tarfile.REGTYPE, b"dup"),  # repeated member
        ("hard.txt", tarfile.LNKTYPE, b""),  # a hard link
        ("dev", tarfile.CHRTYPE, b""),  # a special entry
        ("%2e%2e/escape.txt", tarfile.REGTYPE, b"x"),  # an encoded traversal alias
        ("x\\..\\escape.txt", tarfile.REGTYPE, b"x"),  # backslash traversal
    ],
)
def test_an_unsafe_or_repeated_archive_member_stops_the_import_without_escaping_its_prefix(bad):
    archive = _tar([("a.txt", tarfile.REGTYPE, b"first"), bad])
    storage = FakeImportStorage()
    http = _Script(_Resp(200, archive, {"content-length": str(len(archive))}))
    with pytest.raises(ValidationError):
        _run(http, storage, source_url="https://ftp.example.org/pack.tar", extract_mode="tar")
    keys = list(storage.blobs.get(BUCKET, {}))
    assert all(k.startswith(PREFIX) for k in keys), keys
    assert _outputs(storage).get(f"{PREFIX}a.txt") == b"first"  # never overwritten
    assert _staged(storage) == []


def test_safe_nested_members_and_directory_entries_import():
    archive = _tar(
        [("./idx/", tarfile.DIRTYPE, b""), ("./idx/SA", tarfile.REGTYPE, b"sa"), ("g.fa", tarfile.REGTYPE, b"g")]
    )
    http = _Script(_Resp(200, archive, {"content-length": str(len(archive))}))
    result, storage, _ = _run(http, source_url="https://ftp.example.org/pack.tar", extract_mode="tar")
    assert _outputs(storage) == {f"{PREFIX}idx/SA": b"sa", f"{PREFIX}g.fa": b"g"}
    assert sorted(f.filename for f in result.files) == ["g.fa", "idx/SA"]


def test_outputs_carry_the_owner_tags_of_their_upload_record():
    http = _Script(_Resp(200, PAYLOAD, {}))
    result, storage, _ = _run(http)
    tags = storage.blobs[BUCKET][f"{PREFIX}genome.fa"].metadata
    assert tags == {"bioaf-upload-id": result.files[0].token, "bioaf-organization-id": "7"}


# ---------------------------------------------------------------------------
# Cancellation and restart
# ---------------------------------------------------------------------------


def test_cancellation_stops_between_chunks_and_removes_what_was_staged():
    manifest = InMemoryManifest()
    storage = FakeImportStorage()
    written = []
    real_write = storage.write_chunk

    def write_then_cancel(uri, data):
        version = real_write(uri, data)
        written.append(uri)
        if len(written) == 2:
            manifest.cancel = True
        return version

    storage.write_chunk = write_then_cancel  # type: ignore[method-assign]
    http = _Script(_Resp(200, PAYLOAD, {"content-length": str(len(PAYLOAD))}))
    with pytest.raises(ImportCancelled):
        _run(http, storage, manifest)
    assert len(written) == 2  # nothing written after the cancellation was seen
    assert storage.blobs == {}


def test_a_restart_continues_from_the_durable_offset_without_rewriting_staged_chunks(monkeypatch):
    storage = FakeImportStorage()
    manifest = InMemoryManifest()
    manifest.begin_attempt(1, length=len(PAYLOAD), validator='"v1"')
    first = PAYLOAD[: 128 * 1024]
    for ordinal, start in enumerate(range(0, len(first), 64 * 1024)):
        uri = f"gs://{BUCKET}/_staging/reference-imports/op123/1/{ordinal:08d}"
        chunk = Chunk(1, ordinal, start, 64 * 1024, uri)
        manifest.plan_chunk(chunk)
        manifest.chunk_written(chunk, storage.write_chunk(uri, first[start : start + 64 * 1024]))
    storage.chunk_writes.clear()
    http = _Script(
        _Resp(
            206,
            PAYLOAD[128 * 1024 :],
            {"content-range": f"bytes {128 * 1024}-{len(PAYLOAD) - 1}/{len(PAYLOAD)}", "etag": '"v1"'},
        )
    )
    _, storage, _ = _run(http, storage, manifest)
    assert http.requests[0][1]["Range"] == f"bytes={128 * 1024}-"
    assert http.requests[0][1]["If-Range"] == '"v1"'
    assert len(storage.chunk_writes) == 2  # only the remaining 128 KiB
    assert _outputs(storage) == {f"{PREFIX}genome.fa": PAYLOAD}


def test_a_chunk_recorded_but_unconfirmed_is_adopted_from_storage_after_a_restart():
    storage = FakeImportStorage()
    manifest = InMemoryManifest()
    manifest.begin_attempt(1, length=len(PAYLOAD), validator=None)
    uri = f"gs://{BUCKET}/_staging/reference-imports/op123/1/00000000"
    manifest.plan_chunk(Chunk(1, 0, 0, 64 * 1024, uri))
    storage.write_chunk(uri, PAYLOAD[: 64 * 1024])  # the write landed; its reply was lost
    http = _Script(
        _Resp(206, PAYLOAD[64 * 1024 :], {"content-range": f"bytes {64 * 1024}-{len(PAYLOAD) - 1}/{len(PAYLOAD)}"})
    )
    _, storage, _ = _run(http, storage, manifest)
    assert http.requests[0][1]["Range"] == f"bytes={64 * 1024}-"
    assert _outputs(storage) == {f"{PREFIX}genome.fa": PAYLOAD}


def test_an_output_already_stored_by_an_earlier_run_is_not_written_again():
    archive = _tar([("a.txt", tarfile.REGTYPE, b"aaa"), ("b.txt", tarfile.REGTYPE, b"bbb")])
    storage = FakeImportStorage()
    manifest = InMemoryManifest()
    done = manifest.output("a.txt", f"gs://{BUCKET}/{PREFIX}a.txt")
    stored = storage.upload_output(done.uri, io.BytesIO(b"aaa"), {"bioaf-upload-id": done.token})
    manifest.output_stored(done, stored)
    uploads = []
    real = storage.upload_output

    def recording(uri, reader, metadata, **kw):
        uploads.append(uri)
        return real(uri, reader, metadata, **kw)

    storage.upload_output = recording  # type: ignore[method-assign]
    http = _Script(_Resp(200, archive, {"content-length": str(len(archive))}))
    _run(http, storage, manifest, source_url="https://ftp.example.org/pack.tar", extract_mode="tar")
    assert uploads == [f"gs://{BUCKET}/{PREFIX}b.txt"]


def test_names_equal_after_unicode_normalization_are_one_name():
    archive = _tar([("cafe\u0301.txt", tarfile.REGTYPE, b"1"), ("caf\u00e9.txt", tarfile.REGTYPE, b"2")])
    storage = FakeImportStorage()
    http = _Script(_Resp(200, archive, {"content-length": str(len(archive))}))
    with pytest.raises(ValidationError, match="more than once"):
        _run(http, storage, source_url="https://ftp.example.org/pack.tar", extract_mode="tar")


def test_a_high_expansion_gzip_and_a_large_member_stream_with_bounded_reads():
    import gzip as gz

    big = b"\0" * (20 * 1024 * 1024)  # 20 MiB that compresses to a few KiB
    body = gz.compress(big)
    storage = FakeImportStorage(upload_read_size=256 * 1024)
    http = _Script(_Resp(200, body, {"content-length": str(len(body))}))
    _run(http, storage, source_url="https://ftp.example.org/zeros.bin.gz", extract_mode="gzip")
    assert len(_outputs(storage)[f"{PREFIX}zeros.bin"]) == len(big)
    assert storage.largest_upload_read <= 256 * 1024

    member = bytes(range(256)) * 8192  # 2 MiB member, larger than the 64 KiB chunks
    archive = _tar([("big.bin", tarfile.REGTYPE, member)])
    storage = FakeImportStorage(upload_read_size=128 * 1024)
    http = _Script(_Resp(200, archive, {"content-length": str(len(archive))}))
    _run(http, storage, source_url="https://ftp.example.org/pack.tar", extract_mode="tar")
    assert _outputs(storage)[f"{PREFIX}big.bin"] == member
    assert all(size <= 64 * 1024 for _uri, size in storage.chunk_writes)


def test_cancellation_during_extraction_stops_before_the_next_member():
    archive = _tar([("a.txt", tarfile.REGTYPE, b"a" * 1000), ("b.txt", tarfile.REGTYPE, b"b" * 1000)])
    manifest = InMemoryManifest()
    storage = FakeImportStorage()
    real = storage.upload_output

    def upload_then_cancel(uri, reader, metadata, **kw):
        stored = real(uri, reader, metadata, **kw)
        manifest.cancel = True
        return stored

    storage.upload_output = upload_then_cancel  # type: ignore[method-assign]
    http = _Script(_Resp(200, archive, {"content-length": str(len(archive))}))
    with pytest.raises(ImportCancelled):
        _run(http, storage, manifest, source_url="https://ftp.example.org/pack.tar", extract_mode="tar")
    assert set(_outputs(storage)) == {f"{PREFIX}a.txt"}  # nothing written after the cancellation
    assert _staged(storage) == []


def test_the_staged_source_reader_fills_every_read_across_chunk_boundaries_for_a_real_boto3_transfer():
    """boto3 takes a short read as the last part: a read that crosses a staged-chunk boundary must
    still return everything asked for, or an S3 import would store a truncated file."""
    import boto3
    from boto3.s3.transfer import TransferConfig

    from app.workers.reference_importer import Chunk, _ChunkReader, _CountingReader

    pieces = {"first": b"A" * 100_000, "second": b"B" * 200_000}

    class Store:
        def read_chunk(self, uri, version, size):
            return pieces[uri]

    reader = _CountingReader(
        _ChunkReader(
            Store(),
            [Chunk(1, 0, 0, 100_000, "first", "v1"), Chunk(1, 1, 100_000, 200_000, "second", "v2")],
            lambda: False,
        )
    )
    client = boto3.client("s3", region_name="us-east-1", aws_access_key_id="k", aws_secret_access_key="s")
    sent = []

    def put_object(**kwargs):
        sent.append(kwargs["Body"].read())
        return {"ETag": '"e"'}

    client.put_object = put_object
    client.upload_fileobj(reader, "b", "k", Config=TransferConfig(multipart_chunksize=8 * 1024 * 1024))
    assert b"".join(sent) == b"".join(pieces.values())
    assert reader.tell() == 300_000


# ---------------------------------------------------------------------------
# Bounded manifest work and ownership
# ---------------------------------------------------------------------------


class _CountingManifest(InMemoryManifest):
    """Counts the chunk records each manifest read hands the worker."""

    def __init__(self):
        super().__init__()
        self.rows_read = 0

    def _counted(self, rows):
        for row in rows:
            self.rows_read += 1
            yield row

    def chunks(self, attempt):
        return self._counted(super().chunks(attempt))

    def stale_chunks(self, attempt):
        return self._counted(super().stale_chunks(attempt))


def test_staging_many_chunks_reads_the_chunk_manifest_a_bounded_number_of_times_per_chunk():
    """Registering each chunk must not reread the whole manifest (that is quadratic in its size)."""
    n = 200
    data = bytes(range(200)) * 4
    manifest = _CountingManifest()
    _run(_Script(_Resp(200, data, {"content-length": str(len(data))})), manifest=manifest, chunk_bytes=4)
    assert len(InMemoryManifest.chunks(manifest, 1)) == n
    assert manifest.rows_read <= 5 * n


def test_a_resume_whose_staged_chunks_have_a_gap_starts_the_source_again():
    data = b"AAAABBBBCCCC"
    manifest = InMemoryManifest()
    storage = FakeImportStorage()
    with pytest.raises(Exception):
        _run(
            _Script(_Resp(200, data, {"content-length": "12"}, drop_after=8), *[_Resp(500)] * 10),
            storage=storage,
            manifest=manifest,
            chunk_bytes=4,
        )
    # Rebuild the staged state as a crash would leave it: two chunks written, the first one lost.
    manifest = InMemoryManifest()
    manifest.begin_attempt(1, length=12, validator=None)
    for ordinal, (offset, piece) in enumerate(((0, b"AAAA"), (4, b"BBBB"))):
        uri = f"gs://{BUCKET}/_staging/reference-imports/op123/1/{ordinal:08d}"
        chunk = Chunk(1, ordinal, offset, 4, uri)
        manifest.plan_chunk(chunk)
        manifest.chunk_written(chunk, storage.write_chunk(uri, piece))
    first = InMemoryManifest.chunks(manifest, 1)[0]
    storage.remove(first.uri, first.version)
    manifest.chunk_removed(first)

    http = _Script(_Resp(200, data, {"content-length": "12"}))
    result, storage, _ = _run(http, storage=storage, manifest=manifest, chunk_bytes=4)

    assert "Range" not in http.requests[0][1]  # never resumed past the gap
    assert _outputs(storage)[PREFIX + "genome.fa"] == data


def test_cancellation_stops_a_high_expansion_output_within_one_staging_chunk_of_reads():
    """A small compressed source can expand to a huge file: cancellation is checked while the output
    streams to storage, not only between source chunks and archive members."""
    import gzip

    chunk = 1024 * 1024
    source = gzip.compress(b"A" * (24 * chunk))
    manifest = InMemoryManifest()

    class Store(FakeImportStorage):
        bytes_sent = 0

        def upload_output(self, uri, reader, metadata, **kw):
            real_read = reader.read

            def read(size=-1):
                piece = real_read(size)
                self.bytes_sent += len(piece)
                if self.bytes_sent >= 2 * chunk:
                    manifest.cancel = True
                return piece

            reader.read = read
            return super().upload_output(uri, reader, metadata, **kw)

    store = Store(upload_read_size=chunk)
    with pytest.raises(ImportCancelled):
        _run(
            _Script(_Resp(200, source, {"content-length": str(len(source))})),
            storage=store,
            manifest=manifest,
            chunk_bytes=chunk,
            extract_mode="gzip",
            source_url="https://ftp.example.org/genome.fa.gz",
        )
    assert store.bytes_sent <= 4 * chunk


# ---------------------------------------------------------------------------
# Every output is written with its exact size, within the shared ceiling
# ---------------------------------------------------------------------------


def test_each_output_is_uploaded_with_its_exact_size_in_every_mode():
    import gzip

    plain = b"ACGT" * 1000
    _r, storage, _e = _run(_Script(_Resp(200, plain, {"content-length": str(len(plain))})))
    assert storage.declared_sizes[f"gs://{BUCKET}/{PREFIX}genome.fa"] == len(plain)

    packed = gzip.compress(plain * 50)
    _r, storage, _e = _run(
        _Script(_Resp(200, packed, {"content-length": str(len(packed))})),
        extract_mode="gzip",
        source_url="https://ftp.example.org/data/refs/genome.fa.gz",
        chunk_bytes=1024,
    )
    assert storage.declared_sizes[f"gs://{BUCKET}/{PREFIX}genome.fa"] == len(plain) * 50

    archive = _tar([("a.fa", tarfile.REGTYPE, b"AAAA"), ("idx/b.bin", tarfile.REGTYPE, b"B" * 5000)])
    _r, storage, _e = _run(
        _Script(_Resp(200, archive, {"content-length": str(len(archive))})),
        extract_mode="tar",
        source_url="https://ftp.example.org/data/refs/bundle.tar",
    )
    assert storage.declared_sizes[f"gs://{BUCKET}/{PREFIX}a.fa"] == 4
    assert storage.declared_sizes[f"gs://{BUCKET}/{PREFIX}idx/b.bin"] == 5000


def test_a_file_larger_than_the_shared_ceiling_is_refused_before_it_is_written(monkeypatch):
    monkeypatch.setattr("app.workers.reference_importer.MAX_STREAM_UPLOAD_BYTES", 10)
    data = b"twelve bytes"
    with pytest.raises(ValidationError, match="up to"):
        _run(_Script(_Resp(200, data, {"content-length": "12"})))


def test_an_output_upload_session_is_recorded_and_a_rerun_aborts_it_before_writing_again():
    data = b"ACGT" * 100
    manifest = InMemoryManifest()
    storage = FakeImportStorage()
    uri = f"gs://{BUCKET}/{PREFIX}genome.fa"
    storage.crash_upload_of.add(uri)
    with pytest.raises(StorageCrash):
        _run(_Script(_Resp(200, data, {"content-length": "400"})), storage=storage, manifest=manifest)
    (recorded,) = [o.session for o in manifest.outputs()]
    assert recorded in storage.open_sessions  # the interrupted session is on record

    storage.crash_upload_of.clear()
    _r, storage, _e = _run(_Script(), storage=storage, manifest=manifest)  # resumes from the staged source

    assert storage.aborted_sessions == [recorded]
    assert storage.open_sessions == {}
    assert [o.session for o in manifest.outputs()] == [None]
    assert _outputs(storage)[PREFIX + "genome.fa"] == data


def test_a_slow_source_that_keeps_sending_renews_the_lease_while_a_chunk_fills(monkeypatch):
    """1 KiB/s never stalls past the read timeout, but fills an 8 MiB chunk far slower than the
    10-minute lease. The lease is renewed on a clock while bytes keep arriving."""
    from app.workers import reference_importer
    from app.workers.reference_importer import LeaseLost

    clock = {"now": 0.0}
    monkeypatch.setattr(reference_importer, "_monotonic", lambda: clock["now"])
    lease = 600.0

    class LeasedManifest(InMemoryManifest):
        expires = lease

        def heartbeat(self):
            if clock["now"] > self.expires:
                raise LeaseLost()
            self.expires = clock["now"] + lease

        def cancelled(self):
            if clock["now"] > self.expires:
                raise LeaseLost()  # the periodic job could have claimed it by now
            return False

    class Slow(_Resp):
        def iter_bytes(self, chunk_size=None):
            for i in range(0, len(self.body), 64 * 1024):
                clock["now"] += 64.0  # 64 KiB at 1 KiB/s
                yield self.body[i : i + 64 * 1024]

    data = b"x" * (1024 * 1024)  # 16 minutes at 1 KiB/s, all within one 8 MiB chunk
    manifest = LeasedManifest()
    _r, storage, _e = _run(
        _Script(Slow(200, data, {"content-length": str(len(data))})), manifest=manifest, chunk_bytes=8 * 1024 * 1024
    )
    assert manifest.state.download_complete
    assert _outputs(storage)[PREFIX + "genome.fa"] == data


@pytest.mark.parametrize("seconds_per_kib", [2.0, 16.0])
def test_a_slow_source_through_real_httpx_keeps_its_lease_while_bytes_arrive(monkeypatch, seconds_per_kib):
    """1 KiB every 16 s never trips the 60 s read timeout but takes 1,024 s to make 64 KiB: the lease
    must follow each network read, not a buffer HTTPX gathers."""
    import httpx

    from app.workers import reference_importer
    from app.workers.reference_importer import LeaseLost

    clock = {"now": 0.0}
    monkeypatch.setattr(reference_importer, "_monotonic", lambda: clock["now"])
    payload = b"x" * (128 * 1024)

    class LeasedManifest(InMemoryManifest):
        expires = 600.0

        def heartbeat(self):
            if clock["now"] > self.expires:
                raise LeaseLost()
            self.expires = clock["now"] + 600.0

        def cancelled(self):
            if clock["now"] > self.expires:
                raise LeaseLost()
            return False

    class Trickle(httpx.SyncByteStream):
        def __iter__(self):
            for offset in range(0, len(payload), 1024):
                clock["now"] += seconds_per_kib
                yield payload[offset : offset + 1024]

    def handle(request):
        return httpx.Response(200, headers={"content-length": str(len(payload))}, stream=Trickle())

    manifest = LeasedManifest()
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        ReferenceImporter(
            _config(), http_client=client, storage=FakeImportStorage(), manifest=manifest, callback=lambda **_: None
        ).run()
    assert manifest.state.download_complete


def test_a_shutdown_while_restoring_staged_chunks_keeps_the_resume_position():
    """Reading staged chunks back after a restart, the server stops again: that interrupts the import,
    it is not a gap in the staging, so the attempt and its offset are kept (no download from zero)."""
    from app.workers.reference_importer import (
        Chunk,
        ImporterConfig,
        ImportInterrupted,
        InMemoryManifest,
        ReferenceImporter,
    )
    from tests.support.reference_imports import FakeImportStorage

    manifest = InMemoryManifest()
    manifest.begin_attempt(1, length=8, validator='"v1"')
    chunk = Chunk(1, 0, 0, 4, "gs://refs/_staging/reference-imports/op/1/00000000")
    manifest.plan_chunk(chunk)
    manifest.chunk_written(chunk, "version-1")
    events: list[dict] = []

    class Stopping(FakeImportStorage):
        def read_chunk(self, *args):
            raise ImportInterrupted()

    class NoSource:
        def stream(self, *args, **kwargs):
            raise AssertionError("nothing is downloaded while the server stops")

    config = ImporterConfig(
        reference_id=1,
        source_url="https://refs.example/genome.fa",
        gcs_bucket="refs",
        gcs_prefix="genome/x/v1/op/",
        operation_id="op",
    )
    importer = ReferenceImporter(
        config, http_client=NoSource(), storage=Stopping(), manifest=manifest, callback=lambda **e: events.append(e)
    )
    with pytest.raises(ImportInterrupted):
        importer.run()
    assert (manifest.state.attempt, manifest.state.offset, manifest.state.validator) == (1, 4, '"v1"')
    assert chunk.state == "written"
    assert not any(e.get("status") == "failed" for e in events)


def test_a_long_download_whose_connection_drops_repeatedly_while_progressing_completes(monkeypatch):
    """Seen live with a large genome from a host that drops connections: each drop after progress is a
    fresh start of the retry budget. Only consecutive drops with no progress exhaust it."""
    monkeypatch.setattr("time.sleep", lambda *_: None)
    n = len(PAYLOAD)
    etag = {"etag": '"v1"'}

    def part(start, drop=None):
        return _Resp(206, PAYLOAD[start:], {"content-range": f"bytes {start}-{n - 1}/{n}", **etag}, drop_after=drop)

    http = _Script(
        _Resp(200, PAYLOAD, {"content-length": str(n), **etag}, drop_after=60_000),
        part(60_000, drop=60_000),
        part(120_000, drop=60_000),
        part(180_000, drop=40_000),
        part(220_000),
    )
    result, storage, _ = _run(http)
    assert _outputs(storage) == {f"{PREFIX}genome.fa": PAYLOAD}
    assert result.files[0].md5 == hashlib.md5(PAYLOAD).hexdigest()


def test_the_md5_file_fetch_outlasts_a_burst_of_refused_connections(monkeypatch):
    """Seen live: EBI refused every MD5 file request for over a minute after an 845 MB download had
    finished. The MD5 file is tiny and the download is done, so its fetch waits out a longer burst
    (backoff capped at a minute) before failing the import."""
    import httpx

    sleeps: list[float] = []
    monkeypatch.setattr("time.sleep", lambda s: sleeps.append(s))
    md5 = hashlib.md5(PAYLOAD).hexdigest()

    def refused(url, headers):
        raise httpx.ConnectError("[Errno 111] Connection refused")

    http = _Script(
        _Resp(200, PAYLOAD, {"content-length": str(len(PAYLOAD))}),
        *[refused] * 5,
        _Resp(200, f"{md5}  genome.fa\n".encode(), {}),
    )
    result, _storage, _ = _run(http, source_md5_url=URL + ".md5")
    assert result.files[0].md5 == md5
    assert sleeps == [5.0, 10.0, 20.0, 40.0, 60.0]
