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
        "nodegroup": {
            "nodegroupName": nodegroupName,
            "resources": {"autoScalingGroups": [{"name": f"eks-{nodegroupName}-asg"}]},
            **groups[nodegroupName],
        }
    }
    return fake


def _fake_autoscaling(desired: dict, fail: bool = False):
    """The Auto Scaling groups behind the node groups; the Cluster Autoscaler sets their desired capacity."""
    fake = MagicMock()

    def describe(AutoScalingGroupNames):
        if fail:
            raise RuntimeError("throttled")
        return {
            "AutoScalingGroups": [
                {"AutoScalingGroupName": n, "DesiredCapacity": desired[n]}
                for n in AutoScalingGroupNames
                if n in desired
            ]
        }

    fake.describe_auto_scaling_groups.side_effect = describe
    return fake


def _clients(eks_fake, asg_fake):
    return lambda service, region: {"eks": eks_fake, "autoscaling": asg_fake}[service]


# The node groups' own desiredSize is what Terraform set; the autoscaler moves the ASGs.
ASG_DESIRED = {"eks-bioaf-system-asg": 1, "eks-bioaf-interactive-asg": 1, "eks-bioaf-pipelines-asg": 2}


def _node(ready: bool):
    condition = MagicMock(type="Ready", status="True" if ready else "False")
    return MagicMock(status=MagicMock(conditions=[condition]))


def _core(ready_by_group: dict, fail: set = frozenset()):
    """A CoreV1Api whose list_node answers per node group label (Ready flags), or fails for groups in ``fail``."""
    core = MagicMock()

    def list_node(label_selector, **kwargs):
        group = label_selector.split("=", 1)[1]
        assert label_selector.startswith("eks.amazonaws.com/nodegroup=")
        if group in fail:
            raise RuntimeError("unreachable")
        return MagicMock(items=[_node(r) for r in ready_by_group.get(group, [])])

    core.list_node.side_effect = list_node
    return core


@pytest.fixture
def provider(mode_adapter_factory, monkeypatch):
    monkeypatch.setattr(
        "app.platform.cloud_provider.backend_for", lambda seam: "eks" if seam == "cluster_auth" else "x"
    )
    p = mode_adapter_factory(KubernetesComputeProvider, mode=ComputeMode.KUBERNETES)
    p._gke.load_cluster_config = AsyncMock(return_value=CFG)
    p._gke._cluster_config = dict(CFG)
    p._get_gke_client = MagicMock(side_effect=AssertionError("GKE must not be asked about an EKS cluster"))
    # Observed: system 1 Ready; interactive none; pipelines 1 Ready + 1 not Ready (desired 2).
    p._get_k8s_core_client = lambda: _core({"bioaf-system": [True], "bioaf-pipelines": [True, False]})
    return p


@pytest.mark.asyncio
async def test_the_stack_view_reads_the_eks_cluster_and_its_node_groups(provider, monkeypatch):
    fake = _fake_eks()
    monkeypatch.setattr(eks, "_client", _clients(fake, _fake_autoscaling(ASG_DESIRED)))
    detail = await provider.get_cluster_detail()
    assert detail.name == "bioaf-bioaf-fc2f5f" and detail.status == "RUNNING"
    pools = {p.name: p for p in detail.node_pools}
    assert set(pools) == {"bioaf-system", "bioaf-interactive", "bioaf-pipelines"}
    assert pools["bioaf-pipelines"].machine_type == "m5.xlarge"
    assert (pools["bioaf-pipelines"].min_nodes, pools["bioaf-pipelines"].max_nodes) == (0, 10)
    # Review 9: current is the observed Ready nodes; the group's desired size is reported separately.
    assert pools["bioaf-pipelines"].current_nodes == 1 and pools["bioaf-pipelines"].desired_nodes == 2
    assert pools["bioaf-pipelines"].spot is True and pools["bioaf-pipelines"].status == "ERROR"
    assert pools["bioaf-system"].status == "RUNNING" and pools["bioaf-system"].spot is False
    assert pools["bioaf-interactive"].current_nodes == 0
    # Live AWS (2026-12-10): the autoscaler wanted an interactive node (ASG desired 1) while the node group's own
    # desiredSize stayed 0. Desired comes from the Auto Scaling group.
    assert pools["bioaf-interactive"].desired_nodes == 1
    assert detail.node_count == 2
    fake.describe_cluster.assert_called_with(name="bioaf-bioaf-fc2f5f")


@pytest.mark.asyncio
async def test_the_compute_dashboard_status_reads_eks(provider, monkeypatch):
    monkeypatch.setattr(eks, "_client", _clients(_fake_eks(), _fake_autoscaling(ASG_DESIRED)))
    status = await provider.get_cluster_status()
    assert status.controller_status == "running" and status.health == "healthy"
    assert status.total_nodes == 2 and status.active_nodes == 2 and len(status.node_pools) == 3


@pytest.mark.asyncio
async def test_a_cluster_that_is_updating_is_reported_as_such(provider, monkeypatch):
    monkeypatch.setattr(eks, "_client", _clients(_fake_eks("UPDATING"), _fake_autoscaling(ASG_DESIRED)))
    detail = await provider.get_cluster_detail()
    assert detail.status == "RECONCILING"
    status = await provider.get_cluster_status()
    assert status.health == "degraded"


@pytest.mark.asyncio
async def test_a_pool_whose_nodes_cannot_be_read_is_unknown_not_its_desired_size(provider, monkeypatch):
    monkeypatch.setattr(eks, "_client", _clients(_fake_eks(), _fake_autoscaling(ASG_DESIRED)))
    provider._get_k8s_core_client = lambda: _core({"bioaf-system": [True]}, fail={"bioaf-pipelines"})
    detail = await provider.get_cluster_detail()
    pools = {p.name: p for p in detail.node_pools}
    assert pools["bioaf-pipelines"].current_nodes is None and pools["bioaf-pipelines"].desired_nodes == 2
    assert pools["bioaf-system"].current_nodes == 1
    assert detail.node_count is None
    status = await provider.get_cluster_status()
    assert status.total_nodes is None and status.active_nodes is None


@pytest.mark.asyncio
async def test_the_stack_view_carries_unknown_and_desired_through(provider, monkeypatch, session):
    from app.services import stack_deployment

    monkeypatch.setattr(eks, "_client", _clients(_fake_eks(), _fake_autoscaling(ASG_DESIRED)))
    provider._get_k8s_core_client = lambda: _core({}, fail={"bioaf-pipelines", "bioaf-interactive", "bioaf-system"})
    monkeypatch.setattr("app.adapters.registry.get_compute_adapter", lambda: provider)
    for key, value in (("compute_deployed", "true"), ("compute_stack", "kubernetes")):
        from app.platform.platform_config_service import PlatformConfigService

        await PlatformConfigService.set(session, key, value)
    status = await stack_deployment.get_cluster_status(session)
    assert status.cluster is not None
    assert status.cluster.pipeline_pool.current_nodes is None
    assert status.cluster.pipeline_pool.desired_nodes == 2
    assert status.cluster.node_count is None


@pytest.mark.asyncio
async def test_desired_size_is_unknown_when_the_auto_scaling_groups_cannot_be_read(provider, monkeypatch):
    monkeypatch.setattr(eks, "_client", _clients(_fake_eks(), _fake_autoscaling(ASG_DESIRED, fail=True)))
    detail = await provider.get_cluster_detail()
    assert all(p.desired_nodes is None for p in detail.node_pools)
    assert {p.name: p.current_nodes for p in detail.node_pools}["bioaf-system"] == 1
