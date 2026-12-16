"""Remove a cancelled or failed Pipeline Run's leftover task pods, durably and only that launch's.

Deleting a run's head Job does not remove the task pods Nextflow created, and a Pending task pod left
behind starts a pipelines node whenever capacity opens. One decision says when a run needs this
(``request``): a cancelled or failed run with a recorded Job and launch ID. Its state is a private row
(``PipelineTaskCleanup``), never part of the run's API response, and a writer holding an older copy of
the run cannot erase it.

Order of work, each step durable before the next irreversible one:

1. The owner of the transition records the cleanup (and, for a cancellation, the cancellation itself)
   and commits, then stops the Job. An interruption after the Job is deleted therefore leaves a
   cancelled run with pending cleanup, which the monitor finishes; nothing terminal is replayed.
2. Each pass first reads how the tasks ended and commits that evidence. A pass whose evidence read
   failed deletes nothing. The adapter keeps any terminated pod whose termination was not recorded.
3. The adapter deletes, bounded per pass, and answers CLEAR only with proof the launch's Job can create
   no more tasks. A Job that should have been stopped and still runs is stopped again under the run's
   recorded identity.

The monitor retries pending cleanups oldest attempt first, a bounded batch per pass, each committed on
its own. After ``TASK_CLEANUP_GIVE_UP_SECONDS`` a cleanup stops and the log names what to delete; a
backend that cannot clean up here (simulated compute) keeps the work pending and is never escalated.
A run without a launch ID is never cleaned by its run ID alone (owner decision, 2026-12-16).
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timezone

from sqlalchemy import nulls_first, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.registry import get_compute_adapter
from app.adapters.task_cleanup import TaskCleanupOutcome, TaskCleanupResult
from app.models.pipeline_run import PipelineRun
from app.models.pipeline_task_cleanup import PipelineTaskCleanup
from app.services.pipeline_run_artifacts import RecordedJob, recorded_job

logger = logging.getLogger("bioaf.pipeline_task_cleanup")

TASK_CLEANUP_GIVE_UP_SECONDS = 24 * 3600
# Runs retried per monitor pass, oldest attempt first, and the time one pass may spend on them.
TASK_CLEANUP_BATCH = 50
TASK_CLEANUP_PASS_SECONDS = 60.0
# Deletes per attempt, and the time one attempt may spend on them.
MAX_DELETES_PER_ATTEMPT = 50
ATTEMPT_DEADLINE_SECONDS = 20.0
_CLEANED_STATES = ("cancelled", "failed")


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def request(session: AsyncSession, run: PipelineRun, *, stop_job: bool) -> bool:
    """Record that a cancelled or failed run's task pods must be removed. True when one is recorded.

    Only for a run with a recorded Job and launch ID; the others are logged for the operator. Recording
    twice keeps the first record. The caller commits (before any irreversible cluster action).
    """
    if run.status not in _CLEANED_STATES or not run.compute_job_ref:
        return False
    if await session.get(PipelineTaskCleanup, run.id) is not None:
        return True
    job = recorded_job(run)
    if job is None:
        logger.warning(
            "Run %d: its recorded Job is ambiguous, so its task pods are not cleaned up automatically. "
            "Delete any it left by hand after checking their bioaf.io/run-id label.",
            run.id,
        )
        return False
    if not job.launch_id:
        logger.warning(
            "Run %d was launched before launch IDs, so its task pods are not cleaned up automatically. "
            "Delete any it left in its pipeline namespace%s by hand after checking their bioaf.io/run-id label.",
            run.id,
            f" ({job.namespace})" if job.namespace else "",
        )
        return False
    session.add(PipelineTaskCleanup(run_id=run.id, state="pending", stop_job=stop_job, requested_at=_now()))
    return True


async def attempt(
    session: AsyncSession, run_id: int, compute_adapter=None, *, deadline_seconds: float | None = None
) -> str | None:
    """One cleanup pass for a run, committed. Returns its state afterwards. Never raises."""
    try:
        return await _attempt(session, run_id, compute_adapter, deadline_seconds)
    except Exception as exc:
        await session.rollback()
        logger.warning("Task cleanup for run %d did not run (error_type=%s)", run_id, type(exc).__name__)
        return None


async def _pending(session: AsyncSession, run_id: int) -> PipelineTaskCleanup | None:
    cleanup = await session.get(PipelineTaskCleanup, run_id, with_for_update=True, populate_existing=True)
    return cleanup if cleanup is not None and cleanup.state == "pending" else None


async def _attempt(session: AsyncSession, run_id: int, compute_adapter, deadline_seconds: float | None) -> str | None:
    cleanup = await _pending(session, run_id)
    if cleanup is None:
        await session.commit()
        return None
    compute_adapter = compute_adapter or get_compute_adapter()
    if _supported(compute_adapter) is not True:
        # Kept for a backend that can do it; not an attempt, never escalated.
        await session.commit()
        return "pending"
    run = await session.get(PipelineRun, run_id, populate_existing=True)
    job = recorded_job(run) if run is not None else None
    if run is None or job is None or not job.launch_id:
        _record(cleanup, run_id, "unusable", None, job)
        await session.commit()
        return cleanup.state

    # 1. Evidence: how the tasks ended, committed before any pod is deleted.
    terminations = await _read_terminations(compute_adapter, run, job)
    if terminations is None:
        _record(cleanup, run_id, TaskCleanupOutcome.UNKNOWN.value, None, job)
        await session.commit()
        return cleanup.state
    from app.services.pipeline_monitor_service import merge_task_terminations

    merge_task_terminations(run, terminations)
    await session.commit()
    recorded = frozenset(str(t.get("pod")) for t in terminations if t.get("pod"))

    # 2. Delete, bounded, with proof of the end.
    result = await _clean(compute_adapter, run, job, recorded, deadline_seconds)
    cleanup = await _pending(session, run_id)
    if cleanup is None:
        await session.commit()
        return None

    # 3. A Job that had to be stopped and still runs is stopped again, under the run's identity.
    if result is not None and result.job_running and cleanup.stop_job:
        await _stop_again(run, job, compute_adapter)
    _record(cleanup, run_id, result.outcome.value if result else TaskCleanupOutcome.UNKNOWN.value, result, job)
    await session.commit()
    return cleanup.state


def _supported(compute_adapter) -> bool | None:
    check = getattr(compute_adapter, "task_cleanup_supported", None)
    if not callable(check):
        return None
    try:
        return check()
    except Exception:
        return None


async def _read_terminations(compute_adapter, run: PipelineRun, job: RecordedJob) -> list | None:
    try:
        found = await compute_adapter.get_task_terminations(run.id, job.namespace or "", launch_id=job.launch_id)
    except Exception as exc:
        logger.warning("Task evidence for run %d could not be read (error_type=%s)", run.id, type(exc).__name__)
        return None
    return found if isinstance(found, list) else None


async def _clean(
    compute_adapter, run: PipelineRun, job: RecordedJob, recorded: frozenset[str], deadline_seconds: float | None
) -> TaskCleanupResult | None:
    try:
        result = await compute_adapter.clean_up_task_pods(
            run.id,
            namespace=job.namespace,
            launch_id=job.launch_id,
            job_id=job.job,
            job_uid=job.job_uid,
            evidence_recorded=recorded,
            max_deletes=MAX_DELETES_PER_ATTEMPT,
            deadline_seconds=ATTEMPT_DEADLINE_SECONDS if deadline_seconds is None else deadline_seconds,
        )
    except Exception as exc:
        logger.warning("Task cleanup for run %d failed (error_type=%s)", run.id, type(exc).__name__)
        return None
    return result if isinstance(result, TaskCleanupResult) else None


async def _stop_again(run: PipelineRun, job: RecordedJob, compute_adapter) -> None:
    from app.services.pipeline_log_capture import capture_run_log

    await capture_run_log(run, compute_adapter)
    try:
        await compute_adapter.cancel_job(job.job, **job.adapter_identity())
        logger.info("Run %d: its Job was still running and was stopped again", run.id)
    except Exception as exc:
        logger.warning("Run %d: its Job could not be stopped (error_type=%s)", run.id, type(exc).__name__)


def _record(
    cleanup: PipelineTaskCleanup,
    run_id: int,
    outcome: str,
    result: TaskCleanupResult | None,
    job: RecordedJob | None,
) -> None:
    now = _now()
    cleanup.attempts = (cleanup.attempts or 0) + 1
    cleanup.last_attempt_at = now
    cleanup.last_outcome = outcome
    if outcome == TaskCleanupOutcome.CLEAR.value:
        cleanup.state, cleanup.finished_at = "done", now
        logger.info("Run %d: no task pods are left (after %d passes)", run_id, cleanup.attempts)
        return
    requested = cleanup.requested_at
    if requested.tzinfo is None:
        requested = requested.replace(tzinfo=timezone.utc)
    if (now - requested).total_seconds() < TASK_CLEANUP_GIVE_UP_SECONDS:
        return
    cleanup.state, cleanup.finished_at = "abandoned", now
    namespace = (result.namespace if result else None) or (job.namespace if job else None)
    logger.warning(
        "Run %d: its task pods were not all removed within %d hours; cleanup stopped. Delete the pods "
        "labelled bioaf.io/run-id=%d,bioaf.io/launch-id=%s in %s by hand.",
        run_id,
        TASK_CLEANUP_GIVE_UP_SECONDS // 3600,
        run_id,
        (job.launch_id if job else None) or "<its launch ID>",
        f"namespace {namespace}" if namespace else "its pipeline namespace",
    )


async def sweep(session: AsyncSession, compute_adapter=None) -> int:
    """Retry pending cleanups, least recently attempted first, bounded in count and time."""
    run_ids = list(
        (
            await session.execute(
                select(PipelineTaskCleanup.run_id)
                .where(PipelineTaskCleanup.state == "pending")
                .order_by(nulls_first(PipelineTaskCleanup.last_attempt_at.asc()), PipelineTaskCleanup.requested_at)
                .limit(TASK_CLEANUP_BATCH)
            )
        ).scalars()
    )
    await session.commit()
    ends = time.monotonic() + TASK_CLEANUP_PASS_SECONDS
    attempted = 0
    for run_id in run_ids:
        remaining = ends - time.monotonic()
        if remaining <= 0:
            break
        await attempt(session, run_id, compute_adapter, deadline_seconds=min(ATTEMPT_DEADLINE_SECONDS, remaining))
        attempted += 1
    return attempted
