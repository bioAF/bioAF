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

import asyncio
import logging
import time
from datetime import datetime, timedelta, timezone

from sqlalchemy import nulls_first, or_, select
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
# The share of an attempt kept for checking (and stopping) the Job before anything else.
STOP_BUDGET_SECONDS = 8.0
# Added to an attempt's deadline for its lease (commits and the last step after the deadline).
LEASE_MARGIN_SECONDS = 10.0
_CLEANED_STATES = ("cancelled", "failed")


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def request(session: AsyncSession, run: PipelineRun, *, stop_job: bool, completion_pending: bool = False) -> bool:
    """Record that a cancelled or failed run's task pods must be removed. True when one is recorded.

    Only for a run with a recorded Job and launch ID; the others are logged for the operator.
    ``completion_pending`` also records that the failure's completion work is still owed (it is done
    by whoever clears it, exactly once). Recording twice keeps the first record. The caller commits
    (before any irreversible cluster action).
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
    session.add(
        PipelineTaskCleanup(
            run_id=run.id,
            state="pending",
            stop_job=stop_job,
            completion_pending=completion_pending,
            # A Job someone had to stop may run until a check proves otherwise.
            job_may_run=stop_job,
            requested_at=_now(),
        )
    )
    return True


async def claim_completion(session: AsyncSession, run_id: int) -> bool:
    """Take the owed completion work for this transaction, or learn another owner already did it.

    Locks the record until the caller commits, so the failure's own owner and a recovery pass in
    another worker never both do it. A run without a record (launched before launch IDs) has no
    tracking: its single owner proceeds.
    """
    cleanup = await session.get(PipelineTaskCleanup, run_id, with_for_update=True, populate_existing=True)
    return cleanup is None or cleanup.completion_pending


async def completion_done(session: AsyncSession, run_id: int) -> None:
    """Clear owed completion work, in the transaction that did it."""
    cleanup = await session.get(PipelineTaskCleanup, run_id)
    if cleanup is not None and cleanup.completion_pending:
        cleanup.completion_pending = False


async def attempt(
    session: AsyncSession, run_id: int, compute_adapter=None, *, deadline_seconds: float | None = None
) -> str | None:
    """One pass for a run, committed: owed completion work, then a bounded cleanup (or, once
    abandoned, a check that nothing of the launch is left). Never raises."""
    budget = ATTEMPT_DEADLINE_SECONDS if deadline_seconds is None else deadline_seconds
    deadline = time.monotonic() + max(0.0, budget)
    try:
        await _complete_if_owed(session, run_id)
    except Exception as exc:
        await session.rollback()
        logger.warning("Completion work for run %d did not run (error_type=%s)", run_id, type(exc).__name__)
    try:
        await _verify_abandoned(session, run_id, compute_adapter, deadline)
    except Exception as exc:
        await session.rollback()
        logger.warning("The check of abandoned run %d did not run (error_type=%s)", run_id, type(exc).__name__)
    try:
        return await _attempt(session, run_id, compute_adapter, deadline)
    except Exception as exc:
        await session.rollback()
        logger.warning("Task cleanup for run %d did not run (error_type=%s)", run_id, type(exc).__name__)
        return None


async def _complete_if_owed(session: AsyncSession, run_id: int) -> None:
    """Finish a failure whose completion work was interrupted (experiment, outputs, audit,
    notification), exactly once: the work and clearing the flag commit together. A record another
    worker holds is skipped, not waited for."""
    cleanup = await session.get(
        PipelineTaskCleanup, run_id, with_for_update={"skip_locked": True}, populate_existing=True
    )
    if cleanup is None or not cleanup.completion_pending:
        await session.commit()
        return
    from sqlalchemy.orm import selectinload

    from app.services.pipeline_monitor_service import PipelineMonitorService

    run = (
        await session.execute(
            select(PipelineRun)
            .options(selectinload(PipelineRun.processes))
            .where(PipelineRun.id == run_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if run is None or run.status != "failed":
        cleanup.completion_pending = False
        await session.commit()
        return
    await PipelineMonitorService._handle_completion(session, run, log_captured=True)
    cleanup.completion_pending = False
    await session.commit()
    logger.info("Run %d: its interrupted failure handling was finished", run_id)


def _leased(cleanup: PipelineTaskCleanup, now: datetime) -> bool:
    lease = cleanup.lease_until
    return lease is not None and (lease if lease.tzinfo else lease.replace(tzinfo=timezone.utc)) > now


async def _take(session: AsyncSession, run_id: int, state: str, compute_adapter, deadline: float):
    """Lease a record in ``state`` for this attempt, committed before any cluster call.

    A record another worker holds (row locked, or leased until a later time) is skipped at once, so a
    worker busy with slow cluster calls never holds up others. Returns (record, outcome): the record
    when leased, else None and what to report.
    """
    cleanup = await session.get(
        PipelineTaskCleanup, run_id, with_for_update={"skip_locked": True}, populate_existing=True
    )
    if cleanup is None or cleanup.state != state:
        await session.commit()
        return None, (cleanup.state if cleanup is not None else None)
    if _supported(compute_adapter) is not True:
        # Kept for a backend that can do it; not an attempt, never escalated.
        await session.commit()
        return None, cleanup.state
    now = _now()
    if _leased(cleanup, now):
        await session.commit()
        return None, cleanup.state
    cleanup.lease_until = now + timedelta(seconds=max(0.0, _left(deadline)) + LEASE_MARGIN_SECONDS)
    await session.commit()
    return cleanup, cleanup.state


async def _locked(session: AsyncSession, run_id: int, state: str) -> PipelineTaskCleanup | None:
    """The record, locked briefly to write this attempt's results (only while still in ``state``)."""
    cleanup = await session.get(PipelineTaskCleanup, run_id, with_for_update=True, populate_existing=True)
    return cleanup if cleanup is not None and cleanup.state == state else None


async def _verify_abandoned(session: AsyncSession, run_id: int, compute_adapter, deadline: float) -> None:
    """After the 24-hour handoff, keep checking the launch without deleting anything: its Job is
    stopped again if it had to be and still runs, and the record is resolved (``done``) only when the
    Job has ended and no task pod of the launch remains. Until then it stays visible, and a downgrade
    refuses."""
    compute_adapter = compute_adapter or get_compute_adapter()
    cleanup, _ = await _take(session, run_id, "abandoned", compute_adapter, deadline)
    if cleanup is None:
        return
    run = await session.get(PipelineRun, run_id, populate_existing=True)
    job = recorded_job(run) if run is not None else None
    stop_job = cleanup.stop_job
    await session.commit()
    job_state = result = None
    if run is not None and job is not None and job.launch_id:
        job_state = await _stop_if_running(compute_adapter, run, job, stop_job, deadline)
        result = await _clean(compute_adapter, run, job, frozenset(), False, 0, deadline)
    cleanup = await _locked(session, run_id, "abandoned")
    if cleanup is None:
        await session.commit()
        return
    cleanup.lease_until = None
    cleanup.last_attempt_at = _now()
    if result is not None and result.job_running is not None:
        cleanup.job_may_run = result.job_running
    elif job_state is not None:
        cleanup.job_may_run = job_state
    if result is not None and result.outcome is TaskCleanupOutcome.CLEAR:
        cleanup.state, cleanup.finished_at, cleanup.job_may_run = "done", _now(), False
        logger.info("Run %d: after cleanup stopped, nothing of its launch is left", run_id)
    await session.commit()


async def _stop_if_running(compute_adapter, run: PipelineRun, job: RecordedJob, stop_job: bool, deadline: float):
    """Check the launch's Job alone (never through the pod lists) and stop it again if it had to be
    stopped and still runs. Returns what the check found: True, False, or None (unknown)."""
    seconds = min(STOP_BUDGET_SECONDS, _left(deadline))
    if seconds <= 0:
        return None
    try:
        running = await asyncio.wait_for(
            compute_adapter.launch_job_running(run.id, namespace=job.namespace, job_id=job.job, job_uid=job.job_uid),
            timeout=seconds,
        )
    except Exception as exc:
        logger.warning("The Job of run %d could not be checked (error_type=%s)", run.id, type(exc).__name__)
        return None
    if running is True and stop_job:
        await _stop_again(run, job, compute_adapter, max(0.1, min(STOP_BUDGET_SECONDS, _left(deadline))))
    return running if isinstance(running, bool) else None


def _left(deadline: float) -> float:
    return deadline - time.monotonic()


async def _attempt(session: AsyncSession, run_id: int, compute_adapter, deadline: float) -> str | None:
    compute_adapter = compute_adapter or get_compute_adapter()
    cleanup, outcome_state = await _take(session, run_id, "pending", compute_adapter, deadline)
    if cleanup is None:
        return outcome_state
    run = await session.get(PipelineRun, run_id, populate_existing=True)
    job = recorded_job(run) if run is not None else None
    if run is None or job is None or not job.launch_id:
        cleanup = await _locked(session, run_id, "pending")
        if cleanup is not None:
            _record(cleanup, run_id, "unusable", None, job)
        await session.commit()
        return cleanup.state if cleanup is not None else None
    stop_job = cleanup.stop_job
    await session.commit()

    # 1. The Job first, on its own read and with its own share of the time: a Job that had to be
    #    stopped and still runs is stopped again, whatever the pod lists or the evidence read do.
    #    No database lock is held during cluster calls; the lease keeps other workers away.
    job_state = await _stop_if_running(compute_adapter, run, job, stop_job, deadline)

    # 2. Evidence: how the tasks ended, committed before any pod is deleted. On the run as before
    #    (the most recent 50) and privately in full, by exact pod UID and container. Without it this
    #    pass deletes no task pod.
    terminations = await _read_terminations(compute_adapter, run, job, _left(deadline))
    cleanup = await _locked(session, run_id, "pending")
    if cleanup is None:
        await session.commit()
        return None
    run = await session.get(PipelineRun, run_id, populate_existing=True)
    if job_state is not None:
        cleanup.job_may_run = job_state
    if terminations is not None and run is not None:
        from app.services.pipeline_monitor_service import merge_task_terminations

        merge_task_terminations(run, terminations)
        records = dict(cleanup.evidence or {})
        for t in terminations:
            if t.get("pod_uid") and t.get("container"):
                records.setdefault(f"{t['pod_uid']}/{t['container']}", {k: v for k, v in t.items() if k != "pod_uid"})
        cleanup.evidence = records
    evidence = frozenset(cleanup.evidence or {})
    starting_at = cleanup.attempts or 0
    await session.commit()

    # 3. Delete (only with evidence), bounded, with proof of the end.
    assert run is not None
    result = await _clean(compute_adapter, run, job, evidence, terminations is not None, starting_at, deadline)
    cleanup = await _locked(session, run_id, "pending")
    if cleanup is None:
        await session.commit()
        return None

    outcome = result.outcome.value if result else TaskCleanupOutcome.UNKNOWN.value
    if terminations is None and outcome == TaskCleanupOutcome.PENDING.value:
        outcome = TaskCleanupOutcome.UNKNOWN.value
    if result is not None and result.job_running is not None:
        cleanup.job_may_run = result.job_running
    elif job_state is None:
        cleanup.job_may_run = True
    _record(cleanup, run_id, outcome, result, job)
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


def _scope(job: RecordedJob) -> dict:
    """The launch's namespace when recorded; otherwise the adapter applies its own default."""
    return {"namespace": job.namespace} if job.namespace else {}


async def _read_terminations(compute_adapter, run: PipelineRun, job: RecordedJob, seconds: float) -> list | None:
    if seconds <= 0:
        return None
    try:
        found = await asyncio.wait_for(
            compute_adapter.get_task_terminations(run.id, launch_id=job.launch_id, **_scope(job)), timeout=seconds
        )
    except Exception as exc:
        logger.warning("Task evidence for run %d could not be read (error_type=%s)", run.id, type(exc).__name__)
        return None
    return found if isinstance(found, list) else None


async def _clean(
    compute_adapter,
    run: PipelineRun,
    job: RecordedJob,
    evidence: frozenset[str],
    delete_tasks: bool,
    start_at: int,
    deadline: float,
) -> TaskCleanupResult | None:
    seconds = _left(deadline)
    if seconds <= 0:
        return None
    try:
        result = await asyncio.wait_for(
            compute_adapter.clean_up_task_pods(
                run.id,
                namespace=job.namespace,
                launch_id=job.launch_id,
                job_id=job.job,
                job_uid=job.job_uid,
                evidence_recorded=evidence,
                delete_tasks=delete_tasks,
                start_at=start_at,
                max_deletes=MAX_DELETES_PER_ATTEMPT,
                deadline_seconds=seconds,
            ),
            timeout=seconds,
        )
    except Exception as exc:
        logger.warning("Task cleanup for run %d failed (error_type=%s)", run.id, type(exc).__name__)
        return None
    return result if isinstance(result, TaskCleanupResult) else None


async def _stop_again(run: PipelineRun, job: RecordedJob, compute_adapter, seconds: float) -> None:
    from app.services.pipeline_log_capture import capture_run_log

    try:
        # The log first, if time allows; the stop matters more than the log.
        await asyncio.wait_for(capture_run_log(run, compute_adapter), timeout=seconds / 2)
    except Exception:
        logger.info("Run %d: its log was not saved before the Job was stopped again", run.id)
    try:
        await asyncio.wait_for(
            compute_adapter.cancel_job(job.job, **job.adapter_identity()), timeout=max(0.1, seconds / 2)
        )
        logger.info("Run %d: its Job was still running and was stopped again", run.id)
    except Exception as exc:
        logger.warning(
            "Run %d: its Job %s may still be running and could not be stopped (error_type=%s)",
            run.id,
            job.job,
            type(exc).__name__,
        )


def _record(
    cleanup: PipelineTaskCleanup,
    run_id: int,
    outcome: str,
    result: TaskCleanupResult | None,
    job: RecordedJob | None,
) -> None:
    now = _now()
    cleanup.lease_until = None
    cleanup.attempts = (cleanup.attempts or 0) + 1
    cleanup.last_attempt_at = now
    cleanup.last_outcome = outcome
    if outcome == TaskCleanupOutcome.CLEAR.value:
        cleanup.state, cleanup.finished_at, cleanup.job_may_run = "done", now, False
        logger.info("Run %d: no task pods are left (after %d passes)", run_id, cleanup.attempts)
        return
    requested = cleanup.requested_at
    if requested.tzinfo is None:
        requested = requested.replace(tzinfo=timezone.utc)
    if (now - requested).total_seconds() < TASK_CLEANUP_GIVE_UP_SECONDS:
        return
    cleanup.state, cleanup.finished_at = "abandoned", now
    namespace = (result.namespace if result else None) or (job.namespace if job else None)
    where = f"namespace {namespace}" if namespace else "its pipeline namespace"
    logger.warning(
        "Run %d: its task pods were not all removed within %d hours; cleanup stopped. Delete the pods "
        "labelled bioaf.io/run-id=%d,bioaf.io/launch-id=%s in %s by hand.",
        run_id,
        TASK_CLEANUP_GIVE_UP_SECONDS // 3600,
        run_id,
        (job.launch_id if job else None) or "<its launch ID>",
        where,
    )
    if cleanup.job_may_run:
        logger.error(
            "Run %d: its Job %s may still be running in %s and can still start task pods and nodes. "
            "Check it and delete it by hand (kubectl delete job %s), after checking its bioaf.io/pipeline-run label.",
            run_id,
            job.job if job else "<its Job>",
            where,
            job.job if job else "<its Job>",
        )


async def sweep(session: AsyncSession, compute_adapter=None) -> int:
    """Retry pending cleanups, least recently attempted first, bounded in count and time."""
    run_ids = list(
        (
            await session.execute(
                select(PipelineTaskCleanup.run_id)
                .where(
                    or_(
                        PipelineTaskCleanup.state.in_(("pending", "abandoned")),
                        PipelineTaskCleanup.completion_pending,
                        PipelineTaskCleanup.job_may_run,
                    )
                )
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
