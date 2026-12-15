"""Pipeline Run reads stay inside the caller's Organization.

Run detail already answers 404 for a run of another Organization. The diagnostic and
provenance reads must do the same: a foreign run gets exactly the response a missing
run gets, and the denial happens before any cluster, log, storage or signing call.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio

from app.models.experiment import Experiment
from app.models.organization import Organization
from app.models.pipeline_process import PipelineProcess
from app.models.pipeline_run import PipelineRun
from app.models.reference_dataset import ReferenceDataset, pipeline_run_references
from app.models.user import User
from app.services import api_key_service, service_account_service
from app.services.auth_service import AuthService
from app.services.bootstrap_roles import seed_builtin_roles

MISSING_RUN_ID = 987654


def _bearer(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def _reference(org_id: int, name: str) -> ReferenceDataset:
    return ReferenceDataset(
        organization_id=org_id,
        name=name,
        category="genome",
        scope="organization",
        version="1",
        gcs_prefix=f"gs://refs/{name}/",
    )


async def _run(session, org_id: int, experiment: Experiment, **fields) -> PipelineRun:
    run = PipelineRun(
        organization_id=org_id,
        experiment_id=experiment.id,
        pipeline_name="nf-core/rnaseq",
        status="completed",
        **fields,
    )
    session.add(run)
    await session.flush()
    return run


@pytest_asyncio.fixture
async def world(session, admin_user):
    org_id = admin_user.organization_id
    other_org = Organization(name="Other Org", setup_complete=True)
    session.add(other_org)
    await session.flush()
    other_roles = await seed_builtin_roles(session, other_org.id)
    outsider = User(
        email="outsider-runs@other.test",
        password_hash=AuthService.hash_password("outsiderpass1"),
        role_id=other_roles["admin"],
        organization_id=other_org.id,
        status="active",
    )
    session.add(outsider)

    mine = Experiment(organization_id=org_id, name="Mine", status="pipeline_complete")
    theirs = Experiment(organization_id=other_org.id, name="Theirs", status="pipeline_complete")
    session.add_all([mine, theirs])
    await session.flush()

    run = await _run(
        session, org_id, mine, compute_job_ref="default/bioaf-rnaseq-1-1700000000", parameters_json={"genome": "GRCh38"}
    )
    foreign_run = await _run(
        session,
        other_org.id,
        theirs,
        compute_job_ref="default/bioaf-rnaseq-2-1700000001",
        parameters_json={"genome": "foreign-secret-genome"},
        output_files_json={"report_path": "gs://foreign/report.html"},
    )
    # A legacy run of the other Organization: no compute handle, only process rows.
    foreign_legacy = await _run(session, other_org.id, theirs)
    session.add(PipelineProcess(pipeline_run_id=foreign_legacy.id, process_name="ALIGN", status="completed"))

    my_ref = _reference(org_id, "my-genome")
    foreign_ref = _reference(other_org.id, "foreign-genome")
    session.add_all([my_ref, foreign_ref])
    await session.flush()
    await session.execute(
        pipeline_run_references.insert(),
        [
            {"pipeline_run_id": run.id, "reference_dataset_id": my_ref.id},
            # A corrupt link: my run names a dataset owned by the other Organization.
            {"pipeline_run_id": run.id, "reference_dataset_id": foreign_ref.id},
            {"pipeline_run_id": foreign_run.id, "reference_dataset_id": foreign_ref.id},
        ],
    )
    await session.commit()

    outsider_token = AuthService.create_token(
        outsider.id, outsider.email, outsider.role_id, other_org.id, role_name="admin"
    )
    return SimpleNamespace(
        run=run.id,
        foreign_run=foreign_run.id,
        foreign_legacy=foreign_legacy.id,
        my_ref=my_ref.name,
        outsider_token=outsider_token,
    )


@pytest.fixture
def providers():
    """Every provider entry point a run read could reach, recording each call."""
    compute = MagicMock()
    compute.get_job_logs = AsyncMock(return_value="pod log text")
    compute.get_job_report = AsyncMock(return_value="<html>report</html>")
    storage = MagicMock()
    storage.read_text = AsyncMock(return_value="stored text")
    with (
        patch("app.services.pipeline_monitor_service.get_compute_adapter", return_value=compute) as get_compute,
        patch("app.services.pipeline_monitor_service.get_storage_adapter", return_value=storage) as get_storage,
    ):
        yield SimpleNamespace(compute=compute, storage=storage, get_compute=get_compute, get_storage=get_storage)


def _assert_untouched(providers) -> None:
    assert providers.get_compute.call_count == 0
    assert providers.get_storage.call_count == 0
    assert providers.compute.get_job_logs.await_count == 0
    assert providers.compute.get_job_report.await_count == 0
    assert providers.storage.read_text.await_count == 0


READ_PATHS = [
    "/api/pipeline-runs/{id}/logs",
    "/api/pipeline-runs/{id}/logs?source=pod",
    "/api/pipeline-runs/{id}/logs/ALIGN",
    "/api/pipeline-runs/{id}/report",
    "/api/pipeline-runs/{id}/provenance",
    "/api/pipeline-runs/{id}/provenance?format=yaml",
    "/api/pipeline-runs/{id}/references",
]


@pytest.mark.asyncio
@pytest.mark.parametrize("path", READ_PATHS)
async def test_foreign_run_answers_like_a_missing_run_without_provider_calls(
    client, admin_token, world, providers, path
):
    missing = await client.get(path.format(id=MISSING_RUN_ID), headers=_bearer(admin_token))
    for foreign_id in (world.foreign_run, world.foreign_legacy):
        foreign = await client.get(path.format(id=foreign_id), headers=_bearer(admin_token))
        assert (foreign.status_code, foreign.headers.get("content-type"), foreign.content) == (
            missing.status_code,
            missing.headers.get("content-type"),
            missing.content,
        ), foreign_id
        assert b"foreign" not in foreign.content
    _assert_untouched(providers)


@pytest.mark.asyncio
async def test_missing_run_responses_are_unchanged(client, admin_token, world, providers):
    """The missing-ID answers each route already gave; foreign runs now match them."""
    logs = await client.get(f"/api/pipeline-runs/{MISSING_RUN_ID}/logs", headers=_bearer(admin_token))
    assert (logs.status_code, logs.json()) == (200, {"stdout": "", "stderr": ""})
    report = await client.get(f"/api/pipeline-runs/{MISSING_RUN_ID}/report", headers=_bearer(admin_token))
    assert (report.status_code, report.text) == (200, "")
    provenance = await client.get(f"/api/pipeline-runs/{MISSING_RUN_ID}/provenance", headers=_bearer(admin_token))
    assert provenance.status_code == 404
    refs = await client.get(f"/api/pipeline-runs/{MISSING_RUN_ID}/references", headers=_bearer(admin_token))
    assert (refs.status_code, refs.json()) == (200, {"references": []})


@pytest.mark.asyncio
async def test_own_run_reads_still_reach_their_sources(client, admin_token, world, providers):
    logs = await client.get(f"/api/pipeline-runs/{world.run}/logs", headers=_bearer(admin_token))
    assert logs.json() == {"stdout": "pod log text", "stderr": ""}
    report = await client.get(f"/api/pipeline-runs/{world.run}/report", headers=_bearer(admin_token))
    assert "report" in report.text
    provenance = await client.get(f"/api/pipeline-runs/{world.run}/provenance", headers=_bearer(admin_token))
    assert provenance.status_code == 200
    assert provenance.json()["parameters"] == {"genome": "GRCh38"}


@pytest.mark.asyncio
async def test_references_exclude_datasets_of_another_organization(client, admin_token, world, providers):
    refs = await client.get(f"/api/pipeline-runs/{world.run}/references", headers=_bearer(admin_token))
    assert [r["name"] for r in refs.json()["references"]] == [world.my_ref]


@pytest.mark.asyncio
async def test_compare_treats_foreign_ids_as_missing_before_building_diffs(client, admin_token, world, providers):
    mixed = await client.post(
        "/api/pipeline-runs/compare",
        json={"run_ids": [world.run, world.foreign_run]},
        headers=_bearer(admin_token),
    )
    with_missing = await client.post(
        "/api/pipeline-runs/compare",
        json={"run_ids": [world.run, MISSING_RUN_ID]},
        headers=_bearer(admin_token),
    )
    assert mixed.status_code == with_missing.status_code == 200
    assert mixed.json() == with_missing.json()
    assert [r["id"] for r in mixed.json()["runs"]] == [world.run]
    assert mixed.json()["parameter_diffs"] == {}
    assert "foreign" not in mixed.text


@pytest.mark.asyncio
async def test_other_organization_sees_its_own_run_and_not_mine(client, world, providers):
    theirs = await client.get(
        f"/api/pipeline-runs/{world.foreign_run}/provenance", headers=_bearer(world.outsider_token)
    )
    assert theirs.status_code == 200
    mine = await client.get(f"/api/pipeline-runs/{world.run}/provenance", headers=_bearer(world.outsider_token))
    assert mine.status_code == 404


@pytest.mark.asyncio
async def test_role_without_pipeline_view_is_refused_before_lookup(client, session, admin_user, world, providers):
    # The built-in Viewer role does not grant pipelines:view.
    role_id = admin_user._test_role_map["viewer"]
    user = User(
        email="no-pipelines@test.com",
        password_hash=AuthService.hash_password("nopipelines1"),
        role_id=role_id,
        organization_id=admin_user.organization_id,
        status="active",
    )
    session.add(user)
    await session.commit()
    token = AuthService.create_token(user.id, user.email, role_id, admin_user.organization_id)
    for path in READ_PATHS:
        response = await client.get(path.format(id=world.run), headers=_bearer(token))
        assert response.status_code == 403, path
    _assert_untouched(providers)


@pytest.mark.asyncio
async def test_api_key_without_pipeline_scope_is_refused(client, session, admin_user, world, providers):
    sa = await service_account_service.create(
        session,
        org_id=admin_user.organization_id,
        display_name="Sync",
        role_id=admin_user.role_id,
        created_by_user_id=admin_user.id,
    )
    _, secret = await api_key_service.mint(
        session,
        org_id=admin_user.organization_id,
        sa_user_id=sa.id,
        name="samples-only",
        scopes=["samples:view"],
        created_by_user_id=admin_user.id,
    )
    await session.commit()
    for path in READ_PATHS:
        response = await client.get(path.format(id=world.run), headers=_bearer(secret))
        assert response.status_code == 403, path
    _assert_untouched(providers)
