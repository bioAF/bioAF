"""A run's report.html and trace.tsv Files serve exactly this launch's bytes, or refuse.

Third review, finding 2. The run page already serves exactly the version this launch's capture
recorded; File content and download did not, so a later object at the same name was served to an
authorized caller. Those two File types now use the same launch evidence: content serves the
recorded version, download signs a link pinned to it (GCS generation, S3 VersionId), and when
that cannot be guaranteed both answer 409 (owner decision, 2026-12-14). Launches with their own
launch id cannot be overwritten by another launch at all; this is the backstop. Other Files, the
permission, token and audit rules are unchanged.
"""

from __future__ import annotations

import pytest
import pytest_asyncio
from sqlalchemy import select

from app.adapters import registry
from app.models.audit_log import AuditLog
from app.models.experiment import Experiment
from app.models.pipeline_run import PipelineRun
from app.platform.platform_config_service import PlatformConfigService
from app.platform.run_diagnostics_layout import pipeline_log_key, report_key, trace_key
from app.services.pipeline_output_service import PipelineOutputService
from tests.test_nextflow_metadata_registration import JOB, RAW
from tests.test_nextflow_metadata_registration import cloud as _cloud_fixture

pytestmark = pytest.mark.asyncio

# The same two-provider fixture: real GCS and S3 adapters over in-memory providers.
cloud = _cloud_fixture

REFUSAL = "This file was replaced in storage by another run, so bioAF can no longer serve its original contents."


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
        provider_metadata={"job_name": JOB, "job_uid": "uid-mine"},
    )
    session.add(r)
    await session.commit()
    return r


async def _capture(cloud, run_id, report: bytes | None, trace: bytes | None):
    adapter, fake = cloud
    meta = {"bioaf-job-uid": "uid-mine", "bioaf-run-id": str(run_id)}
    for name, key, data in (("report", report_key(JOB), report), ("trace", trace_key(JOB), trace)):
        if data is None:
            meta[f"bioaf-{name}-version"] = "absent"
            continue
        fake.put(RAW, key, data)
        ident = await adapter.object_identity(adapter.build_uri(RAW, key))
        meta[f"bioaf-{name}-version"], meta[f"bioaf-{name}-size"] = ident.version, str(ident.size_bytes)
    fake.put(RAW, pipeline_log_key(JOB), b"log", metadata=meta)


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


async def _files(session, run):
    files = await PipelineOutputService.register_nextflow_metadata(session, run)
    await session.commit()
    return {f.filename: f for f in files}


async def test_content_serves_exactly_the_recorded_report_after_it_is_replaced(
    client, admin_token, session, run, cloud
):
    _, fake = cloud
    await _capture(cloud, run.id, b"<html>mine</html>", b"task_id\tstatus\n1\tCOMPLETED\n")
    files = await _files(session, run)
    fake.put(RAW, report_key(JOB), b"<html>another launch</html>")  # replaced after registration
    resp = await client.get(f"/api/files/{files['report.html'].id}/content", headers=_auth(admin_token))
    if resp.status_code == 200:
        assert resp.content == b"<html>mine</html>"
    else:
        assert (resp.status_code, resp.json()["detail"]) == (409, REFUSAL)
    assert b"another launch" not in resp.content


async def test_download_signs_a_link_pinned_to_the_recorded_version(client, admin_token, session, run, cloud):
    adapter, fake = cloud
    await _capture(cloud, run.id, b"<html>mine</html>", None)
    files = await _files(session, run)
    recorded = await adapter.object_identity(adapter.build_uri(RAW, report_key(JOB)))
    resp = await client.get(f"/api/files/{files['report.html'].id}/download", headers=_auth(admin_token))
    assert resp.status_code == 200
    url = resp.json()["download_url"]
    kind, _, value = recorded.version.partition(":")
    assert value in url and ("generation" in url if kind == "generation" else "VersionId" in url)
    actions = (await session.execute(select(AuditLog.action).where(AuditLog.entity_type == "file"))).scalars().all()
    assert "download" in actions


async def test_a_report_this_launch_never_wrote_is_refused_by_content_and_download(
    client, admin_token, session, run, cloud, monkeypatch
):
    adapter, fake = cloud
    await _capture(cloud, run.id, b"<html>mine</html>", None)
    files = await _files(session, run)
    # The capture record now says nothing was this launch's (as for a report written afterwards).
    log_meta = {"bioaf-job-uid": "uid-mine", "bioaf-run-id": str(run.id), "bioaf-report-version": "absent"}
    fake.objects.pop((RAW, pipeline_log_key(JOB)))
    fake.put(RAW, pipeline_log_key(JOB), b"log", metadata=log_meta)
    for route in ("content", "download"):
        resp = await client.get(f"/api/files/{files['report.html'].id}/{route}", headers=_auth(admin_token))
        assert (resp.status_code, resp.json()["detail"]) == (409, REFUSAL)


async def test_without_a_capture_record_the_current_object_is_served(client, admin_token, session, run, cloud):
    _, fake = cloud
    fake.put(RAW, report_key(JOB), b"<html>current</html>")
    files = await _files(session, run)
    resp = await client.get(f"/api/files/{files['report.html'].id}/content", headers=_auth(admin_token))
    assert (resp.status_code, resp.content) == (200, b"<html>current</html>")


async def test_other_files_are_served_as_before(client, admin_token, session, run, cloud, admin_user):
    from app.services.file_service import FileService

    adapter, fake = cloud
    fake.put("bioaf-results-t", "experiments/1/out.txt", b"plain output")
    record = await FileService.create_file_record(
        session,
        org_id=admin_user.organization_id,
        user_id=admin_user.id,
        filename="out.txt",
        storage_uri=adapter.build_uri("bioaf-results-t", "experiments/1/out.txt"),
        size_bytes=12,
        md5_checksum=None,
        file_type="other",
        experiment_id=run.experiment_id,
        source_type="pipeline_output",
        source_pipeline_run_id=run.id,
        artifact_type="table",
    )
    await FileService.finalize_registration(session, record)
    await session.commit()
    resp = await client.get(f"/api/files/{record.id}/content", headers=_auth(admin_token))
    assert (resp.status_code, resp.content) == (200, b"plain output")
    assert registry  # the registry's storage adapter is the fixture's
