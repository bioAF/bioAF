"""Reference data service: CRUD, governance, and impact assessment for reference datasets."""

import logging
import re
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, cast
from app import runtime

if TYPE_CHECKING:
    from app.workers.reference_importer import ImportResult

from sqlalchemy import Select, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.exceptions import NotFoundError, StateError, ValidationError
from app.models.experiment import Experiment
from app.models.pipeline_run import PipelineRun
from app.models.pipeline_run_review import PipelineRunReview
from app.models.reference_dataset import (
    ReferenceDataset,
    ReferenceDatasetFile,
    pipeline_run_references,
)
from app.models.reference_import_progress import ReferenceImportProgress
from app.models.upload_checkpoint import UploadCheckpoint
from app.platform.platform_config_service import PlatformConfigService
from app.schemas.reference_dataset import (
    ImpactPipelineRun,
    ImpactSummary,
    ReferenceDatasetCreate,
    ReferenceDeprecateRequest,
    ReferenceImportRequest,
    ReferenceImportStatusResponse,
    ReferenceUploadInitRequest,
)
from app.services.audit_service import log_action
from app.services.post_commit_events import defer_event
from app.services.event_types import REFERENCE_DEPRECATED

from app.services.storage_write_admission import admits_writes  # noqa: E402

logger = logging.getLogger("bioaf.reference_data")

# GCS resumable upload sessions are valid for ~7 days; report a conservative
# 6-day expiry so the UI prompts to re-init before the actual server cutoff.
RESUMABLE_SESSION_TTL = timedelta(days=6)


def _slugify(value: str) -> str:
    """Lowercase, replace runs of non-alphanumeric with `-`, strip ends."""
    out = re.sub(r"[^a-zA-Z0-9]+", "-", value).strip("-").lower()
    return out or "ref"


class ReferenceDataService:
    """Static methods for reference dataset management."""

    @staticmethod
    async def list_references(
        session: AsyncSession,
        org_id: int,
        *,
        category: str | None = None,
        scope: str | None = None,
        status: str | None = None,
        name_search: str | None = None,
    ) -> tuple[list[ReferenceDataset], int]:
        """List reference datasets with optional filters."""
        query: Select = (
            select(ReferenceDataset)
            .where(ReferenceDataset.organization_id == org_id)
            .order_by(ReferenceDataset.created_at.desc())
        )
        count_query = (
            select(func.count()).select_from(ReferenceDataset).where(ReferenceDataset.organization_id == org_id)
        )

        if category:
            query = query.where(ReferenceDataset.category == category)
            count_query = count_query.where(ReferenceDataset.category == category)
        if scope:
            query = query.where(ReferenceDataset.scope == scope)
            count_query = count_query.where(ReferenceDataset.scope == scope)
        if status:
            query = query.where(ReferenceDataset.status == status)
            count_query = count_query.where(ReferenceDataset.status == status)
        if name_search:
            query = query.where(ReferenceDataset.name.ilike(f"%{name_search}%"))
            count_query = count_query.where(ReferenceDataset.name.ilike(f"%{name_search}%"))

        total = (await session.execute(count_query)).scalar() or 0
        result = await session.execute(query)
        return list(result.scalars().all()), total

    @staticmethod
    async def list_versions_by_name(
        session: AsyncSession,
        org_id: int,
        *,
        name: str,
        category: str,
    ) -> tuple[list[ReferenceDataset], int]:
        """Return every version of a (name, category) within an org, newest first.

        Spec §4 versioning UX: drives the version-history view on the
        reference detail page in a single round-trip.
        """
        query = (
            select(ReferenceDataset)
            .where(
                ReferenceDataset.organization_id == org_id,
                ReferenceDataset.name == name,
                ReferenceDataset.category == category,
            )
            .order_by(ReferenceDataset.created_at.desc())
        )
        result = await session.execute(query)
        rows = list(result.scalars().all())
        return rows, len(rows)

    @staticmethod
    async def get_reference(
        session: AsyncSession,
        reference_id: int,
        org_id: int,
    ) -> ReferenceDataset | None:
        """Get reference dataset detail with files and user relationships."""
        result = await session.execute(
            select(ReferenceDataset)
            .options(
                selectinload(ReferenceDataset.files),
                selectinload(ReferenceDataset.uploaded_by),
                selectinload(ReferenceDataset.approved_by),
            )
            .where(
                ReferenceDataset.id == reference_id,
                ReferenceDataset.organization_id == org_id,
            )
        )
        return result.scalar_one_or_none()

    @staticmethod
    async def create_reference(
        session: AsyncSession,
        org_id: int,
        user_id: int,
        data: ReferenceDatasetCreate,
    ) -> ReferenceDataset:
        """Create a reference dataset with files in one transaction."""
        dataset = ReferenceDataset(
            organization_id=org_id,
            name=data.name,
            category=data.category,
            scope=data.scope,
            version=data.version,
            source_url=data.source_url,
            gcs_prefix=data.gcs_prefix,
            total_size_bytes=data.total_size_bytes,
            file_count=len(data.files),
            md5_manifest_json=data.md5_manifest_json,
            uploaded_by_user_id=user_id,
            status="active",
        )
        session.add(dataset)
        await session.flush()

        for f in data.files:
            file_record = ReferenceDatasetFile(
                reference_dataset_id=dataset.id,
                filename=f.filename,
                storage_uri=f.gcs_uri,
                size_bytes=f.size_bytes,
                md5_checksum=f.md5_checksum,
                file_type=f.file_type,
            )
            session.add(file_record)

        await log_action(
            session,
            user_id=user_id,
            entity_type="reference_dataset",
            entity_id=dataset.id,
            action="created",
            details={
                "name": data.name,
                "version": data.version,
                "category": data.category,
                "scope": data.scope,
                "file_count": len(data.files),
            },
        )

        return dataset

    @staticmethod
    async def deprecate_reference(
        session: AsyncSession,
        reference_id: int,
        org_id: int,
        user_id: int,
        request: ReferenceDeprecateRequest,
    ) -> ReferenceDataset:
        """Deprecate a reference dataset. Public scope requires admin approval."""
        dataset = await ReferenceDataService.get_reference(session, reference_id, org_id)
        if not dataset:
            raise NotFoundError("Reference dataset not found")
        if dataset.status != "active":
            raise StateError(f"Cannot deprecate a dataset with status '{dataset.status}'")

        if request.superseded_by_id:
            successor = await ReferenceDataService.get_reference(session, request.superseded_by_id, org_id)
            if not successor:
                raise ValidationError("Superseding reference dataset not found")

        previous = {"status": dataset.status}

        if dataset.scope == "internal":
            # Internal: immediate deprecation
            dataset.status = "deprecated"
            dataset.deprecation_note = request.deprecation_note
            dataset.superseded_by_id = request.superseded_by_id
            await session.flush()

            await log_action(
                session,
                user_id=user_id,
                entity_type="reference_dataset",
                entity_id=dataset.id,
                action="deprecated",
                details={
                    "deprecation_note": request.deprecation_note,
                    "superseded_by_id": request.superseded_by_id,
                },
                previous_value=previous,
            )

            # Announced once the caller commits the deprecation; dropped if it never does.
            defer_event(
                session,
                REFERENCE_DEPRECATED,
                {
                    "event_type": REFERENCE_DEPRECATED,
                    "org_id": org_id,
                    "user_id": user_id,
                    "entity_type": "reference_dataset",
                    "entity_id": dataset.id,
                    "title": f"Reference deprecated: {dataset.name} {dataset.version}",
                    "message": request.deprecation_note,
                    "metadata": {
                        "reference_id": dataset.id,
                        "name": dataset.name,
                        "version": dataset.version,
                        "scope": dataset.scope,
                    },
                },
            )
        else:
            # Public: requires admin approval
            dataset.status = "pending_approval"
            dataset.deprecation_note = request.deprecation_note
            dataset.superseded_by_id = request.superseded_by_id
            await session.flush()

            await log_action(
                session,
                user_id=user_id,
                entity_type="reference_dataset",
                entity_id=dataset.id,
                action="deprecation_requested",
                details={
                    "deprecation_note": request.deprecation_note,
                    "superseded_by_id": request.superseded_by_id,
                },
                previous_value=previous,
            )

        return dataset

    @staticmethod
    async def approve_deprecation(
        session: AsyncSession,
        reference_id: int,
        org_id: int,
        user_id: int,
    ) -> ReferenceDataset:
        """Admin approves a pending public deprecation."""
        dataset = await ReferenceDataService.get_reference(session, reference_id, org_id)
        if not dataset:
            raise NotFoundError("Reference dataset not found")
        if dataset.status != "pending_approval":
            raise StateError(f"Cannot approve deprecation: status is '{dataset.status}', expected 'pending_approval'")

        previous = {"status": dataset.status}
        dataset.status = "deprecated"
        dataset.approved_by_user_id = user_id
        await session.flush()

        await log_action(
            session,
            user_id=user_id,
            entity_type="reference_dataset",
            entity_id=dataset.id,
            action="deprecation_approved",
            details={"approved_by_user_id": user_id},
            previous_value=previous,
        )

        defer_event(
            session,
            REFERENCE_DEPRECATED,
            {
                "event_type": REFERENCE_DEPRECATED,
                "org_id": org_id,
                "user_id": user_id,
                "entity_type": "reference_dataset",
                "entity_id": dataset.id,
                "title": f"Reference deprecation approved: {dataset.name} {dataset.version}",
                "message": dataset.deprecation_note or "",
                "metadata": {
                    "reference_id": dataset.id,
                    "name": dataset.name,
                    "version": dataset.version,
                    "scope": dataset.scope,
                },
            },
        )

        return dataset

    @staticmethod
    async def get_impact(
        session: AsyncSession,
        reference_id: int,
        org_id: int,
    ) -> ImpactSummary:
        """Compute impact assessment: which pipeline runs and experiments used this reference.

        Single query with JOINs: no N+1.
        """
        # Verify reference exists
        ref_exists = await session.execute(
            select(ReferenceDataset.id).where(
                ReferenceDataset.id == reference_id,
                ReferenceDataset.organization_id == org_id,
            )
        )
        if not ref_exists.scalar_one_or_none():
            raise NotFoundError("Reference dataset not found")

        # Single query joining pipeline_run_references -> pipeline_runs -> experiments + reviews
        active_review_subq = (
            select(
                PipelineRunReview.pipeline_run_id,
                PipelineRunReview.verdict,
            )
            .where(PipelineRunReview.superseded_by_id.is_(None))
            .distinct(PipelineRunReview.pipeline_run_id)
            .subquery()
        )

        query = (
            select(
                PipelineRun.id.label("pipeline_run_id"),
                PipelineRun.pipeline_name,
                PipelineRun.pipeline_version,
                PipelineRun.experiment_id,
                Experiment.name.label("experiment_name"),
                PipelineRun.status,
                active_review_subq.c.verdict.label("review_verdict"),
                PipelineRun.completed_at,
            )
            .select_from(pipeline_run_references)
            .join(PipelineRun, PipelineRun.id == pipeline_run_references.c.pipeline_run_id)
            .outerjoin(Experiment, Experiment.id == PipelineRun.experiment_id)
            .outerjoin(
                active_review_subq,
                active_review_subq.c.pipeline_run_id == PipelineRun.id,
            )
            .where(pipeline_run_references.c.reference_dataset_id == reference_id)
            .order_by(PipelineRun.created_at.desc())
        )

        result = await session.execute(query)
        rows = result.all()

        runs = []
        experiment_ids: set[int] = set()
        for row in rows:
            runs.append(
                ImpactPipelineRun(
                    pipeline_run_id=row.pipeline_run_id,
                    pipeline_name=row.pipeline_name,
                    pipeline_version=row.pipeline_version,
                    experiment_id=row.experiment_id,
                    experiment_name=row.experiment_name,
                    status=row.status,
                    review_verdict=row.review_verdict,
                    completed_at=row.completed_at,
                )
            )
            if row.experiment_id:
                experiment_ids.add(row.experiment_id)

        return ImpactSummary(
            reference_dataset_id=reference_id,
            total_pipeline_runs=len(runs),
            total_experiments=len(experiment_ids),
            pipeline_runs=runs,
        )

    @staticmethod
    async def get_pipeline_run_references(
        session: AsyncSession,
        pipeline_run_id: int,
        org_id: int,
    ) -> list[ReferenceDataset]:
        """Return the reference datasets a run of the caller's Organization used.

        Both the run and each dataset must belong to ``org_id``; a link to another
        Organization's dataset is not disclosed.
        """
        result = await session.execute(
            select(ReferenceDataset)
            .join(
                pipeline_run_references,
                pipeline_run_references.c.reference_dataset_id == ReferenceDataset.id,
            )
            .join(PipelineRun, PipelineRun.id == pipeline_run_references.c.pipeline_run_id)
            .where(
                pipeline_run_references.c.pipeline_run_id == pipeline_run_id,
                PipelineRun.organization_id == org_id,
                ReferenceDataset.organization_id == org_id,
            )
            .order_by(ReferenceDataset.name)
        )
        return list(result.scalars().all())

    @staticmethod
    async def link_pipeline_run_to_references(
        session: AsyncSession,
        pipeline_run_id: int,
        reference_ids: list[int],
    ) -> None:
        """Create linkage records between a pipeline run and reference datasets."""
        for ref_id in reference_ids:
            await session.execute(
                pipeline_run_references.insert().values(
                    pipeline_run_id=pipeline_run_id,
                    reference_dataset_id=ref_id,
                )
            )

    # --- Upload (resumable session) flow: spec §2 -----------------------------

    @staticmethod
    async def _get_references_bucket(session: AsyncSession) -> str:
        name = await PlatformConfigService.get(session, "references_bucket_name")
        if not name or name == "null":
            raise ValueError("References bucket not configured. Deploy storage infrastructure first.")
        return name

    @staticmethod
    @admits_writes
    async def init_upload(
        session: AsyncSession,
        org_id: int,
        user_id: int,
        request: ReferenceUploadInitRequest,
        *,
        request_origin: str | None = None,
    ) -> tuple[ReferenceDataset, list[dict]]:
        """Initiate a multi-file browser upload to the references bucket (one provider session per
        file; see reference_uploads)."""
        from app.services.reference_uploads import ReferenceUploads

        return await ReferenceUploads.initiate(session, org_id, user_id, request, origin=request_origin)

    # --- Upload finalize / abort -----------------------------------------------

    @staticmethod
    async def settle_upload_sessions(session: AsyncSession, dataset: ReferenceDataset, *, stage: str) -> None:
        """Settle this dataset's upload sessions: ``filed`` once its objects are verified, or
        ``cancelling`` when they are discarded (the provider then confirms each session ended)."""
        from sqlalchemy import update

        uris = [f.storage_uri for f in dataset.files]
        if not uris:
            return
        values: dict = {"stage": stage, "next_reconcile_at": None}
        if stage == "cancelling":
            now = datetime.now(timezone.utc)
            values.update(cancel_requested_at=now, next_reconcile_at=now, reconcile_attempts=0)
        await session.execute(
            update(UploadCheckpoint)
            .where(
                UploadCheckpoint.organization_id == dataset.organization_id,
                UploadCheckpoint.purpose == "reference",
                UploadCheckpoint.source_uri.in_(uris),
                UploadCheckpoint.stage.in_(("issued", "received")),
            )
            .values(**values)
        )

    @staticmethod
    async def upload_complete(
        session: AsyncSession,
        reference_id: int,
        org_id: int,
        user_id: int,
    ) -> ReferenceDataset:
        """Finalize a browser upload once every file is received and verified (reference_uploads).

        Lifecycle (spec §2):
          - status='uploading' -> 'active' (internal scope)
          - status='uploading' -> 'pending_approval' (public scope)
          - status='uploading' -> 'failed' when a file's stored bytes cannot be confirmed
        """
        from app.services.reference_uploads import ReferenceUploads

        dataset = await ReferenceDataService.get_reference(session, reference_id, org_id)
        if not dataset:
            raise NotFoundError("Reference dataset not found")
        return await ReferenceUploads.finalize(session, dataset, user_id)

    @staticmethod
    async def abort_upload(
        session: AsyncSession,
        reference_id: int,
        org_id: int,
        user_id: int,
    ) -> None:
        """Idempotent abort of an unfinished upload: its files go to settlement, the row is removed."""
        from app.services.reference_uploads import ReferenceUploads

        dataset = await ReferenceDataService.get_reference(session, reference_id, org_id)
        if not dataset:
            return  # idempotent
        await ReferenceUploads.abort(session, dataset, user_id)

    # --- Import-from-URL (in-process background task) -------------------------

    @staticmethod
    def _schedule_import(
        *,
        dataset_id: int,
        request: ReferenceImportRequest,
    ) -> str:
        """Schedule the import's run as owned background work (reference_imports).

        Returns a sentinel job id stored on the progress row for UI traceability; there is no
        external job. Tests monkey-patch this to avoid running the real importer."""
        from app.services.reference_imports import ReferenceImports

        job_id = f"refimport-{dataset_id}-inproc"
        runtime.spawn(ReferenceImports.run_for_dataset(dataset_id), role="reference-import")
        return job_id

    @staticmethod
    async def _run_admitted_import(dataset_id: int, run) -> bool:
        """Run the import's blocking work as an admitted background write (11G).

        While storage writes are paused nothing is written and the import is recorded as failed
        with the reason. Returns whether it ran."""
        from app.services.storage_write_admission import StorageWritesPaused, write_in_thread

        try:
            # Tracked until the import thread itself stops, even if this task is cancelled.
            await write_in_thread("reference import", run)
        except StorageWritesPaused as exc:
            await ReferenceDataService._record_progress_in_new_session(
                dataset_id, status="failed", error_message=str(exc)
            )
            return False
        return True

    @staticmethod
    async def _record_progress_in_new_session(
        reference_id: int,
        *,
        status: str,
        progress_pct: int | None = None,
        bytes_downloaded: int | None = None,
        total_bytes: int | None = None,
        error_message: str | None = None,
    ) -> None:
        """Write a single progress update in a fresh AsyncSession + commit.

        Per-callback session matches the operational semantics of the old
        importer Pod's HTTP callback: each progress event is its own
        durable transaction, so the UI sees updates immediately and a
        crash mid-import leaves the last reported state intact.
        """
        from app.database import async_session_factory

        async with async_session_factory() as session:
            try:
                await ReferenceDataService.record_import_progress(
                    session,
                    reference_id=reference_id,
                    status=status,
                    progress_pct=progress_pct,
                    bytes_downloaded=bytes_downloaded,
                    total_bytes=total_bytes,
                    error_message=error_message,
                )
                await session.commit()
            except NotFoundError:
                # The progress row is gone (cancel raced); nothing to do.
                logger.info("Reference import %s: progress row gone, skipping update", reference_id)

    @staticmethod
    async def start_import(
        session: AsyncSession,
        org_id: int,
        user_id: int,
        request: ReferenceImportRequest,
    ) -> tuple[ReferenceDataset, str]:
        """Create the dataset, its import operation and progress row, then schedule the import."""
        runtime.require_admission("reference import")
        from app.services.reference_imports import ReferenceImports

        dataset, job_id, bucket = await ReferenceImports.start(
            session, org_id, user_id, request, schedule=ReferenceDataService._schedule_import
        )
        await log_action(
            session,
            user_id=user_id,
            entity_type="reference_dataset",
            entity_id=dataset.id,
            action="import_started",
            details={
                "name": request.name,
                "version": request.version,
                "category": request.category,
                "scope": request.scope,
                "source_url": request.source_url,
                "extract": request.extract,
                "import_job_id": job_id,
                "gcs_prefix": dataset.gcs_prefix,
                "bucket": bucket,
            },
        )
        await session.flush()
        return dataset, job_id

    @staticmethod
    async def get_import_status(
        session: AsyncSession,
        reference_id: int,
        org_id: int,
    ) -> ReferenceImportStatusResponse:
        """Read the import_progress row for a reference owned by org_id."""
        # Make sure the dataset exists & is org-scoped before reading progress.
        dataset = await session.execute(
            select(ReferenceDataset.id).where(
                ReferenceDataset.id == reference_id,
                ReferenceDataset.organization_id == org_id,
            )
        )
        if dataset.scalar_one_or_none() is None:
            raise NotFoundError("Reference dataset not found")

        result = await session.execute(
            select(
                ReferenceImportProgress.reference_id,
                ReferenceImportProgress.status,
                ReferenceImportProgress.progress_pct,
                ReferenceImportProgress.bytes_downloaded,
                ReferenceImportProgress.total_bytes,
                ReferenceImportProgress.error_message,
                ReferenceImportProgress.import_job_id,
                ReferenceImportProgress.updated_at,
            ).where(ReferenceImportProgress.reference_id == reference_id)
        )
        row = result.one_or_none()
        if row is None:
            raise NotFoundError("No import progress record for this reference")

        return ReferenceImportStatusResponse(
            reference_id=row.reference_id,
            status=row.status,
            progress_pct=row.progress_pct,
            bytes_downloaded=row.bytes_downloaded,
            total_bytes=row.total_bytes,
            error_message=row.error_message,
            import_job_id=row.import_job_id,
            updated_at=row.updated_at,
        )

    @staticmethod
    async def cancel_import(
        session: AsyncSession,
        reference_id: int,
        org_id: int,
        user_id: int,
    ) -> None:
        """Cancel an import: the operation is marked cancelled and the dataset row removed. A running
        worker stops at its next chunk and only then are its outputs and staged chunks cleaned up;
        with no live worker, the next scheduled run does that cleanup."""
        from app.services.reference_imports import ReferenceImports

        dataset = await ReferenceDataService.get_reference(session, reference_id, org_id)
        if not dataset:
            return  # idempotent
        if not dataset.transfer_operation:
            await ReferenceDataService.abort_upload(session, reference_id, org_id, user_id)
            return
        from app.models.reference_transfer import ReferenceTransferOperation

        op = await session.get(ReferenceTransferOperation, dataset.transfer_operation)
        if op is None or op.kind != "import":
            await ReferenceDataService.abort_upload(session, reference_id, org_id, user_id)
            return
        await ReferenceImports.cancel(session, dataset, user_id)
        try:
            ReferenceImports._schedule(op.id)  # settles now when no worker holds the lease
        except RuntimeError:
            pass  # no running loop owner: the settlement job resumes it

    @staticmethod
    async def record_import_progress(
        session: AsyncSession,
        reference_id: int,
        *,
        status: str,
        progress_pct: int | None = None,
        bytes_downloaded: int | None = None,
        total_bytes: int | None = None,
        error_message: str | None = None,
    ) -> ReferenceImportProgress:
        """Update the progress row. Called by the importer container's callback."""
        progress = await session.get(ReferenceImportProgress, reference_id)
        if not progress:
            raise NotFoundError("No import progress record for this reference")

        progress.status = status
        if progress_pct is not None:
            progress.progress_pct = progress_pct
        if bytes_downloaded is not None:
            progress.bytes_downloaded = bytes_downloaded
        if total_bytes is not None:
            progress.total_bytes = total_bytes
        if error_message is not None:
            progress.error_message = error_message

        if status == "failed":
            dataset = await session.get(ReferenceDataset, reference_id)
            if dataset:
                dataset.status = "failed"
                dataset.deprecation_note = error_message or "Import failed"

        await session.flush()
        return progress

    @staticmethod
    async def recover_finalize(
        session: AsyncSession,
        *,
        reference_id: int,
        org_id: int,
        user_id: int | None = None,
    ) -> ReferenceDataset:
        """Recover a dataset stuck in 'uploading' whose bytes are already stored (reference_imports.
        ReferenceRecovery): lists the prefix through the storage adapter, binds each object to one
        checkpoint, verifies every MD5, then finalizes."""
        from app.services.reference_imports import ReferenceRecovery

        dataset = await ReferenceDataService.get_reference(session, reference_id, org_id)
        if dataset is None:
            raise NotFoundError("Reference dataset not found")
        return await ReferenceRecovery.recover(session, dataset, user_id)

    @staticmethod
    async def lock_for_publication(session: AsyncSession, reference_id: int) -> ReferenceDataset | None:
        """Lock the dataset row until the caller's transaction ends and return its committed state.
        Every path that saves a dataset (upload, import, recovery) takes this lock and re-checks
        ``uploading`` under it, so concurrent finalizations save it exactly once. Only ``status`` and
        ``transfer_operation`` are re-read, so loaded relationships stay loaded. None when it is gone."""
        from sqlalchemy.exc import InvalidRequestError

        dataset = await session.get(ReferenceDataset, reference_id)
        if dataset is None:
            return None
        try:
            await session.refresh(dataset, attribute_names=["status", "transfer_operation"], with_for_update=True)
        except InvalidRequestError:  # removed by a concurrent cancel or abort
            return None
        return dataset

    @staticmethod
    async def finalize_import(
        session: AsyncSession,
        *,
        reference_id: int,
        result: "ImportResult",
    ) -> ReferenceDataset:
        """Finish the URL-import flow after the in-process worker returns.

        Writes a ReferenceDatasetFile per imported file, aggregates the
        dataset's total_size_bytes / file_count / md5_manifest_json, and
        flips ReferenceDataset.status off 'uploading' the same way
        upload_complete does (-> 'pending_approval' for public datasets,
        -> 'active' for internal). The progress row is also marked
        'active' so the polling endpoint and the detail page transition
        cleanly out of the 'Importing' badge.

        Idempotent on the dataset.status check: re-running on an
        already-finalized dataset is a no-op so a retry of the
        background task after a partial finalization doesn't double-add
        file rows.
        """
        dataset = await ReferenceDataService.lock_for_publication(session, reference_id)
        if dataset is None:
            logger.info("Reference import %s: dataset gone before finalize, abandoning", reference_id)
            return cast(ReferenceDataset, None)
        if dataset.status != "uploading":
            logger.info(
                "Reference import %s: dataset already in status %s; skipping finalize",
                reference_id,
                dataset.status,
            )
            return dataset

        from app.services.file_type_utils import detect_reference_file_type
        from app.services.upload_sessions import ChecksumPending

        unverified = [f.filename for f in result.files if not f.md5]
        if unverified:
            # A dataset is saved only with the MD5 of every stored file (shared checksum contract).
            raise ChecksumPending(
                f"bioAF is still checking the stored reference files ({', '.join(unverified)}). Nothing is saved yet."
            )

        manifest: dict[str, str] = {}
        total_size = 0
        for f in result.files:
            session.add(
                ReferenceDatasetFile(
                    reference_dataset_id=dataset.id,
                    filename=f.filename,
                    storage_uri=f.gcs_uri,
                    size_bytes=f.size_bytes,
                    md5_checksum=f.md5,
                    file_type=detect_reference_file_type(f.filename),
                )
            )
            if f.md5:
                manifest[f.filename] = f.md5
            total_size += f.size_bytes

        dataset.md5_manifest_json = manifest
        dataset.total_size_bytes = total_size
        dataset.file_count = len(result.files)
        dataset.status = "pending_approval" if dataset.scope == "public" else "active"

        progress = await session.get(ReferenceImportProgress, reference_id)
        if progress is not None:
            progress.status = "active"
            progress.progress_pct = 100
            progress.bytes_downloaded = total_size
            progress.total_bytes = total_size

        await log_action(
            session,
            user_id=dataset.uploaded_by_user_id or 0,
            entity_type="reference_dataset",
            entity_id=dataset.id,
            action="import_completed",
            details={
                "name": dataset.name,
                "version": dataset.version,
                "scope": dataset.scope,
                "file_count": dataset.file_count,
                "total_size_bytes": total_size,
                "final_status": dataset.status,
            },
        )

        await session.flush()
        return dataset
