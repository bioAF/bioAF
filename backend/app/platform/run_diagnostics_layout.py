"""Where a Nextflow Job's retained diagnostics live in the RAW store.

One pure key builder, shared by the launch that tells Nextflow where to write its report and trace,
the backend capture of the head pod's log, the run page reads and File registration. It sits in
`app.platform`, beside `run_output_layout`, because adapters may not import `app.services`.

| Key | Writer |
| --- | --- |
| ``nextflow-traces/{job}/pipeline.log`` | the backend, from the head pod's ``pipeline`` container |
| ``nextflow-reports/{job}/report.html`` | Nextflow ``-with-report`` |
| ``nextflow-traces/{job}/trace.tsv`` | Nextflow ``-with-trace`` |

``job`` is the full recorded Job name, including any timestamp suffix. Launches from the release
that introduced launch ids add the launch's own id below it (``{job}/{launch_id}/...``), so every
launch has keys no other launch can share (owner decision, 2026-12-14). Keys only: minting and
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


# A launch id: ``uuid.uuid4().hex``, as environment build attempts use.
_LAUNCH_ID = re.compile(r"^[0-9a-f]{32}$")


def _dir(job: str, launch_id: str | None) -> str:
    """``{job}`` for launches before launch ids, ``{job}/{launch_id}`` from then on.

    Every launch since then has its own launch id, so no two launches share a key, even one that
    reuses a run number and launch second after a database restore.
    """
    if launch_id is None:
        return _job(job)
    if not isinstance(launch_id, str) or not _LAUNCH_ID.match(launch_id):
        raise ValueError("A launch id is 32 lowercase hexadecimal characters")
    return f"{_job(job)}/{launch_id}"


def pipeline_log_key(job: str, launch_id: str | None = None) -> str:
    return f"nextflow-traces/{_dir(job, launch_id)}/pipeline.log"


def report_key(job: str, launch_id: str | None = None) -> str:
    return f"nextflow-reports/{_dir(job, launch_id)}/report.html"


def trace_key(job: str, launch_id: str | None = None) -> str:
    return f"nextflow-traces/{_dir(job, launch_id)}/trace.tsv"


def valid_launch_id(value) -> bool:
    return isinstance(value, str) and bool(_LAUNCH_ID.match(value))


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
