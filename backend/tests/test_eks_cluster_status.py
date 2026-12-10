"""On AWS the cluster status and detail come from EKS, not GKE.

Live (AWS us-west-1, 2026-12-10): the Cluster Status card said the cluster could not be found, because the compute
adapter asked GKE for an EKS cluster (ClusterLocationUnknown).
"""

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.adapters.compute.kubernetes import KubernetesComputeProvider
from app.adapters.eks_control_plane import aws as eks
from app.settings_contract import ComputeMode

CFG = {"gke_cluster_name": "bioaf-bioaf-fc2f5f", "aws_region": "us-west-1"}


def _fake_eks(cluster_status="ACTIVE"):
    fake = MagicMock()
    fake.describe_cluster.return_value = {"cluster": {"name": CFG["gke_cluster_name"], "status": cluster_status}}
    fake.get_paginator.return_value.paginate.return_value = [
        {"nodegroups": ["bioaf-system", "bioaf-interactive"]},
        {"nodegroups": ["bioaf-pipelines"]},
    ]
    groups = {
        "bioaf-system": {
            "instanceTypes": ["t3.large"],
            "scalingConfig": {"minSize": 1, "maxSize": 2, "desiredSize": 1},
            "capacityType": "ON_DEMAND",
            "status": "ACTIVE",
        },
        "bioaf-interactive": {
            "instanceTypes": ["m5.2xlarge"],
            "scalingConfig": {"minSize": 0, "maxSize": 3, "desiredSize": 0},
            "capacityType": "ON_DEMAND",
            "status": "ACTIVE",
        },
        "bioaf-pipelines": {
            "instanceTypes": ["m5.xlarge"],
            "scalingConfig": {"minSize": 0, "maxSize": 10, "desiredSize": 2},
            "capacityType": "SPOT",
            "status": "DEGRADED",
        },
    }
    fake.describe_nodegroup.side_effect = lambda clusterName, nodegroupName: {
        "nodegroup": {"nodegroupName": nodegroupName, **groups[nodegroupName]}
    }
    return fake


@pytest.fixture
def provider(mode_adapter_factory, monkeypatch):
    monkeypatch.setattr(
        "app.platform.cloud_provider.backend_for", lambda seam: "eks" if seam == "cluster_auth" else "x"
    )
    p = mode_adapter_factory(KubernetesComputeProvider, mode=ComputeMode.KUBERNETES)
    p._gke.load_cluster_config = AsyncMock(return_value=CFG)
    p._gke._cluster_config = dict(CFG)
    p._get_gke_client = MagicMock(side_effect=AssertionError("GKE must not be asked about an EKS cluster"))
    return p


@pytest.mark.asyncio
async def test_the_stack_view_reads_the_eks_cluster_and_its_node_groups(provider, monkeypatch):
    fake = _fake_eks()
    monkeypatch.setattr(eks, "_client", lambda service, region: fake)
    detail = await provider.get_cluster_detail()
    assert detail.name == "bioaf-bioaf-fc2f5f" and detail.status == "RUNNING"
    pools = {p.name: p for p in detail.node_pools}
    assert set(pools) == {"bioaf-system", "bioaf-interactive", "bioaf-pipelines"}
    assert pools["bioaf-pipelines"].machine_type == "m5.xlarge"
    assert (pools["bioaf-pipelines"].min_nodes, pools["bioaf-pipelines"].max_nodes) == (0, 10)
    assert pools["bioaf-pipelines"].current_nodes == 2 and pools["bioaf-pipelines"].spot is True
    assert pools["bioaf-pipelines"].status == "ERROR"
    assert pools["bioaf-system"].status == "RUNNING" and pools["bioaf-system"].spot is False
    assert detail.node_count == 3
    fake.describe_cluster.assert_called_with(name="bioaf-bioaf-fc2f5f")


@pytest.mark.asyncio
async def test_the_compute_dashboard_status_reads_eks(provider, monkeypatch):
    monkeypatch.setattr(eks, "_client", lambda service, region: _fake_eks())
    status = await provider.get_cluster_status()
    assert status.controller_status == "running" and status.health == "healthy"
    assert status.total_nodes == 3 and len(status.node_pools) == 3


@pytest.mark.asyncio
async def test_a_cluster_that_is_updating_is_reported_as_such(provider, monkeypatch):
    monkeypatch.setattr(eks, "_client", lambda service, region: _fake_eks("UPDATING"))
    detail = await provider.get_cluster_detail()
    assert detail.status == "RECONCILING"
    status = await provider.get_cluster_status()
    assert status.health == "degraded"
