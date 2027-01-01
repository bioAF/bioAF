"""Credentials stay out of the head pod's output and out of the diagnostics bioAF generates.

The head pod prints its generated Nextflow config before running, so that config reaches the pod log,
the saved log and failure excerpts. It names the credential Secret and mount path, never a credential
value, even when credentials are configured. bioAF's own diagnostic records about retained reads,
saves and captures carry the error class only: a provider's message can carry a signed URL or a key.
Workload text itself is preserved as written (the stage 2 compatibility check found no application
secret reaching it, so no filter rewrites it).
"""

from __future__ import annotations

import logging

import pytest

from app.adapters.compute.kubernetes import KubernetesComputeProvider
from app.adapters.job_specs import NextflowJobSpec
from app.adapters.storage.retained_text import read_retained_text, save_retained_text
from app.settings_contract import ComputeMode

MARKER_KEY = "SYNTHETIC-PRIVATE-KEY-6f1c"
MARKER_URL = "https://storage.example/o?X-Goog-Signature=SYNTHETIC-SIG-9a2b"


def _spec() -> NextflowJobSpec:
    return NextflowJobSpec(
        run_id=12,
        pipeline_key="nf-core/rnaseq",
        pipeline_source="nf-core/rnaseq",
        pipeline_version="3.14.0",
        parameters={"genome": "GRCh38"},
        sample_sheet="sample\n",
        experiment_id=4,
    )


@pytest.mark.parametrize("has_gcs_secret", [True, False])
def test_the_printed_nextflow_config_carries_no_credential_value(mode_adapter_factory, has_gcs_secret):
    adapter = mode_adapter_factory(KubernetesComputeProvider, mode=ComputeMode.KUBERNETES)
    adapter._cluster_config = {
        "raw_bucket_name": "bioaf-raw-x",
        "results_bucket_name": "bioaf-results-x",
        "gcp_service_account_key": f'{{"private_key": "{MARKER_KEY}"}}',
        "pipeline_runner_role_arn": "arn:aws:iam::123456789012:role/runner",
    }
    from app.adapters.storage.gcs import GcsStorageProvider

    launch = adapter._resolve_nextflow_launch(
        _spec(),
        "bioaf-pipeline-12-1765700000",
        has_gcs_secret,
        False,
        GcsStorageProvider(),
        cfg=adapter._cluster_config,
    )
    printed = launch.config + "\n" + " ".join(launch.command)
    assert MARKER_KEY not in printed
    if has_gcs_secret:
        assert "/secrets/gcp/key.json" in launch.config  # a path, not the key


class _Leaky:
    """A storage adapter whose every failure message carries a signed URL."""

    def build_uri(self, bucket, key):
        return f"gs://{bucket}/{key}"

    async def read_current(self, uri, *, max_bytes):
        raise ConnectionError(f"reset while reading {MARKER_URL}")

    async def write_bytes_create_only(self, uri, data, *, content_type="application/octet-stream"):
        raise ConnectionError(f"lost reply from {MARKER_URL}")


@pytest.mark.asyncio
async def test_retained_read_and_save_records_carry_no_provider_message(caplog):
    caplog.set_level(logging.DEBUG)
    await read_retained_text(_Leaky(), "gs://b/nextflow-traces/j/pipeline.log")
    await save_retained_text(_Leaky(), "gs://b/nextflow-traces/j/pipeline.log", b"log")
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "error_type=ConnectionError" in text
    assert MARKER_URL not in text and "SYNTHETIC-SIG" not in text


def test_workload_text_is_preserved_as_written():
    """A log line that merely looks like a credential is the scientist's own text and is kept."""
    from app.services.pipeline_monitor_service import PipelineMonitorService

    log = "sample token=AAAA-not-a-secret\nERROR ~ Error executing process > 'STAR (s1)'\nexit 1\n"
    assert PipelineMonitorService._failure_excerpt(log) == "ERROR ~ Error executing process > 'STAR (s1)'\nexit 1\n"


# -- provider messages at the monitor, registration and cancellation boundaries (review finding 8)


@pytest.mark.asyncio
async def test_provider_error_text_reaches_no_log_message_or_event(session, admin_user, caplog):
    from unittest.mock import AsyncMock, MagicMock, patch

    from app.adapters.compute.kubernetes import _job_status_from_dict
    from app.models.experiment import Experiment
    from app.models.pipeline_run import PipelineRun
    from app.platform.platform_config_service import PlatformConfigService
    from app.services import post_commit_events
    from app.services.pipeline_monitor_service import PipelineMonitorService

    caplog.set_level(logging.DEBUG)
    await PlatformConfigService.set(session, "raw_bucket_name", "bioaf-raw-x")
    exp = Experiment(organization_id=admin_user.organization_id, name="Leak Exp", status="processing")
    session.add(exp)
    await session.flush()
    run = PipelineRun(
        organization_id=admin_user.organization_id,
        experiment_id=exp.id,
        pipeline_name="nf-core/rnaseq",
        status="running",
        compute_job_ref="bioaf-pipeline-5-1765700000",
        k8s_job_name="bioaf-pipeline-5-1765700000",
    )
    session.add(run)
    await session.commit()

    leak = ConnectionError(f"provider said {MARKER_URL}")
    compute = MagicMock()
    compute.get_job_status = AsyncMock(return_value=_job_status_from_dict({"status": "completed"}))
    compute.get_task_scheduling = AsyncMock(side_effect=leak)
    compute.get_task_terminations = AsyncMock(side_effect=leak)
    compute.get_job_progress = AsyncMock(side_effect=leak)
    compute.persist_job_logs = AsyncMock(side_effect=leak)
    compute.cancel_job = AsyncMock(side_effect=leak)
    storage = MagicMock()
    storage.build_uri = lambda b, k: f"gs://{b}/{k}"
    storage.parse_uri = lambda u: (u.split("/")[2], u.split("/", 3)[3])
    storage.collect_outputs = AsyncMock(side_effect=leak)
    storage.inspect_object = AsyncMock(side_effect=leak)
    storage.get_object_metadata = AsyncMock(side_effect=leak)
    events = []
    with (
        patch("app.services.pipeline_monitor_service.get_compute_adapter", return_value=compute),
        patch("app.services.pipeline_monitor_service.get_storage_adapter", return_value=storage),
        patch("app.adapters.registry.get_storage_adapter", return_value=storage),
        patch("app.services.experiment_service.ExperimentService.update_status", AsyncMock(side_effect=leak)),
        patch.object(post_commit_events, "defer_event", lambda s, t, p: events.append(p)),
        patch("app.services.pipeline_monitor_service.defer_event", lambda s, t, p: events.append(p)),
    ):
        await PipelineMonitorService.sync_run_statuses(session)

    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "SYNTHETIC-SIG" not in text
    assert all("SYNTHETIC-SIG" not in str(e) for e in events)
    refreshed = (
        await session.execute(__import__("sqlalchemy").select(PipelineRun).where(PipelineRun.id == run.id))
    ).scalar_one()
    assert "SYNTHETIC-SIG" not in (refreshed.error_message or "")


@pytest.mark.asyncio
async def test_a_signed_url_in_a_metadata_check_failure_is_not_logged(session, admin_user, caplog):
    from unittest.mock import AsyncMock, MagicMock, patch

    from app.services.pipeline_output_service import _check_gcs_blobs

    caplog.set_level(logging.DEBUG)
    storage = MagicMock()
    storage.get_object_metadata = AsyncMock(side_effect=ConnectionError(f"HEAD {MARKER_URL} failed"))
    with patch("app.adapters.registry.get_storage_adapter", return_value=storage):
        assert await _check_gcs_blobs([{"gcs_uri": "gs://b/nextflow-reports/j/report.html"}]) == {}
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "SYNTHETIC-SIG" not in text
    assert "error_type=ConnectionError" in text


# -- the failure path (follow-up review findings 3 and 6) ----------------------------------------


async def _failing_run(session, admin_user, log_text: str):
    from unittest.mock import AsyncMock, MagicMock, patch

    from app.adapters.compute.kubernetes import _job_status_from_dict
    from app.models.experiment import Experiment
    from app.models.pipeline_run import PipelineRun
    from app.services import post_commit_events
    from app.services.pipeline_monitor_service import PipelineMonitorService

    exp = Experiment(organization_id=admin_user.organization_id, name="Fail Exp", status="processing")
    session.add(exp)
    await session.flush()
    run = PipelineRun(
        organization_id=admin_user.organization_id,
        experiment_id=exp.id,
        submitted_by_user_id=admin_user.id,
        pipeline_name="nf-core/rnaseq",
        status="running",
        compute_job_ref="bioaf-pipeline-8-1765700000",
        k8s_job_name="bioaf-pipeline-8-1765700000",
        progress_json={
            "total_processes": 2,
            "completed": 1,
            "running": 1,
            "failed": 0,
            "cached": 0,
            "percent_complete": 50.0,
        },
    )
    session.add(run)
    await session.commit()
    compute = MagicMock()
    compute.get_job_status = AsyncMock(return_value=_job_status_from_dict({"status": "failed"}))
    compute.get_task_scheduling = AsyncMock(return_value=None)
    compute.get_task_terminations = AsyncMock(return_value=None)
    compute.get_job_progress = AsyncMock(return_value=MagicMock(processes=[], percent_complete=0.0))
    compute.get_job_logs = AsyncMock(return_value=log_text)
    compute.persist_job_logs = AsyncMock(return_value=True)
    storage = MagicMock()
    storage.collect_outputs = AsyncMock(return_value=[])
    events: list[dict] = []
    with (
        patch("app.services.pipeline_monitor_service.get_compute_adapter", return_value=compute),
        patch("app.services.pipeline_monitor_service.get_storage_adapter", return_value=storage),
        patch("app.services.experiment_service.ExperimentService.update_status", AsyncMock()),
        patch("app.services.pipeline_monitor_service.defer_event", lambda s, t, p: events.append(p)),
        patch.object(post_commit_events, "defer_event", lambda s, t, p: events.append(p)),
        patch(
            "app.services.pipeline_monitor_service.RunOutputLocationService.authorized_uri",
            AsyncMock(return_value="gs://bioaf-results-t/experiments/1/pipeline-runs/8"),
        ),
    ):
        await PipelineMonitorService.sync_run_statuses(session)
    return run.id, events


@pytest.mark.asyncio
async def test_a_failure_log_with_a_nul_still_fails_the_run(session, admin_user):
    from sqlalchemy import select

    from app.models.audit_log import AuditLog
    from app.models.pipeline_run import PipelineRun

    run_id, _ = await _failing_run(session, admin_user, "ERROR ~ Error executing process\x00 > 'STAR'\nexit 1\n")
    run = (await session.execute(select(PipelineRun).where(PipelineRun.id == run_id))).scalar_one()
    await session.refresh(run)
    assert run.status == "failed"
    assert "\x00" not in run.error_message
    assert run.error_message.startswith("ERROR ~ Error executing process")
    actions = (
        (
            await session.execute(
                select(AuditLog.action).where(AuditLog.entity_type == "pipeline_run", AuditLog.entity_id == run_id)
            )
        )
        .scalars()
        .all()
    )
    assert "complete" in actions


@pytest.mark.asyncio
async def test_the_failure_event_carries_no_workload_excerpt(session, admin_user):
    """Owner decision (2026-12-14): notifications point to the run page; the run page keeps the excerpt."""
    from sqlalchemy import select

    from app.models.pipeline_run import PipelineRun

    run_id, events = await _failing_run(session, admin_user, f"ERROR ~ upload to {MARKER_URL} failed\n")
    failed = [e for e in events if e.get("event_type") == "pipeline.failed" or "failed" in str(e.get("title", ""))]
    assert failed
    assert all("SYNTHETIC-SIG" not in str(e) for e in events)
    run = (await session.execute(select(PipelineRun).where(PipelineRun.id == run_id))).scalar_one()
    await session.refresh(run)
    assert "SYNTHETIC-SIG" in run.error_message  # the run page still shows the workload's own text
