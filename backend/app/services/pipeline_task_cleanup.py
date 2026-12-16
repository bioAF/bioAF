"""Remove a cancelled or failed Pipeline Run's leftover task pods, durably and only that launch's.

Deleting a run's head Job does not remove the task pods Nextflow created, and a Pending task pod
left behind starts a pipelines node whenever capacity opens. When a run with a recorded Job and
launch ID is cancelled or fails, ``request`` records a pending cleanup on the run
(``provider_metadata["task_cleanup"]``) and ``attempt`` runs it at once. The monitor calls
``attempt`` again on every pass until the compute adapter reports that the head pod can create no
more tasks and none of the launch's task pods are left, so tasks created during the cancellation,
partial failures and backend restarts are all covered: the state lives in the database.

- Evidence first: how the tasks ended is recorded on the run before anything is deleted.
- The adapter deletes only pods carrying the run ID and the launch's own ID, each under its UID.
  A run without a launch ID is never cleaned by its run ID alone (owner decision, 2026-12-16); its
  operator is told to check and delete by hand.
- After ``TASK_CLEANUP_GIVE_UP_SECONDS`` the cleanup stops and the log names what to delete.

States: ``pending``, ``done``, ``abandoned``.
"""

from __future__ import annotations

import inspect
import logging
from datetime import datetime, timezone

from sqlalchemy import select, true
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.registry import get_compute_adapter
from app.models.pipeline_run import PipelineRun
from app.services.pipeline_run_artifacts import recorded_job

logger = logging.getLogger("bioaf.pipeline_task_cleanup")

TASK_CLEANUP_KEY = "task_cleanup"
TASK_CLEANUP_GIVE_UP_SECONDS = 24 * 3600
# Runs whose cleanup is retried per monitor pass; the rest wait for the next pass.
TASK_CLEANUP_BATCH = 50
_CLEANED_STATES = ("cancelled", "failed")


def _namespace(job) -> str:
    from app.adapters.compute.kubernetes import DEFAULT_PIPELINE_NAMESPACE

    return job.namespace or DEFAULT_PIPELINE_NAMESPACE


def _now() -> datetime:
    return datetime.now(timezone.utc)


def request(run: PipelineRun) -> bool:
    """Record a pending task cleanup for a cancelled or failed run. True when one is now pending."""
    if run.status not in _CLEANED_STATES or not run.compute_job_ref:
        return False
    metadata = dict(run.provider_metadata or {})
    if metadata.get(TASK_CLEANUP_KEY):
        return metadata[TASK_CLEANUP_KEY].get("state") == "pending"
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
            "Delete any it left in namespace %s by hand after checking their bioaf.io/run-id label.",
            run.id,
            _namespace(job),
        )
        return False
    metadata[TASK_CLEANUP_KEY] = {"state": "pending", "since": _now().isoformat(), "attempts": 0}
    run.provider_metadata = metadata
    return True


async def attempt(session: AsyncSession, run: PipelineRun, compute_adapter=None) -> str | None:
    """One cleanup pass for ``run``; returns its state afterwards. Never raises."""
    metadata = dict(run.provider_metadata or {})
    state = dict(metadata.get(TASK_CLEANUP_KEY) or {})
    if state.get("state") != "pending":
        return state.get("state")
    job = recorded_job(run)
    if job is None or not job.launch_id:
        return "pending"
    compute_adapter = compute_adapter or get_compute_adapter()

    # How the tasks ended goes onto the run before their pods are deleted.
    from app.services.pipeline_monitor_service import PipelineMonitorService

    await PipelineMonitorService._record_task_terminations(session, run, compute_adapter)
    metadata = dict(run.provider_metadata or {})

    result = None
    try:
        pending = compute_adapter.clean_up_task_pods(
            run.id, _namespace(job), launch_id=job.launch_id, job_id=job.job, job_uid=job.job_uid
        )
        if inspect.isawaitable(pending):
            result = await pending
    except Exception as exc:
        logger.warning("Task cleanup for run %d did not run (error_type=%s)", run.id, type(exc).__name__)

    state["attempts"] = int(state.get("attempts") or 0) + 1
    if isinstance(result, dict) and result.get("found") == 0 and result.get("head_active") is False:
        state.update(state="done", finished_at=_now().isoformat())
        logger.info("Run %d: no task pods are left (after %d passes)", run.id, state["attempts"])
    elif _expired(state):
        state.update(state="abandoned", finished_at=_now().isoformat())
        logger.warning(
            "Run %d: its task pods were not all removed within %d hours; cleanup stopped. Delete the pods "
            "labelled bioaf.io/run-id=%d,bioaf.io/launch-id=%s in namespace %s by hand.",
            run.id,
            TASK_CLEANUP_GIVE_UP_SECONDS // 3600,
            run.id,
            job.launch_id,
            _namespace(job),
        )
    elif isinstance(result, dict):
        state.update(last_found=result.get("found"), last_failed=result.get("failed"))
    metadata[TASK_CLEANUP_KEY] = state
    run.provider_metadata = metadata
    return state["state"]


def _expired(state: dict) -> bool:
    try:
        since = datetime.fromisoformat(state["since"])
    except (KeyError, TypeError, ValueError):
        return False
    return (_now() - since).total_seconds() >= TASK_CLEANUP_GIVE_UP_SECONDS


async def request_and_attempt(session: AsyncSession, run: PipelineRun, compute_adapter=None) -> None:
    """Record the cleanup a cancelled or failed run needs and make its first pass. Never raises."""
    try:
        if request(run):
            await attempt(session, run, compute_adapter)
    except Exception as exc:
        logger.warning("Task cleanup for run %d was not started (error_type=%s)", run.id, type(exc).__name__)


async def pending_runs(session: AsyncSession, *, skip: set[int] | frozenset[int] = frozenset()) -> list[PipelineRun]:
    """Cancelled or failed runs whose task cleanup is still pending, oldest first, bounded.

    ``skip`` holds runs this pass already handled (their first attempt runs with the transition).
    """
    result = await session.execute(
        select(PipelineRun)
        .where(
            PipelineRun.id.not_in(skip) if skip else true(),
            PipelineRun.status.in_(_CLEANED_STATES),
            PipelineRun.provider_metadata[TASK_CLEANUP_KEY]["state"].astext == "pending",
        )
        .order_by(PipelineRun.id)
        .limit(TASK_CLEANUP_BATCH)
    )
    return list(result.scalars().all())
