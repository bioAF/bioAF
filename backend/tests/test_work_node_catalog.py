"""One truthful Work Node machine catalog (step 11, stage 3).

The list, the launch validation, the stored allocation and the provider request agree. An alias
whose AWS mapping is smaller than what it advertises is unavailable on AWS, never shrunk.
"""

from unittest.mock import AsyncMock, patch

import pytest

from tests.support.work_node_clouds import adapter_double

from app.adapters.models import ServiceState, VmInfo
from tests import test_work_nodes as _work_node_suite

seed_environment = _work_node_suite.seed_environment
seed_platform_config = _work_node_suite.seed_platform_config
seed_project = _work_node_suite.seed_project
seed_session_credentials = _work_node_suite.seed_session_credentials


def _on(cloud: str):
    """Select the Work Node backend for this test (gce on GCP, ec2 on AWS)."""
    from app.platform import cloud_provider

    real = cloud_provider.backend_for

    def backend_for(capability: str):
        if capability == "work_node":
            return "ec2" if cloud == "aws" else "gce"
        return real(capability)

    return patch("app.platform.cloud_provider.backend_for", side_effect=backend_for)


def _adapter():
    adapter = adapter_double()
    adapter.launch_vm = AsyncMock(
        return_value=VmInfo(instance_name="vm-1", zone="z", status=ServiceState.STARTING, provider_details={})
    )
    return adapter


@pytest.mark.asyncio
@pytest.mark.xfail(strict=True, reason="stage 3: the 16-CPU V100 alias launches an 8-vCPU p3.2xlarge on AWS")
async def test_the_v100_alias_is_refused_on_aws_instead_of_launching_a_smaller_machine(
    client,
    comp_bio_token,
    comp_bio_user,
    seed_environment,
    seed_project,
    seed_session_credentials,
    seed_platform_config,
):
    adapter = _adapter()
    with _on("aws"), patch("app.services.work_node_service.get_work_node_adapter", return_value=adapter):
        response = await client.post(
            "/api/v1/work-nodes/sessions",
            json={
                "project_id": seed_project.id,
                "environment_version_id": seed_environment["ready_version"].id,
                "machine_type": "n1-standard-16-nvidia-tesla-v100",
            },
            headers={"Authorization": f"Bearer {comp_bio_token}"},
        )
    assert response.status_code == 422
    adapter.launch_vm.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_v100_alias_still_launches_on_gcp_as_today(
    client,
    comp_bio_token,
    comp_bio_user,
    seed_environment,
    seed_project,
    seed_session_credentials,
    seed_platform_config,
):
    adapter = _adapter()
    with _on("gcp"), patch("app.services.work_node_service.get_work_node_adapter", return_value=adapter):
        response = await client.post(
            "/api/v1/work-nodes/sessions",
            json={
                "project_id": seed_project.id,
                "environment_version_id": seed_environment["ready_version"].id,
                "machine_type": "n1-standard-16-nvidia-tesla-v100",
            },
            headers={"Authorization": f"Bearer {comp_bio_token}"},
        )
    assert response.status_code == 200
    spec = adapter.launch_vm.await_args.args[0]
    assert (spec["gce_machine_type"], spec["accelerator_type"], spec["accelerator_count"]) == (
        "n1-standard-16",
        "nvidia-tesla-v100",
        1,
    )
    assert (response.json()["cpu_cores"], response.json()["memory_gb"]) == (16, 60)
