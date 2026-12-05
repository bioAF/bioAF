"""Reference Dataset URL imports: one transfer operation per import, run, verified and finalized once.

``start`` records the dataset (its object prefix ends in the operation token), the operation (with
the source URL, optional MD5 URL, an encrypted credential if the user gave one, and the extract
mode) and the progress row, then schedules ``run``.

``run`` claims the operation (one worker at a time: a conditional update takes a lease the worker
renews), then runs the import worker in one admitted storage-writing thread with three bridges:
``PublicHttpClient`` (public destinations only), ``AdapterImportStorage`` (the BAL storage adapter)
and ``DbImportManifest`` (chunk rows and output checkpoints). Each output is an upload checkpoint
(``purpose='reference'``, ``kind='proxied'``) bound to the dataset, the operation and its path,
committed before its upload; it becomes ``received`` with its pinned version once stored. The MD5 of
every output is then read by the shared checksum owner (``upload_digests``) when storage reported
none, and the dataset is finalized once, only after every output is verified and still exactly the
verified version.

Cancellation records ``cancel_requested`` and removes the dataset row. A running worker stops at its
next chunk or member, its thread returns, and only then is anything cleaned up: every unsaved output
is handed to settlement (which removes only objects under this operation's own prefix) and the
staged chunks are removed by their recorded versions. When no worker holds the lease, the next
``run`` (or ``resume_due``) performs that cleanup. A cancelled operation is never finalized.

After a restart the operation's lease lapses: ``resume_due`` (called from the upload settlement job)
claims it again and the worker continues from its durable manifest. While storage writes are paused
the worker writes nothing and the operation stays a writer; resuming waits until writes reopen.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Iterator
from urllib.parse import urlsplit
from datetime import UTC, datetime, timedelta

from sqlalchemy import and_, func, or_, select, tuple_, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.reference_dataset import ReferenceDataset, ReferenceDatasetFile
from app.models.reference_import_progress import ReferenceImportProgress
from app.models.reference_transfer import ReferenceImportChunk, ReferenceTransferOperation
from app.models.upload_checkpoint import UploadCheckpoint
from app.services import upload_digests
from app.workers.reference_importer import (
    CHUNK_BYTES,
    Chunk,
    Output,
    SourceState,
    StoredOutput,
)

logger = logging.getLogger("bioaf.reference_imports")

# A worker owns its operation for this long, renewed with every chunk and output.
LEASE = timedelta(minutes=10)
# Chunk records are read this many at a time (a 100 GB source at 8 MiB per chunk is ~12,800 rows).
CHUNK_PAGE = 500
# An import output's open provider upload session (an S3 multipart upload id), recorded on its
# checkpoint; settlement aborts it when the output is discarded.
STREAM_SESSION = "stream"
# How often a run waiting for the checksum owner checks again.
VERIFY_POLL_SECONDS = (5.0, 10.0, 15.0, 30.0)
# Imports running at once in this process (each holds at most one chunk in memory).
MAX_ACTIVE_IMPORTS = 2
_active = asyncio.Semaphore(MAX_ACTIVE_IMPORTS)


def _now() -> datetime:
    return datetime.now(UTC)


def _factory():
    from app import database

    return database.async_session_factory


# --- Bridges the worker thread uses -------------------------------------------------------------


class _Bridge:
    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def _call(self, coro):
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is self._loop:
            coro.close()
            raise RuntimeError("an import bridge was called on the event loop thread (it would deadlock)")
        from concurrent.futures import CancelledError

        from app.runtime import OwnerClosed
        from app.workers.reference_importer import ImportInterrupted

        try:
            return asyncio.run_coroutine_threadsafe(coro, self._loop).result()
        except (OwnerClosed, CancelledError) as exc:
            # The server is stopping: its runtime refuses new storage work or cancels what is running.
            # That interrupts the import; it is not a failure of it.
            raise ImportInterrupted() from exc


class AdapterImportStorage(_Bridge):
    """The worker's storage seam on the BAL adapter (any provider)."""

    def __init__(self, adapter, loop) -> None:
        super().__init__(loop)
        self._adapter = adapter

    def build_uri(self, bucket: str, key: str) -> str:
        return self._adapter.build_uri(bucket, key)

    def write_chunk(self, uri: str, data: bytes) -> str:
        return self._call(self._adapter.write_bytes_create_only(uri, data)).version

    def read_chunk(self, uri: str, version: str, size: int) -> bytes:
        from app.adapters.models import ObjectIdentity

        identity = ObjectIdentity(uri=uri, size_bytes=size, version=version)
        return self._call(self._adapter.read_version(identity, max_bytes=max(size, CHUNK_BYTES)))

    def remove(self, uri: str, version: str) -> None:
        from app.adapters.models import ObjectIdentity

        self._call(self._adapter.delete_if_unchanged(ObjectIdentity(uri=uri, size_bytes=0, version=version)))

    def upload_output(
        self, uri: str, reader, metadata: dict[str, str], *, size_bytes=None, on_session=None
    ) -> StoredOutput | None:
        self._call(
            self._adapter.upload_file(uri, reader, metadata=metadata, size_bytes=size_bytes, on_session=on_session)
        )
        return self.inspect(uri)

    def abort_session(self, uri: str, handle: str) -> None:
        """Abort an upload session an interrupted write left open. Returns only once storage confirms
        it ended (or completed); otherwise raises, and the session stays recorded for settlement."""
        from app.adapters.models import UploadSessionState

        status = self._call(self._adapter.cancel_upload_session(uri, handle))
        if status.state not in (UploadSessionState.ENDED, UploadSessionState.COMPLETED):
            raise ConnectionError(f"An earlier upload of {uri} could not be confirmed ended yet")

    def inspect(self, uri: str) -> StoredOutput | None:
        from app.adapters.models import StorageObjectNotFound

        try:
            observed = self._call(self._adapter.inspect_object(uri))
            identity = self._call(self._adapter.object_identity(uri))
        except StorageObjectNotFound:
            return None
        if identity.version != observed.identity.version:
            raise ConnectionError(f"{uri} changed while it was observed")
        return StoredOutput(
            uri=uri,
            size_bytes=identity.size_bytes,
            version=identity.version,
            native_md5=identity.native_md5,
            metadata=dict(observed.metadata),
        )


class DbImportManifest(_Bridge):
    """The worker's durable manifest: the operation row, its chunk rows and its output checkpoints."""

    def __init__(self, op_id: str, lease_token: str, loop) -> None:
        super().__init__(loop)
        self._op = op_id
        self._lease = lease_token

    async def _op_row(self, session) -> ReferenceTransferOperation:
        return await session.get(ReferenceTransferOperation, self._op, populate_existing=True)

    def source(self) -> SourceState:
        async def read():
            async with _factory()() as session:
                op = await self._op_row(session)
                return SourceState(
                    attempt=op.source_attempt,
                    offset=op.committed_offset,
                    length=op.source_length,
                    validator=op.source_validator,
                    download_complete=op.download_complete,
                    source_md5=op.source_md5,
                )

        return self._call(read())

    async def _fence(self, session) -> None:
        """Every manifest write first proves (in its own transaction) that this worker still holds the
        lease, and extends it. A worker whose lease expired and was taken over gets LeaseLost and writes
        nothing; after a successful write it holds the lease for at least ``LEASE``."""
        from app.workers.reference_importer import LeaseLost

        held = await session.scalar(
            update(ReferenceTransferOperation)
            .where(ReferenceTransferOperation.id == self._op, ReferenceTransferOperation.lease_token == self._lease)
            .values(lease_until=_now() + LEASE)
            .returning(ReferenceTransferOperation.id)
        )
        if held is None:
            await session.rollback()
            raise LeaseLost()

    def _chunks(self, where) -> Iterator[Chunk]:
        """The operation's chunk records in (attempt, ordinal) order, read one page at a time so a very
        large source never loads its whole manifest at once."""
        last: tuple[int, int] = (-1, -1)
        while True:

            async def read(after=last):
                async with _factory()() as session:
                    rows = (
                        (
                            await session.execute(
                                select(ReferenceImportChunk)
                                .where(
                                    ReferenceImportChunk.operation_id == self._op,
                                    tuple_(ReferenceImportChunk.attempt, ReferenceImportChunk.ordinal) > tuple_(*after),
                                    *where,
                                )
                                .order_by(ReferenceImportChunk.attempt, ReferenceImportChunk.ordinal)
                                .limit(CHUNK_PAGE)
                            )
                        )
                        .scalars()
                        .all()
                    )
                    return [
                        Chunk(r.attempt, r.ordinal, r.source_offset, r.size_bytes, r.uri, r.version, r.state)
                        for r in rows
                    ]

            page = self._call(read())
            yield from page
            if len(page) < CHUNK_PAGE:
                return
            last = (page[-1].attempt, page[-1].ordinal)

    def chunks(self, attempt: int) -> Iterator[Chunk]:
        return self._chunks((ReferenceImportChunk.attempt == attempt,))

    def stale_chunks(self, attempt: int) -> Iterator[Chunk]:
        return self._chunks((ReferenceImportChunk.attempt != attempt, ReferenceImportChunk.state != "removed"))

    def next_ordinal(self, attempt: int) -> int:
        async def read():
            async with _factory()() as session:
                top = await session.scalar(
                    select(func.max(ReferenceImportChunk.ordinal)).where(
                        ReferenceImportChunk.operation_id == self._op, ReferenceImportChunk.attempt == attempt
                    )
                )
                return 0 if top is None else top + 1

        return self._call(read())

    def _update_op(self, **values) -> None:
        async def write():
            async with _factory()() as session:
                await self._fence(session)
                await session.execute(
                    update(ReferenceTransferOperation).where(ReferenceTransferOperation.id == self._op).values(**values)
                )
                await session.commit()

        self._call(write())

    def begin_attempt(self, attempt: int, *, length: int | None, validator: str | None) -> None:
        self._update_op(
            source_attempt=attempt,
            committed_offset=0,
            source_length=length,
            source_validator=validator,
            download_complete=False,
            source_md5=None,
        )

    def plan_chunk(self, chunk: Chunk) -> None:
        async def write():
            async with _factory()() as session:
                await self._fence(session)
                session.add(
                    ReferenceImportChunk(
                        operation_id=self._op,
                        attempt=chunk.attempt,
                        ordinal=chunk.ordinal,
                        source_offset=chunk.source_offset,
                        size_bytes=chunk.size_bytes,
                        uri=chunk.uri,
                        state="planned",
                    )
                )
                await session.commit()

        self._call(write())

    def _set_chunk(self, chunk: Chunk, **values) -> None:
        async def write():
            async with _factory()() as session:
                await self._fence(session)
                await session.execute(
                    update(ReferenceImportChunk)
                    .where(
                        ReferenceImportChunk.operation_id == self._op,
                        ReferenceImportChunk.attempt == chunk.attempt,
                        ReferenceImportChunk.ordinal == chunk.ordinal,
                    )
                    .values(**values)
                )
                if values.get("state") == "written":
                    # The resume offset counts only written chunks, in the same transaction.
                    await session.execute(
                        update(ReferenceTransferOperation)
                        .where(ReferenceTransferOperation.id == self._op)
                        .values(committed_offset=chunk.source_offset + chunk.size_bytes)
                    )
                await session.commit()

        self._call(write())

    def chunk_written(self, chunk: Chunk, version: str) -> None:
        chunk.version, chunk.state = version, "written"
        self._set_chunk(chunk, version=version, state="written")

    def chunk_removed(self, chunk: Chunk) -> None:
        chunk.state = "removed"
        self._set_chunk(chunk, state="removed")

    def download_done(self, source_md5: str) -> None:
        self._update_op(download_complete=True, source_md5=source_md5)

    def extraction_done(self) -> bool:
        """Every output is stored: the operation moves to verification (committed) before the staged
        source is removed. False when it was cancelled meanwhile."""

        async def write():
            async with _factory()() as session:
                await self._fence(session)
                result = await session.execute(
                    update(ReferenceTransferOperation)
                    .where(
                        ReferenceTransferOperation.id == self._op,
                        ReferenceTransferOperation.state == "running",
                    )
                    .values(state="verifying")
                )
                await session.commit()
                return result.rowcount == 1

        return self._call(write())

    def output(self, path: str, uri: str) -> Output:
        async def write():
            from sqlalchemy.exc import IntegrityError

            from app.services.upload_service import _reference as upload_reference

            async with _factory()() as session:
                await self._fence(session)
                await session.commit()
                op = await self._op_row(session)
                existing = await session.scalar(
                    select(UploadCheckpoint).where(
                        UploadCheckpoint.reference_operation == self._op, UploadCheckpoint.filename == path
                    )
                )
                if existing is None:
                    token = str(uuid.uuid4())
                    session.add(
                        UploadCheckpoint(
                            id=token,
                            organization_id=op.organization_id,
                            user_id=op.user_id,
                            purpose="reference",
                            kind="proxied",
                            stage="transferring",
                            filename=path,
                            source_uri=uri,
                            reference=upload_reference(),
                            reference_dataset_id=op.reference_dataset_id,
                            reference_operation=self._op,
                            progress_at=_now(),
                        )
                    )
                    try:
                        await session.commit()
                    except IntegrityError:  # registered meanwhile: the durable rule decides
                        await session.rollback()
                    existing = await session.scalar(
                        select(UploadCheckpoint).where(
                            UploadCheckpoint.reference_operation == self._op, UploadCheckpoint.filename == path
                        )
                    )
                return _output(existing)

        return self._call(write())

    def output_session(self, output: Output, handle: str | None) -> None:
        """Record (before its first byte) or clear the provider upload session of an output, so a
        crash leaves it on the output's upload record for this import's next run or settlement."""
        output.session = handle

        async def write():
            async with _factory()() as session:
                await self._fence(session)
                await session.execute(
                    update(UploadCheckpoint)
                    .where(UploadCheckpoint.id == output.token)
                    .values(session_protocol=STREAM_SESSION if handle else None, session_handle=handle)
                )
                await session.commit()

        self._call(write())

    def output_stored(self, output: Output, stored: StoredOutput) -> None:
        if stored.metadata.get("bioaf-upload-id") != output.token:
            raise ConnectionError(f"{output.path} is not this import's object")
        output.stage = "received"
        output.size_bytes, output.version, output.native_md5 = stored.size_bytes, stored.version, stored.native_md5

        async def write():
            async with _factory()() as session:
                await self._fence(session)
                await session.execute(
                    update(UploadCheckpoint)
                    .where(UploadCheckpoint.id == output.token, UploadCheckpoint.stage == "transferring")
                    .values(
                        stage="received",
                        received_size=stored.size_bytes,
                        source_observed_size=stored.size_bytes,
                        source_version=stored.version,
                        source_native_md5=stored.native_md5,
                        digest_due_at=None if stored.native_md5 else _now(),
                        session_protocol=None,
                        session_handle=None,
                    )
                )
                await session.commit()

        self._call(write())

    def outputs(self) -> list[Output]:
        async def read():
            async with _factory()() as session:
                rows = (
                    (
                        await session.execute(
                            select(UploadCheckpoint).where(UploadCheckpoint.reference_operation == self._op)
                        )
                    )
                    .scalars()
                    .all()
                )
                return [_output(r) for r in rows]

        return self._call(read())

    def cancelled(self) -> bool:
        """True when the import was cancelled. A lost lease is not a cancellation: it raises LeaseLost,
        so the worker stops without removing anything."""
        from app.workers.reference_importer import LeaseLost

        async def read():
            async with _factory()() as session:
                op = await self._op_row(session)
                if op is not None and op.lease_token != self._lease:
                    raise LeaseLost()
                return op is None or op.state in ("cancel_requested", "cancelled")

        return self._call(read())

    def heartbeat(self) -> None:
        async def write():
            async with _factory()() as session:
                await self._fence(session)
                await session.commit()

        self._call(write())


def _output(cp: UploadCheckpoint) -> Output:
    return Output(
        token=cp.id,
        path=cp.filename,
        uri=cp.source_uri,
        stage="received" if cp.stage in ("received", "filed") else cp.stage,
        size_bytes=cp.source_observed_size,
        version=cp.source_version,
        native_md5=cp.source_native_md5,
        session=cp.session_handle if cp.session_protocol == STREAM_SESSION else None,
    )


# --- Startup handoff ------------------------------------------------------------------------------


async def handoff_on_startup(session: AsyncSession, checkpoint: UploadCheckpoint) -> None:
    """Hand an imported output a restart interrupted to its import operation (idempotent; the caller
    commits). The operation's lease lapses so ``resume_due`` claims it; its worker reconciles the
    output against storage before writing again. A missing or mismatched binding is marked as needing
    recovery and left in place: it keeps counting as a writer and authorizes no deletion."""
    op = (
        await session.get(ReferenceTransferOperation, checkpoint.reference_operation)
        if checkpoint.reference_operation
        else None
    )
    if (
        op is None
        or op.kind != "import"
        or op.organization_id != checkpoint.organization_id
        or op.reference_dataset_id != checkpoint.reference_dataset_id
    ):
        if checkpoint.last_error_category != "recovery_required":
            logger.warning(
                "Imported output %s has no matching import operation; it needs recovery", checkpoint.reference
            )
        checkpoint.last_error_category = "recovery_required"
        return
    if op.state in ("running", "verifying", "cancel_requested"):
        op.lease_token = None
        op.lease_until = None


async def outstanding_import_writers(session: AsyncSession) -> list:
    """Import operations that may still write, whether or not this process is running them: a running
    (or interrupted, not yet resumed) import, one needing recovery, or a cancelled one whose worker
    is still draining."""
    from app.services.storage_write_admission import OutstandingWriter

    now = _now()
    rows = (
        (
            await session.execute(
                select(ReferenceTransferOperation).where(
                    ReferenceTransferOperation.kind == "import",
                    or_(
                        ReferenceTransferOperation.state.in_(("running", "recovery_required")),
                        (ReferenceTransferOperation.state == "cancel_requested")
                        & (ReferenceTransferOperation.lease_until > now),
                    ),
                )
            )
        )
        .scalars()
        .all()
    )
    return [
        OutstandingWriter(
            f"reference-import:{op.id}",
            op.user_id,
            None,
            "reference import",
            op.created_at,
            "reference_import",
            state="stopping" if op.state == "cancel_requested" else "sending",
        )
        for op in rows
    ]


# --- The service ----------------------------------------------------------------------------------


def _needs_work():
    """An import with work left: still running, verifying or being cancelled; or ended (completed or
    failed) with staged chunks whose removal storage refused, so the cleanup is retried."""
    staged_left = (
        select(ReferenceImportChunk.operation_id)
        .where(
            ReferenceImportChunk.operation_id == ReferenceTransferOperation.id,
            ReferenceImportChunk.state != "removed",
        )
        .exists()
    )
    return or_(
        ReferenceTransferOperation.state.in_(("running", "verifying", "cancel_requested")),
        and_(ReferenceTransferOperation.state.in_(("completed", "failed")), staged_left),
    )


class ReferenceImports:
    @staticmethod
    def _schedule(op_id: str) -> None:
        """Start ``run`` as owned background work. Patch point in tests."""
        from app import runtime

        runtime.spawn(ReferenceImports.run(op_id), role="reference-import")

    @staticmethod
    async def start(session: AsyncSession, org_id: int, user_id: int, request, *, schedule) -> tuple:
        """Record the dataset, its import operation and its progress row; then schedule the run."""
        from app.exceptions import ConflictError, ValidationError
        from app.services.public_fetch import FetchRefused, origin_of
        from app.services.reference_data_service import ReferenceDataService, _slugify
        from app.services.reference_paths import ReferencePathSet, reference_path
        from app.services.storage_write_admission import require_writes_open
        from app.workers.reference_importer import _filename_from_url

        await require_writes_open(session)
        for url in filter(None, (request.source_url, request.source_md5_url)):
            origin = origin_of(url)
            try:
                userinfo = urlsplit(url).username is not None or urlsplit(url).password is not None
            except ValueError:
                userinfo = True
            if origin is None or origin[0] not in ("http", "https") or not origin[1] or userinfo:
                raise FetchRefused("Only public http:// or https:// URLs without credentials in them can be imported.")
        if request.extract in ("none", "gzip"):
            name = _filename_from_url(request.source_url)
            reference_path(name[:-3] if request.extract == "gzip" and name.endswith(".gz") else name)
        if request.expected_files:
            names = ReferencePathSet()
            for expected in request.expected_files:
                names.add(expected)
        existing = await session.execute(
            select(ReferenceDataset.id).where(
                ReferenceDataset.organization_id == org_id,
                ReferenceDataset.name == request.name,
                ReferenceDataset.version == request.version,
            )
        )
        if existing.scalar_one_or_none() is not None:
            raise ConflictError(f"Reference '{request.name}' version '{request.version}' already exists")
        bucket = await ReferenceDataService._get_references_bucket(session)
        if not bucket:
            raise ValidationError("References bucket not configured.")
        operation = uuid.uuid4().hex
        prefix = f"{request.category}/{_slugify(request.name)}/{_slugify(request.version)}/{operation}/"
        dataset = ReferenceDataset(
            organization_id=org_id,
            name=request.name,
            category=request.category,
            scope=request.scope,
            version=request.version,
            source_url=request.source_url,
            gcs_prefix=prefix,
            uploaded_by_user_id=user_id,
            status="uploading",
            transfer_operation=operation,
        )
        session.add(dataset)
        await session.flush()
        session.add(
            ReferenceTransferOperation(
                id=operation,
                organization_id=org_id,
                user_id=user_id,
                reference_dataset_id=dataset.id,
                kind="import",
                state="running",
                source_url=request.source_url,
                source_md5_url=request.source_md5_url,
                auth_header=request.auth_header,
                extract_mode=request.extract,
            )
        )
        progress = ReferenceImportProgress(reference_id=dataset.id, status="pending")
        session.add(progress)
        await session.flush()
        await session.commit()
        job_id = schedule(dataset_id=dataset.id, request=request)
        progress.import_job_id = job_id
        await session.flush()
        return dataset, job_id, bucket

    # --- running ---------------------------------------------------------------------------

    @staticmethod
    async def _claim(op_id: str) -> str | None:
        """Take the operation's lease (one worker at a time), or None when another holds it or it is
        settled."""
        token = str(uuid.uuid4())
        now = _now()
        async with _factory()() as session:
            claimed = await session.scalar(
                update(ReferenceTransferOperation)
                .where(
                    ReferenceTransferOperation.id == op_id,
                    ReferenceTransferOperation.kind == "import",
                    _needs_work(),
                    or_(ReferenceTransferOperation.lease_until.is_(None), ReferenceTransferOperation.lease_until < now),
                )
                .values(lease_token=token, lease_until=now + LEASE)
                .returning(ReferenceTransferOperation.id)
            )
            await session.commit()
        return token if claimed else None

    @staticmethod
    async def _release(op_id: str, token: str) -> None:
        async with _factory()() as session:
            await session.execute(
                update(ReferenceTransferOperation)
                .where(ReferenceTransferOperation.id == op_id, ReferenceTransferOperation.lease_token == token)
                .values(lease_token=None, lease_until=None)
            )
            await session.commit()

    @staticmethod
    async def _renew(op_id: str, token: str) -> bool:
        async with _factory()() as session:
            result = await session.execute(
                update(ReferenceTransferOperation)
                .where(ReferenceTransferOperation.id == op_id, ReferenceTransferOperation.lease_token == token)
                .values(lease_until=_now() + LEASE)
            )
            await session.commit()
        return bool(result.rowcount)

    @staticmethod
    async def run(op_id: str) -> None:
        """Run (or continue) one import to its end: finalized, failed, or cancelled and cleaned up."""
        token = await ReferenceImports._claim(op_id)
        if token is None:
            return
        try:
            async with _active:
                await ReferenceImports._run_claimed(op_id, token)
        except Exception:
            logger.exception("Reference import %s stopped unexpectedly", op_id)
        finally:
            await ReferenceImports._release(op_id, token)

    @staticmethod
    async def run_for_dataset(dataset_id: int) -> None:
        async with _factory()() as session:
            op_id = await session.scalar(
                select(ReferenceTransferOperation.id).where(
                    ReferenceTransferOperation.reference_dataset_id == dataset_id,
                    ReferenceTransferOperation.kind == "import",
                )
            )
        if op_id is not None:
            await ReferenceImports.run(op_id)

    @staticmethod
    async def _state(op_id: str) -> ReferenceTransferOperation | None:
        async with _factory()() as session:
            return await session.get(ReferenceTransferOperation, op_id, populate_existing=True)

    @staticmethod
    async def _run_claimed(op_id: str, token: str) -> None:
        from app.runtime import OwnerClosed
        from app.workers.reference_importer import ImportCancelled, ImportInterrupted, LeaseLost

        op = await ReferenceImports._state(op_id)
        if op is None:
            return
        if op.state in ("completed", "failed"):
            await ReferenceImports._remove_staged(op_id)  # a cleanup storage refused earlier
            return
        if op.state == "cancel_requested":
            await ReferenceImports._settle_cancel(op_id)
            return
        async with _factory()() as session:
            dataset = await session.get(ReferenceDataset, op.reference_dataset_id) if op.reference_dataset_id else None
            if dataset is None or dataset.status != "uploading":
                # The dataset was removed (cancelled) or already decided: nothing may be written for it.
                await ReferenceImports._request_cancel(op_id)
                await ReferenceImports._settle_cancel(op_id)
                return
            from app.services.reference_data_service import ReferenceDataService

            bucket = await ReferenceDataService._get_references_bucket(session)
            prefix = dataset.gcs_prefix
        if op.state == "running":
            from app.services.reference_data_service import ReferenceDataService

            work = ReferenceImports._worker(op, bucket, prefix, token, asyncio.get_running_loop())
            try:
                # An admitted background write: while storage writes are paused nothing is written and
                # the import fails with the reason (so it never holds Destroy Storage waiting).
                ran = await ReferenceDataService._run_admitted_import(op.reference_dataset_id or 0, work)
            except LeaseLost:
                logger.warning("Reference import %s: lease taken over by another worker; stopping", op_id)
                return
            except (ImportInterrupted, OwnerClosed):
                # A restart: the operation stays running with what it staged; startup hands it back
                # (its lease lapses) and it resumes.
                logger.info("Reference import %s: interrupted by a server shutdown; it resumes after restart", op_id)
                return
            except ImportCancelled:
                if await ReferenceImports._renew(op_id, token):
                    await ReferenceImports._settle_cancel(op_id)
                return
            except Exception as exc:
                if await ReferenceImports._renew(op_id, token):  # only the owner fails it
                    await ReferenceImports._fail(op_id, str(exc) or type(exc).__name__)
                return
            if not ran:
                await ReferenceImports._fail(op_id, "Storage writes were paused; nothing was imported.")
                return
            async with _factory()() as session:
                await session.execute(
                    update(ReferenceTransferOperation)
                    .where(ReferenceTransferOperation.id == op_id, ReferenceTransferOperation.state == "running")
                    .values(state="verifying")
                )
                await session.commit()
        await ReferenceImports._verify_and_finalize(op_id, token)

    @staticmethod
    def _worker(op: ReferenceTransferOperation, bucket: str, prefix: str, token: str, loop):
        from app.adapters.registry import get_storage_adapter
        from app.services.public_fetch import PublicHttpClient
        from app.workers import reference_importer
        from app.workers.reference_importer import ImporterConfig, ReferenceImporter

        cfg = ImporterConfig(
            chunk_bytes=reference_importer.CHUNK_BYTES,
            reference_id=op.reference_dataset_id or 0,
            source_url=op.source_url or "",
            gcs_bucket=bucket,
            gcs_prefix=prefix,
            source_md5_url=op.source_md5_url,
            auth_header=op.auth_header,
            extract_mode=op.extract_mode or "none",
            operation_id=op.id,
            organization_id=op.organization_id,
        )
        dataset_id = op.reference_dataset_id

        def on_progress(**payload) -> None:
            future = asyncio.run_coroutine_threadsafe(ReferenceImports._progress(dataset_id, **payload), loop)
            try:
                future.result(timeout=15)
            except Exception:
                logger.warning("Reference import %s: progress not recorded", op.id)

        def work():
            importer = ReferenceImporter(
                cfg,
                http_client=PublicHttpClient(),
                storage=AdapterImportStorage(get_storage_adapter(), loop),
                callback=on_progress,
                manifest=DbImportManifest(op.id, token, loop),
            )
            return importer.run()

        return work

    @staticmethod
    async def _progress(dataset_id: int | None, **payload) -> None:
        """Record progress for the UI. A cancelled or decided dataset is never revived by it."""
        if dataset_id is None:
            return
        status = payload.get("status")
        async with _factory()() as session:
            progress = await session.get(ReferenceImportProgress, dataset_id)
            if progress is None or progress.status in ("active", "failed"):
                return
            if status == "failed":
                return  # the service records failures itself (_fail), with the operation
            if status:
                progress.status = status
            for key in ("progress_pct", "bytes_downloaded", "total_bytes", "error_message"):
                if key in payload and (payload[key] is not None or key == "error_message"):
                    setattr(progress, key, payload[key])
            await session.commit()

    # --- verification and finalization ----------------------------------------------------

    @staticmethod
    async def _outputs(session, op_id: str) -> list[UploadCheckpoint]:
        return list(
            (
                await session.execute(
                    select(UploadCheckpoint)
                    .where(UploadCheckpoint.reference_operation == op_id)
                    .order_by(UploadCheckpoint.filename)
                    .execution_options(populate_existing=True)
                )
            )
            .scalars()
            .all()
        )

    @staticmethod
    async def _verify_and_finalize(op_id: str, token: str) -> None:
        """Read every output's MD5 through the shared checksum owner (waiting for the job when it holds
        the read), then finalize; a checksum failure fails the import."""
        from app.adapters.registry import get_storage_adapter

        adapter = get_storage_adapter()
        await ReferenceImports._progress(
            (await ReferenceImports._state(op_id)).reference_dataset_id, status="verifying"
        )
        for attempt in range(10_000):
            op = await ReferenceImports._state(op_id)
            if op is None or op.state != "verifying":
                if op is not None and op.state == "cancel_requested":
                    await ReferenceImports._settle_cancel(op_id)
                return
            async with _factory()() as session:
                outputs = await ReferenceImports._outputs(session, op_id)
            if any(cp.last_error_category == "checksum_failed" for cp in outputs):
                await ReferenceImports._fail(op_id, "The stored bytes of an imported file could not be confirmed.")
                return
            pending = [cp for cp in outputs if not upload_digests.trusted_md5(cp)]
            for cp in pending:
                await upload_digests.record_digest(_factory(), adapter, cp.id)
            async with _factory()() as session:
                outputs = await ReferenceImports._outputs(session, op_id)
            if any(cp.last_error_category == "checksum_failed" for cp in outputs):
                await ReferenceImports._fail(op_id, "The stored bytes of an imported file could not be confirmed.")
                return
            if outputs and all(upload_digests.trusted_md5(cp) for cp in outputs):
                await ReferenceImports.finalize_operation(op_id)
                return
            if not await ReferenceImports._renew(op_id, token):
                return
            await asyncio.sleep(VERIFY_POLL_SECONDS[min(attempt, len(VERIFY_POLL_SECONDS) - 1)])

    @staticmethod
    async def finalize_operation(op_id: str) -> None:
        """Finalize the dataset from its verified outputs, once. Each output must still be exactly the
        version whose MD5 was established; anything else fails the import."""
        from app.adapters.models import StorageObjectNotFound
        from app.adapters.registry import get_storage_adapter
        from app.workers.reference_importer import ImportedFile, ImportResult

        adapter = get_storage_adapter()
        async with _factory()() as session:
            op = await session.get(ReferenceTransferOperation, op_id, populate_existing=True)
            if op is None or op.state != "verifying":
                return
            outputs = await ReferenceImports._outputs(session, op_id)
            for cp in outputs:
                try:
                    current = await adapter.object_identity(cp.source_uri)
                except StorageObjectNotFound:
                    current = None
                if (
                    current is None
                    or current.version != cp.source_version
                    or current.size_bytes != cp.source_observed_size
                ):
                    await upload_digests.fail_checksum(_factory(), cp.id)
                    await ReferenceImports._fail(op_id, f"{cp.filename} changed in storage after it was verified.")
                    return
            result = ImportResult(
                files=[
                    ImportedFile(
                        filename=cp.filename,
                        gcs_uri=cp.source_uri,
                        size_bytes=cp.source_observed_size or 0,
                        md5=upload_digests.trusted_md5(cp),
                    )
                    for cp in outputs
                ]
            )
            from app.services.reference_data_service import ReferenceDataService

            dataset = await ReferenceDataService.finalize_import(
                session, reference_id=op.reference_dataset_id, result=result
            )
            if dataset is None or dataset.status not in ("active", "pending_approval"):
                await session.rollback()
                return
            for cp in outputs:
                cp.stage = "filed"
                cp.digest_due_at = None
                cp.next_reconcile_at = None
            op.state = "completed"
            await session.commit()
        await ReferenceImports._remove_staged(op_id)

    # --- failure and cancellation ----------------------------------------------------------

    @staticmethod
    async def _fail(op_id: str, message: str) -> None:
        """Fail the import: the dataset is failed (kept, with the reason), every unsaved output is
        handed to settlement, and the staged chunks are removed."""
        now = _now()
        async with _factory()() as session:
            op = await session.get(ReferenceTransferOperation, op_id, populate_existing=True)
            if op is None or op.state in ("completed", "cancelled", "failed"):
                return
            op.state = "failed"
            op.error_message = message[:4000]
            await ReferenceImports._discard_outputs(session, op_id, now)
            if op.reference_dataset_id is not None:
                dataset = await session.get(ReferenceDataset, op.reference_dataset_id)
                if dataset is not None and dataset.status == "uploading":
                    dataset.status = "failed"
                    dataset.deprecation_note = message[:4000]
                progress = await session.get(ReferenceImportProgress, op.reference_dataset_id)
                if progress is not None:
                    progress.status = "failed"
                    progress.error_message = message[:4000]
            await session.commit()
        await ReferenceImports._remove_staged(op_id)

    @staticmethod
    async def _discard_outputs(session, op_id: str, now: datetime) -> None:
        for cp in await ReferenceImports._outputs(session, op_id):
            if cp.stage in ("transferring", "received"):
                cp.cancel_from_stage = cp.stage
                cp.stage = "cancelling"
                if cp.last_error_category != "checksum_failed":
                    cp.last_error_category = "cancelled"
                cp.cancel_requested_at = now
                cp.next_reconcile_at = now
                cp.digest_due_at = None

    @staticmethod
    async def _request_cancel(op_id: str) -> None:
        async with _factory()() as session:
            await session.execute(
                update(ReferenceTransferOperation)
                .where(
                    ReferenceTransferOperation.id == op_id,
                    ReferenceTransferOperation.state.in_(("running", "verifying", "recovery_required")),
                )
                .values(state="cancel_requested", cancel_requested_at=_now())
            )
            await session.commit()

    @staticmethod
    async def _settle_cancel(op_id: str) -> None:
        """After the worker stopped: hand every unsaved output to settlement, remove the staged chunks,
        and settle the operation as cancelled."""
        now = _now()
        async with _factory()() as session:
            op = await session.get(ReferenceTransferOperation, op_id, populate_existing=True)
            if op is None or op.state != "cancel_requested":
                return
            await ReferenceImports._discard_outputs(session, op_id, now)
            await session.commit()
        if await ReferenceImports._remove_staged(op_id):
            async with _factory()() as session:
                await session.execute(
                    update(ReferenceTransferOperation)
                    .where(
                        ReferenceTransferOperation.id == op_id, ReferenceTransferOperation.state == "cancel_requested"
                    )
                    .values(state="cancelled")
                )
                await session.commit()

    @staticmethod
    async def _remove_staged(op_id: str) -> bool:
        """Remove the operation's staged chunks by their recorded versions, one page of records at a
        time. True when none remain."""
        from app.adapters.models import ObjectIdentity, StorageObjectNotFound
        from app.adapters.registry import get_storage_adapter

        adapter = get_storage_adapter()
        clean = True
        last: tuple[int, int] = (-1, -1)
        while True:
            async with _factory()() as session:
                rows = (
                    (
                        await session.execute(
                            select(ReferenceImportChunk)
                            .where(
                                ReferenceImportChunk.operation_id == op_id,
                                ReferenceImportChunk.state != "removed",
                                tuple_(ReferenceImportChunk.attempt, ReferenceImportChunk.ordinal) > tuple_(*last),
                            )
                            .order_by(ReferenceImportChunk.attempt, ReferenceImportChunk.ordinal)
                            .limit(CHUNK_PAGE)
                        )
                    )
                    .scalars()
                    .all()
                )
                for row in rows:
                    try:
                        if row.version:
                            await adapter.delete_if_unchanged(
                                ObjectIdentity(uri=row.uri, size_bytes=0, version=row.version)
                            )
                        else:
                            # Recorded but never confirmed: remove what is there only at this chunk's key.
                            try:
                                current = await adapter.object_identity(row.uri)
                            except StorageObjectNotFound:
                                current = None
                            if current is not None:
                                await adapter.delete_if_unchanged(current)
                        row.state = "removed"
                    except Exception as exc:  # retried by the next pass
                        clean = False
                        logger.warning("Reference import staging not removed yet (error_type=%s)", type(exc).__name__)
                await session.commit()
            if len(rows) < CHUNK_PAGE:
                return clean
            last = (rows[-1].attempt, rows[-1].ordinal)

    @staticmethod
    async def cancel(session: AsyncSession, dataset: ReferenceDataset, user_id: int) -> None:
        """Cancel an import: record it, remove the dataset row (the caller commits). A running worker
        stops at its next chunk; otherwise the next run settles it."""
        from app.exceptions import StateError
        from app.services.audit_service import log_action

        from app.services.reference_data_service import ReferenceDataService

        dataset = await ReferenceDataService.lock_for_publication(session, dataset.id) or dataset
        if dataset.status not in ("uploading", "failed"):
            # A saved dataset may be in use: cancel never deletes it (abort follows the same rule).
            raise StateError(
                f"Reference '{dataset.name}' version '{dataset.version}' is {dataset.status}; only an "
                "unfinished import can be cancelled."
            )
        op_id = dataset.transfer_operation
        await session.execute(
            update(ReferenceTransferOperation)
            .where(
                ReferenceTransferOperation.id == op_id,
                ReferenceTransferOperation.state.in_(("running", "verifying", "recovery_required")),
            )
            .values(state="cancel_requested", cancel_requested_at=_now())
        )
        await log_action(
            session,
            user_id=user_id,
            entity_type="reference_dataset",
            entity_id=dataset.id,
            action="upload_aborted",
            details={"name": dataset.name, "version": dataset.version},
        )
        await session.delete(dataset)
        await session.flush()

    @staticmethod
    async def resume_due(*, schedule=None) -> int:
        """Schedule a run for every import nobody holds (after a restart, or a cancellation with no
        live worker). Returns how many were scheduled."""
        now = _now()
        async with _factory()() as session:
            ids = (
                (
                    await session.execute(
                        select(ReferenceTransferOperation.id).where(
                            ReferenceTransferOperation.kind == "import",
                            _needs_work(),
                            or_(
                                ReferenceTransferOperation.lease_until.is_(None),
                                ReferenceTransferOperation.lease_until < now,
                            ),
                        )
                    )
                )
                .scalars()
                .all()
            )
        for op_id in ids:
            (schedule or ReferenceImports._schedule)(op_id)
        return len(ids)

    @staticmethod
    async def file_rows(session, dataset_id: int) -> list[ReferenceDatasetFile]:
        return list(
            (
                await session.execute(
                    select(ReferenceDatasetFile).where(ReferenceDatasetFile.reference_dataset_id == dataset_id)
                )
            )
            .scalars()
            .all()
        )


# --- Recovery: finalize a dataset whose bytes are already stored ------------------------------------


class ReferenceRecovery:
    @staticmethod
    async def recover(session: AsyncSession, dataset: ReferenceDataset, user_id: int | None = None) -> ReferenceDataset:
        """Finalize a dataset stuck in ``uploading``, by the same rules as its own transfer.

        - A browser upload (declared files) goes through the upload's own completion: every declared
          file received and verified, unchanged, and equal to any MD5 the page declared.
        - An import is finalized from the outputs its operation recorded, only after extraction
          finished (``verifying``); a running import is refused (it continues by itself).
        - A dataset with neither (stuck before the upgrade) is finalized from what storage holds under
          its prefix.

        A denied or failed listing raises (it never reads as "no files"). Every listed name passes the
        reference path policy. Each object gets (or keeps) one checkpoint bound to the dataset and a
        stable operation, with its pinned version; MD5s storage did not report are read by the shared
        checksum owner (small ones now, larger ones by the job: ``upload_verifying`` meanwhile). The
        dataset is finalized only once every file is verified and unchanged. A recovered historical
        object is never deleted by recovery or settlement: its path does not carry the operation."""
        from app.adapters.models import StorageObjectNotFound
        from app.adapters.registry import get_storage_adapter
        from app.exceptions import StateError, ValidationError
        from app.services.reference_data_service import ReferenceDataService
        from app.services.reference_uploads import INLINE_DIGEST_MAX_BYTES
        from app.services.upload_sessions import ChecksumPending
        from app.workers.reference_importer import ImportedFile, ImportResult

        locked = await ReferenceDataService.lock_for_publication(session, dataset.id)
        if locked is None or locked.status != "uploading":
            raise StateError(
                f"Reference dataset {dataset.id} is not in 'uploading' status "
                f"(currently '{locked.status if locked else 'removed'}'); nothing to recover."
            )
        dataset = locked
        op = (
            await session.get(ReferenceTransferOperation, dataset.transfer_operation)
            if dataset.transfer_operation
            else None
        )
        declared = await session.scalar(
            select(func.count(ReferenceDatasetFile.id)).where(ReferenceDatasetFile.reference_dataset_id == dataset.id)
        )
        if declared:
            # A browser upload: its declared files and MD5s are the contract, so the upload's own
            # completion decides (every declared file received, verified, unchanged, declared MD5 equal).
            from app.services.reference_uploads import ReferenceUploads

            return await ReferenceUploads.finalize(session, dataset, user_id or dataset.uploaded_by_user_id)
        adapter = get_storage_adapter()
        if op is not None and op.kind == "import":
            # An import: its recorded outputs are the contract, never whatever a listing shows.
            checkpoints = await ReferenceRecovery._import_outputs(session, op)
        else:
            _op_id, checkpoints = await ReferenceRecovery._listed(session, dataset, adapter)
        op_id = dataset.transfer_operation

        factory = _factory()
        for cp in checkpoints:
            if (
                not upload_digests.trusted_md5(cp)
                and upload_digests.is_due(cp)
                and (cp.source_observed_size or 0) <= INLINE_DIGEST_MAX_BYTES
            ):
                await upload_digests.record_digest(factory, adapter, cp.id)
        for cp in checkpoints:
            await session.refresh(cp)
        if any(cp.last_error_category == "checksum_failed" for cp in checkpoints):
            raise ValidationError("A stored file could not be read back as it was received; cancel and re-import.")
        if any(not upload_digests.trusted_md5(cp) for cp in checkpoints):
            raise ChecksumPending("bioAF is checking the stored reference files. Try recovery again in a moment.")
        for cp in checkpoints:
            try:
                current = await adapter.object_identity(cp.source_uri)
            except StorageObjectNotFound:
                current = None
            if current is None or current.version != cp.source_version:
                raise ValidationError(
                    f"{cp.filename} is missing from storage or changed since it was stored; nothing was saved."
                )
        result = ImportResult(
            files=[
                ImportedFile(
                    filename=cp.filename,
                    gcs_uri=cp.source_uri,
                    size_bytes=cp.source_observed_size or 0,
                    md5=upload_digests.trusted_md5(cp),
                )
                for cp in checkpoints
            ]
        )
        finalized = await ReferenceDataService.finalize_import(session, reference_id=dataset.id, result=result)
        if finalized is None:
            raise StateError("The reference dataset was cancelled.")
        for cp in checkpoints:
            cp.stage = "filed"
            cp.digest_due_at = None
        # The operation that stored the files is done (an import's staged chunks, if any are left, are
        # removed by its cleanup retry).
        await session.execute(
            update(ReferenceTransferOperation)
            .where(
                ReferenceTransferOperation.id == op_id,
                or_(
                    ReferenceTransferOperation.kind == "recovery",
                    ReferenceTransferOperation.state.in_(("verifying", "recovery_required")),
                ),
            )
            .values(state="completed")
        )
        await session.flush()
        return finalized

    @staticmethod
    async def _import_outputs(session: AsyncSession, op: ReferenceTransferOperation) -> list[UploadCheckpoint]:
        """The outputs an import recorded, once it finished extracting (``verifying``). Every one must
        be fully stored; a running import continues by itself and is never published from a listing."""
        from app.exceptions import StateError, ValidationError

        if op.state != "verifying":
            raise StateError("The import is still running. Wait for it to finish, or cancel it and import again.")
        outputs = await ReferenceImports._outputs(session, op.id)
        if not outputs:
            raise ValidationError("The import recorded no files; cancel and import again.")
        unfinished = [cp.filename for cp in outputs if cp.stage != "received"]
        if unfinished:
            raise StateError(f"{', '.join(unfinished)} was not completely stored; cancel and import again.")
        return outputs

    @staticmethod
    async def _listed(session: AsyncSession, dataset: ReferenceDataset, adapter) -> tuple[str, list[UploadCheckpoint]]:
        """A dataset with no declared files and no import operation (stuck before the upgrade): what
        storage holds under its prefix, each object bound to one checkpoint of a recovery operation."""
        from app.adapters.models import StorageObjectNotFound
        from app.exceptions import StateError, ValidationError
        from app.services.reference_data_service import ReferenceDataService
        from app.services.reference_paths import ReferencePathSet
        from app.services.upload_service import _reference as upload_reference

        bucket = await ReferenceDataService._get_references_bucket(session)
        prefix_uri = adapter.build_uri(bucket, dataset.gcs_prefix)
        listed = await adapter.list_objects(prefix_uri, recursive=True)
        if not listed:
            raise ValidationError(
                f"Reference dataset {dataset.id} has no files under {prefix_uri}; cancel and re-import."
            )
        names = ReferencePathSet()
        entries: list[tuple[str, str]] = []
        for obj in listed:
            _b, key = adapter.parse_uri(obj.storage_uri)
            if not key.startswith(dataset.gcs_prefix):
                continue
            entries.append((names.add(key[len(dataset.gcs_prefix) :]), obj.storage_uri))
        op_id = dataset.transfer_operation
        if op_id is None or await session.get(ReferenceTransferOperation, op_id) is None:
            op_id = op_id or uuid.uuid4().hex
            session.add(
                ReferenceTransferOperation(
                    id=op_id,
                    organization_id=dataset.organization_id,
                    user_id=dataset.uploaded_by_user_id,
                    reference_dataset_id=dataset.id,
                    kind="recovery",
                    state="verifying",
                )
            )
            dataset.transfer_operation = op_id
            await session.flush()
        now = _now()
        checkpoints: list[UploadCheckpoint] = []
        for path, uri in entries:
            cp = await session.scalar(
                select(UploadCheckpoint).where(
                    UploadCheckpoint.purpose == "reference",
                    UploadCheckpoint.organization_id == dataset.organization_id,
                    UploadCheckpoint.source_uri == uri,
                    or_(
                        UploadCheckpoint.reference_dataset_id == dataset.id,
                        UploadCheckpoint.reference_dataset_id.is_(None),
                    ),
                    UploadCheckpoint.stage.not_in(("cancelling", "cancelled", "failed")),
                )
            )
            if cp is None:
                try:
                    identity = await adapter.object_identity(uri)
                except StorageObjectNotFound:
                    raise ValidationError(f"{path} disappeared from storage during recovery; try again.") from None
                cp = UploadCheckpoint(
                    id=str(uuid.uuid4()),
                    organization_id=dataset.organization_id,
                    user_id=dataset.uploaded_by_user_id,
                    purpose="reference",
                    kind="proxied",
                    stage="received",
                    filename=path,
                    source_uri=uri,
                    reference=upload_reference(),
                    reference_dataset_id=dataset.id,
                    reference_operation=op_id,
                    received_size=identity.size_bytes,
                    source_observed_size=identity.size_bytes,
                    source_version=identity.version,
                    source_native_md5=identity.native_md5,
                    digest_due_at=None if identity.native_md5 else now,
                )
                session.add(cp)
            elif cp.stage in ("issued", "transferring"):
                raise StateError(f"{path} is still being written; wait for the upload to finish or cancel it.")
            elif cp.stage == "received" and not upload_digests.trusted_md5(cp) and cp.digest_due_at is None:
                cp.digest_due_at = now
            checkpoints.append(cp)
        await session.commit()
        return op_id, checkpoints
