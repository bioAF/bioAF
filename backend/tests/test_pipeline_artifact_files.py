"""A run's report.html and trace.tsv Files behave like any other File.

Owner decision (2026-12-14, fourth review): every launch's report and trace live under its own
launch id, so no other launch can write them; the Files are served, downloaded, moved and exported
like any other File, by their storage location. (An earlier special rule refused moved Files and
diverged from exports; it was removed.)
"""

from __future__ import annotations

import pytest
import pytest_asyncio

from app.models.experiment import Experiment
from app.models.pipeline_run import PipelineRun
from app.platform.platform_config_service import PlatformConfigService
from app.platform.run_diagnostics_layout import report_key, trace_key
from app.services.pipeline_output_service import PipelineOutputService
from tests.test_nextflow_metadata_registration import JOB, RAW
from tests.test_nextflow_metadata_registration import cloud as _cloud_fixture

pytestmark = pytest.mark.asyncio

# The same two-provider fixture: real GCS and S3 adapters over in-memory providers.
cloud = _cloud_fixture

LAUNCH = "d" * 32


@pytest_asyncio.fixture
async def run(session, admin_user):
    await PlatformConfigService.set(session, "raw_bucket_name", RAW)
    exp = Experiment(organization_id=admin_user.organization_id, name="Files Exp", status="processing")
    session.add(exp)
    await session.flush()
    r = PipelineRun(
        organization_id=admin_user.organization_id,
        experiment_id=exp.id,
        submitted_by_user_id=admin_user.id,
        pipeline_name="nf-core/rnaseq",
        status="completed",
        compute_job_ref=JOB,
        k8s_job_name=JOB,
        provider_metadata={"job_name": JOB, "job_uid": "uid-mine", "launch_id": LAUNCH},
    )
    session.add(r)
    await session.commit()
    return r


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


async def _files(session, run, fake):
    fake.put(RAW, report_key(JOB, LAUNCH), b"<html>mine</html>")
    fake.put(RAW, trace_key(JOB, LAUNCH), b"task_id\tstatus\n1\tCOMPLETED\n")
    files = await PipelineOutputService.register_nextflow_metadata(session, run)
    await session.commit()
    return {f.filename: f for f in files}


async def test_report_and_trace_files_are_served_and_downloaded_like_any_file(client, admin_token, session, run, cloud):
    adapter, fake = cloud
    files = await _files(session, run, fake)
    assert files["report.html"].storage_uri == adapter.build_uri(RAW, report_key(JOB, LAUNCH))
    for name, data in (("report.html", b"<html>mine</html>"), ("trace.tsv", b"task_id\tstatus\n1\tCOMPLETED\n")):
        content = await client.get(f"/api/files/{files[name].id}/content", headers=_auth(admin_token))
        assert (content.status_code, content.content) == (200, data)
        download = await client.get(f"/api/files/{files[name].id}/download", headers=_auth(admin_token))
        assert download.status_code == 200
        assert "generation=" not in download.json()["download_url"]


async def test_a_report_file_linked_to_another_experiment_still_reads(
    client, admin_token, session, run, cloud, admin_user
):
    _, fake = cloud
    files = await _files(session, run, fake)
    other = Experiment(organization_id=admin_user.organization_id, name="Other Exp", status="processing")
    session.add(other)
    await session.commit()
    report = files["report.html"]
    linked = await client.post(
        f"/api/files/{report.id}/link", json={"experiment_id": other.id}, headers=_auth(admin_token)
    )
    assert linked.status_code == 200, linked.text
    content = await client.get(f"/api/files/{report.id}/content", headers=_auth(admin_token))
    assert (content.status_code, content.content) == (200, b"<html>mine</html>")
