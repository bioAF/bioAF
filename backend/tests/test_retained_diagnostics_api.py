"""The run page's API reads a run's retained diagnostics after its pod is gone, on either cloud.

An authenticated round trip: the head pod's log is captured through the real Kubernetes branch and
the selected storage adapter (real GCS or S3 adapter over an in-memory provider), Nextflow's report
and trace are at their launch destinations, the Job and pod are cleaned up, both adapters are
rebuilt (a backend restart), and the logs and report routes answer from storage.
"""

from __future__ import annotations

import pytest
import pytest_asyncio

from app.adapters import registry
from app.models.experiment import Experiment
from app.models.pipeline_run import PipelineRun
from app.platform.platform_config_service import PlatformConfigService
from app.platform.run_diagnostics_layout import report_key, trace_key
from app.services.pipeline_log_capture import capture_run_log
from tests.test_retained_pipeline_diagnostics import (
    JOB,
    JOB_UID,
    POD_LOG,
    RAW,
    REPORT,
    TRACE,
    _adapter,
    _Cluster,
    _job,
    _pod,
    _seed,
    _stale_google,
)
from tests.test_retained_pipeline_diagnostics import cloud as _cloud_fixture

# The same two-cloud fixture (GCP and AWS through the cloud policy, real storage adapters).
cloud = _cloud_fixture

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def run(session, admin_user):
    await PlatformConfigService.set(session, "raw_bucket_name", RAW)
    exp = Experiment(organization_id=admin_user.organization_id, name="API Exp", status="processing")
    session.add(exp)
    await session.flush()
    r = PipelineRun(
        organization_id=admin_user.organization_id,
        experiment_id=exp.id,
        pipeline_name="nf-core/rnaseq",
        status="completed",
        compute_job_ref=JOB,
        k8s_job_name=JOB,
        k8s_namespace="bioaf-pipelines",
        provider_metadata={"job_name": JOB, "namespace": "bioaf-pipelines", "job_uid": JOB_UID},
    )
    session.add(r)
    await session.commit()
    return r


async def test_logs_and_report_are_served_after_cleanup_and_restart(
    client,
    admin_token,
    run,
    cloud,
    mode_adapter_factory,
    monkeypatch,
):
    cluster = _Cluster(job=_job(run_label=str(run.id)), pods=[_pod(f"{JOB}-abcde")])
    # Nextflow wrote its report and trace before the head pod ended; the capture then records them.
    _seed(cloud, report_key(JOB), REPORT.encode())
    _seed(cloud, trace_key(JOB), TRACE.encode())
    live = _adapter(mode_adapter_factory, monkeypatch, cluster, _stale_google(cloud))
    assert await capture_run_log(run, live) is True

    cluster.pods, cluster.job = [], None  # the Job's TTL removed it
    restarted = _adapter(mode_adapter_factory, monkeypatch, cluster, _stale_google(cloud))
    monkeypatch.setattr(registry, "_compute_adapter", restarted)

    headers = {"Authorization": f"Bearer {admin_token}"}
    logs = await client.get(f"/api/pipeline-runs/{run.id}/logs", headers=headers)
    assert logs.status_code == 200
    assert logs.json() == {"stdout": POD_LOG.decode(), "stderr": ""}
    report = await client.get(f"/api/pipeline-runs/{run.id}/report", headers=headers)
    assert report.status_code == 200
    assert report.text.startswith("<html><head></head><body><h1>Nextflow report</h1>")
    assert cloud.storage_trap.calls == 0
