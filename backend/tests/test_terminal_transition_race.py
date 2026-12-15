"""Cancellation and completion race for one run: exactly one wins, and only the winner acts.

Review finding 2: with two sessions, a monitor pass that read the run as running and then got a
stale "completed" answer overwrote a cancellation committed in between, wrote both audit entries,
captured twice and ran completion effects. Both owners now move the run out of running/pending in
one conditional update; the loser sees the winner's state and does nothing. Cancelling a run that
has already finished leaves it as it is (owner decision, 2026-12-14).
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import selectinload

from app.adapters.compute.kubernetes import _job_status_from_dict
from app.models.audit_log import AuditLog
from app.models.experiment import Experiment
from app.models.pipeline_run import PipelineRun
from app.services.pipeline_monitor_service import PipelineMonitorService
from app.services.pipeline_run_service import PipelineRunService

pytestmark = pytest.mark.asyncio

JOB = "bioaf-pipeline-71-1765700000"


@pytest_asyncio.fixture
async def factory(db_engine):
    return async_sessionmaker(db_engine, class_=AsyncSession, expire_on_commit=False)


@pytest_asyncio.fixture
async def run_id(session, admin_user):
    exp = Experiment(organization_id=admin_user.organization_id, name="Race Exp", status="processing")
    session.add(exp)
    await session.flush()
    run = PipelineRun(
        organization_id=admin_user.organization_id,
        experiment_id=exp.id,
        submitted_by_user_id=admin_user.id,
        pipeline_name="nf-core/rnaseq",
        status="running",
        compute_job_ref=JOB,
        k8s_job_name=JOB,
        provider_metadata={"job_name": JOB},
    )
    session.add(run)
    await session.commit()
    return run.id


class _Compute:
    def __init__(self, status: str, gate: asyncio.Event | None = None):
        self._status = status
        self._gate = gate
        self.persist_calls = 0
        self.cancel_calls = 0
        self.get_task_scheduling = AsyncMock(return_value=None)
        self.get_task_terminations = AsyncMock(return_value=None)
        self.get_job_progress = AsyncMock(return_value=MagicMock(processes=[], percent_complete=0.0))
        self.get_job_logs = AsyncMock(return_value="log")

    async def get_job_status(self, job_id):
        if self._gate is not None:
            await self._gate.wait()
        return _job_status_from_dict({"status": self._status})

    async def persist_job_logs(self, job_id, **identity):
        self.persist_calls += 1
        return True

    async def cancel_job(self, job_id):
        self.cancel_calls += 1


async def _monitor_pass(factory, compute, metadata) -> None:
    """One monitor pass in its own session, as the 30-second task runs it."""
    storage = MagicMock()
    storage.collect_outputs = AsyncMock(return_value=[])
    async with factory() as s:
        with (
            patch("app.services.pipeline_monitor_service.get_compute_adapter", return_value=compute),
            patch("app.services.pipeline_monitor_service.get_storage_adapter", return_value=storage),
            patch("app.services.experiment_service.ExperimentService.update_status", AsyncMock()),
            patch("app.services.pipeline_output_service.PipelineOutputService.register_nextflow_metadata", metadata),
            patch(
                "app.services.pipeline_monitor_service.RunOutputLocationService.authorized_uri",
                AsyncMock(return_value="gs://bioaf-results-t/experiments/1/pipeline-runs/71"),
            ),
        ):
            await PipelineMonitorService.sync_run_statuses(s)


async def _cancel(factory, run_id, user_id, compute) -> PipelineRun:
    async with factory() as s:
        with patch("app.services.pipeline_run_service.get_compute_adapter", return_value=compute):
            run = await PipelineRunService.cancel_run(s, run_id, user_id)
        await s.commit()
        return run


async def _state(factory, run_id) -> tuple[str, list[str]]:
    async with factory() as s:
        status = (await s.execute(select(PipelineRun.status).where(PipelineRun.id == run_id))).scalar_one()
        actions = (
            await s.execute(
                select(AuditLog.action)
                .where(AuditLog.entity_type == "pipeline_run", AuditLog.entity_id == run_id)
                .order_by(AuditLog.id)
            )
        ).scalars()
        return status, list(actions)


@pytest.mark.parametrize("observed", ["completed", "failed"])
async def test_a_cancellation_committed_during_a_stale_monitor_pass_stands(factory, run_id, admin_user, observed):
    gate = asyncio.Event()
    monitor_compute = _Compute(observed, gate)
    cancel_compute = _Compute(observed)
    metadata = AsyncMock()

    monitor = asyncio.create_task(_monitor_pass(factory, monitor_compute, metadata))
    await asyncio.sleep(0.2)  # the monitor has selected the run as running and waits on its status
    await _cancel(factory, run_id, admin_user.id, cancel_compute)
    gate.set()  # now it learns the (stale) terminal status
    await monitor

    status, actions = await _state(factory, run_id)
    assert status == "cancelled"
    assert actions == ["cancel"]
    assert cancel_compute.persist_calls == 1 and cancel_compute.cancel_calls == 1
    assert monitor_compute.persist_calls == 0
    metadata.assert_not_awaited()


async def test_cancelling_after_the_monitor_finished_the_run_changes_nothing(factory, run_id, admin_user):
    monitor_compute = _Compute("completed")
    metadata = AsyncMock()
    await _monitor_pass(factory, monitor_compute, metadata)

    cancel_compute = _Compute("completed")
    run = await _cancel(factory, run_id, admin_user.id, cancel_compute)

    status, actions = await _state(factory, run_id)
    assert status == run.status == "completed"
    assert actions == ["complete"]
    assert cancel_compute.persist_calls == 0 and cancel_compute.cancel_calls == 0
    metadata.assert_awaited_once()


async def test_a_monitor_pass_after_the_cancellation_committed_does_not_select_the_run(factory, run_id, admin_user):
    """A restarted monitor sees the committed cancellation: terminal rows are never replayed."""
    await _cancel(factory, run_id, admin_user.id, _Compute("running"))
    monitor_compute = _Compute("completed")
    await _monitor_pass(factory, monitor_compute, AsyncMock())
    status, actions = await _state(factory, run_id)
    assert (status, actions) == ("cancelled", ["cancel"])
    assert monitor_compute.persist_calls == 0


async def test_a_slow_capture_during_cancellation_still_wins_over_the_monitor(factory, run_id, admin_user):
    """The cancellation's claim is made before its capture, so a monitor arriving meanwhile loses."""
    release = asyncio.Event()

    class SlowCapture(_Compute):
        async def persist_job_logs(self, job_id, **identity):
            self.persist_calls += 1
            await release.wait()
            return True

    cancel_compute = SlowCapture("running")
    cancelling = asyncio.create_task(_cancel(factory, run_id, admin_user.id, cancel_compute))
    await asyncio.sleep(0.2)
    monitor_compute = _Compute("completed")
    monitor = asyncio.create_task(_monitor_pass(factory, monitor_compute, AsyncMock()))
    await asyncio.sleep(0.2)
    release.set()
    await cancelling
    await monitor
    status, actions = await _state(factory, run_id)
    assert (status, actions) == ("cancelled", ["cancel"])
    assert monitor_compute.persist_calls == 0
