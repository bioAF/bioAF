"""The shared active cluster settings: GCP keeps its stored-row semantics; each cloud's seam resolves.

DB-free (rows are passed in), except where the seam writes an accepted edit.
"""

from __future__ import annotations

import json

import pytest

from app.exceptions import UnprocessableError
from app.platform.platform_config_service import PlatformConfigService
from app.services import cluster_settings as cs
from app.services.terraform_cloud import AwsTerraformCloud, GcpTerraformCloud


def test_gcp_reports_its_stored_rows():
    rows = {
        "k8s_pipeline_machine_type": "n2-highmem-32",
        "k8s_pipeline_max_nodes": "7",
        "k8s_pipeline_use_spot": "false",
        "k8s_pipeline_disk_size_gb": "500",
        "k8s_pipeline_disk_type": "pd-balanced",
        "k8s_interactive_machine_type": "n2-standard-32",
        "k8s_interactive_max_nodes": "3",
    }
    active = cs.resolve("gcp", rows)
    assert active.settings.wire() == {
        "k8s_pipeline_machine_type": "n2-highmem-32",
        "k8s_pipeline_max_nodes": 7,
        "k8s_pipeline_use_spot": False,
        "k8s_pipeline_disk_size_gb": 500,
        "k8s_pipeline_disk_type": "pd-balanced",
        "k8s_interactive_machine_type": "n2-standard-32",
        "k8s_interactive_max_nodes": 3,
    }
    assert active.unresolved == ()


def test_gcp_defaults_are_unchanged_when_rows_are_absent():
    assert cs.resolve(None, {}).settings.wire() == {
        "k8s_pipeline_machine_type": "n2-highmem-16",
        "k8s_pipeline_max_nodes": 20,
        "k8s_pipeline_use_spot": True,
        "k8s_pipeline_disk_size_gb": 100,
        "k8s_pipeline_disk_type": "pd-standard",
        "k8s_interactive_machine_type": "e2-standard-8",
        "k8s_interactive_max_nodes": 5,
    }


def test_gcp_accepts_its_custom_machine_names_and_refuses_ebs_disk_types():
    current = cs.resolve("gcp", {})
    edit = {"k8s_pipeline_machine_type": "c2-standard-60", "k8s_pipeline_disk_type": "pd-ssd"}
    assert GcpTerraformCloud().normalize_cluster_edits(current, edit) == edit
    with pytest.raises(UnprocessableError):
        GcpTerraformCloud().normalize_cluster_edits(current, {"k8s_pipeline_disk_type": "gp3"})


def test_gcp_writes_exactly_the_supplied_rows():
    current = cs.resolve("gcp", {})
    rows = GcpTerraformCloud().cluster_edit_rows(
        {}, current, {"k8s_pipeline_use_spot": False, "k8s_pipeline_max_nodes": 4}, operation_id=1
    )
    assert rows == {"k8s_pipeline_use_spot": "false", "k8s_pipeline_max_nodes": "4"}


@pytest.mark.parametrize("provider", ["gcp", "aws"])
def test_pool_capacity_comes_from_the_resolved_shape(provider):
    active = cs.resolve(provider, {})
    capacity = active.pipeline_pool_capacity()
    assert (capacity.cpus, capacity.memory_gb) == (14, 110)


def test_an_unresolvable_aws_machine_has_no_capacity_rather_than_a_gce_fallback():
    rows = {
        "k8s_pipeline_machine_type": "x2iedn.metal",
        "aws_cluster_settings_adopted": json.dumps(["k8s_pipeline_machine_type"]),
    }
    capacity = cs.resolve("aws", rows).pipeline_pool_capacity()
    assert (capacity.cpus, capacity.memory_gb) == (None, None)


def test_aws_reads_the_settings_and_its_bookkeeping_keys():
    keys = cs.read_keys("aws")
    assert set(cs.SETTING_KEYS) <= set(keys)
    assert "aws_cluster_settings_adopted" in keys and "aws_cluster_settings_baseline" in keys
    assert set(cs.read_keys("gcp")) == set(cs.SETTING_KEYS)


def test_write_tfvars_carries_the_resolved_aws_settings_and_nothing_before_resolution(tmp_path):
    cloud = AwsTerraformCloud()
    base = {"aws_region": "us-west-1", "org_slug": "acme", "k8s_pipeline_max_nodes": "7"}
    unresolved = cloud.write_tfvars(tmp_path, "compute", base)
    assert not {"pipeline_max_nodes", "pipeline_instance_type", "pipeline_launch_template"} & set(unresolved)
    resolved = cloud.write_tfvars(tmp_path, "compute", {**base, "_cluster_resolved": {"pipeline_max_nodes": 9}})
    assert resolved["pipeline_max_nodes"] == 9


@pytest.mark.asyncio
async def test_record_edits_writes_aws_desired_rows_and_adoption(session):
    await PlatformConfigService.set(session, "cloud_provider", "aws")
    await PlatformConfigService.set(session, "compute_deployed", "true")
    await session.flush()
    writes = await cs.record_edits(session, {"k8s_pipeline_machine_type": "n2-highmem-32"}, operation_id=4)
    assert writes["k8s_pipeline_machine_type"] == "r5.8xlarge"
    assert await PlatformConfigService.get(session, "k8s_pipeline_machine_type") == "r5.8xlarge"
    assert json.loads(await PlatformConfigService.get(session, "aws_cluster_settings_adopted")) == [
        "k8s_pipeline_machine_type"
    ]
