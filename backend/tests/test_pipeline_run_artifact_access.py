"""A Pipeline Run's diagnostics are read only from what its own record proves is its own.

Job identity: the recorded handles (``compute_job_ref``, ``provider_metadata.job_name``,
``k8s_job_name``, ``slurm_job_id``) and namespace (``provider_metadata.namespace``,
``k8s_namespace``) must agree, under the same rules terminal access uses. Conflicting or invalid
handles are refused before any cluster or storage call; nothing is reconstructed from the run
number, the clock or a pod name. Reads pass the run id and namespace so the adapter can prove the
live workload is this run's.

Custom Pipeline files: a stored report or log URI is history. It is read only when it lies inside
the run's own output location (RunOutputLocationService) and matches its role (the report file, or
the version's configured log path). Anything else is refused without a storage read.
"""

from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio

from app.adapters import registry
from app.adapters.models import CurrentObject, StorageObjectNotFound
from app.exceptions import ValidationError
from app.models.custom_pipeline import CustomPipeline
from app.models.custom_pipeline_version import CustomPipelineVersion
from app.models.environment import Environment
from app.models.environment_version import EnvironmentVersion
from app.models.experiment import Experiment
from app.models.pipeline_run import PipelineRun
from app.models.project import Project
from app.platform.platform_config_service import PlatformConfigService
from app.services.pipeline_monitor_service import PipelineMonitorService

pytestmark = pytest.mark.asyncio

RESULTS = "bioaf-results-t"
JOB = "bioaf-pipeline-5-1765700000"


class _Store:
    """The storage seam: real URI minting and parsing, bounded reads of seeded objects, a call log."""

    def __init__(self):
        from app.adapters.storage.gcs import GcsStorageProvider

        self._uris = GcsStorageProvider()
        self.objects: dict[str, bytes] = {}
        self.reads: list[str] = []

    def build_uri(self, bucket, key):
        return self._uris.build_uri(bucket, key)

    def parse_uri(self, uri):
        return self._uris.parse_uri(uri)

    async def resolve_uri(self, store, key):  # pragma: no cover - the results bucket is configured
        raise AssertionError("not used")

    async def read_current(self, uri, *, max_bytes):
        self.reads.append(uri)
        if uri not in self.objects:
            raise StorageObjectNotFound(uri)
        return CurrentObject(uri=uri, data=self.objects[uri], condition="generation:1")


@pytest.fixture
def store(monkeypatch):
    s = _Store()
    monkeypatch.setattr(registry, "_storage_adapter", s)
    return s


@pytest.fixture
def compute(monkeypatch):
    c = MagicMock()
    c.get_job_logs = AsyncMock(return_value="pod stdout")
    c.get_job_report = AsyncMock(return_value="<html>nf report</html>")
    monkeypatch.setattr(registry, "_compute_adapter", c)
    return c


@pytest_asyncio.fixture
async def results_bucket(session):
    await PlatformConfigService.set(session, "results_bucket_name", RESULTS)
    await session.commit()


@pytest_asyncio.fixture
async def env_version(session, admin_user):
    env = Environment(
        name="Artifact Access Env",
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
    return version


async def _custom_run(session, admin_user, env_version, *, log_file_path="/outputs/logs/analysis.log", project=False):
    pipeline = CustomPipeline(
        organization_id=admin_user.organization_id,
        name="Artifact Access Pipeline",
        pipeline_key=f"artifact-access-{datetime.now(timezone.utc).timestamp()}",
        created_by_user_id=admin_user.id,
    )
    session.add(pipeline)
    await session.flush()
    version = CustomPipelineVersion(
        custom_pipeline_id=pipeline.id,
        version_number=1,
        code_source_type="inline",
        code_content="echo hi",
        entrypoint_command="bash /code/script.sh",
        environment_version_id=env_version.id,
        cpu_request="1",
        memory_request="1Gi",
        log_file_path=log_file_path,
        created_by_user_id=admin_user.id,
    )
    session.add(version)
    await session.flush()
    fields = {}
    if project:
        proj = Project(organization_id=admin_user.organization_id, name="Artifact Project", owner_user_id=admin_user.id)
        session.add(proj)
        await session.flush()
        fields["project_id"] = proj.id
    else:
        exp = Experiment(organization_id=admin_user.organization_id, name="Artifact Exp", status="processing")
        session.add(exp)
        await session.flush()
        fields["experiment_id"] = exp.id
    run = PipelineRun(
        organization_id=admin_user.organization_id,
        pipeline_name=pipeline.name,
        status="completed",
        k8s_job_name=JOB,
        compute_job_ref=JOB,
        k8s_namespace="bioaf-pipelines",
        provider_metadata={"job_name": JOB, "namespace": "bioaf-pipelines"},
        custom_pipeline_version_id=version.id,
        **fields,
    )
    session.add(run)
    await session.flush()
    await session.commit()
    return run


async def _fresh(session, run) -> PipelineRun:
    """The run as the routes load it (relationships loaded with it)."""
    from app.services.pipeline_run_service import PipelineRunService

    session.expunge(run)
    return await PipelineRunService.get_run(session, run.id, run.organization_id)


def _outdir(run) -> str:
    if run.experiment_id is not None:
        return f"gs://{RESULTS}/experiments/{run.experiment_id}/pipeline-runs/{run.id}"
    return f"gs://{RESULTS}/projects/{run.project_id}/pipeline-runs/{run.id}"


# -- Job identity --------------------------------------------------------------------------------


async def _nextflow_run(session, admin_user, **fields) -> PipelineRun:
    exp = Experiment(organization_id=admin_user.organization_id, name="NF Exp", status="processing")
    session.add(exp)
    await session.flush()
    run = PipelineRun(
        organization_id=admin_user.organization_id,
        experiment_id=exp.id,
        pipeline_name="nf-core/rnaseq",
        status="failed",
        **fields,
    )
    session.add(run)
    await session.flush()
    await session.commit()
    return run


@pytest.mark.parametrize(
    "fields",
    [
        # Current launches dual-write every handle.
        {
            "compute_job_ref": JOB,
            "k8s_job_name": JOB,
            "slurm_job_id": JOB,
            "k8s_namespace": "bioaf-pipelines",
            "provider_metadata": {"job_name": JOB, "namespace": "bioaf-pipelines"},
        },
        # Migration 101 backfilled rows: handle from k8s_job_name, metadata without a namespace key.
        {
            "compute_job_ref": JOB,
            "k8s_job_name": JOB,
            "k8s_namespace": "bioaf-pipelines",
            "provider_metadata": {"job_name": JOB},
        },
        # A historical name without the timestamp suffix.
        {"compute_job_ref": "bioaf-pipeline-5", "k8s_job_name": "bioaf-pipeline-5"},
    ],
)
async def test_agreeing_handles_read_with_the_run_identity(session, admin_user, compute, store, fields):
    run = await _nextflow_run(session, admin_user, **fields)
    logs = await PipelineMonitorService.logs_for_run(session, run, "")
    assert logs == {"stdout": "pod stdout", "stderr": ""}
    job = fields["compute_job_ref"]
    compute.get_job_logs.assert_awaited_once_with(job, run_id=run.id, namespace=fields.get("k8s_namespace"))
    report = await PipelineMonitorService.report_for_run(session, run)
    assert report.startswith("<html>nf report</html>")
    compute.get_job_report.assert_awaited_once_with(job)


@pytest.mark.parametrize(
    "fields",
    [
        {"compute_job_ref": JOB, "k8s_job_name": "bioaf-pipeline-6-1765700000"},
        {"compute_job_ref": JOB, "provider_metadata": {"job_name": "bioaf-pipeline-5-1765700001"}},
        {"compute_job_ref": JOB, "k8s_namespace": "bioaf-pipelines", "provider_metadata": {"namespace": "default"}},
        {"compute_job_ref": "../bioaf-pipeline-5"},
        {"compute_job_ref": "default/bioaf-pipeline-5"},
    ],
)
async def test_conflicting_or_invalid_handles_are_refused_before_any_provider_call(
    session, admin_user, compute, store, fields
):
    run = await _nextflow_run(session, admin_user, **fields)
    assert await PipelineMonitorService.logs_for_run(session, run, "") == {"stdout": "", "stderr": ""}
    assert await PipelineMonitorService.report_for_run(session, run) == ""
    compute.get_job_logs.assert_not_awaited()
    compute.get_job_report.assert_not_awaited()
    assert store.reads == []


# -- Custom Pipeline files -----------------------------------------------------------------------


async def test_custom_report_and_log_inside_the_run_location_are_read(
    session, admin_user, env_version, compute, store, results_bucket
):
    run = await _custom_run(session, admin_user, env_version)
    report_uri = f"{_outdir(run)}/report/report.html"
    log_uri = f"{_outdir(run)}/logs/analysis.log"
    store.objects[report_uri] = b"<html><body>custom</body></html>"
    store.objects[log_uri] = b"custom log body\n"
    run.output_files_json = {"report_path": report_uri, "report_format": "html", "custom_log_path": log_uri}
    await session.commit()

    run = await _fresh(session, run)
    report = await PipelineMonitorService.report_for_run(session, run)
    assert report.startswith("<html><body>custom")
    logs = await PipelineMonitorService.logs_for_run(session, run, "")
    assert logs == {
        "stdout": "custom log body\n",
        "stderr": "",
        "log_source": "custom_file",
        "pod_logs_available": True,
    }


async def test_project_run_reads_from_its_project_location(
    session, admin_user, env_version, compute, store, results_bucket
):
    run = await _custom_run(session, admin_user, env_version, project=True)
    report_uri = f"{_outdir(run)}/report/report.md"
    store.objects[report_uri] = b"# Project report\n"
    run.output_files_json = {"report_path": report_uri, "report_format": "md"}
    await session.commit()
    assert await PipelineMonitorService.report_for_run(session, run) == "# Project report\n"


def _foreign_uris(run) -> list[str]:
    outdir = _outdir(run)
    base = outdir.rsplit("/", 1)[0]
    return [
        f"{base}/{run.id}0/report/report.html",  # a sibling run whose id starts with this one's
        f"{base}/{run.id + 1}/report/report.html",  # another run
        f"gs://another-bucket/{outdir.split('/', 3)[3]}/report/report.html",  # same key, wrong bucket
        f"s3://{RESULTS}/{outdir.split('/', 3)[3]}/report/report.html",  # wrong scheme
        f"{outdir}/../{run.id + 1}/report/report.html",  # traversal
        f"{outdir}/report/../../{run.id + 1}/report/report.html",
        "/data/outputs/report/report.html",  # a local path
        f"{outdir}/data/results.csv",  # inside, but not the report
        f"{outdir}/report/report.md",  # inside, but not the recorded format
    ]


async def test_a_report_uri_outside_the_run_or_its_role_is_refused_without_a_read(
    session, admin_user, env_version, compute, store, results_bucket
):
    run = await _custom_run(session, admin_user, env_version)
    for uri in _foreign_uris(run):
        store.objects[uri] = b"<html>someone else's report</html>"
        run.output_files_json = {"report_path": uri, "report_format": "html"}
        await session.commit()
        assert await PipelineMonitorService.report_for_run(session, run) == "", uri
    assert store.reads == []


async def test_a_custom_log_uri_outside_the_run_or_its_role_falls_back_to_the_pod(
    session, admin_user, env_version, compute, store, results_bucket
):
    run = await _custom_run(session, admin_user, env_version)
    uris = [u.replace("/report/report.html", "/logs/analysis.log") for u in _foreign_uris(run)[:7]]
    uris.append(f"{_outdir(run)}/logs/other.log")  # inside, but not the configured log path
    for uri in uris:
        store.objects[uri] = b"someone else's log"
        run.output_files_json = {"custom_log_path": uri}
        await session.commit()
        run = await _fresh(session, run)
        logs = await PipelineMonitorService.logs_for_run(session, run, "")
        assert logs["stdout"] == "pod stdout", uri
        assert logs["custom_log_missing"] is True
    assert store.reads == []


async def test_an_oversized_custom_report_is_not_returned_in_part(
    session, admin_user, env_version, compute, store, results_bucket, monkeypatch
):
    from app.adapters.models import ObjectTooLarge

    run = await _custom_run(session, admin_user, env_version)
    uri = f"{_outdir(run)}/report/report.html"
    run.output_files_json = {"report_path": uri, "report_format": "html"}
    await session.commit()

    async def too_large(u, *, max_bytes):
        store.reads.append(u)
        raise ObjectTooLarge(u)

    monkeypatch.setattr(store, "read_current", too_large)
    assert await PipelineMonitorService.report_for_run(session, run) == ""


async def test_an_unauthorizable_output_location_refuses_the_read(session, admin_user, env_version, compute, store):
    """No results store configured: the run's location cannot be proven, so nothing is read."""
    run = await _custom_run(session, admin_user, env_version)
    run.output_files_json = {"report_path": f"{_outdir(run)}/report/report.html", "report_format": "html"}
    await session.commit()
    with patch.object(store, "resolve_uri", AsyncMock(side_effect=ValidationError("no store"))):
        assert await PipelineMonitorService.report_for_run(session, run) == ""
    assert store.reads == []


# -- every diagnostic read uses the recorded identity --------------------------------------------


async def test_conflicting_handles_start_no_progress_or_failure_log_read(session, admin_user, store):
    from app.adapters.compute.kubernetes import _job_status_from_dict

    run = await _nextflow_run(session, admin_user, compute_job_ref=JOB, k8s_job_name="bioaf-pipeline-6-1765700000")
    run.status = "running"
    await session.commit()
    compute = MagicMock()
    compute.get_job_status = AsyncMock(return_value=_job_status_from_dict({"status": "failed"}))
    compute.get_task_scheduling = AsyncMock(return_value=None)
    compute.get_task_terminations = AsyncMock(return_value=None)
    compute.get_job_progress = AsyncMock()
    compute.get_job_logs = AsyncMock(return_value="someone else's log")
    compute.persist_job_logs = AsyncMock(return_value=True)
    storage = MagicMock()
    storage.collect_outputs = AsyncMock(return_value=[])
    with (
        patch("app.services.pipeline_monitor_service.get_compute_adapter", return_value=compute),
        patch("app.services.pipeline_monitor_service.get_storage_adapter", return_value=storage),
        patch("app.services.experiment_service.ExperimentService.update_status", AsyncMock()),
    ):
        await PipelineMonitorService._sync_k8s_run(session, run, JOB)
    assert run.status == "failed"
    compute.get_job_progress.assert_not_awaited()
    compute.get_job_logs.assert_not_awaited()
    compute.persist_job_logs.assert_not_awaited()
    assert "someone else" not in (run.error_message or "")


async def test_legacy_process_logs_use_the_recorded_job_never_the_run_number(session, admin_user, compute, store):
    from app.models.pipeline_process import PipelineProcess

    legacy = await _nextflow_run(session, admin_user, slurm_job_id="12345")
    bare = await _nextflow_run(session, admin_user)
    for r in (legacy, bare):
        session.add(PipelineProcess(pipeline_run_id=r.id, process_name="ALIGN", status="completed"))
    await session.commit()

    logs = await PipelineMonitorService.logs_for_run(session, legacy, "ALIGN")
    assert logs == {"stdout": "pod stdout", "stderr": ""}
    compute.get_job_logs.assert_awaited_once_with("12345", run_id=legacy.id, namespace=None)

    compute.get_job_logs.reset_mock()
    assert await PipelineMonitorService.logs_for_run(session, bare, "ALIGN") == {"stdout": "", "stderr": ""}
    compute.get_job_logs.assert_not_awaited()


# -- exact relative paths ------------------------------------------------------------------------


def _objects(*uris):
    from app.adapters.models import StoredObject

    return [StoredObject(filename=u.rsplit("/", 1)[1], storage_uri=u) for u in uris]


@pytest.mark.parametrize("reverse", [False, True])
def test_discovery_matches_the_whole_path_under_the_run_folder(reverse):
    from app.services.pipeline_monitor_service import _find_custom_log, _find_custom_report

    outdir = "gs://bioaf-results-t/experiments/1/pipeline-runs/2"
    uris = [
        f"{outdir}/archive/logs/analysis.log",
        f"{outdir}/logs/analysis.log",
        f"{outdir}/subdir/report/report.html",
        f"{outdir}/report/report.html",
    ]
    collected = _objects(*(reversed(uris) if reverse else uris))
    assert _find_custom_log(collected, "/outputs/logs/analysis.log", outdir) == f"{outdir}/logs/analysis.log"
    assert _find_custom_report(collected, outdir) == (f"{outdir}/report/report.html", "html")


def test_a_nested_report_alone_is_not_the_run_report():
    from app.services.pipeline_monitor_service import _find_custom_report

    outdir = "gs://bioaf-results-t/experiments/1/pipeline-runs/2"
    assert _find_custom_report(_objects(f"{outdir}/subdir/report/report.html"), outdir) == (None, None)


async def test_reads_refuse_a_lookalike_path_inside_the_run_folder(
    session, admin_user, env_version, compute, store, results_bucket
):
    run = await _custom_run(session, admin_user, env_version, log_file_path="/outputs/logs/analysis.log")
    for report, log in [
        (f"{_outdir(run)}/subdir/report/report.html", f"{_outdir(run)}/archive/logs/analysis.log"),
    ]:
        store.objects[report] = b"<html>nested</html>"
        store.objects[log] = b"archived log"
        run.output_files_json = {"report_path": report, "report_format": "html", "custom_log_path": log}
        await session.commit()
        run = await _fresh(session, run)
        assert await PipelineMonitorService.report_for_run(session, run) == ""
        logs = await PipelineMonitorService.logs_for_run(session, run, "")
        assert logs["custom_log_missing"] is True
    assert store.reads == []
