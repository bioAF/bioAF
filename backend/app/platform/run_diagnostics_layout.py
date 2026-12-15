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
