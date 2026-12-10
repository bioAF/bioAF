"""A GKE pool's current count is its observed Ready nodes, not the pool's initial (seed) size.

Live (blackbird, 2026-12-10): the interactive pool read 0 while one interactive node was running, because the count
was the pool's ``initial_node_count``.
"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.adapters.compute.kubernetes import KubernetesComputeProvider
from app.settings_contract import ComputeMode


def _pool(name, initial):
    pool = MagicMock()
    pool.name = name
    pool.config.machine_type = "e2-standard-4"
    pool.autoscaling.min_node_count = 0
    pool.autoscaling.max_node_count = 5
    pool.initial_node_count = initial
    pool.config.spot = False
    pool.status = 2
    return pool


def _node(ready):
    return MagicMock(status=MagicMock(conditions=[MagicMock(type="Ready", status="True" if ready else "False")]))


def _core(ready_by_pool, fail=frozenset()):
    core = MagicMock()

    def list_node(label_selector, **kwargs):
        assert label_selector.startswith("cloud.google.com/gke-nodepool=")
        pool = label_selector.split("=", 1)[1]
        if pool in fail:
            raise RuntimeError("unreachable")
        return MagicMock(items=[_node(r) for r in ready_by_pool.get(pool, [])])

    core.list_node.side_effect = list_node
    return core


async def _detail(mode_adapter_factory, core):
    provider = mode_adapter_factory(KubernetesComputeProvider, mode=ComputeMode.KUBERNETES)
    provider._gke_cluster_path = AsyncMock(return_value="projects/p/locations/us-east1/clusters/c")
    cluster = MagicMock()
    cluster.name = "c"
    cluster.status = 2
    cluster.current_node_count = 3
    cluster.node_pools = [_pool("bioaf-interactive", 0), _pool("bioaf-pipelines", 1)]
    client = MagicMock()
    client.get_cluster.return_value = cluster
    provider._get_k8s_core_client = lambda: core
    with patch.object(KubernetesComputeProvider, "_get_gke_client", return_value=client):
        return await provider.get_cluster_detail()


@pytest.mark.asyncio
async def test_current_is_the_pools_ready_nodes(mode_adapter_factory):
    detail = await _detail(mode_adapter_factory, _core({"bioaf-interactive": [True], "bioaf-pipelines": []}))
    pools = {p.name: p for p in detail.node_pools}
    assert pools["bioaf-interactive"].current_nodes == 1
    assert pools["bioaf-pipelines"].current_nodes == 0
    assert pools["bioaf-interactive"].desired_nodes is None  # GKE autoscaling has no separate target to report


@pytest.mark.asyncio
async def test_a_pool_whose_nodes_cannot_be_read_is_unknown(mode_adapter_factory):
    detail = await _detail(mode_adapter_factory, _core({"bioaf-pipelines": [True]}, fail={"bioaf-interactive"}))
    pools = {p.name: p for p in detail.node_pools}
    assert pools["bioaf-interactive"].current_nodes is None
    assert pools["bioaf-pipelines"].current_nodes == 1
