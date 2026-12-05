"""Settling direct uploads with the provider (storage lifecycle 11F/11G; review finding #2).

A direct upload may still write to storage until the provider confirms it cannot: a cancellation,
an abandoned session and a completion nobody reported are all settled here, never by a timeout
or by deleting a row.

- Session uploads (GCS resumable, S3 multipart): bioAF asks the provider. A cancelling or
  abandoned upload is cancelled with the provider; ``ENDED`` settles it, ``COMPLETED`` means the
  object landed first and it is removed (cancelled) or filed (never reported).
- Presigned URLs issued before upload sessions: after the URL's expiry plus one hour, the stored
  object decides. No object leaves the outcome unknown.
- When the provider cannot confirm an outcome after repeated tries, the upload keeps counting as
  a writer and is marked for an administrator, who may release it (audited, with an explicit
  acknowledgement that the transfer might still exist).
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.models import UploadSessionState, UploadSessionStatus
from app.exceptions import ConflictError, NotFoundError, ValidationError
from app.models.upload_checkpoint import UploadCheckpoint

logger = logging.getLogger("bioaf.upload_settlement")

# A presigned URL may still be in use this long after it expires.
LEGACY_GRACE = timedelta(hours=1)
# An issued session with no new bytes for this long is abandoned and cancelled with the provider,
# so a closed browser tab does not keep Destroy Storage waiting. Browsers send in chunks (GCS) or
# parts (S3), so a running upload shows new bytes well within this.
ABANDON_AFTER = timedelta(hours=1)
# How often an active session is checked.
ACTIVE_CHECK = timedelta(minutes=5)
# Backoff between unanswered checks; after the last one the upload needs an administrator.
UNANSWERED_BACKOFF = (
    timedelta(minutes=1),
    timedelta(minutes=2),
    timedelta(minutes=5),
    timedelta(minutes=15),
    timedelta(minutes=30),
)
NEEDS_RELEASE_AFTER = len(UNANSWERED_BACKOFF)
# Categories whose writer bioAF could not settle: an administrator may release them. An imported
# Reference Dataset output whose import operation cannot be found after a restart needs recovery.
UNCONFIRMED = frozenset({"outcome_unknown", "recovery_required"})
# An issued session whose handle was never recorded (the server stopped mid-issue).
_HANDLE_GRACE = timedelta(minutes=10)

SETTLING_STAGES = ("issued", "cancelling")

# Why an administrator cannot stop waiting for an upload (W4).
SETTLED_MEANWHILE = "This upload no longer needs your attention."
STILL_UPLOADING = "This file is still uploading. Wait for it to finish or cancel the upload."
CHECKING_STOPPED = "bioAF is checking that the upload has stopped."
# Why an upload was stopped, kept so an automatic stop is never shown as the uploader's choice.
STOP_REASONS = ("cancelled", "interrupted")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def first_check() -> datetime:
    return _now() + ACTIVE_CHECK


def settles_after(cp: UploadCheckpoint) -> datetime | None:
    """The earliest time bioAF expects to settle this writer, when it can say."""
    if cp.last_error_category in UNCONFIRMED:
        return None
    if cp.kind == "signed" and cp.grant_expires_at is not None:
        return cp.grant_expires_at + LEGACY_GRACE
    if cp.stage == "cancelling":
        return cp.next_reconcile_at
    return None


def needs_release(cp: UploadCheckpoint) -> bool:
    return cp.last_error_category in UNCONFIRMED


async def reconcile_due(session_factory, *, limit: int = 20) -> int:
    """Settle the uploads whose next check is due. Returns how many were checked."""
    now = _now()
    async with session_factory() as session:
        due = (
            (
                await session.execute(
                    select(UploadCheckpoint.id)
                    .where(
                        UploadCheckpoint.stage.in_(SETTLING_STAGES),
                        # Every cancelling upload, proxied ones included: removing received copies
                        # needs no provider session.
                        or_(UploadCheckpoint.kind.in_(("session", "signed")), UploadCheckpoint.stage == "cancelling"),
                        or_(UploadCheckpoint.next_reconcile_at.is_(None), UploadCheckpoint.next_reconcile_at <= now),
                    )
                    .order_by(UploadCheckpoint.next_reconcile_at.nulls_first())
                    .limit(limit)
                )
            )
            .scalars()
            .all()
        )
    for upload_id in due:
        try:
            await settle(session_factory, upload_id)
        except Exception as exc:
            logger.warning("Upload settlement check failed (error_type=%s)", type(exc).__name__)
    return len(due)


async def settle(session_factory, upload_id: str) -> str | None:
    """Check one upload with the provider and record what it confirms. Returns the stage after."""
    from app.services.upload_service import lock_upload

    async with session_factory() as session:
        await lock_upload(session, upload_id)
        cp = await session.get(UploadCheckpoint, upload_id, populate_existing=True)
        if cp is None or cp.stage not in SETTLING_STAGES:
            return cp.stage if cp else None
        if cp.stage == "cancelling" and cp.cancel_from_stage is not None:
            await _settle_received_cancellation(cp, session)
        elif cp.kind == "signed":
            await _settle_presigned(cp, session)
        elif cp.kind == "session":
            await _settle_session(cp, session)
        await session.commit()
        return cp.stage


async def _settle_session(cp: UploadCheckpoint, session: AsyncSession | None = None) -> None:
    from app.adapters.registry import get_storage_adapter

    now = _now()
    if not cp.session_handle:
        # The server stopped between creating the session and recording it: bioAF cannot reach it.
        if cp.created_at is not None and now - cp.created_at > _HANDLE_GRACE:
            _unanswered(cp, give_up=True)
        else:
            cp.next_reconcile_at = now + timedelta(minutes=1)
        return
    adapter = get_storage_adapter()
    cancelling = cp.stage == "cancelling"
    status = None
    if not cancelling:
        status = await adapter.inspect_upload_session(cp.source_uri, cp.session_handle)
        if status.state is UploadSessionState.ACTIVE:
            _record_progress(cp, status, now)
            if cp.progress_at is not None and now - cp.progress_at <= ABANDON_AFTER:
                cp.reconcile_attempts = 0
                cp.next_reconcile_at = now + ACTIVE_CHECK
                return
            logger.info("Upload %s had no new bytes for %s: cancelling it", cp.reference, ABANDON_AFTER)
            cp.stage = "cancelling"
            cp.last_error_category = "abandoned"
            cp.cancel_requested_at = now
            cancelling = True
    if cancelling:
        status = await adapter.cancel_upload_session(cp.source_uri, cp.session_handle)
    await _apply(cp, status, now, session)


async def _owned_by_another_upload(session: AsyncSession | None, cp: UploadCheckpoint) -> bool:
    """Whether another upload that is not settled away claims this object path.

    Upload paths are unique per upload, so this should never be true; if it is, the object at the
    path cannot be attributed to this upload, and it is neither deleted nor filed as this upload's.
    """
    if session is None:
        return False
    other = await session.scalar(
        select(UploadCheckpoint.id)
        .where(
            UploadCheckpoint.source_uri == cp.source_uri,
            UploadCheckpoint.id != cp.id,
            UploadCheckpoint.stage.in_(("issued", "transferring", "received", "filed")),
        )
        .limit(1)
    )
    return other is not None


async def _apply(
    cp: UploadCheckpoint, status: UploadSessionStatus, now: datetime, session: AsyncSession | None = None
) -> None:
    from app.adapters.registry import get_storage_adapter

    state = status.state
    if state is UploadSessionState.COMPLETED and await _owned_by_another_upload(session, cp):
        logger.warning("Upload %s: the object at its path belongs to another upload; not touching it", cp.reference)
        state = UploadSessionState.ENDED
    if state is UploadSessionState.COMPLETED:
        if cp.stage == "cancelling":
            # The last bytes landed before the cancellation: remove what was stored.
            await get_storage_adapter().delete(cp.source_uri)
            _settled(cp, "cancelled", _ended_category(cp))
        else:
            _received(cp, now)
        return
    if state is UploadSessionState.ENDED:
        _settled(cp, "cancelled", _ended_category(cp))
        return
    # ACTIVE while cancelling (a part still in flight) or no answer: not confirmed, check again.
    _unanswered(cp, give_up=False)


async def _settle_presigned(cp: UploadCheckpoint, session: AsyncSession | None = None) -> None:
    from app.adapters.registry import get_storage_adapter

    now = _now()
    grace_end = (cp.grant_expires_at or cp.created_at or now) + LEGACY_GRACE
    if now < grace_end:
        cp.next_reconcile_at = grace_end
        return
    try:
        stored = await get_storage_adapter().exists(cp.source_uri)
    except Exception as exc:
        logger.warning("Could not check a presigned upload's object (error_type=%s)", type(exc).__name__)
        _unanswered(cp, give_up=False)
        return
    if stored:
        status = UploadSessionStatus(state=UploadSessionState.COMPLETED)
        await _apply(cp, status, now, session)
        return
    # No object: the transfer may have ended, or may still be running. bioAF cannot tell. Keep
    # looking (an object that appears later is still handled) and let an administrator decide.
    cp.last_error_category = "outcome_unknown"
    cp.next_reconcile_at = now + timedelta(hours=1)


# Backoff for removing a cancelled upload's own copies when storage does not answer. An ordinary
# delete failure is retried; it is never treated as an unconfirmed transfer.
# How many older versions one settlement pass removes from a cancelled upload's own path.
_MAX_EXPOSED_VERSIONS = 20
CLEANUP_BACKOFF = (timedelta(minutes=1), timedelta(minutes=5), timedelta(minutes=15), timedelta(hours=1))


async def _settle_received_cancellation(cp: UploadCheckpoint, session: AsyncSession) -> None:
    """Remove the copies a cancelled upload owns, then settle it as cancelled.

    Both recorded places are checked: the ingest source (only the exact ``uploads/{id}/`` object,
    at the version observed now or when filing observed it) and the organized destination an
    interrupted filing may have published (only with this upload's server-owned tags and size). An
    object another File or upload names is never deleted, nor is anything at a legacy name-only
    path. Until every owned copy is accounted for the upload stays cancelling and is retried.
    """
    from app.services.storage_write_admission import StorageWritesPaused

    try:
        await _abort_stream_session(cp)
        await _remove_owned_copies(cp, session)
    except StorageWritesPaused:
        cp.next_reconcile_at = _now() + timedelta(minutes=5)
        return
    except Exception as exc:
        attempts = (cp.reconcile_attempts or 0) + 1
        cp.reconcile_attempts = attempts
        cp.next_reconcile_at = _now() + CLEANUP_BACKOFF[min(attempts, len(CLEANUP_BACKOFF)) - 1]
        logger.warning(
            "Upload %s: its stored copy could not be removed yet (error_type=%s)", cp.reference, type(exc).__name__
        )
        return
    cp.reconcile_attempts = 0
    _settled(cp, "cancelled", _ended_category(cp))


async def _abort_stream_session(cp: UploadCheckpoint) -> None:
    """A discarded import output may still have a provider upload session open (an S3 multipart
    upload a crash or a failed abort left behind): abort it by its recorded id, and forget the id
    only once storage confirms the session ended (or completed: its object is then removed as an
    owned copy). Anything else raises, so settlement retries with backoff and keeps the id."""
    from app.adapters.registry import get_storage_adapter
    from app.services.reference_imports import STREAM_SESSION

    if cp.session_protocol != STREAM_SESSION or not cp.session_handle:
        return
    status = await get_storage_adapter().cancel_upload_session(cp.source_uri, cp.session_handle)
    if status.state not in (UploadSessionState.ENDED, UploadSessionState.COMPLETED):
        # Storage has not confirmed it can accept nothing more: keep the handle and try again later.
        raise ConnectionError(f"the provider upload session is still {status.state.value}")
    cp.session_protocol = None
    cp.session_handle = None


async def _referenced_elsewhere(session: AsyncSession, cp: UploadCheckpoint, uri: str) -> bool:
    from sqlalchemy import func

    from app.models.file import File

    files = await session.scalar(
        select(func.count(File.id)).where(
            or_(File.storage_uri == uri, File.gcs_uri == uri, File.pending_storage_cleanup["uri"].astext == uri),
            File.deleted_at.is_(None),
        )
    )
    if files:
        return True
    from app.models.lab_document import LabDocument, LabDocumentVersion

    documents = await session.scalar(
        select(func.count(LabDocumentVersion.id)).where(
            or_(LabDocumentVersion.storage_uri == uri, LabDocumentVersion.gcs_uri == uri)
        )
    ) or await session.scalar(select(func.count(LabDocument.id)).where(LabDocument.storage_uri == uri))
    if documents:
        return True
    from app.models.reference_dataset import ReferenceDataset, ReferenceDatasetFile

    # A reference file row of a saved dataset, or of any dataset other than this upload's own.
    references = await session.scalar(
        select(func.count(ReferenceDatasetFile.id))
        .join(ReferenceDataset, ReferenceDataset.id == ReferenceDatasetFile.reference_dataset_id)
        .where(
            or_(ReferenceDatasetFile.storage_uri == uri, ReferenceDatasetFile.gcs_uri == uri),
            or_(
                ReferenceDataset.id != (cp.reference_dataset_id or -1),
                ReferenceDataset.status.not_in(("uploading", "failed")),
            ),
        )
    )
    if references:
        return True
    other = await session.scalar(
        select(func.count(UploadCheckpoint.id)).where(
            UploadCheckpoint.id != cp.id,
            UploadCheckpoint.stage.not_in(("cancelled", "failed")),
            or_(UploadCheckpoint.source_uri == uri, UploadCheckpoint.planned_destination == uri),
        )
    )
    return bool(other)


async def _remove_owned_copies(cp: UploadCheckpoint, session: AsyncSession) -> None:
    from app.adapters.models import ObjectChanged, StorageObjectNotFound
    from app.adapters.registry import get_storage_adapter
    from app.services.storage_write_admission import StorageWritesPaused, admitted
    from app.services.upload_service import UploadService

    adapter = get_storage_adapter()
    async with admitted(session, error=StorageWritesPaused):
        # The version-path copies interrupted Lab Document filings published: each removed only when
        # its owner tags name this upload and no saved version points at it.
        from app.services.lab_document_upload_service import LabDocumentUploadService

        published = LabDocumentUploadService.published_locations(cp) if cp.purpose == "lab_document" else []
        for uri in published:
            try:
                observed = await adapter.inspect_object(uri)
            except StorageObjectNotFound:
                continue
            if LabDocumentUploadService.is_owned_copy(observed, cp) and not await _referenced_elsewhere(
                session, cp, uri
            ):
                try:
                    await adapter.delete_if_unchanged(observed.identity)
                except ObjectChanged:
                    logger.warning("Upload %s: its published document copy changed; kept", cp.reference)
        # The organized copy an interrupted filing may have published.
        if cp.planned_destination and not UploadService._is_legacy_plan(cp) and cp.file_uuid is not None:
            try:
                observed = await adapter.inspect_object(cp.planned_destination)
            except StorageObjectNotFound:
                observed = None
            if (
                observed is not None
                and UploadService._is_owned_copy(observed, cp)
                and not await _referenced_elsewhere(session, cp, cp.planned_destination)
            ):
                try:
                    await adapter.delete_if_unchanged(observed.identity)
                except ObjectChanged:
                    logger.warning("Upload %s: its organized copy changed; kept", cp.reference)
        # The ingest copy, at its own unique path only. Every version at ``uploads/{id}/`` is this
        # upload's (no other writer is ever given that path), and removing the current version of a
        # versioned store can make an older one readable again. So each pass removes whatever is
        # readable there now, one observed version at a time (each delete guarded by its own
        # observation, never by what an earlier pass saw), and the upload settles only once nothing
        # is readable; otherwise it stays cancelling and the next pass continues from what is there.
        _bucket, key = adapter.parse_uri(cp.source_uri)
        own = _own_upload_prefix(cp, key)
        if own is None or not key.startswith(own) or await _referenced_elsewhere(session, cp, cp.source_uri):
            return
        for _ in range(_MAX_EXPOSED_VERSIONS):
            try:
                current = await adapter.object_identity(cp.source_uri)
            except StorageObjectNotFound:
                return
            try:
                await adapter.delete_if_unchanged(current)
            except ObjectChanged:
                continue  # replaced between the read and the delete: observe again
        raise RuntimeError("Versions of a cancelled upload are still readable")


def _own_upload_prefix(cp: UploadCheckpoint, key: str | None = None) -> str | None:
    """The key prefix only this upload was ever given: a data file's intake path, a Lab Document's
    staging path in the working bucket, or (a Reference Dataset file) its transfer operation's own
    prefix, whose last segment is the operation token. None when ownership of anything beyond the
    upload's own exact object is unknown (a reference checkpoint recorded before bindings existed,
    or one whose object is not under its operation's prefix, such as a recovered historical file)."""
    if cp.purpose == "lab_document":
        from app.services.lab_document_upload_service import PREFIX

        return f"{PREFIX}/uploads/{cp.id}/"
    if cp.purpose == "reference":
        if not cp.reference_operation or key is None:
            return None
        marker = f"/{cp.reference_operation}/"
        at = key.find(marker)
        if at < 0 or not key.endswith(f"{marker}{cp.filename}"):
            return None
        return key[: at + len(marker)]
    return f"uploads/{cp.id}/"


def _ended_category(cp: UploadCheckpoint) -> str:
    if cp.stage != "cancelling":
        return "expired"
    return cp.last_error_category if cp.last_error_category in ("abandoned", "interrupted") else "cancelled"


def stop_reason(cp: UploadCheckpoint) -> str:
    """Why a stopping upload was stopped: cancelled, interrupted, or timed out without progress."""
    if cp.last_error_category == "abandoned":
        return "timed_out"
    return "interrupted" if cp.last_error_category == "interrupted" else "cancelled"


def _record_progress(cp: UploadCheckpoint, status: UploadSessionStatus, now: datetime) -> None:
    received = status.received_bytes
    if received is not None and received > (cp.progress_bytes or 0):
        cp.progress_bytes = received
        cp.progress_at = now


def _received(cp: UploadCheckpoint, now: datetime) -> None:
    """The provider stored the whole object but nobody reported it: file it automatically.

    Only data file uploads are filed; a lab document or reference file is claimed by its own
    flow, so it just stops counting as a writer."""
    cp.stage = "received"
    cp.next_reconcile_at = None
    cp.next_attempt_at = now if cp.purpose == "file" else None
    cp.reconcile_attempts = 0
    logger.info("Upload %s finished without being reported; filing it", cp.reference)


def _settled(cp: UploadCheckpoint, stage: str, category: str) -> None:
    cp.stage = stage
    cp.last_error_category = category
    cp.next_reconcile_at = None
    cp.next_attempt_at = None
    logger.info("Upload %s settled: %s", cp.reference, category)


def _unanswered(cp: UploadCheckpoint, *, give_up: bool) -> None:
    attempts = (cp.reconcile_attempts or 0) + 1
    cp.reconcile_attempts = attempts
    if give_up or attempts >= NEEDS_RELEASE_AFTER:
        if cp.last_error_category not in UNCONFIRMED:
            logger.warning(
                "Upload %s: the provider did not confirm its outcome; it needs an administrator", cp.reference
            )
        cp.last_error_category = "outcome_unknown"
        cp.next_reconcile_at = _now() + timedelta(hours=1)
        return
    cp.next_reconcile_at = _now() + UNANSWERED_BACKOFF[attempts - 1]


async def release(
    session: AsyncSession, org_id: int, upload_id: str, user_id: int, *, reason: str, acknowledged: bool
) -> UploadCheckpoint:
    """An administrator's audited release of a writer whose outcome bioAF could not confirm.

    Only an upload marked as needing an administrator can be released: one the provider reports
    as running must be cancelled instead. The caller commits.
    """
    from app.services.audit_service import log_action
    from app.services.upload_service import lock_upload

    reason = (reason or "").strip()
    if not acknowledged:
        raise ValidationError("Confirm that you understand the transfer might still exist.")
    if not reason:
        raise ValidationError("A reason is required.")
    await lock_upload(session, upload_id)
    cp = await session.get(UploadCheckpoint, upload_id, populate_existing=True)
    if cp is None or cp.organization_id != org_id:
        raise NotFoundError("Upload not found")
    orphaned_output = cp.stage == "transferring" and cp.last_error_category == "recovery_required"
    if cp.stage not in SETTLING_STAGES and not orphaned_output:
        raise ConflictError(SETTLED_MEANWHILE)
    if not needs_release(cp):
        raise ConflictError(STILL_UPLOADING if cp.stage == "issued" else CHECKING_STOPPED)
    now = _now()
    cp.stage = "cancelled"
    cp.released_at = now
    cp.released_by_user_id = user_id
    cp.release_reason = reason[:2000]
    cp.next_reconcile_at = None
    await log_action(
        session,
        user_id=user_id,
        entity_type="upload",
        entity_id=0,
        action="upload_writer_released",
        details={
            "upload_id": upload_id,
            "reference": cp.reference,
            "filename": cp.filename,
            "reason": cp.release_reason,
            "acknowledged_transfer_may_exist": True,
        },
    )
    await session.flush()
    logger.info("Upload %s released by an administrator", cp.reference)
    return cp
