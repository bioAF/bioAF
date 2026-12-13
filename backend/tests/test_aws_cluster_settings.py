"""AWS cluster settings: what an EKS installation runs, and the compute inputs that keep it so.

Before step 06 the AWS seam forwarded none of the seven k8s_* settings, so every AWS cluster runs
the compute module defaults whatever the stored rows say. These tests pin the upgrade contract:
stored history is never applied by itself, a field changes only once an accepted request configures
it, and an explicit disk edit (only) adopts the launch template. Remote state and AWS reads are
faked; platform_config rows are real.
"""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest

from app.exceptions import UnprocessableError, ValidationError
from app.platform.platform_config_service import PlatformConfigService
from app.services import aws_cluster_settings as aws
from app.services import cluster_settings as cs

CLUSTER = "bioaf-acme-c0ffee"
LT_ID = "lt-0a1b2c3d4e5f60718"

# Seeded by migrations 025/055/093 on every installation, AWS included: GCE names AWS never ran.
SEEDED = {
    "k8s_pipeline_machine_type": "n2-highmem-16",
    "k8s_pipeline_max_nodes": "7",
    "k8s_pipeline_use_spot": "true",
    "k8s_pipeline_disk_size_gb": "100",
    "k8s_pipeline_disk_type": "pd-standard",
    "k8s_interactive_machine_type": "e2-standard-8",
    "k8s_interactive_max_nodes": "5",
}


def _group(name, *, machine, max_size, spot=None, disk_size=100, template=None):
    attributes = {
        "node_group_name": name,
        "instance_types": [machine],
        "capacity_type": "SPOT" if spot else "ON_DEMAND",
        "disk_size": disk_size,
        "scaling_config": [{"min_size": 0, "desired_size": 0, "max_size": max_size}],
        "launch_template": [template] if template else [],
    }
    return attributes


def _state(*, pipelines=True, template=None, our_template=None, pipeline_machine="r5.4xlarge", pipeline_max=20):
    resources = [
        {"mode": "managed", "type": "aws_eks_cluster", "name": "this", "instances": [{"attributes": {"name": CLUSTER}}]}
    ]
    if pipelines:
        resources.append(
            {
                "mode": "managed",
                "type": "aws_eks_node_group",
                "name": "pipelines",
                "instances": [
                    {
                        "attributes": _group(
                            "bioaf-pipelines",
                            machine=pipeline_machine,
                            max_size=pipeline_max,
                            spot=True,
                            disk_size=None if template else 100,
                            template=template,
                        )
                    }
                ],
            }
        )
        resources.append(
            {
                "mode": "managed",
                "type": "aws_eks_node_group",
                "name": "interactive",
                "instances": [{"attributes": _group("bioaf-interactive", machine="m5.2xlarge", max_size=5)}],
            }
        )
    if our_template:
        resources.append(
            {
                "mode": "managed",
                "type": "aws_launch_template",
                "name": "pipelines",
                "instances": [{"attributes": our_template}],
            }
        )
    return {"resources": resources}


def _our_template(size=150, volume_type="gp3", encrypted="", kms=""):
    return {
        "id": LT_ID,
        "latest_version": 2,
        "block_device_mappings": [
            {
                "device_name": "/dev/xvda",
                "ebs": [
                    {
                        "volume_size": size,
                        "volume_type": volume_type,
                        "delete_on_termination": "true",
                        "encrypted": encrypted,
                        "kms_key_id": kms,
                    }
                ],
            }
        ],
    }


ROOT_GP2 = {
    "device_name": "/dev/xvda",
    "volume_type": "gp2",
    "volume_size": 100,
    "delete_on_termination": True,
    "encrypted": None,
    "kms_key_id": None,
    "source": "launch_template",
}


def _root_read(result=ROOT_GP2, error=None):
    def read(cluster, nodegroup, region):
        assert (cluster, nodegroup) == (CLUSTER, "bioaf-pipelines")
        if error:
            raise error
        return result

    return patch("app.adapters.eks_control_plane.aws.node_group_root_volume", side_effect=read)


async def _seed(session, rows):
    for key, value in {"cloud_provider": "aws", "aws_region": "us-west-1", **rows}.items():
        await PlatformConfigService.set(session, key, value if isinstance(value, str) else json.dumps(value))
    await session.flush()


async def _config(session):
    return await PlatformConfigService.get_many(session, [*cs.SETTING_KEYS, *aws.CONFIG_KEYS])


async def _prepare(session, state, phase="plan"):
    async def pull():
        return state

    config = await _config(session)
    return await aws.prepare_run(session, config, phase=phase, run_id=11, pull_state=pull)


async def _resolved(session, state, phase="plan"):
    return (await _prepare(session, state, phase))[aws.RESOLVED_KEY]


LEGACY_INPUTS = {
    "pipeline_instance_type": "r5.4xlarge",
    "pipeline_max_nodes": 20,
    "pipeline_use_spot": True,
    "interactive_instance_type": "m5.2xlarge",
    "interactive_max_nodes": 5,
    "pipeline_launch_template": False,
    "pipeline_disk_size_gb": 100,
}


# --- active settings ------------------------------------------------------------------------------


def test_an_undeployed_aws_installation_reports_the_module_defaults_with_gp3():
    active = aws.active_settings({})
    assert active.settings.wire() == {
        "k8s_pipeline_machine_type": "r5.4xlarge",
        "k8s_pipeline_max_nodes": 20,
        "k8s_pipeline_use_spot": True,
        "k8s_pipeline_disk_size_gb": 100,
        "k8s_pipeline_disk_type": "gp3",
        "k8s_interactive_machine_type": "m5.2xlarge",
        "k8s_interactive_max_nodes": 5,
    }
    assert active.unresolved == ()


def test_seeded_gce_rows_are_not_reported_as_the_aws_configuration():
    """An upgraded AWS installation runs the module defaults; its seeded/ignored rows are history."""
    active = aws.active_settings({**SEEDED, "compute_deployed": "true"})
    assert active.settings.pipeline_machine_type == "r5.4xlarge"
    assert active.settings.pipeline_max_nodes == 20
    assert active.settings.interactive_machine_type == "m5.2xlarge"
    # The existing group's disk type is EKS's choice: unknown until read, never assumed to be gp3.
    assert active.settings.pipeline_disk_type is None
    assert active.unresolved == ("k8s_pipeline_disk_type",)
    assert active.pipeline_disk_change == cs.DISK_CHANGE_REPLACES_POOL


def test_a_recorded_baseline_reports_what_the_cluster_runs_and_configured_fields_report_their_rows():
    baseline = {
        "cluster": CLUSTER,
        "representation": "legacy",
        "values": {
            "k8s_pipeline_machine_type": "r5.4xlarge",
            "k8s_pipeline_max_nodes": 20,
            "k8s_pipeline_use_spot": True,
            "k8s_pipeline_disk_size_gb": 100,
            "k8s_pipeline_disk_type": "gp2",
            "k8s_interactive_machine_type": "m5.2xlarge",
            "k8s_interactive_max_nodes": 5,
        },
    }
    rows = {
        **SEEDED,
        "k8s_pipeline_max_nodes": "9",
        "compute_deployed": "true",
        aws.BASELINE_KEY: json.dumps(baseline),
        aws.ADOPTED_KEY: json.dumps(["k8s_pipeline_max_nodes"]),
    }
    active = aws.active_settings(rows)
    assert active.settings.pipeline_max_nodes == 9
    assert active.settings.pipeline_machine_type == "r5.4xlarge"
    assert active.settings.pipeline_disk_type == "gp2"
    assert active.unresolved == ()


def test_a_template_installation_reports_that_a_disk_edit_recycles_nodes():
    rows = {
        "compute_deployed": "true",
        aws.BASELINE_KEY: json.dumps({"cluster": CLUSTER, "representation": "template", "values": {}}),
    }
    assert aws.active_settings(rows).pipeline_disk_change == cs.DISK_CHANGE_RECYCLES_NODES


# --- accepting an edit ---------------------------------------------------------------------------


def _deployed(**rows):
    return aws.active_settings({"compute_deployed": "true", **rows})


def test_an_exact_gce_alias_is_stored_as_its_ec2_type():
    assert aws.normalize_edits(_deployed(), {"k8s_pipeline_machine_type": "n2-highmem-8"}) == {
        "k8s_pipeline_machine_type": "r5.2xlarge"
    }


@pytest.mark.parametrize(
    "updates",
    [
        {"k8s_pipeline_machine_type": "m6g.4xlarge"},
        {"k8s_interactive_machine_type": "n1-standard-8-nvidia-tesla-t4"},
        {"k8s_pipeline_disk_type": "pd-ssd"},
        {"k8s_pipeline_disk_type": "io1"},
        {"k8s_pipeline_max_nodes": 0},
    ],
)
def test_values_eks_cannot_run_are_refused_before_anything_is_written(updates):
    with pytest.raises(UnprocessableError):
        aws.normalize_edits(_deployed(), updates)


def test_a_disk_edit_on_an_externally_templated_group_is_refused():
    rows = {aws.BASELINE_KEY: json.dumps({"cluster": CLUSTER, "representation": "external", "values": {}})}
    with pytest.raises(UnprocessableError, match="attached outside bioAF"):
        aws.normalize_edits(_deployed(**rows), {"k8s_pipeline_disk_size_gb": 200})
    # Other fields stay editable.
    assert aws.normalize_edits(_deployed(**rows), {"k8s_pipeline_max_nodes": 4}) == {"k8s_pipeline_max_nodes": 4}


def test_an_edit_adopts_only_its_supplied_fields():
    rows = {**SEEDED, "compute_deployed": "true", "gke_cluster_name": CLUSTER}
    current = aws.active_settings(rows)
    writes = aws.edit_rows(rows, current, {"k8s_pipeline_max_nodes": 9}, operation_id=5)
    assert writes == {"k8s_pipeline_max_nodes": "9", aws.ADOPTED_KEY: json.dumps(["k8s_pipeline_max_nodes"])}


def test_only_a_changed_disk_value_is_an_explicit_disk_edit():
    rows = {"compute_deployed": "true", "gke_cluster_name": CLUSTER}
    current = aws.active_settings(rows)
    echo = aws.edit_rows(
        rows, current, {"k8s_pipeline_disk_size_gb": 100, "k8s_pipeline_max_nodes": 20}, operation_id=5
    )
    assert aws.DISK_EDIT_KEY not in echo
    edit = aws.edit_rows(rows, current, {"k8s_pipeline_disk_size_gb": 200}, operation_id=5)
    recorded = json.loads(edit[aws.DISK_EDIT_KEY])
    assert (recorded["cluster"], recorded["operation_id"]) == (CLUSTER, 5)


def test_choosing_a_type_for_a_pool_whose_type_is_unknown_is_a_disk_edit():
    rows = {"compute_deployed": "true", "gke_cluster_name": CLUSTER}
    writes = aws.edit_rows(rows, aws.active_settings(rows), {"k8s_pipeline_disk_type": "gp3"}, operation_id=1)
    assert aws.DISK_EDIT_KEY in writes


# --- compute inputs from the identified state ----------------------------------------------------


@pytest.mark.asyncio
async def test_an_upgrade_plans_the_legacy_groups_exactly_as_they_run(session):
    """Seeded and saved-but-ignored rows are not forwarded: the inputs are what the state holds."""
    await _seed(session, {**SEEDED, "compute_deployed": "true"})
    with _root_read():
        assert await _resolved(session, _state()) == LEGACY_INPUTS


@pytest.mark.asyncio
async def test_an_unrelated_plan_does_not_need_the_root_volume_read(session):
    await _seed(session, {**SEEDED, "compute_deployed": "true"})
    with _root_read(error=RuntimeError("AccessDenied")):
        assert await _resolved(session, _state()) == LEGACY_INPUTS


@pytest.mark.asyncio
async def test_a_configured_field_changes_and_only_it(session):
    await _seed(session, {**SEEDED, "k8s_pipeline_max_nodes": "9", aws.ADOPTED_KEY: ["k8s_pipeline_max_nodes"]})
    with _root_read():
        assert await _resolved(session, _state()) == {**LEGACY_INPUTS, "pipeline_max_nodes": 9}


@pytest.mark.asyncio
async def test_a_machine_edit_keeps_the_legacy_disk(session):
    await _seed(session, {"k8s_pipeline_machine_type": "r5.8xlarge", aws.ADOPTED_KEY: ["k8s_pipeline_machine_type"]})
    with _root_read():
        resolved = await _resolved(session, _state())
    assert resolved["pipeline_instance_type"] == "r5.8xlarge"
    assert resolved["pipeline_launch_template"] is False
    assert resolved["pipeline_disk_size_gb"] == 100


@pytest.mark.asyncio
async def test_a_size_only_disk_edit_adopts_the_template_and_keeps_the_observed_type(session):
    """100 GiB gp2 to 200 GiB with no type edit becomes 200 GiB gp2, never an implicit gp3 conversion."""
    await _seed(
        session,
        {
            "k8s_pipeline_disk_size_gb": "200",
            aws.ADOPTED_KEY: ["k8s_pipeline_disk_size_gb"],
            aws.DISK_EDIT_KEY: {"cluster": CLUSTER, "operation_id": 3},
        },
    )
    with _root_read():
        resolved = await _resolved(session, _state())
    assert resolved["pipeline_launch_template"] is True
    assert (resolved["pipeline_disk_size_gb"], resolved["pipeline_disk_type"]) == (200, "gp2")
    assert resolved["pipeline_root_volume"] == {"device_name": "/dev/xvda", "delete_on_termination": True}


@pytest.mark.asyncio
async def test_a_type_only_disk_edit_keeps_the_size_and_explicit_encryption(session):
    encrypted_root = {**ROOT_GP2, "encrypted": True, "kms_key_id": "arn:aws:kms:us-west-1:123456789012:key/k"}
    await _seed(
        session,
        {
            "k8s_pipeline_disk_type": "gp3",
            aws.ADOPTED_KEY: ["k8s_pipeline_disk_type"],
            aws.DISK_EDIT_KEY: {"cluster": CLUSTER, "operation_id": 3},
        },
    )
    with _root_read(result=encrypted_root):
        resolved = await _resolved(session, _state())
    assert (resolved["pipeline_disk_size_gb"], resolved["pipeline_disk_type"]) == (100, "gp3")
    assert resolved["pipeline_root_volume"] == {
        "device_name": "/dev/xvda",
        "delete_on_termination": True,
        "encrypted": True,
        "kms_key_id": "arn:aws:kms:us-west-1:123456789012:key/k",
    }


@pytest.mark.asyncio
async def test_a_disk_edit_whose_root_volume_cannot_be_read_changes_nothing(session):
    await _seed(
        session,
        {
            "k8s_pipeline_disk_size_gb": "200",
            aws.ADOPTED_KEY: ["k8s_pipeline_disk_size_gb"],
            aws.DISK_EDIT_KEY: {"cluster": CLUSTER},
        },
    )
    with _root_read(error=RuntimeError("AccessDenied")), pytest.raises(ValidationError, match="Nothing was changed"):
        await _prepare(session, _state())


@pytest.mark.asyncio
async def test_a_size_only_edit_on_an_unofferable_type_asks_for_a_supported_type(session):
    await _seed(
        session,
        {
            "k8s_pipeline_disk_size_gb": "200",
            aws.ADOPTED_KEY: ["k8s_pipeline_disk_size_gb"],
            aws.DISK_EDIT_KEY: {"cluster": CLUSTER},
        },
    )
    with (
        _root_read(result={**ROOT_GP2, "volume_type": "io1"}),
        pytest.raises(ValidationError, match="choose gp3 or gp2"),
    ):
        await _prepare(session, _state())


@pytest.mark.asyncio
async def test_a_disk_edit_accepted_for_another_cluster_adopts_nothing(session):
    await _seed(
        session,
        {
            "k8s_pipeline_disk_size_gb": "200",
            aws.ADOPTED_KEY: ["k8s_pipeline_disk_size_gb"],
            aws.DISK_EDIT_KEY: {"cluster": "bioaf-acme-old"},
        },
    )
    with _root_read():
        resolved = await _resolved(session, _state())
    assert resolved["pipeline_launch_template"] is False


@pytest.mark.asyncio
async def test_a_fresh_pipelines_group_gets_the_template_with_configured_or_default_disk(session):
    await _seed(session, {**SEEDED})
    resolved = await _resolved(session, _state(pipelines=False))
    assert resolved == {
        "pipeline_instance_type": "r5.4xlarge",
        "pipeline_max_nodes": 20,
        "pipeline_use_spot": True,
        "interactive_instance_type": "m5.2xlarge",
        "interactive_max_nodes": 5,
        "pipeline_launch_template": True,
        "pipeline_disk_size_gb": 100,
        "pipeline_disk_type": "gp3",
    }


@pytest.mark.asyncio
async def test_a_template_installation_keeps_its_template_and_its_root_volume(session):
    await _seed(session, {**SEEDED})
    state = _state(template={"id": LT_ID, "version": "2"}, our_template=_our_template(150, "gp2"))
    resolved = await _resolved(session, state)
    assert resolved["pipeline_launch_template"] is True
    assert (resolved["pipeline_disk_size_gb"], resolved["pipeline_disk_type"]) == (150, "gp2")
    assert resolved["pipeline_root_volume"] == {"device_name": "/dev/xvda", "delete_on_termination": True}


@pytest.mark.asyncio
async def test_a_disk_edit_on_the_template_installation_is_its_new_values(session):
    await _seed(session, {"k8s_pipeline_disk_size_gb": "300", aws.ADOPTED_KEY: ["k8s_pipeline_disk_size_gb"]})
    state = _state(template={"id": LT_ID, "version": "2"}, our_template=_our_template(150, "gp3"))
    resolved = await _resolved(session, state)
    assert (resolved["pipeline_disk_size_gb"], resolved["pipeline_disk_type"]) == (300, "gp3")


@pytest.mark.asyncio
async def test_an_externally_attached_template_is_passed_back_unchanged(session):
    await _seed(session, {**SEEDED})
    state = _state(template={"id": "lt-0e0e0e0e0e0e0e0e0", "version": "3"})
    resolved = await _resolved(session, state)
    assert resolved["pipeline_launch_template"] is False
    assert resolved["pipeline_launch_template_override"] == {"id": "lt-0e0e0e0e0e0e0e0e0", "version": "3"}
    assert "pipeline_disk_size_gb" not in resolved


@pytest.mark.asyncio
async def test_a_plan_and_its_apply_resolve_identical_inputs(session):
    await _seed(
        session,
        {
            "k8s_pipeline_disk_size_gb": "200",
            aws.ADOPTED_KEY: ["k8s_pipeline_disk_size_gb"],
            aws.DISK_EDIT_KEY: {"cluster": CLUSTER},
        },
    )
    with _root_read():
        planned = await _resolved(session, _state(), phase="plan")
        applying = await _resolved(session, _state(), phase="apply")
    assert planned == applying


@pytest.mark.asyncio
async def test_an_unreadable_state_refuses_the_run(session):
    await _seed(session, {})

    async def pull():
        return None

    with pytest.raises(ValidationError, match="Nothing was changed"):
        await aws.prepare_run(session, await _config(session), phase="plan", run_id=1, pull_state=pull)


# --- the recorded baseline ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_plan_records_what_the_cluster_runs_including_the_read_disk_type(session):
    await _seed(session, {**SEEDED, "compute_deployed": "true"})
    with _root_read():
        await _prepare(session, _state(pipeline_machine="r5.4xlarge", pipeline_max=20))
    baseline = json.loads(await PlatformConfigService.get(session, aws.BASELINE_KEY))
    assert baseline["cluster"] == CLUSTER
    assert baseline["representation"] == "legacy"
    assert baseline["values"]["k8s_pipeline_disk_type"] == "gp2"
    active = aws.active_settings(await _config(session))
    assert active.settings.pipeline_disk_type == "gp2"
    assert active.unresolved == ()


@pytest.mark.asyncio
async def test_an_apply_records_no_baseline_of_its_own(session):
    await _seed(session, {"compute_deployed": "true"})
    with _root_read():
        await _prepare(session, _state(), phase="apply")
    assert not await PlatformConfigService.get(session, aws.BASELINE_KEY)


@pytest.mark.asyncio
async def test_a_failed_read_keeps_the_type_read_earlier(session):
    await _seed(session, {"compute_deployed": "true"})
    with _root_read():
        await _prepare(session, _state())
    with _root_read(error=RuntimeError("throttled")):
        await _prepare(session, _state())
    baseline = json.loads(await PlatformConfigService.get(session, aws.BASELINE_KEY))
    assert baseline["values"]["k8s_pipeline_disk_type"] == "gp2"


# --- after apply and teardown --------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_successful_adoption_records_the_template_and_settles_the_disk_edit(session):
    await _seed(
        session,
        {
            "compute_deployed": "true",
            "gke_cluster_name": CLUSTER,
            "k8s_pipeline_disk_size_gb": "200",
            aws.ADOPTED_KEY: ["k8s_pipeline_disk_size_gb"],
            aws.DISK_EDIT_KEY: {"cluster": CLUSTER},
        },
    )
    with _root_read():
        config = await _prepare(session, _state())
    await aws.finish_apply(session, config, run_id=11, succeeded=True)
    rows = await _config(session)
    assert not rows.get(aws.DISK_EDIT_KEY)
    active = aws.active_settings(rows)
    assert active.pipeline_disk_change == cs.DISK_CHANGE_RECYCLES_NODES
    assert (active.settings.pipeline_disk_size_gb, active.settings.pipeline_disk_type) == (200, "gp2")


@pytest.mark.asyncio
async def test_a_failed_apply_keeps_the_disk_edit_for_the_retry(session):
    await _seed(
        session,
        {
            "k8s_pipeline_disk_size_gb": "200",
            aws.ADOPTED_KEY: ["k8s_pipeline_disk_size_gb"],
            aws.DISK_EDIT_KEY: {"cluster": CLUSTER},
        },
    )
    with _root_read():
        config = await _prepare(session, _state())
    await aws.finish_apply(session, config, run_id=11, succeeded=False)
    assert await PlatformConfigService.get(session, aws.DISK_EDIT_KEY)
    with _root_read():
        assert (await _resolved(session, _state()))["pipeline_launch_template"] is True


@pytest.mark.asyncio
async def test_teardown_forgets_the_cluster_but_keeps_configured_settings(session):
    await _seed(
        session,
        {
            "k8s_pipeline_max_nodes": "9",
            aws.ADOPTED_KEY: ["k8s_pipeline_max_nodes"],
            aws.BASELINE_KEY: {"cluster": CLUSTER, "representation": "legacy", "values": {}},
            aws.DISK_EDIT_KEY: {"cluster": CLUSTER},
        },
    )
    await aws.finish_destroy(session)
    rows = await _config(session)
    assert not rows.get(aws.BASELINE_KEY) and not rows.get(aws.DISK_EDIT_KEY)
    assert aws.active_settings(rows).settings.pipeline_max_nodes == 9


@pytest.mark.asyncio
async def test_a_group_deleted_part_way_through_its_replacement_is_recreated_with_what_it_had(session):
    """An apply interrupted after the old group was deleted: the next plan must not fall back to defaults."""
    await _seed(
        session,
        {
            "compute_deployed": "true",
            "k8s_pipeline_disk_size_gb": "200",
            aws.ADOPTED_KEY: ["k8s_pipeline_disk_size_gb"],
            aws.DISK_EDIT_KEY: {"cluster": CLUSTER},
        },
    )
    encrypted = {**ROOT_GP2, "encrypted": True, "kms_key_id": "k"}
    with _root_read(result=encrypted):
        await _prepare(session, _state(pipeline_max=12))  # the plan: records what the group ran
    partial = _state(pipelines=False)
    resolved = await _resolved(session, partial, phase="apply")
    assert resolved["pipeline_launch_template"] is True
    assert (resolved["pipeline_disk_size_gb"], resolved["pipeline_disk_type"]) == (200, "gp2")
    assert resolved["pipeline_root_volume"] == {
        "device_name": "/dev/xvda",
        "delete_on_termination": True,
        "encrypted": True,
        "kms_key_id": "k",
    }
    assert resolved["pipeline_max_nodes"] == 12


@pytest.mark.asyncio
async def test_an_initial_deploy_records_its_cluster_before_the_name_output_is_stored(session):
    await _seed(session, {"org_slug": "acme", "compute_stack_uid": "c0ffee"})
    config = await _prepare(session, _state(pipelines=False))
    config = {**config, "org_slug": "acme", "compute_stack_uid": "c0ffee"}
    await aws.finish_apply(session, config, run_id=1, succeeded=True)
    baseline = json.loads(await PlatformConfigService.get(session, aws.BASELINE_KEY))
    assert (baseline["cluster"], baseline["representation"]) == (CLUSTER, "template")
    assert baseline["values"]["k8s_pipeline_disk_type"] == "gp3"


METADATA_HOP_1 = {"HttpTokens": "required", "HttpPutResponseHopLimit": 1, "InstanceMetadataTags": "disabled"}


@pytest.mark.asyncio
async def test_adoption_keeps_the_groups_observed_instance_metadata_settings(session):
    await _seed(
        session,
        {
            "k8s_pipeline_disk_size_gb": "120",
            aws.ADOPTED_KEY: ["k8s_pipeline_disk_size_gb"],
            aws.DISK_EDIT_KEY: {"cluster": CLUSTER},
        },
    )
    with _root_read(result={**ROOT_GP2, "metadata_options": METADATA_HOP_1}):
        resolved = await _resolved(session, _state())
    assert resolved["pipeline_metadata_options"] == {
        "http_tokens": "required",
        "http_put_response_hop_limit": 1,
        "instance_metadata_tags": "disabled",
    }


@pytest.mark.asyncio
async def test_a_template_installation_keeps_its_templates_metadata_settings(session):
    await _seed(session, {})
    template = {
        **_our_template(),
        "metadata_options": [
            {
                "http_endpoint": "enabled",
                "http_tokens": "required",
                "http_put_response_hop_limit": 1,
                "instance_metadata_tags": "disabled",
            }
        ],
    }
    state = _state(template={"id": LT_ID, "version": "2"}, our_template=template)
    resolved = await _resolved(session, state)
    assert resolved["pipeline_metadata_options"] == {
        "http_endpoint": "enabled",
        "http_tokens": "required",
        "http_put_response_hop_limit": 1,
        "instance_metadata_tags": "disabled",
    }


@pytest.mark.asyncio
async def test_a_partly_replaced_group_is_recreated_with_its_metadata_settings(session):
    await _seed(
        session,
        {
            "compute_deployed": "true",
            "k8s_pipeline_disk_size_gb": "120",
            aws.ADOPTED_KEY: ["k8s_pipeline_disk_size_gb"],
            aws.DISK_EDIT_KEY: {"cluster": CLUSTER},
        },
    )
    with _root_read(result={**ROOT_GP2, "metadata_options": METADATA_HOP_1}):
        await _prepare(session, _state())
    resolved = await _resolved(session, _state(pipelines=False), phase="apply")
    assert resolved["pipeline_metadata_options"]["http_put_response_hop_limit"] == 1


@pytest.mark.asyncio
async def test_a_missing_legacy_group_without_a_disk_edit_is_recreated_as_legacy(session):
    """A legacy group lost part way through a machine or Spot replacement: recreate it as it was,
    without adopting the template (which only an explicit disk edit does)."""
    await _seed(
        session,
        {
            "compute_deployed": "true",
            "k8s_pipeline_machine_type": "r5.8xlarge",
            aws.ADOPTED_KEY: ["k8s_pipeline_machine_type"],
        },
    )
    with _root_read():
        await _prepare(session, _state())  # records the legacy baseline
    resolved = await _resolved(session, _state(pipelines=False), phase="apply")
    assert resolved["pipeline_launch_template"] is False
    assert resolved["pipeline_disk_size_gb"] == 100
    assert resolved["pipeline_instance_type"] == "r5.8xlarge"
    assert "pipeline_disk_type" not in resolved


@pytest.mark.asyncio
async def test_the_unset_cluster_name_marker_is_not_a_cluster(session):
    """platform_config marks an unset name with the literal "null": it must not tie a baseline or a
    disk edit to a cluster called "null"."""
    rows = {"compute_deployed": "true", "gke_cluster_name": "null"}
    writes = aws.edit_rows(rows, aws.active_settings(rows), {"k8s_pipeline_disk_size_gb": 200}, operation_id=1)
    assert json.loads(writes[aws.DISK_EDIT_KEY])["cluster"] == ""
    await _seed(
        session,
        {
            "gke_cluster_name": "null",
            "org_slug": "acme",
            "compute_stack_uid": "c0ffee",
            "k8s_pipeline_disk_size_gb": "200",
            aws.ADOPTED_KEY: ["k8s_pipeline_disk_size_gb"],
            aws.DISK_EDIT_KEY: writes[aws.DISK_EDIT_KEY],
        },
    )
    with _root_read():
        config = await _prepare(session, _state())
    assert config[aws.RESOLVED_KEY]["pipeline_launch_template"] is True
    await aws.finish_apply(
        session, {**config, "org_slug": "acme", "compute_stack_uid": "c0ffee"}, run_id=1, succeeded=True
    )
    assert json.loads(await PlatformConfigService.get(session, aws.BASELINE_KEY))["cluster"] == CLUSTER
