"""Session output registration service (ADR-040).

Registers files discovered in GCS after a notebook/SSH session shuts down.
Creates File records with source_type=notebook_output and links them to the
session via NotebookSessionFile with access_type=output.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger("bioaf.session_outputs")

# The manual registration route's own exclusion: a session's inputs, staged under data/.
MANUAL_ROUTE_EXCLUDED_PREFIXES = ("data/",)


def output_eligible(filename: str, *, extra_prefixes: tuple[str, ...] = ()) -> bool:
    """The one rule for which saved files are a session's outputs (Stop, recovery and the manual route).

    System files and directories (the backend listing's own filter) and hidden files without an extension are
    never outputs; ``extra_prefixes`` adds a caller's own exclusions (the manual route's inputs)."""
    from app.adapters.session_files import listing_skips

    if listing_skips(filename):
        return False
    if filename.startswith("."):
        base = filename.lstrip(".")
        if not base or "." not in base:
            return False
    return not any(filename.startswith(prefix) for prefix in extra_prefixes)


# Below ``sessions/{id}/``: the saved copy of a home whose restore was never confirmed. It is kept for
# reconciliation (docs/operations/notebook-sessions.md), never registered as a session output.
_UNREGISTERED_SESSION_PATHS = ("home-unverified/",)


def session_relative_path(uri: str, session_id: int) -> str | None:
    """The object's path below ``sessions/{session_id}/`` in whichever store holds it, or None."""
    marker = f"/sessions/{int(session_id)}/"
    rest = uri.split("://", 1)[-1]
    _bucket, _, key = rest.partition("/")
    key = "/" + key
    if not key.startswith(marker):
        return None
    relative = key[len(marker) :]
    if not relative or relative.startswith("/") or "/../" in f"/{relative}" or relative.endswith("/.."):
        return None
    return relative


def _file_type_from_extension(filename: str) -> str:
    """Derive file_type from filename extension."""
    if filename.lower().endswith(".fastq.gz"):
        return "fastq"
    parts = filename.rsplit(".", 1)
    if len(parts) < 2:
        return "unknown"
    return parts[1].lower()


class SessionOutputService:
    @staticmethod
    def recovered_owner(session_id: int, organization_id: int, path: str) -> dict[str, str]:
        """The ownership a recovered output's publication carries: this session's save of this path."""
        return {
            "bioaf-session-id": str(int(session_id)),
            "bioaf-organization-id": str(int(organization_id)),
            "bioaf-output-path": path,
        }

    @staticmethod
    def capture_tags(session_id: int) -> dict[str, str]:
        """The metadata a node's own shutdown capture writes with each object (its startup script)."""
        from app.adapters.models import shutdown_capture_metadata

        return shutdown_capture_metadata(session_id)

    @staticmethod
    async def late_captures(
        adapter, listed: list, *, session_id: int, excluded: set[str], untagged_allowed: bool = False
    ) -> list[dict]:
        """The objects a fresh listing may register as late writes: only the node's own shutdown capture.

        A late object is registered only when it carries this session's capture tags (written by the node's
        shutdown capture). Anything else under the session prefix (a retired transfer's leftovers, a copy an
        earlier attempt could no longer vouch for) is left where it is, never registered; ``untagged_allowed``
        (a node launched before captures were tagged, with no interrupted copy at its usual prefix) keeps the
        earlier rule for that node. ``excluded`` holds
        session-relative paths (the saved inventory) a late object never stands in for."""
        from app.adapters.models import StorageObjectNotFound

        tags = SessionOutputService.capture_tags(session_id)
        entries: list[dict] = []
        for obj in listed:
            relative = session_relative_path(obj.storage_uri, session_id)
            if relative is None or relative in excluded:
                continue
            try:
                observed = await adapter.inspect_object(obj.storage_uri)
            except StorageObjectNotFound:
                continue
            metadata = observed.metadata or {}
            if not untagged_allowed and any(metadata.get(k) != v for k, v in tags.items()):
                logger.info("Session %d: a late object is not the node's shutdown capture; not registered", session_id)
                continue
            entries.append(
                {
                    "filename": obj.filename,
                    "gcs_uri": obj.storage_uri,
                    "size_bytes": observed.identity.size_bytes,
                    # The capture version whose tags were checked: registration and moves hold to it.
                    "version": observed.identity.version,
                }
            )
        return entries

    @staticmethod
    async def saved_entries(
        adapter, files: list[dict], published: dict[str, dict], *, recovered
    ) -> tuple[list[dict], list[str]]:
        """Which saved files register, and where: the one registration decision for a proven save.

        A recovery copy (``recovered(file)``) registers only at its verified publication (``published``),
        never where it was staged. A copy saved at its own path registers only while that path still holds
        the exact version the save verified: a later object never stands in for saved bytes. Returns
        (registration entries, [paths with no safe registration yet])."""
        from app.adapters.models import StorageObjectNotFound

        entries: list[dict] = []
        unsafe: list[str] = []
        for f in files:
            version = f["version"]
            if recovered(f):
                record = published.get(f["path"])
                if record is None:
                    unsafe.append(f["path"])
                    continue
                uri, version = record["uri"], record["version"]
            else:
                try:
                    current = await adapter.object_identity(f["uri"])
                except StorageObjectNotFound:
                    current = None
                if current is None or current.version != f["version"]:
                    logger.warning("A saved output is no longer the saved version; kept")
                    unsafe.append(f["path"])
                    continue
                uri = f["uri"]
            entries.append(
                {
                    "filename": f["path"].rsplit("/", 1)[-1],
                    "gcs_uri": uri,
                    "size_bytes": f["size"],
                    # The exact version verified: registration records it, readiness and relocation hold to it.
                    "version": version,
                    # The whole-file digest the save proved (a native or streamed MD5), when it proved one: kept
                    # as independent evidence of the File's bytes (a create-only publication copies them).
                    **(
                        {"md5": f["md5"]}
                        if f.get("method") in ("native_md5", "stream_md5") and f.get("md5")
                        else {}
                    ),
                }
            )
        return entries, unsafe

    @staticmethod
    async def registered_paths(db, session_id: int, organization_id: int) -> set[str]:
        """The session-relative paths this session's outputs are already registered at (either store)."""
        from sqlalchemy import select

        from app.models.file import File

        uris = (
            await db.execute(
                select(File.storage_uri).where(
                    File.organization_id == organization_id,
                    File.source_notebook_session_id == session_id,
                    File.deleted_at.is_(None),
                )
            )
        ).scalars()
        return {p for p in (session_relative_path(u or "", session_id) for u in uris) if p}

    @staticmethod
    async def still_verified(adapter, entries: list[dict]) -> list[str]:
        """The entries whose registered object is no longer the exact version verified (by filename)."""
        from app.adapters.models import StorageObjectNotFound

        changed: list[str] = []
        for e in entries:
            if not e.get("version"):
                continue
            try:
                live = await adapter.object_identity(e["gcs_uri"])
            except StorageObjectNotFound:
                live = None
            if live is None or live.version != e["version"]:
                changed.append(e["filename"])
        return changed

    @staticmethod
    async def publication_holds(adapter, record: dict) -> bool:
        """Whether a recorded publication (``{"uri", "version", "size"}``) is still exactly at its URI."""
        from app.adapters.models import StorageObjectNotFound

        if not isinstance(record, dict) or not record.get("version"):
            return False
        try:
            live = await adapter.object_identity(record["uri"])
        except StorageObjectNotFound:
            return False
        return live.version == record["version"] and live.size_bytes == int(record["size"])

    @staticmethod
    async def publish_recovered(
        db: AsyncSession,
        *,
        session_id: int,
        organization_id: int,
        results_bucket: str,
        files: list[dict],
        previous: dict | None = None,
        guard=None,
    ) -> tuple[dict[str, dict], list[str]]:
        """Publish verified recovery copies at ``sessions/<id>/outputs/<path>`` in the results store.

        Under storage write admission (StorageWritesPaused while paused; nothing is written). Each copy is
        published create-only from its exact recorded version, carrying this save's ownership. An earlier
        attempt's publication (``previous``, path -> record) is trusted only while its recorded version is
        still the object at its URI; one since removed is published again, and one replaced is judged like any
        other occupant. An object already at the destination is adopted only when it carries this save's
        ownership and its bytes are proven to be the verified copy's; anything else is left alone and reported.
        Returns ({path: {"uri", "version", "size"}}, [paths with no safe destination yet]).
        """
        from app.adapters.models import DestinationExists, ObjectChanged, ObjectIdentity, StorageObjectNotFound
        from app.adapters.registry import get_storage_adapter
        from app.services.file_organization import FileOrganizationService
        from app.services.storage_write_admission import STORAGE_PAUSED, StorageWritesPaused, admitted

        adapter = get_storage_adapter()
        previous = previous or {}
        published: dict[str, dict] = {}
        unsafe: list[str] = []

        def record(identity) -> dict:
            return {"uri": identity.uri, "version": identity.version, "size": identity.size_bytes}

        async with admitted(db, error=StorageWritesPaused, message=STORAGE_PAUSED):
            for f in files:
                if guard is not None:
                    await guard()  # ownership re-proved before every publication
                path = f["path"]
                dest = adapter.build_uri(results_bucket, f"sessions/{int(session_id)}/outputs/{path}")
                earlier = previous.get(path)
                if isinstance(earlier, dict) and earlier.get("uri") == dest:
                    if await SessionOutputService.publication_holds(adapter, earlier):
                        published[path] = dict(earlier)
                        continue
                owner = SessionOutputService.recovered_owner(session_id, organization_id, path)
                pinned = ObjectIdentity(uri=f["uri"], size_bytes=int(f["size"]), version=f["version"])
                try:
                    made = await adapter.copy_create_only(f["uri"], dest, source_identity=pinned, metadata=owner)
                    published[path] = record(made)
                    continue
                except (ObjectChanged, StorageObjectNotFound):
                    logger.warning("Session %d: a verified copy changed; kept", session_id)
                    unsafe.append(path)
                    continue
                except DestinationExists:
                    pass
                try:
                    source = await adapter.object_identity(f["uri"])
                    observed = await adapter.inspect_object(dest)
                except StorageObjectNotFound:
                    unsafe.append(path)
                    continue
                tags = observed.metadata or {}
                ours = all(tags.get(k) == v for k, v in owner.items())
                same = (
                    source.version == pinned.version
                    and await FileOrganizationService._compare_copy(adapter, source, observed.identity) == "same"
                )
                if not (ours and same):
                    logger.warning("Session %d: another object holds an output's destination", session_id)
                    unsafe.append(path)
                    continue
                live = await adapter.object_identity(dest)
                if live.version != observed.identity.version:
                    unsafe.append(path)
                    continue
                published[path] = record(live)
        return published, unsafe

    @staticmethod
    async def register_outputs(
        session: AsyncSession,
        session_id: int,
        organization_id: int,
        project_id: int | None,
        experiment_id: int | None,
        user_id: int,
        gcs_files: list[dict],
        source_type: str = "notebook_output",
    ) -> int:
        """Register output files from a completed session.

        Creates File records and NotebookSessionFile records with
        access_type=output.

        Returns the number of files registered.
        """
        from app.models.notebook_session_file import NotebookSessionFile
        from app.services.file_service import FileService
        from app.services.file_verification_service import Expectation, FileVerificationService

        from sqlalchemy import select

        from app.models.file import File

        # One registration of a session at a time (Stop, recovery, the registration route): a second
        # waits for the first to commit, then finds what it registered. The lock is the session's own row,
        # the lock every other lifecycle path takes first, so no path holds it in another order.
        from sqlalchemy import text

        await session.execute(
            text("SELECT id FROM compute_sessions WHERE id = :sid FOR UPDATE"), {"sid": int(session_id)}
        )
        # A save can be retried (a stop whose pod could not be released yet runs the save again): an
        # output this session already registered is recognized by its exact path below the session's
        # prefix, in either store (it may have moved to results), never by its basename alone.
        existing_rows = (
            (
                await session.execute(
                    select(File).where(
                        File.source_notebook_session_id == session_id,
                        File.organization_id == organization_id,
                        File.source_type == source_type,
                    )
                )
            )
            .scalars()
            .all()
        )
        by_path = {session_relative_path(row.storage_uri or "", session_id): row for row in existing_rows}
        by_path.pop(None, None)
        existing = set(by_path)
        registered = 0
        for f in gcs_files:
            filename = f["filename"]
            relative = session_relative_path(str(f.get("gcs_uri") or ""), session_id)
            if relative is not None and relative.startswith(_UNREGISTERED_SESSION_PATHS):
                continue
            key = relative if relative is not None else f.get("gcs_uri")
            if key in existing:
                row = by_path.get(key)
                if row is not None and row.storage_uri != f.get("gcs_uri"):
                    # Already registered and moved (duplicates are skipped, as before). Recovery never
                    # registers a save while another is owed, so this is a repeated registration request.
                    logger.info("Session %d output %s is already registered; skipped", session_id, key)
                    continue
                if (
                    row is not None
                    and row.storage_uri == f.get("gcs_uri")
                    and f.get("size_bytes") is not None
                    and row.size_bytes != f.get("size_bytes")
                ):
                    # A later confirmed save replaced these bytes at the same path: the File describes
                    # what is stored now, and is verified again, rather than keeping the earlier attempt's.
                    row.size_bytes = f.get("size_bytes")
                    await session.flush()
                    await FileVerificationService.begin(
                        session, row, Expectation.none(source_type), expected_size=f.get("size_bytes") or None
                    )
                continue
            existing.add(key)
            if not output_eligible(filename):
                continue

            file_record = await FileService.create_file_record(
                session,
                org_id=organization_id,
                user_id=user_id,
                filename=filename,
                storage_uri=f["gcs_uri"],
                size_bytes=f.get("size_bytes"),
                md5_checksum=None,
                file_type=_file_type_from_extension(filename),
                project_id=project_id,
                experiment_id=experiment_id,
                source_type=source_type,
                source_notebook_session_id=session_id,
                external_id=f.get("external_id"),
            )
            session.add(
                NotebookSessionFile(
                    session_id=session_id,
                    file_id=file_record.id,
                    access_type="output",
                )
            )
            await session.flush()
            await FileService.finalize_registration(session, file_record)
            await FileVerificationService.begin(
                session,
                file_record,
                Expectation.none(source_type),
                expected_size=f.get("size_bytes") or None,
                # A caller that verified an exact version: readiness and every later move hold to it.
                expected_version=f.get("version") or None,
                # The whole-file digest the save proved (a native or streamed MD5): independent evidence.
                expected_md5=f.get("md5") or None,
            )
            registered += 1

        if registered:
            logger.info("Registered %d output files for session %d", registered, session_id)

        return registered

    @staticmethod
    async def move_outputs_to_results_bucket(
        db: AsyncSession,
        session_id: int,
        working_bucket: str,
        results_bucket: str,
        *,
        organization_id: int,
        guard=None,
        commit_each: bool = False,
    ) -> str:
        """Move each of the session's registered outputs to the same session path in the results store.

        Per File, through the File relocation owners (``FileOrganizationService.publish_copy`` and
        ``storage_cleanup.record_relocation``): a create-only copy, and the new reference recorded with
        the old object's cleanup in the caller's transaction. The source is removed only after the
        caller commits (``storage_cleanup`` pass). Scoped by organization, session and the working
        store's ``sessions/{id}/`` prefix. A File that cannot be moved now stays readable where it is
        (logged; the next save retries). Returns the session's results prefix, as before.
        """
        from sqlalchemy import select

        from app.adapters.registry import get_storage_adapter
        from app.models.file import File
        from app.exceptions import ConflictError
        from app.services import storage_cleanup
        from app.services.file_organization import FileOrganizationService
        from app.services.file_verification_service import recorded_bytes_evidence, recorded_version

        adapter = get_storage_adapter()
        working_prefix = adapter.build_uri(working_bucket, f"sessions/{session_id}/")
        file_ids = (
            (
                await db.execute(
                    select(File.id)
                    .where(
                        File.organization_id == organization_id,
                        File.source_notebook_session_id == session_id,
                        File.deleted_at.is_(None),
                        File.storage_deleted.is_(False),
                        File.storage_uri.startswith(working_prefix),
                    )
                    .order_by(File.id)
                )
            )
            .scalars()
            .all()
        )
        moved = kept = 0
        for file_id in file_ids:
            if guard is not None:
                await guard()  # the caller's ownership, proved before each file's copy (a loss stops the batch)
            owner_lost: list[BaseException] = []
            try:
                # Phase 1, no lock held: read the File and publish its create-only copy (the remote wait).
                file = (
                    await db.execute(select(File).where(File.id == file_id, File.organization_id == organization_id))
                ).scalar_one_or_none()
                if file is None or not (file.storage_uri or "").startswith(working_prefix):
                    continue
                source_uri = file.storage_uri
                relative = session_relative_path(source_uri, session_id)
                if relative is None:
                    continue
                destination_uri = adapter.build_uri(results_bucket, f"sessions/{session_id}/{relative}")
                # Moved only as the exact version it was registered with: that identity is pinned through
                # publication, so a later object at the name refuses rather than being published as it; an
                # object its record positively contradicts stays where it is and the move stays owed.
                recorded = await recorded_version(db, file)
                if recorded.invalidated:
                    raise ConflictError("This output changed since it was registered, so it was not moved.")
                pinned = recorded.identity
                if pinned is None or pinned.uri != source_uri:
                    current = await adapter.object_identity(source_uri)
                    if await recorded_bytes_evidence(db, file, current) is False:
                        raise ConflictError("This output changed since it was registered, so it was not moved.")
                    pinned = current
                previous, destination, proven = await FileOrganizationService.publish_copy(
                    db,
                    file,
                    org_id=organization_id,
                    source_uri=source_uri,
                    destination_uri=destination_uri,
                    source_identity=pinned,
                )
                # Phase 2, locked only to record: the File must still be what was copied. A File changed
                # meanwhile keeps its own reference; the copy carries this File's ownership tags, so a retry
                # adopts or replaces it through the same owner.
                async with db.begin_nested():
                    if guard is not None:
                        # Proved again after the remote copy, and held until this relocation commits: a pass that
                        # lost the work meanwhile records nothing (its copy stays an unreferenced, tagged object).
                        try:
                            await guard(lock=True)
                        except BaseException as exc:
                            owner_lost.append(exc)
                            raise
                    locked = await storage_cleanup.lock_file_for_storage_change(db, file_id, organization_id)
                    if locked is None or locked.storage_uri != source_uri:
                        raise ConflictError("This output changed while it was being moved. Try again.")
                    await storage_cleanup.record_relocation(
                        db, locked, destination=destination, previous=previous, proven_copy=proven
                    )
                    moved += 1
                if commit_each:
                    # Each relocation committed by itself (Work Node File work): no File stays locked while the
                    # next one is copied. Other callers keep the whole move in their own transaction.
                    await db.commit()
            except Exception as exc:
                if owner_lost:
                    raise  # the caller's ownership ended: never counted as one File kept, the batch stops
                kept += 1
                logger.warning(
                    "Session %d output file %s stays in the working store for now (error_type=%s)",
                    session_id,
                    file_id,
                    type(exc).__name__,
                )

        logger.info(
            "Moved %d output files for session %d to the results store (%d kept in working)",
            moved,
            session_id,
            kept,
        )
        if kept:
            # The session's prefix moves to results only once every File has: until then the caller keeps
            # the working prefix and its pending record, and a retry moves the rest (moved Files stay moved).
            raise RuntimeError(f"{kept} of session {session_id}'s outputs could not be moved to the results store yet")
        return adapter.build_uri(results_bucket, f"sessions/{session_id}/")
