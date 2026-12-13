"""The cluster configuration API on both clouds (step 06).

GET reports the active configuration with provider-correct defaults and the provider's catalog;
POST keeps the one configure/plan/auto-apply workflow, refuses an edit the provider cannot represent
before anything is written, and on AWS records which fields the edit configures. Terraform is faked;
platform_config rows are real.
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import text

from tests.test_stack_api import _set_config

URL = "/api/v1/infrastructure/cluster/config"

SEEDED = {
    "k8s_pipeline_machine_type": "n2-highmem-16",
    "k8s_pipeline_max_nodes": "7",
    "k8s_pipeline_use_spot": "true",
    "k8s_pipeline_disk_size_gb": "100",
    "k8s_pipeline_disk_type": "pd-standard",
    "k8s_interactive_machine_type": "e2-standard-8",
    "k8s_interactive_max_nodes": "5",
}


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


async def _install(session, provider, **rows):
    await _set_config(session, "cloud_provider", provider)
    await _set_config(session, "compute_deployed", "true")
    await _set_config(session, "compute_stack", "kubernetes")
    await _set_config(session, "gke_cluster_name", "bioaf-acme-c0ffee")
    for key, value in {**SEEDED, **rows}.items():
        await _set_config(session, key, value)
    await session.commit()


async def _row(session, key):
    return (await session.execute(text("SELECT value FROM platform_config WHERE key = :k").bindparams(k=key))).scalar()


def _planned():
    run = MagicMock()
    run.id = 99
    run.status = "awaiting_confirmation"
    return run


async def _post(client, token, body, key=None):
    headers = _auth(token)
    if key:
        headers["Idempotency-Key"] = key
    with (
        patch(
            "app.api.stack_deploy.TerraformExecutor.run_plan", new_callable=AsyncMock, return_value=_planned()
        ) as plan,
        patch("app.api.stack_deploy._run_apply_background", new_callable=AsyncMock),
    ):
        response = await client.post(URL, json=body, headers=headers)
    return response, plan


async def _operations(session):
    return (await session.execute(text("SELECT count(*) FROM infrastructure_operations"))).scalar()


# --- GET ------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_gcp_reports_its_rows_and_its_existing_catalog(client, admin_token, session):
    await _install(session, "gcp")
    body = (await client.get(URL, headers=_auth(admin_token))).json()
    assert body["k8s_pipeline_machine_type"] == "n2-highmem-16"
    assert body["k8s_pipeline_max_nodes"] == 7
    assert body["k8s_pipeline_disk_type"] == "pd-standard"
    assert body["cloud_provider"] == "gcp"
    assert body["unresolved_settings"] == []
    catalog = body["catalog"]
    assert [m["value"] for m in catalog["pipeline_machines"]] == ["n2-highmem-8", "n2-highmem-16", "n2-highmem-32"]
    assert [d["value"] for d in catalog["disk_types"]] == ["pd-standard", "pd-balanced", "pd-ssd"]
    assert catalog["disk_unit"] == "GB"
    assert body["pipeline_machine_shape"] == {"cpu": 16, "memory_gb": 128}


@pytest.mark.asyncio
async def test_gcp_keeps_a_custom_machine_visible_with_its_shape(client, admin_token, session):
    await _install(session, "gcp", k8s_interactive_machine_type="n2-standard-32")
    body = (await client.get(URL, headers=_auth(admin_token))).json()
    assert body["k8s_interactive_machine_type"] == "n2-standard-32"
    assert body["interactive_machine_shape"] == {"cpu": 32, "memory_gb": 128}


@pytest.mark.asyncio
async def test_an_upgraded_aws_installation_reports_what_it_runs_not_its_seeded_rows(client, admin_token, session):
    await _install(session, "aws")
    body = (await client.get(URL, headers=_auth(admin_token))).json()
    assert body["cloud_provider"] == "aws"
    assert body["k8s_pipeline_machine_type"] == "r5.4xlarge"
    assert body["k8s_pipeline_max_nodes"] == 20
    assert body["k8s_interactive_machine_type"] == "m5.2xlarge"
    # Not read yet: reported as unknown, never assumed.
    assert body["k8s_pipeline_disk_type"] is None
    assert body["unresolved_settings"] == ["k8s_pipeline_disk_type"]
    assert body["pipeline_disk_change"] == "replace_pool"
    catalog = body["catalog"]
    assert catalog["disk_unit"] == "GiB"
    assert [d["value"] for d in catalog["disk_types"]] == ["gp3", "gp2"]
    assert "r5.4xlarge" in [m["value"] for m in catalog["pipeline_machines"]]
    assert body["pipeline_machine_shape"] == {"cpu": 16, "memory_gb": 128}


@pytest.mark.asyncio
async def test_aws_quota_is_unverified_without_reading_google(client, admin_token, session):
    await _install(session, "aws")
    body = (await client.get(URL, headers=_auth(admin_token))).json()
    assert body["pipeline_pool_quota"]["status"] == "unverified"


# --- POST -----------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_aws_refuses_a_gce_disk_type_before_any_operation_or_write(client, admin_token, session):
    await _install(session, "aws")
    response, plan = await _post(client, admin_token, {"k8s_pipeline_disk_type": "pd-ssd"})
    assert response.status_code == 422
    assert "gp3 or gp2" in response.json()["detail"]
    plan.assert_not_called()
    assert await _row(session, "k8s_pipeline_disk_type") == "pd-standard"
    assert await _row(session, "aws_cluster_settings_adopted") is None
    assert await _operations(session) == 0


@pytest.mark.asyncio
async def test_gcp_refuses_an_ebs_disk_type_before_any_write(client, admin_token, session):
    await _install(session, "gcp")
    response, plan = await _post(client, admin_token, {"k8s_pipeline_disk_type": "gp3"})
    assert response.status_code == 422
    plan.assert_not_called()
    assert await _row(session, "k8s_pipeline_disk_type") == "pd-standard"


@pytest.mark.asyncio
async def test_gcp_still_refuses_an_unknown_disk_type_at_request_validation(client, admin_token, session):
    await _install(session, "gcp")
    response, _ = await _post(client, admin_token, {"k8s_pipeline_disk_type": "hyperdisk"})
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_gcp_writes_and_plans_exactly_as_before(client, admin_token, session):
    await _install(session, "gcp")
    response, plan = await _post(client, admin_token, {"k8s_pipeline_disk_type": "pd-ssd", "k8s_pipeline_max_nodes": 9})
    assert response.status_code == 200
    assert response.json()["run_id"] == 99
    plan.assert_awaited_once()
    assert await _row(session, "k8s_pipeline_disk_type") == "pd-ssd"
    assert await _row(session, "k8s_pipeline_max_nodes") == "9"
    assert await _row(session, "aws_cluster_settings_adopted") is None


@pytest.mark.asyncio
async def test_aws_stores_an_exact_alias_as_its_ec2_type_and_configures_only_that_field(client, admin_token, session):
    await _install(session, "aws")
    response, plan = await _post(client, admin_token, {"k8s_pipeline_machine_type": "n2-highmem-32"})
    assert response.status_code == 200
    plan.assert_awaited_once()
    assert await _row(session, "k8s_pipeline_machine_type") == "r5.8xlarge"
    assert json.loads(await _row(session, "aws_cluster_settings_adopted")) == ["k8s_pipeline_machine_type"]
    # The seeded max-nodes row stays history: it is not configured by this edit.
    body = (await client.get(URL, headers=_auth(admin_token))).json()
    assert body["k8s_pipeline_machine_type"] == "r5.8xlarge"
    assert body["k8s_pipeline_max_nodes"] == 20


@pytest.mark.asyncio
async def test_aws_records_an_explicit_disk_edit_but_not_an_echo(client, admin_token, session):
    await _install(session, "aws")
    echo, _ = await _post(client, admin_token, {"k8s_pipeline_disk_size_gb": 100}, key="echo")
    assert echo.status_code == 200
    assert not await _row(session, "aws_pipeline_disk_edit")
    edit, _ = await _post(client, admin_token, {"k8s_pipeline_disk_size_gb": 200}, key="edit")
    assert edit.status_code == 200
    recorded = json.loads(await _row(session, "aws_pipeline_disk_edit"))
    assert recorded["cluster"] == "bioaf-acme-c0ffee"
    assert recorded["operation_id"] == edit.json()["operation_id"]


@pytest.mark.asyncio
async def test_an_identical_retry_replays_the_accepted_operation_without_writing_again(client, admin_token, session):
    await _install(session, "aws")
    first, plan = await _post(client, admin_token, {"k8s_pipeline_max_nodes": 9}, key="same")
    await _set_config(session, "k8s_pipeline_max_nodes", "4")  # moved by someone else meanwhile
    await session.commit()
    replay, replan = await _post(client, admin_token, {"k8s_pipeline_max_nodes": 9}, key="same")
    assert replay.status_code == 200
    assert replay.json()["operation_id"] == first.json()["operation_id"]
    replan.assert_not_called()
    assert await _row(session, "k8s_pipeline_max_nodes") == "4"


@pytest.mark.asyncio
async def test_a_viewer_cannot_configure(client, viewer_token, session):
    await _install(session, "aws")
    response, plan = await _post(client, viewer_token, {"k8s_pipeline_max_nodes": 9})
    assert response.status_code == 403
    plan.assert_not_called()


@pytest.mark.asyncio
async def test_aws_preflight_is_unverified_for_a_proposed_change(client, admin_token, session):
    await _install(session, "aws")
    response = await client.post(
        f"{URL}/preflight", json={"k8s_pipeline_disk_size_gb": 500}, headers=_auth(admin_token)
    )
    assert response.status_code == 200
    assert response.json()["status"] == "unverified"


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["gcp", "aws"])
async def test_a_configure_request_is_accepted_while_work_is_running(
    client, admin_token, admin_user, session, provider
):
    """No pool gate: the change is planned and applied as before; the confirmation warns of disruption."""
    from app.models.notebook_session import NotebookSession

    await _install(session, provider)
    session.add(
        NotebookSession(
            user_id=admin_user.id,
            organization_id=admin_user.organization_id,
            session_type="jupyter",
            resource_profile="small",
            cpu_cores=2,
            memory_gb=8,
            status="running",
            compute_job_ref="bioaf-notebook-1",
        )
    )
    await session.commit()
    machine = "n2-highmem-32" if provider == "gcp" else "r5.8xlarge"
    response, plan = await _post(client, admin_token, {"k8s_interactive_machine_type": machine})
    assert response.status_code == 200
    plan.assert_awaited_once()
