"""Tests for KubernetesComputeProvider.ensure_cluster_autoscaler (Stage 6e incr 3).

DB-free: drives the EKS Cluster Autoscaler install with mocked k8s clients,
asserting all kube-system objects are created, the SA carries the IRSA
annotation, the install is idempotent on 409, and non-conflict errors propagate.
"""

from unittest.mock import AsyncMock, MagicMock

import pytest
from kubernetes.client.rest import ApiException

from app.settings_contract import ComputeMode
from app.adapters.compute.kubernetes import KubernetesComputeProvider
from app.adapters.pod_identity.aws import EksIrsaPodIdentityProvider

ROLE_ARN = "arn:aws:iam::043671579834:role/bioaf-bioaf-8ec3ba-cluster-autoscaler"


@pytest.fixture
def adapter(mode_adapter_factory):
    provider = mode_adapter_factory(KubernetesComputeProvider, mode=ComputeMode.KUBERNETES)
    # Force the AWS pod-identity provider so the SA gets the IRSA annotation
    # (the factory would default to GKE on an unconfigured/test install).
    provider._pod_identity_provider = EksIrsaPodIdentityProvider()
    # The connection's DB read is irrelevant here; stub it.
    provider._gke.load_cluster_config = AsyncMock(return_value={})
    return provider


def _clients(adapter):
    core, rbac, apps = MagicMock(), MagicMock(), MagicMock()
    adapter._get_k8s_core_client = MagicMock(return_value=core)
    adapter._get_k8s_rbac_client = MagicMock(return_value=rbac)
    adapter._get_k8s_apps_client = MagicMock(return_value=apps)
    version = MagicMock()
    version.get_code.return_value = MagicMock(git_version="v1.36.2-eks-0000000")
    adapter._get_k8s_version_client = MagicMock(return_value=version)
    # A fresh cluster: no autoscaler object exists yet.
    for read in _reads(core, rbac, apps):
        read.side_effect = ApiException(status=404, reason="Not Found")
    return core, rbac, apps


def _reads(core, rbac, apps):
    return (
        core.read_namespaced_service_account,
        rbac.read_cluster_role,
        rbac.read_cluster_role_binding,
        rbac.read_namespaced_role,
        rbac.read_namespaced_role_binding,
        apps.read_namespaced_deployment,
    )


def _existing(core, rbac, apps, labels):
    """Every autoscaler object already exists with ``labels``."""
    for read in _reads(core, rbac, apps):
        read.side_effect = None
        read.return_value = MagicMock(metadata=MagicMock(labels=labels))


async def _ensure(adapter):
    await adapter.ensure_cluster_autoscaler(
        role_arn=ROLE_ARN,
        cluster_name="bioaf-bioaf-8ec3ba",
        region="us-west-1",
    )


@pytest.mark.asyncio
async def test_ensure_creates_all_objects_and_annotates_sa(adapter):
    core, rbac, apps = _clients(adapter)

    await _ensure(adapter)

    core.create_namespaced_service_account.assert_called_once()
    assert core.create_namespaced_service_account.call_args.kwargs["namespace"] == "kube-system"
    sa_body = core.create_namespaced_service_account.call_args.kwargs["body"]
    assert sa_body["metadata"]["annotations"]["eks.amazonaws.com/role-arn"] == ROLE_ARN

    rbac.create_cluster_role.assert_called_once()
    rbac.create_cluster_role_binding.assert_called_once()
    rbac.create_namespaced_role.assert_called_once()
    rbac.create_namespaced_role_binding.assert_called_once()

    apps.create_namespaced_deployment.assert_called_once()
    dep = apps.create_namespaced_deployment.call_args.kwargs["body"]
    cmd = dep["spec"]["template"]["spec"]["containers"][0]["command"]
    assert "--cloud-provider=aws" in cmd


@pytest.mark.asyncio
async def test_ensure_reloads_cluster_config(adapter):
    _clients(adapter)
    await _ensure(adapter)
    adapter._gke.load_cluster_config.assert_awaited_once_with(force=True)


@pytest.mark.asyncio
async def test_an_existing_managed_autoscaler_is_patched_never_recreated(adapter):
    # Owner-approved change (plan step 12): every object is read first; one bioAF manages is patched, and a create
    # that would conflict is never attempted (a name or an HTTP 409 alone grants no authority).
    core, rbac, apps = _clients(adapter)
    _existing(core, rbac, apps, {"bioaf.io/managed": "true"})

    await _ensure(adapter)

    core.patch_namespaced_service_account.assert_called_once()
    apps.patch_namespaced_deployment.assert_called_once()
    core.create_namespaced_service_account.assert_not_called()
    apps.create_namespaced_deployment.assert_not_called()


@pytest.mark.asyncio
async def test_a_same_named_object_bioaf_does_not_manage_stops_before_any_write(adapter):
    from app.adapters.compute.kubernetes import ClusterComponentOwnership

    core, rbac, apps = _clients(adapter)
    _existing(core, rbac, apps, {"bioaf.io/managed": "true"})
    apps.read_namespaced_deployment.return_value = MagicMock(metadata=MagicMock(labels={"team": "ops"}))

    with pytest.raises(ClusterComponentOwnership):
        await _ensure(adapter)
    for write in (core.patch_namespaced_service_account, rbac.patch_cluster_role, apps.patch_namespaced_deployment):
        write.assert_not_called()


@pytest.mark.asyncio
async def test_an_existing_clusters_autoscaler_rbac_is_brought_up_to_date(adapter):
    """Review 8: a cluster whose RBAC predates newer autoscaler releases kept its old rules on conflict, so the
    autoscaler could not list the APIs it now watches and never scaled. Existing roles and bindings are updated."""
    from app.adapters.compute.cluster_autoscaler import build_cluster_autoscaler_manifests

    core, rbac, apps = _clients(adapter)
    _existing(core, rbac, apps, {"bioaf.io/managed": "true"})

    await _ensure(adapter)

    expected = build_cluster_autoscaler_manifests(
        role_arn=ROLE_ARN, cluster_name="bioaf-bioaf-8ec3ba", region="us-west-1"
    )
    rbac.patch_cluster_role.assert_called_once()
    assert rbac.patch_cluster_role.call_args.kwargs["name"] == "cluster-autoscaler"
    assert rbac.patch_cluster_role.call_args.kwargs["body"]["rules"] == expected["cluster_role"]["rules"]
    rbac.patch_namespaced_role.assert_called_once()
    assert rbac.patch_namespaced_role.call_args.kwargs["namespace"] == "kube-system"
    assert rbac.patch_namespaced_role.call_args.kwargs["body"]["rules"] == expected["role"]["rules"]
    rbac.patch_cluster_role_binding.assert_called_once()
    rbac.patch_namespaced_role_binding.assert_called_once()


@pytest.mark.asyncio
async def test_ensure_propagates_non_conflict_errors(adapter):
    core, _, _ = _clients(adapter)
    core.create_namespaced_service_account.side_effect = ApiException(status=403, reason="Forbidden")

    with pytest.raises(ApiException):
        await _ensure(adapter)


# --- Lazy self-healing install on pipeline launch ----------------------------


@pytest.mark.asyncio
async def test_lazy_ensure_installs_on_aws_and_caches(adapter, monkeypatch):
    """On AWS (CA role arn present), first launch installs the CA, then caches."""
    adapter._cluster_config = {
        "cluster_autoscaler_role_arn": ROLE_ARN,
        "gke_cluster_name": "bioaf-bioaf-8ec3ba",
        "aws_region": "us-west-1",
    }
    adapter.ensure_cluster_autoscaler = AsyncMock()

    # Owner-approved change (plan step 12): launch repair runs only on EKS (the resolved cluster backend).
    monkeypatch.setattr("app.adapters.compute.kubernetes._on_eks", lambda: True)
    await adapter._ensure_autoscaler_if_aws()
    await adapter._ensure_autoscaler_if_aws()  # cached: should not call again

    adapter.ensure_cluster_autoscaler.assert_awaited_once()
    assert adapter.ensure_cluster_autoscaler.await_args.kwargs["role_arn"] == ROLE_ARN
    assert adapter._autoscaler_ready is True


@pytest.mark.asyncio
async def test_lazy_ensure_noop_on_gcp(adapter):
    """No cluster_autoscaler_role_arn (GCP) -> never installs, never caches ready."""
    adapter._cluster_config = {"gke_cluster_name": "bioaf-test", "gcp_project_id": "p"}
    adapter.ensure_cluster_autoscaler = AsyncMock()

    await adapter._ensure_autoscaler_if_aws()

    adapter.ensure_cluster_autoscaler.assert_not_called()
    assert adapter._autoscaler_ready is False


@pytest.mark.asyncio
async def test_lazy_ensure_swallows_failure_and_retries_next_launch(adapter, monkeypatch):
    """A failed install must not block the submit, and must retry next time."""
    adapter._cluster_config = {"cluster_autoscaler_role_arn": ROLE_ARN, "aws_region": "us-west-1"}
    adapter.ensure_cluster_autoscaler = AsyncMock(side_effect=RuntimeError("connect failed"))

    # Owner-approved change (plan step 12): launch repair runs only on EKS (the resolved cluster backend).
    monkeypatch.setattr("app.adapters.compute.kubernetes._on_eks", lambda: True)
    await adapter._ensure_autoscaler_if_aws()  # must not raise

    assert adapter._autoscaler_ready is False  # not cached -> retried next launch
    adapter.ensure_cluster_autoscaler.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_repair_is_current_only_for_its_cluster_and_competing_launches_repair_once(adapter, monkeypatch):
    import asyncio

    monkeypatch.setattr("app.adapters.compute.kubernetes._on_eks", lambda: True)
    adapter._cluster_config = {
        "cluster_autoscaler_role_arn": ROLE_ARN,
        "gke_cluster_name": "bioaf-bioaf-8ec3ba",
        "gke_cluster_endpoint": "https://one",
        "aws_region": "us-west-1",
    }

    async def slow(**kwargs):
        await asyncio.sleep(0.05)

    adapter.ensure_cluster_autoscaler = AsyncMock(side_effect=slow)
    await asyncio.gather(*(adapter._ensure_autoscaler_if_aws() for _ in range(5)))
    assert adapter.ensure_cluster_autoscaler.await_count == 1
    # A cluster replaced under the same name (a new endpoint) is repaired again, not trusted from the cache.
    adapter._cluster_config = dict(adapter._cluster_config, gke_cluster_endpoint="https://two")
    await adapter._ensure_autoscaler_if_aws()
    assert adapter.ensure_cluster_autoscaler.await_count == 2
