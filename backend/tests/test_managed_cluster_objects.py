"""One owner for bioAF's in-cluster objects (review round 1, finding 10): the Cluster Autoscaler and the workload
log collector are reconciled together against one bound target, by the actual managed fields, with writes guarded
against replacement and read back.

The cluster is the shared stateful double (``tests/support/kube_objects.py``). Each test drives the real
``reconcile_cluster_components`` and observes what is written and what the cluster holds afterwards.
"""

from __future__ import annotations

import copy
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.adapters.compute import kubernetes as k8s_module
from app.adapters.compute import log_collector as lc
from app.adapters.compute.kubernetes import KubernetesComputeProvider
from app.adapters.kubernetes.connection import GkeConnection
from app.adapters.models import ClusterComponentFailure, ClusterComponentState
from app.adapters.pod_identity.aws import EksIrsaPodIdentityProvider
from app.settings_contract import ComputeMode
from tests.support.kube_objects import Api, KubeObjects

pytestmark = pytest.mark.asyncio

CFG = {
    "workload_log_collector_role_arn": "arn:aws:iam::123456789012:role/bioaf/bioaf-x-workload-log-collector",
    "pipeline_runner_role_arn": "arn:aws:iam::123456789012:role/bioaf/bioaf-x-runner-pipeline",
    "cluster_autoscaler_role_arn": "arn:aws:iam::123456789012:role/bioaf/bioaf-x-cluster-autoscaler",
    "aws_account_id": "123456789012",
    "aws_region": "us-west-1",
    "gke_cluster_name": "bioaf-x",
    "gke_cluster_endpoint": "https://one",
    # Owner-approved change (review round 4, finding 4): a pass is bound by the connection's instance identity
    # (endpoint and CA), so the fixture's cluster has a CA and its handle names that instance.
    "gke_cluster_ca_cert": "ca-one",
}
AUTOSCALER = ("Deployment", "kube-system", "cluster-autoscaler")


@pytest.fixture
def cluster(monkeypatch, mode_adapter_factory):
    store = KubeObjects()
    api = Api(store)
    provider = mode_adapter_factory(KubernetesComputeProvider, mode=ComputeMode.KUBERNETES)
    provider._pod_identity_provider = EksIrsaPodIdentityProvider()
    provider._cluster_config = dict(CFG)
    provider._gke.load_cluster_config = AsyncMock(return_value={})
    provider.ensure_pipeline_namespace = AsyncMock()
    store.handle = SimpleNamespace(
        core=api,
        rbac=api,
        apps=api,
        api_client=object(),
        config=dict(CFG),
        instance=GkeConnection.instance_of(CFG["gke_cluster_endpoint"], CFG["gke_cluster_ca_cert"]),
    )
    provider._acquire = AsyncMock(side_effect=lambda **_kw: store.handle)
    # The connection serves the handle's instance (the pass rechecks it after writing).
    monkeypatch.setattr(provider._gke, "client_instance", lambda: getattr(store.handle, "instance", None))
    for getter in ("_get_k8s_core_client", "_get_k8s_rbac_client", "_get_k8s_apps_client"):
        setattr(provider, getter, MagicMock(return_value=api))
    version = MagicMock()
    version.get_code.return_value = MagicMock(git_version="v1.36.2-eks-0000000")
    provider._get_k8s_version_client = MagicMock(return_value=version)
    monkeypatch.setattr(k8s_module.client, "AdmissionregistrationV1Api", lambda api_client=None: api)
    # Owner-approved change (review round 2, finding 8): the reconcile reads its own identity first.
    monkeypatch.setattr(k8s_module.client, "AuthenticationV1Api", lambda api_client=None: api)
    # Owner-approved change (review round 3, finding 3): the Job enforcement probe, as a non-launcher.
    monkeypatch.setattr(k8s_module, "_job_probe_client", lambda handle, user: api)
    monkeypatch.setattr(k8s_module, "_on_eks", lambda: True)
    monkeypatch.setattr(k8s_module, "LOG_COLLECTOR_ROLLOUT_SECONDS", 0.2)
    monkeypatch.setattr(k8s_module, "LOG_COLLECTOR_POLL_SECONDS", 0.01)

    async def k8s_call(fn, **kwargs):
        return fn(kwargs["name"], kwargs.get("namespace"))

    monkeypatch.setattr(k8s_module, "k8s_call", k8s_call)
    store.provider = provider
    return store


def _ready(cluster):
    cluster.status.desired_number_scheduled = cluster.status.updated_number_scheduled = 1
    cluster.status.number_ready = 1


async def _pass(cluster):
    autoscaler, collector = await cluster.provider.reconcile_cluster_components()
    return autoscaler, collector


async def _healthy(cluster):
    await _pass(cluster)
    _ready(cluster)
    cluster.calls.clear()


async def test_a_second_healthy_pass_writes_nothing_for_either_component(cluster):
    await _healthy(cluster)
    autoscaler, collector = await _pass(cluster)
    assert (autoscaler.state, autoscaler.changed) == (ClusterComponentState.CURRENT, False)
    assert (collector.state, collector.changed) == (ClusterComponentState.CURRENT, False)
    assert cluster.writes() == []


async def test_changed_collector_content_under_the_same_revision_is_restored(cluster):
    """The review's probe: the stored ConfigMap content changed, its revision annotation did not."""
    await _healthy(cluster)
    stored = cluster.get("ConfigMap", lc.NAMESPACE, lc.NAME)
    wanted = copy.deepcopy(stored["data"])
    stored["data"]["fluent-bit.conf"] = stored["data"]["fluent-bit.conf"].replace("auto_create_group false", "")
    _, collector = await _pass(cluster)
    # Owner-approved change (review round 2, finding 7): the restored configuration also restarts the collector's
    # pods (a new pod-template annotation), so the running collector loads it; a ConfigMap patch alone did not.
    assert cluster.writes() == [("patch", "ConfigMap", lc.NAME), ("patch", "DaemonSet", lc.NAME)]
    assert cluster.get("ConfigMap", lc.NAMESPACE, lc.NAME)["data"] == wanted
    assert collector.changed and collector.state is ClusterComponentState.CURRENT


@pytest.mark.parametrize(
    "kind,namespace,name,path,value",
    [
        (
            "ServiceAccount",
            lc.NAMESPACE,
            lc.SERVICE_ACCOUNT,
            ("metadata", "annotations", "eks.amazonaws.com/role-arn"),
            "arn:aws:iam::1:role/other",
        ),
        (
            "Role",
            "bioaf-pipelines",
            lc.NAME,
            ("rules",),
            [{"apiGroups": [""], "resources": ["pods", "secrets"], "verbs": ["*"]}],
        ),
        (
            "ClusterRole",
            None,
            "cluster-autoscaler",
            ("rules",),
            [{"apiGroups": ["*"], "resources": ["*"], "verbs": ["*"]}],
        ),
        (
            "ServiceAccount",
            "kube-system",
            "cluster-autoscaler",
            ("metadata", "annotations", "eks.amazonaws.com/role-arn"),
            "arn:aws:iam::1:role/other",
        ),
    ],
    ids=["collector-identity", "collector-rbac", "autoscaler-rbac", "autoscaler-identity"],
)
async def test_identity_and_rbac_drift_is_written_back(cluster, kind, namespace, name, path, value):
    await _healthy(cluster)
    stored = cluster.get(kind, namespace, name)
    wanted = copy.deepcopy(stored)
    target = stored
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    await _pass(cluster)
    assert ("patch", kind, name) in cluster.writes()
    restored = cluster.get(kind, namespace, name)
    for key in path:
        restored, wanted = restored[key], wanted[key]
    assert restored == wanted


async def test_an_object_replaced_between_read_and_write_is_never_overwritten(cluster):
    await _healthy(cluster)
    annotations = cluster.get("ServiceAccount", lc.NAMESPACE, lc.SERVICE_ACCOUNT)["metadata"]["annotations"]
    annotations["eks.amazonaws.com/role-arn"] = "arn:aws:iam::1:role/drift"
    cluster.get("ConfigMap", lc.NAMESPACE, lc.NAME)["data"]["fluent-bit.conf"] = "changed"

    def concurrent(verb, kind, name, body):
        if kind == "ServiceAccount" and cluster.on_write is concurrent:
            cluster.on_write = None
            theirs = copy.deepcopy(cluster.get("ConfigMap", lc.NAMESPACE, lc.NAME))
            theirs["data"] = {"theirs": "true"}
            cluster.put("ConfigMap", lc.NAMESPACE, theirs)

    cluster.on_write = concurrent
    _, collector = await _pass(cluster)
    assert (collector.state, collector.failure) == (
        ClusterComponentState.FAILED,
        ClusterComponentFailure.TARGET_CHANGED,
    )
    assert cluster.get("ConfigMap", lc.NAMESPACE, lc.NAME)["data"] == {"theirs": "true"}


async def test_a_write_the_cluster_did_not_keep_fails_its_readback(cluster):
    await _healthy(cluster)
    cluster.get(*AUTOSCALER)["spec"]["template"]["spec"]["containers"][0]["image"] = "registry.example/other:1"

    def webhook(verb, kind, name, body):
        if kind == "Deployment":
            body["spec"]["template"]["spec"]["containers"][0]["image"] = "registry.example/mutated:1"

    cluster.on_write = webhook
    autoscaler, _ = await _pass(cluster)
    assert (autoscaler.state, autoscaler.failure) == (
        ClusterComponentState.FAILED,
        ClusterComponentFailure.TARGET_CHANGED,
    )


async def test_a_create_whose_reply_was_lost_converges_on_the_next_pass(cluster):
    def lost(verb, kind, name, body):
        if verb == "create" and kind == "ConfigMap":
            cluster.on_write = None
            raise TimeoutError("read timed out")

    cluster.on_write = lost
    _, first = await _pass(cluster)
    assert first.state is ClusterComponentState.FAILED
    cluster.calls.clear()
    _ready(cluster)
    _, second = await _pass(cluster)
    assert ("create", "ConfigMap", lc.NAME) not in cluster.writes()
    assert second.state is ClusterComponentState.CURRENT


async def test_one_pass_loads_the_configuration_once_and_binds_one_handle(cluster):
    await _pass(cluster)
    assert cluster.provider._gke.load_cluster_config.await_count == 1
    assert cluster.provider._acquire.await_count == 1


async def test_a_handle_for_another_cluster_than_the_configured_one_writes_nothing(cluster):
    """Another operation's refresh rebuilt the connection for another cluster after the pass read its settings."""
    cluster.handle.config = dict(CFG, gke_cluster_endpoint="https://two", gke_cluster_name="another")
    autoscaler, collector = await _pass(cluster)
    for result in (autoscaler, collector):
        assert (result.state, result.failure) == (ClusterComponentState.FAILED, ClusterComponentFailure.TARGET_CHANGED)
    assert cluster.writes() == []


async def test_both_components_go_through_the_one_owner(cluster, monkeypatch):
    from app.adapters.compute import managed_objects

    seen = []
    real = managed_objects.reconcile_managed

    def record(objects, **kwargs):
        seen.append(sorted(o.kind for o in objects))
        return real(objects, **kwargs)

    monkeypatch.setattr(managed_objects, "reconcile_managed", record)
    await _pass(cluster)
    # Owner-approved change (review round 2, finding 8): the collector reconciles its admission objects first.
    assert len(seen) == 3
    assert "Deployment" in seen[0]
    assert seen[1] == ["ValidatingAdmissionPolicy", "ValidatingAdmissionPolicyBinding"] and "DaemonSet" in seen[2]


async def test_a_cluster_replaced_during_the_pass_is_a_target_change(cluster, monkeypatch):
    """The handle was bound to one cluster; by the end of the pass the connection targets another one."""
    cluster.handle.instance = "https://one"
    monkeypatch.setattr(cluster.provider._gke, "client_instance", lambda: "https://two")
    autoscaler, collector = await _pass(cluster)
    for result in (autoscaler, collector):
        assert (result.state, result.failure) == (ClusterComponentState.FAILED, ClusterComponentFailure.TARGET_CHANGED)
