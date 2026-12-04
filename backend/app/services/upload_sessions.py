"""Confirming a purpose-bound browser upload session with the provider (shared by Lab Documents and
Reference Dataset files).

An upload is ``received`` only when the provider confirms the whole object and storage holds exactly
the declared number of bytes. An S3 upload is assembled once (a lost reply is resolved from the
provider's state, never by assembling again); a GCS session finishes itself. The received object's
version and size are pinned, and its MD5 is the provider's trustworthy one or, failing that, bioAF
reads the pinned version (``digest_due_at``, the shared checksum owner's schedule).
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.models import UploadedPart
from app.exceptions import DomainError, StateError
from app.models.upload_checkpoint import UploadCheckpoint

logger = logging.getLogger("bioaf.upload_sessions")


class ClientUpgradeRequired(DomainError):
    """An out-of-date page asked for an upload this storage cannot take from it."""

    status_code = 409
    code = "client_upgrade_required"


class ChecksumPending(DomainError):
    """bioAF is still reading the stored bytes' MD5: nothing is saved yet. Try again shortly."""

    status_code = 409
    code = "upload_verifying"


class UploadIncomplete(DomainError):
    """Storage holds a different number of bytes than the browser declared: nothing is saved."""

    status_code = 422
    code = "upload_incomplete"


async def ensure_received(
    session: AsyncSession, checkpoint: UploadCheckpoint, parts: list[UploadedPart] | None, *, noun: str
) -> None:
    """Move an issued session upload to received once the provider confirms the whole object.

    A stored object whose size differs from the declaration is refused and handed to settlement
    (which removes only what the upload owns): it is never saved. ``noun`` names the thing to upload
    again in messages ("document", "file")."""
    from app.adapters.models import UploadSessionState
    from app.adapters.registry import get_storage_adapter
    from app.services.upload_service import UploadNotFinished, UploadService, _update_checkpoint

    if checkpoint.kind != "session" or not checkpoint.session_handle:
        raise StateError(f"This upload cannot be confirmed with storage. Upload the {noun} again.")
    adapter = get_storage_adapter()
    uri, handle = checkpoint.source_uri, checkpoint.session_handle
    if checkpoint.session_protocol == "s3_multipart":
        status = await UploadService._assemble_once(adapter, checkpoint.id, checkpoint, parts)
    else:
        status = await adapter.inspect_upload_session(uri, handle)
    if status.state is UploadSessionState.ENDED:
        raise StateError(f"This upload expired before it finished. Upload the {noun} again.")
    if status.state is not UploadSessionState.COMPLETED:
        raise UploadNotFinished("The upload has not finished sending. Try again in a moment.")
    identity = await adapter.object_identity(uri)
    if checkpoint.expected_size is not None and identity.size_bytes != checkpoint.expected_size:
        now = datetime.now(UTC)
        await _update_checkpoint(
            checkpoint.id,
            stage="cancelling",
            cancel_from_stage="received",
            last_error_category="size_mismatch",
            cancel_requested_at=now,
            received_size=identity.size_bytes,
            next_reconcile_at=now,
        )
        logger.warning("Upload %s: storage holds a different size than declared; not saved", checkpoint.reference)
        raise UploadIncomplete(
            "The upload did not finish: storage holds a different amount of data than the file that "
            f"was sent. Nothing was saved. Upload the {noun} again. Reference {checkpoint.reference}."
        )
    await _update_checkpoint(
        checkpoint.id,
        stage="received",
        received_size=identity.size_bytes,
        source_observed_size=identity.size_bytes,
        source_version=identity.version,
        source_native_md5=identity.native_md5,
        # No trustworthy MD5 from storage: bioAF reads the received version before it is saved.
        digest_due_at=None if identity.native_md5 else datetime.now(UTC),
        next_reconcile_at=None,
    )
