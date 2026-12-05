"""The one checksum owner for uploads saved only with the MD5 of exactly their stored bytes.

Lab Documents and Reference Dataset files follow one contract on every provider: storage's own
trustworthy MD5 when it reports one (GCS ``md5Hash``, an S3 single-part object), otherwise bioAF
reads the received object's pinned version. A small object is read inline when completion is
confirmed (the caller decides its bound); a larger one by the ``upload-digests`` job while the page
keeps checking (``upload_verifying``). Never an S3 ETag, never a guess.

Rules shared by every purpose:

- One reader at a time: ``claim_digest`` is a single conditional statement that takes the read,
  counts the attempt, and holds a lease the read renews while it makes progress. Another reader may
  take over only after the lease lapses (a crashed process).
- Every outcome is written conditionally: a success only while no MD5 is recorded for the same
  pinned version; a retry or failure only by the current claimant. A stale reader can neither
  overwrite nor invalidate another reader's result.
- A failed read is retried with growing waits; bytes that changed or vanished, or a read that keeps
  failing, end the upload ``checksum_failed`` (settlement removes only what the upload owns).
- Each purpose is its own lane in the job, so a very large reference read never delays a document.

What a verified MD5 then allows (filing a document, finalizing a dataset) stays with each purpose's
own service. A data file upload (``purpose='file'``) is never admitted here.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import or_, select, update

from app.models.upload_checkpoint import UploadCheckpoint

logger = logging.getLogger("bioaf.upload_digests")

# The purposes saved only with a verified MD5.
DIGEST_PURPOSES = ("lab_document", "reference")
# A read that fails is retried with growing waits; after this many attempts the upload ends unsaved.
MAX_DIGEST_ATTEMPTS = 5
# A reader owns an upload's MD5 read for this long, extended while the read makes progress.
DIGEST_LEASE = timedelta(minutes=10)
# Uploads one job pass reads per purpose.
PER_PURPOSE_LIMIT = 5


def digest_retry_delay(attempts: int) -> timedelta:
    return timedelta(minutes=min(2**attempts, 30))


def trusted_md5(checkpoint: UploadCheckpoint) -> str | None:
    """The MD5 of exactly the received bytes: storage's own trustworthy report, or bioAF's read."""
    return checkpoint.source_native_md5 or checkpoint.source_streamed_md5


def checksum_state(checkpoint: UploadCheckpoint) -> str | None:
    """``verified``, ``pending`` (received, being read), ``failed``, or None (nothing received)."""
    # A failure outranks an MD5 recorded earlier: those bytes are not what would be saved.
    if checkpoint.last_error_category == "checksum_failed":
        return "failed"
    if trusted_md5(checkpoint):
        return "verified"
    if checkpoint.stage == "received":
        return "pending"
    return None


def is_due(checkpoint: UploadCheckpoint, now: datetime | None = None) -> bool:
    """Whether a read of this upload is due under the shared schedule (never bypassing backoff)."""
    now = now or datetime.now(UTC)
    return checkpoint.digest_due_at is not None and checkpoint.digest_due_at <= now


async def record_due_digests(session_factory, *, limit: int = PER_PURPOSE_LIMIT) -> int:
    """Read the MD5 of due received uploads, oldest first within each purpose; the purposes run side
    by side so one long read never holds up another purpose. Returns how many were recorded."""
    from app.adapters.registry import get_storage_adapter

    adapter = get_storage_adapter()

    async def lane(purpose: str) -> int:
        now = datetime.now(UTC)
        async with session_factory() as session:
            due = (
                (
                    await session.execute(
                        select(UploadCheckpoint.id)
                        .where(
                            UploadCheckpoint.purpose == purpose,
                            UploadCheckpoint.stage == "received",
                            UploadCheckpoint.digest_due_at.is_not(None),
                            UploadCheckpoint.digest_due_at <= now,
                        )
                        .order_by(UploadCheckpoint.digest_due_at)
                        .limit(limit)
                    )
                )
                .scalars()
                .all()
            )
        recorded = 0
        for token in due:
            recorded += await record_digest(session_factory, adapter, token)
        return recorded

    results = await asyncio.gather(*(lane(p) for p in DIGEST_PURPOSES), return_exceptions=True)
    total = 0
    for purpose, result in zip(DIGEST_PURPOSES, results):
        if isinstance(result, BaseException):
            logger.warning("Upload digests for %s failed (error_type=%s)", purpose, type(result).__name__)
            continue
        total += result
    return total


async def claim_digest(session_factory, token: str) -> int | None:
    """Take sole ownership of the next read of this upload's MD5, or None when it is not due,
    already known, not an admitted purpose, or another reader holds it."""
    now = datetime.now(UTC)
    async with session_factory() as session:
        claimed = await session.scalar(
            update(UploadCheckpoint)
            .where(
                UploadCheckpoint.id == token,
                UploadCheckpoint.purpose.in_(DIGEST_PURPOSES),
                UploadCheckpoint.stage == "received",
                UploadCheckpoint.source_native_md5.is_(None),
                UploadCheckpoint.source_streamed_md5.is_(None),
                or_(UploadCheckpoint.digest_due_at.is_(None), UploadCheckpoint.digest_due_at <= now),
            )
            .values(attempts=UploadCheckpoint.attempts + 1, digest_due_at=now + DIGEST_LEASE)
            .returning(UploadCheckpoint.attempts)
        )
        await session.commit()
    return claimed


def owned_by(token: str, claim: int):
    """The conditions under which a reader's outcome may still be written: its claim is the
    current one and no MD5 has been recorded."""
    return (
        UploadCheckpoint.id == token,
        UploadCheckpoint.stage == "received",
        UploadCheckpoint.attempts == claim,
        UploadCheckpoint.source_native_md5.is_(None),
        UploadCheckpoint.source_streamed_md5.is_(None),
    )


async def record_digest(session_factory, adapter, token: str) -> int:
    """Claim, read and record the MD5 of exactly the received version. Returns 1 when recorded.

    Reads with no session held. Every outcome is written by one conditional statement."""
    from app.adapters.models import ObjectChanged, ObjectIdentity, StorageObjectNotFound

    claim = await claim_digest(session_factory, token)
    if claim is None:
        return 0
    async with session_factory() as session:
        checkpoint = await session.get(UploadCheckpoint, token)
        uri, version = checkpoint.source_uri, checkpoint.source_version
        size, expected = checkpoint.source_observed_size, checkpoint.expected_size
    owned = owned_by(token, claim)
    last_renewal = datetime.now(UTC)

    async def renew_lease(_bytes_done: int) -> None:
        nonlocal last_renewal
        now = datetime.now(UTC)
        if now - last_renewal < DIGEST_LEASE / 10:
            return
        last_renewal = now
        async with session_factory() as session:
            await session.execute(update(UploadCheckpoint).where(*owned).values(digest_due_at=now + DIGEST_LEASE))
            await session.commit()

    native = None
    try:
        if version is None or size is None:
            # Never observed (a server-side import): observe it now, then read that version.
            identity = await adapter.object_identity(uri)
            native = identity.native_md5
        else:
            identity = ObjectIdentity(uri=uri, size_bytes=size, version=version)
        if expected is not None and identity.size_bytes != expected:
            raise ObjectChanged(uri)
        md5_hex = native or (await adapter.stream_md5(identity, on_progress=renew_lease)).hex
    except (ObjectChanged, StorageObjectNotFound):
        logger.warning("Upload %s changed or vanished before it was read; not saved", token)
        await fail_checksum(session_factory, token, owned=owned)
        return 0
    except Exception as exc:
        logger.warning("Upload checksum read deferred (error_type=%s)", type(exc).__name__)
        await defer_digest(session_factory, token, claim)
        return 0
    values: dict = {
        "source_observed_size": identity.size_bytes,
        "source_version": identity.version,
        "digest_due_at": None,
    }
    values["source_native_md5" if native else "source_streamed_md5"] = md5_hex
    async with session_factory() as session:
        # Any reader of the pinned version computes the same MD5, so a success needs only that
        # none is recorded yet; failures, by contrast, need the current claim.
        result = await session.execute(
            update(UploadCheckpoint)
            .where(
                UploadCheckpoint.id == token,
                UploadCheckpoint.stage == "received",
                UploadCheckpoint.source_version.is_(None) | (UploadCheckpoint.source_version == identity.version),
                UploadCheckpoint.source_native_md5.is_(None),
                UploadCheckpoint.source_streamed_md5.is_(None),
            )
            .values(**values)
        )
        await session.commit()
    return result.rowcount or 0


async def defer_digest(session_factory, token: str, claim: int) -> None:
    """This reader's read failed for an operational reason: try again later, or end the upload
    unsaved once it has used every attempt. Nothing happens if the claim is stale."""
    if claim >= MAX_DIGEST_ATTEMPTS:
        await fail_checksum(session_factory, token, owned=owned_by(token, claim))
        return
    async with session_factory() as session:
        await session.execute(
            update(UploadCheckpoint)
            .where(*owned_by(token, claim))
            .values(digest_due_at=datetime.now(UTC) + digest_retry_delay(claim))
        )
        await session.commit()


async def fail_checksum(session_factory, token: str, *, owned=None) -> None:
    """End a received upload unsaved: its bytes cannot be confirmed. Settlement removes only what the
    upload owns.

    A reader passes ``owned`` (its claim, and no MD5 recorded), so a stale read never fails an
    upload another reader verified. A caller that found verified bytes changed passes nothing."""
    now = datetime.now(UTC)
    where = owned or (UploadCheckpoint.id == token, UploadCheckpoint.stage == "received")
    async with session_factory() as session:
        await session.execute(
            update(UploadCheckpoint)
            .where(*where)
            .values(
                stage="cancelling",
                cancel_from_stage="received",
                last_error_category="checksum_failed",
                cancel_requested_at=now,
                next_reconcile_at=now,
                digest_due_at=None,
            )
        )
        await session.commit()
