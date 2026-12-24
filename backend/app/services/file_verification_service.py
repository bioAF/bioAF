"""Checksum verification of stored files: expectations, persisted state, and the status vocabulary.

An **expectation** is a checksum a caller or source asserted (an upload's MD5, a fetchngs CSV value).
An **observation** is a digest bioAF obtained independently from the final stored object, either
from a trustworthy provider digest of that exact object version (``provider``) or by reading the
bytes (``streamed``). A file is ``verified`` only when an observation of its current object matches
its current expectation. Provider metadata alone is never an expectation, so a file without one is
not compared with itself.

Statuses (one current record per file, ``app/models/file_verification.py``):

- ``waiting_expectation``: a source that may carry a checksum (a fetchngs CSV) is not resolved yet.
- ``not_required``: the source was resolved and has no checksum; existence and size may authorize
  readiness.
- ``queued`` / ``verifying``: required work is waiting, or obtaining and comparing a digest.
  (``preparing`` is no longer entered; a record left in it is reclaimed like ``verifying``.)
- ``verified``: the observation matches the expectation for the current object.
- ``checksum_mismatch``: they differ; both are kept and the file stays unready.
- ``failed``: an operational error prevented verification; ``error_code`` and ``retryable`` say why.
- ``unverified_legacy``: (derived, never stored) a historical checksum with no evidence behind it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.storage.digest import normalize_md5  # noqa: F401 - re-exported
from app.exceptions import ValidationError
from app.models.file import File
from app.models.file_verification import FileVerification

if TYPE_CHECKING:
    from app.adapters.models import ObjectIdentity

WAITING_EXPECTATION = "waiting_expectation"
NOT_REQUIRED = "not_required"
QUEUED = "queued"
PREPARING = "preparing"
VERIFYING = "verifying"
VERIFIED = "verified"
CHECKSUM_MISMATCH = "checksum_mismatch"
FAILED = "failed"
UNVERIFIED_LEGACY = "unverified_legacy"

REQUIRED_STATES = frozenset({QUEUED, PREPARING, VERIFYING, VERIFIED, CHECKSUM_MISMATCH})


def agreed_upload_md5(expected: str | None, actual: str | None) -> str | None:
    """The MD5 an upload asserts: initiation's expectation and/or completion's value, normalized.

    Both are client assertions, not observations. When both are given they must agree (the existing
    upload rule); an empty completion value asserts nothing.
    """
    agreed = normalize_md5(expected) if expected else None
    claimed = normalize_md5(actual) if actual and actual.strip() else None
    if agreed and claimed and agreed != claimed:
        raise ValidationError(f"MD5 mismatch: expected {agreed}, got {claimed}")
    return agreed or claimed


@dataclass(frozen=True)
class Expectation:
    """What a registration path knows about a file's checksum when it registers it."""

    kind: str  # "none" | "md5" | "pending"
    source: str
    value: str | None = None
    context: dict = field(default_factory=dict)

    @classmethod
    def none(cls, source: str) -> "Expectation":
        """The source was resolved and carries no checksum."""
        return cls("none", source)

    @classmethod
    def md5(cls, source: str, value: str) -> "Expectation":
        return cls("md5", source, value=value)

    @classmethod
    def pending(cls, source: str, context: dict) -> "Expectation":
        """The source may carry a checksum but is not resolved yet."""
        return cls("pending", source, context=dict(context))


async def current_record(session: AsyncSession, file_id: int, *, lock: bool = False) -> FileVerification | None:
    query = select(FileVerification).where(FileVerification.file_id == file_id)
    if lock:
        query = query.with_for_update()
    return (await session.execute(query)).scalar_one_or_none()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _reset_work(record: FileVerification) -> None:
    record.observed_checksum = None
    record.observed_method = None
    record.observed_bytes = None
    record.observed_uri = None
    record.observed_object_version = None
    record.verified_at = None
    record.stage = None
    record.bytes_processed = None
    record.total_bytes = None
    record.attempt_count = 0
    record.lease_token = None
    record.lease_expires_at = None
    record.error_code = None
    record.retryable = None


async def records_for(session: AsyncSession, file_ids: list[int]) -> dict[int, FileVerification]:
    if not file_ids:
        return {}
    rows = (await session.execute(select(FileVerification).where(FileVerification.file_id.in_(file_ids)))).scalars()
    return {r.file_id: r for r in rows}


# The object a registering caller resolved, kept in ``discovery_context`` until first readiness.
_RESOLVED_IDENTITY = "resolved_identity"
# A version no object has: a File whose bytes are not a proven copy of the resolved object.
_UNPROVEN = "unproven-copy"


def _is_md5(value) -> bool:
    import re

    return isinstance(value, str) and bool(re.fullmatch(r"[0-9a-fA-F]{32}", value))


def _carry_resolved_identity(record, destination, *, source, proven_copy: bool) -> None:
    """Follow a File move with its resolved identity, only for a proven copy of the resolved object.

    The copy is proven when it was published from exactly the resolved source version (a pinned
    create-only copy, or a reused copy whose native MD5 equals the source's); the destination's own
    identity is then what a retry rechecks. Anything else is marked unproven and stays unready.
    """
    context = record.discovery_context or {}
    resolved = context.get(_RESOLVED_IDENTITY)
    if not resolved:
        return
    proven = (
        proven_copy
        and source is not None
        and source.uri == resolved.get("uri")
        and source.version == resolved.get("version")
    )
    digest = {"md5": resolved["md5"]} if _is_md5(resolved.get("md5")) else {}
    carried = (
        {"uri": destination.uri, "version": destination.version, "size_bytes": destination.size_bytes, **digest}
        if proven
        else {"uri": destination.uri, "version": _UNPROVEN, "size_bytes": resolved.get("size_bytes"), **digest}
    )
    record.discovery_context = {**context, _RESOLVED_IDENTITY: carried}


@dataclass(frozen=True)
class RecordedVersion:
    """What a File's verification record says about its bytes, the one decision every reader uses.

    ``identity``: the exact object version it was registered with, still its stored object. ``invalidated``:
    the record named a version that no longer stands (a move published unproven bytes, or the record names
    another object than the File's): its bytes must never be served or moved as the File's. Neither: a
    legacy File with no recorded version (nothing to pin; ordinary access)."""

    identity: object | None = None
    invalidated: bool = False


class NotServable(Exception):
    """The File's recorded evidence no longer proves its stored bytes: they are never served as the File's."""


async def serving_evidence(session: AsyncSession, file: File) -> dict:
    """Everything recorded that ``servable_version`` decides on, from the database alone: the File's place and
    deletion state and its verification evidence. Two equal snapshots mean the decision still stands."""
    record = await current_record(session, file.id)
    context = (record.discovery_context or {}) if record is not None else {}
    return {
        "uri": file.storage_uri or file.gcs_uri,
        "storage_deleted": bool(file.storage_deleted),
        "deleted": file.deleted_at is not None,
        "resolved": context.get(_RESOLVED_IDENTITY),
        "status": record.status if record is not None else None,
        "observed": [record.observed_uri, record.observed_object_version, record.observed_checksum]
        if record is not None
        else None,
        "expected": record.expected_checksum if record is not None else None,
    }


async def servable_version(session: AsyncSession, file: File, adapter):
    """The one decision of which stored version may be served as ``file``, made once per read for content,
    download and Work Node staging alike: its recorded version, pinned (``pinned_identity``: the immutable
    version every caller reads, signs or copies, never re-pinned); for evidence a move invalidated, the live
    object only when it is positively proven to be the File's recorded bytes (``recorded_bytes_evidence``
    True), pinned the same way; None for a legacy File with no recorded version. Every answer is only for
    storage that keeps versions, the documented support decision, which the storage BAL enforces in exactly
    those two calls (``pinned_identity``, and ``require_kept_versions`` for a legacy File): ``UnpinnableVersion``
    otherwise. Raises ``NotServable`` otherwise."""
    if file.storage_deleted or file.deleted_at is not None:
        raise NotServable()  # its bytes are gone, or the File is: nothing is served as it
    recorded = await recorded_version(session, file)
    if recorded.identity is not None:
        return await adapter.pinned_identity(recorded.identity)
    if not recorded.invalidated:
        await adapter.require_kept_versions(file.storage_uri or file.gcs_uri)
        return None
    live = await adapter.current_identity(file.storage_uri or file.gcs_uri)
    if await recorded_bytes_evidence(session, file, live) is True:
        return await adapter.pinned_identity(live)
    raise NotServable()


async def recorded_version(session: AsyncSession, file: File) -> RecordedVersion:
    from app.adapters.models import ObjectIdentity

    record = await current_record(session, file.id)
    resolved = ((record.discovery_context or {}).get(_RESOLVED_IDENTITY) or {}) if record else {}
    if not resolved:
        return RecordedVersion()
    version, uri = resolved.get("version"), resolved.get("uri")
    if not uri or not version or version == _UNPROVEN:
        return RecordedVersion(invalidated=True)
    current = file.storage_uri or file.gcs_uri
    if current and uri != current:
        return RecordedVersion(invalidated=True)
    return RecordedVersion(
        identity=ObjectIdentity(
            uri=uri, size_bytes=int(resolved.get("size_bytes") or file.size_bytes or 0), version=version
        )
    )


async def recorded_bytes_evidence(session: AsyncSession, file: File, identity: "ObjectIdentity") -> bool | None:
    """Whether ``identity`` is provably the File's recorded bytes: True or False on positive
    evidence (the resolved identity, a verified observation of that object, or a trustworthy native
    MD5 against the expected checksum), None when nothing on record says either way. A destructive
    decision may rely only on True."""
    record = await current_record(session, file.id)
    if record is None:
        return None
    resolved = (record.discovery_context or {}).get(_RESOLVED_IDENTITY) or {}
    # A resolved identity a move left unproven names no version: it is no evidence either way, and the
    # observation or checksum below can still prove (or disprove) the bytes.
    if resolved.get("uri") == identity.uri and resolved.get("version") and resolved["version"] != _UNPROVEN:
        return resolved["version"] == identity.version
    # The provider's own digest recorded at registration, against the provider's digest of this object.
    if resolved.get("uri") == identity.uri and _is_md5(resolved.get("md5")) and identity.native_md5:
        return resolved["md5"].lower() == identity.native_md5.lower()
    if record.status == VERIFIED and record.observed_uri == identity.uri and record.observed_object_version:
        return record.observed_object_version == identity.version
    if record.expected_checksum and identity.native_md5:
        return record.expected_checksum == identity.native_md5
    return None


class FileVerificationService:
    @staticmethod
    async def record_expectation(
        session: AsyncSession,
        file: File,
        *,
        source: str,
        md5: str,
        context: dict | None = None,
    ) -> FileVerification:
        """Require ``md5`` to be verified against the file's final stored bytes.

        Runs in the caller's transaction. The same expectation again keeps the existing record and its
        evidence; a different one starts a new revision, discarding evidence for the old one (an
        in-flight result for the old revision can no longer be applied).
        """
        expected = normalize_md5(md5)
        record = await current_record(session, file.id, lock=True)
        if record is None:
            record = FileVerification(organization_id=file.organization_id, file_id=file.id, status=QUEUED)
            session.add(record)
        elif record.expected_checksum == expected and record.status in REQUIRED_STATES | {FAILED}:
            return record
        elif record.expected_checksum is not None:
            record.expectation_revision = (record.expectation_revision or 1) + 1
        _reset_work(record)
        record.status = QUEUED
        record.expectation_source = source
        record.expected_algorithm = "md5"
        record.expected_checksum = expected
        record.expectation_resolved = True
        if context is not None:
            record.discovery_context = context
        record.next_attempt_at = _now()
        await session.flush()
        return record

    @staticmethod
    async def record_not_required(session: AsyncSession, file: File, *, source: str) -> FileVerification:
        """The file's source is resolved and carries no checksum. Never waives an existing expectation."""
        record = await current_record(session, file.id, lock=True)
        if record is not None and record.expected_checksum is not None:
            return record
        if record is None:
            record = FileVerification(organization_id=file.organization_id, file_id=file.id, status=NOT_REQUIRED)
            session.add(record)
        _reset_work(record)
        record.status = NOT_REQUIRED
        record.expectation_source = source
        record.expectation_resolved = True
        record.next_attempt_at = None
        await session.flush()
        return record

    @staticmethod
    async def await_expectation(session: AsyncSession, file: File, *, source: str, context: dict) -> FileVerification:
        """A source that may carry a checksum is not resolved yet; keep the file from optional readiness.

        Only a file with no verification record starts discovery. Saying the same thing again (a
        repeated attach) never changes an existing record: discovery already waiting keeps its
        scheduled backoff and attempt budget, and a terminal outcome (a failed discovery, a
        mismatch, a proof) stays until an authorized retry or a resolved source replaces it.
        """
        record = await current_record(session, file.id, lock=True)
        if record is not None:
            return record
        record = FileVerification(
            organization_id=file.organization_id,
            file_id=file.id,
            status=WAITING_EXPECTATION,
            expectation_resolved=False,
        )
        session.add(record)
        record.expectation_source = source
        record.discovery_context = context
        record.next_attempt_at = _now()
        await session.flush()
        return record

    @staticmethod
    async def begin(
        session: AsyncSession,
        file: File,
        expectation: Expectation,
        *,
        expected_size: int | None = None,
        expected_version: str | None = None,
        expected_md5: str | None = None,
    ) -> str:
        """Start a registered file on its way to readiness, in the registering transaction.

        ``expected_md5``: the provider's own digest of the resolved version, when the caller read one. It is
        kept with the resolved identity as independent evidence: a later copy whose own provider digest
        equals it is proven to be the File's bytes even after a move left the version unproven.

        Returns ``ready``, ``already_ready``, ``pending`` (the worker or discovery continues),
        ``checksum_mismatch``, or ``failed``. Only a metadata read happens here: an explicit MD5 is
        compared at once only against a trustworthy native digest of the final object; anything
        else (no native digest) is left queued for the worker.
        """
        from app.adapters.registry import get_storage_adapter
        from app.services.file_service import FileService

        if expectation.kind == "pending":
            await FileVerificationService.await_expectation(
                session, file, source=expectation.source, context=expectation.context
            )
            return "pending"
        if expectation.kind == "none":
            record = await FileVerificationService.record_not_required(session, file, source=expectation.source)
            if record.status != NOT_REQUIRED:
                return "pending"  # an earlier expectation still applies
            if expected_version is not None:
                # The object the registering caller resolved, kept with the record so a later retry
                # of first readiness rechecks the same object (sixth review, finding 1).
                record.discovery_context = {
                    **(record.discovery_context or {}),
                    _RESOLVED_IDENTITY: {
                        "uri": file.storage_uri or file.gcs_uri,
                        "version": expected_version,
                        "size_bytes": expected_size,
                        **({"md5": expected_md5.lower()} if _is_md5(expected_md5) else {}),
                    },
                }
                await session.flush()
            return await FileService.mark_ready(
                session, file.id, file.organization_id, expected_size=expected_size, expected_version=expected_version
            )

        record = await FileVerificationService.record_expectation(
            session, file, source=expectation.source, md5=expectation.value or ""
        )
        if record.status == VERIFIED:
            return await FileService.mark_ready(session, file.id, file.organization_id)
        if record.status != QUEUED:
            return record.status
        adapter = get_storage_adapter()
        uri = file.storage_uri or file.gcs_uri
        try:
            identity = await adapter.object_identity(uri)
        except Exception:
            return "pending"  # the worker retries the read with its own schedule
        if not identity.native_md5:
            return "pending"
        record.observed_checksum = identity.native_md5
        record.observed_method = "provider"
        record.observed_bytes = identity.size_bytes
        record.observed_uri = uri
        record.observed_object_version = identity.version
        record.next_attempt_at = None
        if identity.native_md5 != record.expected_checksum:
            record.status = CHECKSUM_MISMATCH
            record.error_code = "checksum_mismatch"
            record.retryable = False
            await session.flush()
            await notify_failure(session, file, "checksum_mismatch")
            return CHECKSUM_MISMATCH
        record.status = VERIFIED
        record.verified_at = _now()
        await session.flush()
        return await FileService.mark_ready(session, file.id, file.organization_id, expected_size=expected_size)

    @staticmethod
    async def relocate(
        session: AsyncSession,
        file: File,
        destination: "ObjectIdentity",
        *,
        source: "ObjectIdentity | None" = None,
        proven_copy: bool = False,
    ) -> FileVerification | None:
        """The file's bytes now live at ``destination`` (a copy); make the record describe that object.

        Runs in the relocating transaction, which must already hold the record's lock (the verifier's
        order: verification, then File). Evidence for the old object never carries over: a new
        expectation revision invalidates any in-flight claim, and observations are cleared. A
        required expectation is re-established at the destination: compared at once against a
        trustworthy native digest when the provider has one, otherwise queued for the worker. A
        mismatch or failure stays as it is (a copy proves nothing about it); the File's historical
        ``ready_at`` and registration events are untouched.
        """
        record = await current_record(session, file.id, lock=True)
        if record is not None:
            _carry_resolved_identity(record, destination, source=source, proven_copy=proven_copy)
        if record is None or record.status in (CHECKSUM_MISMATCH, FAILED, NOT_REQUIRED, WAITING_EXPECTATION):
            if record is not None and record.status in (NOT_REQUIRED, WAITING_EXPECTATION):
                record.lease_token = None
                record.lease_expires_at = None
            return record
        expected = record.expected_checksum
        record.expectation_revision = (record.expectation_revision or 1) + 1
        _reset_work(record)
        if expected is not None and destination.native_md5:
            record.observed_checksum = destination.native_md5
            record.observed_method = "provider"
            record.observed_bytes = destination.size_bytes
            record.observed_uri = destination.uri
            record.observed_object_version = destination.version
            record.next_attempt_at = None
            if destination.native_md5 == expected:
                record.status = VERIFIED
                record.verified_at = _now()
            else:
                record.status = CHECKSUM_MISMATCH
                record.error_code = "checksum_mismatch"
                record.retryable = False
                await session.flush()
                await notify_failure(session, file, "checksum_mismatch")
                return record
        else:
            record.status = QUEUED
            record.next_attempt_at = _now()
        await session.flush()
        return record

    @staticmethod
    async def retry(session: AsyncSession, file_id: int, org_id: int) -> FileVerification | None:
        """Requeue a failed or mismatched verification after correction (an authorized retry).

        None when the organization has no such record. Work already pending or verified is refused
        (StateError): a retry never resets a running attempt or redoes a proof. The attempt budget
        restarts; no registration event is produced.
        """
        from app.exceptions import StateError

        record = (
            await session.execute(
                select(FileVerification)
                .where(FileVerification.file_id == file_id, FileVerification.organization_id == org_id)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if record is None:
            return None
        if record.status not in (FAILED, CHECKSUM_MISMATCH):
            raise StateError("Only a failed or mismatched verification can be retried")
        if record.expectation_resolved and record.expected_checksum is None:
            # The checksum requirement was resolved as "none"; only the readiness read failed.
            # Repeat that read (never checksum discovery, which this source may not have).
            return await FileVerificationService._retry_readiness(session, record)
        _reset_work(record)
        record.status = QUEUED if record.expected_checksum is not None else WAITING_EXPECTATION
        record.next_attempt_at = _now()
        await session.flush()
        return record

    @staticmethod
    async def _retry_readiness(session: AsyncSession, record: FileVerification) -> FileVerification:
        from app.exceptions import StateError
        from app.services.file_service import FileService, ReadinessRefused

        _reset_work(record)
        record.status = NOT_REQUIRED
        record.next_attempt_at = None
        await session.flush()
        # A file registered against a resolved object is made ready only as that object: same
        # location, version and size, however the first attempt failed (a refused replacement or a
        # storage timeout followed by a change).
        resolved = (record.discovery_context or {}).get(_RESOLVED_IDENTITY) or {}
        constraint: dict = {}
        if resolved:
            file = await session.get(File, record.file_id)
            here = (file.storage_uri or file.gcs_uri) if file is not None else None
            if here == resolved.get("uri"):
                constraint = {"expected_size": resolved.get("size_bytes"), "expected_version": resolved.get("version")}
            else:
                # The File is somewhere its resolved identity was not carried to: nothing proves the
                # object there is the resolved one, so it is never made ready (seventh review).
                constraint = {"expected_version": _UNPROVEN}
        try:
            await FileService.mark_ready(session, record.file_id, record.organization_id, **constraint)
        except ReadinessRefused as exc:
            raise StateError(f"This file cannot be made ready ({exc})") from exc
        await session.refresh(record)
        return record

    @staticmethod
    def view(file: File, record: FileVerification | None) -> dict[str, Any] | None:
        """The ``verification`` object of file responses. Never starts any work."""
        if record is None:
            if file.md5_checksum:
                return {
                    "status": UNVERIFIED_LEGACY,
                    "algorithm": "md5",
                    "expected_checksum": None,
                    "observed_checksum": file.md5_checksum,
                    "method": None,
                    "verified_at": None,
                    "bytes_processed": None,
                    "total_bytes": None,
                    "error_code": None,
                    "retryable": None,
                }
            return None
        return {
            "status": record.status,
            "algorithm": record.expected_algorithm,
            "expected_checksum": record.expected_checksum,
            "observed_checksum": record.observed_checksum,
            "method": record.observed_method,
            "verified_at": record.verified_at,
            "bytes_processed": record.bytes_processed,
            "total_bytes": record.total_bytes,
            "error_code": record.error_code,
            "retryable": record.retryable,
        }


FAILURE_MESSAGES = {
    # The same words the File details panel shows (frontend: FileVerificationDetails.tsx REASONS).
    "checksum_mismatch": "The stored file’s checksum does not match the supplied checksum.",
    "storage_unavailable": "Storage could not be read to check the file.",
    "object_missing": "The stored file could not be found.",
    "object_changed": "The stored file changed while it was being checked.",
    "storage_permission_denied": "bioAF is not allowed to read the stored file.",
    "verification_timeout": "Checking the file took too long.",
    "expectation_discovery_failed": "The supplied checksum could not be read.",
    "file_deleted": "The file was deleted before the check finished.",
}


async def notify_failure(session: AsyncSession, file: File, code: str) -> None:
    """Tell the file's responsible user (uploader, else the producing run's submitter) after commit.

    The message is plain and safe: a file name and a reason, never a URI, checksum, or raw error."""
    from app.services.event_types import FILE_VERIFICATION_FAILED
    from app.services.post_commit_events import defer_event

    user_id = file.uploader_user_id
    if user_id is None and file.source_pipeline_run_id is not None:
        from app.models.pipeline_run import PipelineRun

        run = await session.get(PipelineRun, file.source_pipeline_run_id)
        user_id = run.submitted_by_user_id if run is not None else None
    defer_event(
        session,
        FILE_VERIFICATION_FAILED,
        {
            "event_type": FILE_VERIFICATION_FAILED,
            "org_id": file.organization_id,
            "user_id": user_id,
            # The router delivers to this user in addition to its rule-selected roles.
            "target_user_id": user_id,
            "title": "File verification failed",
            "message": f"{file.filename}: {FAILURE_MESSAGES.get(code, 'The file could not be checked.')}",
            "summary": f"File verification failed: {file.filename}",
            "entity_type": "file",
            "entity_id": file.id,
            "metadata": {"error_code": code},
        },
    )
