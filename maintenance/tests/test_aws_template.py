"""The AWS maintenance enrollment template (dec-sec step 00), approved once through CloudFormation quick-create.

It creates only this Installation's maintenance resources: a dedicated maintenance role, the coordinator
state machine, the portal (API Gateway, Lambda, Cognito with required TOTP), maintenance-only storage and a
non-exportable KMS key for recovery bundles. It also denies the bioAF application role every way to delete,
share, retag or unlock recovery snapshots or to reach the maintenance resources. These tests check the
template's security properties, not a deployment.
"""

from __future__ import annotations

import json
import pathlib

import pytest
import yaml

TEMPLATE = pathlib.Path(__file__).resolve().parents[1] / "deploy" / "aws" / "maintenance-enrollment.yaml"


class _Loader(yaml.SafeLoader):
    pass


def _tag(loader, suffix, node):
    if isinstance(node, yaml.ScalarNode):
        return {suffix: loader.construct_scalar(node)}
    if isinstance(node, yaml.SequenceNode):
        return {suffix: loader.construct_sequence(node, deep=True)}
    return {suffix: loader.construct_mapping(node, deep=True)}


_Loader.add_multi_constructor("!", _tag)


@pytest.fixture(scope="module")
def template():
    return yaml.load(TEMPLATE.read_text(), Loader=_Loader)


def _resources(template, kind):
    return {k: v for k, v in template["Resources"].items() if v["Type"] == kind}


def _statements(policy_doc):
    return policy_doc["Statement"]


def test_parameters_carry_no_secrets_and_name_this_installation(template):
    params = template["Parameters"]
    assert {"InstallationId", "InstanceId", "AppRoleName", "PortalArtifactKey", "RecoveryAdminEmail"} <= set(params)
    for name, spec in params.items():
        assert "Secret" not in name and "Password" not in name and "Key" != name
        assert spec.get("NoEcho") is not True


def test_the_application_role_is_denied_recovery_snapshot_changes_and_maintenance_resources(template):
    policies = _resources(template, "AWS::IAM::Policy")
    deny = [
        s for p in policies.values() for s in _statements(p["Properties"]["PolicyDocument"]) if s["Effect"] == "Deny"
    ]
    actions = {a for s in deny for a in (s["Action"] if isinstance(s["Action"], list) else [s["Action"]])}
    for action in (
        "ec2:DeleteSnapshot",
        "ec2:ModifySnapshotAttribute",
        "ec2:UnlockSnapshot",
        "ec2:LockSnapshot",
        "ec2:CreateTags",
        "ec2:DeleteTags",
    ):
        assert action in actions
    snapshot_deny = [s for s in deny if "ec2:DeleteSnapshot" in s["Action"]]
    assert "aws:ResourceTag/bioaf:recovery" in json.dumps(snapshot_deny)
    assert any("sts:AssumeRole" in s["Action"] or "iam:PassRole" in s["Action"] for s in deny)
    attached_to = {
        json.dumps(p["Properties"]["Roles"])
        for p in policies.values()
        if any(st["Effect"] == "Deny" for st in _statements(p["Properties"]["PolicyDocument"]))
    }
    assert any("AppRoleName" in r for r in attached_to)


def test_the_maintenance_role_cannot_unlock_snapshots_and_is_assumable_only_by_its_services(template):
    roles = _resources(template, "AWS::IAM::Role")
    maintenance = roles["MaintenanceRole"]["Properties"]
    principals = json.dumps(maintenance["AssumeRolePolicyDocument"])
    assert "states.amazonaws.com" in principals and "lambda.amazonaws.com" in principals
    assert "ec2.amazonaws.com" not in principals
    text = json.dumps(maintenance["Policies"])
    assert "ec2:UnlockSnapshot" not in text
    assert "ec2:DeleteSnapshot" not in text
    assert "ec2:LockSnapshot" in text


def test_recovery_storage_is_private_versioned_and_the_bundle_key_cannot_be_exported(template):
    bucket = template["Resources"]["RecoveryBucket"]["Properties"]
    block = bucket["PublicAccessBlockConfiguration"]
    assert all(
        block[k] is True for k in ("BlockPublicAcls", "BlockPublicPolicy", "IgnorePublicAcls", "RestrictPublicBuckets")
    )
    assert bucket["VersioningConfiguration"]["Status"] == "Enabled"
    key = template["Resources"]["BundleKey"]["Properties"]
    assert key["KeySpec"] == "RSA_3072" and key["KeyUsage"] == "ENCRYPT_DECRYPT"
    assert "kms:Decrypt" in json.dumps(key["KeyPolicy"])


def test_recovery_sign_in_is_invite_only_with_required_totp(template):
    pool = template["Resources"]["RecoveryUserPool"]["Properties"]
    assert pool["MfaConfiguration"] == "ON"
    assert "SOFTWARE_TOKEN_MFA" in pool["EnabledMfas"]
    assert pool["AdminCreateUserConfig"]["AllowAdminCreateUserOnly"] is True


def test_admin_routes_need_the_cognito_authorizer_and_agent_routes_rely_on_signatures(template):
    routes = _resources(template, "AWS::ApiGatewayV2::Route")
    for name, route in routes.items():
        key = route["Properties"]["RouteKey"]
        if "/api/" in key:
            assert route["Properties"]["AuthorizationType"] == "JWT", name
        if "/agent/" in key:
            assert route["Properties"].get("AuthorizationType", "NONE") == "NONE", name
    assert not any("/coordinator/" in r["Properties"]["RouteKey"] for r in routes.values())


def test_portal_code_comes_from_the_release_pinned_artifact(template):
    functions = _resources(template, "AWS::Lambda::Function")
    assert functions
    for fn in functions.values():
        code = fn["Properties"]["Code"]
        assert "PortalArtifactKey" in json.dumps(code)
        expected = "CleanupRole" if fn["Properties"]["Handler"].endswith(".cleanup") else "MaintenanceRole"
        assert expected in json.dumps(fn["Properties"]["Role"])


def test_only_the_cleanup_role_may_delete_recovery_snapshots_and_only_tagged_ones(template):
    roles = _resources(template, "AWS::IAM::Role")
    holders = [n for n, r in roles.items() if "ec2:DeleteSnapshot" in json.dumps(r["Properties"].get("Policies", []))]
    assert holders == ["CleanupRole"]
    text = json.dumps(roles["CleanupRole"]["Properties"]["Policies"])
    assert "aws:ResourceTag/bioaf:recovery" in text
    assert "ec2:UnlockSnapshot" not in text
    schedule = _resources(template, "AWS::Events::Rule")
    assert schedule and "rate(1 day)" in json.dumps(schedule)
