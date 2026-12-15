"""Where a Nextflow Job's retained diagnostics live in the RAW store.

One pure key builder, shared by the launch that tells Nextflow where to write its report and trace,
the backend capture of the head pod's log, the run page reads and File registration. It sits in
`app.platform`, beside `run_output_layout`, because adapters may not import `app.services`.

| Key | Writer |
| --- | --- |
| ``nextflow-traces/{job}/pipeline.log`` | the backend, from the head pod's ``pipeline`` container |
| ``nextflow-reports/{job}/report.html`` | Nextflow ``-with-report`` |
| ``nextflow-traces/{job}/trace.tsv`` | Nextflow ``-with-trace`` |

``job`` is the full recorded Job name, including any timestamp suffix. Keys only: minting and
parsing URIs stays the storage adapter's job.
"""

from __future__ import annotations

import re
from collections.abc import Mapping

# A DNS-1123 subdomain, as Kubernetes requires of a Job name (the same rule terminal access uses).
_JOB_NAME = re.compile(r"^[a-z0-9]([-a-z0-9.]{0,251}[a-z0-9])?$")


def _job(job: str | None) -> str:
    if not isinstance(job, str) or not _JOB_NAME.match(job) or ".." in job:
        raise ValueError("A retained diagnostic needs the run's recorded Kubernetes Job name")
    return job


def pipeline_log_key(job: str) -> str:
    return f"nextflow-traces/{_job(job)}/pipeline.log"


def report_key(job: str) -> str:
    return f"nextflow-reports/{_job(job)}/report.html"


def trace_key(job: str) -> str:
    return f"nextflow-traces/{_job(job)}/trace.tsv"


def raw_bucket_from_config(cfg: Mapping[str, str | None] | None) -> str | None:
    """The configured RAW bucket, or None when it is missing, empty or the literal ``null``.

    Unconfigured means no diagnostic destination: nothing is written or read, never a guessed
    bucket or a local path.
    """
    value = ((cfg or {}).get("raw_bucket_name") or "").strip()
    if not value or value == "null":
        return None
    return value


def saved_log_belongs(metadata: Mapping[str, str] | None, run_id: int | None, job_uid: str | None) -> bool:
    """Whether a saved head pod log, by the launch it records, is this run's.

    A run with a recorded Job UID owns only a log of that UID. A run launched before UIDs were
    recorded owns a log of its own run id, or one saved before launches were recorded at all.
    """
    meta = metadata or {}
    saved_uid = meta.get("bioaf-job-uid")
    saved_run = meta.get("bioaf-run-id")
    if job_uid:
        return saved_uid == job_uid
    if saved_uid or saved_run:
        return run_id is not None and saved_run == str(run_id)
    return True
