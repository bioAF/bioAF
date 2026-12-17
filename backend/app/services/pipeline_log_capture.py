"""Save a Pipeline Run's head pod log once, bounded, from the owners that already end a run.

Called by the monitor's completion handling, by user cancellation (before the Job is deleted) and
by the unschedulable failure (before its cancel). The run's recorded identity is passed so the
compute adapter saves only a log it can prove is this run's.

- Admitted as a background storage write: while an administrator has paused storage writes nothing
  is saved, and a destroy in progress waits for a save already running.
- Both a False answer and an exception mean "not saved"; neither is raised to the caller, whose
  own outcome (completion effects, the cancelled status, the failure) always proceeds.
- Bounded by ``CAPTURE_TIMEOUT_SECONDS`` so a slow cluster or store cannot strand compute or delay
  cancellation indefinitely. A storage write already started keeps running in its tracked worker.

There is no retry here and no recovery of bytes that disappeared before capture. The record is a
server log line with safe identifiers, the outcome and the operator action.
"""

from __future__ import annotations

import asyncio
import logging

from app.models.pipeline_run import PipelineRun
from app.services.pipeline_run_artifacts import recorded_job

logger = logging.getLogger("bioaf.pipeline_log_capture")

# Long enough for one pod log read and one object write on a healthy installation; short enough
# that cancellation and the 30-second monitor are not held up for long.
CAPTURE_TIMEOUT_SECONDS = 60.0

_OPERATOR_ACTION = (
    "the run's live log may still be readable until its Job is cleaned up; see docs/operations/pipeline-diagnostics.md"
)


async def capture_run_log(run: PipelineRun, compute_adapter) -> bool:
    """Save the run's head pod log. True only when the intended log is retained."""
    from app.services.storage_write_admission import StorageWritesPaused, background_write

    job = recorded_job(run)
    if job is None:
        return False
    outcome = "not_saved"
    try:
        async with background_write("pipeline log"):
            saved = await asyncio.wait_for(
                compute_adapter.persist_job_logs(job.job, **job.adapter_identity()),
                timeout=CAPTURE_TIMEOUT_SECONDS,
            )
        if saved is True:
            logger.info("Pipeline log saved (run_id=%s job=%s)", run.id, job.job)
            return True
    except StorageWritesPaused:
        outcome = "storage_writes_paused"
    except asyncio.TimeoutError:
        outcome = "timed_out"
    except Exception as exc:
        outcome = f"error_type={type(exc).__name__}"
    logger.warning(
        "Pipeline log was not saved (run_id=%s job=%s outcome=%s); %s", run.id, job.job, outcome, _OPERATOR_ACTION
    )
    return False
