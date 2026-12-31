"""What the real AWS provider plans for each cluster-settings change (fixtures from real plans).

The fixtures in tests/data/aws_compute_plans/ are `terraform show -json` plans of the AWS compute
module made by tests/support/terraform_plan_harness.py with the locked provider: an in-place
update, a node recycle and a replacement are the provider's own verdicts, not this repository's
reading of the module. Each fixture records the module digest it was planned from, so a module
change without regenerated fixtures fails here first.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from tests.support import terraform_plan_harness as harness

FIXTURES = harness.FIXTURES
CI_WORKFLOW = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "ci.yml"

INSTALLATION_TAG = {"bioaf:installation": f"{harness.ACCOUNT}-{harness.REGION}"}

PIPELINES = "aws_eks_node_group.pipelines"
INTERACTIVE = "aws_eks_node_group.interactive"
TEMPLATE = "aws_launch_template.pipelines[0]"

# Addresses whose change follows from a pool change: the pool's Cluster Autoscaler ASG tags.
_POOL_TAGS = {
    PIPELINES: re.compile(r'^aws_autoscaling_group_tag\.ca\["pipelines/'),
    INTERACTIVE: re.compile(r'^aws_autoscaling_group_tag\.ca\["interactive/'),
}


def _fixture(name: str) -> dict:
    return json.loads((FIXTURES / f"{name}.json").read_text())


def _all_fixtures() -> list[str]:  # every scenario plus the two harness roundtrips
    return sorted([*harness.SCENARIOS, "legacy_roundtrip_on_legacy_module", "custom_roundtrip"])


def _changes(name: str) -> dict[str, dict]:
    return {change["address"]: change for change in _fixture(name)["changes"]}


# Plan step 12: this release adds the workload log collector's identity to every installation; an existing one's
# upgrade creates exactly these two resources (tests/test_workload_log_collector_terraform.py checks them).
COLLECTOR_IDENTITY = ("aws_iam_role.workload_log_collector", "aws_iam_role_policy_attachment.workload_log_collector")


# Review round 2, finding 8 (owner disposition: backend identity only): the app's access entry carries the launcher
# group; an existing installation's upgrade updates that entry in place to add it, and nothing else about it.
ACCESS_ENTRY = "aws_eks_access_entry.app[0]"


def _changed(name: str) -> dict[str, dict]:
    changed = {address: c for address, c in _changes(name).items() if c["actions"] != ["no-op"]}
    for address in COLLECTOR_IDENTITY:
        if address in changed:
            assert changed.pop(address)["actions"] == ["create"], f"{name}: {address}"
    if ACCESS_ENTRY in changed and changed[ACCESS_ENTRY]["actions"] == ["update"]:
        entry = changed.pop(ACCESS_ENTRY)
        before, after = entry["before"], entry["after"]
        # Before: no groups (the harness fills a value known only after apply with its placeholder).
        assert all(g.startswith("harness-") for g in before.get("kubernetes_groups") or []), name
        assert after["kubernetes_groups"] == ["bioaf:launchers"], name
        assert {k: v for k, v in before.items() if k != "kubernetes_groups"} == {
            k: v for k, v in after.items() if k != "kubernetes_groups"
        }, f"{name}: the access entry changes only its groups"
    return changed


# Each autoscaled group's disk tag, which the Cluster Autoscaler needs to scale that group up from zero.
_DISK_TAG = re.compile(r'^aws_autoscaling_group_tag\.ca\["(\w+)/ephemeral"\]$')
DISK_TAG_KEY = "k8s.io/cluster-autoscaler/node-template/resources/ephemeral-storage"
PIPELINES_DISK_TAG = 'aws_autoscaling_group_tag.ca["pipelines/ephemeral"]'
# The legacy fixtures' volume sizes (GiB) of the autoscaled groups.
_LEGACY_DISKS = {"interactive": 100, "pipeline_head": 30, "pipelines": 100}


def _disk_tag_value(change: dict) -> tuple[str, str]:
    (tag,) = change["after"]["tag"]
    return tag["key"], tag["value"]


def _legacy_changed(name: str, pipelines_gib: int = 100) -> dict[str, dict]:
    """A legacy installation predates the autoscaler's disk tags: its upgrade creates exactly those,
    each with its group's volume size. Returns the other changes."""
    changed = _changed(name)
    disk_tags = {address: c for address, c in changed.items() if _DISK_TAG.match(address)}
    expected = {**_LEGACY_DISKS, "pipelines": pipelines_gib}
    assert {_DISK_TAG.match(a).group(1): (c["actions"], *_disk_tag_value(c)) for a, c in disk_tags.items()} == {
        group: (["create"], DISK_TAG_KEY, f"{size}Gi") for group, size in expected.items()
    }
    return {address: c for address, c in changed.items() if address not in disk_tags}


def _only_changes(
    name: str, allowed: set[str], pool_tags_of: str | None = None, legacy_pipelines_gib: int | None = None
) -> dict[str, dict]:
    changed = _changed(name) if legacy_pipelines_gib is None else _legacy_changed(name, legacy_pipelines_gib)
    pattern = _POOL_TAGS.get(pool_tags_of) if pool_tags_of else None
    unexpected = sorted(a for a in changed if a not in allowed and not (pattern and pattern.match(a)))
    assert unexpected == [], f"{name} also changes {unexpected}"
    return changed


def _replaced(change: dict) -> bool:
    return {"delete", "create"} <= set(change["actions"])


def _root_volume(template_after: dict) -> dict:
    (mapping,) = template_after["block_device_mappings"]
    (ebs,) = mapping["ebs"]
    return {"device_name": mapping["device_name"], **ebs}


# --- the fixtures are current and were made the way CI runs Terraform --------------------------


@pytest.mark.parametrize("name", _all_fixtures())
def test_each_fixture_was_planned_from_the_current_module(name):
    fixture = _fixture(name)
    assert fixture["module_digest"] == harness.module_digest(), (
        "The AWS compute module changed since this fixture was planned. Regenerate the fixtures "
        "(tests/support/terraform_plan_harness.py) and review the new plans."
    )


def test_the_fixtures_use_the_terraform_ci_uses_and_the_locked_provider():
    ci_version = re.search(r'terraform_version:\s*"([^"]+)"', CI_WORKFLOW.read_text()).group(1)
    lock = (harness.MODULE / ".terraform.lock.hcl").read_text()
    locked_aws = re.search(r'provider "registry.terraform.io/hashicorp/aws" \{\s*version\s*=\s*"([^"]+)"', lock).group(
        1
    )
    for name in _all_fixtures():
        fixture = _fixture(name)
        assert fixture["terraform_version"] == ci_version
        assert fixture["provider_selections"]["registry.terraform.io/hashicorp/aws"] == locked_aws == "5.100.0"


@pytest.mark.parametrize("name", ["legacy_roundtrip_on_legacy_module", "custom_roundtrip"])
def test_an_existing_state_replans_its_own_inputs_as_no_change(name):
    """The harness check: the states other scenarios plan against are consistent with their inputs."""
    assert _changed(name) == {}


# --- fresh installations ----------------------------------------------------------------------


def test_a_fresh_pipelines_group_gets_a_minimal_100_gib_gp3_launch_template():
    changes = _changes("fresh_defaults")
    template = changes[TEMPLATE]
    assert template["actions"] == ["create"]
    after = template["after"]
    root = _root_volume(after)
    assert root["device_name"] == "/dev/xvda"
    assert root["volume_size"] == 100
    assert root["volume_type"] == "gp3"
    assert root["delete_on_termination"] == "true"
    # The root disk and the instance metadata settings only: EKS keeps the AMI, bootstrap, cluster
    # security group and instance profile it would have used without a template.
    for unset in (
        "image_id",
        "user_data",
        "instance_type",
        "vpc_security_group_ids",
        "security_group_names",
        "iam_instance_profile",
        "network_interfaces",
        "key_name",
    ):
        assert after.get(unset) in (None, [], ""), unset
    # Metadata settings are explicit: EKS gives a group with a custom template a hop limit of 2 when the
    # template leaves them unset (seen live), which lets ordinary pods reach the node's credentials. The
    # template keeps EKS's own no-template settings: IMDSv2 required, hop limit 1, tags off.
    (metadata,) = after["metadata_options"]
    assert (metadata["http_tokens"], metadata["http_put_response_hop_limit"]) == ("required", 1)
    assert (metadata["http_endpoint"], metadata["instance_metadata_tags"]) == ("enabled", "disabled")
    # The app may create a launch template only with this installation's tag at creation.
    assert INSTALLATION_TAG.items() <= (after.get("tags_all") or {}).items()

    pipelines = changes[PIPELINES]["after"]
    assert pipelines.get("disk_size") is None
    assert len(pipelines["launch_template"]) == 1
    assert changes[PIPELINES]["after_unknown"]["launch_template"][0]["id"] is True


def test_a_fresh_install_leaves_the_other_groups_on_their_existing_disks():
    changes = _changes("fresh_defaults")
    for group, size in (("interactive", 100), ("system", 30), ("pipeline_head", 30)):
        after = changes[f"aws_eks_node_group.{group}"]["after"]
        assert after["disk_size"] == size
        assert after["launch_template"] == []


# --- existing legacy installations --------------------------------------------------------------


@pytest.mark.parametrize("name", ["legacy_unchanged", "legacy_no_settings"])
def test_an_upgrade_plans_no_change_for_a_legacy_installation(name):
    """Upgrading with the settings resolved from state, or with none at all, changes nothing but adding
    the autoscaler's disk tags."""
    assert _legacy_changed(name) == {}


@pytest.mark.parametrize(
    "name,group,field,value",
    [
        ("legacy_pipeline_max_nodes", PIPELINES, "max_size", 7),
        ("legacy_interactive_max_nodes", INTERACTIVE, "max_size", 3),
    ],
)
def test_a_node_limit_is_an_in_place_update_of_that_group_only(name, group, field, value):
    changed = _only_changes(name, {group}, legacy_pipelines_gib=100)
    change = changed[group]
    assert change["actions"] == ["update"]
    assert change["after"]["scaling_config"][0][field] == value
    assert change["after"]["scaling_config"][0]["min_size"] == change["before"]["scaling_config"][0]["min_size"]


@pytest.mark.parametrize(
    "name,group,cause",
    [
        ("legacy_pipeline_machine", PIPELINES, "instance_types"),
        ("legacy_interactive_machine", INTERACTIVE, "instance_types"),
        ("legacy_pipeline_spot_off", PIPELINES, "capacity_type"),
    ],
)
def test_a_machine_or_spot_change_replaces_only_that_group(name, group, cause):
    changed = _only_changes(name, {group}, pool_tags_of=group, legacy_pipelines_gib=100)
    change = changed[group]
    assert _replaced(change)
    assert [cause] in change["replace_paths"]
    # The legacy disk representation is kept: no launch template is adopted by a machine or Spot edit.
    assert TEMPLATE not in _changes(name)
    assert change["after"]["launch_template"] == []
    assert change["after"]["disk_size"] == 100


@pytest.mark.parametrize(
    "name,size,disk_type",
    [("legacy_adopt_size_keeps_gp2", 200, "gp2"), ("legacy_adopt_type_gp3", 100, "gp3")],
)
def test_an_explicit_disk_edit_adopts_a_template_by_replacing_only_the_pipelines_group(name, size, disk_type):
    changed = _only_changes(name, {PIPELINES, TEMPLATE}, pool_tags_of=PIPELINES, legacy_pipelines_gib=size)
    assert changed[TEMPLATE]["actions"] == ["create"]
    root = _root_volume(changed[TEMPLATE]["after"])
    assert (root["volume_size"], root["volume_type"]) == (size, disk_type)
    group = changed[PIPELINES]
    assert _replaced(group)
    assert group["after"]["node_group_name"] == group["before"]["node_group_name"] == "bioaf-pipelines"
    assert group["after"].get("disk_size") is None
    assert ["launch_template", 0, "id"] in group["replace_paths"]
    # The fixed name and pool label stay, so scheduling and autoscaler discovery are unchanged.
    assert group["after"]["labels"] == group["before"]["labels"] == {"bioaf.io/pool": "pipelines"}


# --- installations already on this module's launch template -------------------------------------


def test_an_unchanged_template_installation_plans_no_change():
    assert _changed("custom_unchanged") == {}


@pytest.mark.parametrize(
    "name,field,value", [("custom_disk_size", "volume_size", 250), ("custom_disk_type_gp2", "volume_type", "gp2")]
)
def test_a_disk_edit_on_the_template_is_a_new_version_and_a_node_recycle_not_a_replacement(name, field, value):
    changed = _only_changes(name, {PIPELINES, TEMPLATE, PIPELINES_DISK_TAG})
    template = changed[TEMPLATE]
    assert template["actions"] == ["update"]
    assert _root_volume(template["after"])[field] == value
    # A new size is the autoscaler's new node template too; a new disk type leaves its tag alone.
    if field == "volume_size":
        assert changed[PIPELINES_DISK_TAG]["actions"] == ["update"]
        assert _disk_tag_value(changed[PIPELINES_DISK_TAG]) == (DISK_TAG_KEY, f"{value}Gi")
    else:
        assert PIPELINES_DISK_TAG not in changed
    assert template["after"]["id"] == template["before"]["id"]
    group = changed[PIPELINES]
    # An update to the group's template version: EKS rolls the nodes onto the new version.
    assert group["actions"] == ["update"]
    assert group["after_unknown"]["launch_template"][0]["version"] is True


def test_a_node_limit_on_the_template_installation_leaves_the_template_alone():
    changed = _only_changes("custom_pipeline_max_nodes", {PIPELINES})
    assert changed[PIPELINES]["actions"] == ["update"]


@pytest.mark.parametrize(
    "name,cause", [("custom_pipeline_machine", "instance_types"), ("custom_pipeline_spot_off", "capacity_type")]
)
def test_a_machine_or_spot_change_on_the_template_installation_replaces_the_group_and_keeps_its_template(name, cause):
    changed = _only_changes(name, {PIPELINES}, pool_tags_of=PIPELINES)
    assert _replaced(changed[PIPELINES])
    assert [cause] in changed[PIPELINES]["replace_paths"]
    assert _changes(name)[TEMPLATE]["actions"] == ["no-op"]


# --- a group on a launch template attached outside bioAF ----------------------------------------


def test_an_externally_attached_template_is_kept_through_an_unrelated_plan():
    changes = _changes("external_unchanged")
    assert _changed("external_unchanged") == {}
    assert TEMPLATE not in changes
    assert changes[PIPELINES]["after"]["launch_template"][0]["id"] == "lt-0e0e0e0e0e0e0e0e0"


def test_a_node_limit_on_an_externally_templated_group_is_an_update_that_keeps_its_template():
    changed = _only_changes("external_pipeline_max_nodes", {PIPELINES})
    group = changed[PIPELINES]
    assert group["actions"] == ["update"]
    assert group["after"]["launch_template"] == group["before"]["launch_template"]
