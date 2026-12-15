"""Tests for pipeline monitor handling of custom pipeline runs.

Custom pipelines (PipelineRun.custom_pipeline_version_id is not None)
share the K8s polling path with Nextflow but skip trace parsing,
detect their own report artifacts, and may serve a user-provided
log file in place of pod stdout/stderr.
"""

from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import pytest

from app.adapters.compute.kubernetes import _job_status_from_dict
import pytest_asyncio
from sqlalchemy import select

from app.adapters.models import StoredObject
from app.adapters.storage.retained_text import RetainedOutcome, RetainedText
from app.models.custom_pipeline import CustomPipeline
from app.models.custom_pipeline_version import CustomPipelineVersion
from app.models.environment import Environment
from app.models.environment_version import EnvironmentVersion
from app.models.experiment import Experiment
from app.models.pipeline_process import PipelineProcess
from app.models.pipeline_run import PipelineRun
from app.services.pipeline_monitor_service import (
    PipelineMonitorService,
    _find_custom_log,
    _find_custom_report,
)


@pytest_asyncio.fixture
async def env_version(session, admin_user):
    env = Environment(
        name="Custom Monitor Env",
        organization_id=admin_user.organization_id,
        created_by_user_id=admin_user.id,
        environment_type="pipeline",
    )
    session.add(env)
    await session.flush()
    version = EnvironmentVersion(
        environment_id=env.id,
        version_number=1,
        status="ready",
        definition_format="conda",
        definition_content="name: env\n",
        image_uri="us-central1-docker.pkg.dev/test/bioaf/env:v1",
        created_by_user_id=admin_user.id,
    )
    session.add(version)
    await session.flush()
    await session.commit()
    return version


async def _make_custom_run(
    session,
    admin_user,
    env_version,
    *,
    log_file_path: str | None = None,
):
    suffix = (log_file_path or "no-log").replace("/", "_")
    pipeline = CustomPipeline(
        organization_id=admin_user.organization_id,
        name=f"Custom Pipeline {suffix}",
        pipeline_key=f"custom-pipeline-{suffix}-{admin_user.id}",
        created_by_user_id=admin_user.id,
    )
    session.add(pipeline)
    await session.flush()

    version = CustomPipelineVersion(
        custom_pipeline_id=pipeline.id,
        version_number=1,
        code_source_type="inline",
        code_content="echo hello",
        entrypoint_command="bash /code/script.sh",
        environment_version_id=env_version.id,
        cpu_request="2",
        memory_request="4Gi",
        log_file_path=log_file_path,
        created_by_user_id=admin_user.id,
    )
    session.add(version)
    await session.flush()

    exp = Experiment(
        organization_id=admin_user.organization_id,
        name=f"Custom Monitor Exp {log_file_path or 'no-log'}",
        owner_user_id=admin_user.id,
        status="processing",
    )
    session.add(exp)
    await session.flush()

    run = PipelineRun(
        organization_id=admin_user.organization_id,
        experiment_id=exp.id,
        submitted_by_user_id=admin_user.id,
        pipeline_name=pipeline.name,
        pipeline_version="1",
        status="running",
        k8s_job_name=f"bioaf-custom-{pipeline.id}",
        compute_job_ref=f"bioaf-custom-{pipeline.id}",
        k8s_namespace="bioaf-pipelines",
        custom_pipeline_version_id=version.id,
        started_at=datetime.now(timezone.utc),
    )
    session.add(run)
    await session.flush()
    await session.commit()
    return run, version


async def _uri_aware_storage(session):
    """A storage double that builds and parses URIs as GCS does, with the results bucket these
    tests' output URIs name, so the run's output folder is real."""
    from app.adapters.storage.gcs import GcsStorageProvider
    from app.platform.platform_config_service import PlatformConfigService

    await PlatformConfigService.set(session, "results_bucket_name", "results")
    await session.commit()
    uris = GcsStorageProvider()
    storage = AsyncMock()
    storage.build_uri = uris.build_uri
    storage.parse_uri = uris.parse_uri
    return storage


async def _loaded(session, run):
    """The run as a route loads it, with its Custom Pipeline version."""
    return (await session.execute(select(PipelineRun).where(PipelineRun.id == run.id))).scalar_one()


async def _in_run_folder(session, run, relative: str) -> str:
    """A URI inside the run's own output folder (the results bucket is configured for the test)."""
    from app.adapters.registry import get_storage_adapter
    from app.platform.platform_config_service import PlatformConfigService
    from app.services.run_output_location_service import RunOutputLocationService

    await PlatformConfigService.set(session, "results_bucket_name", "bioaf-results-monitor")
    outdir = await RunOutputLocationService.authorized_uri(session, run, get_storage_adapter())
    return f"{outdir}/{relative}"


# --- Helper unit tests ---

# The run's output folder the helper URIs below sit in.
_HELPER_OUTDIR = "gs://b/exp/1/runs/2"


def test_find_custom_report_prefers_html():
    collected = [
        StoredObject(filename="f", storage_uri="gs://b/exp/1/runs/2/report/report.md"),
        StoredObject(filename="f", storage_uri="gs://b/exp/1/runs/2/report/report.html"),
        StoredObject(filename="f", storage_uri="gs://b/exp/1/runs/2/data.csv"),
    ]
    uri, fmt = _find_custom_report(collected, _HELPER_OUTDIR)
    assert fmt == "html"
    assert uri.endswith("/report/report.html")


def test_find_custom_report_falls_back_to_md():
    collected = [
        StoredObject(filename="f", storage_uri="gs://b/exp/1/runs/2/report/report.md"),
        StoredObject(filename="f", storage_uri="gs://b/exp/1/runs/2/data.csv"),
    ]
    uri, fmt = _find_custom_report(collected, _HELPER_OUTDIR)
    assert fmt == "md"
    assert uri.endswith("/report/report.md")


def test_find_custom_report_none_when_missing():
    collected = [StoredObject(filename="f", storage_uri="gs://b/exp/1/runs/2/data.csv")]
    assert _find_custom_report(collected, _HELPER_OUTDIR) == (None, None)


def test_find_custom_log_matches_outputs_relative_path():
    collected = [
        StoredObject(filename="f", storage_uri="gs://b/exp/1/runs/2/analysis.log"),
        StoredObject(filename="f", storage_uri="gs://b/exp/1/runs/2/data.csv"),
    ]
    assert _find_custom_log(collected, "/outputs/analysis.log", _HELPER_OUTDIR) == ("gs://b/exp/1/runs/2/analysis.log")


def test_find_custom_log_supports_nested_path():
    collected = [
        StoredObject(filename="f", storage_uri="gs://b/exp/1/runs/2/logs/run.log"),
    ]
    assert _find_custom_log(collected, "/outputs/logs/run.log", _HELPER_OUTDIR) == ("gs://b/exp/1/runs/2/logs/run.log")


def test_find_custom_log_returns_none_when_missing():
    collected = [StoredObject(filename="f", storage_uri="gs://b/exp/1/runs/2/data.csv")]
    assert _find_custom_log(collected, "/outputs/analysis.log", _HELPER_OUTDIR) is None


# --- Completion behavior tests ---


@pytest.mark.asyncio
async def test_custom_completion_sets_simple_progress(session, admin_user, env_version):
    """Custom pipelines skip Nextflow trace parsing and use simple 1-process progress."""
    run, _ = await _make_custom_run(session, admin_user, env_version)

    mock_compute = AsyncMock()
    mock_compute.get_job_status.return_value = _job_status_from_dict(
        {
            "status": "completed",
            "pod_name": "pod-xyz",
        }
    )
    mock_storage = AsyncMock()
    mock_storage.collect_outputs.return_value = []

    with (
        patch("app.services.pipeline_monitor_service.get_compute_adapter", return_value=mock_compute),
        patch("app.services.pipeline_monitor_service.get_storage_adapter", return_value=mock_storage),
        patch("app.services.experiment_service.ExperimentService.update_status", new_callable=AsyncMock),
    ):
        await PipelineMonitorService.sync_run_statuses(session)

    # Custom pipelines have no trace; get_job_progress must NOT be called.
    mock_compute.get_job_progress.assert_not_called()

    refreshed = (await session.execute(select(PipelineRun).where(PipelineRun.id == run.id))).scalar_one()
    assert refreshed.status == "completed"
    assert refreshed.progress_json == {
        "total_processes": 1,
        "completed": 1,
        "running": 0,
        "failed": 0,
        "cached": 0,
        "percent_complete": 100.0,
    }


@pytest.mark.asyncio
async def test_custom_failure_sets_simple_progress(session, admin_user, env_version):
    run, _ = await _make_custom_run(session, admin_user, env_version)

    mock_compute = AsyncMock()
    mock_compute.get_job_status.return_value = _job_status_from_dict(
        {
            "status": "failed",
            "pod_name": "pod-xyz",
            "termination_reasons": [],
        }
    )
    mock_compute.get_job_logs.return_value = "boom"
    mock_storage = AsyncMock()
    mock_storage.collect_outputs.return_value = []

    with (
        patch("app.services.pipeline_monitor_service.get_compute_adapter", return_value=mock_compute),
        patch("app.services.pipeline_monitor_service.get_storage_adapter", return_value=mock_storage),
        patch("app.services.experiment_service.ExperimentService.update_status", new_callable=AsyncMock),
    ):
        await PipelineMonitorService.sync_run_statuses(session)

    mock_compute.get_job_progress.assert_not_called()

    refreshed = (await session.execute(select(PipelineRun).where(PipelineRun.id == run.id))).scalar_one()
    assert refreshed.status == "failed"
    assert refreshed.progress_json["failed"] == 1
    assert refreshed.progress_json["completed"] == 0
    assert refreshed.failure_reason == "task_error"


@pytest.mark.asyncio
async def test_custom_completion_skips_nextflow_metadata(session, admin_user, env_version):
    """Custom pipelines must not call register_nextflow_metadata (no report.html in raw bucket)."""
    run, _ = await _make_custom_run(session, admin_user, env_version)

    mock_compute = AsyncMock()
    mock_compute.get_job_status.return_value = _job_status_from_dict(
        {
            "status": "completed",
            "pod_name": "pod-xyz",
        }
    )
    mock_storage = AsyncMock()
    mock_storage.collect_outputs.return_value = []

    with (
        patch("app.services.pipeline_monitor_service.get_compute_adapter", return_value=mock_compute),
        patch("app.services.pipeline_monitor_service.get_storage_adapter", return_value=mock_storage),
        patch(
            "app.services.pipeline_output_service.PipelineOutputService.register_nextflow_metadata",
            new_callable=AsyncMock,
        ) as mock_register_nf,
        patch("app.services.experiment_service.ExperimentService.update_status", new_callable=AsyncMock),
    ):
        await PipelineMonitorService.sync_run_statuses(session)

    mock_register_nf.assert_not_called()


@pytest.mark.asyncio
async def test_custom_completion_detects_html_report(session, admin_user, env_version):
    run, _ = await _make_custom_run(session, admin_user, env_version)
    exp_id = run.experiment_id

    mock_compute = AsyncMock()
    mock_compute.get_job_status.return_value = _job_status_from_dict({"status": "completed", "pod_name": "pod"})
    mock_storage = await _uri_aware_storage(session)
    mock_storage.collect_outputs.return_value = [
        StoredObject(
            filename="report.html",
            storage_uri=f"gs://results/experiments/{exp_id}/pipeline-runs/{run.id}/report/report.html",
            size_bytes=1024,
            md5_hash="x",
        ),
        StoredObject(
            filename="data.csv",
            storage_uri=f"gs://results/experiments/{exp_id}/pipeline-runs/{run.id}/data.csv",
            size_bytes=50,
            md5_hash="y",
        ),
    ]

    with (
        patch("app.services.pipeline_monitor_service.get_compute_adapter", return_value=mock_compute),
        patch("app.services.pipeline_monitor_service.get_storage_adapter", return_value=mock_storage),
        patch("app.services.experiment_service.ExperimentService.update_status", new_callable=AsyncMock),
    ):
        await PipelineMonitorService.sync_run_statuses(session)

    refreshed = (await session.execute(select(PipelineRun).where(PipelineRun.id == run.id))).scalar_one()
    assert refreshed.output_files_json["report_format"] == "html"
    assert refreshed.output_files_json["report_path"].endswith("/report/report.html")


@pytest.mark.asyncio
async def test_custom_completion_detects_md_report_when_no_html(session, admin_user, env_version):
    run, _ = await _make_custom_run(session, admin_user, env_version)
    exp_id = run.experiment_id

    mock_compute = AsyncMock()
    mock_compute.get_job_status.return_value = _job_status_from_dict({"status": "completed", "pod_name": "pod"})
    mock_storage = await _uri_aware_storage(session)
    mock_storage.collect_outputs.return_value = [
        StoredObject(
            filename="report.md",
            storage_uri=f"gs://results/experiments/{exp_id}/pipeline-runs/{run.id}/report/report.md",
            size_bytes=256,
            md5_hash="x",
        ),
    ]

    with (
        patch("app.services.pipeline_monitor_service.get_compute_adapter", return_value=mock_compute),
        patch("app.services.pipeline_monitor_service.get_storage_adapter", return_value=mock_storage),
        patch("app.services.experiment_service.ExperimentService.update_status", new_callable=AsyncMock),
    ):
        await PipelineMonitorService.sync_run_statuses(session)

    refreshed = (await session.execute(select(PipelineRun).where(PipelineRun.id == run.id))).scalar_one()
    assert refreshed.output_files_json["report_format"] == "md"
    assert refreshed.output_files_json["report_path"].endswith("/report/report.md")


@pytest.mark.asyncio
async def test_custom_completion_no_report_no_metadata(session, admin_user, env_version):
    run, _ = await _make_custom_run(session, admin_user, env_version)
    exp_id = run.experiment_id

    mock_compute = AsyncMock()
    mock_compute.get_job_status.return_value = _job_status_from_dict({"status": "completed", "pod_name": "pod"})
    mock_storage = AsyncMock()
    mock_storage.collect_outputs.return_value = [
        StoredObject(
            filename="data.csv",
            storage_uri=f"gs://results/experiments/{exp_id}/pipeline-runs/{run.id}/data.csv",
            size_bytes=50,
            md5_hash="y",
        ),
    ]

    with (
        patch("app.services.pipeline_monitor_service.get_compute_adapter", return_value=mock_compute),
        patch("app.services.pipeline_monitor_service.get_storage_adapter", return_value=mock_storage),
        patch("app.services.experiment_service.ExperimentService.update_status", new_callable=AsyncMock),
    ):
        await PipelineMonitorService.sync_run_statuses(session)

    refreshed = (await session.execute(select(PipelineRun).where(PipelineRun.id == run.id))).scalar_one()
    assert "report_path" not in refreshed.output_files_json
    assert "report_format" not in refreshed.output_files_json


@pytest.mark.asyncio
async def test_custom_completion_records_custom_log_path(session, admin_user, env_version):
    run, _ = await _make_custom_run(session, admin_user, env_version, log_file_path="/outputs/analysis.log")
    exp_id = run.experiment_id

    mock_compute = AsyncMock()
    mock_compute.get_job_status.return_value = _job_status_from_dict({"status": "completed", "pod_name": "pod"})
    mock_storage = await _uri_aware_storage(session)
    mock_storage.collect_outputs.return_value = [
        StoredObject(
            filename="analysis.log",
            storage_uri=f"gs://results/experiments/{exp_id}/pipeline-runs/{run.id}/analysis.log",
            size_bytes=100,
            md5_hash="z",
        ),
    ]

    with (
        patch("app.services.pipeline_monitor_service.get_compute_adapter", return_value=mock_compute),
        patch("app.services.pipeline_monitor_service.get_storage_adapter", return_value=mock_storage),
        patch("app.services.experiment_service.ExperimentService.update_status", new_callable=AsyncMock),
    ):
        await PipelineMonitorService.sync_run_statuses(session)

    refreshed = (await session.execute(select(PipelineRun).where(PipelineRun.id == run.id))).scalar_one()
    assert refreshed.output_files_json["custom_log_path"].endswith("/analysis.log")


@pytest.mark.asyncio
async def test_custom_completion_does_not_create_process_records(session, admin_user, env_version):
    """Custom pipelines have one wrapper process; we should not create per-step PipelineProcess rows."""
    run, _ = await _make_custom_run(session, admin_user, env_version)

    mock_compute = AsyncMock()
    mock_compute.get_job_status.return_value = _job_status_from_dict({"status": "completed", "pod_name": "pod"})
    mock_storage = AsyncMock()
    mock_storage.collect_outputs.return_value = []

    with (
        patch("app.services.pipeline_monitor_service.get_compute_adapter", return_value=mock_compute),
        patch("app.services.pipeline_monitor_service.get_storage_adapter", return_value=mock_storage),
        patch("app.services.experiment_service.ExperimentService.update_status", new_callable=AsyncMock),
    ):
        await PipelineMonitorService.sync_run_statuses(session)

    rows = (
        (await session.execute(select(PipelineProcess).where(PipelineProcess.pipeline_run_id == run.id)))
        .scalars()
        .all()
    )
    assert list(rows) == []


# --- Log retrieval tests ---


@pytest.mark.asyncio
async def test_get_run_logs_no_log_file_returns_pod_logs(session, admin_user, env_version):
    """Custom pipeline with no log_file_path: returns pod logs, no special metadata."""
    run, _ = await _make_custom_run(session, admin_user, env_version, log_file_path=None)

    mock_compute = AsyncMock()
    mock_compute.get_job_logs.return_value = "pod stdout content"

    with patch("app.services.pipeline_monitor_service.get_compute_adapter", return_value=mock_compute):
        result = await PipelineMonitorService.logs_for_run(session, await _loaded(session, run), "")

    assert result["stdout"] == "pod stdout content"
    assert result["stderr"] == ""
    assert "log_source" not in result
    assert "custom_log_pending" not in result
    assert "pod_logs_available" not in result


@pytest.mark.asyncio
async def test_get_run_logs_running_returns_pod_with_pending_flag(session, admin_user, env_version):
    """Custom pipeline with log_file_path while running: pod logs + custom_log_pending=true."""
    run, _ = await _make_custom_run(session, admin_user, env_version, log_file_path="/outputs/analysis.log")
    # status is already "running" from fixture

    mock_compute = AsyncMock()
    mock_compute.get_job_logs.return_value = "live pod stdout"

    with patch("app.services.pipeline_monitor_service.get_compute_adapter", return_value=mock_compute):
        result = await PipelineMonitorService.logs_for_run(session, await _loaded(session, run), "")

    assert result["stdout"] == "live pod stdout"
    assert result["log_source"] == "pod"
    assert result["custom_log_pending"] is True


@pytest.mark.asyncio
async def test_get_run_logs_completed_returns_custom_log_file(session, admin_user, env_version):
    """After completion with log_file_path set, returns custom log content + pod_logs_available=true."""
    run, _ = await _make_custom_run(session, admin_user, env_version, log_file_path="/outputs/analysis.log")
    run.status = "completed"
    run.completed_at = datetime.now(timezone.utc)
    run.output_files_json = {
        "files": ["analysis.log"],
        "custom_log_path": await _in_run_folder(session, run, "analysis.log"),
    }
    await session.commit()

    with patch(
        "app.services.pipeline_run_artifacts.read_retained_text",
        new=AsyncMock(return_value=RetainedText(RetainedOutcome.FOUND, text="custom log file body")),
    ):
        result = await PipelineMonitorService.logs_for_run(session, await _loaded(session, run), "")

    assert result["stdout"] == "custom log file body"
    assert result["log_source"] == "custom_file"
    assert result["pod_logs_available"] is True


@pytest.mark.asyncio
async def test_get_run_logs_completed_missing_custom_log_falls_back(session, admin_user, env_version):
    """If the custom log file is missing in GCS, fall back to pod logs with custom_log_missing=true."""
    run, _ = await _make_custom_run(session, admin_user, env_version, log_file_path="/outputs/analysis.log")
    run.status = "completed"
    run.completed_at = datetime.now(timezone.utc)
    # No custom_log_path stored - simulates collect_outputs not finding the log
    run.output_files_json = {"files": []}
    await session.commit()

    mock_compute = AsyncMock()
    mock_compute.get_job_logs.return_value = "pod fallback stdout"

    with (
        patch("app.services.pipeline_monitor_service.get_compute_adapter", return_value=mock_compute),
    ):
        result = await PipelineMonitorService.logs_for_run(session, await _loaded(session, run), "")

    assert result["stdout"] == "pod fallback stdout"
    assert result["log_source"] == "pod"
    assert result["custom_log_missing"] is True


@pytest.mark.asyncio
async def test_get_run_logs_completed_gcs_read_failure_falls_back(session, admin_user, env_version):
    """If reading the GCS log fails, fall back to pod logs with custom_log_missing=true."""
    run, _ = await _make_custom_run(session, admin_user, env_version, log_file_path="/outputs/analysis.log")
    run.status = "completed"
    run.completed_at = datetime.now(timezone.utc)
    run.output_files_json = {
        "files": ["analysis.log"],
        "custom_log_path": await _in_run_folder(session, run, "analysis.log"),
    }
    await session.commit()

    mock_compute = AsyncMock()
    mock_compute.get_job_logs.return_value = "pod fallback stdout"

    with (
        patch(
            "app.services.pipeline_run_artifacts.read_retained_text",
            new=AsyncMock(return_value=RetainedText(RetainedOutcome.UNAVAILABLE)),
        ),
        patch("app.services.pipeline_monitor_service.get_compute_adapter", return_value=mock_compute),
    ):
        result = await PipelineMonitorService.logs_for_run(session, await _loaded(session, run), "")

    assert result["stdout"] == "pod fallback stdout"
    assert result["log_source"] == "pod"
    assert result["custom_log_missing"] is True


# --- Report delivery is format-specific ---

_MD_REPORT = '# Results\n\nSee [tasks](#tasks).\n\n</body>\n<link rel="icon" href="https://x.example/f.png">\n'
_HTML_REPORT = (
    '<html><head><link rel="icon" href="https://www.nextflow.io/img/favicon.png"></head>'
    "<body><a href='#tasks'>Tasks</a></body></html>"
)


async def _deliver_custom_report(session, admin_user, env_version, output_files: dict, content: str) -> str:
    run, _ = await _make_custom_run(session, admin_user, env_version)
    # The stored report path is the run's own: its output folder plus the name given here.
    relative = output_files["report_path"].split("/r/", 1)[1]
    run.output_files_json = {**output_files, "report_path": await _in_run_folder(session, run, relative)}
    await session.commit()
    with patch(
        "app.services.pipeline_run_artifacts.read_retained_text",
        AsyncMock(return_value=RetainedText(RetainedOutcome.FOUND, text=content)),
    ):
        return await PipelineMonitorService.report_for_run(session, await _loaded(session, run))


@pytest.mark.asyncio
async def test_custom_markdown_report_is_returned_unchanged(session, admin_user, env_version):
    """A Markdown report is not an HTML document: the iframe shim and favicon
    rewriting must not be applied to it, or the shim's script source shows up
    in the rendered report."""
    out = await _deliver_custom_report(
        session,
        admin_user,
        env_version,
        {"report_path": "gs://results/r/report/report.md", "report_format": "md"},
        _MD_REPORT,
    )
    assert out == _MD_REPORT


@pytest.mark.asyncio
async def test_custom_html_report_is_prepared_for_the_iframe(session, admin_user, env_version):
    out = await _deliver_custom_report(
        session,
        admin_user,
        env_version,
        {"report_path": "gs://results/r/report/report.html", "report_format": "html"},
        _HTML_REPORT,
    )
    assert "nextflow.io" not in out
    assert "<script>" in out
    assert out.rfind("<script") < out.rfind("</body>")
    assert "<a href='#tasks'>Tasks</a>" in out


@pytest.mark.asyncio
async def test_custom_report_without_format_keeps_html_preparation(session, admin_user, env_version):
    """Legacy runs collected before report_format existed are rendered by the
    frontend as HTML (anything that is not explicitly "md"), so the backend
    keeps preparing them for the iframe."""
    out = await _deliver_custom_report(
        session,
        admin_user,
        env_version,
        {"report_path": "gs://results/r/report/report.html"},
        _HTML_REPORT,
    )
    assert "nextflow.io" not in out
    assert "<script>" in out
