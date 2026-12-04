"""Browser uploads of Reference Dataset files through provider sessions (one contract on every cloud).

A dataset upload is one transfer operation. Its token is the last segment of the dataset's object
prefix, so only this operation ever writes there. Each declared file gets its own purpose-bound
upload checkpoint (``purpose='reference'``, bound to the dataset, the operation and the file's
path), committed with the dataset before any provider session exists, so every file counts as a
storage writer from the moment bytes may arrive.

The page sends each file through the shared driver (a GCS resumable session or S3 multipart parts)
and confirms it: storage must hold exactly the declared bytes, and bioAF must know the MD5 of
exactly that stored version (storage's own trustworthy MD5, else the shared checksum owner reads the
pinned version: inline up to ``INLINE_DIGEST_MAX_BYTES``, otherwise in the ``upload-digests`` job,
answering ``upload_verifying`` meanwhile). Finalizing the dataset makes it active (or pending
approval) once, only after every file is verified and still exactly the verified version.

Failures never save a dataset: a declared MD5 that differs, bytes replaced after verification, or a
read that cannot be completed fails the dataset and hands every file to settlement, which removes
only objects under this operation's own prefix. An out-of-date page (no ``contract_version``) can
still send to a GCS session; on S3 it is refused and nothing is left behind.
"""

from __future__ import annotations

import base64
import binascii
import logging
import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.models import UploadedPart, UploadSessionGrant
from app.exceptions import ConflictError, NotFoundError, StateError, UnprocessableError, ValidationError
from app.models.reference_dataset import ReferenceDataset, ReferenceDatasetFile
from app.models.reference_transfer import ReferenceTransferOperation
from app.models.upload_checkpoint import UploadCheckpoint
from app.services import upload_digests
from app.services.audit_service import log_action
from app.services.upload_sessions import ChecksumPending, ClientUpgradeRequired

logger = logging.getLogger("bioaf.reference_uploads")

# The browser upload contract this server speaks (see ReferenceUploadInitRequest.contract_version).
REFERENCE_UPLOAD_CONTRACT = 2
# A file storage reports no MD5 for is read at confirmation up to this size, otherwise by the job.
INLINE_DIGEST_MAX_BYTES = 64 * 1024 * 1024
# How long the page may use an issued session (GCS resumable sessions last a week; S3 has no expiry).
RESUMABLE_SESSION_TTL = timedelta(days=6)

_UNKNOWN_UPLOAD = "Upload not found"


class ReferenceChecksumFailed(UnprocessableError):
    """A file's stored bytes could not be confirmed as the file that was sent: nothing is saved."""

    code = "upload_checksum_failed"


def _md5_hex(value: str | None) -> str | None:
    """A declared or recorded MD5 as lowercase hex: hex is kept; base64 (GCS ``md5Hash``, legacy
    manifests) is decoded. Anything else is returned as given and will not match."""
    if not value:
        return None
    text = value.strip()
    if len(text) == 32:
        try:
            int(text, 16)
            return text.lower()
        except ValueError:
            pass
    try:
        raw = base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError):
        return text
    return raw.hex() if len(raw) == 16 else text


def _slugify(value: str) -> str:
    from app.services.reference_data_service import _slugify as slug

    return slug(value)


async def references_bucket(session: AsyncSession) -> str:
    from app.services.reference_data_service import ReferenceDataService

    return await ReferenceDataService._get_references_bucket(session)


class ReferenceUploads:
    @staticmethod
    async def _begin_session(adapter, uri: str, *, content_type: str, size_bytes: int, origin: str | None):
        """Open the provider session the browser sends one file to. Patch point in tests."""
        return await adapter.begin_upload_session(uri, content_type=content_type, size_bytes=size_bytes, origin=origin)

    # --- Initiation -------------------------------------------------------------------------

    @staticmethod
    async def initiate(
        session: AsyncSession,
        org_id: int,
        user_id: int,
        request,
        *,
        origin: str | None = None,
    ) -> tuple[ReferenceDataset, list[dict]]:
        """Record the dataset, its operation and one checkpoint per file (committed), then open a
        provider session for each file. Returns the dataset and one slot per file."""
        from app.adapters.registry import get_storage_adapter
        from app.services.reference_paths import ReferencePathSet
        from app.services.storage_write_admission import require_store_usable
        from app.services.upload_service import _reference as upload_reference
        from app.services.upload_settlement import first_check

        if not request.files:
            raise ValidationError("init_upload requires at least one file in `files`")
        names = ReferencePathSet()
        paths = [names.add(spec.filename) for spec in request.files]
        for spec in request.files:
            if spec.size_bytes is None or spec.size_bytes < 0:
                raise ValidationError("Each file needs its size in bytes.")
        existing = await session.execute(
            select(ReferenceDataset.id).where(
                ReferenceDataset.organization_id == org_id,
                ReferenceDataset.name == request.name,
                ReferenceDataset.version == request.version,
            )
        )
        if existing.scalar_one_or_none() is not None:
            raise ConflictError(f"Reference '{request.name}' version '{request.version}' already exists")
        bucket = await references_bucket(session)
        await require_store_usable(session, "references")

        adapter = get_storage_adapter()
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
            file_count=len(request.files),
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
                kind="upload",
                state="running",
            )
        )
        tokens: list[str] = []
        now = datetime.now(UTC)
        for spec, path in zip(request.files, paths):
            uri = adapter.build_uri(bucket, f"{prefix}{path}")
            session.add(
                ReferenceDatasetFile(
                    reference_dataset_id=dataset.id,
                    filename=path,
                    storage_uri=uri,
                    size_bytes=spec.size_bytes,
                    md5_checksum=spec.md5_checksum,
                )
            )
            token = str(uuid.uuid4())
            tokens.append(token)
            session.add(
                UploadCheckpoint(
                    id=token,
                    organization_id=org_id,
                    user_id=user_id,
                    purpose="reference",
                    kind="session",
                    stage="issued",
                    filename=path,
                    source_uri=uri,
                    expected_size=spec.size_bytes,
                    expected_md5=_md5_hex(spec.md5_checksum),
                    reference=upload_reference(),
                    reference_dataset_id=dataset.id,
                    reference_operation=operation,
                    progress_at=now,
                )
            )
        await log_action(
            session,
            user_id=user_id,
            entity_type="reference_dataset",
            entity_id=dataset.id,
            action="upload_initiated",
            details={
                "name": request.name,
                "version": request.version,
                "category": request.category,
                "scope": request.scope,
                "file_count": len(request.files),
                "bucket": bucket,
                "gcs_prefix": prefix,
            },
        )
        # Every file is a writer before any session exists, and survives a restart.
        await session.commit()
        dataset_id = dataset.id

        grants: list[UploadSessionGrant] = []
        try:
            for spec, token in zip(request.files, tokens):
                cp = await session.get(UploadCheckpoint, token)
                grant = await ReferenceUploads._begin_session(
                    adapter,
                    cp.source_uri,
                    content_type=spec.content_type or "application/octet-stream",
                    size_bytes=spec.size_bytes,
                    origin=origin,
                )
                grants.append(grant)
                cp.session_protocol = grant.protocol
                cp.session_handle = grant.handle
                cp.next_reconcile_at = first_check()
                await session.commit()
                if request.contract_version < REFERENCE_UPLOAD_CONTRACT and grant.protocol != "gcs_resumable":
                    raise ClientUpgradeRequired(
                        "This page is out of date and cannot upload reference files to this storage. "
                        "Reload bioAF, then upload the reference again."
                    )
        except Exception:
            # Nothing was handed to the browser: cancel every session opened and remove the dataset.
            await ReferenceUploads._withdraw(session, dataset_id, org_id, user_id)
            raise

        dataset = await session.get(ReferenceDataset, dataset_id)
        expires_at = datetime.now(UTC) + RESUMABLE_SESSION_TTL
        slots = []
        for spec, path, token, grant in zip(request.files, paths, tokens, grants):
            slots.append(
                {
                    "filename": path,
                    "session_url": grant.url if grant.protocol == "gcs_resumable" else None,
                    "expires_at": expires_at,
                    "upload_token": token,
                    "upload": {"protocol": grant.protocol, "url": grant.url, "part_size": grant.part_size},
                }
            )
        return dataset, slots

    @staticmethod
    async def _withdraw(session: AsyncSession, dataset_id: int, org_id: int, user_id: int) -> None:
        """Undo an initiation nobody was given: cancel every checkpoint with the provider (settlement
        keeps trying if it does not confirm) and remove the dataset row."""
        from app.services.upload_settlement import settle
        from app.services.upload_service import _session_factory

        await session.rollback()
        now = datetime.now(UTC)
        await session.execute(
            update(UploadCheckpoint)
            .where(UploadCheckpoint.reference_dataset_id == dataset_id, UploadCheckpoint.purpose == "reference")
            .values(
                stage="cancelling",
                last_error_category="cancelled",
                cancel_requested_at=now,
                next_reconcile_at=now,
            )
        )
        tokens = (
            (
                await session.execute(
                    select(UploadCheckpoint.id).where(UploadCheckpoint.reference_dataset_id == dataset_id)
                )
            )
            .scalars()
            .all()
        )
        await session.execute(
            update(ReferenceTransferOperation)
            .where(ReferenceTransferOperation.reference_dataset_id == dataset_id)
            .values(state="cancelled", cancel_requested_at=now)
        )
        dataset = await session.get(ReferenceDataset, dataset_id)
        if dataset is not None:
            await session.delete(dataset)
        await session.commit()
        for token in tokens:
            try:
                await settle(_session_factory(), token)
            except Exception as exc:  # the background settlement keeps trying
                logger.warning("Withdrawn reference upload not confirmed yet (error_type=%s)", type(exc).__name__)

    # --- One file's upload ------------------------------------------------------------------

    @staticmethod
    async def _load(
        session: AsyncSession, org_id: int, reference_id: int, token: str, user_id: int | None = None
    ) -> UploadCheckpoint:
        """This dataset's own reference upload in this Organization (and, when given, only the
        uploader's). Any other purpose, dataset, Organization or user is answered like an unknown
        token."""
        checkpoint = await session.get(UploadCheckpoint, token, populate_existing=True)
        if (
            checkpoint is None
            or checkpoint.purpose != "reference"
            or checkpoint.organization_id != org_id
            or checkpoint.reference_dataset_id != reference_id
            or (user_id is not None and checkpoint.user_id != user_id)
        ):
            raise NotFoundError(_UNKNOWN_UPLOAD)
        return checkpoint

    @staticmethod
    async def sign_parts(
        session: AsyncSession, org_id: int, user_id: int, reference_id: int, token: str, part_numbers: list[int]
    ) -> dict[int, str]:
        from app.adapters.registry import get_storage_adapter

        checkpoint = await ReferenceUploads._load(session, org_id, reference_id, token, user_id)
        if checkpoint.kind != "session" or checkpoint.stage != "issued":
            raise StateError("Only an upload that is still being sent can get part links.")
        if checkpoint.session_protocol != "s3_multipart" or not checkpoint.session_handle:
            raise StateError("This upload is not sent in parts.")
        numbers = sorted(set(part_numbers))
        if not numbers or numbers[0] < 1 or numbers[-1] > 10_000:
            raise ValidationError("Part numbers must be between 1 and 10000.")
        return await get_storage_adapter().sign_upload_parts(checkpoint.source_uri, checkpoint.session_handle, numbers)

    @staticmethod
    def _refuse_ended(checkpoint: UploadCheckpoint) -> None:
        if checkpoint.stage not in ("cancelling", "cancelled", "failed"):
            return
        if checkpoint.last_error_category == "checksum_failed":
            raise ReferenceChecksumFailed(
                f"bioAF could not confirm the stored file {checkpoint.filename!r} is the file that was sent. "
                f"Nothing was saved. Upload the reference again. Reference {checkpoint.reference}."
            )
        raise StateError("This upload was cancelled or did not finish. Upload the reference again.")

    @staticmethod
    async def complete(
        session: AsyncSession,
        org_id: int,
        user_id: int,
        reference_id: int,
        token: str,
        parts: list[UploadedPart] | None,
    ) -> None:
        """The page sent one file: confirm the provider has exactly the declared bytes."""
        from app.services.upload_service import lock_upload
        from app.services.upload_sessions import ensure_received

        await lock_upload(session, token)
        checkpoint = await ReferenceUploads._load(session, org_id, reference_id, token, user_id)
        ReferenceUploads._refuse_ended(checkpoint)
        if checkpoint.stage == "issued":
            await ensure_received(session, checkpoint, parts, noun="reference")

    @staticmethod
    async def confirm_checksum(
        session_factory, org_id: int, user_id: int | None, reference_id: int, token: str
    ) -> None:
        """Return once this received file's MD5 is known; read a small one now (when due), answer
        ``upload_verifying`` while the job reads a larger one. Holds no lock while reading."""
        from app.adapters.registry import get_storage_adapter

        async with session_factory() as session:
            checkpoint = await ReferenceUploads._load(session, org_id, reference_id, token, user_id)
            needs_read = (
                checkpoint.stage == "received"
                and upload_digests.is_due(checkpoint)
                and not upload_digests.trusted_md5(checkpoint)
                and (checkpoint.source_observed_size or 0) <= INLINE_DIGEST_MAX_BYTES
            )
        if needs_read:
            await upload_digests.record_digest(session_factory, get_storage_adapter(), token)
        async with session_factory() as session:
            checkpoint = await ReferenceUploads._load(session, org_id, reference_id, token, user_id)
            ReferenceUploads._refuse_ended(checkpoint)
            if checkpoint.stage == "received" and not upload_digests.trusted_md5(checkpoint):
                raise ChecksumPending(
                    "bioAF is checking the stored reference file. Nothing is saved yet; try again in a moment."
                )

    @staticmethod
    async def status(session: AsyncSession, org_id: int, user_id: int, reference_id: int, token: str) -> dict:
        checkpoint = await ReferenceUploads._load(session, org_id, reference_id, token, user_id)
        state = upload_digests.checksum_state(checkpoint)
        return {
            "upload_token": checkpoint.id,
            "reference": checkpoint.reference,
            "filename": checkpoint.filename,
            "stage": checkpoint.stage,
            "expected_size": checkpoint.expected_size,
            "received_size": checkpoint.received_size,
            "checksum": state,
            "md5": upload_digests.trusted_md5(checkpoint) if state == "verified" else None,
        }

    @staticmethod
    async def cancel(
        session: AsyncSession, org_id: int, user_id: int, reference_id: int, token: str, *, reason: str
    ) -> str:
        from app.services.upload_service import UploadService

        await ReferenceUploads._load(session, org_id, reference_id, token, user_id)
        return await UploadService.cancel_upload(session, org_id, token, user_id, reason=reason)

    # --- The dataset ------------------------------------------------------------------------

    @staticmethod
    async def checkpoints(session: AsyncSession, dataset: ReferenceDataset) -> dict[int, UploadCheckpoint]:
        """Each file row's upload checkpoint: by the dataset's operation binding, or (a dataset begun
        before bindings existed) by the file's exact object."""
        rows = list(dataset.files)
        uris = [f.storage_uri for f in rows]
        conditions = [UploadCheckpoint.source_uri.in_(uris)]
        if dataset.transfer_operation:
            conditions.append(UploadCheckpoint.reference_operation == dataset.transfer_operation)
        found = (
            (
                await session.execute(
                    select(UploadCheckpoint)
                    .where(
                        UploadCheckpoint.organization_id == dataset.organization_id,
                        UploadCheckpoint.purpose == "reference",
                        or_(*conditions),
                    )
                    .execution_options(populate_existing=True)
                )
            )
            .scalars()
            .all()
        )
        by_uri: dict[str, UploadCheckpoint] = {}
        for cp in found:
            # A bound checkpoint of another dataset is never this dataset's.
            if cp.reference_dataset_id not in (None, dataset.id):
                continue
            current = by_uri.get(cp.source_uri)
            # Prefer the live upload over one an earlier abort settled at the same path.
            if current is None or current.stage in ("cancelled", "failed"):
                by_uri[cp.source_uri] = cp
        return {f.id: by_uri[f.storage_uri] for f in rows if f.storage_uri in by_uri}

    @staticmethod
    async def finalize(session: AsyncSession, dataset: ReferenceDataset, user_id: int) -> ReferenceDataset:
        """Make the dataset active (or pending approval) once every file is received, verified, and
        still exactly the verified version. Otherwise nothing changes (``upload_verifying`` /
        incomplete) or the dataset fails (checksum failure), committed before raising."""
        from app.adapters.models import StorageObjectNotFound
        from app.adapters.registry import get_storage_adapter
        from app.services.upload_service import UploadNotFinished, _session_factory, lock_upload
        from app.services.upload_sessions import ensure_received

        if dataset.status != "uploading":
            raise StateError(f"Cannot finalize: status is '{dataset.status}', expected 'uploading'")
        files = sorted(dataset.files, key=lambda f: f.filename)
        by_file = await ReferenceUploads.checkpoints(session, dataset)
        for cp in by_file.values():
            await lock_upload(session, cp.id)

        not_sent = [f.filename for f in files if f.id not in by_file]
        if not_sent:
            raise ValidationError(f"Upload incomplete: no upload is recorded for: {', '.join(not_sent)}")
        not_finished: list[str] = []
        for f in files:
            cp = by_file[f.id]
            if cp.stage == "issued":
                try:
                    await ensure_received(session, cp, None, noun="reference")
                except (UploadNotFinished, ValidationError):
                    not_finished.append(f.filename)
        by_file = await ReferenceUploads.checkpoints(session, dataset)
        failed = [by_file[f.id] for f in files if by_file[f.id].last_error_category == "checksum_failed"]
        if failed:
            return await ReferenceUploads._fail(
                session, dataset, user_id, failed[0].filename, "the stored bytes could not be confirmed"
            )
        ended = [f.filename for f in files if by_file[f.id].stage in ("cancelling", "cancelled", "failed")]
        if ended:
            raise StateError(
                f"The upload of {', '.join(ended)} was cancelled or did not finish. Upload the reference again."
            )
        if not_finished:
            raise ValidationError(f"Upload incomplete: missing files in storage: {', '.join(not_finished)}")

        # Every file is received. Its MD5 must be known: read small ones now, wait for the rest.
        adapter = get_storage_adapter()
        factory = _session_factory()
        pending = [by_file[f.id] for f in files if not upload_digests.trusted_md5(by_file[f.id])]
        for cp in pending:
            if cp.digest_due_at is None:
                cp.digest_due_at = datetime.now(UTC)
        await session.commit()
        for cp in pending:
            if upload_digests.is_due(cp) and (cp.source_observed_size or 0) <= INLINE_DIGEST_MAX_BYTES:
                await upload_digests.record_digest(factory, adapter, cp.id)
        by_file = await ReferenceUploads.checkpoints(session, dataset)
        failed = [by_file[f.id] for f in files if by_file[f.id].last_error_category == "checksum_failed"]
        if failed:
            return await ReferenceUploads._fail(
                session, dataset, user_id, failed[0].filename, "the stored bytes could not be confirmed"
            )
        if any(not upload_digests.trusted_md5(by_file[f.id]) for f in files):
            raise ChecksumPending(
                "bioAF is checking the stored reference files. Nothing is saved yet; try again in a moment."
            )

        # Each file must still be exactly the version verified, and match any MD5 the page declared.
        for f in files:
            cp = by_file[f.id]
            trusted = upload_digests.trusted_md5(cp)
            try:
                current = await adapter.object_identity(cp.source_uri)
            except StorageObjectNotFound:
                current = None
            changed = current is None or (
                (cp.source_version is not None and current.version != cp.source_version)
                or (cp.source_observed_size is not None and current.size_bytes != cp.source_observed_size)
                or (current.native_md5 is not None and current.native_md5 != trusted)
            )
            if changed:
                await upload_digests.fail_checksum(factory, cp.id)
                return await ReferenceUploads._fail(
                    session, dataset, user_id, f.filename, "it changed in storage after it was verified"
                )
            declared = cp.expected_md5 or _md5_hex(f.md5_checksum)
            if declared and declared != trusted:
                await upload_digests.fail_checksum(factory, cp.id)
                return await ReferenceUploads._fail(
                    session,
                    dataset,
                    user_id,
                    f.filename,
                    f"md5 mismatch: declared {declared}, stored bytes {trusted}",
                )

        from app.services.reference_data_service import ReferenceDataService

        locked = await ReferenceDataService.lock_for_publication(session, dataset.id)
        if locked is None or locked.status != "uploading":
            # A concurrent finalization saved (or removed) it first: nothing is saved twice.
            if locked is None:
                raise StateError("The reference upload was cancelled.")
            return locked
        manifest: dict[str, str] = {}
        total = 0
        for f in files:
            cp = by_file[f.id]
            md5 = upload_digests.trusted_md5(cp)
            f.md5_checksum = md5
            f.size_bytes = cp.source_observed_size
            manifest[f.filename] = md5
            total += cp.source_observed_size or 0
            cp.stage = "filed"
            cp.next_reconcile_at = None
            cp.digest_due_at = None
        from app.services.file_type_utils import detect_reference_file_type

        for f in files:
            f.file_type = f.file_type or detect_reference_file_type(f.filename)
        dataset.md5_manifest_json = manifest
        dataset.total_size_bytes = total
        dataset.status = "pending_approval" if dataset.scope == "public" else "active"
        if dataset.transfer_operation:
            await session.execute(
                update(ReferenceTransferOperation)
                .where(ReferenceTransferOperation.id == dataset.transfer_operation)
                .values(state="completed")
            )
        await session.flush()
        await log_action(
            session,
            user_id=user_id,
            entity_type="reference_dataset",
            entity_id=dataset.id,
            action="upload_completed",
            details={
                "name": dataset.name,
                "version": dataset.version,
                "scope": dataset.scope,
                "file_count": len(files),
                "total_size_bytes": total,
                "final_status": dataset.status,
            },
        )
        return dataset

    @staticmethod
    async def _fail(session: AsyncSession, dataset: ReferenceDataset, user_id: int, filename: str, why: str):
        """Fail the dataset, hand every unsaved file to settlement, commit, and refuse."""
        note = f"md5 mismatch for {filename}: {why}" if why.startswith("md5") else f"{filename}: {why}"
        dataset.status = "failed"
        dataset.deprecation_note = note
        await ReferenceUploads.discard(session, dataset)
        await log_action(
            session,
            user_id=user_id,
            entity_type="reference_dataset",
            entity_id=dataset.id,
            action="upload_failed",
            details={"reason": "checksum_failed", "filename": filename},
        )
        await session.commit()
        raise ReferenceChecksumFailed(
            f"bioAF could not confirm the stored reference file {filename!r} ({why}). Nothing was saved. "
            "Upload the reference again."
        )

    @staticmethod
    async def discard(session: AsyncSession, dataset: ReferenceDataset) -> list[str]:
        """Hand every unsaved file of this dataset to settlement: an upload still being sent is
        cancelled with the provider; stored bytes are removed (only under this operation's own
        prefix). Returns the checkpoint ids to settle now."""
        now = datetime.now(UTC)
        tokens: list[str] = []
        for cp in (await ReferenceUploads.checkpoints(session, dataset)).values():
            if cp.stage in ("issued", "received", "transferring", "filed"):
                if cp.stage != "issued":
                    cp.cancel_from_stage = "received" if cp.stage == "filed" else cp.stage
                cp.stage = "cancelling"
                if cp.last_error_category != "checksum_failed":
                    cp.last_error_category = "cancelled"
                cp.cancel_requested_at = now
                cp.next_reconcile_at = now
                cp.reconcile_attempts = 0
                cp.digest_due_at = None
            if cp.stage == "cancelling":
                tokens.append(cp.id)
        if dataset.transfer_operation:
            await session.execute(
                update(ReferenceTransferOperation)
                .where(
                    ReferenceTransferOperation.id == dataset.transfer_operation,
                    ReferenceTransferOperation.state.in_(("running", "verifying")),
                )
                .values(state="cancelled", cancel_requested_at=now)
            )
        await session.flush()
        return tokens

    @staticmethod
    async def abort(session: AsyncSession, dataset: ReferenceDataset, user_id: int) -> None:
        """Cancel an unsaved upload: every file goes to settlement (which cancels sessions with the
        provider and removes stored bytes under this operation's own prefix) and the dataset row is
        removed. The caller commits.

        A dataset already active, awaiting approval or deprecated is never aborted: its files may be
        in use, and abort must never become a way to delete another dataset's objects. The row lock
        orders abort against a concurrent finalization."""
        from app.services.reference_data_service import ReferenceDataService

        dataset = await ReferenceDataService.lock_for_publication(session, dataset.id) or dataset
        if dataset.status not in ("uploading", "failed"):
            raise StateError(
                f"Reference '{dataset.name}' version '{dataset.version}' is {dataset.status}; only an "
                "unfinished upload can be aborted."
            )
        await ReferenceUploads.discard(session, dataset)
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
