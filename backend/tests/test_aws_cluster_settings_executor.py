"""AWS cluster settings through the real executor and Terraform seam (step 06).

The Terraform CLI and AWS reads are faked; the executor, the seam's prepare/finish hooks and
platform_config are real. Proves that what a compute plan writes to terraform.tfvars.json (and
records on the run) is the resolved settings, that the apply uses the same inputs, and that a
successful apply settles an explicit disk edit.
"""

import copy
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from app.platform.platform_config_service import PlatformConfigService
from app.services.terraform_executor import TerraformExecutor
from tests.test_aws_compute_plan_guardrails import NAME, _aws, _cli, _seed_aws, _show
from tests.test_aws_compute_plan_guardrails import _state as _cluster_state
from tests.test_terraform_executor import _make_apply_output, _mock_async_process, _patch_work_dir, _seed_user

SEEDED = {
    "k8s_pipeline_machine_type": "n2-highmem-16",
    "k8s_pipeline_max_nodes": "7",
    "k8s_pipeline_use_spot": "true",
    "k8s_pipeline_disk_size_gb": "100",
    "k8s_pipeline_disk_type": "pd-standard",
    "k8s_interactive_machine_type": "e2-standard-8",
    "k8s_interactive_max_nodes": "5",
}
ROOT = {
    "device_name": "/dev/xvda",
    "volume_type": "gp2",
    "volume_size": 100,
    "delete_on_termination": True,
    "encrypted": None,
    "kms_key_id": None,
    "source": "launch_template",
}
UNCHANGED = (True, ["0.0.0.0/0"])


def _group(name, machine, max_size, spot):
    return {
        "mode": "managed",
        "type": "aws_eks_node_group",
        "name": name,
        "instances": [
            {
                "attributes": {
                    "node_group_name": f"bioaf-{name}",
                    "instance_types": [machine],
                    "capacity_type": "SPOT" if spot else "ON_DEMAND",
                    "disk_size": 100,
                    "scaling_config": [{"min_size": 0, "desired_size": 0, "max_size": max_size}],
                    "launch_template": [],
                }
            }
        ],
    }


def _legacy_state():
    state = copy.deepcopy(_cluster_state())
    state["resources"] += [_group("pipelines", "r5.4xlarge", 20, True), _group("interactive", "m5.2xlarge", 5, False)]
    return state


def _root(result=ROOT):
    return patch("app.adapters.eks_control_plane.aws.node_group_root_volume", return_value=result)


async def _plan(session, user_id, state):
    describe, logs = _aws()
    with describe, logs, _root(), _cli(state, _show(["update"], UNCHANGED, UNCHANGED)), _patch_work_dir() as work_dir:
        run = await TerraformExecutor.run_plan(session=session, user_id=user_id, module_name="compute")
        written = json.loads((Path(work_dir) / "terraform.tfvars.json").read_text())
    return run, written


async def _apply(session, user_id, run, state):
    describe, logs = _aws()
    events = []
    with (
        describe,
        logs,
        _root(),
        _cli(state, "{}"),
        _patch_work_dir(),
        patch("asyncio.create_subprocess_exec", return_value=_mock_async_process(_make_apply_output(1))),
    ):
        async for event in TerraformExecutor.run_apply(session=session, run_id=run.id, user_id=user_id):
            events.append(event)
    return events


@pytest.mark.asyncio
async def test_an_upgraded_installation_plans_what_its_state_runs_not_its_seeded_rows(session):
    user_id = await _seed_user(session)
    await _seed_aws(session, compute_deployed="true", gke_cluster_name=NAME, **SEEDED)

    run, written = await _plan(session, user_id, _legacy_state())

    assert run.status == "awaiting_confirmation", run.error_message
    for tfvars in (written, run.tfvars_json):
        assert tfvars["pipeline_instance_type"] == "r5.4xlarge"
        assert tfvars["pipeline_max_nodes"] == 20
        assert tfvars["pipeline_use_spot"] is True
        assert tfvars["pipeline_launch_template"] is False
        assert tfvars["pipeline_disk_size_gb"] == 100
        assert tfvars["interactive_instance_type"] == "m5.2xlarge"
        assert tfvars["interactive_max_nodes"] == 5
        assert "pipeline_disk_type" not in tfvars
    baseline = json.loads(await PlatformConfigService.get(session, "aws_cluster_settings_baseline"))
    assert baseline["representation"] == "legacy"
    assert baseline["values"]["k8s_pipeline_disk_type"] == "gp2"


@pytest.mark.asyncio
async def test_an_explicit_disk_edit_plans_the_template_applies_it_and_settles(session):
    user_id = await _seed_user(session)
    await _seed_aws(
        session,
        compute_deployed="true",
        gke_cluster_name=NAME,
        **{
            **SEEDED,
            "k8s_pipeline_disk_size_gb": "200",
            "aws_cluster_settings_adopted": json.dumps(["k8s_pipeline_disk_size_gb"]),
            "aws_pipeline_disk_edit": json.dumps({"cluster": NAME, "operation_id": 1}),
        },
    )

    run, written = await _plan(session, user_id, _legacy_state())
    assert run.status == "awaiting_confirmation", run.error_message
    assert written["pipeline_launch_template"] is True
    assert (written["pipeline_disk_size_gb"], written["pipeline_disk_type"]) == (200, "gp2")
    assert written["pipeline_root_volume"] == {"device_name": "/dev/xvda", "delete_on_termination": True}
    # Everything not configured still carries what the cluster runs.
    assert (written["pipeline_instance_type"], written["pipeline_max_nodes"]) == ("r5.4xlarge", 20)

    events = await _apply(session, user_id, run, _legacy_state())
    assert not [e for e in events if e.event_type == "apply_error"], [e.message for e in events]

    assert not await PlatformConfigService.get(session, "aws_pipeline_disk_edit")
    baseline = json.loads(await PlatformConfigService.get(session, "aws_cluster_settings_baseline"))
    assert baseline["representation"] == "template"
    assert baseline["values"]["k8s_pipeline_disk_size_gb"] == 200
    assert baseline["values"]["k8s_pipeline_disk_type"] == "gp2"


@pytest.mark.asyncio
async def test_a_disk_edit_whose_root_volume_cannot_be_read_fails_the_plan_with_nothing_changed(session):
    user_id = await _seed_user(session)
    await _seed_aws(
        session,
        compute_deployed="true",
        gke_cluster_name=NAME,
        **{
            "k8s_pipeline_disk_size_gb": "200",
            "aws_cluster_settings_adopted": json.dumps(["k8s_pipeline_disk_size_gb"]),
            "aws_pipeline_disk_edit": json.dumps({"cluster": NAME}),
        },
    )
    describe, logs = _aws()
    with (
        describe,
        logs,
        patch("app.adapters.eks_control_plane.aws.node_group_root_volume", side_effect=RuntimeError("AccessDenied")),
        _cli(_legacy_state(), _show(["update"], UNCHANGED, UNCHANGED)),
        _patch_work_dir(),
    ):
        run = await TerraformExecutor.run_plan(session=session, user_id=user_id, module_name="compute")
    assert run.status == "failed"
    assert "Nothing was changed" in (run.error_message or "")
    assert await PlatformConfigService.get(session, "aws_pipeline_disk_edit")
