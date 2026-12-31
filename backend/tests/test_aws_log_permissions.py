"""Who may write and read this installation's CloudWatch Logs groups, evaluated statically.

The application group (``/bioaf/<installation>/application``) receives the app VM's host collector and the
backend's direct sink, both as the ``bioaf-app`` instance profile: stream writes only. The workload group
(``/bioaf/<installation>/workload``) receives the EKS head-container collector through its own IRSA role; the
backend may only query it (System Logs). Only the installer creates either group, tags it and sets retention; no
app identity creates, re-tens, deletes or reads another installation's group, the control plane or build logs.
The documents are rendered by ``installer/aws_iam.sh``; ``tests/support/iam_policy_eval.py`` is not AWS.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from app.platform import aws_installation
from tests.support.iam_policy_eval import Request, allowed, allowed_with_boundary, decide
from tests.test_aws_app_policy import A, APP_POLICIES, BOUNDARY, ID, R, REPO, _doc

CASES = json.loads((Path(__file__).parent / "data" / "aws_log_groups.json").read_text())["cases"]
COLLECTOR_POLICY = "bioaf-role-workload-log-collector"
LOGS = f"arn:aws:logs:{R}:{A}:log-group"
APPLICATION = f"{LOGS}:/bioaf/{ID}/application"
WORKLOAD = f"{LOGS}:/bioaf/{ID}/workload"
OTHER = f"{LOGS}:/bioaf/999999999999-{R}/workload"


@pytest.fixture(scope="module")
def app():
    return [_doc(name) for name in APP_POLICIES]


@pytest.fixture(scope="module")
def boundary():
    return _doc("bioaf-app-created-role-boundary")


@pytest.fixture(scope="module")
def collector():
    return [_doc(COLLECTOR_POLICY)]


def _stream(group: str, name: str = "s") -> str:
    return f"{group}:log-stream:{name}"


# --- one naming rule ----------------------------------------------------------------------


@pytest.mark.parametrize("case", CASES, ids=lambda c: c["region"])
def test_python_names_the_groups_by_the_shared_rule(case):
    for kind in ("application", "workload"):
        assert aws_installation.log_group_name(case["account"], case["region"], kind) == case[kind]
        assert aws_installation.log_group_arn(case["account"], case["region"], kind) == case[f"{kind}_arn"]


@pytest.mark.parametrize("case", CASES, ids=lambda c: c["region"])
def test_the_installer_names_the_groups_by_the_shared_rule(case):
    for kind in ("application", "workload"):
        script = f'source "{REPO}/installer/aws_iam.sh"; aws_iam_log_group {case["account"]} {case["region"]} {kind}'
        out = subprocess.run(["bash", "-c", script], check=True, capture_output=True, text=True).stdout
        assert out == case[kind]


@pytest.mark.parametrize("case", CASES, ids=lambda c: c["region"])
def test_the_host_collector_names_its_group_by_the_shared_rule(case):
    """Review round 3, finding 7: ./bioaf's EC2 collector takes its destination from the installer's rule, from the
    verified host installation (aws-<account>-<region>), never its own string."""
    script = (
        f'source "{REPO}/bioaf" >/dev/null; '
        f'host_log_region "aws-{case["account"]}-{case["region"]}"; echo; '
        f'host_log_group "aws-{case["account"]}-{case["region"]}"'
    )
    out = subprocess.run(["bash", "-c", script], check=True, capture_output=True, text=True, cwd=REPO).stdout
    assert out.splitlines() == [case["region"], case["application"]]


@pytest.mark.parametrize("account, region", [(None, R), (A, None), ("null", R), (A, "")])
def test_no_group_is_named_before_the_identity_is_known(account, region):
    assert aws_installation.log_group_name(account, region, "workload") is None


def test_only_the_two_kinds_exist():
    with pytest.raises(ValueError):
        aws_installation.log_group_name(A, R, "audit")


# --- the app (host collector, direct sink, System Logs) -------------------------------------


@pytest.mark.parametrize("action", ["logs:CreateLogStream", "logs:PutLogEvents"])
def test_the_app_writes_only_application_streams(app, action):
    # CreateLogStream is authorized on the group, PutLogEvents on the stream: both forms are granted.
    assert allowed(app, Request(action, _stream(APPLICATION, "host/backend")))
    assert allowed(app, Request(action, APPLICATION))
    assert not allowed(app, Request(action, _stream(WORKLOAD)))
    assert not allowed(app, Request(action, _stream(f"{LOGS}:/aws/eks/bioaf-acme-1/cluster")))
    assert not allowed(app, Request(action, _stream(OTHER)))


def test_the_app_queries_only_the_workload_group(app):
    assert allowed(app, Request("logs:FilterLogEvents", WORKLOAD))
    assert allowed(app, Request("logs:FilterLogEvents", f"{WORKLOAD}:*"))
    assert not allowed(app, Request("logs:FilterLogEvents", APPLICATION))
    assert not allowed(app, Request("logs:FilterLogEvents", OTHER))
    assert not allowed(app, Request("logs:GetLogEvents", _stream(APPLICATION)))
    assert not allowed(app, Request("logs:StartQuery", WORKLOAD))


@pytest.mark.parametrize(
    "action",
    [
        "logs:CreateLogGroup",
        "logs:PutRetentionPolicy",
        "logs:DeleteRetentionPolicy",
        "logs:TagResource",
        "logs:UntagResource",
        "logs:PutResourcePolicy",
        "logs:AssociateKmsKey",
        "logs:DeleteLogStream",
        "logs:PutSubscriptionFilter",
    ],
)
@pytest.mark.parametrize("group", [APPLICATION, WORKLOAD])
def test_the_app_never_manages_the_installation_groups(app, action, group):
    assert not allowed(app, Request(action, group))


@pytest.mark.parametrize("group", [APPLICATION, WORKLOAD])
def test_no_app_identity_deletes_log_history(app, boundary, group):
    assert decide(app, Request("logs:DeleteLogGroup", group)) == "explicit_deny"
    assert decide([boundary], Request("logs:DeleteLogGroup", group)) == "explicit_deny"


# --- the workload collector (IRSA role under the boundary) ------------------------------------


@pytest.mark.parametrize("action", ["logs:CreateLogStream", "logs:PutLogEvents"])
def test_the_collector_writes_workload_streams_through_the_boundary(collector, boundary, action):
    assert allowed_with_boundary(collector, boundary, Request(action, _stream(WORKLOAD, "bioaf-x.pipeline")))
    assert allowed_with_boundary(collector, boundary, Request(action, WORKLOAD))
    for elsewhere in (APPLICATION, OTHER, f"{LOGS}:/aws/eks/bioaf-acme-1/cluster", f"{LOGS}:/aws/codebuild/bioaf-x"):
        assert not allowed_with_boundary(collector, boundary, Request(action, _stream(elsewhere)))


@pytest.mark.parametrize(
    "action",
    [
        "logs:CreateLogGroup",
        "logs:PutRetentionPolicy",
        "logs:FilterLogEvents",
        "logs:GetLogEvents",
        "logs:DeleteLogGroup",
    ],
)
def test_the_collector_neither_creates_retains_nor_reads(collector, boundary, action):
    for resource in (WORKLOAD, _stream(WORKLOAD)):
        assert not allowed_with_boundary(collector, boundary, Request(action, resource))


def _attach(role: str) -> Request:
    return Request(
        "iam:AttachRolePolicy",
        f"arn:aws:iam::{A}:role/bioaf/{role}",
        {"iam:PermissionsBoundary": BOUNDARY, "iam:PolicyARN": f"arn:aws:iam::{A}:policy/{COLLECTOR_POLICY}"},
    )


def test_the_app_attaches_the_collector_policy_only_to_the_collector_role(app):
    assert allowed(app, _attach("bioaf-acme-1-workload-log-collector"))
    for role in (
        "bioaf-acme-1-node",
        "bioaf-acme-1-cluster",
        "bioaf-acme-1-cluster-autoscaler",
        "bioaf-acme-1-runner-pipeline",
        "bioaf-codebuild-image-build",
        "bioaf-work-node-abc123",
    ):
        assert not allowed(app, _attach(role)), role
    unbounded = _attach("bioaf-acme-1-workload-log-collector")
    unbounded.context.pop("iam:PermissionsBoundary")
    assert not allowed(app, unbounded)


def test_no_other_role_policy_grants_workload_writes():
    for name in (
        "bioaf-role-s3-readwrite",
        "bioaf-role-s3-readonly",
        "bioaf-role-cluster-autoscaler",
        "bioaf-role-image-build",
    ):
        assert not allowed([_doc(name)], Request("logs:PutLogEvents", _stream(WORKLOAD))), name
