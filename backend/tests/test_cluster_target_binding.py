"""Every in-cluster component write is bound to one verified cluster (review round 2, finding 3).

The deploy and update pass (``reconcile_cluster_components``) and the launch repair (``_ensure_autoscaler_if_aws``)
derive identity, clients and manifests from one handle whose own configuration names the cluster and identities the
pass read. A handle for another cluster (a refresh between the read and the acquisition) is refused before any
write; a connection that moved during the pass caches no success; success is kept per verified cluster instance.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.adapters.kubernetes.connection import GkeConnection
from app.adapters.models import ClusterComponentFailure, ClusterComponentState
from tests.support.kube_objects import Api, KubeObjects
from tests.test_managed_cluster_objects import CFG
from tests.test_managed_cluster_objects import cluster as cluster  # noqa: F401  (the shared stateful cluster)

pytestmark = pytest.mark.asyncio

B_CFG = {
    **CFG,
    "aws_account_id": "999999999999",
    "gke_cluster_name": "bioaf-other",
    "gke_cluster_endpoint": "https://two",
    "gke_cluster_ca_cert": "ca-two",
    "cluster_autoscaler_role_arn": "arn:aws:iam::999999999999:role/bioaf/bioaf-other-cluster-autoscaler",
    "pipeline_runner_role_arn": "arn:aws:iam::999999999999:role/bioaf/bioaf-other-runner-pipeline",
    "workload_log_collector_role_arn": "arn:aws:iam::999999999999:role/bioaf/bioaf-other-workload-log-collector",
}


# Owner-approved change (review round 4, finding 4): instances are the connection's identity of an endpoint and CA
# (GkeConnection.instance_of), as a real handle carries them, rather than bare endpoint strings.
A_INSTANCE = GkeConnection.instance_of(CFG["gke_cluster_endpoint"], CFG["gke_cluster_ca_cert"])
B_INSTANCE = GkeConnection.instance_of(B_CFG["gke_cluster_endpoint"], B_CFG["gke_cluster_ca_cert"])


def _cluster_b():
    store = KubeObjects()
    api = Api(store)
    store.handle = SimpleNamespace(
        core=api, rbac=api, apps=api, api_client=object(), config=dict(B_CFG), instance=B_INSTANCE
    )
    return store


def _swap_on_acquire(cluster, b):
    """The connection is refreshed to cluster B between the pass's configuration read and its acquisition."""

    async def acquire(**_kw):
        cluster.provider._cluster_config = dict(B_CFG)
        return b.handle

    cluster.provider._acquire = acquire


async def test_launch_repair_refuses_a_handle_for_another_cluster_and_caches_nothing(cluster):
    b = _cluster_b()
    _swap_on_acquire(cluster, b)
    await cluster.provider._ensure_autoscaler_if_aws()
    assert b.writes() == []
    assert cluster.writes() == []
    assert not cluster.provider._autoscaler_ready


async def test_launch_repair_never_reloads_configuration_on_its_own(cluster):
    await cluster.provider._ensure_autoscaler_if_aws()
    assert cluster.provider._gke.load_cluster_config.await_count == 0


async def test_launch_repair_caches_no_success_when_the_connection_moved_during_the_pass(cluster, monkeypatch):
    cluster.handle.instance = A_INSTANCE
    monkeypatch.setattr(cluster.provider._gke, "client_instance", lambda: B_INSTANCE)
    await cluster.provider._ensure_autoscaler_if_aws()
    assert not cluster.provider._autoscaler_ready


async def test_launch_repair_success_is_kept_per_verified_cluster_instance(cluster, monkeypatch):
    cluster.handle.instance = A_INSTANCE
    current = {"instance": A_INSTANCE}
    monkeypatch.setattr(cluster.provider._gke, "client_instance", lambda: current["instance"])
    await cluster.provider._ensure_autoscaler_if_aws()
    assert cluster.provider._autoscaler_ready
    cluster.calls.clear()
    await cluster.provider._ensure_autoscaler_if_aws()
    assert cluster.calls == []  # current for this instance: nothing read or written

    # The connection now serves another cluster instance: the cached success does not apply to it.
    b = _cluster_b()
    cluster.provider._cluster_config = dict(B_CFG)
    cluster.provider._acquire = lambda **_kw: _async(b.handle)
    current["instance"] = B_INSTANCE
    await cluster.provider._ensure_autoscaler_if_aws()
    assert any(verb == "create" for verb, _, _ in b.writes())


async def _async(value):
    return value


async def test_the_component_pass_refuses_a_handle_for_another_cluster_before_any_write(cluster):
    b = _cluster_b()
    _swap_on_acquire(cluster, b)
    autoscaler, collector = await cluster.provider.reconcile_cluster_components()
    assert b.writes() == []
    assert cluster.writes() == []
    assert autoscaler.failure is ClusterComponentFailure.TARGET_CHANGED
    assert collector.failure is ClusterComponentFailure.TARGET_CHANGED
    cluster.provider.ensure_pipeline_namespace.assert_not_awaited()


async def test_the_collector_takes_the_runner_identity_from_the_bound_configuration(cluster):
    original = cluster.provider._acquire

    async def acquire(**kw):
        # Provider state changes after the pass read its configuration; the handle is still the pass's cluster.
        cluster.provider._cluster_config = {**CFG, "pipeline_runner_role_arn": "arn:aws:iam::1:role/someone-else"}
        return await original(**kw)

    cluster.provider._acquire = acquire
    _, collector = await cluster.provider.reconcile_cluster_components()
    assert collector.failure is not ClusterComponentFailure.TARGET_CHANGED
    kwargs = cluster.provider.ensure_pipeline_namespace.await_args.kwargs
    assert kwargs["gcp_sa_email"] == CFG["pipeline_runner_role_arn"]
    assert kwargs["handle"] is cluster.handle


async def test_a_handle_naming_other_component_identities_is_a_target_change(cluster):
    cluster.handle.config = {**CFG, "cluster_autoscaler_role_arn": "arn:aws:iam::1:role/another-autoscaler"}
    autoscaler, collector = await cluster.provider.reconcile_cluster_components()
    assert autoscaler.state is ClusterComponentState.FAILED
    assert autoscaler.failure is ClusterComponentFailure.TARGET_CHANGED
    assert cluster.writes() == []


# --- Review round 3, finding 1: the installed SDK's clients are the bound cluster's, never its defaults ----------

import socket  # noqa: E402

from kubernetes import client as k8s_client  # noqa: E402

from app.adapters.compute import kubernetes as k8s_module  # noqa: E402
from app.adapters.compute.kubernetes import KubernetesComputeProvider  # noqa: E402
from app.adapters.kubernetes.connection import ClusterTargetMismatch  # noqa: E402
from app.settings_contract import ComputeMode  # noqa: E402


@pytest.fixture
def sdk_provider(monkeypatch, mode_adapter_factory):
    """Production acquisition over the installed SDK, intercepted before any network traffic (the reviewer's probe)."""

    def refuse(*args, **kwargs):
        pytest.fail("a network operation in an offline check")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    provider = mode_adapter_factory(KubernetesComputeProvider, mode=ComputeMode.KUBERNETES)
    provider._cluster_config = dict(CFG)
    api = k8s_client.ApiClient(k8s_client.Configuration(host="https://fixture.invalid"))
    # Owner-approved change (review round 4, finding 4): stored with the fingerprint of the configuration it was built
    # for, as the connection stores a built client, so the pass's instance check sees this configuration's cluster.
    provider._gke._entry = (api, (CFG["gke_cluster_endpoint"], CFG["gke_cluster_ca_cert"]))
    monkeypatch.setattr(provider._gke, "get_api_client", lambda: api)
    calls = []

    def intercept(selected, resource_path, method, *args, **kwargs):
        calls.append((resource_path, selected.configuration.host, selected is api))
        raise k8s_client.ApiException(status=403)

    monkeypatch.setattr(k8s_client.ApiClient, "call_api", intercept)
    return provider, api, calls


async def test_a_component_pass_reads_identity_and_admission_through_its_bound_client(sdk_provider):
    provider, api, calls = sdk_provider
    handle = await k8s_module._BoundTarget(provider, CFG)()
    assert handle.core.api_client is api and handle.api_client is api
    with pytest.raises(k8s_client.ApiException):
        k8s_module._identity_groups(handle)
    with pytest.raises(k8s_client.ApiException):
        k8s_module._verified_binding(k8s_module._bound_api(handle, k8s_client.AdmissionregistrationV1Api))
    assert len(calls) == 2 and all(bound for _, _, bound in calls), calls


async def test_a_handle_without_its_api_client_is_refused_never_given_the_sdk_default():
    from app.adapters.kubernetes.connection import ClusterHandle

    with pytest.raises(ClusterTargetMismatch):
        k8s_module._bound_api(ClusterHandle(instance="x"), k8s_client.AuthenticationV1Api)


# Review round 4, finding 4: a pass is bound by the connection's own identity of an instance (endpoint and CA). A
# replacement that keeps the endpoint, roles and every other setting but has another CA is another cluster: the pass
# writes nothing and reports target_changed. The same pass on the configured instance writes (the control).
@pytest.mark.parametrize("other_ca", [False, True], ids=["same-instance", "other-ca"])
async def test_a_handle_on_another_ca_is_another_cluster_and_nothing_is_written(cluster, monkeypatch, other_ca):
    provider = cluster.provider
    snapshot = dict(CFG, gke_cluster_ca_cert="ca-a")
    bound = dict(snapshot, gke_cluster_ca_cert="ca-b" if other_ca else "ca-a")
    provider._cluster_config = snapshot
    cluster.handle.config = bound
    cluster.handle.instance = GkeConnection.instance_of(bound["gke_cluster_endpoint"], bound["gke_cluster_ca_cert"])
    autoscaler, collector = await cluster.provider.reconcile_cluster_components()
    if other_ca:
        assert cluster.writes() == []
        assert autoscaler.failure is ClusterComponentFailure.TARGET_CHANGED
        assert collector.failure is ClusterComponentFailure.TARGET_CHANGED
        provider.ensure_pipeline_namespace.assert_not_awaited()
    else:
        assert cluster.writes()
