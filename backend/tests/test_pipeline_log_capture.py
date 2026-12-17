"""The head pod's log is captured once, bounded, by the owners that already end a run.

One capture operation serves completion, user cancellation and the unschedulable failure. It is
admitted as a background storage write (honoring paused writes), passes the run's recorded identity,
checks both a False answer and an exception, and is bounded so a slow or broken save cannot strand
compute, delay cancellation indefinitely or hide the run's outcome.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio
from sqlalchemy import select

from app.models.audit_log import AuditLog
from app.models.experiment import Experiment
from app.models.pipeline_run import PipelineRun
from app.services import pipeline_log_capture
from app.services.pipeline_monitor_service import UNSCHEDULABLE_GRACE_SECONDS, PipelineMonitorService
from app.services.pipeline_run_service import PipelineRunService

pytestmark = pytest.mark.asyncio

JOB = "bioaf-pipeline-61-1765700000"


@pytest_asyncio.fixture
async def run(session, admin_user):
    exp = Experiment(organization_id=admin_user.organization_id, name="Capture Exp", status="processing")
    session.add(exp)
    await session.flush()
    r = PipelineRun(
        organization_id=admin_user.organization_id,
        experiment_id=exp.id,
        submitted_by_user_id=admin_user.id,
        pipeline_name="nf-core/rnaseq",
        status="running",
        compute_job_ref=JOB,
        k8s_job_name=JOB,
        k8s_namespace="bioaf-pipelines",
        provider_metadata={"job_name": JOB, "namespace": "bioaf-pipelines"},
    )
    session.add(r)
    await session.flush()
    await session.commit()
    return r


class _Compute:
    """Records the order of capture and cancellation; each can be made to fail or hang."""

    def __init__(self, *, persist=True, persist_error=None, persist_hangs=False, cancel_error=None):
        self.events: list[tuple] = []
        self._persist = persist
        self._persist_error = persist_error
        self._persist_hangs = persist_hangs
        self._cancel_error = cancel_error
        self.get_job_status = AsyncMock()
        self.get_task_scheduling = AsyncMock(return_value=None)
        self.get_task_terminations = AsyncMock(return_value=None)
        self.get_job_progress = AsyncMock(return_value=MagicMock(processes=[], percent_complete=0.0))
        self.get_job_logs = AsyncMock(return_value="")

    async def persist_job_logs(self, job_id, **identity):
        self.events.append(("persist", job_id, identity))
        if self._persist_hangs:
            await asyncio.sleep(30)
        if self._persist_error is not None:
            raise self._persist_error
        return self._persist

    async def cancel_job(self, job_id, **identity):
        self.events.append(("cancel", job_id))
        self.cancel_identity = identity
        if self._cancel_error is not None:
            raise self._cancel_error


async def _audit_actions(session, run_id) -> list[str]:
    rows = await session.execute(
        select(AuditLog.action).where(AuditLog.entity_type == "pipeline_run", AuditLog.entity_id == run_id)
    )
    return list(rows.scalars().all())


# -- the capture operation itself ----------------------------------------------------------------


async def test_capture_passes_the_recorded_identity(run):
    compute = _Compute()
    assert await pipeline_log_capture.capture_run_log(run, compute) is True
    assert compute.events == [("persist", JOB, {"run_id": run.id, "namespace": "bioaf-pipelines"})]


@pytest.mark.parametrize(
    "compute",
    [_Compute(persist=False), _Compute(persist_error=RuntimeError("storage said no"))],
    ids=["false", "exception"],
)
async def test_an_unsaved_log_is_reported_not_raised(run, compute, caplog):
    assert await pipeline_log_capture.capture_run_log(run, compute) is False
    assert any("was not saved" in r.getMessage() for r in caplog.records)
    assert not any("storage said no" in r.getMessage() for r in caplog.records)


async def test_a_hanging_save_is_bounded(run, monkeypatch):
    monkeypatch.setattr(pipeline_log_capture, "CAPTURE_TIMEOUT_SECONDS", 0.05)
    started = asyncio.get_running_loop().time()
    assert await pipeline_log_capture.capture_run_log(run, _Compute(persist_hangs=True)) is False
    assert asyncio.get_running_loop().time() - started < 5


async def test_paused_storage_writes_skip_the_capture(run, monkeypatch):
    from app.services import storage_write_admission

    async def paused():
        return True

    monkeypatch.setattr(storage_write_admission, "_paused_now", paused)
    compute = _Compute()
    assert await pipeline_log_capture.capture_run_log(run, compute) is False
    assert compute.events == []


async def test_conflicting_identity_captures_nothing(run):
    run.k8s_job_name = "bioaf-pipeline-62-1765700000"
    compute = _Compute()
    assert await pipeline_log_capture.capture_run_log(run, compute) is False
    assert compute.events == []


# -- user cancellation ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "compute",
    [_Compute(), _Compute(persist=False), _Compute(persist_error=RuntimeError("x")), _Compute(persist_hangs=True)],
    ids=["saved", "false", "exception", "hangs"],
)
async def test_cancel_captures_first_then_cancels_whatever_the_capture_did(
    session, admin_user, run, compute, monkeypatch
):
    monkeypatch.setattr(pipeline_log_capture, "CAPTURE_TIMEOUT_SECONDS", 0.05)
    with patch("app.services.pipeline_run_service.get_compute_adapter", return_value=compute):
        cancelled = await PipelineRunService.cancel_run(session, run.id, admin_user.id)
    assert [e[0] for e in compute.events] == ["persist", "cancel"]
    assert cancelled.status == "cancelled"
    assert "cancel" in await _audit_actions(session, run.id)


async def test_cancel_does_not_run_completion_or_register_outputs(session, admin_user, run):
    compute = _Compute()
    with (
        patch("app.services.pipeline_run_service.get_compute_adapter", return_value=compute),
        patch.object(PipelineMonitorService, "_handle_completion", AsyncMock()) as completion,
        patch("app.services.pipeline_output_service.PipelineOutputService.register_outputs", AsyncMock()) as register,
    ):
        await PipelineRunService.cancel_run(session, run.id, admin_user.id)
    completion.assert_not_awaited()
    register.assert_not_awaited()


# -- normal completion ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "compute",
    [_Compute(), _Compute(persist=False), _Compute(persist_error=RuntimeError("x")), _Compute(persist_hangs=True)],
    ids=["saved", "false", "exception", "hangs"],
)
async def test_completion_effects_happen_whatever_the_capture_did(session, run, compute, monkeypatch):
    monkeypatch.setattr(pipeline_log_capture, "CAPTURE_TIMEOUT_SECONDS", 0.05)
    run.status = "completed"
    storage = MagicMock()
    storage.collect_outputs = AsyncMock(return_value=[])
    with (
        patch("app.services.pipeline_monitor_service.get_compute_adapter", return_value=compute),
        patch("app.services.pipeline_monitor_service.get_storage_adapter", return_value=storage),
        patch("app.services.experiment_service.ExperimentService.update_status", AsyncMock()) as advance,
        patch(
            "app.services.pipeline_output_service.PipelineOutputService.register_nextflow_metadata", AsyncMock()
        ) as metadata,
        patch(
            "app.services.pipeline_monitor_service.RunOutputLocationService.authorized_uri",
            AsyncMock(return_value="gs://bioaf-results-t/experiments/1/pipeline-runs/61"),
        ),
    ):
        await PipelineMonitorService._handle_completion(session, run)
    assert [e[0] for e in compute.events] == ["persist"]
    advance.assert_awaited_once()
    storage.collect_outputs.assert_awaited_once()
    metadata.assert_awaited_once()
    assert "complete" in await _audit_actions(session, run.id)


# -- continuously unschedulable ------------------------------------------------------------------


def _unschedulable_compute(**kw) -> _Compute:
    compute = _Compute(**kw)
    compute.get_job_status = AsyncMock(return_value=MagicMock(status="running", provider_details={}))
    compute.get_task_scheduling = AsyncMock(
        return_value={"tasks": 3, "scheduled": 0, "unschedulable": 3, "reason": "quota_exceeded", "message": "quota"}
    )
    return compute


@pytest.mark.parametrize("cancel_error", [None, RuntimeError("cluster unreachable")], ids=["cancelled", "cancel-fails"])
async def test_unschedulable_captures_once_before_deleting_and_still_completes(session, run, cancel_error):
    started = datetime.now(timezone.utc) - timedelta(seconds=UNSCHEDULABLE_GRACE_SECONDS + 60)
    run.provider_metadata = {**run.provider_metadata, "unschedulable_since": started.isoformat()}
    compute = _unschedulable_compute(cancel_error=cancel_error)
    storage = MagicMock()
    storage.collect_outputs = AsyncMock(return_value=[])
    with (
        patch("app.services.pipeline_monitor_service.get_compute_adapter", return_value=compute),
        patch("app.services.pipeline_monitor_service.get_storage_adapter", return_value=storage),
        patch("app.services.experiment_service.ExperimentService.update_status", AsyncMock()),
    ):
        await PipelineMonitorService._sync_k8s_run(session, run, JOB)
    assert [e[0] for e in compute.events] == ["persist", "cancel"]
    assert run.status == "failed"
    assert run.failure_reason == "quota_exceeded"
    assert "complete" in await _audit_actions(session, run.id)


# -- the recorded identity reaches cancellation and status (follow-up review finding 2) ----------


async def test_cancel_passes_the_recorded_identity(session, admin_user, run):
    run.provider_metadata = {**run.provider_metadata, "job_uid": "uid-61"}
    await session.commit()
    compute = _Compute()
    with patch("app.services.pipeline_run_service.get_compute_adapter", return_value=compute):
        await PipelineRunService.cancel_run(session, run.id, admin_user.id)
    assert compute.cancel_identity == {"run_id": run.id, "namespace": "bioaf-pipelines", "job_uid": "uid-61"}


async def test_cancel_with_a_conflicting_record_deletes_nothing_but_still_cancels(session, admin_user, run):
    run.k8s_job_name = "bioaf-pipeline-62-1765700000"
    await session.commit()
    compute = _Compute()
    with patch("app.services.pipeline_run_service.get_compute_adapter", return_value=compute):
        cancelled = await PipelineRunService.cancel_run(session, run.id, admin_user.id)
    assert compute.events == []
    assert cancelled.status == "cancelled"


async def test_status_polling_records_the_verified_uid_of_an_in_flight_run(session, run):
    compute = _Compute()
    compute.get_job_status = AsyncMock(
        return_value=MagicMock(status="running", provider_details={"job_uid": "uid-verified"})
    )
    with patch("app.services.pipeline_monitor_service.get_compute_adapter", return_value=compute):
        await PipelineMonitorService._sync_k8s_run(session, run, JOB)
    assert run.provider_metadata["job_uid"] == "uid-verified"
    assert compute.get_job_status.await_args.kwargs == {"run_id": run.id, "namespace": "bioaf-pipelines"}


async def test_a_status_of_another_launch_changes_nothing(session, run):
    compute = _Compute()
    compute.get_job_status = AsyncMock(side_effect=RuntimeError("job belongs to another launch"))
    with patch("app.services.pipeline_monitor_service.get_compute_adapter", return_value=compute):
        await PipelineMonitorService._sync_k8s_run(session, run, JOB)
    assert run.status == "running"
    assert compute.events == []


# -- disagreeing handles are still polled under the run's identity (third review, finding 1) -----


def _real_adapter(mode_adapter_factory, monkeypatch, job_label: str, job_uid: str):
    from types import SimpleNamespace

    from app.adapters.compute.kubernetes import KubernetesComputeProvider
    from app.settings_contract import ComputeMode

    job = SimpleNamespace(
        metadata=SimpleNamespace(name=JOB, uid=job_uid, labels={"bioaf.io/pipeline-run": job_label}),
        status=SimpleNamespace(conditions=[SimpleNamespace(type="Complete", status="True")], active=None),
    )
    batch, core = MagicMock(), MagicMock()
    batch.read_namespaced_job.return_value = job
    core.list_namespaced_pod.return_value = SimpleNamespace(items=[])
    adapter = mode_adapter_factory(KubernetesComputeProvider, mode=ComputeMode.KUBERNETES)
    adapter._cluster_config = {}
    monkeypatch.setattr(adapter, "_get_k8s_batch_client", lambda: batch)
    monkeypatch.setattr(adapter, "_get_k8s_core_client", lambda: core)
    monkeypatch.setattr(adapter, "get_task_scheduling", AsyncMock(return_value=None))
    monkeypatch.setattr(adapter, "get_task_terminations", AsyncMock(return_value=None))
    return adapter


@pytest.mark.parametrize(
    "job_label,job_uid,completes",
    [
        ("self", "uid-61", True),  # the run's own launch: polled and finished
        ("self", "uid-other", False),  # another launch's UID
        ("99", "uid-61", False),  # another run's label
    ],
)
async def test_disagreeing_handles_are_polled_only_under_the_runs_identity(
    session, run, mode_adapter_factory, monkeypatch, job_label, job_uid, completes
):
    run.k8s_job_name = "bioaf-pipeline-62-1765700000"  # disagrees with compute_job_ref
    run.provider_metadata = {**run.provider_metadata, "job_uid": "uid-61"}
    await session.commit()
    adapter = _real_adapter(
        mode_adapter_factory, monkeypatch, str(run.id) if job_label == "self" else job_label, job_uid
    )
    collect = AsyncMock(return_value=[])
    storage = MagicMock()
    storage.collect_outputs = collect
    with (
        patch("app.services.pipeline_monitor_service.get_compute_adapter", return_value=adapter),
        patch("app.services.pipeline_monitor_service.get_storage_adapter", return_value=storage),
        patch("app.services.experiment_service.ExperimentService.update_status", AsyncMock()),
    ):
        await PipelineMonitorService._sync_k8s_run(session, run, JOB)
    assert (run.status == "completed") is completes
    assert ("complete" in await _audit_actions(session, run.id)) is completes
    if not completes:
        collect.assert_not_awaited()


async def test_task_evidence_is_read_for_this_launch_only(session, run):
    """Fourth review, finding 5: a stale task of an earlier launch with this run number never counts."""
    launch = "e" * 32
    run.provider_metadata = {**run.provider_metadata, "launch_id": launch}
    await session.commit()
    compute = _Compute()
    compute.get_job_status = AsyncMock(return_value=MagicMock(status="running", provider_details={}))
    with patch("app.services.pipeline_monitor_service.get_compute_adapter", return_value=compute):
        await PipelineMonitorService._sync_k8s_run(session, run, JOB)
    scope = {"namespace": "bioaf-pipelines", "launch_id": launch}
    assert compute.get_task_scheduling.await_args.kwargs == scope
    assert compute.get_task_terminations.await_args.kwargs == scope


@pytest.mark.parametrize(
    "fields,scope",
    [
        ({"k8s_job_name": "bioaf-pipeline-62-1765700000"}, None),  # disagreeing names, no launch id
        ({"provider_metadata": {"job_name": JOB, "launch_id": "not-a-launch-id"}}, None),  # malformed launch id
        (
            {
                "k8s_job_name": "bioaf-pipeline-62-1765700000",
                "provider_metadata": {"job_name": JOB, "launch_id": "f" * 32},
            },
            {"launch_id": "f" * 32, "namespace": "bioaf-pipelines"},
        ),  # disagreeing names, but an independently valid launch id
    ],
    ids=["conflict", "malformed-launch", "conflict-with-launch"],
)
async def test_an_ambiguous_record_never_widens_task_queries(session, run, fields, scope):
    """Fifth review, finding 2: an unusable record skips task evidence instead of querying by run number."""
    for key, value in fields.items():
        setattr(run, key, value)
    await session.commit()
    compute = _Compute()
    compute.get_job_status = AsyncMock(return_value=MagicMock(status="running", provider_details={}))
    with patch("app.services.pipeline_monitor_service.get_compute_adapter", return_value=compute):
        await PipelineMonitorService._sync_k8s_run(session, run, JOB)
    if scope is None:
        compute.get_task_scheduling.assert_not_awaited()
        compute.get_task_terminations.assert_not_awaited()
    else:
        assert compute.get_task_scheduling.await_args.kwargs == scope
        assert compute.get_task_terminations.await_args.kwargs == scope
    assert run.status == "running"
