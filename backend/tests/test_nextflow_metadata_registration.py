"""Registering a Nextflow run's report and trace as Files, through the real storage adapters.

An unconfigured RAW store is what the real GCS and S3 adapters say it is (``ValidationError``), and
registration treats that as "no metadata" rather than letting it escape. The report and trace are
checked independently, only objects actually present are registered, a repeated pass registers
nothing twice, and a run whose recorded Job is conflicting registers nothing.
"""

from __future__ import annotations

import pytest
import pytest_asyncio
from sqlalchemy import func, select, text

from app.adapters import registry
from app.adapters.storage.gcs import GcsStorageProvider
from app.adapters.storage.s3 import S3StorageProvider
from app.models.experiment import Experiment
from app.models.file import File
from app.models.pipeline_run import PipelineRun
from app.platform.platform_config_service import PlatformConfigService
from app.platform.run_diagnostics_layout import report_key, trace_key
from app.services.pipeline_output_service import PipelineOutputService
from app.settings_contract import ComputeMode
from tests.support.fake_gcs import FakeClient, FakeGcs
from tests.support.fake_s3 import FakeS3

pytestmark = pytest.mark.asyncio

RAW = "bioaf-raw-reg"
JOB = "bioaf-pipeline-81-1765700000"


@pytest.fixture(params=["gcs", "s3"])
def cloud(request, mode_adapter_factory, monkeypatch):
    async def creds():
        return None

    if request.param == "s3":
        adapter = mode_adapter_factory(S3StorageProvider, org_slug="t", mode=ComputeMode.KUBERNETES)
        adapter._region = "us-east-1"
        fake = FakeS3(versioning=True)
        monkeypatch.setattr(adapter, "_get_s3_client", lambda credentials=None, **_: fake)
    else:
        adapter = mode_adapter_factory(GcsStorageProvider, mode=ComputeMode.KUBERNETES)
        fake = FakeGcs(versioning=True)
        monkeypatch.setattr(adapter, "_get_gcs_client", lambda credentials=None: FakeClient(fake))
    monkeypatch.setattr(adapter, "_get_credentials", creds)
    # A stale cached store setting: registration must not use it (one RAW source, review finding 7).
    adapter._bucket_config = {"raw_bucket_name": "bioaf-raw-stale"}
    monkeypatch.setattr(registry, "_storage_adapter", adapter)
    return adapter, fake


@pytest_asyncio.fixture(autouse=True)
async def raw_configured(session):
    """The installation's RAW setting, as the launch's freshly loaded cluster settings read it."""
    await PlatformConfigService.set(session, "raw_bucket_name", RAW)
    await session.commit()


@pytest_asyncio.fixture
async def run(session, admin_user):
    exp = Experiment(organization_id=admin_user.organization_id, name="Reg Exp", status="processing")
    session.add(exp)
    await session.flush()
    r = PipelineRun(
        organization_id=admin_user.organization_id,
        experiment_id=exp.id,
        submitted_by_user_id=admin_user.id,
        pipeline_name="nf-core/rnaseq",
        status="failed",
        compute_job_ref=JOB,
        k8s_job_name=JOB,
        provider_metadata={"job_name": JOB},
    )
    session.add(r)
    await session.flush()
    await session.commit()
    return r


async def _file_count(session, run_id: int) -> int:
    return (
        await session.execute(select(func.count()).select_from(File).where(File.source_pipeline_run_id == run_id))
    ).scalar_one()


@pytest.mark.parametrize("raw", [None, "", "null"])
async def test_unconfigured_raw_registers_nothing_on_the_real_adapters(session, run, cloud, raw):
    _, fake = cloud
    fake.put(RAW, report_key(JOB), b"<html></html>")
    if raw is None:
        await session.execute(text("DELETE FROM platform_config WHERE key = 'raw_bucket_name'"))
    else:
        await PlatformConfigService.set(session, "raw_bucket_name", raw)
    await session.commit()
    assert await PipelineOutputService.register_nextflow_metadata(session, run) == []


async def test_report_and_trace_are_checked_independently(session, run, cloud):
    adapter, fake = cloud
    # An early failure: Nextflow wrote its trace but no report.
    fake.put(RAW, trace_key(JOB), b"task_id\tstatus\n1\tFAILED\n")
    files = await PipelineOutputService.register_nextflow_metadata(session, run)
    await session.commit()
    assert [(f.filename, f.artifact_type, f.storage_uri) for f in files] == [
        ("trace.tsv", "pipeline_trace", adapter.build_uri(RAW, trace_key(JOB)))
    ]

    # The report appears later (a repeated pass): only it is added, nothing is duplicated.
    fake.put(RAW, report_key(JOB), b"<html></html>")
    again = await PipelineOutputService.register_nextflow_metadata(session, run)
    await session.commit()
    assert [f.filename for f in again] == ["report.html"]
    assert await PipelineOutputService.register_nextflow_metadata(session, run) == []
    assert await _file_count(session, run.id) == 2


async def test_a_conflicting_recorded_job_registers_nothing(session, run, cloud):
    _, fake = cloud
    fake.put(RAW, report_key(JOB), b"<html></html>")
    run.k8s_job_name = "bioaf-pipeline-82-1765700000"
    assert await PipelineOutputService.register_nextflow_metadata(session, run) == []


async def test_an_unrelated_storage_error_is_not_swallowed(session, run, cloud, monkeypatch):
    adapter, _ = cloud

    def broken(bucket, key):
        raise RuntimeError("storage adapter broken")

    monkeypatch.setattr(adapter, "build_uri", broken)
    with pytest.raises(RuntimeError):
        await PipelineOutputService.register_nextflow_metadata(session, run)


async def test_launch_and_registration_name_the_same_objects(session, run, cloud, mode_adapter_factory):
    """The launch mints URIs from the cluster settings' RAW bucket; registration resolves the RAW
    store through the storage adapter. Both read the same configured bucket and the same keys."""
    from app.adapters.compute.kubernetes import KubernetesComputeProvider
    from app.adapters.job_specs import NextflowJobSpec

    adapter, fake = cloud
    compute = mode_adapter_factory(KubernetesComputeProvider, mode=ComputeMode.KUBERNETES)
    compute._cluster_config = {"raw_bucket_name": RAW, "results_bucket_name": "bioaf-results-reg"}
    spec = NextflowJobSpec(
        run_id=run.id,
        pipeline_key="nf-core/rnaseq",
        pipeline_source="nf-core/rnaseq",
        pipeline_version="3.14.0",
        parameters={},
        sample_sheet="sample\n",
        experiment_id=run.experiment_id,
    )
    command = compute._resolve_nextflow_launch(spec, JOB, False, False, adapter, cfg=compute._cluster_config).command[2]

    fake.put(RAW, report_key(JOB), b"<html></html>")
    fake.put(RAW, trace_key(JOB), b"task_id\tstatus\n")
    files = await PipelineOutputService.register_nextflow_metadata(session, run)
    assert files and all(f.storage_uri in command for f in files)


# -- a Job name another launch also used (review finding 1) --------------------------------------


async def test_a_saved_log_of_another_launch_blocks_report_trace_and_registration(session, run, cloud):
    from unittest.mock import AsyncMock, MagicMock, patch

    from app.platform.run_diagnostics_layout import pipeline_log_key
    from app.services.pipeline_monitor_service import PipelineMonitorService

    _, fake = cloud
    run.provider_metadata = {"job_name": JOB, "job_uid": "uid-later"}
    await session.commit()
    fake.put(
        RAW,
        pipeline_log_key(JOB),
        b"earlier log",
        metadata={"bioaf-job-uid": "uid-earlier", "bioaf-run-id": str(run.id)},
    )
    fake.put(RAW, report_key(JOB), b"<html>whose?</html>")
    fake.put(RAW, trace_key(JOB), b"task_id\tstatus\n1\tCOMPLETED\n")

    compute = MagicMock()
    compute.get_job_report = AsyncMock(return_value="<html>whose?</html>")
    compute.get_job_progress = AsyncMock()
    with patch("app.services.pipeline_monitor_service.get_compute_adapter", return_value=compute):
        assert await PipelineMonitorService.report_for_run(session, run) == ""
        await PipelineMonitorService._populate_progress(session, run, compute)
    compute.get_job_report.assert_not_awaited()
    compute.get_job_progress.assert_not_awaited()
    assert await PipelineOutputService.register_nextflow_metadata(session, run) == []


async def test_another_run_recording_the_same_job_name_blocks_registration(session, run, cloud, admin_user):
    _, fake = cloud
    fake.put(RAW, report_key(JOB), b"<html></html>")
    session.add(
        PipelineRun(
            organization_id=admin_user.organization_id,
            experiment_id=run.experiment_id,
            pipeline_name="nf-core/rnaseq",
            status="completed",
            compute_job_ref=JOB,
            k8s_job_name=JOB,
        )
    )
    await session.commit()
    assert await PipelineOutputService.register_nextflow_metadata(session, run) == []


async def test_this_launchs_own_saved_log_does_not_block(session, run, cloud):
    from app.platform.run_diagnostics_layout import pipeline_log_key

    _, fake = cloud
    run.provider_metadata = {"job_name": JOB, "job_uid": "uid-mine"}
    await session.commit()
    fake.put(RAW, pipeline_log_key(JOB), b"my log", metadata={"bioaf-job-uid": "uid-mine", "bioaf-run-id": str(run.id)})
    fake.put(RAW, report_key(JOB), b"<html></html>")
    files = await PipelineOutputService.register_nextflow_metadata(session, run)
    assert [f.filename for f in files] == ["report.html"]


@pytest.mark.parametrize("failure", [TimeoutError("owner lookup timed out"), ConnectionError("reset")])
async def test_a_failed_owner_lookup_refuses_report_trace_and_registration(session, run, cloud, monkeypatch, failure):
    """Follow-up finding 1: an owner check that cannot answer must not permit a refused read."""
    from unittest.mock import AsyncMock, MagicMock, patch

    from app.platform.run_diagnostics_layout import pipeline_log_key
    from app.services.pipeline_monitor_service import PipelineMonitorService

    adapter, fake = cloud
    run.provider_metadata = {"job_name": JOB, "job_uid": "uid-later"}
    await session.commit()
    fake.put(
        RAW, pipeline_log_key(JOB), b"earlier", metadata={"bioaf-job-uid": "uid-earlier", "bioaf-run-id": str(run.id)}
    )
    fake.put(RAW, report_key(JOB), b"<html>earlier</html>")
    fake.put(RAW, trace_key(JOB), b"task_id\tstatus\n1\tCOMPLETED\n")

    async def broken(uri):
        raise failure

    monkeypatch.setattr(adapter, "inspect_object", broken)
    compute = MagicMock()
    compute.get_job_report = AsyncMock(return_value="<html>earlier</html>")
    compute.get_job_progress = AsyncMock()
    with patch("app.services.pipeline_monitor_service.get_compute_adapter", return_value=compute):
        assert await PipelineMonitorService.report_for_run(session, run) == ""
        await PipelineMonitorService._populate_progress(session, run, compute)
    compute.get_job_progress.assert_not_awaited()
    assert await PipelineOutputService.register_nextflow_metadata(session, run) == []


# -- reads use the versions the capture recorded (owner decision, 2026-12-14) --------------------


async def _capture_evidence(cloud, run_id, report=None, trace=None):
    """A saved log of this launch recording the report and trace versions it saw."""
    from app.platform.run_diagnostics_layout import pipeline_log_key

    adapter, fake = cloud
    meta = {"bioaf-job-uid": "uid-mine", "bioaf-run-id": str(run_id)}
    for name, key, data in (("report", report_key(JOB), report), ("trace", trace_key(JOB), trace)):
        if data is None:
            meta[f"bioaf-{name}-version"] = "absent"
        else:
            fake.put(RAW, key, data)
            ident = await adapter.object_identity(adapter.build_uri(RAW, key))
            meta[f"bioaf-{name}-version"], meta[f"bioaf-{name}-size"] = ident.version, str(ident.size_bytes)
    fake.put(RAW, pipeline_log_key(JOB), b"my log", metadata=meta)


async def test_a_report_replaced_after_the_capture_is_not_this_runs(session, run, cloud):
    from unittest.mock import AsyncMock, MagicMock, patch

    from app.services.pipeline_monitor_service import PipelineMonitorService

    adapter, fake = cloud
    run.provider_metadata = {"job_name": JOB, "job_uid": "uid-mine"}
    await session.commit()
    await _capture_evidence(cloud, run.id, report=b"<html>mine</html>", trace=b"task_id\tstatus\n1\tCOMPLETED\n")
    fake.put(RAW, report_key(JOB), b"<html>another launch</html>")
    fake.put(RAW, trace_key(JOB), b"task_id\tstatus\n9\tFAILED\n")

    compute = MagicMock()
    compute.get_job_report = AsyncMock(return_value="")
    compute.get_job_progress = AsyncMock()
    with patch("app.services.pipeline_monitor_service.get_compute_adapter", return_value=compute):
        report = await PipelineMonitorService.report_for_run(session, run)
        await PipelineMonitorService._populate_progress(session, run, compute)
    # The current report is no longer the recorded version: the run page shows nothing for it.
    assert report == ""
    compute.get_job_report.assert_not_awaited()
    assert compute.get_job_progress.await_args.kwargs["expected"] is not None
    assert await PipelineOutputService.register_nextflow_metadata(session, run) == []


async def test_a_report_absent_at_capture_is_never_this_runs(session, run, cloud):
    from unittest.mock import AsyncMock, MagicMock, patch

    from app.services.pipeline_monitor_service import PipelineMonitorService

    _, fake = cloud
    run.provider_metadata = {"job_name": JOB, "job_uid": "uid-mine"}
    await session.commit()
    await _capture_evidence(cloud, run.id)
    fake.put(RAW, report_key(JOB), b"<html>written later by another launch</html>")
    compute = MagicMock()
    compute.get_job_report = AsyncMock(return_value="<html>written later</html>")
    with patch("app.services.pipeline_monitor_service.get_compute_adapter", return_value=compute):
        assert await PipelineMonitorService.report_for_run(session, run) == ""
    compute.get_job_report.assert_not_awaited()
    assert await PipelineOutputService.register_nextflow_metadata(session, run) == []


async def test_the_recorded_versions_are_registered(session, run, cloud):
    run.provider_metadata = {"job_name": JOB, "job_uid": "uid-mine"}
    await session.commit()
    await _capture_evidence(cloud, run.id, report=b"<html>mine</html>", trace=b"task_id\tstatus\n1\tCOMPLETED\n")
    files = await PipelineOutputService.register_nextflow_metadata(session, run)
    assert sorted(f.filename for f in files) == ["report.html", "trace.tsv"]


async def test_no_evidence_and_no_collision_shows_the_current_report(session, run, cloud):
    """Owner decision: without recorded versions, the report shows unless a collision is evident."""
    _, fake = cloud
    run.provider_metadata = {"job_name": JOB, "job_uid": "uid-mine"}
    await session.commit()
    fake.put(RAW, report_key(JOB), b"<html>current</html>")
    files = await PipelineOutputService.register_nextflow_metadata(session, run)
    assert [f.filename for f in files] == ["report.html"]


# -- launches with their own launch id (owner decision, 2026-12-14) ------------------------------

LAUNCH = "c" * 32


async def test_a_launch_registers_only_its_own_launch_keyed_objects(session, run, cloud, admin_user):
    adapter, fake = cloud
    run.provider_metadata = {"job_name": JOB, "job_uid": "uid-mine", "launch_id": LAUNCH}
    # Another run records the same Job name (a reused run number): no collision for a launch id.
    session.add(
        PipelineRun(
            organization_id=admin_user.organization_id,
            experiment_id=run.experiment_id,
            pipeline_name="nf-core/rnaseq",
            status="completed",
            compute_job_ref=JOB,
            k8s_job_name=JOB,
        )
    )
    await session.commit()
    fake.put(RAW, report_key(JOB), b"<html>the older launch's, name-keyed</html>")
    fake.put(RAW, report_key(JOB, LAUNCH), b"<html>mine</html>")
    files = await PipelineOutputService.register_nextflow_metadata(session, run)
    assert [(f.filename, f.storage_uri) for f in files] == [
        ("report.html", adapter.build_uri(RAW, report_key(JOB, LAUNCH)))
    ]


async def test_a_malformed_launch_id_reads_and_registers_nothing(session, run, cloud):
    _, fake = cloud
    run.provider_metadata = {"job_name": JOB, "launch_id": "../escape"}
    await session.commit()
    fake.put(RAW, report_key(JOB), b"<html></html>")
    assert await PipelineOutputService.register_nextflow_metadata(session, run) == []


async def test_an_unchecked_version_refuses_that_artifact(session, run, cloud):
    from app.platform.run_diagnostics_layout import pipeline_log_key

    _, fake = cloud
    run.provider_metadata = {"job_name": JOB, "job_uid": "uid-mine"}
    await session.commit()
    fake.put(RAW, report_key(JOB), b"<html>maybe</html>")
    fake.put(
        RAW,
        pipeline_log_key(JOB),
        b"log",
        metadata={"bioaf-job-uid": "uid-mine", "bioaf-run-id": str(run.id), "bioaf-report-version": "unchecked"},
    )
    assert await PipelineOutputService.register_nextflow_metadata(session, run) == []


async def test_terminal_progress_and_registration_use_one_trace_version(session, run, cloud):
    """Third review, finding 3: a trace replaced after progress was read is not registered, so the
    stored progress and the registered trace never disagree."""
    from unittest.mock import AsyncMock, MagicMock, patch

    from app.services.pipeline_monitor_service import PipelineMonitorService

    adapter, fake = cloud
    run.status = "running"
    run.provider_metadata = {"job_name": JOB, "job_uid": "uid-mine"}
    await session.commit()
    fake.put(RAW, trace_key(JOB), b"task_id\tname\tstatus\n1\tA\tCOMPLETED\n")
    first = await adapter.object_identity(adapter.build_uri(RAW, trace_key(JOB)))

    seen = {}

    async def progress(job_id, **kw):
        seen.update(kw)
        fake.put(RAW, trace_key(JOB), b"task_id\tname\tstatus\n1\tA\tFAILED\n")  # replaced meanwhile
        return MagicMock(
            percent_complete=100.0,
            processes=[
                MagicMock(
                    task_id="1",
                    name="A",
                    status="completed",
                    attempt=1,
                    cpu=None,
                    memory_gb=None,
                    duration_s=None,
                    exit_code=None,
                )
            ],
        )

    from app.adapters.compute.kubernetes import _job_status_from_dict

    compute = MagicMock()
    compute.get_job_status = AsyncMock(return_value=_job_status_from_dict({"status": "completed"}))
    compute.get_task_scheduling = AsyncMock(return_value=None)
    compute.get_task_terminations = AsyncMock(return_value=None)
    compute.get_job_progress = progress
    compute.persist_job_logs = AsyncMock(return_value=False)  # no capture evidence: resolved at the transition
    storage = MagicMock()
    storage.collect_outputs = AsyncMock(return_value=[])
    with (
        patch("app.services.pipeline_monitor_service.get_compute_adapter", return_value=compute),
        patch("app.services.pipeline_monitor_service.get_storage_adapter", return_value=storage),
        patch("app.services.experiment_service.ExperimentService.update_status", AsyncMock()),
        patch(
            "app.services.pipeline_monitor_service.RunOutputLocationService.authorized_uri",
            AsyncMock(return_value="gs://bioaf-results-t/experiments/1/pipeline-runs/1"),
        ),
    ):
        await PipelineMonitorService._sync_k8s_run(session, run, JOB)
    assert seen["expected"].version == first.version
    from sqlalchemy import select

    from app.models.file import File

    names = (await session.execute(select(File.filename).where(File.source_pipeline_run_id == run.id))).scalars().all()
    assert "trace.tsv" not in names


async def test_a_replacement_after_the_version_check_is_never_marked_ready(session, run, cloud, monkeypatch):
    """Fourth review, finding 4: size and readiness come from the resolved version."""
    adapter, fake = cloud
    run.provider_metadata = {"job_name": JOB, "job_uid": "uid-mine"}
    await session.commit()
    await _capture_evidence(cloud, run.id, report=b"<html>mine, 21 b</html>", trace=None)
    recorded_size = len(b"<html>mine, 21 b</html>")
    original = adapter.object_identity

    async def check_then_replace(uri):
        identity = await original(uri)
        if uri.endswith("report.html"):
            fake.put(RAW, report_key(JOB), b"<html>a much longer replacement report</html>")
        return identity

    monkeypatch.setattr(adapter, "object_identity", check_then_replace)
    files = await PipelineOutputService.register_nextflow_metadata(session, run)
    await session.commit()
    report = next(f for f in files if f.filename == "report.html")
    assert report.size_bytes == recorded_size
    await session.refresh(report)
    assert report.ready_at is None  # the object at the name is no longer the resolved version


async def test_an_equal_size_replacement_after_the_version_check_is_never_marked_ready(
    session, run, cloud, monkeypatch
):
    """Fifth review, finding 3: readiness compares the resolved version, not only its size."""
    adapter, fake = cloud
    run.provider_metadata = {"job_name": JOB, "job_uid": "uid-mine"}
    await session.commit()
    original_trace = b"task_id\tname\tstatus\n1\tA\tCOMPLETED\n"
    replacement = b"task_id\tname\tstatus\n1\tA\tFAILED___\n"
    assert len(original_trace) == len(replacement)
    await _capture_evidence(cloud, run.id, report=None, trace=original_trace)
    original = adapter.object_identity

    async def check_then_replace(uri):
        identity = await original(uri)
        if uri.endswith("trace.tsv"):
            fake.put(RAW, trace_key(JOB), replacement)
        return identity

    monkeypatch.setattr(adapter, "object_identity", check_then_replace)
    files = await PipelineOutputService.register_nextflow_metadata(session, run)
    await session.commit()
    trace = next(f for f in files if f.filename == "trace.tsv")
    await session.refresh(trace)
    assert trace.ready_at is None


# -- a verification retry keeps the resolved identity (sixth review, finding 1) ------------------


async def _register_with_first_attempt(session, run, cloud, monkeypatch, first_attempt):
    """Register the trace with a captured version, making the first readiness read do ``first_attempt``."""

    adapter, fake = cloud
    run.provider_metadata = {"job_name": JOB, "job_uid": "uid-mine"}
    await session.commit()
    await _capture_evidence(cloud, run.id, report=None, trace=b"task_id\tname\tstatus\n1\tA\tCOMPLETED\n")
    original = adapter.object_identity
    calls = {"n": 0}

    async def identity(uri):
        calls["n"] += 1
        if calls["n"] == 2:  # the readiness read inside the first attempt
            return await first_attempt(uri, original)
        return await original(uri)

    monkeypatch.setattr(adapter, "object_identity", identity)
    files = await PipelineOutputService.register_nextflow_metadata(session, run)
    await session.commit()
    monkeypatch.setattr(adapter, "object_identity", original)
    trace = next(f for f in files if f.filename == "trace.tsv")
    await session.refresh(trace)
    assert trace.ready_at is None
    return trace


async def _retry(session, trace):
    from app.services.file_verification_service import FileVerificationService

    await FileVerificationService.retry(session, trace.id, trace.organization_id)
    await session.commit()
    await session.refresh(trace)
    return trace


async def test_a_retry_after_a_refused_replacement_stays_unready(session, run, cloud, monkeypatch):
    _, fake = cloud

    async def replaced(uri, original):
        fake.put(RAW, trace_key(JOB), b"task_id\tname\tstatus\n1\tA\tFAILED___\n")  # same size
        return await original(uri)

    trace = await _register_with_first_attempt(session, run, cloud, monkeypatch, replaced)
    assert (await _retry(session, trace)).ready_at is None


async def test_a_retry_after_a_timeout_refuses_a_different_version(session, run, cloud, monkeypatch):
    _, fake = cloud

    async def timed_out(uri, original):
        raise TimeoutError("storage timed out")

    trace = await _register_with_first_attempt(session, run, cloud, monkeypatch, timed_out)
    fake.put(RAW, trace_key(JOB), b"task_id\tname\tstatus\n9\tB\tFAILED\n")
    assert (await _retry(session, trace)).ready_at is None


async def test_a_retry_after_a_timeout_recovers_the_unchanged_original(session, run, cloud, monkeypatch):
    async def timed_out(uri, original):
        raise TimeoutError("storage timed out")

    trace = await _register_with_first_attempt(session, run, cloud, monkeypatch, timed_out)
    assert (await _retry(session, trace)).ready_at is not None
