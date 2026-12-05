"""Reference Dataset URL import worker: bounded object staging, resumable download, streamed extraction.

Runs in one admitted worker thread per import (``ReferenceImports`` schedules it). Every effect
goes through three injected seams, so the same worker runs against real storage and a durable
manifest in production and against in-memory fakes in tests:

- ``http_client.stream(method, url, headers=..., follow_redirects=False)``: production passes
  ``public_fetch.PublicHttpClient`` (public destinations only, every redirect re-checked, pinned
  connections, finite timeouts, credentials kept on their origin).
- ``storage`` (``ImportStorage``): create-only chunk writes, pinned chunk reads, guarded removal,
  streamed output uploads, and object observation.
- ``manifest`` (``ImportManifest``): the durable record of source chunks and output files.

Download. The source is staged in object storage in sequential chunks of at most ``chunk_bytes``
(8 MiB), one write in flight, under the operation's own staging prefix outside the dataset's files.
Each chunk's place is recorded before it is written and its pinned version after; the resume offset
only counts written chunks. Bytes received before a connection drops are committed as a short
chunk, then the download resumes with ``Range`` (plus ``If-Range`` when the source gave a strong
ETag or a Last-Modified date). A resume is accepted only as a ``206`` whose ``Content-Range`` starts
at the committed offset and reports the same total length (and, with a validator, the same
validator). Anything else (an ignored Range, a changed validator, a malformed range) starts a new
attempt from byte zero and removes the previous attempt's chunks: different source versions are
never combined. A response shorter than its declared length is a transient failure. Three attempts,
5 s then 10 s apart. No local disk is used: memory holds one chunk and fixed read buffers.

Verification and extraction. The optional upstream MD5 is checked against the whole downloaded
source before any output is written. Then the chunks are replayed in order (pinned reads) into
``none`` (one output), ``gzip`` (incremental decompression) or ``tar``/``tar.gz`` (each regular
member streamed to its own output). Every output name passes the one reference path policy;
traversal, links, special entries and repeated names stop the import. Each output is registered
(its checkpoint committed) before its upload and observed after, so a lost reply is reconciled
from storage and the owner tags on the object. An output already stored by an earlier run of the
same operation is not written again. Cancellation is checked between chunks and members.

The MD5 of each stored output is the shared checksum owner's job (``upload_digests``); the worker
reports storage's own trustworthy MD5 when there is one. Staged chunks are removed once every output
is stored, or when the import fails or is cancelled.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import itertools
import logging
import re
import tarfile
import time
from dataclasses import dataclass, field
from collections.abc import Iterable
from typing import Callable, Literal, Protocol
from urllib.parse import unquote, urlparse

from app.adapters.models import MAX_STREAM_UPLOAD_BYTES
from app.exceptions import ValidationError

logger = logging.getLogger("bioaf.reference_importer")

# Retry policy for transient network failures: three attempts, 5 s then 10 s apart.
_MAX_ATTEMPTS = 3
_BACKOFF_BASE_SECONDS = 5.0
# The MD5 file is tiny and fetched only after the whole download: it waits out a longer burst of
# refused connections (5, 10, 20, 40, 60 s) rather than losing a finished download to one.
_MD5_MAX_ATTEMPTS = 6
_BACKOFF_MAX_SECONDS = 60.0
# Bytes per staged source chunk; one chunk write in flight per import.
CHUNK_BYTES = 8 * 1024 * 1024
# The upstream MD5 sidecar is small; anything larger is not an MD5 file.
MAX_MD5_SIDECAR_BYTES = 64 * 1024
# One network read.
_READ_BYTES = 64 * 1024
# While a staging chunk fills, the lease (10 minutes) is renewed at least this often. A source may
# send as slowly as it likes as long as it never stalls past the read timeout (60 s).
HEARTBEAT_SECONDS = 60.0
_monotonic = time.monotonic  # a seam for tests


def _build_transient_network_exceptions() -> tuple[type[BaseException], ...]:
    """Connection blips worth another attempt (httpx and httpcore both, plus OS-level errors)."""
    excs: list[type[BaseException]] = [ConnectionError, TimeoutError, OSError]
    try:
        import httpx

        excs.extend(
            [
                httpx.RemoteProtocolError,
                httpx.ConnectError,
                httpx.ReadError,
                httpx.WriteError,
                httpx.TimeoutException,
            ]
        )
    except ImportError:  # pragma: no cover
        pass
    try:
        import httpcore

        excs.extend(
            [
                httpcore.RemoteProtocolError,
                httpcore.ConnectError,
                httpcore.ReadError,
                httpcore.WriteError,
                httpcore.TimeoutException,
            ]
        )
    except ImportError:  # pragma: no cover
        pass
    return tuple(excs)


_TRANSIENT_NETWORK_EXCEPTIONS = _build_transient_network_exceptions()


class Md5MismatchError(Exception):
    pass


class LeaseLost(Exception):
    """Another worker owns this import now (this one's lease expired). Stop at once and touch
    nothing: the new owner decides what to keep and what to remove."""


class ImportInterrupted(Exception):
    """The server is stopping (a restart or upgrade): stop at once and keep everything staged and
    stored, so the import resumes from it after the restart. Never a failure and never a cleanup."""


class ImportCancelled(Exception):
    """The operation was cancelled: the worker stopped writing."""


class _Truncated(ConnectionError):
    """The source ended before the length it declared."""


class _RestartSource(Exception):
    """Continuity with the bytes already staged cannot be established: start from byte zero."""


@dataclass
class ImporterConfig:
    reference_id: int
    source_url: str
    gcs_bucket: str
    gcs_prefix: str
    # Unused in-process; kept so the dataclass shape stays stable for callers.
    callback_url: str = ""
    internal_token: str = ""
    source_md5_url: str | None = None
    auth_header: str | None = None
    extract_mode: str = "none"
    operation_id: str = "import"
    staging_prefix: str | None = None
    organization_id: int | None = None
    chunk_bytes: int = CHUNK_BYTES
    max_md5_sidecar_bytes: int = MAX_MD5_SIDECAR_BYTES

    def staging(self) -> str:
        return self.staging_prefix or f"_staging/reference-imports/{self.operation_id}/"


@dataclass
class ImportedFile:
    filename: str
    gcs_uri: str
    size_bytes: int
    md5: str | None = None
    token: str | None = None
    version: str | None = None


@dataclass
class ImportResult:
    files: list[ImportedFile] = field(default_factory=list)


@dataclass
class StoredOutput:
    """What storage holds at an output's key: size, pinned version, trustworthy MD5, owner tags."""

    uri: str
    size_bytes: int
    version: str
    native_md5: str | None = None
    metadata: dict[str, str] = field(default_factory=dict)


@dataclass
class Chunk:
    attempt: int
    ordinal: int
    source_offset: int
    size_bytes: int
    uri: str
    version: str | None = None
    state: str = "planned"


@dataclass
class Output:
    token: str
    path: str
    uri: str
    stage: str = "transferring"
    size_bytes: int | None = None
    version: str | None = None
    native_md5: str | None = None
    session: str | None = None  # the provider upload session an interrupted write left open


@dataclass
class SourceState:
    attempt: int = 0
    offset: int = 0
    length: int | None = None
    validator: str | None = None
    download_complete: bool = False
    source_md5: str | None = None


class ImportStorage(Protocol):
    def build_uri(self, bucket: str, key: str) -> str: ...
    def write_chunk(self, uri: str, data: bytes) -> str: ...
    def read_chunk(self, uri: str, version: str, size: int) -> bytes: ...
    def remove(self, uri: str, version: str) -> None: ...
    def upload_output(
        self,
        uri: str,
        reader,
        metadata: dict[str, str],
        *,
        size_bytes: int | None = None,
        on_session: Callable[[str], None] | None = None,
    ) -> StoredOutput | None: ...
    def abort_session(self, uri: str, handle: str) -> None:
        """Returns only once storage confirms the session ended; raises otherwise."""
        ...

    def inspect(self, uri: str) -> StoredOutput | None: ...


class ImportManifest(Protocol):
    def source(self) -> SourceState: ...
    def chunks(self, attempt: int) -> Iterable[Chunk]: ...
    def stale_chunks(self, attempt: int) -> Iterable[Chunk]: ...
    def begin_attempt(self, attempt: int, *, length: int | None, validator: str | None) -> None: ...
    def next_ordinal(self, attempt: int) -> int: ...
    def plan_chunk(self, chunk: Chunk) -> None: ...
    def chunk_written(self, chunk: Chunk, version: str) -> None: ...
    def chunk_removed(self, chunk: Chunk) -> None: ...
    def download_done(self, source_md5: str) -> None: ...
    def extraction_done(self) -> bool: ...
    def output(self, path: str, uri: str) -> Output: ...
    def output_session(self, output: Output, handle: str | None) -> None: ...
    def output_stored(self, output: Output, stored: StoredOutput) -> None: ...
    def outputs(self) -> list[Output]: ...
    def cancelled(self) -> bool: ...
    def heartbeat(self) -> None: ...


class InMemoryManifest:
    """A manifest kept in memory (tests, and callers with no durable operation)."""

    def __init__(self) -> None:
        self.state = SourceState()
        self._chunks: list[Chunk] = []
        self._outputs: dict[str, Output] = {}
        self.cancel = False
        self.extracted = False
        self._tokens = 0

    def source(self) -> SourceState:
        return SourceState(**vars(self.state))

    def chunks(self, attempt: int) -> list[Chunk]:
        return sorted((c for c in self._chunks if c.attempt == attempt), key=lambda c: c.ordinal)

    def stale_chunks(self, attempt: int) -> list[Chunk]:
        return [c for c in self._chunks if c.attempt != attempt and c.state != "removed"]

    def begin_attempt(self, attempt: int, *, length: int | None, validator: str | None) -> None:
        self.state.attempt, self.state.offset = attempt, 0
        self.state.length, self.state.validator = length, validator
        self.state.download_complete, self.state.source_md5 = False, None

    def next_ordinal(self, attempt: int) -> int:
        return 1 + max((c.ordinal for c in self._chunks if c.attempt == attempt), default=-1)

    def plan_chunk(self, chunk: Chunk) -> None:
        self._chunks.append(chunk)

    def chunk_written(self, chunk: Chunk, version: str) -> None:
        chunk.version, chunk.state = version, "written"
        self.state.offset = chunk.source_offset + chunk.size_bytes

    def chunk_removed(self, chunk: Chunk) -> None:
        chunk.state = "removed"

    def download_done(self, source_md5: str) -> None:
        self.state.download_complete, self.state.source_md5 = True, source_md5

    def extraction_done(self) -> bool:
        self.extracted = not self.cancel
        return self.extracted

    def output(self, path: str, uri: str) -> Output:
        if path not in self._outputs:
            self._tokens += 1
            self._outputs[path] = Output(token=f"out-{self._tokens}", path=path, uri=uri)
        return self._outputs[path]

    def output_session(self, output: Output, handle: str | None) -> None:
        output.session = handle

    def output_stored(self, output: Output, stored: StoredOutput) -> None:
        output.session = None
        output.stage = "received"
        output.size_bytes, output.version, output.native_md5 = stored.size_bytes, stored.version, stored.native_md5

    def outputs(self) -> list[Output]:
        return list(self._outputs.values())

    def cancelled(self) -> bool:
        return self.cancel

    def heartbeat(self) -> None:
        return None


_MD5_LINE = re.compile(r"^([0-9a-fA-F]{32})(?:\s+\*?(.+))?$")


def _parse_md5_file(body: bytes, filename: str) -> str:
    """The source's MD5 from an MD5 file: a bare ``<hex>``, one ``<hex>  <name>`` line (md5sum
    output, whatever name it gives), or an ``MD5SUMS`` listing of many files, where the line naming
    ``filename`` (by its last path part) is used and a listing that does not name it is refused."""
    text = body.decode("ascii", errors="replace").strip()
    if not text:
        raise ValidationError("The MD5 file is empty")
    entries: list[tuple[str, str | None]] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        match = _MD5_LINE.match(line)
        if match is None:
            raise ValidationError(f"The MD5 file has no MD5 value: {line[:64]!r}")
        name = match.group(2)
        entries.append((match.group(1).lower(), name.strip().rsplit("/", 1)[-1] if name else None))
    if len(entries) == 1:
        return entries[0][0]
    named = {md5 for md5, name in entries if name == filename}
    if len(named) == 1:
        return named.pop()
    if named:
        raise ValidationError(f"The MD5 file lists {filename} more than once with different values")
    raise ValidationError(f"The MD5 file lists {len(entries)} files but not {filename}")


def _filename_from_url(url: str) -> str:
    path = urlparse(url).path or ""
    name = unquote(path.rsplit("/", 1)[-1]).strip()
    return name or "download"


_CONTENT_RANGE = re.compile(r"^bytes (\d+)-(\d+)/(\d+|\*)$")


def _parse_content_range(value: str | None) -> tuple[int, int, int | None] | None:
    if not value:
        return None
    m = _CONTENT_RANGE.match(value.strip())
    if not m:
        return None
    total = None if m.group(3) == "*" else int(m.group(3))
    return int(m.group(1)), int(m.group(2)), total


def _validator(headers) -> str | None:
    """A validator usable with If-Range: a strong ETag, else Last-Modified. A weak ETag is not one."""
    etag = headers.get("etag")
    if etag and not etag.startswith("W/"):
        return etag
    return headers.get("last-modified")


def _read_full(read: Callable[[int], bytes], size: int | None) -> bytes:
    """``read(size)`` with file semantics an SDK can rely on: exactly ``size`` bytes unless the source
    ends (a short read means the end), and every remaining byte for a negative or missing size."""
    parts: list[bytes] = []
    got = 0
    want = -1 if size is None or size < 0 else size
    while want < 0 or got < want:
        piece = read(_READ_BYTES if want < 0 else want - got)
        if not piece:
            break
        parts.append(piece)
        got += len(piece)
    return b"".join(parts)


class _CountingReader:
    """Wrap a forward-only file-like: full reads, ``tell()``, a count of the bytes read, and an owner
    check (cancellation, lease) at least every ``every`` bytes, so an output that expands far beyond
    its compressed source still stops within one check interval of a cancel."""

    def __init__(self, inner, *, check: Callable[[], None] | None = None, every: int = 0):
        self._inner = inner
        self.bytes_read = 0
        self._check = check
        self._every = every
        self._checked_at = 0

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return False

    def tell(self) -> int:
        return self.bytes_read

    def read(self, size: int | None = -1) -> bytes:
        if self._check is not None and self._every > 0:
            if size is None or size < 0:
                return b"".join(iter(lambda: self.read(self._every), b""))
            if self.bytes_read - self._checked_at >= self._every:
                self._check()
                self._checked_at = self.bytes_read
            size = min(size, self._every)
        chunk = _read_full(self._inner.read, size)
        self.bytes_read += len(chunk)
        return chunk


class _ChunkReader(io.RawIOBase):
    """The staged source, read back in order from its pinned chunk versions. Holds one chunk."""

    def __init__(self, storage: ImportStorage, chunks: Iterable[Chunk], cancelled: Callable[[], bool]):
        self._storage = storage
        self._chunks = iter(chunks)
        self._cancelled = cancelled
        self._buf = b""
        self._pos = 0
        self._offset = 0  # the source offset the next chunk must start at

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return False

    def _next(self) -> bool:
        chunk = next(self._chunks, None)
        if chunk is None:
            return False
        if self._cancelled():
            raise ImportCancelled()
        if chunk.source_offset != self._offset:
            raise ConnectionError(f"The staged source has a gap at byte {self._offset}")
        self._buf = self._storage.read_chunk(chunk.uri, chunk.version or "", chunk.size_bytes)
        if len(self._buf) != chunk.size_bytes:
            raise ConnectionError(f"A staged chunk at byte {self._offset} is not the size recorded")
        self._offset += chunk.size_bytes
        self._pos = 0
        return True

    def _read_some(self, size: int) -> bytes:
        while self._pos >= len(self._buf):
            if not self._next():
                return b""
        piece = self._buf[self._pos : self._pos + size]
        self._pos += len(piece)
        return piece

    def read(self, size: int | None = -1) -> bytes:
        return _read_full(self._read_some, size)

    def readinto(self, b) -> int:
        piece = self.read(len(b))
        b[: len(piece)] = piece
        return len(piece)


class ReferenceImporter:
    def __init__(
        self,
        cfg: ImporterConfig,
        *,
        http_client,
        storage: ImportStorage,
        callback: Callable[..., None],
        manifest: ImportManifest | None = None,
    ) -> None:
        self._cfg = cfg
        self._http = http_client
        self._storage = storage
        self._callback = callback
        self._manifest: ImportManifest = manifest if manifest is not None else InMemoryManifest()
        self._ordinals: tuple[int, int] | None = None  # (attempt, next chunk ordinal)

    # --- entry point --------------------------------------------------------------------------

    def run(self) -> ImportResult:
        try:
            return self._run()
        except (LeaseLost, ImportInterrupted):
            raise  # no cleanup and no report: another worker owns it, or this one resumes it later
        except ImportCancelled:
            self._remove_chunks(all_attempts=True)
            raise
        except Exception as exc:
            message = str(exc) or type(exc).__name__
            self._callback(status="failed", error_message=message)
            self._remove_chunks(all_attempts=True)
            raise

    def _run(self) -> ImportResult:
        cfg = self._cfg
        state = self._manifest.source()
        if not state.download_complete:
            source_md5 = self._download()
            self._manifest.download_done(source_md5)
        state = self._manifest.source()
        total = state.offset
        if cfg.source_md5_url:
            self._callback(status="verifying", progress_pct=100, bytes_downloaded=total, total_bytes=total)
            expected = self._fetch_expected_md5(cfg.source_md5_url)
            if expected != state.source_md5:
                raise Md5MismatchError(f"md5 mismatch: expected {expected} got {state.source_md5}")
        outputs = self._extract(state)
        # Record that every output is stored before the staged source goes: a restart after this
        # point verifies the outputs; a restart before it can still replay the source.
        if not self._manifest.extraction_done():
            raise ImportCancelled()
        self._remove_chunks(all_attempts=True)
        self._callback(status="finalizing", bytes_downloaded=total, total_bytes=total)
        return ImportResult(
            files=[
                ImportedFile(
                    filename=o.path,
                    gcs_uri=o.uri,
                    size_bytes=o.size_bytes or 0,
                    md5=o.native_md5,
                    token=o.token,
                    version=o.version,
                )
                for o in outputs
            ]
        )

    # --- download -----------------------------------------------------------------------------

    def _restored_digest(self, state: SourceState):
        """MD5 state of the bytes already staged in this attempt (read back after a restart), or None
        when the written chunks do not cover exactly ``[0, offset)`` or one cannot be read back: then
        the attempt cannot be continued."""
        digest = hashlib.md5(usedforsecurity=False)
        covered = 0
        for chunk in self._manifest.chunks(state.attempt):
            if chunk.state != "written":
                continue
            if chunk.source_offset != covered:
                return None
            try:
                data = self._storage.read_chunk(chunk.uri, chunk.version or "", chunk.size_bytes)
            except (LeaseLost, ImportCancelled, ImportInterrupted):
                raise  # control, not a gap in the staging: the attempt and its offset are kept
            except Exception:
                return None
            if len(data) != chunk.size_bytes:
                return None
            digest.update(data)
            covered += chunk.size_bytes
        return digest if covered == state.offset else None

    def _download(self) -> str:
        cfg = self._cfg
        state = self._manifest.source()
        if state.attempt == 0:
            self._manifest.begin_attempt(1, length=None, validator=None)
            state = self._manifest.source()
        self._reconcile_planned(state)
        state = self._manifest.source()
        restored = self._restored_digest(state)
        if restored is None:
            logger.warning(
                "Reference import %s: staged chunks do not cover the offset; starting again", cfg.reference_id
            )
            self._restart_attempt()
            state = self._manifest.source()
            restored = hashlib.md5(usedforsecurity=False)
        self._digest = restored
        failures = 0
        last_error: BaseException | None = None
        self._callback(status="downloading", progress_pct=0, bytes_downloaded=state.offset, total_bytes=state.length)
        while True:
            if self._manifest.cancelled():
                raise ImportCancelled()
            before = self._manifest.source()
            try:
                done = self._fetch_once()
            except _RestartSource:
                self._restart_attempt()
                continue
            except _TRANSIENT_NETWORK_EXCEPTIONS as exc:
                after = self._manifest.source()
                if after.attempt == before.attempt and after.offset > before.offset:
                    failures = 0  # it progressed: only drops with no progress in between exhaust the budget
                failures += 1
                last_error = exc
                if failures >= _MAX_ATTEMPTS:
                    raise ConnectionError(f"Download failed after {failures} attempts: {exc}") from exc
                delay = _BACKOFF_BASE_SECONDS * (2 ** (failures - 1))
                logger.warning("Reference import %s: transient error, retrying in %.0fs", cfg.reference_id, delay)
                time.sleep(delay)
                continue
            if done:
                break
        del last_error
        return self._digest.hexdigest()

    def _fetch_once(self) -> bool:
        """One GET from the committed offset. Returns True when the whole source is staged."""
        cfg = self._cfg
        state = self._manifest.source()
        headers = {"Accept-Encoding": "identity"}
        if cfg.auth_header:
            headers["Authorization"] = cfg.auth_header
        resuming = state.offset > 0
        if resuming:
            headers["Range"] = f"bytes={state.offset}-"
            if state.validator:
                headers["If-Range"] = state.validator
        with self._http.stream("GET", cfg.source_url, headers=headers, follow_redirects=False) as response:
            try:
                response.raise_for_status()
            except Exception as exc:
                status = getattr(response, "status_code", "?")
                raise ValidationError(f"Could not download the source (HTTP {status})") from exc
            resp_headers = {k.lower(): v for k, v in dict(response.headers).items()}
            if resuming and response.status_code == 200:
                # The server ignored the Range (or If-Range found a different version): this is the
                # whole current source. Start a new attempt from byte zero with this body.
                self._restart_attempt()
                resuming = False
                state = self._manifest.source()
            if resuming:
                if response.status_code != 206:
                    raise _RestartSource()
                parsed = _parse_content_range(resp_headers.get("content-range"))
                if parsed is None or parsed[0] != state.offset:
                    raise _RestartSource()
                if state.length is not None and parsed[2] is not None and parsed[2] != state.length:
                    raise _RestartSource()
                seen = _validator(resp_headers)
                if state.validator and seen and seen != state.validator:
                    raise _RestartSource()
            else:
                length = resp_headers.get("content-length")
                self._manifest.begin_attempt(
                    state.attempt,
                    length=int(length) if length and length.isdigit() else None,
                    validator=_validator(resp_headers),
                )
                state = self._manifest.source()
            buffer = bytearray()
            offset = state.offset
            try:
                renewed = _monotonic()
                # No chunk size: each piece is what one network read returned (at most the transport's
                # read size), so the lease check below follows network progress rather than waiting
                # for HTTPX to gather a fixed-size buffer from a slow source.
                for piece in response.iter_bytes():
                    if not piece:
                        continue
                    buffer.extend(piece)
                    if _monotonic() - renewed >= HEARTBEAT_SECONDS:
                        # A slow source still sending fills a chunk slower than the lease runs out:
                        # renew while it fills (LeaseLost if another worker took the import over).
                        self._manifest.heartbeat()
                        renewed = _monotonic()
                    while len(buffer) >= cfg.chunk_bytes:
                        offset = self._commit(bytes(buffer[: cfg.chunk_bytes]), offset)
                        del buffer[: cfg.chunk_bytes]
            except _TRANSIENT_NETWORK_EXCEPTIONS:
                # Bytes received before the drop are a valid prefix: keep them, resume after them.
                if buffer:
                    self._commit(bytes(buffer), offset)
                raise
            if buffer:
                offset = self._commit(bytes(buffer), offset)
        state = self._manifest.source()
        if state.length is not None and offset < state.length:
            raise _Truncated(f"The source ended after {offset} of {state.length} bytes")
        return True

    def _commit(self, data: bytes, offset: int) -> int:
        """Record, write and confirm one chunk. Returns the new committed offset."""
        if self._manifest.cancelled():
            raise ImportCancelled()
        state = self._manifest.source()
        if self._ordinals is None or self._ordinals[0] != state.attempt:
            self._ordinals = (state.attempt, self._manifest.next_ordinal(state.attempt))
        ordinal = self._ordinals[1]
        self._ordinals = (state.attempt, ordinal + 1)
        uri = self._storage_uri(f"{self._cfg.staging()}{state.attempt}/{ordinal:08d}")
        chunk = Chunk(state.attempt, ordinal, offset, len(data), uri)
        self._manifest.plan_chunk(chunk)
        version = self._storage.write_chunk(uri, data)
        self._manifest.chunk_written(chunk, version)
        self._digest.update(data)
        self._manifest.heartbeat()
        new_offset = offset + len(data)
        length = state.length
        self._callback(
            status="downloading",
            progress_pct=int(new_offset * 100 / length) if length else None,
            bytes_downloaded=new_offset,
            total_bytes=length,
        )
        return new_offset

    def _reconcile_planned(self, state: SourceState) -> None:
        """A chunk recorded but never confirmed (a lost reply or a crash): adopt it when storage holds
        exactly its bytes, otherwise forget it and remove whatever is there."""
        for chunk in self._manifest.chunks(state.attempt):
            if chunk.state != "planned":
                continue
            stored = self._storage.inspect(chunk.uri)
            if (
                stored is not None
                and stored.size_bytes == chunk.size_bytes
                and chunk.source_offset == self._manifest.source().offset
            ):
                self._manifest.chunk_written(chunk, stored.version)
            else:
                if stored is not None:
                    self._storage.remove(chunk.uri, stored.version)
                self._manifest.chunk_removed(chunk)

    def _restart_attempt(self) -> None:
        state = self._manifest.source()
        self._manifest.begin_attempt(state.attempt + 1, length=None, validator=None)
        self._remove_chunks(all_attempts=False)
        self._digest = hashlib.md5(usedforsecurity=False)

    def _remove_chunks(self, *, all_attempts: bool) -> None:
        """Remove staged chunks by their recorded versions: earlier attempts', or every one."""
        try:
            self._manifest.heartbeat()  # only the owner removes anything (raises LeaseLost otherwise)
            state = self._manifest.source()
            chunks: Iterable[Chunk] = self._manifest.stale_chunks(state.attempt)
            if all_attempts:
                current = (c for c in self._manifest.chunks(state.attempt) if c.state != "removed")
                chunks = itertools.chain(chunks, current)
            for chunk in chunks:
                if chunk.version:
                    self._storage.remove(chunk.uri, chunk.version)
                else:
                    stored = self._storage.inspect(chunk.uri)
                    if stored is not None:
                        self._storage.remove(chunk.uri, stored.version)
                self._manifest.chunk_removed(chunk)
        except Exception as exc:  # cleanup is retried by the owner; never masks the outcome
            logger.warning("Reference import staging cleanup deferred (error_type=%s)", type(exc).__name__)

    def _storage_uri(self, key: str) -> str:
        return self._storage.build_uri(self._cfg.gcs_bucket, key)

    # --- extraction ---------------------------------------------------------------------------

    def _extract(self, state: SourceState) -> list[Output]:
        from app.services.reference_paths import ReferencePathSet, archive_member_path

        cfg = self._cfg
        total = state.offset
        reader = self._source_reader(state)
        names = ReferencePathSet()
        written: list[Output] = []
        mode = cfg.extract_mode
        if mode == "none":
            self._callback(status="finalizing", bytes_downloaded=total, total_bytes=total)
            written.append(self._write_output(names.add(_filename_from_url(cfg.source_url)), reader, total))
        elif mode == "gzip":
            self._callback(status="extracting", bytes_downloaded=total, total_bytes=total)
            name = _filename_from_url(cfg.source_url)
            inner = names.add(name[:-3] if name.endswith(".gz") else name)
            size = self._gunzipped_size(state)  # a first pass: the stored length must be known up front
            reader = self._source_reader(state)
            written.append(self._write_output(inner, gzip.GzipFile(fileobj=reader, mode="rb"), size))
        elif mode in ("tar", "tar.gz"):
            self._callback(status="extracting", bytes_downloaded=total, total_bytes=total)
            tar_mode: Literal["r|", "r|gz"] = "r|" if mode == "tar" else "r|gz"
            with tarfile.open(fileobj=reader, mode=tar_mode) as tf:
                for member in tf:
                    if self._manifest.cancelled():
                        raise ImportCancelled()
                    path = archive_member_path(member)
                    if path is None:
                        continue
                    names.add(path)
                    source = tf.extractfile(member)
                    if source is None:
                        continue
                    written.append(self._write_output(path, source, member.size))
        else:
            raise ValidationError(f"Unsupported extract_mode: {mode!r}")
        if not written:
            raise ValidationError("The source contained no files to import")
        return written

    def _check_owner(self) -> None:
        """Between bounded reads of an output: stop when cancelled (LeaseLost when another worker took
        the import over), otherwise extend the lease."""
        if self._manifest.cancelled():
            raise ImportCancelled()
        self._manifest.heartbeat()

    def _source_reader(self, state: SourceState) -> _ChunkReader:
        return _ChunkReader(
            self._storage,
            (c for c in self._manifest.chunks(state.attempt) if c.state == "written"),
            self._manifest.cancelled,
        )

    def _gunzipped_size(self, state: SourceState) -> int:
        """The decompressed length of a gzip source (its trailer only keeps it modulo 4 GiB): one
        counting pass over the staged source, bounded reads, checking cancellation as it goes."""
        counted = _CountingReader(
            gzip.GzipFile(fileobj=self._source_reader(state), mode="rb"),
            check=self._check_owner,
            every=self._cfg.chunk_bytes,
        )
        while counted.read(self._cfg.chunk_bytes):
            if counted.bytes_read > MAX_STREAM_UPLOAD_BYTES:
                break  # refused by _write_output; no need to count further
        return counted.bytes_read

    def _write_output(self, path: str, source, size: int) -> Output:
        """Register the output (committed), stream it to its own key with its exact size, then observe
        what is stored. An output an earlier run already stored is kept, and its bytes are only
        consumed. A provider session an interrupted write left open is aborted before writing again,
        and a new one is recorded before its first byte is sent."""
        cfg = self._cfg
        if size > MAX_STREAM_UPLOAD_BYTES:
            raise ValidationError(
                f"{path} is {size} bytes; bioAF imports files of up to {MAX_STREAM_UPLOAD_BYTES} bytes (1.2 TiB) each."
            )
        uri = self._storage_uri(f"{cfg.gcs_prefix}{path}")
        output = self._manifest.output(path, uri)
        owned = _CountingReader(source, check=self._check_owner, every=cfg.chunk_bytes)
        if output.stage == "received":
            while owned.read(cfg.chunk_bytes):
                pass
            return output
        if output.session:
            self._storage.abort_session(uri, output.session)
            self._manifest.output_session(output, None)
        metadata = {"bioaf-upload-id": output.token}
        if cfg.organization_id is not None:
            metadata["bioaf-organization-id"] = str(cfg.organization_id)
        stored = self._storage.upload_output(
            uri,
            owned,
            metadata,
            size_bytes=size,
            on_session=lambda handle: self._manifest.output_session(output, handle),
        )
        if stored is None:
            stored = self._storage.inspect(uri)
        if stored is None:
            raise ConnectionError(f"Storage did not keep {path}")
        self._manifest.output_stored(output, stored)
        self._manifest.heartbeat()
        return output

    # --- upstream MD5 -------------------------------------------------------------------------

    def _fetch_expected_md5(self, url: str) -> str:
        """The upstream MD5 file, with the download's retries for connection blips (a source host may
        refuse some connections): an import never fails after its whole download on one refusal."""
        failures = 0
        while True:
            if self._manifest.cancelled():
                raise ImportCancelled()
            try:
                return self._fetch_md5_once(url)
            except _TRANSIENT_NETWORK_EXCEPTIONS as exc:
                failures += 1
                if failures >= _MD5_MAX_ATTEMPTS:
                    raise ConnectionError(f"Could not fetch the MD5 file after {failures} attempts: {exc}") from exc
                delay = min(_BACKOFF_BASE_SECONDS * (2 ** (failures - 1)), _BACKOFF_MAX_SECONDS)
                logger.warning(
                    "Reference import %s: transient error fetching the MD5 file, retrying in %.0fs",
                    self._cfg.reference_id,
                    delay,
                )
                time.sleep(delay)

    def _fetch_md5_once(self, url: str) -> str:
        """One GET of the MD5 file: never sent the source's credential, and bounded in size."""
        limit = self._cfg.max_md5_sidecar_bytes
        with self._http.stream("GET", url, headers={"Accept-Encoding": "identity"}, follow_redirects=False) as response:
            try:
                response.raise_for_status()
            except Exception as exc:
                status = getattr(response, "status_code", "?")
                raise ValidationError(f"Could not fetch the MD5 file (HTTP {status})") from exc
            body = bytearray()
            for piece in response.iter_bytes(_READ_BYTES):
                body.extend(piece)
                if len(body) > limit:
                    raise ValidationError("The MD5 file is too large to be an MD5 file")
        return _parse_md5_file(bytes(body), _filename_from_url(self._cfg.source_url))
