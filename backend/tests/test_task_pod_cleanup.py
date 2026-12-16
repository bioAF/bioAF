"""A cancelled or failed Pipeline Run's leftover task pods are cleaned up, durably and safely.

Deleting the head Job does not remove the task pods Nextflow created (blackbird run 12 left four Pending
pods). When a run with a launch ID is cancelled or fails, bioAF records a private cleanup row, commits it
(with the cancellation) before any cluster action, records how the tasks ended before anything is
deleted, then asks the compute adapter to delete exactly that launch's task pods. The monitor repeats it
until the adapter proves the launch's Job can create no more tasks and none are left. After 24 hours it
stops and tells the operator what to delete. A run without a launch ID is never cleaned by its run ID
alone (owner decision, 2026-12-16): bioAF logs it instead.

The review of 1e1ae20f reproduced seven defects; each has cases below.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.adapters.compute.kubernetes import _job_status_from_dict
from app.adapters.task_cleanup import TaskCleanupOutcome, TaskCleanupResult
from app.models.audit_log import AuditLog
from app.models.experiment import Experiment
from app.models.pipeline_run import PipelineRun
from app.models.pipeline_task_cleanup import PipelineTaskCleanup
from app.services import pipeline_task_cleanup
from app.services.pipeline_monitor_service import UNSCHEDULABLE_GRACE_SECONDS, PipelineMonitorService
from app.services.pipeline_run_service import PipelineRunService
from app.services.pipeline_task_cleanup import TASK_CLEANUP_GIVE_UP_SECONDS

pytestmark = pytest.mark.asyncio

JOB = "bioaf-pipeline-81-1797388011"
LAUNCH = "2747b41b5d014d51a4cca4af2d99240c"
JOB_UID = "11111111-2222-3333-4444-555555555555"
OOM = {"pod": "nf-a", "container": "nf-a", "exit_code": 137, "reason": "OOMKilled", "finished_at": None}


@pytest_asyncio.fixture
async def factory(db_engine):
    return async_sessionmaker(db_engine, class_=AsyncSession, expire_on_commit=False)


async def _make_run(session, admin_user, *, launch_id=LAUNCH, metadata=None, status="running") -> int:
    exp = Experiment(organization_id=admin_user.organization_id, name="Cleanup Exp", status="processing")
    session.add(exp)
    await session.flush()
    meta: dict = {"job_name": JOB, "job_uid": JOB_UID}
    if launch_id:
        meta["launch_id"] = launch_id
    meta.update(metadata or {})
    run = PipelineRun(
        organization_id=admin_user.organization_id,
        experiment_id=exp.id,
        submitted_by_user_id=admin_user.id,
        pipeline_name="nf-core/rnaseq",
        status=status,
        compute_job_ref=JOB,
        k8s_job_name=JOB,
        provider_metadata=meta,
    )
    session.add(run)
    await session.commit()
    return run.id


@pytest_asyncio.fixture
async def run_id(session, admin_user):
    return await _make_run(session, admin_user)


def _result(outcome=TaskCleanupOutcome.CLEAR, found=0, job_running=False):
    return TaskCleanupResult(outcome, found=found, deleted=found, job_running=job_running, namespace="bioaf-pipelines")


class Cluster:
    """A compute adapter with scripted answers that records the order of calls."""

    def __init__(self, status="running", answers=(), scheduling=None, terminations=None, supported=True):
        self._status = status
        self.answers = list(answers)
        self.terminations = list(terminations) if terminations is not None else [[OOM]]
        self.supported = supported
        self.events: list[str] = []
        self.cleanups: list[dict] = []
        self.cancel_failures: list[BaseException] = []
        self.status_gate: asyncio.Event | None = None
        self.status_details: dict = {}
        self.get_task_scheduling = AsyncMock(return_value=scheduling)
        self.get_job_progress = AsyncMock(return_value=MagicMock(processes=[], percent_complete=0.0))
        self.get_job_logs = AsyncMock(return_value="log")

    def task_cleanup_supported(self):
        return self.supported

    async def get_job_status(self, job_id, **identity):
        if self.status_gate is not None:
            self.events.append("status read")
            await self.status_gate.wait()
        return _job_status_from_dict({"status": self._status, **self.status_details})

    async def persist_job_logs(self, job_id, **identity):
        self.events.append("capture")
        return True

    async def cancel_job(self, job_id, **identity):
        self.events.append("cancel")
        if self.cancel_failures:
            raise self.cancel_failures.pop(0)

    async def get_task_terminations(self, run_id, namespace="", *, launch_id=None):
        self.events.append("terminations")
        answer = self.terminations.pop(0) if len(self.terminations) > 1 else self.terminations[0]
        if isinstance(answer, Exception):
            raise answer
        return answer

    async def clean_up_task_pods(self, run_id, **kw):
        self.events.append("cleanup")
        self.cleanups.append({"run_id": run_id, **kw})
        answer = self.answers.pop(0) if self.answers else _result()
        if isinstance(answer, BaseException):
            raise answer
        return answer


def _patches(compute):
    storage = MagicMock()
    storage.collect_outputs = AsyncMock(return_value=[])
    return (
        patch("app.services.pipeline_monitor_service.get_compute_adapter", return_value=compute),
        patch("app.services.pipeline_task_cleanup.get_compute_adapter", return_value=compute),
        patch("app.services.pipeline_run_service.get_compute_adapter", return_value=compute),
        patch("app.services.pipeline_monitor_service.get_storage_adapter", return_value=storage),
        patch("app.services.experiment_service.ExperimentService.update_status", AsyncMock()),
        patch("app.services.pipeline_output_service.PipelineOutputService.register_nextflow_metadata", AsyncMock()),
        patch(
            "app.services.pipeline_monitor_service.RunOutputLocationService.authorized_uri",
            AsyncMock(return_value="gs://bioaf-results-t/experiments/1/pipeline-runs/81"),
        ),
    )


async def _monitor_pass(factory, compute) -> None:
    p = _patches(compute)
    async with factory() as s:
        with p[0], p[1], p[2], p[3], p[4], p[5], p[6]:
            await PipelineMonitorService.sync_run_statuses(s)


async def _cancel(factory, run_id, user_id, compute) -> None:
    p = _patches(compute)
    async with factory() as s:
        with p[0], p[1], p[2], p[3], p[4], p[5], p[6]:
            await PipelineRunService.cancel_run(s, run_id, user_id)
        await s.commit()


async def _run(factory, run_id) -> PipelineRun:
    async with factory() as s:
        return (await s.execute(select(PipelineRun).where(PipelineRun.id == run_id))).scalar_one()


async def _cleanup(factory, run_id) -> PipelineTaskCleanup | None:
    async with factory() as s:
        return await s.get(PipelineTaskCleanup, run_id)


async def _state(factory, run_id) -> str | None:
    row = await _cleanup(factory, run_id)
    return row.state if row else None


async def _cancel_audits(factory, run_id) -> int:
    async with factory() as s:
        return (
            await s.execute(
                select(func.count())
                .select_from(AuditLog)
                .where(
                    AuditLog.entity_type == "pipeline_run", AuditLog.entity_id == run_id, AuditLog.action == "cancel"
                )
            )
        ).scalar_one()


async def _age(factory, run_id, seconds) -> None:
    async with factory() as s:
        row = await s.get(PipelineTaskCleanup, run_id)
        assert row is not None
        row.requested_at = datetime.now(timezone.utc) - timedelta(seconds=seconds)
        await s.commit()


# --- the normal path ---------------------------------------------------------------------------


async def test_a_cancellation_cleans_up_until_the_job_is_proven_ended(factory, run_id, admin_user):
    cancelling = Cluster(answers=[_result(TaskCleanupOutcome.PENDING, found=2)])
    await _cancel(factory, run_id, admin_user.id, cancelling)
    assert cancelling.events == ["capture", "cancel", "terminations", "cleanup"]
    call = cancelling.cleanups[0]
    assert (call["namespace"], call["launch_id"], call["job_id"], call["job_uid"]) == (None, LAUNCH, JOB, JOB_UID)
    assert call["evidence_recorded"] == frozenset({"nf-a"})
    assert await _state(factory, run_id) == "pending"

    # A restart later: a new adapter, the state from the database.
    after_restart = Cluster(answers=[_result(TaskCleanupOutcome.PENDING, found=1)])
    await _monitor_pass(factory, after_restart)
    assert len(after_restart.cleanups) == 1 and await _state(factory, run_id) == "pending"

    confirming = Cluster(answers=[_result()])
    await _monitor_pass(factory, confirming)
    assert await _state(factory, run_id) == "done"
    idle = Cluster()
    await _monitor_pass(factory, idle)
    assert idle.cleanups == []

    run = await _run(factory, run_id)
    assert run.status == "cancelled"
    assert run.provider_metadata is not None
    assert run.provider_metadata["task_terminations"][0]["reason"] == "OOMKilled"
    assert await _cancel_audits(factory, run_id) == 1


async def test_a_run_that_fails_in_the_cluster_is_cleaned_after_its_failure_commits(factory, run_id):
    compute = Cluster(status="failed", answers=[_result(TaskCleanupOutcome.PENDING, found=1)])
    await _monitor_pass(factory, compute)
    assert (await _run(factory, run_id)).status == "failed"
    row = await _cleanup(factory, run_id)
    assert row is not None and (row.state, row.stop_job, row.attempts) == ("pending", False, 1)
    assert compute.events.index("terminations") < compute.events.index("cleanup")


async def test_a_completed_run_is_not_cleaned_up(factory, run_id):
    compute = Cluster(status="completed")
    await _monitor_pass(factory, compute)
    assert (await _run(factory, run_id)).status == "completed"
    assert compute.cleanups == [] and await _cleanup(factory, run_id) is None


async def test_a_run_without_a_launch_id_is_never_cleaned_by_its_run_id(factory, session, admin_user, caplog):
    legacy = await _make_run(session, admin_user, launch_id=None)
    compute = Cluster()
    with caplog.at_level(logging.WARNING, logger="bioaf.pipeline_task_cleanup"):
        await _cancel(factory, legacy, admin_user.id, compute)
        await _monitor_pass(factory, compute)
    assert compute.cleanups == [] and await _cleanup(factory, legacy) is None
    warning = " ".join(r.getMessage() for r in caplog.records if r.name == "bioaf.pipeline_task_cleanup")
    assert f"Run {legacy}" in warning and "by hand" in warning


async def test_a_run_with_an_ambiguous_job_record_is_not_cleaned(factory, session, admin_user):
    ambiguous = await _make_run(session, admin_user, metadata={"job_name": "bioaf-pipeline-81-other"})
    compute = Cluster()
    await _cancel(factory, ambiguous, admin_user.id, compute)
    await _monitor_pass(factory, compute)
    assert compute.cleanups == [] and await _cleanup(factory, ambiguous) is None


# --- finding 1: simulated compute --------------------------------------------------------------


async def test_simulated_compute_keeps_the_work_pending_and_never_escalates(factory, run_id, admin_user):
    local = Cluster(supported=False)
    await _cancel(factory, run_id, admin_user.id, local)
    await _age(factory, run_id, TASK_CLEANUP_GIVE_UP_SECONDS + 60)
    await _monitor_pass(factory, local)
    assert local.cleanups == [] and "terminations" not in local.events
    row = await _cleanup(factory, run_id)
    assert row is not None and (row.state, row.attempts) == ("pending", 0)

    # A capable backend later finishes it.
    await _age(factory, run_id, 60)
    await _monitor_pass(factory, Cluster(answers=[_result()]))
    assert await _state(factory, run_id) == "done"


async def test_a_real_adapter_in_local_mode_builds_no_cluster_client(factory, run_id, admin_user, mode_adapter_factory):
    from app.adapters.compute.kubernetes import KubernetesComputeProvider
    from app.settings_contract import ComputeMode

    provider = mode_adapter_factory(KubernetesComputeProvider, mode=ComputeMode.LOCAL)

    def no_client():
        raise AssertionError("simulated compute built a cluster client")

    provider._get_k8s_core_client = no_client  # type: ignore[method-assign]
    provider._get_k8s_batch_client = no_client  # type: ignore[method-assign]
    await _cancel(factory, run_id, admin_user.id, provider)
    await _monitor_pass(factory, provider)
    assert await _state(factory, run_id) == "pending"


# --- finding 2: a stale monitor pass ------------------------------------------------------------


@pytest.mark.parametrize("observed", ["running", "failed", "completed"])
async def test_a_monitor_pass_that_loaded_the_run_before_a_cancellation_changes_nothing(
    factory, run_id, admin_user, observed
):
    # Its own retry later in the pass (the sweep) still finds a task left, so the cleanup stays pending.
    monitor = Cluster(status=observed, answers=[_result(TaskCleanupOutcome.PENDING, found=1)])
    monitor.status_gate = asyncio.Event()
    monitor.status_details = {"pod_name": "bioaf-pipeline-81-newpod"}
    monitor.terminations = [[{**OOM, "pod": "nf-new"}]]
    passing = asyncio.create_task(_monitor_pass(factory, monitor))
    while "status read" not in monitor.events:
        await asyncio.sleep(0.02)
    await _cancel(factory, run_id, admin_user.id, Cluster(answers=[_result(TaskCleanupOutcome.PENDING, found=1)]))
    monitor.status_gate.set()
    await asyncio.wait_for(passing, timeout=20)

    run = await _run(factory, run_id)
    assert run.status == "cancelled"
    assert run.provider_metadata.get("pod_name") != "bioaf-pipeline-81-newpod"
    assert await _state(factory, run_id) == "pending"
    assert await _cancel_audits(factory, run_id) == 1
    fresh = Cluster(answers=[_result()])
    await _monitor_pass(factory, fresh)
    assert len(fresh.cleanups) == 1 and await _state(factory, run_id) == "done"


# --- finding 3: a Job that may still be running --------------------------------------------------


async def test_a_failed_job_delete_is_retried_under_the_runs_identity(factory, run_id, admin_user):
    cancelling = Cluster(answers=[_result(TaskCleanupOutcome.PENDING, job_running=True)])
    cancelling.cancel_failures = [RuntimeError("503")]
    await _cancel(factory, run_id, admin_user.id, cancelling)
    assert cancelling.events.count("cancel") == 2  # the first delete failed; the pass stopped it again
    assert await _state(factory, run_id) == "pending"

    # A late task appeared meanwhile; the Job is now gone.
    later = Cluster(answers=[_result(TaskCleanupOutcome.PENDING, found=1), _result()])
    await _monitor_pass(factory, later)
    await _monitor_pass(factory, later)
    assert "cancel" not in later.events
    assert await _state(factory, run_id) == "done"


async def test_a_failed_run_whose_job_still_runs_is_not_stopped_by_cleanup(factory, run_id):
    compute = Cluster(status="failed", answers=[_result(TaskCleanupOutcome.PENDING, job_running=True)])
    await _monitor_pass(factory, compute)
    assert "cancel" not in compute.events
    assert await _state(factory, run_id) == "pending"


# --- finding 4: interruption after the Job delete -------------------------------------------------


async def test_a_cancellation_interrupted_after_the_job_delete_is_finished_by_the_monitor(factory, run_id, admin_user):
    interrupted = Cluster()
    interrupted.cancel_failures = [asyncio.CancelledError()]
    with pytest.raises(asyncio.CancelledError):
        await _cancel(factory, run_id, admin_user.id, interrupted)
    assert (await _run(factory, run_id)).status == "cancelled"
    assert await _state(factory, run_id) == "pending"

    await _monitor_pass(factory, Cluster(answers=[_result(TaskCleanupOutcome.PENDING, found=1)]))
    await _monitor_pass(factory, Cluster(answers=[_result()]))
    assert await _state(factory, run_id) == "done"
    assert await _cancel_audits(factory, run_id) == 1


async def test_an_unschedulable_failure_records_its_cleanup_before_the_stop(factory, run_id):
    async with factory() as s:
        run = (await s.execute(select(PipelineRun).where(PipelineRun.id == run_id))).scalar_one()
        since = datetime.now(timezone.utc) - timedelta(seconds=UNSCHEDULABLE_GRACE_SECONDS + 60)
        run.provider_metadata = {**run.provider_metadata, "unschedulable_since": since.isoformat()}
        await s.commit()
    scheduling = {"tasks": 4, "scheduled": 0, "unschedulable": 4, "reason": "", "message": "Insufficient storage"}
    compute = Cluster(scheduling=scheduling)
    compute.cancel_failures = [asyncio.CancelledError()]
    with pytest.raises(asyncio.CancelledError):
        await _monitor_pass(factory, compute)
    assert (await _run(factory, run_id)).status == "failed"
    row = await _cleanup(factory, run_id)
    assert row is not None and (row.state, row.stop_job) == ("pending", True)

    await _monitor_pass(factory, Cluster(answers=[_result()]))
    assert await _state(factory, run_id) == "done"


# --- finding 5: evidence -------------------------------------------------------------------------


async def test_nothing_is_deleted_while_the_evidence_cannot_be_read(factory, run_id, admin_user):
    compute = Cluster(terminations=[RuntimeError("503"), [OOM]], answers=[_result()])
    await _cancel(factory, run_id, admin_user.id, compute)
    assert compute.cleanups == [] and await _state(factory, run_id) == "pending"
    restarted = Cluster(terminations=[[OOM]], answers=[_result()])
    await _monitor_pass(factory, restarted)
    assert restarted.cleanups[0]["evidence_recorded"] == frozenset({"nf-a"})
    assert await _state(factory, run_id) == "done"
    run = await _run(factory, run_id)
    assert run.provider_metadata is not None
    assert [t["reason"] for t in run.provider_metadata["task_terminations"]] == ["OOMKilled"]


async def test_the_evidence_is_committed_before_the_delete(factory, run_id, admin_user):
    seen: list = []

    class Checking(Cluster):
        async def clean_up_task_pods(self, run_id, **kw):
            async with factory() as other:
                run = (await other.execute(select(PipelineRun).where(PipelineRun.id == run_id))).scalar_one()
                seen.append(run.provider_metadata.get("task_terminations"))
            return await super().clean_up_task_pods(run_id, **kw)

    await _cancel(factory, run_id, admin_user.id, Checking())
    assert seen and seen[0][0]["reason"] == "OOMKilled"


# --- finding 6: fairness, bounds, escalation -------------------------------------------------------


async def test_a_run_behind_fifty_persistent_failures_still_makes_progress(factory, session, admin_user):
    run_ids = [await _make_run(session, admin_user, status="cancelled") for _ in range(51)]
    async with factory() as s:
        for i, rid in enumerate(run_ids):
            s.add(
                PipelineTaskCleanup(
                    run_id=rid,
                    state="pending",
                    stop_job=True,
                    requested_at=datetime.now(timezone.utc) - timedelta(minutes=60 - i),
                )
            )
        await s.commit()
    last = run_ids[-1]

    class Failing(Cluster):
        async def clean_up_task_pods(self, run_id, **kw):
            self.cleanups.append({"run_id": run_id, **kw})
            if run_id == last:
                return _result()
            raise RuntimeError("persistent")

    compute = Failing()
    for _ in range(3):
        await _monitor_pass(factory, compute)
        if await _state(factory, last) == "done":
            break
    assert await _state(factory, last) == "done"
    attempted = [c["run_id"] for c in compute.cleanups]
    assert attempted.count(last) == 1
    assert len(attempted) <= 2 * pipeline_task_cleanup.TASK_CLEANUP_BATCH


async def test_a_pass_stops_when_its_time_is_spent(factory, session, admin_user, monkeypatch):
    ids = [await _make_run(session, admin_user, status="cancelled") for _ in range(3)]
    async with factory() as s:
        for rid in ids:
            s.add(
                PipelineTaskCleanup(run_id=rid, state="pending", stop_job=True, requested_at=datetime.now(timezone.utc))
            )
        await s.commit()
    monkeypatch.setattr(pipeline_task_cleanup, "TASK_CLEANUP_PASS_SECONDS", 0.0)
    compute = Cluster()
    await _monitor_pass(factory, compute)
    assert compute.cleanups == []


async def test_each_attempt_asks_for_a_bounded_amount_of_work(factory, run_id, admin_user):
    compute = Cluster(answers=[_result(TaskCleanupOutcome.PENDING, found=3)])
    await _cancel(factory, run_id, admin_user.id, compute)
    call = compute.cleanups[0]
    assert call["max_deletes"] == pipeline_task_cleanup.MAX_DELETES_PER_ATTEMPT
    assert 0 < call["deadline_seconds"] <= pipeline_task_cleanup.ATTEMPT_DEADLINE_SECONDS


async def test_cleanup_stops_after_a_day_and_names_what_to_delete(factory, run_id, admin_user, caplog):
    await _cancel(factory, run_id, admin_user.id, Cluster(answers=[_result(TaskCleanupOutcome.PENDING, found=3)]))
    await _age(factory, run_id, TASK_CLEANUP_GIVE_UP_SECONDS + 60)
    with caplog.at_level(logging.WARNING, logger="bioaf.pipeline_task_cleanup"):
        await _monitor_pass(factory, Cluster(answers=[_result(TaskCleanupOutcome.PENDING, found=3)]))
    assert await _state(factory, run_id) == "abandoned"
    warning = " ".join(r.getMessage() for r in caplog.records if r.name == "bioaf.pipeline_task_cleanup")
    assert f"bioaf.io/run-id={run_id}" in warning and f"bioaf.io/launch-id={LAUNCH}" in warning
    assert "namespace bioaf-pipelines" in warning
    later = Cluster()
    await _monitor_pass(factory, later)
    assert later.cleanups == []


async def test_escalation_still_happens_when_the_runs_identity_became_unusable(factory, run_id, admin_user):
    await _cancel(factory, run_id, admin_user.id, Cluster(answers=[_result(TaskCleanupOutcome.PENDING, found=1)]))
    async with factory() as s:
        run = (await s.execute(select(PipelineRun).where(PipelineRun.id == run_id))).scalar_one()
        run.provider_metadata = {**run.provider_metadata, "job_name": "bioaf-pipeline-81-disagrees"}
        await s.commit()
    await _monitor_pass(factory, Cluster())
    row = await _cleanup(factory, run_id)
    assert row is not None and (row.state, row.last_outcome) == ("pending", "unusable")
    await _age(factory, run_id, TASK_CLEANUP_GIVE_UP_SECONDS + 60)
    await _monitor_pass(factory, Cluster())
    assert await _state(factory, run_id) == "abandoned"


async def test_a_plain_mock_adapter_leaves_the_work_pending(factory, run_id, admin_user):
    """Older callers use mocks with no cleanup support: unknown, not done."""
    compute = Cluster()
    compute.task_cleanup_supported = MagicMock(return_value=MagicMock())  # type: ignore[method-assign]
    await _cancel(factory, run_id, admin_user.id, compute)
    assert await _state(factory, run_id) == "pending"


# --- finding 7: private state ----------------------------------------------------------------------


async def test_cleanup_state_never_appears_in_run_responses(client, admin_token, factory, run_id, admin_user):
    headers = {"Authorization": f"Bearer {admin_token}"}
    compute = Cluster(answers=[_result(TaskCleanupOutcome.PENDING, found=1)])
    p = _patches(compute)
    with p[0], p[1], p[2], p[3], p[4], p[5], p[6]:
        cancelled = await client.post(f"/api/pipeline-runs/{run_id}/cancel", headers=headers)
    assert cancelled.status_code == 200
    assert await _state(factory, run_id) == "pending"

    for settle in (False, True):
        if settle:
            await _monitor_pass(factory, Cluster(answers=[_result()]))
            assert await _state(factory, run_id) == "done"
        bodies = [
            cancelled.text,
            (await client.get(f"/api/pipeline-runs/{run_id}", headers=headers)).text,
            (await client.get("/api/pipeline-runs", headers=headers)).text,
            (await client.get(f"/api/pipeline-runs/{run_id}/provenance", headers=headers)).text,
        ]
        for body in bodies:
            assert "task_cleanup" not in body and "last_attempt_at" not in body
        detail = (await client.get(f"/api/pipeline-runs/{run_id}", headers=headers)).json()
        assert detail["status"] == "cancelled"
