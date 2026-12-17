from __future__ import annotations

import logging
import math
import re
from datetime import datetime, timezone
from typing import TYPE_CHECKING

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.pipeline_process import PipelineProcess
from app.models.pipeline_run import PipelineRun
from app.services.audit_service import log_action
from app.services.run_output_location_service import RunOutputLocationService
from app.services.pipeline_log_capture import capture_run_log
from app.services import pipeline_task_cleanup
from app.services.run_transitions import claim_terminal
from app.services.pipeline_run_artifacts import (
    REPORT_RELATIVE,
    ArtifactRole,
    RecordedJob,
    custom_log_relative,
    polling_identity,
    resolved_artifact_evidence,
    artifact_evidence,
    read_custom_artifact,
    recorded_job,
    relative_key,
    report_shown,
)
from app.services.post_commit_events import defer_event
from app.services.event_types import PIPELINE_COMPLETED, PIPELINE_FAILED, PIPELINE_OOM
from app.adapters.models import ProcessInfo, StoredObject
from app.adapters.registry import get_compute_adapter, get_storage_adapter
from app.pipeline import nextflow_trace

if TYPE_CHECKING:
    from app.adapters.base import ComputeProvider

logger = logging.getLogger("bioaf.pipeline_monitor")

# How long a run's tasks may be continuously unschedulable before the run is failed.
#
# Pending is normal: a scaled-to-zero pool provisions nodes in about 90 seconds
# (observed), and Spot capacity shortfalls make the autoscaler retry across zones,
# which is slower still. Ten minutes is an order of magnitude above the healthy
# case and far below the 35 minutes run 44 spent looking alive while eleven pods
# could never be placed.
#
# Only CONTINUOUS unschedulability counts. Any pod being placed resets the clock,
# so partial progress is never mistaken for a dead run.
UNSCHEDULABLE_GRACE_SECONDS = 600


# Matches `<link rel="icon" ...>` / `<link rel='shortcut icon' ...>` regardless
# of attribute order. The Nextflow report's favicon points at nextflow.io,
# which our CSP `img-src` blocks; favicons aren't shown in srcdoc iframes
# anyway, so we strip the tag rather than weaken the CSP.
_FAVICON_LINK_RE = re.compile(
    r"<link\b[^>]*\brel\s*=\s*['\"](?:shortcut\s+)?icon['\"][^>]*/?>",
    re.IGNORECASE,
)


def _strip_external_favicon_link(html: str) -> str:
    """Remove `<link rel="icon">` tags from an HTML document."""
    return _FAVICON_LINK_RE.sub("", html)


# A srcdoc iframe inherits its base URL from the parent document, so plain
# in-page anchors like `<a href="#tasks">` resolve to `<parent_url>#tasks`
# and clicking them triggers a cross-document navigation that the parent's
# `frame-ancestors 'none'` blocks. This shim intercepts hash-only clicks in
# capture phase and does an in-iframe scrollIntoView instead. Bootstrap's
# tab anchors (data-toggle present) are left untouched so the Resources
# sub-tabs keep working.
_IFRAME_HASH_NAV_SHIM = (
    "<script>(function(){function h(e){var n=e.target;"
    "while(n&&n!==document){if(n.tagName==='A'){"
    "if(n.hasAttribute('data-toggle'))return;"
    "var u=n.getAttribute('href');"
    "if(u&&u.charAt(0)==='#'){e.preventDefault();"
    "if(u.length>1){var t=document.getElementById(u.substring(1));"
    "if(t)t.scrollIntoView();}}return;}"
    "n=n.parentNode;}}"
    "document.addEventListener('click',h,true);})();</script>"
)


def _inject_iframe_hash_nav_shim(html: str) -> str:
    """Insert the hash-nav click shim before `</body>` (or append if absent)."""
    if "</body>" in html:
        return html.replace("</body>", _IFRAME_HASH_NAV_SHIM + "</body>", 1)
    return html + _IFRAME_HASH_NAV_SHIM


def _prepare_report_for_iframe(html: str) -> str:
    """Apply all transforms needed before serving the report inside a
    srcdoc iframe: strip external favicons (CSP) and inject the hash-nav
    click shim (base URL inheritance workaround)."""
    if not html:
        return html
    return _inject_iframe_hash_nav_shim(_strip_external_favicon_link(html))


class PipelineMonitorService:
    # What a failed run keeps of its log. The budget is unchanged; where it is
    # spent is. Nextflow puts the diagnosis at the START of its error block (the
    # process that failed, its exit status, the command's own error) and
    # boilerplate at the end, so keeping the last N characters reliably kept the
    # part nobody needs. Observed on run 31 of the demo: the stored message began
    # mid-URI and named neither the process nor the exit status.
    _FAILURE_EXCERPT_LIMIT = 500
    _FAILURE_BANNER = "ERROR ~"

    @staticmethod
    def _failure_excerpt(log_content: str | None) -> str:
        """The most diagnostic slice of a failed run's log, within the budget.

        Anchored on the last error banner, because a retried process logs one per
        attempt and the final one is the failure that ended the run. A log with no
        banner is not a Nextflow error block, and its tail is still the best guess
        at what went wrong, so that behavior is left exactly as it was.
        """
        if not log_content:
            return ""
        start = log_content.rfind(PipelineMonitorService._FAILURE_BANNER)
        excerpt = log_content[start:] if start != -1 else log_content
        limit = PipelineMonitorService._FAILURE_EXCERPT_LIMIT
        if len(excerpt) <= limit:
            return excerpt
        # From the banner forward when there is one, so the head survives; from
        # the end when there is not, which is what this always did.
        return excerpt[:limit] if start != -1 else excerpt[-limit:]

    @staticmethod
    async def sync_run_statuses(session: AsyncSession) -> None:
        """Background task: sync pipeline run statuses by reading Nextflow trace files.

        Each active run is synced in its own transaction from a fresh read, and committed only while
        the run is still this pass's: active, or moved to a terminal state by this pass. A run another
        owner ended meanwhile (a user cancellation) is rolled back, so a pass that loaded it earlier
        never overwrites what that owner committed. Then pending task cleanups are retried.
        """
        from app.services.run_transitions import ACTIVE_STATES, claimed_runs

        try:
            run_ids = list(
                (
                    await session.execute(
                        select(PipelineRun.id).where(PipelineRun.status.in_(ACTIVE_STATES)).order_by(PipelineRun.id)
                    )
                ).scalars()
            )
            # Ends the read; a commit, not a rollback, so objects the caller holds stay loaded.
            await session.commit()

            for run_id in run_ids:
                try:
                    run = (
                        await session.execute(
                            select(PipelineRun)
                            .options(selectinload(PipelineRun.processes))
                            .where(PipelineRun.id == run_id)
                            .execution_options(populate_existing=True)
                        )
                    ).scalar_one_or_none()
                    if run is None or run.status not in ACTIVE_STATES:
                        await session.commit()
                        continue
                    await PipelineMonitorService._sync_single_run(session, run)
                    current = (
                        await session.execute(
                            select(PipelineRun.status).where(PipelineRun.id == run_id).with_for_update()
                        )
                    ).scalar_one_or_none()
                    if current in ACTIVE_STATES or run_id in claimed_runs(session):
                        await session.commit()
                    else:
                        logger.info("Run %d was ended by another owner during this pass; its sync is discarded", run_id)
                        await session.rollback()
                except Exception as e:
                    await session.rollback()
                    logger.warning("Failed to sync run %d (error_type=%s)", run_id, type(e).__name__)
                finally:
                    claimed_runs(session).discard(run_id)

            # Cancelled and failed runs whose leftover task pods are not all removed yet.
            await pipeline_task_cleanup.sweep(session, get_compute_adapter())
            if run_ids:
                logger.info("Pipeline monitor synced %d active runs", len(run_ids))

        except Exception as e:
            await session.rollback()
            logger.error("Pipeline monitor sync failed (error_type=%s)", type(e).__name__)

    @staticmethod
    async def _sync_single_run(session: AsyncSession, run: PipelineRun) -> None:
        """Sync a single run's status from the compute adapter.

        For backend-scheduled jobs (compute_job_ref set), uses direct status polling.
        For Nextflow runs, falls back to trace file parsing.
        """
        job_id = run.compute_job_ref or run.slurm_job_id or str(run.id)

        # K8s direct status polling
        if run.compute_job_ref:
            await PipelineMonitorService._sync_k8s_run(session, run, job_id)
            return

        # Nextflow trace-based polling (legacy path)
        try:
            compute_adapter = get_compute_adapter()
            await compute_adapter.get_job_status(job_id)
            trace_content = await compute_adapter.get_job_logs(job_id)
        except Exception:
            return

        if not trace_content.strip():
            return

        # Parse TSV
        processes = PipelineMonitorService.parse_trace_tsv(trace_content)

        # Upsert pipeline_processes
        existing_by_task_id = {p.task_id: p for p in run.processes if p.task_id}

        for proc_data in processes:
            task_id = proc_data.get("task_id", "")
            if task_id in existing_by_task_id:
                proc = existing_by_task_id[task_id]
            else:
                proc = PipelineProcess(
                    pipeline_run_id=run.id, process_name=proc_data.get("process", ""), task_id=task_id
                )
                session.add(proc)

            proc.status = PipelineMonitorService._map_nf_status(proc_data.get("status", ""))
            proc.exit_code = _safe_int(proc_data.get("exit"))
            proc.cpu_usage = _safe_float(proc_data.get("%cpu"))
            proc.memory_peak_gb = _parse_memory_gb(proc_data.get("peak_rss"))
            proc.duration_seconds = _parse_duration(proc_data.get("realtime"))
            proc.slurm_job_id = proc_data.get("native_id")

        # Compute aggregate progress
        total = len(processes)
        completed = sum(1 for p in processes if p.get("status") == "COMPLETED")
        running = sum(1 for p in processes if p.get("status") == "RUNNING")
        failed = sum(1 for p in processes if p.get("status") == "FAILED")
        cached = sum(1 for p in processes if p.get("status") == "CACHED")

        run.progress_json = {
            "total_processes": total,
            "completed": completed,
            "running": running,
            "failed": failed,
            "cached": cached,
            "percent_complete": round((completed + cached) / total * 100, 1) if total > 0 else 0,
        }

        # Detect completion
        if total > 0 and running == 0 and (completed + cached + failed) == total:
            # Only the owner that wins the transition out of running/pending acts on it.
            if not await claim_terminal(session, run, "failed" if failed > 0 else "completed"):
                return
            if failed > 0:
                run.error_message = f"{failed} process(es) failed"

            await PipelineMonitorService._handle_completion(session, run)

    @staticmethod
    async def _record_task_terminations(session: AsyncSession, run: PipelineRun, compute_adapter) -> None:
        """Persist how this run's task containers died, while the pods still exist.

        Exit 137 is SIGKILL, and OOM, disk eviction and Spot preemption all produce
        it. Nextflow only records the number, so three separate runs were diagnosed by
        inference rather than evidence: kubelet's
        `containerStatuses[].state.terminated.reason` says which it was, but it goes
        away with the pod, and run 47's own task logs were 0 bytes because the kill
        truncated them before Fusion flushed.

        Recorded onto provider_metadata rather than a new column, deduplicated by pod
        and container because the monitor polls every 30s while a failed pod lingers
        for many cycles.
        """
        try:
            scope = _task_scope(run)
            if scope is None:
                return
            terminations = await compute_adapter.get_task_terminations(run.id, **scope)
        except Exception as exc:
            logger.debug("Task terminations unavailable for run %d (error_type=%s)", run.id, type(exc).__name__)
            return
        if isinstance(terminations, list):
            merge_task_terminations(run, terminations)

    @staticmethod
    async def _fail_if_unschedulable(session: AsyncSession, run: PipelineRun, compute_adapter) -> bool:
        """Fail a run whose tasks can never be placed. Returns True if it did.

        `_k8s_get_job_status` selects pods by `job-name`, which matches only the
        Nextflow HEAD pod. The head stays healthy while its tasks sit Pending, so a
        run against a pool that cannot create nodes is indistinguishable from a
        working one. Run 44 spent 35 minutes that way and the only evidence was a
        QUOTA_EXCEEDED line in the GCE audit log.

        Three things this deliberately does NOT do:

        - It does not act on `None`, which means the cluster could not be asked. A
          monitoring failure must never fail a healthy run.
        - It does not act when any task has been placed. Partial progress is a
          working run, and Spot retries move across zones.
        - It does not act on runs whose pods carry no run-id label (launched before
          that shipped): they report zero tasks, and failing a run on evidence that
          cannot be attributed to it would be worse than the blindness it replaces.
        """
        try:
            scope = _task_scope(run)
            if scope is None:
                return False
            scheduling = await compute_adapter.get_task_scheduling(run.id, **scope)
        except Exception as exc:
            logger.debug("Task scheduling unavailable for run %d (error_type=%s)", run.id, type(exc).__name__)
            return False

        # Only a genuine answer is acted on. A backend that does not implement this,
        # or returns something else, is "unknowable", which is not "fine": acting on
        # it would let a monitoring gap fail a healthy run.
        if not isinstance(scheduling, dict):
            return False

        metadata = dict(run.provider_metadata or {})
        blocked = scheduling.get("unschedulable", 0)
        placed = scheduling.get("scheduled", 0)

        if blocked == 0 or placed > 0:
            if metadata.pop("unschedulable_since", None) is not None:
                run.provider_metadata = metadata
            return False

        since_raw = metadata.get("unschedulable_since")
        now = datetime.now(timezone.utc)
        if not since_raw:
            metadata["unschedulable_since"] = now.isoformat()
            run.provider_metadata = metadata
            return False

        try:
            since = datetime.fromisoformat(since_raw)
        except ValueError:
            metadata["unschedulable_since"] = now.isoformat()
            run.provider_metadata = metadata
            return False

        if (now - since).total_seconds() < UNSCHEDULABLE_GRACE_SECONDS:
            return False

        # A run another owner already ended (a user cancellation) is left as that owner left it.
        if not await claim_terminal(session, run, "failed"):
            return True
        run.failure_reason = scheduling.get("reason") or "resource_exhausted"
        minutes = int(UNSCHEDULABLE_GRACE_SECONDS // 60)
        detail = scheduling.get("message") or "the scheduler could not place them"
        run.error_message = f"No node could run this pipeline's tasks for over {minutes} minutes: {detail}"
        metadata.pop("unschedulable_since", None)
        run.provider_metadata = metadata
        # The failure, the cleanup it needs and the completion work it still owes are durable before
        # the Job is deleted: an interruption after the delete leaves a failed run whose task pods the
        # monitor still removes and whose completion it finishes once. A run without a cleanup record
        # (launched before launch IDs) keeps the single transaction it always had.
        if await pipeline_task_cleanup.request(session, run, stop_job=True, completion_pending=True):
            await session.commit()

        # Marking the row terminates NOTHING. Run 45 was flagged failed and its
        # Kubernetes Job kept running for 23 hours: the head pod held a node, its
        # unschedulable tasks stayed Pending, and the pool could not scale to zero.
        # The cancel is what makes "terminal" true.
        #
        # A cancel that fails must not undo the verdict. The run is dead either way,
        # and recording that matters more than the cleanup succeeding; the operator
        # can see a stuck job, but not a run that silently never ended.
        #
        # The head pod's log is saved once, before the cancel deletes it; completion then does not
        # try again on a pod that is going away.
        job_ref = run.compute_job_ref
        recorded = recorded_job(run)
        if job_ref and recorded is not None:
            await capture_run_log(run, compute_adapter)
            try:
                await compute_adapter.cancel_job(recorded.job, **recorded.adapter_identity())
            except Exception as exc:
                logger.warning(
                    "Could not cancel job %s for unschedulable run %d (error_type=%s)",
                    job_ref,
                    run.id,
                    type(exc).__name__,
                )

        # The completion work is claimed first: a recovery pass in another worker may have done it while
        # this owner was capturing the log or stopping the Job, and it is done once.
        if not await pipeline_task_cleanup.claim_completion(session, run.id):
            return True
        await PipelineMonitorService._handle_completion(session, run, log_captured=True)
        return True

    @staticmethod
    async def _sync_k8s_run(session: AsyncSession, run: PipelineRun, job_id: str) -> None:
        """Sync a K8s Job run by querying the compute adapter for job status.

        Progress data (trace file) is only available after the pipeline
        container exits, so we fetch it on completion/failure transitions
        rather than on every sync cycle.
        """
        # Polled under the run's recorded identity: a Job of another launch under the same name is
        # refused by the adapter and changes nothing here.
        # A run whose recorded Job fields disagree is still polled by its compute_job_ref, so it can
        # finish, but under the same identity checks: the Job must carry this run's label (and the
        # recorded UID, when valid). A Job of another launch is refused before any state change.
        # Every diagnostic read for such a run stays refused.
        job = recorded_job(run)
        try:
            compute_adapter = get_compute_adapter()
            if job is None:
                status_result = await compute_adapter.get_job_status(
                    run.compute_job_ref or job_id, **polling_identity(run)
                )
            else:
                status_result = await compute_adapter.get_job_status(job.job, **job.adapter_identity())
        except Exception as e:
            logger.warning("Failed to get K8s job status for run %d (error_type=%s)", run.id, type(e).__name__)
            return

        # A run launched before Job UIDs were recorded records the UID of the Job the adapter
        # verified against its run label, so later reads and the cancel are pinned to this launch.
        verified_uid = (status_result.provider_details or {}).get("job_uid")
        if isinstance(verified_uid, str) and verified_uid and not (run.provider_metadata or {}).get("job_uid"):
            run.provider_metadata = {**(run.provider_metadata or {}), "job_uid": verified_uid}

        k8s_status = status_result.status
        pod_name = status_result.provider_details.get("pod_name")

        # Update pod name if available
        if pod_name:
            run.k8s_pod_name = pod_name
            # Mirror into the neutral provider_metadata (BAL Phase 4).
            run.provider_metadata = {**(run.provider_metadata or {}), "pod_name": pod_name}

        await PipelineMonitorService._record_task_terminations(session, run, compute_adapter)

        if await PipelineMonitorService._fail_if_unschedulable(session, run, compute_adapter):
            return

        is_custom = run.custom_pipeline_version_id is not None

        if k8s_status == "completed" and run.status != "completed":
            # Only the owner that wins the transition out of running/pending acts on it; a run a
            # user cancelled meanwhile stays cancelled and gets no completion effects.
            if not await claim_terminal(session, run, "completed"):
                return
            # One version of the report and trace for this transition: the capture records what
            # this launch wrote, then progress and registration use exactly that (finding 3).
            evidence = await PipelineMonitorService._capture_and_resolve(session, run, compute_adapter)

            if is_custom:
                # Custom pipelines have no Nextflow trace file
                run.progress_json = {
                    "total_processes": 1,
                    "completed": 1,
                    "running": 0,
                    "failed": 0,
                    "cached": 0,
                    "percent_complete": 100.0,
                }
            else:
                await PipelineMonitorService._populate_progress(session, run, compute_adapter, evidence)
                if not run.progress_json:
                    run.progress_json = {
                        "total_processes": 1,
                        "completed": 1,
                        "running": 0,
                        "failed": 0,
                        "cached": 0,
                        "percent_complete": 100.0,
                    }
            await PipelineMonitorService._handle_completion(session, run, log_captured=True, evidence=evidence)

        elif k8s_status == "failed" and run.status != "failed":
            if not await claim_terminal(session, run, "failed"):
                return
            evidence = await PipelineMonitorService._capture_and_resolve(session, run, compute_adapter)

            if is_custom:
                run.progress_json = {
                    "total_processes": 1,
                    "completed": 0,
                    "running": 0,
                    "failed": 1,
                    "cached": 0,
                    "percent_complete": 0.0,
                }
            else:
                await PipelineMonitorService._populate_progress(session, run, compute_adapter, evidence)

            # Try to get error info from logs
            try:
                job = recorded_job(run)
                if job is None:
                    raise LookupError("no usable recorded job")
                log_content = await compute_adapter.get_job_logs(job.job, **job.adapter_identity())
                if log_content:
                    # The workload's own text, made storable (PostgreSQL text cannot hold NUL).
                    run.error_message = storable_text(PipelineMonitorService._failure_excerpt(log_content))
                else:
                    run.error_message = "Job failed (no logs available)"
            except Exception:
                run.error_message = "Job failed (could not retrieve logs)"
            workload_excerpt = run.error_message

            # Classify failure reason from K8s termination info and trace data
            await PipelineMonitorService._classify_failure(session, run, status_result)

            # Notifications and the activity feed point to the run page rather than carrying the
            # workload's own log text (owner decision, 2026-12-14); bioAF's own messages stay.
            event_message = (
                f"Run {run.id} failed. Open the run page to see its log."
                if run.error_message == workload_excerpt and run.error_message not in _BIOAF_LOG_MESSAGES
                else None
            )
            await PipelineMonitorService._handle_completion(
                session, run, log_captured=True, event_message=event_message, evidence=evidence
            )

    @staticmethod
    async def _classify_failure(session: AsyncSession, run: PipelineRun, status_result: dict) -> None:
        """Set failure_reason based on K8s termination info and trace data.

        Priority:
        1. OOMKilled in container termination reasons -> 'oom'
        2. Preemption exit codes (143/137/247) in failed processes -> 'preemption_exhausted'
        3. Otherwise -> 'task_error'
        """
        PREEMPTION_EXIT_CODES = {143, 137, 247}

        termination_reasons = status_result.termination_reasons
        oom_detected = any(r.reason == "OOMKilled" for r in termination_reasons)

        if oom_detected:
            machine_type = await PipelineMonitorService._get_pipeline_machine_type(session)
            run.failure_reason = "oom"
            run.error_message = (
                f"Pipeline failed: out of memory. The pipeline's memory requirements "
                f"exceeded the capacity of the current node size ({machine_type}). "
                f"Go to Infrastructure > Components and select a larger pipeline machine size, "
                f"then re-run the pipeline."
            )

            # Emit OOM event for notifications

            experiment_name = ""
            if run.experiment_id:
                from app.models.experiment import Experiment

                exp_result = await session.execute(select(Experiment.name).where(Experiment.id == run.experiment_id))
                experiment_name = exp_result.scalar_one_or_none() or ""

            defer_event(
                session,
                PIPELINE_OOM,
                {
                    "event_type": PIPELINE_OOM,
                    "org_id": run.organization_id,
                    "user_id": run.submitted_by_user_id,
                    "target_user_id": run.submitted_by_user_id,
                    "entity_type": "pipeline_run",
                    "entity_id": run.id,
                    "run_id": run.id,
                    "pipeline_name": run.pipeline_name,
                    "experiment_name": experiment_name,
                    "machine_type": machine_type,
                    "title": "Pipeline failed: out of memory",
                    "message": (
                        f"{run.pipeline_name} on experiment {experiment_name} failed because "
                        f"a process exceeded the memory capacity of the current node size "
                        f"({machine_type})."
                    ),
                    "severity": "critical",
                    "summary": (f"Pipeline '{run.pipeline_name}' run {run.id} failed: out of memory"),
                },
            )
            return

        # Check process records for preemption exit codes.
        # Query the session directly since _populate_progress may have added
        # new PipelineProcess records that aren't in the relationship yet.
        proc_result = await session.execute(
            select(PipelineProcess).where(
                PipelineProcess.pipeline_run_id == run.id,
                PipelineProcess.status == "failed",
            )
        )
        failed_processes = list(proc_result.scalars().all())
        preemption_detected = any(p.exit_code in PREEMPTION_EXIT_CODES for p in failed_processes)

        if preemption_detected:
            run.failure_reason = "preemption_exhausted"
            run.error_message = (
                "Pipeline failed after repeated interruptions from Spot instance "
                "reclamation. This can happen during periods of high cloud demand. "
                "Re-run the pipeline to try again, or disable Spot instances in "
                "Infrastructure > Components for guaranteed availability."
            )
            return

        run.failure_reason = "task_error"

    @staticmethod
    async def _get_pipeline_machine_type(session: AsyncSession) -> str:
        """The machine the pipelines pool runs, as the active cluster settings resolve it."""
        from app.services import cluster_settings

        return (await cluster_settings.active(session)).settings.pipeline_machine_type or "unknown"

    @staticmethod
    async def _populate_progress(
        session: AsyncSession,
        run: PipelineRun,
        compute_adapter: ComputeProvider,
        evidence=None,
    ) -> None:
        """Fetch progress from the adapter and update run + PipelineProcess records.

        Read under the run's agreeing recorded Job, like every other diagnostic read: a conflicting
        or invalid record reads no trace. A terminal transition passes the versions it resolved
        once, so progress and the registered trace are the same version.
        """
        job = recorded_job(run)
        if job is None:
            return
        if evidence is None:
            evidence = await artifact_evidence(session, run, job)
        choice = evidence.trace
        if not choice.allowed:
            return
        try:
            progress = await compute_adapter.get_job_progress(
                job.job, **job.artifact_keys(), **({"expected": choice.exact} if choice.exact is not None else {})
            )
        except Exception as e:
            logger.warning("Failed to get job progress for run %d (error_type=%s)", run.id, type(e).__name__)
            return

        # Rows that cannot be stored are left out; an empty result is not an observed zero, so the
        # last valid progress stays.
        adapter_processes = [p for p in (_storable_process(p) for p in progress.processes) if p is not None]
        if not adapter_processes:
            return

        # Isolated in a savepoint: whatever a trace holds, a failed write leaves the run's last valid
        # progress, the session and the monitor's shared transaction usable.
        run_id = run.id
        try:
            async with session.begin_nested():
                PipelineMonitorService._apply_progress(session, run, adapter_processes)
                await session.flush()
        except Exception as exc:
            logger.warning("Progress for run %d was not stored (error_type=%s)", run_id, type(exc).__name__)
            # The rollback expired the run; reload it so later synchronous reads see the prior values.
            await session.refresh(run)

    @staticmethod
    def _apply_progress(session: AsyncSession, run: PipelineRun, adapter_processes: list[ProcessInfo]) -> None:
        """Write validated task rows and the run's progress summary (no I/O until flushed)."""
        existing_by_task = {p.task_id: p for p in run.processes if p.task_id}
        existing_by_name = {p.process_name: p for p in run.processes if not p.task_id}

        # The Nextflow trace has one row per task attempt. Group rows by
        # `task_id` so retries of the same task collapse, while legitimate
        # parallel runs of the same process (different task_ids, same name,
        # e.g. nf-core/scrnaseq's MTX_TO_H5AD running once per matrix
        # variant) stay as separate entries. Within a task_id, the highest
        # `attempt` is the authoritative final status.
        # task_id may be missing on older adapter outputs; fall back to
        # name so we don't crash, but log it so it can be diagnosed.
        attempts_by_task: dict[str, list[ProcessInfo]] = {}
        for proc_data in adapter_processes:
            key = proc_data.task_id or proc_data.name or ""
            attempts_by_task.setdefault(key, []).append(proc_data)

        completed = 0
        running = 0
        failed = 0
        cached = 0
        retries: list[dict] = []

        for key, attempts in attempts_by_task.items():
            final = max(attempts, key=lambda a: a.attempt or 1)
            final_status = final.status or ""
            name = final.name or key

            if final_status == "completed":
                completed += 1
            elif final_status == "running":
                running += 1
            elif final_status == "failed":
                failed += 1
            elif final_status == "cached":
                cached += 1

            max_attempt = max((a.attempt or 1 for a in attempts), default=1)
            if max_attempt > 1 or len(attempts) > 1:
                retries.append({"name": name, "attempts": max(max_attempt, len(attempts))})

            task_id = final.task_id or ""
            if task_id and task_id in existing_by_task:
                proc = existing_by_task[task_id]
            elif not task_id and name in existing_by_name:
                proc = existing_by_name[name]
            else:
                proc = PipelineProcess(
                    pipeline_run_id=run.id,
                    process_name=name,
                    task_id=task_id or None,
                )
                session.add(proc)

            # Persist the final attempt's status + metrics.
            proc.status = final_status
            if final.exit_code is not None:
                proc.exit_code = final.exit_code
            if final.cpu is not None:
                proc.cpu_usage = final.cpu
            if final.memory_gb is not None:
                proc.memory_peak_gb = final.memory_gb
            if final.duration_s is not None:
                proc.duration_seconds = final.duration_s

        total = len(attempts_by_task)
        pct = round((completed + cached) / total * 100, 1) if total > 0 else 0.0
        progress_payload: dict = {
            "total_processes": total,
            "completed": completed,
            "running": running,
            "failed": failed,
            "cached": cached,
            "percent_complete": pct,
        }
        if retries:
            progress_payload["retries"] = retries
        run.progress_json = progress_payload

    @staticmethod
    async def _capture_and_resolve(session: AsyncSession, run: PipelineRun, compute_adapter):
        """Capture the head pod's log (recording this launch's report and trace versions), then
        resolve the one version of each that progress and registration will use."""
        if run.compute_job_ref:
            try:
                await capture_run_log(run, compute_adapter)
            except Exception as e:
                logger.warning("Log capture for run %d did not run (error_type=%s)", run.id, type(e).__name__)
        job = recorded_job(run)
        if job is None or run.custom_pipeline_version_id is not None:
            return None
        try:
            return await resolved_artifact_evidence(session, run, job)
        except Exception as e:
            logger.warning("Run %d diagnostic versions not resolved (error_type=%s)", run.id, type(e).__name__)
            return None

    @staticmethod
    async def _handle_completion(
        session: AsyncSession,
        run: PipelineRun,
        *,
        log_captured: bool = False,
        event_message: str | None = None,
        evidence=None,
    ) -> None:
        """Handle pipeline completion: update experiment status, index outputs.

        ``log_captured`` is set by a caller that already attempted the head pod log capture (the
        unschedulable failure captures before its cancel), so it is attempted once.
        """
        # Check if any other active runs for this experiment
        if run.experiment_id:
            other_active = await session.execute(
                select(PipelineRun.id).where(
                    PipelineRun.experiment_id == run.experiment_id,
                    PipelineRun.id != run.id,
                    PipelineRun.status.in_(["running", "pending"]),
                )
            )
            if not other_active.first():
                # No other active runs: advance experiment to "pipeline_complete"
                # (review step now precedes "analysis" per ADR-019)
                try:
                    from app.services.experiment_service import ExperimentService

                    await ExperimentService.update_status(
                        session,
                        run.experiment_id,
                        run.organization_id,
                        run.submitted_by_user_id,
                        "pipeline_complete",
                    )
                except Exception as e:
                    logger.warning("Could not advance experiment status (error_type=%s)", type(e).__name__)

        # Save the head pod's log while the pod still exists (the Job's TTL removes it later).
        if run.compute_job_ref and not log_captured:
            try:
                await capture_run_log(run, get_compute_adapter())
            except Exception as e:
                logger.warning("Log capture for run %d did not run (error_type=%s)", run.id, type(e).__name__)

        # A failed run's task pods outlive its head (Nextflow created them, not the Job): record that
        # this launch's must be removed. The cleanup runs after this transition commits. Completion work
        # owed by an interrupted failure is settled here, in the same transaction as the work.
        if run.status == "failed" and run.compute_job_ref:
            await pipeline_task_cleanup.request(session, run, stop_job=False)
        await pipeline_task_cleanup.completion_done(session, run.id)

        is_custom = run.custom_pipeline_version_id is not None

        # Collect output files via storage adapter
        try:
            storage_adapter = get_storage_adapter()
            # The run's own location, never a stored outdir taken on trust: a value
            # other than that location is refused before anything is listed or read.
            outdir = await RunOutputLocationService.authorized_uri(session, run, storage_adapter)
            collected = await storage_adapter.collect_outputs(
                outdir,
                {"id": run.id, "experiment_id": run.experiment_id},
            )
            if collected:
                output_meta: dict = {"files": [f.filename for f in collected]}

                if is_custom:
                    report_uri, report_format = _find_custom_report(collected, outdir)
                    if report_uri:
                        output_meta["report_path"] = report_uri
                        output_meta["report_format"] = report_format

                    version = run.custom_pipeline_version
                    log_path_setting = version.log_file_path if version else None
                    if log_path_setting:
                        log_uri = _find_custom_log(collected, log_path_setting, outdir)
                        if log_uri:
                            output_meta["custom_log_path"] = log_uri

                run.output_files_json = output_meta
                try:
                    from app.services.pipeline_output_service import PipelineOutputService

                    await PipelineOutputService.register_outputs(
                        session,
                        run,
                        [
                            {
                                "filename": f.filename,
                                "gcs_uri": f.storage_uri,
                                "size_bytes": f.size_bytes,
                                "md5_hash": f.md5_hash,
                            }
                            for f in collected
                        ],
                    )
                    logger.info("Registered %d output files for run %d", len(collected), run.id)
                except Exception as reg_err:
                    logger.warning(
                        "Failed to register output files for run %d (error_type=%s)", run.id, type(reg_err).__name__
                    )

            # Post-fetch ingest (ai_pipeline_run Phase 2): a completed nf-core/fetchngs run has just
            # written a samplesheet mapping each fetched accession to its metadata, under the same
            # outdir. Turn those into bioAF samples so the imported data is first-class on the
            # experiment. The service is best-effort and idempotent (it never raises); the guard keeps
            # it a cheap no-op for every non-fetchngs run.
            if run.status == "completed":
                from app.services.fetchngs_ingest_service import FetchngsIngestService

                await FetchngsIngestService.ingest_for_run(session, run, outdir=outdir, storage_adapter=storage_adapter)
        except Exception as e:
            logger.warning("Failed to collect output files for run %d (error_type=%s)", run.id, type(e).__name__)

        # Register Nextflow report and trace from the RAW store (Nextflow only).
        # register_nextflow_metadata resolves the URIs via the storage adapter.
        if run.compute_job_ref and not is_custom:
            try:
                from app.services.pipeline_output_service import PipelineOutputService

                await PipelineOutputService.register_nextflow_metadata(session, run, evidence)
            except Exception as e:
                logger.warning("Failed to register NF metadata for run %d (error_type=%s)", run.id, type(e).__name__)

        # Audit log
        await log_action(
            session,
            user_id=run.submitted_by_user_id,
            entity_type="pipeline_run",
            entity_id=run.id,
            action="complete",
            details={"status": run.status, "progress": run.progress_json},
        )

        # Emit event for activity feed / notifications

        if run.status == "completed":
            defer_event(
                session,
                PIPELINE_COMPLETED,
                {
                    "event_type": PIPELINE_COMPLETED,
                    "org_id": run.organization_id,
                    "user_id": run.submitted_by_user_id,
                    "target_user_id": run.submitted_by_user_id,
                    "entity_type": "pipeline_run",
                    "entity_id": run.id,
                    "title": f"Pipeline '{run.pipeline_name}' completed",
                    "message": f"Run {run.id} finished successfully",
                    "summary": f"Pipeline '{run.pipeline_name}' run {run.id} completed",
                },
            )
        else:
            defer_event(
                session,
                PIPELINE_FAILED,
                {
                    "event_type": PIPELINE_FAILED,
                    "org_id": run.organization_id,
                    "user_id": run.submitted_by_user_id,
                    "target_user_id": run.submitted_by_user_id,
                    "entity_type": "pipeline_run",
                    "entity_id": run.id,
                    "title": f"Pipeline '{run.pipeline_name}' failed",
                    "message": event_message or run.error_message or "Run failed",
                    "severity": "critical",
                    "summary": f"Pipeline '{run.pipeline_name}' run {run.id} failed",
                },
            )

        # Auto-generate QC dashboard if component is enabled and run succeeded
        if run.status == "completed":
            try:
                from app.services.component_service import ComponentService

                if await ComponentService.is_enabled(session, "qc_dashboard"):
                    from app.services.qc_dashboard_service import QCDashboardService

                    await QCDashboardService.generate_qc_dashboard(session, run.organization_id, run.id)
                    logger.info("QC dashboard generated for run %d", run.id)
            except Exception as e:
                logger.warning("Failed to generate QC dashboard for run %d (error_type=%s)", run.id, type(e).__name__)

    @staticmethod
    def parse_trace_tsv(content: str) -> list[dict]:
        """Parse a Nextflow trace.tsv file into a list of raw row dicts.

        Delegates to the shared ``app.pipeline.nextflow_trace`` parser.
        """
        return nextflow_trace.parse_trace_rows(content)

    @staticmethod
    def _map_nf_status(nf_status: str) -> str:
        return nextflow_trace.map_nf_status(nf_status)

    @staticmethod
    async def logs_for_run(
        session: AsyncSession,
        run: PipelineRun,
        process_name: str,
        force_pod_logs: bool = False,
    ) -> dict:
        """Get stdout/stderr for a specific process or K8s job of a run the caller may see.

        The caller authorizes the run in its Organization first. A run whose recorded Job is
        conflicting or invalid gets the empty answer, with no cluster or storage call.
        """
        run_id = run.id
        if run.compute_job_ref:
            job = recorded_job(run)
            if job is None:
                return {"stdout": "", "stderr": ""}
            if run.custom_pipeline_version_id is not None:
                return await PipelineMonitorService._get_custom_run_logs(
                    session, run, job, force_pod_logs=force_pod_logs
                )
            return {"stdout": await _safe_pod_logs(job), "stderr": ""}

        # Nextflow process-based log retrieval
        result = await session.execute(
            select(PipelineProcess).where(
                PipelineProcess.pipeline_run_id == run_id,
                PipelineProcess.process_name == process_name,
            )
        )
        process = result.scalar_one_or_none()
        if not process:
            return {"stdout": "", "stderr": ""}

        # The legacy process path reads the run's recorded Job (a SLURM run's job id), never a Job
        # name rebuilt from the run number.
        job = recorded_job(run)
        if job is None:
            return {"stdout": "", "stderr": ""}
        return {"stdout": await _safe_pod_logs(job), "stderr": ""}

    @staticmethod
    async def _get_custom_run_logs(
        session: AsyncSession, run: PipelineRun, job: RecordedJob, force_pod_logs: bool = False
    ) -> dict:
        """Log retrieval for custom pipeline runs.

        Returns pod logs when no log_file_path is configured. Otherwise returns
        pod logs with a `custom_log_pending` flag while running, and the custom
        log file (with `pod_logs_available` flag) once the run has completed.
        `force_pod_logs=True` overrides the custom file selection so callers can
        explicitly request the system pod logs. The saved file is read only when
        it is this run's own, at the version's configured log path.
        """
        version = run.custom_pipeline_version
        log_file_path = version.log_file_path if version else None

        if not log_file_path:
            return {"stdout": await _safe_pod_logs(job), "stderr": ""}

        if force_pod_logs:
            return {
                "stdout": await _safe_pod_logs(job),
                "stderr": "",
                "log_source": "pod",
            }

        if run.status in ("running", "pending"):
            return {
                "stdout": await _safe_pod_logs(job),
                "stderr": "",
                "log_source": "pod",
                "custom_log_pending": True,
            }

        custom_log_uri = (run.output_files_json or {}).get("custom_log_path")
        if custom_log_uri:
            saved = await read_custom_artifact(session, run, custom_log_uri, ArtifactRole.LOG)
            if saved.usable:
                return {
                    "stdout": saved.text or "",
                    "stderr": "",
                    "log_source": "custom_file",
                    "pod_logs_available": True,
                }

        return {
            "stdout": await _safe_pod_logs(job),
            "stderr": "",
            "log_source": "pod",
            "custom_log_missing": True,
        }

    @staticmethod
    async def report_for_run(session: AsyncSession, run: PipelineRun) -> str:
        """Read the report of a run the caller may see.

        For Nextflow runs this returns the HTML report from the compute
        adapter. For custom pipeline runs this returns the report artifact
        (HTML or markdown) registered during output collection, read only when
        it is this run's own.
        """
        run_id = run.id
        if not run.compute_job_ref:
            return ""
        job = recorded_job(run)
        if job is None:
            return ""

        if run.custom_pipeline_version_id is not None:
            output_meta = run.output_files_json or {}
            report_uri = output_meta.get("report_path")
            if not report_uri:
                return ""
            report_format = output_meta.get("report_format")
            saved = await read_custom_artifact(
                session, run, report_uri, ArtifactRole.REPORT, report_format=report_format
            )
            content = saved.text if saved.usable else ""
            # Markdown is rendered as Markdown, not inside the iframe, so the
            # HTML transforms would only add visible script source. A missing
            # format is a legacy HTML report, matching the frontend.
            if report_format == "md":
                return content or ""
            return _prepare_report_for_iframe(content or "")

        choice = (await artifact_evidence(session, run, job)).report
        if not await report_shown(session, run, job, choice):
            return ""
        try:
            compute_adapter = get_compute_adapter()
            report = await compute_adapter.get_job_report(
                job.job, **job.artifact_keys(), **({"expected": choice.exact} if choice.exact is not None else {})
            )
            return _prepare_report_for_iframe(report)
        except Exception as e:
            logger.warning("Failed to read report for run %d (error_type=%s)", run_id, type(e).__name__)
            return ""


def _find_custom_report(collected: list[StoredObject], outdir: str) -> tuple[str | None, str | None]:
    """The run report: exactly `report/report.html` or `report/report.md` under the run's outputs.

    HTML is preferred when both are present. A nested `.../report/report.html` is not the report.
    """
    storage = get_storage_adapter()
    found = {relative_key(storage, f.storage_uri, outdir): f.storage_uri for f in collected}
    for fmt in ("html", "md"):
        uri = found.get(REPORT_RELATIVE[fmt])
        if uri:
            return uri, fmt
    return None, None


def _find_custom_log(collected: list[StoredObject], log_file_path: str, outdir: str) -> str | None:
    """The custom log: exactly the configured path under the run's outputs.

    `log_file_path` is the path inside the pod (e.g. `/outputs/logs/analysis.log`); the saved
    object's key relative to the run's output directory must equal it (`logs/analysis.log`), so
    `archive/logs/analysis.log` is not the log.
    """
    expected = custom_log_relative(log_file_path)
    if expected is None:
        return None
    storage = get_storage_adapter()
    for f in collected:
        if relative_key(storage, f.storage_uri, outdir) == expected:
            return f.storage_uri
    return None


async def _safe_pod_logs(job: RecordedJob) -> str:
    """Fetch job logs via the compute adapter, returning empty string on error."""
    try:
        compute_adapter = get_compute_adapter()
        return await compute_adapter.get_job_logs(job.job, **job.adapter_identity())
    except Exception as e:
        logger.warning("Failed to read K8s logs for run %d (error_type=%s)", job.run_id, type(e).__name__)
        return ""


# Pipeline Process column limits (app.models.pipeline_process): String(255), String(100), String(30),
# Numeric(10, 2) and a 32-bit Integer. A trace value outside them would abort the transaction.
_PROCESS_NAME_MAX = 255
_TASK_ID_MAX = 100
_STATUS_MAX = 30
_NUMERIC_10_2_LIMIT = 10**8
_INT32_MAX = 2**31 - 1


def _bounded_metric(value, limit: float, *, scale: int | None = None):
    """A finite, non-negative metric that stays below ``limit`` once stored; else unknown (None).

    ``scale`` is the column's decimal places: PostgreSQL rounds to it before checking precision, so
    99999999.999 does not fit Numeric(10, 2).
    """
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or number < 0:
        return None
    stored = round(number, scale) if scale is not None else number
    if stored >= limit:
        return None
    return value


def _storable_text(value: str) -> bool:
    """PostgreSQL text cannot hold NUL."""
    return "\x00" not in value


def _storable_process(proc: ProcessInfo) -> ProcessInfo | None:
    """``proc`` with unstorable metrics made unknown, or None when its identity cannot be stored."""
    name = proc.name or ""
    task_id = proc.task_id or ""
    status = proc.status or ""
    if not (name or task_id) or len(name) > _PROCESS_NAME_MAX or len(task_id) > _TASK_ID_MAX:
        return None
    if len(status) > _STATUS_MAX or not all(_storable_text(v) for v in (name, task_id, status)):
        return None
    return proc.model_copy(
        update={
            "cpu": _bounded_metric(proc.cpu, _NUMERIC_10_2_LIMIT, scale=2),
            "memory_gb": _bounded_metric(proc.memory_gb, _NUMERIC_10_2_LIMIT, scale=2),
            "duration_s": _bounded_metric(proc.duration_s, _INT32_MAX + 1),
            "exit_code": proc.exit_code if proc.exit_code is None or abs(proc.exit_code) <= _INT32_MAX else None,
        }
    )


def merge_task_terminations(run: PipelineRun, terminations: list) -> bool:
    """Add task terminations not yet on the run (by pod and container). True when any was added.

    Bounded to the most recent 50: a run with thousands of retries must not grow the row without limit.
    """
    if not terminations:
        return False
    metadata = dict(run.provider_metadata or {})
    existing = list(metadata.get("task_terminations") or [])
    # A pod and container that ended at another time is another termination (a replacement pod that
    # took the same name), not the same one seen again on a later poll.
    seen = {(t.get("pod"), t.get("container"), t.get("finished_at")) for t in existing}
    added = False
    for t in terminations:
        key = (t.get("pod"), t.get("container"), t.get("finished_at"))
        if key in seen:
            continue
        seen.add(key)
        # The pod UID identifies the exact pod for cleanup only; the public history keeps its shape.
        existing.append({k: v for k, v in t.items() if k != "pod_uid"})
        added = True
        logger.info(
            "Run %d task %s terminated: exit=%s reason=%s",
            run.id,
            t.get("pod"),
            t.get("exit_code"),
            t.get("reason") or "unrecorded",
        )
    if added:
        metadata["task_terminations"] = existing[-50:]
        run.provider_metadata = metadata
    return added


def _task_scope(run: PipelineRun) -> dict | None:
    """The launch's own task pods: its recorded namespace and launch id when it has them.

    A valid run from before launch ids keeps the run-id selector, as before. A record bioAF cannot
    use (disagreeing Job names, a malformed launch id) is scoped only by an independently valid
    launch id and namespace; otherwise None, and no task evidence is read for it, rather than
    widening the query to its bare run number (fifth review, finding 2).
    """
    job = recorded_job(run)
    if job is not None:
        scope: dict = {}
        if job.namespace:
            scope["namespace"] = job.namespace
        if job.launch_id:
            scope["launch_id"] = job.launch_id
        return scope
    from app.platform.run_diagnostics_layout import valid_launch_id
    from app.services.connection_access import recorded_namespace

    launch_id = (run.provider_metadata or {}).get("launch_id")
    if not valid_launch_id(launch_id):
        return None
    try:
        namespace = recorded_namespace(run)
    except Exception:
        return None
    return {"launch_id": launch_id, **({"namespace": namespace} if namespace else {})}


# The failure messages bioAF writes itself when no workload log text is available.
_BIOAF_LOG_MESSAGES = frozenset({"Job failed (no logs available)", "Job failed (could not retrieve logs)"})


def storable_text(value: str) -> str:
    """Workload text as PostgreSQL can store it: NUL, which text cannot hold, becomes U+FFFD."""
    return value.replace("\x00", "\ufffd")


# Trace-field normalizers. These are thin aliases of the shared
# app.pipeline.nextflow_trace helpers (the single source of truth); kept as
# module-level names because the monitor and its tests import them directly.
_safe_int = nextflow_trace.safe_int
_safe_float = nextflow_trace.safe_float
_parse_memory_gb = nextflow_trace.parse_memory_gb
_parse_duration = nextflow_trace.parse_duration_s
