"""File Organization Service.

Handles experiment-based file organization within the raw store. An organized object's key carries
the File's permanent UUID (approved D1), so two files with one display name never share an object:
``experiments/{experiment_id}/files/{file_uuid}/{filename}`` or ``unlinked/files/{file_uuid}/{filename}``.
The display filename is kept as the last segment and never used as identity.
"""

from __future__ import annotations

import logging
import unicodedata
import uuid as uuid_pkg

from sqlalchemy.ext.asyncio import AsyncSession

from app.exceptions import NotFoundError, ValidationError
from app.platform.platform_config_service import PlatformConfigService
from app.services.audit_service import log_action

logger = logging.getLogger("bioaf.file_organization")

# One key segment on every backend: S3 and GCS allow 1024 bytes per key, a filesystem 255 per name.
_FILENAME_MAX_BYTES = 255


def validate_object_filename(filename: str) -> str:
    """Return ``filename`` unchanged if it is safe as the last segment of an object key.

    Refused (ValidationError) rather than rewritten: an empty name, ``.``/``..``, a path separator,
    a NUL or other control character, or more than 255 bytes of UTF-8. Anything else, including
    spaces and glob characters, is the scientist's name for the file and is kept exactly.
    """
    if not isinstance(filename, str) or filename in ("", ".", ".."):
        raise ValidationError("A file name is required and cannot be '.' or '..'.")
    if "/" in filename or "\\" in filename:
        raise ValidationError("A file name cannot contain '/' or '\\'.")
    if any(unicodedata.category(c) == "Cc" for c in filename):
        raise ValidationError("A file name cannot contain control characters.")
    if len(filename.encode("utf-8")) > _FILENAME_MAX_BYTES:
        raise ValidationError(f"A file name can be at most {_FILENAME_MAX_BYTES} bytes long.")
    return filename


def organized_key(file_uuid: uuid_pkg.UUID, experiment_id: int | None, filename: str) -> str:
    """The canonical raw-store key for a File: under its experiment, or unlinked, by its UUID."""
    if not isinstance(file_uuid, uuid_pkg.UUID):
        raise TypeError("An organized key needs the File's UUID")
    filename = validate_object_filename(filename)
    if experiment_id is None:
        return f"unlinked/files/{file_uuid}/{filename}"
    return f"experiments/{int(experiment_id)}/files/{file_uuid}/{filename}"


class FileOrganizationService:
    """Manage file-to-experiment assignments with GCS moves."""

    @staticmethod
    async def _get_raw_bucket(session: AsyncSession) -> str | None:
        """Read raw_bucket_name from platform_config."""
        val = await PlatformConfigService.get(session, "raw_bucket_name")
        if val and val != "null":
            return val
        return None

    @staticmethod
    async def planned_location(
        session: AsyncSession,
        source_uri: str,
        *,
        file_uuid: uuid_pkg.UUID,
        experiment_id: int | None,
        filename: str,
    ) -> str:
        """Where a File is organized: its UUID-keyed key (``organized_key``) in the raw bucket, or in
        the source's bucket when no raw bucket is configured. The same File, experiment and name
        always give the same location, so every retry reaches the destination it reserved."""
        from app.adapters.registry import get_storage_adapter

        adapter = get_storage_adapter()
        raw_bucket = await FileOrganizationService._get_raw_bucket(session)
        source_bucket, _ = adapter.parse_uri(source_uri)
        dest_bucket = raw_bucket or source_bucket
        return adapter.build_uri(dest_bucket, organized_key(file_uuid, experiment_id, filename))

    @staticmethod
    async def _compare_copy(adapter, source, copy) -> str:
        """Whether ``copy`` holds ``source``'s bytes: ``same`` (equal trusted native MD5s, otherwise
        equal version-bound streamed digests of both exact versions), ``different`` (proven: unequal
        sizes or digests of a source that is still there), or ``unknown`` (a missing source, or a
        comparison that could not finish). Only ``different`` lets a leftover be removed."""
        if source is None or copy is None:
            return "unknown"
        if source.size_bytes != copy.size_bytes:
            return "different"
        if source.native_md5 and copy.native_md5:
            return "same" if source.native_md5 == copy.native_md5 else "different"
        try:
            ours = await adapter.stream_md5(source)
            theirs = await adapter.stream_md5(copy)
        except Exception as exc:
            logger.warning("A leftover copy could not be compared (error_type=%s); kept", type(exc).__name__)
            return "unknown"
        return "same" if ours.hex == theirs.hex else "different"

    @staticmethod
    def _owner_metadata(file_uuid: uuid_pkg.UUID, org_id: int) -> dict[str, str]:
        return {"bioaf-file-uuid": str(file_uuid), "bioaf-organization-id": str(org_id)}

    @staticmethod
    async def publish_copy(session: AsyncSession, file, *, org_id: int, source_uri: str, destination_uri: str) -> tuple:
        """Publish ``file``'s bytes at ``destination_uri`` create-only, under write admission.

        Returns ``(previous, destination, proven_copy)``: the pinned source identity (None when the
        source is gone), the identity now at the destination, and whether its bytes are proven to be
        the source's. An object already at the destination is adopted only when it is provably this
        File's own earlier copy; anything else raises (ConflictError or StateError) and changes nothing.
        ``file`` must be locked (``storage_cleanup.lock_file_for_storage_change``); the caller records
        the relocation (``storage_cleanup.record_relocation``), and the source is removed only after it
        commits. Shared by organizing Files and by moving session outputs to the results store.
        """
        from app.adapters.models import DestinationExists, ObjectChanged, StorageObjectNotFound
        from app.adapters.registry import get_storage_adapter
        from app.exceptions import ConflictError, StateError
        from app.services.file_verification_service import recorded_bytes_evidence
        from app.services.storage_write_admission import STORAGE_PAUSED, StorageWritesPaused, admitted

        previous = destination = None
        proven_copy = False
        adapter = get_storage_adapter()
        owner = FileOrganizationService._owner_metadata(file.uuid, org_id)
        async with admitted(session, error=StorageWritesPaused, message=STORAGE_PAUSED):
            try:
                previous = await adapter.object_identity(source_uri)
            except StorageObjectNotFound:
                previous = None
            if previous is not None and await recorded_bytes_evidence(session, file, previous) is False:
                # The object at the File's name is provably not the bytes it was registered with: it is
                # never published as the File's (the conflict stays for the caller to settle).
                raise ConflictError("This file's stored copy changed since it was registered, so it was not moved.")
            for _attempt in range(2):
                try:
                    observed = await adapter.inspect_object(destination_uri)
                except StorageObjectNotFound:
                    observed = None
                if observed is None:
                    if previous is None:
                        raise StateError("This file's stored copy could not be found, so it was not moved.")
                    try:
                        destination = await adapter.copy_create_only(
                            source_uri, destination_uri, source_identity=previous, metadata=owner
                        )
                    except DestinationExists:
                        continue
                    except ObjectChanged:
                        raise ConflictError("This file's stored copy changed while it was being moved. Try again.")
                    # Published from exactly the pinned source version.
                    proven_copy = True
                    break
                tags = observed.metadata or {}
                same_size = previous is None or observed.identity.size_bytes == previous.size_bytes
                if all(tags.get(k) == v for k, v in owner.items()) and same_size:
                    # This File's own tagged copy from an earlier, interrupted move. One rule
                    # (ninth review): the last recoverable copy is never deleted.
                    if previous is None:
                        # The source is gone, so this copy is the only one left: keep it and
                        # point the File at it, as before. Its bytes are not proven, so
                        # readiness never accepts them on the copy's say-so.
                        destination = observed.identity
                        break
                    verdict = await FileOrganizationService._compare_copy(adapter, previous, observed.identity)
                    if verdict == "same":
                        # The digests describe the versions compared; the name must still hold
                        # that version, as a fresh copy is checked (tenth review, finding 3).
                        try:
                            live = await adapter.object_identity(destination_uri)
                        except StorageObjectNotFound:
                            live = None
                        except Exception as exc:
                            # A read that cannot finish is inconclusive, as a failed digest is.
                            logger.warning(
                                "A leftover copy could not be read again (error_type=%s); kept",
                                type(exc).__name__,
                            )
                            raise ConflictError(
                                "This file's earlier copy could not be checked, so it was not moved. Try again."
                            ) from exc
                        if live is None or live.version != observed.identity.version:
                            raise ConflictError("This file's earlier copy changed while it was being moved. Try again.")
                        destination = observed.identity
                        proven_copy = True
                        break
                    # A difference alone does not say which side is right (tenth review,
                    # finding 1): the copy is removed only when the source is proven to be the
                    # File's recorded bytes. Otherwise keep both and change nothing.
                    if verdict == "unknown" or await recorded_bytes_evidence(session, file, previous) is not True:
                        raise ConflictError(
                            "This file's earlier copy could not be checked, so it was not moved. Try again."
                        )
                    # Proven wrong against a source proven right: remove exactly that leftover
                    # and copy again from the pinned source on the next attempt.
                    try:
                        await adapter.delete_if_unchanged(observed.identity)
                    except ObjectChanged:
                        raise ConflictError("This file's earlier copy changed while it was being moved. Try again.")
                    continue
                raise ConflictError("Something else is already stored where this file would go. Nothing was moved.")
            if destination is None:
                raise ConflictError("Something else is already stored where this file would go. Nothing was moved.")
        return previous, destination, proven_copy

    @staticmethod
    async def _relocate(
        session: AsyncSession,
        *,
        org_id: int,
        file_id: int,
        experiment_id: int | None,
        user_id: int,
        commit: bool,
    ) -> None:
        """Move one of the organization's live Files to its organized place for ``experiment_id``
        (None: unlinked), and record the association, in the caller's transaction.

        The File and the target are checked against the trusted ``org_id`` before any storage call;
        a foreign or missing one is "not found" and changes nothing. The bytes are copied create-only
        to the File's UUID-keyed destination with its server-owned tags; the old object is recorded
        for removal after the commit (``storage_cleanup``), never deleted here. An object already at
        the destination is reused only if it is provably this File's copy (an interrupted earlier move
        to the same target). An object other live records also name is refused: moving it would break
        them, and copying its current bytes would not recover theirs.
        """
        from app.exceptions import ConflictError
        from app.models.experiment import Experiment
        from app.models.file import File
        from app.services import storage_cleanup
        from app.services.entity_references import verify_association_targets
        from sqlalchemy import func, or_, select

        file = await storage_cleanup.lock_file_for_storage_change(session, file_id, org_id)
        if file is None:
            raise NotFoundError("File not found")
        if experiment_id is not None:
            await verify_association_targets(session, org_id, experiment_id=experiment_id)
        old_uri = file.storage_uri or file.gcs_uri
        old_experiment_id = file.experiment_id
        destination_uri = await FileOrganizationService.planned_location(
            session, old_uri, file_uuid=file.uuid, experiment_id=experiment_id, filename=file.filename
        )
        previous = destination = None
        proven_copy = False
        if destination_uri != old_uri:
            shared = await session.scalar(
                select(func.count(File.id)).where(
                    File.id != file.id,
                    or_(File.storage_uri == old_uri, File.gcs_uri == old_uri),
                    File.deleted_at.is_(None),
                    File.storage_deleted.is_(False),
                )
            )
            if shared:
                logger.warning("File %s shares its stored object with other records; not moved", file.id)
                raise ConflictError(
                    "This file's stored copy is shared with other files, so it cannot be moved. "
                    "An administrator needs to check it."
                )
            previous, destination, proven_copy = await FileOrganizationService.publish_copy(
                session, file, org_id=org_id, source_uri=old_uri, destination_uri=destination_uri
            )
            await storage_cleanup.record_relocation(
                session, file, destination=destination, previous=previous, proven_copy=proven_copy
            )

        exp_project_id = None
        if experiment_id is not None:
            exp_project_id = await session.scalar(
                select(Experiment.project_id).where(
                    Experiment.id == experiment_id, Experiment.organization_id == org_id
                )
            )
        file.experiment_id = experiment_id
        if exp_project_id is not None:
            file.project_id = exp_project_id
        await session.flush()

        new_uri = file.storage_uri
        if experiment_id is None:
            action, details = "unlinked_from_experiment", {"old_experiment_id": old_experiment_id}
        elif old_experiment_id is not None and old_experiment_id != experiment_id:
            action = "reassigned_to_experiment"
            details = {"old_experiment_id": old_experiment_id, "new_experiment_id": experiment_id}
        else:
            action, details = "assigned_to_experiment", {"experiment_id": experiment_id}
        await log_action(
            session,
            user_id=user_id,
            entity_type="file",
            entity_id=file.id,
            action=action,
            details={**details, "old_uri": old_uri, "new_uri": new_uri},
        )
        if commit:
            await session.commit()
            if previous is not None:
                await storage_cleanup.cleanup_after_commit(file.id, org_id)

    @staticmethod
    async def assign_file_to_experiment(
        session: AsyncSession,
        file_id: int,
        experiment_id: int,
        user_id: int,
        *,
        org_id: int,
        commit: bool = True,
    ) -> None:
        """Assign (or reassign) one of ``org_id``'s files to an experiment, moving its bytes to the
        experiment's UUID-keyed place. ``commit=False`` leaves the transaction to the caller; the old
        object is then removed by the cleanup pass after the caller commits."""
        await FileOrganizationService._relocate(
            session, org_id=org_id, file_id=file_id, experiment_id=experiment_id, user_id=user_id, commit=commit
        )

    @staticmethod
    async def reassign_file_to_experiment(
        session: AsyncSession,
        file_id: int,
        new_experiment_id: int,
        user_id: int,
        *,
        org_id: int,
        commit: bool = True,
    ) -> None:
        """Move one of ``org_id``'s files from one experiment to another."""
        await FileOrganizationService._relocate(
            session, org_id=org_id, file_id=file_id, experiment_id=new_experiment_id, user_id=user_id, commit=commit
        )

    @staticmethod
    async def unlink_file_from_experiment(
        session: AsyncSession,
        file_id: int,
        user_id: int,
        *,
        org_id: int,
        commit: bool = True,
    ) -> None:
        """Unlink one of ``org_id``'s files from its experiment, moving it to ``unlinked/files/{uuid}/``."""
        await FileOrganizationService._relocate(
            session, org_id=org_id, file_id=file_id, experiment_id=None, user_id=user_id, commit=commit
        )
