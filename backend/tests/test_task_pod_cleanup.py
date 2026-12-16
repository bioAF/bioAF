"""A cancelled or failed Pipeline Run's leftover task pods are cleaned up, durably and safely.

Deleting the head Job does not remove the task pods Nextflow created (blackbird run 12 left four
Pending pods that would start a pipelines node if capacity opened). When a run with a launch ID is
cancelled or fails, bioAF records a pending cleanup on the run, records how its tasks ended (the
evidence) before anything is deleted, then asks the compute adapter to delete exactly that launch's
task pods. The monitor repeats the cleanup each pass until the head pod can create no more tasks and
none are left, so tasks created during the cancellation, partial failures and backend restarts are
all covered. After 24 hours it stops and tells the operator what to delete. A run without a launch
ID is never cleaned by its run ID alone (owner decision, 2026-12-16): bioAF logs it instead.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.adapters.compute.kubernetes import _job_status_from_dict
from app.models.experiment import Experiment
from app.models.pipeline_run import PipelineRun
from app.services.pipeline_monitor_service import UNSCHEDULABLE_GRACE_SECONDS, PipelineMonitorService
from app.services.pipeline_run_service import PipelineRunService
from app.services.pipeline_task_cleanup import TASK_CLEANUP_GIVE_UP_SECONDS

pytestmark = pytest.mark.asyncio

JOB = "bioaf-pipeline-81-1797388011"
LAUNCH = "2747b41b5d014d51a4cca4af2d99240c"
JOB_UID = "11111111-2222-3333-4444-555555555555"


@pytest_asyncio.fixture
async def factory(db_engine):
    return async_sessionmaker(db_engine, class_=AsyncSession, expire_on_commit=False)


async def _make_run(session, admin_user, *, launch_id=LAUNCH, metadata=None) -> int:
    exp = Experiment(organization_id=admin_user.organization_id, name="Cleanup Exp", status="processing")
    session.add(exp)
    await session.flush()
    meta = {"job_name": JOB, "job_uid": JOB_UID}
    if launch_id:
        meta["launch_id"] = launch_id
    meta.update(metadata or {})
    run = PipelineRun(
        organization_id=admin_user.organization_id,
        experiment_id=exp.id,
        submitted_by_user_id=admin_user.id,
        pipeline_name="nf-core/rnaseq",
        status="running",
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


class Cluster:
    """A compute adapter whose cleanup answers are scripted, recording the order of calls."""

    def __init__(self, status="running", answers=(), scheduling=None):
        self._status = status
        self.answers = list(answers)
        self.events: list[str] = []
        self.cleanups: list[dict] = []
        self.get_task_scheduling = AsyncMock(return_value=scheduling)
        self.get_job_progress = AsyncMock(return_value=MagicMock(processes=[], percent_complete=0.0))
        self.get_job_logs = AsyncMock(return_value="log")

    async def get_job_status(self, job_id, **identity):
        return _job_status_from_dict({"status": self._status})

    async def persist_job_logs(self, job_id, **identity):
        self.events.append("capture")
        return True

    async def cancel_job(self, job_id, **identity):
        self.events.append("cancel")

    async def get_task_terminations(self, run_id, namespace="", *, launch_id=None):
        self.events.append("terminations")
        return [{"pod": "nf-a", "container": "nf-a", "exit_code": 137, "reason": "OOMKilled", "finished_at": None}]

    async def clean_up_task_pods(self, run_id, namespace="", **kw):
        self.events.append("cleanup")
        self.cleanups.append({"run_id": run_id, "namespace": namespace, **kw})
        answer = self.answers.pop(0) if self.answers else {"found": 0, "deleted": 0, "failed": 0, "head_active": False}
        if isinstance(answer, Exception):
            raise answer
        return answer


def _left(found, head_active=False, failed=0):
    return {"found": found, "deleted": found, "failed": failed, "head_active": head_active}


async def _monitor_pass(factory, compute) -> None:
    storage = MagicMock()
    storage.collect_outputs = AsyncMock(return_value=[])
    async with factory() as s:
        with (
            patch("app.services.pipeline_monitor_service.get_compute_adapter", return_value=compute),
            patch("app.services.pipeline_task_cleanup.get_compute_adapter", return_value=compute),
            patch("app.services.pipeline_monitor_service.get_storage_adapter", return_value=storage),
            patch("app.services.experiment_service.ExperimentService.update_status", AsyncMock()),
            patch("app.services.pipeline_output_service.PipelineOutputService.register_nextflow_metadata", AsyncMock()),
            patch(
                "app.services.pipeline_monitor_service.RunOutputLocationService.authorized_uri",
                AsyncMock(return_value="gs://bioaf-results-t/experiments/1/pipeline-runs/81"),
            ),
        ):
            await PipelineMonitorService.sync_run_statuses(s)


async def _cancel(factory, run_id, user_id, compute) -> None:
    async with factory() as s:
        with patch("app.services.pipeline_run_service.get_compute_adapter", return_value=compute):
            await PipelineRunService.cancel_run(s, run_id, user_id)
        await s.commit()


async def _run(factory, run_id) -> PipelineRun:
    async with factory() as s:
        return (await s.execute(select(PipelineRun).where(PipelineRun.id == run_id))).scalar_one()


async def _cleanup_state(factory, run_id) -> dict | None:
    return ((await _run(factory, run_id)).provider_metadata or {}).get("task_cleanup")


async def test_a_cancellation_cleans_up_until_the_head_is_gone_and_no_task_is_left(factory, run_id, admin_user):
    # The head is still shutting down when the cancel deletes the first two tasks.
    cancelling = Cluster(answers=[_left(2, head_active=True)])
    await _cancel(factory, run_id, admin_user.id, cancelling)
    assert cancelling.events.index("cancel") < cancelling.events.index("cleanup")
    assert cancelling.events.index("terminations") < cancelling.events.index("cleanup")
    assert cancelling.cleanups == [
        {"run_id": run_id, "namespace": "bioaf-pipelines", "launch_id": LAUNCH, "job_id": JOB, "job_uid": JOB_UID}
    ]
    assert (await _cleanup_state(factory, run_id))["state"] == "pending"

    # A backend restart later: a new adapter, the state from the database. The head created one more
    # task while it shut down; that one is deleted now.
    after_restart = Cluster(answers=[_left(1)])
    await _monitor_pass(factory, after_restart)
    assert len(after_restart.cleanups) == 1
    assert (await _cleanup_state(factory, run_id))["state"] == "pending"

    # Nothing left and the head can create no more: done, and never asked again.
    confirming = Cluster(answers=[_left(0)])
    await _monitor_pass(factory, confirming)
    state = await _cleanup_state(factory, run_id)
    assert state["state"] == "done"
    idle = Cluster()
    await _monitor_pass(factory, idle)
    assert idle.cleanups == []

    # The evidence was kept: the termination recorded before the first delete is on the run.
    run = await _run(factory, run_id)
    assert run.status == "cancelled"
    assert run.provider_metadata["task_terminations"][0]["reason"] == "OOMKilled"


@pytest.mark.parametrize(
    "failure",
    [RuntimeError("cluster unreachable"), None, {"found": 2, "deleted": 1, "failed": 1, "head_active": False}],
    ids=["raises", "unknown", "partial"],
)
async def test_an_incomplete_cleanup_stays_pending_and_is_retried(factory, run_id, admin_user, failure):
    await _cancel(factory, run_id, admin_user.id, Cluster(answers=[failure]))
    assert (await _cleanup_state(factory, run_id))["state"] == "pending"
    await _monitor_pass(factory, Cluster(answers=[_left(0)]))
    assert (await _cleanup_state(factory, run_id))["state"] == "done"


async def test_an_adapter_whose_cleanup_is_not_awaitable_leaves_it_pending(factory, run_id, admin_user):
    """A plain mock adapter (as older callers use) returns a non-awaitable: unknown, not done."""
    compute = Cluster()
    compute.clean_up_task_pods = MagicMock(return_value=MagicMock())
    await _cancel(factory, run_id, admin_user.id, compute)
    assert (await _cleanup_state(factory, run_id))["state"] == "pending"


async def test_cleanup_stops_after_a_day_and_names_what_to_delete(factory, run_id, admin_user, caplog):
    await _cancel(factory, run_id, admin_user.id, Cluster(answers=[_left(3, head_active=True)]))
    async with factory() as s:
        run = (await s.execute(select(PipelineRun).where(PipelineRun.id == run_id))).scalar_one()
        old = datetime.now(timezone.utc) - timedelta(seconds=TASK_CLEANUP_GIVE_UP_SECONDS + 60)
        meta = dict(run.provider_metadata)
        meta["task_cleanup"] = {**meta["task_cleanup"], "since": old.isoformat()}
        run.provider_metadata = meta
        await s.commit()

    with caplog.at_level(logging.WARNING, logger="bioaf.pipeline_task_cleanup"):
        await _monitor_pass(factory, Cluster(answers=[_left(3)]))
    assert (await _cleanup_state(factory, run_id))["state"] == "abandoned"
    warning = " ".join(r.getMessage() for r in caplog.records if r.name == "bioaf.pipeline_task_cleanup")
    assert f"bioaf.io/run-id={run_id}" in warning and f"bioaf.io/launch-id={LAUNCH}" in warning
    assert "bioaf-pipelines" in warning

    later = Cluster()
    await _monitor_pass(factory, later)
    assert later.cleanups == []


async def test_a_run_without_a_launch_id_is_never_cleaned_by_its_run_id(factory, session, admin_user, caplog):
    legacy = await _make_run(session, admin_user, launch_id=None)
    compute = Cluster()
    with caplog.at_level(logging.WARNING, logger="bioaf.pipeline_task_cleanup"):
        await _cancel(factory, legacy, admin_user.id, compute)
        await _monitor_pass(factory, compute)
    assert compute.cleanups == []
    assert await _cleanup_state(factory, legacy) is None
    warning = " ".join(r.getMessage() for r in caplog.records if r.name == "bioaf.pipeline_task_cleanup")
    assert f"Run {legacy}" in warning and "by hand" in warning


async def test_a_run_with_an_ambiguous_job_record_is_not_cleaned(factory, session, admin_user):
    ambiguous = await _make_run(session, admin_user, metadata={"job_name": "bioaf-pipeline-81-other"})
    compute = Cluster()
    await _cancel(factory, ambiguous, admin_user.id, compute)
    await _monitor_pass(factory, compute)
    assert compute.cleanups == []


async def test_a_run_that_fails_in_the_cluster_is_cleaned_up(factory, run_id):
    compute = Cluster(status="failed", answers=[_left(1, head_active=False)])
    await _monitor_pass(factory, compute)
    run = await _run(factory, run_id)
    assert run.status == "failed"
    assert len(compute.cleanups) == 1
    assert compute.events.index("terminations") < compute.events.index("cleanup")
    assert (await _cleanup_state(factory, run_id))["state"] == "pending"


async def test_an_unschedulable_run_is_cancelled_then_cleaned_up(factory, run_id):
    async with factory() as s:
        run = (await s.execute(select(PipelineRun).where(PipelineRun.id == run_id))).scalar_one()
        since = datetime.now(timezone.utc) - timedelta(seconds=UNSCHEDULABLE_GRACE_SECONDS + 60)
        run.provider_metadata = {**run.provider_metadata, "unschedulable_since": since.isoformat()}
        await s.commit()
    scheduling = {
        "tasks": 4,
        "scheduled": 0,
        "unschedulable": 4,
        "reason": "",
        "message": "Insufficient ephemeral-storage",
    }
    compute = Cluster(answers=[_left(4, head_active=True)], scheduling=scheduling)
    await _monitor_pass(factory, compute)
    assert (await _run(factory, run_id)).status == "failed"
    assert compute.events.index("cancel") < compute.events.index("cleanup")
    assert (await _cleanup_state(factory, run_id))["state"] == "pending"


async def test_a_completed_run_is_not_cleaned_up(factory, run_id):
    compute = Cluster(status="completed")
    await _monitor_pass(factory, compute)
    assert (await _run(factory, run_id)).status == "completed"
    assert compute.cleanups == []
    assert await _cleanup_state(factory, run_id) is None
