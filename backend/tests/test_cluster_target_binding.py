"""Every in-cluster component write is bound to one verified cluster (review round 2, finding 3).

The deploy and update pass (``reconcile_cluster_components``) and the launch repair (``_ensure_autoscaler_if_aws``)
derive identity, clients and manifests from one handle whose own configuration names the cluster and identities the
pass read. A handle for another cluster (a refresh between the read and the acquisition) is refused before any
write; a connection that moved during the pass caches no success; success is kept per verified cluster instance.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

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
    "cluster_autoscaler_role_arn": "arn:aws:iam::999999999999:role/bioaf/bioaf-other-cluster-autoscaler",
    "pipeline_runner_role_arn": "arn:aws:iam::999999999999:role/bioaf/bioaf-other-runner-pipeline",
    "workload_log_collector_role_arn": "arn:aws:iam::999999999999:role/bioaf/bioaf-other-workload-log-collector",
}


def _cluster_b():
    store = KubeObjects()
    api = Api(store)
    store.handle = SimpleNamespace(
        core=api, rbac=api, apps=api, api_client=object(), config=dict(B_CFG), instance="https://two"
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
    cluster.handle.instance = "https://one"
    monkeypatch.setattr(cluster.provider._gke, "client_instance", lambda: "https://two")
    await cluster.provider._ensure_autoscaler_if_aws()
    assert not cluster.provider._autoscaler_ready


async def test_launch_repair_success_is_kept_per_verified_cluster_instance(cluster, monkeypatch):
    cluster.handle.instance = "https://one"
    current = {"instance": "https://one"}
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
    current["instance"] = "https://two"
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
