"""What a Pipeline Run's diagnostic reads may name: its recorded Job, and files in its own location.

Every diagnostic read (system logs, the Nextflow report, Custom Pipeline reports and logs, the log
capture at completion and cancellation) goes through here, so one set of rules decides what a run
may read:

- The Job comes from the run's recorded handles under the shared recorded-identity rules
  (``connection_access.pipeline_job_identity``). Conflicting or invalid handles refuse the read
  before any provider call.
- A stored Custom Pipeline URI (``output_files_json``) is history. It is read only when it lies inside
  the run's own output location (``RunOutputLocationService.authorized_uri`` and ``uri_within``)
  and matches its role: the report file in its recorded format, or the version's configured log
  path. Anything else is refused without a storage read.
- Reads are bounded (``retained_text``) and never return part of an object.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from enum import Enum

from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.models import ObjectIdentity, StorageObjectNotFound
from app.adapters import registry
from app.adapters.storage.retained_text import RetainedOutcome, RetainedText, read_retained_text
from app.exceptions import ConnectionTargetInvalidError
from app.models.pipeline_run import PipelineRun
from app.platform.run_diagnostics_layout import valid_launch_id
from app.platform.run_output_layout import uri_within

logger = logging.getLogger("bioaf.pipeline_run_artifacts")


@dataclass(frozen=True)
class RecordedJob:
    job: str
    namespace: str | None
    run_id: int
    # The UID Kubernetes gave the Job at launch (recorded by launches from this release on).
    job_uid: str | None = None
    # This launch's own id, keying its retained diagnostics (launches from this release on).
    launch_id: str | None = None

    def adapter_identity(self) -> dict:
        """The keyword identity the compute adapter verifies the live workload and saved log against."""
        identity: dict = {"run_id": self.run_id, "namespace": self.namespace}
        if self.job_uid:
            identity["job_uid"] = self.job_uid
        if self.launch_id:
            identity["launch_id"] = self.launch_id
        return identity

    def artifact_keys(self) -> dict:
        """The keyword the compute adapter's report and progress reads need for this launch's keys."""
        return {"launch_id": self.launch_id} if self.launch_id else {}


_UID = re.compile(r"^[A-Za-z0-9-]{1,64}$")


def recorded_job(run: PipelineRun) -> RecordedJob | None:
    """The run's recorded Job, or None when it has none or its record is conflicting or invalid."""
    from app.services.connection_access import pipeline_job_identity

    try:
        job, namespace = pipeline_job_identity(run)
    except ConnectionTargetInvalidError as exc:
        logger.warning("Run %s has an unusable recorded Job identity (%s); no diagnostic is read", run.id, exc.reason)
        return None
    if job is None:
        return None
    meta = run.provider_metadata or {}
    uid = meta.get("job_uid")
    if uid is not None and (not isinstance(uid, str) or not _UID.match(uid)):
        logger.warning("Run %s has an unusable recorded Job UID; no diagnostic is read", run.id)
        return None
    launch_id = meta.get("launch_id")
    if launch_id is not None and not valid_launch_id(launch_id):
        logger.warning("Run %s has an unusable recorded launch id; no diagnostic is read", run.id)
        return None
    return RecordedJob(job=job, namespace=namespace, run_id=run.id, job_uid=uid, launch_id=launch_id)


@dataclass(frozen=True)
class ArtifactChoice:
    """Which object a Nextflow report or trace read may use for this run."""

    allowed: bool
    # The exact version this launch's capture recorded; None means "the current object" (no
    # recorded evidence, and no collision evident: owner decision, 2026-12-14).
    exact: ObjectIdentity | None = None


@dataclass(frozen=True)
class ArtifactEvidence:
    report: ArtifactChoice
    trace: ArtifactChoice


_REFUSED = ArtifactChoice(allowed=False)
_CURRENT = ArtifactChoice(allowed=True)


def _choice_from(metadata: dict, name: str, uri: str) -> ArtifactChoice:
    version = metadata.get(f"bioaf-{name}-version")
    if version is None:
        return _CURRENT  # captured before versions were recorded
    if version in ("absent", "unchecked"):
        # absent: nothing was there for this launch, so anything there now is another's.
        # unchecked: the capture could not tell, so nothing can be attributed (fail closed).
        return _REFUSED
    size = metadata.get(f"bioaf-{name}-size", "")
    if not size.isdigit():
        return _REFUSED
    return ArtifactChoice(allowed=True, exact=ObjectIdentity(uri=uri, size_bytes=int(size), version=version))


async def resolved_artifact_evidence(session: AsyncSession, run: PipelineRun, job: RecordedJob) -> ArtifactEvidence:
    """``artifact_evidence`` with "the current object" pinned to its version now.

    Used once for a terminal transition, so progress and File registration refer to the same
    report and trace version (third review, finding 3). A missing object is nothing to use; a
    lookup that cannot answer refuses.
    """
    evidence = await artifact_evidence(session, run, job)
    storage = registry.get_storage_adapter()

    async def pin(choice: ArtifactChoice, key: str) -> ArtifactChoice:
        if not choice.allowed or choice.exact is not None:
            return choice
        from app.platform.platform_config_service import PlatformConfigService
        from app.platform.run_diagnostics_layout import raw_bucket_from_config

        raw_bucket = raw_bucket_from_config(await PlatformConfigService.get_many(session, ["raw_bucket_name"]))
        if raw_bucket is None:
            return choice  # no retained store to pin against: reads behave as before
        try:
            identity = await storage.object_identity(storage.build_uri(raw_bucket, key))
        except StorageObjectNotFound:
            return _REFUSED
        except Exception as exc:
            logger.warning("Run %s diagnostic version not pinned (error_type=%s); refused", run.id, type(exc).__name__)
            return _REFUSED
        return ArtifactChoice(allowed=True, exact=identity)

    from app.platform.run_diagnostics_layout import report_key, trace_key

    return ArtifactEvidence(
        report=await pin(evidence.report, report_key(job.job, job.launch_id)),
        trace=await pin(evidence.trace, trace_key(job.job, job.launch_id)),
    )


@dataclass(frozen=True)
class ReportSource:
    """Where the run page reads a Nextflow report from, given the run's report File (if any)."""

    show: bool
    # A live report File that moved: read its current location like any File read.
    moved_uri: str | None = None


async def report_source(
    session: AsyncSession, run: PipelineRun, job: RecordedJob, choice: ArtifactChoice
) -> ReportSource:
    """The run page follows the run's report File, and never shows an archived version.

    - A report File deleted through bioAF (deleted or storage deleted, matched by its durable source
      identity in this run and Organization) empties the run report, as the File routes answer 404.
    - A live report File that moved is read from where its bytes are now.
    - Otherwise the run's own key is read; a recorded exact version only while it is still the
      current object there (the GCP behavior read the current object), never an older version
      after the current one is gone (fifth review, finding 1).
    """
    from sqlalchemy import or_, select

    from app.models.file import File
    from app.platform.platform_config_service import PlatformConfigService
    from app.platform.run_diagnostics_layout import raw_bucket_from_config, report_key

    if not choice.allowed:
        return ReportSource(show=False)
    raw_bucket = raw_bucket_from_config(await PlatformConfigService.get_many(session, ["raw_bucket_name"]))
    if raw_bucket is None:
        return ReportSource(show=True)
    storage = registry.get_storage_adapter()
    raw_uri = storage.build_uri(raw_bucket, report_key(job.job, job.launch_id))
    files = (
        (
            await session.execute(
                select(File).where(
                    File.organization_id == run.organization_id,
                    File.source_pipeline_run_id == run.id,
                    File.artifact_type == "pipeline_report",
                    or_(File.source_storage_uri == raw_uri, File.storage_uri == raw_uri),
                )
            )
        )
        .scalars()
        .all()
    )
    live = [f for f in files if f.deleted_at is None and not f.storage_deleted]
    if files and not live:
        return ReportSource(show=False)
    moved = next((f.storage_uri for f in live if f.storage_uri and f.storage_uri != raw_uri), None)
    if moved is not None:
        return ReportSource(show=True, moved_uri=moved)
    if choice.exact is not None:
        try:
            current = await storage.object_identity(raw_uri)
        except StorageObjectNotFound:
            return ReportSource(show=False)
        except Exception as exc:
            logger.warning("Run %s report not checked (error_type=%s); not shown", run.id, type(exc).__name__)
            return ReportSource(show=False)
        if current.version != choice.exact.version:
            return ReportSource(show=False)
    return ReportSource(show=True)


def polling_identity(run: PipelineRun) -> dict:
    """The identity a run whose recorded Job fields disagree is still polled under: its own id, its
    recorded namespace when that is unambiguous, and its recorded UID when it is well formed."""
    identity: dict = {"run_id": run.id}
    uid = (run.provider_metadata or {}).get("job_uid")
    if isinstance(uid, str) and _UID.match(uid):
        identity["job_uid"] = uid
    from app.services.connection_access import recorded_namespace

    try:
        namespace = recorded_namespace(run)
    except ConnectionTargetInvalidError:
        namespace = None
    if namespace:
        identity["namespace"] = namespace
    return identity


async def artifact_evidence(session: AsyncSession, run: PipelineRun, job: RecordedJob) -> ArtifactEvidence:
    """What the run's Nextflow report and trace reads (and their registration) may use.

    Nextflow writes them under the Job name alone. The capture at the end of this launch records the
    exact versions it saw in the saved log's metadata; when that record exists, exactly those
    versions are used (``absent`` means none is this run's). Without a record, the current objects
    are used unless a collision is evident: another run records the same Job name, or the saved log
    at that name belongs to another launch. A lookup that cannot answer refuses (fail closed). The
    evidence is durable (database and storage), so the decision holds after a restart.
    """
    from sqlalchemy import func, or_, select

    from app.platform.platform_config_service import PlatformConfigService
    from app.platform.run_diagnostics_layout import (
        pipeline_log_key,
        raw_bucket_from_config,
        report_key,
        saved_log_belongs,
        trace_key,
    )

    refused = ArtifactEvidence(_REFUSED, _REFUSED)
    # A launch with its own launch id has keys no other launch can share, so another run recording
    # the same Job name is no collision for it; older launches keep the name-based check.
    others = (
        None
        if job.launch_id
        else await session.execute(
            select(func.count())
            .select_from(PipelineRun)
            .where(
                PipelineRun.id != run.id,
                or_(
                    PipelineRun.compute_job_ref == job.job,
                    PipelineRun.k8s_job_name == job.job,
                    PipelineRun.provider_metadata["job_name"].astext == job.job,
                ),
            )
        )
    )
    if others is not None and others.scalar_one():
        logger.warning(
            "Job name %s is recorded by another run as well as run %s; report and trace refused", job.job, run.id
        )
        return refused

    raw_bucket = raw_bucket_from_config(await PlatformConfigService.get_many(session, ["raw_bucket_name"]))
    if raw_bucket is None:
        return ArtifactEvidence(_CURRENT, _CURRENT)
    storage = registry.get_storage_adapter()
    saved_log_uri = storage.build_uri(raw_bucket, pipeline_log_key(job.job, job.launch_id))
    try:
        observed = await storage.inspect_object(saved_log_uri)
    except StorageObjectNotFound:
        return ArtifactEvidence(_CURRENT, _CURRENT)
    except Exception as exc:
        # Unknown is not "no collision": a lookup that cannot answer refuses, so a transient error
        # never permits a read that would otherwise be refused (follow-up review finding 1).
        logger.warning(
            "Saved log owner for run %s could not be checked (error_type=%s); report and trace refused",
            run.id,
            type(exc).__name__,
        )
        return refused
    metadata = dict(observed.metadata or {})
    if not saved_log_belongs(metadata, run.id, job.job_uid):
        logger.warning("Job name %s was used by another launch than run %s; report and trace refused", job.job, run.id)
        return refused
    return ArtifactEvidence(
        report=_choice_from(metadata, "report", storage.build_uri(raw_bucket, report_key(job.job, job.launch_id))),
        trace=_choice_from(metadata, "trace", storage.build_uri(raw_bucket, trace_key(job.job, job.launch_id))),
    )


class ArtifactRole(str, Enum):
    REPORT = "report"
    LOG = "log"


# The run report's place relative to the outputs root (docs/guides/custom-pipelines.md).
REPORT_RELATIVE = {"html": "report/report.html", "md": "report/report.md"}


def custom_log_relative(log_file_path: str | None) -> str | None:
    """The configured log path relative to the outputs root (``/outputs/logs/x.log`` -> ``logs/x.log``)."""
    relative = log_file_path or ""
    if relative.startswith("/outputs/"):
        relative = relative[len("/outputs/") :]
    relative = relative.lstrip("/")
    return relative or None


def relative_key(storage, uri: str | None, outdir: str) -> str | None:
    """``uri``'s key relative to the run's output directory, or None when it is not inside it."""
    if not uri_within(storage, uri, outdir):
        return None
    _, key = storage.parse_uri(uri)
    _, directory = storage.parse_uri(outdir)
    return key[len(directory.rstrip("/")) + 1 :]


def _role_matches(run: PipelineRun, relative: str, role: ArtifactRole, report_format: str | None) -> bool:
    """The whole relative path must be the role's own: a lookalike nested path is not it."""
    if role is ArtifactRole.REPORT:
        return relative == REPORT_RELATIVE["md" if report_format == "md" else "html"]
    version = run.custom_pipeline_version
    expected = custom_log_relative(version.log_file_path if version else None)
    return expected is not None and relative == expected


async def authorized_artifact_uri(
    session: AsyncSession, run: PipelineRun, uri: str | None, role: ArtifactRole, *, report_format: str | None = None
) -> str | None:
    """``uri`` when it is this run's own artifact in ``role``; otherwise None (and nothing is read)."""
    from app.services.run_output_location_service import RunOutputLocationService

    if not uri:
        return None
    storage = registry.get_storage_adapter()
    try:
        outdir = await RunOutputLocationService.authorized_uri(session, run, storage)
    except Exception as exc:
        logger.warning(
            "Run %s output location not authorized (error_type=%s); nothing is read", run.id, type(exc).__name__
        )
        return None
    relative = relative_key(storage, uri, outdir)
    if relative is None or not _role_matches(run, relative, role, report_format):
        logger.warning("Run %s %s reference is outside its own output location or role; refused", run.id, role.value)
        return None
    return uri


async def read_custom_artifact(
    session: AsyncSession, run: PipelineRun, uri: str | None, role: ArtifactRole, *, report_format: str | None = None
) -> RetainedText:
    """The run's own Custom Pipeline report or log, bounded; refused references are UNAVAILABLE."""
    authorized = await authorized_artifact_uri(session, run, uri, role, report_format=report_format)
    if authorized is None:
        return RetainedText(RetainedOutcome.UNAVAILABLE)
    return await read_retained_text(registry.get_storage_adapter(), authorized)
