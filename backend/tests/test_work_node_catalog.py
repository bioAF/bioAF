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
    # The existing validation path (as for an unknown machine type).
    assert response.status_code == 400
    assert "not available" in response.json()["detail"]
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
    assert (spec["native_machine_type"], spec["accelerator_type"], spec["accelerator_count"]) == (
        "n1-standard-16",
        "nvidia-tesla-v100",
        1,
    )
    assert (response.json()["cpu_cores"], response.json()["memory_gb"]) == (16, 60)


async def _machine_types(client, token, cloud):
    with _on(cloud):
        response = await client.get("/api/v1/work-nodes/machine-types", headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 200
    return {m["name"]: m for m in response.json()}


@pytest.mark.asyncio
async def test_the_gcp_catalog_is_unchanged_and_every_choice_is_available(client, comp_bio_token, comp_bio_user):
    from app.services.machine_types import MACHINE_TYPES

    listed = await _machine_types(client, comp_bio_token, "gcp")
    assert list(listed) == [m["name"] for m in MACHINE_TYPES]
    for mt in MACHINE_TYPES:
        row = listed[mt["name"]]
        assert (row["cpu"], row["memory_gb"], row["gpu"], row["category"]) == (
            mt["cpu"],
            mt["memory_gb"],
            mt.get("gpu"),
            mt["category"],
        )
        assert row["available"] is True
    assert listed["n1-standard-8-nvidia-tesla-t4"]["native_type"] == "n1-standard-8"


@pytest.mark.asyncio
async def test_the_aws_catalog_marks_the_undersized_v100_unavailable_and_collapses_equivalent_choices(
    client, comp_bio_token, comp_bio_user
):
    listed = await _machine_types(client, comp_bio_token, "aws")
    v100 = listed["n1-standard-16-nvidia-tesla-v100"]
    assert v100["available"] is False and v100["unavailable_reason"]
    t4 = listed["n1-standard-8-nvidia-tesla-t4"]
    assert (t4["available"], t4["native_type"], t4["cpu"], t4["gpu"]) == (True, "g4dn.2xlarge", 8, "NVIDIA Tesla T4")
    # e2-standard-4 and n2-standard-4 are both m5.xlarge on AWS: one choice is shown.
    natives = [m["native_type"] for m in listed.values() if m["available"]]
    assert len(natives) == len(set(natives))
    assert "e2-standard-4" in listed and "n2-standard-4" not in listed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "cloud,machine,native,allocation",
    [
        ("aws", "n2-standard-4", "m5.xlarge", {"cpu": 4, "memory": 16, "memory_unit": "GiB", "gpu_count": 0}),
        (
            "aws",
            "n1-standard-8-nvidia-tesla-t4",
            "g4dn.2xlarge",
            {"cpu": 8, "memory": 32, "memory_unit": "GiB", "gpu_model": "NVIDIA Tesla T4", "gpu_count": 1},
        ),
        (
            "gcp",
            "n1-standard-8-nvidia-tesla-t4",
            "n1-standard-8",
            {"cpu": 8, "memory": 30, "memory_unit": "GB", "gpu_model": "NVIDIA Tesla T4", "gpu_count": 1},
        ),
    ],
)
async def test_a_launch_records_the_native_allocation_it_requested(
    client,
    comp_bio_token,
    comp_bio_user,
    seed_environment,
    seed_project,
    seed_session_credentials,
    seed_platform_config,
    cloud,
    machine,
    native,
    allocation,
):
    adapter = _adapter()
    with _on(cloud), patch("app.services.work_node_service.get_work_node_adapter", return_value=adapter):
        response = await client.post(
            "/api/v1/work-nodes/sessions",
            json={
                "project_id": seed_project.id,
                "environment_version_id": seed_environment["ready_version"].id,
                "machine_type": machine,
            },
            headers={"Authorization": f"Bearer {comp_bio_token}"},
        )
    assert response.status_code == 200
    body = response.json()
    spec = adapter.launch_vm.await_args.args[0]
    assert spec["native_machine_type"] == native
    recorded = body["allocation"]
    assert recorded["native_type"] == native
    for key, value in allocation.items():
        assert recorded[key] == value
    # The advertised catalog figures keep their meaning for existing readers.
    assert body["machine_type"] == machine


@pytest.mark.asyncio
async def test_a_record_from_before_allocations_existed_shows_none(client, session, comp_bio_token, comp_bio_user):
    from app.models.notebook_session import ComputeSession

    node = ComputeSession(
        user_id=comp_bio_user.id,
        organization_id=comp_bio_user.organization_id,
        session_type="ssh",
        resource_profile="custom",
        machine_type="n2-standard-4",
        cpu_cores=4,
        memory_gb=16,
        status="stopped",
    )
    session.add(node)
    await session.commit()
    response = await client.get(
        f"/api/v1/work-nodes/sessions/{node.id}", headers={"Authorization": f"Bearer {comp_bio_token}"}
    )
    assert response.json()["allocation"] is None


def test_every_catalog_mapping_resolves_to_a_known_native_shape_on_both_clouds():
    from app.services.machine_types import MACHINE_TYPES, resolve_machine

    for mt in MACHINE_TYPES:
        for provider in ("gcp", "aws"):
            resolved = resolve_machine(mt["name"], provider)
            assert resolved is not None
            if resolved.available:
                assert resolved.native_cpu >= mt["cpu"]
                assert resolved.native_memory >= mt["memory_gb"] or provider == "gcp"
                assert resolved.gpu_count == (1 if mt.get("gpu") else 0)
    assert resolve_machine("not-a-machine", "aws") is None


@pytest.mark.asyncio
async def test_the_aws_t4_is_listed_and_recorded_at_the_size_it_launches(
    client,
    comp_bio_token,
    comp_bio_user,
    seed_environment,
    seed_project,
    seed_session_credentials,
    seed_platform_config,
):
    listed = await _machine_types(client, comp_bio_token, "aws")
    assert listed["n1-standard-8-nvidia-tesla-t4"]["memory_gb"] == 32  # g4dn.2xlarge: 32 GiB, not GCE's 30
    # Review round 2: the unit is part of the fact, so the size is never shown in the wrong unit.
    assert listed["n1-standard-8-nvidia-tesla-t4"]["memory_unit"] == "GiB"
    gcp = await _machine_types(client, comp_bio_token, "gcp")
    assert gcp["n1-standard-8-nvidia-tesla-t4"]["memory_unit"] == "GB"
    adapter = _adapter()
    with _on("aws"), patch("app.services.work_node_service.get_work_node_adapter", return_value=adapter):
        response = await client.post(
            "/api/v1/work-nodes/sessions",
            json={
                "project_id": seed_project.id,
                "environment_version_id": seed_environment["ready_version"].id,
                "machine_type": "n1-standard-8-nvidia-tesla-t4",
            },
            headers={"Authorization": f"Bearer {comp_bio_token}"},
        )
    assert response.status_code == 200
    body = response.json()
    assert (body["cpu_cores"], body["memory_gb"]) == (8, 32)
    assert body["allocation"]["memory"] == body["memory_gb"]
    assert body["allocation"]["memory_unit"] == "GiB"
