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
from tests.support.kube_objects import Api, KubeObjects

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


# Owner-approved change (review round 1, finding 10): the clients are the shared stateful double
# (tests/support/kube_objects.py) instead of MagicMocks, so what was written, drift and readback are observable.
def _clients(adapter):
    store = KubeObjects()
    api = Api(store)
    adapter._get_k8s_core_client = MagicMock(return_value=api)
    adapter._get_k8s_rbac_client = MagicMock(return_value=api)
    adapter._get_k8s_apps_client = MagicMock(return_value=api)
    version = MagicMock()
    version.get_code.return_value = MagicMock(git_version="v1.36.2-eks-0000000")
    adapter._get_k8s_version_client = MagicMock(return_value=version)
    return store, api


_OBJECTS = (
    ("ServiceAccount", "kube-system"),
    ("ClusterRole", None),
    ("ClusterRoleBinding", None),
    ("Role", "kube-system"),
    ("RoleBinding", "kube-system"),
    ("Deployment", "kube-system"),
)


def _existing(store, labels, **bodies):
    """Every autoscaler object already exists with ``labels`` (and an older body where given)."""
    for kind, ns in _OBJECTS:
        body = {"metadata": {"name": "cluster-autoscaler", "labels": labels}}
        body.update(bodies.get(kind, {}))
        store.put(kind, ns, body)


def _handle(provider):
    """Owner-approved change (review round 2, finding 3): the autoscaler is written only through a pass's bound
    handle; there is no unbound path that reloads configuration and acquires its own clients."""
    from types import SimpleNamespace

    return SimpleNamespace(
        core=provider._get_k8s_core_client(),
        rbac=provider._get_k8s_rbac_client(),
        apps=provider._get_k8s_apps_client(),
        api_client=None,
    )


async def _ensure(adapter):
    await adapter.ensure_cluster_autoscaler(
        role_arn=ROLE_ARN,
        cluster_name="bioaf-bioaf-8ec3ba",
        region="us-west-1",
        handle=_handle(adapter),
    )


@pytest.mark.asyncio
async def test_ensure_creates_all_objects_and_annotates_sa(adapter):
    store, _ = _clients(adapter)

    await _ensure(adapter)

    assert sorted(kind for verb, kind, _ in store.writes() if verb == "create") == sorted(k for k, _ in _OBJECTS)
    sa = store.get("ServiceAccount", "kube-system", "cluster-autoscaler")
    assert sa["metadata"]["annotations"]["eks.amazonaws.com/role-arn"] == ROLE_ARN
    dep = store.get("Deployment", "kube-system", "cluster-autoscaler")
    cmd = dep["spec"]["template"]["spec"]["containers"][0]["command"]
    assert "--cloud-provider=aws" in cmd


@pytest.mark.asyncio
async def test_ensure_never_reloads_cluster_config(adapter):
    """Owner-approved change (review round 2, finding 3): the caller's pass read the configuration and bound the
    handle; a reload here could point the clients at another cluster than the manifests were built for."""
    _clients(adapter)
    await _ensure(adapter)
    adapter._gke.load_cluster_config.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_existing_managed_autoscaler_is_patched_never_recreated(adapter):
    # Owner-approved change (plan step 12): every object is read first; one bioAF manages is patched, and a create
    # that would conflict is never attempted (a name or an HTTP 409 alone grants no authority).
    store, _ = _clients(adapter)
    _existing(store, {"bioaf.io/managed": "true"})

    await _ensure(adapter)

    verbs = {(verb, kind) for verb, kind, _ in store.writes()}
    assert ("patch", "ServiceAccount") in verbs and ("patch", "Deployment") in verbs
    assert not any(verb == "create" for verb, _ in verbs)


@pytest.mark.asyncio
async def test_a_same_named_object_bioaf_does_not_manage_stops_before_any_write(adapter):
    from app.adapters.compute.kubernetes import ClusterComponentOwnership

    store, _ = _clients(adapter)
    _existing(store, {"bioaf.io/managed": "true"})
    store.put("Deployment", "kube-system", {"metadata": {"name": "cluster-autoscaler", "labels": {"team": "ops"}}})

    with pytest.raises(ClusterComponentOwnership):
        await _ensure(adapter)
    assert store.writes() == []


@pytest.mark.asyncio
async def test_an_existing_clusters_autoscaler_rbac_is_brought_up_to_date(adapter):
    """Review 8: a cluster whose RBAC predates newer autoscaler releases kept its old rules on conflict, so the
    autoscaler could not list the APIs it now watches and never scaled. Existing roles and bindings are updated."""
    from app.adapters.compute.cluster_autoscaler import build_cluster_autoscaler_manifests

    store, _ = _clients(adapter)
    old = {"rules": [{"apiGroups": [""], "resources": ["pods"], "verbs": ["get"]}]}
    _existing(store, {"bioaf.io/managed": "true"}, ClusterRole=old, Role=old)

    await _ensure(adapter)

    expected = build_cluster_autoscaler_manifests(
        role_arn=ROLE_ARN, cluster_name="bioaf-bioaf-8ec3ba", region="us-west-1"
    )
    assert store.get("ClusterRole", None, "cluster-autoscaler")["rules"] == expected["cluster_role"]["rules"]
    assert store.get("Role", "kube-system", "cluster-autoscaler")["rules"] == expected["role"]["rules"]
    patched = {kind for verb, kind, _ in store.writes() if verb == "patch"}
    assert {"ClusterRole", "Role", "ClusterRoleBinding", "RoleBinding"} <= patched


@pytest.mark.asyncio
async def test_ensure_propagates_non_conflict_errors(adapter):
    _, api = _clients(adapter)

    def forbidden(*args, **kwargs):
        raise ApiException(status=403, reason="Forbidden")

    api.create_namespaced_service_account = forbidden

    with pytest.raises(ApiException):
        await _ensure(adapter)


# --- Lazy self-healing install on pipeline launch ----------------------------


def _connected(adapter, monkeypatch, instance="https://one"):
    """Owner-approved change (review round 2, finding 3): launch repair binds the same verified target as deploy
    and update; the connection serves ``instance`` and hands out a handle for the current configuration."""
    from types import SimpleNamespace

    current = {"instance": instance}

    async def acquire(**_kw):
        return SimpleNamespace(config=dict(adapter._cluster_config), instance=current["instance"], api_client=None)

    adapter._acquire = acquire
    monkeypatch.setattr(adapter._gke, "client_instance", lambda: current["instance"])
    return current


@pytest.mark.asyncio
async def test_lazy_ensure_installs_on_aws_and_caches(adapter, monkeypatch):
    """On AWS (CA role arn present), first launch installs the CA, then caches."""
    adapter._cluster_config = {
        "cluster_autoscaler_role_arn": ROLE_ARN,
        "gke_cluster_name": "bioaf-bioaf-8ec3ba",
        "aws_region": "us-west-1",
    }
    adapter.ensure_cluster_autoscaler = AsyncMock()
    _connected(adapter, monkeypatch)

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
    _connected(adapter, monkeypatch)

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
    connection = _connected(adapter, monkeypatch)
    await asyncio.gather(*(adapter._ensure_autoscaler_if_aws() for _ in range(5)))
    assert adapter.ensure_cluster_autoscaler.await_count == 1
    # A cluster replaced under the same name (a new instance) is repaired again, not trusted from the cache.
    adapter._cluster_config = dict(adapter._cluster_config, gke_cluster_endpoint="https://two")
    connection["instance"] = "https://two"
    await adapter._ensure_autoscaler_if_aws()
    assert adapter.ensure_cluster_autoscaler.await_count == 2
