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
    services = set()
    for statement in maintenance["AssumeRolePolicyDocument"]["Statement"]:
        service = statement.get("Principal", {}).get("Service", [])
        services.update([service] if isinstance(service, str) else service)
    assert services == {"states.amazonaws.com", "lambda.amazonaws.com"}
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


# Real Installation IDs are UUIDs (the install metrics state); the account ID is 12 digits.
INSTALLATION = "3f2b9c4e-8a71-4d0e-b6a5-91c2e7d4f018"
ACCOUNT = "123456789012"
LIMITS = {
    # (resource type, property): (max length, allowed characters)
    ("AWS::Lambda::Function", "FunctionName"): (64, r"[A-Za-z0-9_-]+"),
    ("AWS::StepFunctions::StateMachine", "StateMachineName"): (80, r"[A-Za-z0-9_-]+"),
    ("AWS::Cognito::UserPoolDomain", "Domain"): (63, r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?"),
    ("AWS::ApiGatewayV2::Api", "Name"): (128, r".+"),
}


def _render(value):
    if isinstance(value, dict) and "Sub" in value:
        value = value["Sub"]
    if not isinstance(value, str):
        return None
    return value.replace("${InstallationId}", INSTALLATION).replace("${AWS::AccountId}", ACCOUNT)


def test_generated_names_fit_aws_limits_for_a_real_installation_id(template):
    import re

    checked = 0
    for name, resource in template["Resources"].items():
        for (kind, prop), (limit, chars) in LIMITS.items():
            if resource["Type"] != kind or prop not in resource.get("Properties", {}):
                continue
            rendered = _render(resource["Properties"][prop])
            if rendered is None or "${" in rendered:
                continue
            checked += 1
            assert len(rendered) <= limit, f"{name}.{prop} is {len(rendered)} characters: {rendered}"
            assert re.fullmatch(chars, rendered), f"{name}.{prop}: {rendered}"
    assert checked >= 6


def test_the_installation_id_parameter_accepts_exactly_installation_uuids(template):
    import re

    pattern = template["Parameters"]["InstallationId"]["AllowedPattern"]
    assert re.fullmatch(pattern, INSTALLATION)
    for bad in ("inst-1", INSTALLATION.upper(), INSTALLATION + "x", "a" * 128, "3f2b9c4e.8a71"):
        assert not re.fullmatch(pattern, bad), bad


def _sub(value):
    """Render a !Sub string for one installation in one account and region."""
    if isinstance(value, dict) and "Sub" in value:
        value = value["Sub"]
    if not isinstance(value, str):
        return None
    for key, real in {
        "${InstallationId}": INSTALLATION,
        "${AWS::AccountId}": ACCOUNT,
        "${AWS::Partition}": "aws",
        "${AWS::Region}": "us-east-1",
    }.items():
        value = value.replace(key, real)
    return None if "${" in value else value


def _deployed_arns(template):
    arns = {}
    for name, resource in template["Resources"].items():
        props = resource.get("Properties", {})
        if resource["Type"] == "AWS::Lambda::Function":
            arns[name] = f"arn:aws:lambda:us-east-1:{ACCOUNT}:function:{_sub(props['FunctionName'])}"
        if resource["Type"] == "AWS::StepFunctions::StateMachine":
            arns[name] = f"arn:aws:states:us-east-1:{ACCOUNT}:stateMachine:{_sub(props['StateMachineName'])}"
    return arns


def _resources_of(statement):
    resources = statement["Resource"]
    return [_sub(r) for r in (resources if isinstance(resources, list) else [resources])]


def test_the_maintenance_role_may_start_this_coordinator_and_invoke_its_tick(template):
    import fnmatch

    arns = _deployed_arns(template)
    role = template["Resources"]["MaintenanceRole"]["Properties"]["Policies"][0]["PolicyDocument"]
    by_sid = {s["Sid"]: s for s in _statements(role)}
    start = [r for r in _resources_of(by_sid["RunCoordinator"]) if r]
    invoke = [r for r in _resources_of(by_sid["InvokeCoordinatorTick"]) if r]
    assert any(fnmatch.fnmatchcase(arns["CoordinatorStateMachine"], r) for r in start), start
    assert any(fnmatch.fnmatchcase(arns["CoordinatorFunction"], r) for r in invoke), invoke
    # Scoped to this installation: another installation's coordinator in the same account is not covered.
    other = arns["CoordinatorFunction"].replace(INSTALLATION, "00000000-0000-4000-8000-000000000000")
    assert not any(fnmatch.fnmatchcase(other, r) for r in invoke)


def test_the_application_role_is_denied_every_deployed_function_and_state_machine(template):
    import fnmatch

    arns = _deployed_arns(template)
    deny = template["Resources"]["ApplicationRoleRecoveryDeny"]["Properties"]["PolicyDocument"]
    resources = [r for s in _statements(deny) if s["Sid"] == "NoMaintenanceResources" for r in _resources_of(s) if r]
    for name, arn in arns.items():
        assert any(fnmatch.fnmatchcase(arn, r) for r in resources), f"{name} ({arn}) is not denied to the app"


def test_the_retention_function_cannot_outlive_its_claim(template):
    from bioaf_maintenance import portal

    timeout = template["Resources"]["CleanupFunction"]["Properties"]["Timeout"]
    assert timeout <= portal.RETENTION_WORK_LIMIT.total_seconds()


def test_the_maintenance_role_can_see_whether_the_vm_has_an_elastic_ip(template):
    # Before stopping the VM the coordinator checks its public address survives the stop.
    maintenance = _resources(template, "AWS::IAM::Role")["MaintenanceRole"]["Properties"]
    assert "ec2:DescribeAddresses" in json.dumps(maintenance["Policies"])
