"""The AWS compute module's workload log collector identity, from real Terraform plans (the plan harness fixtures).

The collector gets its own IRSA role for its own service account in its own namespace, under the app-created role
path and boundary, holding only the installer's collector policy; an existing installation's upgrade only adds it.
The workload group name the module derives equals the installer's and the application's (one naming rule).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.platform.aws_installation import log_group_name
from tests.support import terraform_plan_harness as harness

FIXTURES = Path(__file__).parent / "data" / "aws_compute_plans"


def _fixture(name: str) -> dict:
    return json.loads((FIXTURES / f"{name}.json").read_text())


def _change(fixture: dict, address: str) -> dict:
    return next(c for c in fixture["changes"] if c["address"] == address)


def test_the_module_names_the_workload_group_by_the_shared_rule():
    named = _fixture("fresh_defaults")["named_outputs"]
    assert named["workload_log_group_name"] == log_group_name(harness.ACCOUNT, harness.REGION, "workload")


def test_the_collector_role_is_its_own_bounded_irsa_role():
    fresh = _fixture("fresh_defaults")
    role = _change(fresh, "aws_iam_role.workload_log_collector")["after"]
    assert role["name"].endswith("-workload-log-collector")
    assert role["path"] == "/bioaf/"
    assert role["permissions_boundary"] == f"arn:aws:iam::{harness.ACCOUNT}:policy/bioaf-app-created-role-boundary"
    # A fresh cluster's OIDC issuer is unknown until apply; an existing installation's upgrade shows the trust.
    upgrade = _change(_fixture("legacy_unchanged"), "aws_iam_role.workload_log_collector")["after"]
    trust = json.loads(upgrade["assume_role_policy"])
    [statement] = trust["Statement"]
    assert statement["Action"] == "sts:AssumeRoleWithWebIdentity"
    conditions = statement["Condition"]["StringEquals"]
    assert sorted(conditions.values(), key=str) == sorted(
        ["system:serviceaccount:bioaf-logging:bioaf-log-collector", "sts.amazonaws.com"], key=str
    )
    attachment = _change(fresh, "aws_iam_role_policy_attachment.workload_log_collector")["after"]
    assert attachment["policy_arn"] == f"arn:aws:iam::{harness.ACCOUNT}:policy/bioaf-role-workload-log-collector"


@pytest.mark.parametrize("name", ["legacy_unchanged", "custom_unchanged", "external_unchanged"])
def test_an_upgrade_only_adds_the_collector_identity(name):
    changes = [c for c in _fixture(name)["changes"] if "workload_log" in c["address"]]
    assert {c["address"] for c in changes} == {
        "aws_iam_role.workload_log_collector",
        "aws_iam_role_policy_attachment.workload_log_collector",
    }
    for change in changes:
        assert change["actions"] in (["create"], ["no-op"])
        assert not change["replace_paths"]
