"""EKS clusters are created at a version AWS still accepts, and the Cluster Autoscaler matches the real cluster.

Live (AWS us-west-1, 2026-12-10): the old default 1.31 had left extended support and every fresh install's node
groups were refused ("Requested AMI for this version 1.31 is not supported").
"""

import re
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.adapters.compute import cluster_autoscaler
from app.adapters.compute.kubernetes import KubernetesComputeProvider
from app.adapters.pod_identity.aws import EksIrsaPodIdentityProvider
from app.settings_contract import ComputeMode

MODULE = Path(__file__).resolve().parents[1] / "terraform" / "aws" / "modules" / "compute"


def _default_minor() -> int:
    variables = (MODULE / "variables.tf").read_text()
    match = re.search(r'variable "kubernetes_version" \{[^}]*default\s*=\s*"1\.(\d+)"', variables, re.S)
    return int(match.group(1))


def test_new_clusters_use_a_version_in_eks_standard_support():
    # EKS standard support on 2026-12-10: 1.35 (to 2027-03-26), 1.36 (to 2027-08-01), 1.37 (to 2027-11-30).
    assert _default_minor() >= 35


def test_the_default_autoscaler_image_matches_the_default_cluster_version():
    minor = _default_minor()
    assert cluster_autoscaler.AUTOSCALER_IMAGES[minor] == cluster_autoscaler.DEFAULT_IMAGE
    assert cluster_autoscaler.DEFAULT_IMAGE.rsplit(":", 1)[1].startswith(f"v1.{minor}.")


def test_every_pinned_autoscaler_image_is_its_own_minor_release():
    for minor, image in cluster_autoscaler.AUTOSCALER_IMAGES.items():
        assert image.startswith("registry.k8s.io/autoscaling/cluster-autoscaler:v1.")
        assert image.rsplit(":", 1)[1].startswith(f"v1.{minor}.")


def test_an_existing_cluster_is_not_moved_to_a_new_version_by_terraform():
    """EKS upgrades one minor at a time; a changed default must not make Terraform jump an existing cluster."""
    main = (MODULE / "main.tf").read_text()
    cluster = re.search(r'resource "aws_eks_cluster" "this" \{(.*?)\n\}', main, re.S).group(1)
    assert re.search(r"lifecycle\s*\{[^}]*ignore_changes\s*=\s*\[[^\]]*\bversion\b", cluster, re.S)


@pytest.mark.parametrize(
    ("git_version", "minor"),
    [("v1.32.9-eks-1a2b3c4", 32), ("v1.36.2-eks-ffff", 36), ("v1.37.0", 37)],
)
def test_the_image_is_chosen_from_the_clusters_reported_version(git_version, minor):
    assert cluster_autoscaler.autoscaler_image_for(git_version) == cluster_autoscaler.AUTOSCALER_IMAGES[minor]


@pytest.mark.parametrize("git_version", ["v1.20.0", "v2.0.0", "", "garbage", None])
def test_an_unknown_version_has_no_pinned_image(git_version):
    assert cluster_autoscaler.autoscaler_image_for(git_version) is None


@pytest.fixture
def adapter(mode_adapter_factory):
    provider = mode_adapter_factory(KubernetesComputeProvider, mode=ComputeMode.KUBERNETES)
    provider._pod_identity_provider = EksIrsaPodIdentityProvider()
    provider._gke.load_cluster_config = AsyncMock(return_value={})
    from kubernetes.client.rest import ApiException

    core, rbac, apps = MagicMock(), MagicMock(), MagicMock()
    # A fresh cluster: the autoscaler's objects are read before anything is written (plan step 12).
    for read in (
        core.read_namespaced_service_account,
        rbac.read_cluster_role,
        rbac.read_cluster_role_binding,
        rbac.read_namespaced_role,
        rbac.read_namespaced_role_binding,
        apps.read_namespaced_deployment,
    ):
        read.side_effect = ApiException(status=404)
    provider._get_k8s_core_client = MagicMock(return_value=core)
    provider._get_k8s_rbac_client = MagicMock(return_value=rbac)
    provider._get_k8s_apps_client = MagicMock(return_value=apps)
    return provider, apps


def _deployed_image(apps) -> str:
    body = apps.create_namespaced_deployment.call_args.kwargs["body"]
    return body["spec"]["template"]["spec"]["containers"][0]["image"]


async def _ensure(provider, image=None):
    await provider.ensure_cluster_autoscaler(
        role_arn="arn:aws:iam::1:role/x", cluster_name="c", region="r", image=image
    )


@pytest.mark.asyncio
async def test_the_autoscaler_follows_the_running_cluster_version(adapter):
    provider, apps = adapter
    version = MagicMock()
    version.get_code.return_value = MagicMock(git_version="v1.32.9-eks-1a2b3c4")
    provider._get_k8s_version_client = MagicMock(return_value=version)
    await _ensure(provider)
    assert _deployed_image(apps) == cluster_autoscaler.AUTOSCALER_IMAGES[32]


@pytest.mark.asyncio
async def test_an_operator_override_image_wins(adapter):
    provider, apps = adapter
    provider._get_k8s_version_client = MagicMock(side_effect=AssertionError("not consulted"))
    custom = "registry.k8s.io/autoscaling/cluster-autoscaler:v1.36.0"
    await _ensure(provider, image=custom)
    assert _deployed_image(apps) == custom


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "lookup",
    [{"side_effect": RuntimeError("unreachable")}, {"return_value": MagicMock(git_version="v1.40.1")}],
    ids=["unreadable", "unpinned"],
)
async def test_an_unknown_cluster_version_changes_nothing_and_says_why(adapter, lookup):
    """AWS requires the autoscaler's minor to match the cluster's: never guess, keep what is deployed."""
    provider, apps = adapter
    version = MagicMock()
    version.get_code = MagicMock(**lookup)
    provider._get_k8s_version_client = MagicMock(return_value=version)
    rbac = provider._get_k8s_rbac_client.return_value
    core = provider._get_k8s_core_client.return_value
    with pytest.raises(cluster_autoscaler.AutoscalerVersionUnknown, match="cluster_autoscaler_image"):
        await _ensure(provider)
    for client_mock in (apps, rbac, core):
        assert not [c for c in client_mock.mock_calls if c[0].startswith(("create_", "patch_", "replace_"))]
