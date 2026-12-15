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
from dataclasses import dataclass
from enum import Enum

from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.registry import get_storage_adapter
from app.adapters.storage.retained_text import RetainedOutcome, RetainedText, read_retained_text
from app.exceptions import ConnectionTargetInvalidError
from app.models.pipeline_run import PipelineRun
from app.platform.run_output_layout import uri_within

logger = logging.getLogger("bioaf.pipeline_run_artifacts")


@dataclass(frozen=True)
class RecordedJob:
    job: str
    namespace: str | None
    run_id: int

    def adapter_identity(self) -> dict:
        """The keyword identity the compute adapter verifies the live workload against."""
        return {"run_id": self.run_id, "namespace": self.namespace}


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
    return RecordedJob(job=job, namespace=namespace, run_id=run.id)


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
    storage = get_storage_adapter()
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
    return await read_retained_text(get_storage_adapter(), authorized)
