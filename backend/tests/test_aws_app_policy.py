"""The installer's bioaf-app policies and the documents app-created roles may hold (plan 04B),
evaluated statically.

The documents come from ``installer/aws_iam.sh`` exactly as the installer renders them. Each test
asks the static evaluator in ``tests/support/iam_policy_eval.py`` whether a request the app makes
(or must never make) is allowed. This proves what the documents say; it is not an AWS policy
simulation or a live result.
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.support.iam_policy_eval import Request, allowed, allowed_with_boundary, decide

REPO = Path(__file__).resolve().parents[2]
A, R, VPC, DVPC = "123456789012", "us-west-1", "vpc-0a1b2c3d4e5f60718", "vpc-0d0d0d0d0d0d0d0d0"
APP_POLICIES = (
    "bioaf-app-access-core",
    "bioaf-app-access-control",
    "bioaf-app-access-roles",
    "bioaf-app-access-services",
)
ALL_POLICIES = (
    "bioaf-app-created-role-boundary",
    "bioaf-role-s3-readwrite",
    "bioaf-role-s3-readonly",
    "bioaf-role-cluster-autoscaler",
    "bioaf-role-image-build",
    "bioaf-role-workload-log-collector",
    *APP_POLICIES,
)
ID = f"{A}-{R}"
BOUNDARY = f"arn:aws:iam::{A}:policy/bioaf-app-created-role-boundary"
EC2 = f"arn:aws:ec2:{R}:{A}"
APP_VPC = f"{EC2}:vpc/{VPC}"
OWNED = {"aws:ResourceTag/bioaf:installation": ID}
TAGGED = {"aws:RequestTag/bioaf:installation": ID, "aws:TagKeys": ["bioaf:installation", "Name"]}

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash to render the installer documents")


def _render(function: str, *args: str) -> dict:
    script = f'source "{REPO}/installer/aws_iam.sh"; {function} ' + " ".join(f'"{a}"' for a in args)
    out = subprocess.run(["bash", "-c", script], check=True, capture_output=True, text=True).stdout
    return json.loads(out)


def _doc(name: str, region: str = R, vpc: str = VPC, dvpc: str = DVPC) -> dict:
    return _render("aws_iam_policy_document", name, A, region, vpc, dvpc)


@pytest.fixture(scope="module")
def app():
    return [_doc(name) for name in APP_POLICIES]


@pytest.fixture(scope="module")
def boundary():
    return _doc("bioaf-app-created-role-boundary")


@pytest.fixture(scope="module")
def build_role():
    return [_doc("bioaf-role-image-build")]


def _role(name: str) -> str:
    return f"arn:aws:iam::{A}:role/{name}"


# --- Size and shape -----------------------------------------------------------------


@pytest.mark.parametrize("name", ALL_POLICIES)
def test_every_document_fits_the_managed_policy_limit_for_the_longest_region(name):
    rendered = _doc(name, "ap-southeast-3", "vpc-0123456789abcdef0", "vpc-0fedcba9876543210")
    assert len(json.dumps(rendered, separators=(",", ":"))) < 6144


def test_no_service_is_granted_wholesale(app):
    for statement in [st for doc in app for st in doc["Statement"]]:
        if statement["Effect"] != "Allow":
            continue
        actions = statement["Action"] if isinstance(statement["Action"], list) else [statement["Action"]]
        assert "ec2:*" not in actions and "iam:*" not in actions
        if "eks:*" in actions:
            assert all(r.startswith(f"arn:aws:eks:{R}:{A}:") for r in statement["Resource"])
        if "s3:*" in actions:
            assert statement["Condition"]["StringEquals"]["aws:ResourceAccount"] == A


# --- The app cannot expand its own permissions -----------------------------------------


@pytest.mark.parametrize(
    "action",
    ["iam:PutRolePolicy", "iam:AttachRolePolicy", "iam:UpdateAssumeRolePolicy", "iam:DeleteRolePolicy", "iam:TagRole"],
)
def test_the_app_cannot_edit_its_own_role(app, action):
    ctx = {"iam:PermissionsBoundary": BOUNDARY, "iam:PolicyARN": "arn:aws:iam::aws:policy/AmazonEKSClusterPolicy"}
    assert decide(app, Request(action, _role("bioaf-app"), ctx)) == "explicit_deny"


def test_the_app_cannot_pass_its_own_role(app):
    ctx = {"iam:PassedToService": "ec2.amazonaws.com", **OWNED}
    assert decide(app, Request("iam:PassRole", _role("bioaf-app"), ctx)) == "explicit_deny"


def test_the_app_cannot_change_the_boundary_policy(app):
    for action in ("iam:CreatePolicyVersion", "iam:DeletePolicy", "iam:SetDefaultPolicyVersion"):
        assert not allowed(app, Request(action, BOUNDARY))


def _new(name: str) -> str:
    """A role the app creates now: under the /bioaf/ path, which nothing can change later."""
    return f"arn:aws:iam::{A}:role/bioaf/{name}"


EKS_POLICY = "arn:aws:iam::aws:policy/AmazonEKSWorkerNodePolicy"


def test_roles_are_created_only_under_the_bioaf_path_and_the_boundary(app):
    bounded = {"iam:PermissionsBoundary": BOUNDARY}
    assert allowed(app, Request("iam:CreateRole", _new("bioaf-acme-1-node"), bounded))
    assert not allowed(app, Request("iam:CreateRole", _new("bioaf-acme-1-node")))
    other = f"arn:aws:iam::{A}:policy/AdministratorAccessBoundary"
    assert not allowed(app, Request("iam:CreateRole", _new("bioaf-acme-1-node"), {"iam:PermissionsBoundary": other}))
    assert not allowed(app, Request("iam:CreateRole", _role("bioaf-acme-1-node"), bounded))
    assert not allowed(app, Request("iam:CreateRole", _role("ops-recovery"), bounded))


@pytest.mark.parametrize("role", [_new("bioaf-acme-1-node"), _role("bioaf-acme-1-node")])
def test_the_app_can_never_write_a_role_policy(app, role):
    """Review finding 1: an arbitrary inline policy on a role the app can pass is an escalation."""
    ctx = {"iam:PermissionsBoundary": BOUNDARY, **OWNED}
    assert decide(app, Request("iam:PutRolePolicy", role, ctx)) == "explicit_deny"


def test_the_boundary_cannot_be_removed_or_replaced(app):
    for action in ("iam:DeleteRolePermissionsBoundary", "iam:PutRolePermissionsBoundary"):
        ctx = {"iam:PermissionsBoundary": BOUNDARY, **OWNED}
        assert decide(app, Request(action, _new("bioaf-acme-1-node"), ctx)) == "explicit_deny"


def test_only_aws_eks_and_installer_policies_attach_to_their_own_role_kind(app):
    bounded = {"iam:PermissionsBoundary": BOUNDARY}
    for policy in (EKS_POLICY, f"arn:aws:iam::{A}:policy/bioaf-role-s3-readwrite"):
        assert allowed(
            app, Request("iam:AttachRolePolicy", _new("bioaf-acme-1-node"), {**bounded, "iam:PolicyARN": policy})
        )
    for policy in ("arn:aws:iam::aws:policy/AdministratorAccess", f"arn:aws:iam::{A}:policy/ops-wide"):
        assert not allowed(
            app, Request("iam:AttachRolePolicy", _new("bioaf-acme-1-node"), {**bounded, "iam:PolicyARN": policy})
        )
    unbounded = {"iam:PolicyARN": EKS_POLICY}
    assert not allowed(app, Request("iam:AttachRolePolicy", _role("bioaf-operator-made"), unbounded))


def test_the_installer_policies_themselves_are_off_limits(app):
    for action in ("iam:CreatePolicyVersion", "iam:SetDefaultPolicyVersion", "iam:DeletePolicy"):
        assert decide(app, Request(action, f"arn:aws:iam::{A}:policy/bioaf-role-image-build")) == "explicit_deny"


def test_roles_are_passed_only_when_owned_and_only_to_their_own_service(app):
    def pass_to(role, service, owned=True):
        ctx = {"iam:PassedToService": service, **(PASS_OWNED if owned else {})}
        return allowed(app, Request("iam:PassRole", role, ctx))

    assert pass_to(_new("bioaf-acme-1-cluster"), "eks.amazonaws.com")
    assert pass_to(_new("bioaf-acme-1-node"), "eks.amazonaws.com")
    assert pass_to(_new("bioaf-work-node-1"), "ec2.amazonaws.com")
    assert pass_to(_new("bioaf-codebuild-image-build"), "codebuild.amazonaws.com")
    assert pass_to(_role("bioaf-acme-1-cluster"), "eks.amazonaws.com")
    assert not pass_to(_role("bioaf-acme-1-cluster"), "eks.amazonaws.com", owned=False)
    # Review round 2, finding 1: a role cannot be passed to a service it is not meant for.
    assert not pass_to(_new("bioaf-acme-1-cluster"), "codebuild.amazonaws.com")
    assert not pass_to(_new("bioaf-acme-1-cluster"), "ec2.amazonaws.com")
    assert not pass_to(_new("bioaf-acme-1-node"), "codebuild.amazonaws.com")
    assert not pass_to(_new("bioaf-notebook-runner-1"), "codebuild.amazonaws.com")
    assert not pass_to(_new("bioaf-acme-1-cluster"), "lambda.amazonaws.com")


@pytest.mark.parametrize(
    "role, policy",
    [
        ("bioaf-codebuild-image-build", "arn:aws:iam::aws:policy/AmazonEKSClusterPolicy"),
        ("bioaf-work-node-1", "arn:aws:iam::aws:policy/AmazonEKSClusterPolicy"),
        ("bioaf-notebook-runner-1", "arn:aws:iam::aws:policy/AmazonEKSClusterPolicy"),
        ("bioaf-acme-1-node", "arn:aws:iam::aws:policy/AmazonEKSClusterPolicy"),
        ("bioaf-acme-1-cluster", f"arn:aws:iam::{A}:policy/bioaf-role-image-build"),
        ("bioaf-notebook-runner-1", f"arn:aws:iam::{A}:policy/bioaf-role-image-build"),
        ("bioaf-codebuild-image-build", f"arn:aws:iam::{A}:policy/bioaf-role-s3-readwrite"),
    ],
)
def test_a_policy_attaches_only_to_the_role_it_is_for(app, role, policy):
    """Review round 2, finding 1: the cluster policy on a role passable to CodeBuild was an escape."""
    ctx = {"iam:PermissionsBoundary": BOUNDARY, "iam:PolicyARN": policy}
    assert not allowed(app, Request("iam:AttachRolePolicy", _new(role), ctx))


@pytest.mark.parametrize(
    "role, policy",
    [
        ("bioaf-acme-1-cluster", "arn:aws:iam::aws:policy/AmazonEKSClusterPolicy"),
        ("bioaf-acme-1-node", "arn:aws:iam::aws:policy/AmazonEKS_CNI_Policy"),
        ("bioaf-acme-1-ebs-csi", "arn:aws:iam::aws:policy/service-role/AmazonEBSCSIDriverPolicy"),
        ("bioaf-cellxgene-runner-1", f"arn:aws:iam::{A}:policy/bioaf-role-s3-readonly"),
        ("bioaf-work-node-1", f"arn:aws:iam::{A}:policy/bioaf-role-s3-readwrite"),
        ("bioaf-acme-1-cluster-autoscaler", f"arn:aws:iam::{A}:policy/bioaf-role-cluster-autoscaler"),
        ("bioaf-codebuild-image-build", f"arn:aws:iam::{A}:policy/bioaf-role-image-build"),
    ],
)
def test_each_role_gets_its_own_policies(app, role, policy):
    ctx = {"iam:PermissionsBoundary": BOUNDARY, "iam:PolicyARN": policy}
    assert allowed(app, Request("iam:AttachRolePolicy", _new(role), ctx))


def test_trust_policies_cannot_be_edited(app):
    for role in (_new("bioaf-acme-1-cluster"), _role("bioaf-acme-1-cluster")):
        assert decide(app, Request("iam:UpdateAssumeRolePolicy", role, OWNED)) == "explicit_deny"


def test_an_unrelated_role_cannot_be_claimed_by_tagging_it(app):
    """Review finding 2: tagging a role the app does not own must not make it passable."""
    claim = {"aws:RequestTag/bioaf:installation": ID, "aws:TagKeys": ["bioaf:installation"]}
    assert decide(app, Request("iam:TagRole", _role("bioaf-operator-made"), claim)) == "explicit_deny"
    assert (
        decide(app, Request("iam:TagInstanceProfile", f"arn:aws:iam::{A}:instance-profile/bioaf-x", claim))
        == "explicit_deny"
    )
    # Without the tag the role stays unpassable and its trust untouchable.
    eks = {"iam:PassedToService": "eks.amazonaws.com"}
    assert not allowed(app, Request("iam:PassRole", _role("bioaf-operator-made"), eks))
    assert not allowed(app, Request("iam:UpdateAssumeRolePolicy", _role("bioaf-operator-made")))
    # Roles the app creates under /bioaf/ carry the tag from creation.
    assert allowed(app, Request("iam:TagRole", _new("bioaf-acme-1-node"), claim))


def test_protected_operator_roles_are_off_limits(app):
    protected = {"aws:ResourceTag/bioaf:protected": "true", "iam:PermissionsBoundary": BOUNDARY, **OWNED}
    for action in ("iam:AttachRolePolicy", "iam:UpdateAssumeRolePolicy", "iam:DeleteRole", "iam:PassRole"):
        assert decide(app, Request(action, _new("bioaf-ops-recovery"), protected)) == "explicit_deny"
    untag = {"aws:TagKeys": ["bioaf:protected"]}
    assert decide(app, Request("iam:UntagRole", _role("bioaf-ops-recovery"), untag)) == "explicit_deny"


def test_ownership_cannot_be_untagged_from_existing_roles(app):
    ctx = {"aws:TagKeys": ["bioaf:installation"], **OWNED}
    assert decide(app, Request("iam:UntagRole", _role("bioaf-acme-1-node"), ctx)) == "explicit_deny"


# --- Effective permissions of roles the app creates (review finding 1) --------------------------


@pytest.fixture(scope="module")
def anything():
    """The widest identity policy a role could hold; the boundary alone must contain it."""
    return [{"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Action": "*", "Resource": "*"}]}]


def test_a_bounded_role_cannot_terminate_or_stop_unrelated_instances(anything, boundary):
    for action in ("ec2:TerminateInstances", "ec2:StopInstances"):
        assert not allowed_with_boundary(anything, boundary, Request(action, f"{EC2}:instance/i-unrelated"))
        assert allowed_with_boundary(anything, boundary, Request(action, f"{EC2}:instance/i-builder", OWNED))


def test_a_bounded_role_cannot_delete_log_history_or_unrelated_storage(anything, boundary):
    group = f"arn:aws:logs:{R}:{A}:log-group:/aws/eks/payments/cluster"
    assert not allowed_with_boundary(anything, boundary, Request("logs:DeleteLogGroup", group))
    assert not allowed_with_boundary(anything, boundary, Request("logs:PutLogEvents", f"{group}:log-stream:x"))
    assert not allowed_with_boundary(anything, boundary, Request("ec2:DeleteVolume", f"{EC2}:volume/vol-unrelated"))
    csi = {"aws:ResourceTag/ebs.csi.aws.com/cluster": "true"}
    assert allowed_with_boundary(anything, boundary, Request("ec2:DeleteVolume", f"{EC2}:volume/vol-pvc", csi))
    image = f"arn:aws:ec2:{R}::image/"
    assert not allowed_with_boundary(anything, boundary, Request("ec2:DeregisterImage", f"{image}ami-x"))
    assert allowed_with_boundary(anything, boundary, Request("ec2:DeregisterImage", f"{image}ami-1", OWNED))


def test_a_bounded_role_cannot_claim_resources_or_share_images(anything, boundary):
    claim = {"aws:RequestTag/bioaf:installation": ID, "aws:TagKeys": ["bioaf:installation"]}
    assert not allowed_with_boundary(
        anything, boundary, Request("ec2:CreateTags", f"{EC2}:instance/i-unrelated", claim)
    )
    image = f"arn:aws:ec2:{R}::image/ami-1"
    assert not allowed_with_boundary(anything, boundary, Request("ec2:ModifyImageAttribute", image, OWNED))


def test_app_created_roles_never_gain_iam_or_secret_access(anything, boundary):
    roles = anything
    for action in (
        "iam:PutRolePolicy",
        "iam:CreateRole",
        "iam:AttachRolePolicy",
        "iam:PassRole",
        "sts:AssumeRole",
        "secretsmanager:GetSecretValue",
        "organizations:ListAccounts",
    ):
        assert not allowed_with_boundary(roles, boundary, Request(action, "*")), action
    assert allowed_with_boundary(roles, boundary, Request("ec2:CreateNetworkInterface", f"{EC2}:network-interface/*"))
    assert not allowed_with_boundary(
        roles, boundary, Request("s3:GetObject", "arn:aws:s3:::bioaf-other/x", {"aws:ResourceAccount": "999999999999"})
    )


# --- EC2: owned resources only ----------------------------------------------------------


def test_work_nodes_launch_with_owned_tags_into_owned_networks(app):
    for resource in ("instance/*", "volume/*", "network-interface/*"):
        assert allowed(app, Request("ec2:RunInstances", f"{EC2}:{resource}", TAGGED))
    for resource in ("subnet/subnet-1", "security-group/sg-1"):
        assert allowed(app, Request("ec2:RunInstances", f"{EC2}:{resource}", OWNED))
    assert allowed(app, Request("ec2:RunInstances", f"arn:aws:ec2:{R}::image/ami-1", {"ec2:Owner": A}))


def test_a_launch_without_the_ownership_tag_or_into_another_network_is_refused(app):
    assert not allowed(app, Request("ec2:RunInstances", f"{EC2}:instance/*", {"aws:RequestTag/Name": "x"}))
    assert not allowed(app, Request("ec2:RunInstances", f"{EC2}:subnet/subnet-foreign", TAGGED))
    assert not allowed(app, Request("ec2:RunInstances", f"{EC2}:security-group/sg-foreign", TAGGED))
    assert not allowed(app, Request("ec2:RunInstances", f"arn:aws:ec2:{R}::image/ami-x", {"ec2:Owner": "099720109477"}))


def test_eks_can_validate_a_node_group_launch_through_an_installation_owned_template(app):
    """EKS authorizes RunInstances as the caller, untagged, with the template (seen live). The
    template must be this installation's; the instance-side resources are then allowed."""
    via_template = {"ec2:LaunchTemplate": f"{EC2}:launch-template/lt-1", "ec2:IsLaunchTemplateResource": "true"}
    assert allowed(app, Request("ec2:RunInstances", f"{EC2}:launch-template/lt-1", OWNED))
    for resource in ("instance/*", "volume/*", "network-interface/*", "security-group/sg-eks"):
        assert allowed(app, Request("ec2:RunInstances", f"{EC2}:{resource}", via_template))
    assert allowed(
        app, Request("ec2:RunInstances", f"arn:aws:ec2:{R}::image/ami-eks", {**via_template, "ec2:Owner": "amazon"})
    )


def test_a_launch_through_another_template_is_refused(app):
    assert not allowed(app, Request("ec2:RunInstances", f"{EC2}:launch-template/lt-foreign"))
    other_account = {"ec2:LaunchTemplate": "arn:aws:ec2:us-west-1:999999999999:launch-template/lt-x"}
    assert not allowed(app, Request("ec2:RunInstances", f"{EC2}:instance/*", other_account))
    # Without a template, an untagged launch is still refused.
    assert not allowed(app, Request("ec2:RunInstances", f"{EC2}:security-group/sg-eks"))


def test_only_owned_instances_are_terminated(app):
    assert allowed(app, Request("ec2:TerminateInstances", f"{EC2}:instance/i-1", OWNED))
    assert not allowed(app, Request("ec2:TerminateInstances", f"{EC2}:instance/i-2"))
    assert not allowed(
        app, Request("ec2:TerminateInstances", f"{EC2}:instance/i-3", {"aws:ResourceTag/bioaf:installation": "x-y"})
    )


def test_tags_cannot_claim_or_reassign_ownership(app):
    claim = {"aws:RequestTag/bioaf:installation": ID, "aws:TagKeys": ["bioaf:installation"]}
    assert not allowed(app, Request("ec2:CreateTags", f"{EC2}:vpc/vpc-foreign", claim))
    reassign = {**OWNED, "aws:RequestTag/bioaf:installation": "other", "aws:TagKeys": ["bioaf:installation"]}
    assert decide(app, Request("ec2:CreateTags", f"{EC2}:vpc/vpc-1", reassign)) == "explicit_deny"
    remove = {**OWNED, "aws:TagKeys": ["bioaf:installation"]}
    assert decide(app, Request("ec2:DeleteTags", f"{EC2}:vpc/vpc-1", remove)) == "explicit_deny"
    # Other tags on owned resources, and the ownership tag at creation, are fine.
    assert allowed(app, Request("ec2:CreateTags", f"{EC2}:vpc/vpc-1", {**OWNED, "aws:TagKeys": ["Name"]}))
    at_create = {**TAGGED, "ec2:CreateAction": "CreateVpc"}
    assert allowed(app, Request("ec2:CreateTags", f"{EC2}:vpc/vpc-new", at_create))


def test_the_compute_network_is_created_and_torn_down_only_when_owned(app):
    assert allowed(app, Request("ec2:CreateVpc", f"{EC2}:vpc/*", TAGGED))
    assert not allowed(app, Request("ec2:CreateVpc", f"{EC2}:vpc/*"))
    assert allowed(app, Request("ec2:CreateSubnet", f"{EC2}:vpc/vpc-1", OWNED))
    assert allowed(app, Request("ec2:CreateSubnet", f"{EC2}:subnet/*", TAGGED))
    assert not allowed(app, Request("ec2:CreateSubnet", f"{EC2}:vpc/vpc-foreign", TAGGED))
    assert allowed(app, Request("ec2:DeleteVpc", f"{EC2}:vpc/vpc-1", OWNED))
    assert not allowed(app, Request("ec2:DeleteVpc", f"{EC2}:vpc/vpc-foreign"))


def test_the_application_network_is_changed_only_inside_its_vpc(app):
    in_vpc = {"ec2:Vpc": APP_VPC}
    assert allowed(app, Request("ec2:AuthorizeSecurityGroupIngress", f"{EC2}:security-group/sg-app", in_vpc))
    assert allowed(app, Request("ec2:CreateRoute", f"{EC2}:route-table/rtb-app", in_vpc))
    elsewhere = {"ec2:Vpc": f"{EC2}:vpc/vpc-other"}
    assert not allowed(app, Request("ec2:AuthorizeSecurityGroupIngress", f"{EC2}:security-group/sg-x", elsewhere))
    assert not allowed(app, Request("ec2:CreateRoute", f"{EC2}:route-table/rtb-x", elsewhere))


def test_images_and_snapshots_cannot_be_shared(app):
    for action in ("ec2:ModifyImageAttribute", "ec2:ModifySnapshotAttribute"):
        assert decide(app, Request(action, f"arn:aws:ec2:{R}::image/ami-1", OWNED)) == "explicit_deny"


# --- Other services ------------------------------------------------------------------------


def test_eks_changes_stay_on_bioaf_clusters_in_this_account_and_region(app):
    assert allowed(app, Request("eks:UpdateClusterConfig", f"arn:aws:eks:{R}:{A}:cluster/bioaf-acme-1"))
    assert not allowed(app, Request("eks:UpdateClusterConfig", f"arn:aws:eks:{R}:{A}:cluster/payments"))
    assert not allowed(app, Request("eks:DeleteCluster", f"arn:aws:eks:us-east-1:{A}:cluster/bioaf-acme-1"))


def test_s3_access_is_limited_to_this_accounts_bioaf_buckets(app):
    assert allowed(app, Request("s3:PutObject", "arn:aws:s3:::bioaf-raw-acme-1/x", {"aws:ResourceAccount": A}))
    assert not allowed(
        app, Request("s3:PutObject", "arn:aws:s3:::bioaf-raw-acme-1/x", {"aws:ResourceAccount": "9" * 12})
    )
    assert not allowed(app, Request("s3:PutObject", "arn:aws:s3:::lab-archive/x", {"aws:ResourceAccount": A}))


def test_control_plane_logs_are_managed_but_not_read_or_deleted(app):
    group = f"arn:aws:logs:{R}:{A}:log-group:/aws/eks/bioaf-acme-1/cluster"
    assert allowed(app, Request("logs:PutRetentionPolicy", group))
    assert allowed(app, Request("logs:CreateLogGroup", group))
    assert not allowed(app, Request("logs:GetLogEvents", f"{group}:log-stream:audit"))
    assert not allowed(app, Request("logs:FilterLogEvents", group))
    assert decide(app, Request("logs:DeleteLogGroup", group)) == "explicit_deny"
    build = f"arn:aws:logs:{R}:{A}:log-group:/aws/codebuild/bioaf-image-build:log-stream:x"
    assert allowed(app, Request("logs:GetLogEvents", build))


def test_secrets_and_unrelated_services_are_not_granted(app):
    for action, resource in (
        ("secretsmanager:GetSecretValue", "*"),
        ("kms:Decrypt", "*"),
        ("sts:AssumeRole", _role("ops-admin")),
        ("lambda:CreateFunction", "*"),
    ):
        assert not allowed(app, Request(action, resource)), action


# --- The image-build role (review finding 6) and the autoscaler ------------------------------------


def test_the_build_role_owns_images_only_through_tags_at_creation(build_role):
    image, snapshot = f"arn:aws:ec2:{R}::image/ami-new", f"arn:aws:ec2:{R}::snapshot/snap-new"
    claim = {"aws:RequestTag/bioaf:installation": ID, "aws:TagKeys": ["bioaf:installation", "bioaf-managed"]}
    for resource in (image, snapshot):
        # Packer passes run_tags (with the ownership tag) inside CreateImage: allowed.
        assert allowed(build_role, Request("ec2:CreateTags", resource, {**claim, "ec2:CreateAction": "CreateImage"}))
        # The same tag on an existing image or snapshot is a claim: denied.
        assert not allowed(build_role, Request("ec2:CreateTags", resource, claim))
        # Later non-ownership tags (Packer's tags and snapshot_tags) are fine.
        assert allowed(build_role, Request("ec2:CreateTags", resource, {"aws:TagKeys": ["bioaf-managed"]}))


def test_the_build_role_cleans_up_only_owned_images_and_never_shares(build_role):
    image, snapshot = f"arn:aws:ec2:{R}::image/ami-1", f"arn:aws:ec2:{R}::snapshot/snap-1"
    for action, resource in (("ec2:DeregisterImage", image), ("ec2:DeleteSnapshot", snapshot)):
        assert allowed(build_role, Request(action, resource, OWNED)), action
        assert not allowed(build_role, Request(action, resource)), action
    assert not allowed(build_role, Request("ec2:ModifyImageAttribute", image, OWNED))


@pytest.mark.parametrize(
    "policy, action, resource, ctx",
    [
        (
            "bioaf-role-image-build",
            "logs:CreateLogStream",
            "log-group:/aws/codebuild/bioaf-image-build:log-stream:b",
            {},
        ),
        ("bioaf-role-image-build", "logs:PutLogEvents", "log-group:/aws/codebuild/bioaf-image-build:log-stream:b", {}),
        ("bioaf-role-image-build", "ecr:PutImage", "repository/bioaf-env-x", {}),
        ("bioaf-role-image-build", "s3:GetObject", "bioaf-working-x/context.tar.gz", {"aws:ResourceAccount": A}),
        ("bioaf-role-image-build", "ec2:RunInstances", "instance/*", TAGGED),
        ("bioaf-role-image-build", "ec2:CreateImage", "instance/i-b", OWNED),
        ("bioaf-role-image-build", "ec2:TerminateInstances", "instance/i-b", OWNED),
        ("bioaf-role-image-build", "ec2:DeregisterImage", "image/ami-1", OWNED),
        ("bioaf-role-image-build", "ec2:DeleteSnapshot", "snapshot/snap-1", OWNED),
        ("bioaf-role-image-build", "ec2:CreateKeyPair", "key-pair/packer_1", {}),
        ("bioaf-role-s3-readwrite", "s3:PutObject", "bioaf-results-x/a", {"aws:ResourceAccount": A}),
        # A Work Node stages each input as its exact recorded version (owner decision, round 11).
        (
            "bioaf-role-s3-readwrite",
            "s3:GetObjectVersion",
            "bioaf-raw-x/a",
            {"aws:ResourceAccount": A, "aws:PrincipalArn": f"arn:aws:iam::{A}:role/bioaf/bioaf-work-node-124abc"},
        ),
        ("bioaf-role-s3-readonly", "s3:GetObject", "bioaf-results-x/a", {"aws:ResourceAccount": A}),
        # The viewer downloads exactly the published object version (dec-aws step 10).
        ("bioaf-role-s3-readonly", "s3:GetObjectVersion", "bioaf-results-x/a", {"aws:ResourceAccount": A}),
        ("bioaf-role-cluster-autoscaler", "autoscaling:SetDesiredCapacity", "asg", {}),
    ],
)
def test_what_each_role_needs_survives_the_boundary(boundary, policy, action, resource, ctx):
    """Review round 2, finding 3: a grant the boundary removes breaks the workflow silently."""
    service = action.split(":")[0]
    arn = {
        "logs": f"arn:aws:logs:{R}:{A}:{resource}",
        "ecr": f"arn:aws:ecr:{R}:{A}:{resource}",
        "s3": f"arn:aws:s3:::{resource}",
        "autoscaling": f"arn:aws:autoscaling:{R}:{A}:autoScalingGroup:u:autoScalingGroupName/x",
    }.get(service)
    if arn is None:
        regional = resource.startswith(("image/", "snapshot/"))
        arn = f"arn:aws:ec2:{R}::{resource}" if regional else f"{EC2}:{resource}"
    if policy == "bioaf-role-cluster-autoscaler":
        ctx = {
            "aws:ResourceTag/k8s.io/cluster-autoscaler/enabled": "true",
            "aws:ResourceTag/eks:cluster-name": "bioaf-acme-1",
            "aws:PrincipalTag/bioaf:cluster": "bioaf-acme-1",
        }
    assert allowed_with_boundary([_doc(policy)], boundary, Request(action, arn, ctx))


def test_the_build_role_launches_only_ubuntu_into_the_default_vpc(build_role):
    for resource in ("instance/*", "volume/*"):
        assert allowed(build_role, Request("ec2:RunInstances", f"{EC2}:{resource}", TAGGED))
        assert not allowed(build_role, Request("ec2:RunInstances", f"{EC2}:{resource}"))
    in_default = {"ec2:Vpc": f"{EC2}:vpc/{DVPC}"}
    assert allowed(build_role, Request("ec2:RunInstances", f"{EC2}:subnet/subnet-d", in_default))
    assert not allowed(build_role, Request("ec2:RunInstances", f"{EC2}:subnet/subnet-c", {"ec2:Vpc": APP_VPC}))
    assert allowed(
        build_role, Request("ec2:RunInstances", f"arn:aws:ec2:{R}::image/ami-u", {"ec2:Owner": "099720109477"})
    )
    assert not allowed(build_role, Request("ec2:RunInstances", f"arn:aws:ec2:{R}::image/ami-x", {"ec2:Owner": A}))
    assert not allowed(build_role, Request("ec2:CreateSecurityGroup", f"{EC2}:security-group/*", TAGGED))
    assert allowed(build_role, Request("ec2:TerminateInstances", f"{EC2}:instance/i-b", OWNED))
    assert not allowed(build_role, Request("ec2:TerminateInstances", f"{EC2}:instance/i-x"))


def test_the_build_role_can_launch_canonicals_ubuntu_images_as_iam_sees_them(build_role):
    """Canonical's public Ubuntu AMIs carry the owner alias "amazon", and IAM evaluates ec2:Owner as that alias.

    Measured on AWS (us-west-1, 2026-12-10): 22.04, 24.04 and 26.04 AMIs owned by 099720109477 all have
    ImageOwnerAlias=amazon; a RunInstances with only the account-id condition was denied. Packer's source filter
    still pins the owner account; IAM bounds the launch to Amazon-aliased (or Canonical) images, never this
    account's or anyone else's.
    """
    image = f"arn:aws:ec2:{R}::image/ami-07719e7f2d2d5e80e"
    assert allowed(build_role, Request("ec2:RunInstances", image, {"ec2:Owner": "amazon", "ec2:Public": "true"}))
    assert not allowed(build_role, Request("ec2:RunInstances", image, {"ec2:Owner": "123456789012"}))
    assert not allowed(build_role, Request("ec2:RunInstances", image, {"ec2:Owner": "aws-marketplace"}))


def test_the_autoscaler_scales_only_its_own_clusters_enabled_groups():
    """Review round 2, finding 6: the autoscaler role's bioaf:cluster tag names its cluster."""
    autoscaler = [_doc("bioaf-role-cluster-autoscaler")]
    asg = f"arn:aws:autoscaling:{R}:{A}:autoScalingGroup:uuid:autoScalingGroupName/eks-x"
    mine = {"aws:PrincipalTag/bioaf:cluster": "bioaf-acme-1"}
    tags = {
        "aws:ResourceTag/k8s.io/cluster-autoscaler/enabled": "true",
        "aws:ResourceTag/eks:cluster-name": "bioaf-acme-1",
    }
    assert allowed(autoscaler, Request("autoscaling:SetDesiredCapacity", asg, {**tags, **mine}))
    other = {**tags, "aws:ResourceTag/eks:cluster-name": "bioaf-acme-2"}
    assert not allowed(autoscaler, Request("autoscaling:SetDesiredCapacity", asg, {**other, **mine}))
    assert not allowed(autoscaler, Request("autoscaling:TerminateInstanceInAutoScalingGroup", asg, mine))
    assert not allowed(autoscaler, Request("autoscaling:SetDesiredCapacity", asg, tags))
    nodegroup = f"arn:aws:eks:{R}:{A}:nodegroup/bioaf-acme-2/ng/1"
    assert not allowed(autoscaler, Request("eks:DescribeNodegroup", nodegroup, mine))
    assert allowed(
        autoscaler, Request("eks:DescribeNodegroup", f"arn:aws:eks:{R}:{A}:nodegroup/bioaf-acme-1/ng/1", mine)
    )


@pytest.mark.parametrize("name", ALL_POLICIES)
def test_no_document_repeats_a_key(name):
    """JSON keeps only the last of two equal keys, which silently drops a condition."""
    script = f'source "{REPO}/installer/aws_iam.sh"; aws_iam_policy_document "{name}" "{A}" "{R}" "{VPC}" "{DVPC}"'
    raw = subprocess.run(["bash", "-c", script], check=True, capture_output=True, text=True).stdout

    def unique(pairs):
        keys = [k for k, _ in pairs]
        assert len(keys) == len(set(keys)), keys
        return dict(pairs)

    json.loads(raw, object_pairs_hook=unique)


# --- Review round 3: the configured Packer build sequence ----------------------------------------


def _packer_sequence() -> list[Request]:
    """The calls amazon-ebs makes for bioAF's template, in order, with the tags it sends.

    run_tags go into the temporary key pair's and the builder's TagSpecifications and into
    CreateImage; tags and snapshot_tags are applied afterwards with CreateTags.
    """
    run_tags = {"aws:RequestTag/bioaf:installation": ID, "aws:TagKeys": ["bioaf:installation", "bioaf-managed"]}
    later = {"aws:TagKeys": ["bioaf-managed", "Description"]}
    image, snapshot = f"arn:aws:ec2:{R}::image/ami-new", f"arn:aws:ec2:{R}::snapshot/snap-new"
    return [
        Request("ec2:CreateKeyPair", f"{EC2}:key-pair/packer_6566", run_tags),
        Request("ec2:CreateTags", f"{EC2}:key-pair/packer_6566", {**run_tags, "ec2:CreateAction": "CreateKeyPair"}),
        Request("ec2:RunInstances", f"{EC2}:instance/*", run_tags),
        Request("ec2:CreateTags", f"{EC2}:instance/*", {**run_tags, "ec2:CreateAction": "RunInstances"}),
        Request("ec2:StopInstances", f"{EC2}:instance/i-b", OWNED),
        Request("ec2:CreateImage", f"{EC2}:instance/i-b", OWNED),
        Request("ec2:CreateImage", image, run_tags),
        Request("ec2:CreateTags", image, {**run_tags, "ec2:CreateAction": "CreateImage"}),
        Request("ec2:CreateTags", image, later),
        Request("ec2:CreateTags", snapshot, later),
        Request("ec2:TerminateInstances", f"{EC2}:instance/i-b", OWNED),
        Request("ec2:DeleteKeyPair", f"{EC2}:key-pair/packer_6566"),
    ]


@pytest.mark.parametrize("request_", _packer_sequence(), ids=lambda r: f"{r.action}:{r.resource.rsplit(':', 1)[-1]}")
def test_every_call_of_the_configured_packer_build_is_allowed(build_role, boundary, request_):
    """Review round 3, findings 1 and 2: a denied call stops the AMI build part way."""
    assert allowed_with_boundary(build_role, boundary, request_)


def test_the_key_pair_tag_is_allowed_only_while_creating_a_packer_key(build_role):
    claim = {"aws:RequestTag/bioaf:installation": ID, "aws:TagKeys": ["bioaf:installation"]}
    assert not allowed(build_role, Request("ec2:CreateTags", f"{EC2}:key-pair/packer_1", claim))
    assert not allowed(
        build_role,
        Request("ec2:CreateTags", f"{EC2}:key-pair/operator", {**claim, "ec2:CreateAction": "CreateKeyPair"}),
    )


# iam:PassRole is evaluated with the passed role's tags under iam:ResourceTag/...; it does not
# evaluate aws:ResourceTag/... (proven on AWS 2026-12-03: the same role and policy were denied with
# aws:ResourceTag and allowed with iam:ResourceTag). Ownership for PassRole must use the IAM key.
PASS_OWNED = {"iam:ResourceTag/bioaf:installation": ID}


@pytest.mark.parametrize(
    ("role", "service"),
    [
        ("bioaf-codebuild-image-build", "codebuild.amazonaws.com"),
        ("bioaf-acme-1-cluster", "eks.amazonaws.com"),
        ("bioaf-acme-1-node", "eks.amazonaws.com"),
        ("bioaf-acme-1-ebs-csi", "eks.amazonaws.com"),
    ],
)
def test_passrole_ownership_is_read_from_the_roles_iam_tag(app, role, service):
    with_iam_tag = {"iam:PassedToService": service, **PASS_OWNED}
    assert allowed(app, Request("iam:PassRole", _new(role), with_iam_tag))
    # The key IAM does not evaluate for PassRole grants nothing.
    with_global_tag_only = {"iam:PassedToService": service, **OWNED}
    assert not allowed(app, Request("iam:PassRole", _new(role), with_global_tag_only))


def test_a_work_node_role_passes_to_ec2_by_its_enforced_namespace(app):
    """Work Node roles pass to EC2 by role ARN namespace and destination service, never by the role's tags.

    Measured on AWS (us-west-1, 2026-12-10): the instance-profile launch's PassRole check carried no
    iam:ResourceTag, so a tag condition denied every Work Node launch. A tag check that is merely optional would
    fail open, so ownership comes from the /bioaf/ path, which only roles the app creates (under its boundary) use.
    """
    to_ec2 = {"iam:Path": "/bioaf/", "iam:RoleName": "bioaf-work-node-1", "iam:PassedToService": "ec2.amazonaws.com"}
    assert allowed(app, Request("iam:PassRole", _new("bioaf-work-node-1"), to_ec2))
    # The role's tags play no part.
    other = {"iam:ResourceTag/bioaf:installation": "111111111111-us-west-1"}
    assert allowed(app, Request("iam:PassRole", _new("bioaf-work-node-1"), {**to_ec2, **other}))
    # The destination is enforced: absent or another service is refused.
    no_service = {k: v for k, v in to_ec2.items() if k != "iam:PassedToService"}
    assert not allowed(app, Request("iam:PassRole", _new("bioaf-work-node-1"), no_service))
    eks = {**to_ec2, "iam:PassedToService": "eks.amazonaws.com"}
    assert not allowed(app, Request("iam:PassRole", _new("bioaf-work-node-1"), eks))
    # Legacy roles outside the /bioaf/ path, and other bioAF roles, are not passed to EC2.
    legacy = f"arn:aws:iam::{A}:role/bioaf-work-node-1"
    assert not allowed(app, Request("iam:PassRole", legacy, {**to_ec2, **PASS_OWNED}))
    assert not allowed(app, Request("iam:PassRole", _new("bioaf-acme-1-cluster"), to_ec2))


def _app_with_legacy(*legacy: str) -> list[dict]:
    names = " ".join(legacy)
    return [
        _render("aws_iam_policy_document", name, A, R, VPC, DVPC, names)
        if name == "bioaf-app-access-control"
        else _doc(name)
        for name in APP_POLICIES
    ]


def test_a_legacy_root_path_work_node_role_named_at_reconcile_passes_to_ec2_only():
    """Review 5: Terraform keeps an older installation's root-path Work Node role, so its exact ARN (from the
    operator-reviewed reconcile list) is named in the policy. No wildcard at the root path, no tag condition."""
    app = _app_with_legacy("bioaf-work-node-ab12cd")
    legacy = f"arn:aws:iam::{A}:role/bioaf-work-node-ab12cd"
    to_ec2 = {"iam:PassedToService": "ec2.amazonaws.com"}
    assert allowed(app, Request("iam:PassRole", legacy, to_ec2))
    assert not allowed(app, Request("iam:PassRole", legacy, {}))
    assert not allowed(app, Request("iam:PassRole", legacy, {"iam:PassedToService": "eks.amazonaws.com"}))
    # Another root-path role with the same prefix is not passable just by its name.
    assert not allowed(app, Request("iam:PassRole", f"arn:aws:iam::{A}:role/bioaf-work-node-other", to_ec2))
    # New roles under /bioaf/ still pass.
    assert allowed(app, Request("iam:PassRole", _new("bioaf-work-node-1"), to_ec2))


def test_only_well_formed_work_node_role_names_become_legacy_arns():
    doc = _render(
        "aws_iam_policy_document",
        "bioaf-app-access-control",
        A,
        R,
        VPC,
        DVPC,
        "bioaf-work-node-* bioaf-app bioaf-work-node-ok1 bioaf-work-node-x/../y",
    )
    statement = next(s for s in doc["Statement"] if s["Sid"] == "PassToEc2")
    resources = statement["Resource"] if isinstance(statement["Resource"], list) else [statement["Resource"]]
    assert sorted(resources) == sorted(
        [f"arn:aws:iam::{A}:role/bioaf/bioaf-work-node-*", f"arn:aws:iam::{A}:role/bioaf-work-node-ok1"]
    )
    assert statement["Condition"] == {"StringEquals": {"iam:PassedToService": "ec2.amazonaws.com"}}


def test_a_protected_role_cannot_be_passed_by_its_iam_tag(app):
    ctx = {"iam:PassedToService": "eks.amazonaws.com", "iam:ResourceTag/bioaf:protected": "true", **PASS_OWNED}
    assert decide(app, Request("iam:PassRole", _new("bioaf-acme-1-cluster"), ctx)) == "explicit_deny"


# --- Quota preflight reads (step 07) ----------------------------------------------------------

QUOTAS = {"ec2": ("L-1216C47A", "L-34B43A08"), "ebs": ("L-7A658B76", "L-D18FCD1D")}


def _quota_arn(service: str, code: str, region: str = R, account: str = A) -> str:
    return f"arn:aws:servicequotas:{region}:{account}:{service}/{code}"


@pytest.mark.parametrize(("service", "code"), [(s, c) for s, codes in QUOTAS.items() for c in codes])
def test_the_app_reads_exactly_the_pool_quotas_it_prices(app, service, code):
    assert allowed(app, Request("servicequotas:GetServiceQuota", _quota_arn(service, code)))


@pytest.mark.parametrize(
    "arn",
    [
        _quota_arn("ec2", "L-1216C47A", region="us-east-1"),
        _quota_arn("ec2", "L-1216C47A", account="999999999999"),
        _quota_arn("ec2", "L-DB2E81BA"),  # another quota (G and VT On-Demand)
        _quota_arn("s3", "L-DC2B2D3D"),
    ],
)
def test_no_other_quota_region_or_account_is_readable(app, arn):
    assert not allowed(app, Request("servicequotas:GetServiceQuota", arn))


def test_the_app_reads_usage_metrics_only_in_its_own_region(app):
    assert allowed(app, Request("cloudwatch:GetMetricData", "*", {"aws:RequestedRegion": R}))
    assert not allowed(app, Request("cloudwatch:GetMetricData", "*", {"aws:RequestedRegion": "us-east-1"}))
    assert not allowed(app, Request("cloudwatch:GetMetricData", "*"))


@pytest.mark.parametrize(
    "action",
    [
        "servicequotas:RequestServiceQuotaIncrease",
        "servicequotas:PutServiceQuotaIncreaseRequestIntoTemplate",
        "servicequotas:AssociateServiceQuotaTemplate",
        "cloudwatch:PutMetricData",
        "cloudwatch:PutMetricAlarm",
        "cloudwatch:DeleteAlarms",
    ],
)
def test_observing_quota_grants_no_change_or_increase(app, action):
    assert not allowed(app, Request(action, "*"))
    assert not allowed(app, Request(action, _quota_arn("ec2", "L-34B43A08")))


# --- Work Node identity tags (step 11): the host key fingerprint and launch tags are set at creation only ---

WORK_NODE_IDENTITY_TAGS = ["bioaf-host-key-sha256", "bioaf-session", "bioaf-user", "bioaf-launch"]


@pytest.mark.parametrize("key", WORK_NODE_IDENTITY_TAGS)
def test_work_node_identity_tags_cannot_be_changed_or_removed_after_creation(app, boundary, build_role, key):
    instance = f"{EC2}:instance/i-1"
    change = {**OWNED, "aws:TagKeys": [key], f"aws:RequestTag/{key}": "forged"}
    remove = {**OWNED, "aws:TagKeys": [key]}
    for policies in (app, [boundary], build_role):
        assert decide(policies, Request("ec2:CreateTags", instance, change)) == "explicit_deny"
        assert decide(policies, Request("ec2:DeleteTags", instance, remove)) == "explicit_deny"


def test_a_bulk_tag_deletion_without_named_keys_is_refused(app, boundary, build_role):
    """DeleteTags without Tags removes every tag (ownership and identity included); no key list is sent."""
    for policies in (app, [boundary], build_role):
        assert decide(policies, Request("ec2:DeleteTags", f"{EC2}:instance/i-1", OWNED)) == "explicit_deny"


def test_work_node_identity_tags_are_still_set_at_launch(app):
    at_launch = {
        **TAGGED,
        "ec2:CreateAction": "RunInstances",
        "aws:TagKeys": [*WORK_NODE_IDENTITY_TAGS, "bioaf:installation"],
    }
    assert allowed(app, Request("ec2:CreateTags", f"{EC2}:instance/i-new", at_launch))


def test_the_app_never_reads_cloudtrail_history(app):
    """Owner decision (round 8): no account-wide management-event history; an unanswered EC2 termination
    stays delete_unconfirmed for the operator instead."""
    for action in ("cloudtrail:LookupEvents", "cloudtrail:StopLogging", "cloudtrail:DeleteTrail"):
        assert not allowed(app, Request(action, "*"))


def test_the_work_node_role_reads_object_versions_only_where_it_reads_objects():
    """Round 11 item 3: GetObjectVersion is granted with exactly GetObject's scope: this account's bioaf
    buckets, never another account's or another bucket."""
    doc = [_doc("bioaf-role-s3-readwrite")]
    own = {"aws:ResourceAccount": A, "aws:PrincipalArn": f"arn:aws:iam::{A}:role/bioaf/bioaf-work-node-124abc"}
    assert allowed(doc, Request("s3:GetObjectVersion", "arn:aws:s3:::bioaf-raw-x/a", own))
    assert not allowed(doc, Request("s3:GetObjectVersion", "arn:aws:s3:::other-bucket/a", own))
    assert not allowed(
        doc,
        Request("s3:GetObjectVersion", "arn:aws:s3:::bioaf-raw-x/a", {**own, "aws:ResourceAccount": "999999999999"}),
    )
    # Round 14 item 6: a tag the application may write is never the authority: a role tagged like a Work Node
    # (an EKS node or runner role) gains nothing from the tag.
    for other in (
        f"arn:aws:iam::{A}:role/bioaf/bioaf-work-node-124abc-node",
        f"arn:aws:iam::{A}:role/bioaf/bioaf-writable-runner-124abc",
    ):
        context = {"aws:ResourceAccount": A, "aws:PrincipalArn": other, "aws:PrincipalTag/purpose": "work-node"}
        assert not allowed(doc, Request("s3:GetObjectVersion", "arn:aws:s3:::bioaf-raw-x/a", context))
        assert allowed(doc, Request("s3:GetObject", "arn:aws:s3:::bioaf-raw-x/a", context))  # unchanged


def _terraform_role_names(slug: str, uid: str) -> dict[str, str]:
    """Every IAM role name the AWS Terraform modules create, rendered for one organization slug and stack uid
    (``secrets.token_hex(3)``: six lowercase hex). An expression this does not know fails the test."""
    import re

    names: dict[str, str] = {}
    for module in ("compute", "image_build"):
        main = (REPO / f"backend/terraform/aws/modules/{module}/main.tf").read_text()
        local_names = dict(re.findall(r'^\s+(\w+)\s*=\s*"([^"$]*)"\s*$', main, re.M))
        for resource, body in re.findall(r'resource "aws_iam_role" "(\w+)" \{(.*?)\n\}', main, re.S):
            expression = re.search(r"^  name\s+=\s+(.+)$", body, re.M).group(1).strip()
            if expression.startswith("local."):
                rendered = local_names[expression.removeprefix("local.")]
                names[resource] = rendered
                continue
            rendered = expression.strip('"')
            rendered = (
                rendered.replace("${local.cluster_name}", f"bioaf-{slug}-{uid}")
                .replace("${var.stack_uid}", uid)
                .replace("${var.org_slug}", slug)
            )
            if "${each.key}" in rendered:
                # The runner roles, one per runner kind: any key, including one spelled like a Work Node.
                for key in ("writable", "readonly", "work-node", "work"):
                    names[f"{resource}[{key}]"] = rendered.replace("${each.key}", key)
                continue
            assert "${" not in rendered, (resource, rendered)
            names[resource] = rendered
    return names


@pytest.mark.parametrize("slug", ["acme", "work", "work-node", "work-node-1", "node"])
@pytest.mark.parametrize("uid", ["124abc", "000000", "ffffff"])
def test_only_the_terraform_work_node_role_reads_object_versions_for_any_organization(slug, uid):
    """Round 13/14 item 6: the version grant names the Work Node role by its Terraform name
    (``bioaf-work-node-<six hex>``, at either role path), never by a tag the application can write. Rendered
    for organization slugs spelled like it (``work-node`` gives an EKS node role ``bioaf-work-node-<uid>-node``),
    every other role Terraform creates is denied and keeps its object reads."""
    doc = [_doc("bioaf-role-s3-readwrite")]
    names = _terraform_role_names(slug, uid)
    assert names["work_node"] == f"bioaf-work-node-{uid}"
    for resource, name in names.items():
        for path in ("", "bioaf/"):
            context = {"aws:ResourceAccount": A, "aws:PrincipalArn": f"arn:aws:iam::{A}:role/{path}{name}"}
            versions = allowed(doc, Request("s3:GetObjectVersion", "arn:aws:s3:::bioaf-raw-x/a", context))
            assert versions == (resource == "work_node"), (resource, name)
            assert allowed(doc, Request("s3:GetObject", "arn:aws:s3:::bioaf-raw-x/a", context))
