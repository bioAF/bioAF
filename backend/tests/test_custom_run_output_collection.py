"""What a finished Custom Pipeline run registers from its output location, on GCS and S3.

The Job's EXIT trap saves ``/outputs`` under the run's one authorized location; the monitor then
lists that location, records ``output_files_json`` and registers File records. Real local-mode GCS
and S3 adapters over a temporary object root, real database rows. Runs N and 10N share a key
prefix, so a listing that is not separator-bounded would read the other run's files.
"""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
from sqlalchemy import func, select

from app.adapters.compute.kubernetes import _job_status_from_dict
from app.adapters.storage import gcs as gcs_module
from app.adapters.storage import s3 as s3_module
from app.adapters.storage.gcs import GcsStorageProvider
from app.adapters.storage.s3 import S3StorageProvider
from app.models.custom_pipeline import CustomPipeline
from app.models.custom_pipeline_version import CustomPipelineVersion
from app.models.environment import Environment
from app.models.environment_version import EnvironmentVersion
from app.models.experiment import Experiment
from app.models.file import File
from app.models.pipeline_run import PipelineRun
from app.models.project import Project
from app.services.pipeline_monitor_service import PipelineMonitorService
from app.services.pipeline_output_service import PipelineOutputService
from app.services.run_output_location_service import RunOutputLocationService

BASE_ID = 7001  # runs 7001 and 70010: one key is a prefix of the other


@pytest.fixture(params=["gcs", "s3"])
def storage(request, tmp_path, monkeypatch):
    monkeypatch.setenv("BIOAF_COMPUTE_MODE", "local")
    module, cls = (gcs_module, GcsStorageProvider) if request.param == "gcs" else (s3_module, S3StorageProvider)
    monkeypatch.setattr(module, "LOCAL_DATA_ROOT", str(tmp_path / "data"))
    return cls(org_slug="t")


@pytest_asyncio.fixture
async def custom_version(session, admin_user):
    env = Environment(
        name="Collection Env",
        organization_id=admin_user.organization_id,
        created_by_user_id=admin_user.id,
        environment_type="pipeline",
    )
    session.add(env)
    await session.flush()
    env_version = EnvironmentVersion(
        environment_id=env.id,
        version_number=1,
        status="ready",
        definition_format="conda",
        definition_content="name: env\n",
        image_uri="registry.example/org1-env1-collection-env:v1.1",
        created_by_user_id=admin_user.id,
    )
    session.add(env_version)
    await session.flush()
    pipeline = CustomPipeline(
        organization_id=admin_user.organization_id,
        name="Collection",
        pipeline_key=f"collection-{admin_user.id}",
        created_by_user_id=admin_user.id,
    )
    session.add(pipeline)
    await session.flush()
    version = CustomPipelineVersion(
        custom_pipeline_id=pipeline.id,
        version_number=1,
        code_source_type="inline",
        code_content="echo hi",
        entrypoint_command="sh /code/script",
        environment_version_id=env_version.id,
        created_by_user_id=admin_user.id,
    )
    session.add(version)
    await session.flush()
    return version


async def _run(session, admin_user, version, run_id: int, *, scope: str) -> PipelineRun:
    experiment_id = project_id = None
    if scope == "experiment":
        exp = Experiment(
            organization_id=admin_user.organization_id,
            name=f"E{run_id}",
            owner_user_id=admin_user.id,
            status="processing",
        )
        session.add(exp)
        await session.flush()
        experiment_id = exp.id
    else:
        project = Project(
            organization_id=admin_user.organization_id, name=f"P{run_id}", created_by_user_id=admin_user.id
        )
        session.add(project)
        await session.flush()
        project_id = project.id
    run = PipelineRun(
        id=run_id,
        organization_id=admin_user.organization_id,
        experiment_id=experiment_id,
        project_id=project_id,
        submitted_by_user_id=admin_user.id,
        pipeline_name="Collection",
        pipeline_version="1",
        status="running",
        k8s_job_name=f"job-{run_id}",
        compute_job_ref=f"job-{run_id}",
        k8s_namespace="bioaf-pipelines",
        custom_pipeline_version_id=version.id,
        started_at=datetime.now(timezone.utc),
    )
    session.add(run)
    await session.flush()
    return run


async def _save(storage, location: str, files: dict[str, bytes]) -> None:
    """What the EXIT trap leaves behind: each file under the run's location."""
    import io

    for rel, data in files.items():
        await storage.upload_file(f"{location}/{rel}", io.BytesIO(data))


async def _registered(session, run_id: int) -> dict[str, File]:
    rows = (await session.execute(select(File).where(File.source_pipeline_run_id == run_id))).scalars()
    return {f.storage_uri: f for f in rows}


@pytest.mark.parametrize("scope", ["experiment", "project"])
@pytest.mark.asyncio
async def test_completed_and_failed_runs_register_exactly_their_own_saved_files(
    session, admin_user, custom_version, storage, scope
):
    first = await _run(session, admin_user, custom_version, BASE_ID, scope=scope)
    tenth = await _run(session, admin_user, custom_version, BASE_ID * 10, scope=scope)
    if scope == "project":
        # Two runs of one project, so their locations share the project's prefix.
        tenth.project_id = first.project_id
    else:
        tenth.experiment_id = first.experiment_id
    await session.flush()
    first_dir = await RunOutputLocationService.authorized_uri(session, first, storage)
    tenth_dir = await RunOutputLocationService.authorized_uri(session, tenth, storage)
    assert tenth_dir.startswith(first_dir)  # the prefix hazard is real for these two runs

    completed = {
        "report.html": b"<html>ok</html>",
        "nested/deeper/table.tsv": b"a\tb\n",
        ".hidden": b"h",
        "empty.txt": b"",
    }
    partial = {"partial.txt": b"written before exit 3"}
    await _save(storage, first_dir, completed)
    await _save(storage, tenth_dir, partial)
    await session.commit()

    statuses = {
        f"job-{BASE_ID}": _job_status_from_dict({"status": "completed", "pod_name": "p1"}),
        f"job-{BASE_ID * 10}": _job_status_from_dict({"status": "failed", "pod_name": "p2", "termination_reasons": []}),
    }
    compute = AsyncMock()
    run_ids = {f"job-{BASE_ID}": first.id, f"job-{BASE_ID * 10}": tenth.id}

    def status_of(ref, *, run_id=None, namespace=None, job_uid=None):
        # The monitor polls under the run's recorded identity: that run's id, no recorded UID.
        assert run_id == run_ids[ref] and job_uid is None
        return statuses[ref]

    compute.get_job_status.side_effect = status_of
    compute.get_job_logs.return_value = "exit 3"
    with (
        patch("app.services.pipeline_monitor_service.get_compute_adapter", return_value=compute),
        patch("app.services.pipeline_monitor_service.get_storage_adapter", return_value=storage),
        patch("app.services.experiment_service.ExperimentService.update_status", new_callable=AsyncMock),
    ):
        await PipelineMonitorService.sync_run_statuses(session)

    await session.refresh(first)
    await session.refresh(tenth)
    assert (first.status, tenth.status) == ("completed", "failed")
    for run, location, files in ((first, first_dir, completed), (tenth, tenth_dir, partial)):
        registered = await _registered(session, run.id)
        assert set(registered) == {f"{location}/{rel}" for rel in files}
        for rel, data in files.items():
            record = registered[f"{location}/{rel}"]
            assert record.size_bytes == len(data)
            # Read back independently of the listing, by the registered URI.
            read = await storage.read_bytes(record.storage_uri)
            assert hashlib.sha256(read).digest() == hashlib.sha256(data).digest()
        assert run.output_files_json is not None
        assert sorted(run.output_files_json["files"]) == sorted(r.rsplit("/", 1)[-1] for r in files)


@pytest.mark.asyncio
async def test_collecting_again_registers_nothing_twice(session, admin_user, custom_version, storage):
    run = await _run(session, admin_user, custom_version, BASE_ID + 1, scope="experiment")
    location = await RunOutputLocationService.authorized_uri(session, run, storage)
    await _save(storage, location, {"a.txt": b"a", "b/c.txt": b"c"})
    for _ in range(2):
        collected = await storage.collect_outputs(location, {"id": run.id, "experiment_id": run.experiment_id})
        await PipelineOutputService.register_outputs(
            session,
            run,
            [
                {"filename": f.filename, "gcs_uri": f.storage_uri, "size_bytes": f.size_bytes, "md5_hash": f.md5_hash}
                for f in collected
            ],
        )
        await session.flush()
    count = await session.scalar(select(func.count()).select_from(File).where(File.source_pipeline_run_id == run.id))
    assert count == 2


@pytest.mark.asyncio
async def test_a_run_with_empty_outputs_registers_nothing(session, admin_user, custom_version, storage):
    run = await _run(session, admin_user, custom_version, BASE_ID + 2, scope="experiment")
    location = await RunOutputLocationService.authorized_uri(session, run, storage)
    assert await storage.collect_outputs(location, {"id": run.id, "experiment_id": run.experiment_id}) == []
