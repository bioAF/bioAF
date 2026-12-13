"""The pipeline pool demand the quota preflight prices: the active settings, on either cloud.

GCP prices its stored rows exactly as before. AWS prices what its pool runs (or is configured to
run) in native EC2 terms, and reports no fabricated verdict: its quota reader is step 07's.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services.cluster_quota import PoolPlan
from app.services.cluster_quota_service import ClusterQuotaService
from tests.test_stack_api import _set_config


async def _rows(session, **rows):
    for key, value in rows.items():
        await _set_config(session, key, value)
    await session.flush()


@pytest.mark.asyncio
async def test_gcp_demand_is_its_stored_rows(session):
    await _rows(
        session, k8s_pipeline_machine_type="n2-highmem-32", k8s_pipeline_max_nodes="4", k8s_pipeline_disk_type="pd-ssd"
    )
    plan = await ClusterQuotaService.pipeline_pool_demand(session)
    assert plan == PoolPlan(
        machine_type="n2-highmem-32", max_nodes=4, disk_size_gb=100, disk_type="pd-ssd", use_spot=True
    )


@pytest.mark.asyncio
async def test_aws_demand_is_what_the_pool_runs_not_its_seeded_gce_rows(session):
    await _rows(
        session,
        cloud_provider="aws",
        compute_deployed="true",
        k8s_pipeline_machine_type="n2-highmem-16",
        k8s_pipeline_max_nodes="7",
        k8s_pipeline_disk_type="pd-standard",
    )
    plan = await ClusterQuotaService.pipeline_pool_demand(session)
    assert (plan.machine_type, plan.max_nodes, plan.disk_size_gb) == ("r5.4xlarge", 20, 100)
    # The existing group's disk type is not known yet: the demand says so rather than guessing.
    assert plan.disk_type == "unknown"


@pytest.mark.asyncio
async def test_aws_proposed_demand_is_in_native_terms(session):
    await _rows(session, cloud_provider="aws", compute_deployed="true")
    plan = await ClusterQuotaService.pipeline_pool_demand(
        session, proposed={"k8s_pipeline_machine_type": "n2-highmem-32", "k8s_pipeline_disk_type": "gp3"}
    )
    assert (plan.machine_type, plan.disk_type) == ("r5.8xlarge", "gp3")


@pytest.mark.asyncio
async def test_aws_preflight_is_unverified_and_never_reads_a_gce_quota(session):
    await _rows(session, cloud_provider="aws", compute_deployed="true")
    adapter = MagicMock()
    adapter.get_regional_quotas = AsyncMock(return_value=None)
    adapter.count_pool_nodes = AsyncMock(return_value=None)
    with patch("app.services.cluster_quota_service.get_compute_adapter", return_value=adapter):
        verdict = await ClusterQuotaService.evaluate_pipeline_pool(session, proposed={"k8s_pipeline_max_nodes": 50})
    assert verdict.status == "unverified"


# -- the GCP reference: existing-pool credit from the live node count and the current shape --------


def _gcp_quota_adapter(quotas, node_count):
    from app.adapters.models import QuotaMetric

    adapter = MagicMock()
    adapter.get_regional_quotas = AsyncMock(
        return_value=None
        if quotas is None
        else {name: QuotaMetric(metric=name, usage=usage, limit=limit) for name, (usage, limit) in quotas.items()}
    )
    adapter.count_pool_nodes = AsyncMock(return_value=node_count)
    return adapter


# A region whose disk quota the running pool itself mostly holds: 8 nodes x 500 GB of 4090 GB in use.
_HELD = {"DISKS_TOTAL_GB": (4090.0, 4096.0), "CPUS": (135.0, 200.0), "N2_CPUS": (128.0, 200.0)}


async def _gcp_pool(session, max_nodes="8"):
    await _rows(
        session,
        compute_deployed="true",
        k8s_pipeline_machine_type="n2-highmem-16",
        k8s_pipeline_max_nodes=max_nodes,
        k8s_pipeline_disk_size_gb="500",
        k8s_pipeline_disk_type="pd-standard",
    )


@pytest.mark.asyncio
async def test_gcp_nets_the_running_pool_out_of_its_own_headroom(session):
    await _gcp_pool(session)
    with patch("app.services.cluster_quota_service.get_compute_adapter", return_value=_gcp_quota_adapter(_HELD, 8)):
        verdict = await ClusterQuotaService.evaluate_pipeline_pool(session)
    assert verdict.status == "ok"


@pytest.mark.asyncio
@pytest.mark.parametrize("node_count", [None, 0])
async def test_gcp_gives_no_credit_for_an_unknown_or_empty_pool(session, node_count):
    await _gcp_pool(session)
    with patch(
        "app.services.cluster_quota_service.get_compute_adapter",
        return_value=_gcp_quota_adapter(_HELD, node_count),
    ):
        verdict = await ClusterQuotaService.evaluate_pipeline_pool(session)
    # 6 GB free cannot hold one 500 GB node once the pool's own disks are not netted out.
    assert verdict.status == "block"
    assert verdict.binding_metric == "DISKS_TOTAL_GB"


@pytest.mark.asyncio
async def test_gcp_credits_the_current_shape_not_the_proposed_one(session):
    await _gcp_pool(session)
    with patch("app.services.cluster_quota_service.get_compute_adapter", return_value=_gcp_quota_adapter(_HELD, 8)):
        verdict = await ClusterQuotaService.evaluate_pipeline_pool(
            session, proposed={"k8s_pipeline_disk_size_gb": 1000}
        )
    # Credit is 8 x 500 GB (what runs): 4006 GB free fits four 1000 GB nodes, not eight.
    assert verdict.status == "warn"
    assert verdict.achievable_nodes == 4


@pytest.mark.asyncio
async def test_an_unreadable_quota_never_asks_for_the_node_count(session):
    await _gcp_pool(session)
    adapter = _gcp_quota_adapter(None, 8)
    with patch("app.services.cluster_quota_service.get_compute_adapter", return_value=adapter):
        verdict = await ClusterQuotaService.evaluate_pipeline_pool(session)
    assert verdict.status == "unverified"
    adapter.count_pool_nodes.assert_not_called()


# -- AWS: the same service path prices native EC2/EBS demand and credits what the pool actually holds ---


def _aws_quota_adapter(spot_usage, spot_held, spot_limit=64.0):
    from app.adapters.models import QuotaMetric

    adapter = MagicMock()
    adapter.get_regional_quotas = AsyncMock(
        return_value={
            "L-34B43A08": QuotaMetric(metric="L-34B43A08", usage=spot_usage, limit=spot_limit, pool_usage=spot_held),
            "L-7A658B76": QuotaMetric(metric="L-7A658B76", usage=200.0, limit=51200.0, pool_usage=200.0),
        }
    )
    adapter.count_pool_nodes = AsyncMock(side_effect=AssertionError("AWS credit is the pool's actual resources"))
    return adapter


@pytest.mark.asyncio
@pytest.mark.parametrize(("held", "nodes"), [(16.0, 2), (0.0, 1)])
async def test_aws_credits_the_pools_attributed_consumption_by_quota_key(session, held, nodes):
    await _rows(session, cloud_provider="aws", compute_deployed="true", k8s_pipeline_disk_type="gp3")
    adapter = _aws_quota_adapter(spot_usage=48.0, spot_held=held)
    with patch("app.services.cluster_quota_service.get_compute_adapter", return_value=adapter):
        verdict = await ClusterQuotaService.evaluate_pipeline_pool(session, proposed={"k8s_pipeline_max_nodes": 5})
    assert (verdict.status, verdict.achievable_nodes, verdict.binding_metric) == ("warn", nodes, "L-34B43A08")
    assert adapter.get_regional_quotas.call_args.kwargs.get("pool") == "bioaf-pipelines"


@pytest.mark.asyncio
async def test_aws_blocks_through_the_same_service_path_when_one_node_cannot_fit(session):
    await _rows(session, cloud_provider="aws", compute_deployed="true", k8s_pipeline_disk_type="gp3")
    adapter = _aws_quota_adapter(spot_usage=0.0, spot_held=0.0, spot_limit=8.0)
    with patch("app.services.cluster_quota_service.get_compute_adapter", return_value=adapter):
        verdict = await ClusterQuotaService.evaluate_pipeline_pool(session)
    assert verdict.status == "block" and verdict.binding_metric == "L-34B43A08"


@pytest.mark.asyncio
async def test_an_aws_legacy_pool_with_an_unknown_disk_type_leaves_storage_unchecked(session):
    await _rows(session, cloud_provider="aws", compute_deployed="true")
    adapter = _aws_quota_adapter(spot_usage=0.0, spot_held=0.0, spot_limit=1024.0)
    with patch("app.services.cluster_quota_service.get_compute_adapter", return_value=adapter):
        verdict = await ClusterQuotaService.evaluate_pipeline_pool(session)
    assert verdict.status == "unverified" and verdict.achievable_nodes == 64
    assert any("EBS" in name for name in verdict.unverified_metrics)


@pytest.mark.asyncio
async def test_a_node_count_that_raises_leaves_the_verdict_unverified_never_blocked(session):
    await _gcp_pool(session)
    adapter = _gcp_quota_adapter(_HELD, 8)
    adapter.count_pool_nodes = AsyncMock(side_effect=RuntimeError("cluster unreachable"))
    with patch("app.services.cluster_quota_service.get_compute_adapter", return_value=adapter):
        verdict = await ClusterQuotaService.evaluate_pipeline_pool(session)
    assert verdict.status == "unverified"


# -- a legacy AWS pool's disk type, read (never written) from its own launch configuration ---------------

_LEGACY_ARN = "arn:aws:eks:us-west-1:043671579834:cluster/bioaf-acme-c0ffee"


def _legacy_eks(monkeypatch, *, asgs=("eks-pipelines-asg",), volume_type="gp2", created="2026-12-01T10:00:00Z"):
    from app.adapters.eks_control_plane import aws as eks

    class _Eks:
        def describe_cluster(self, name):
            return {"cluster": {"name": name, "arn": _LEGACY_ARN, "createdAt": created}}

        def describe_nodegroup(self, clusterName, nodegroupName):
            return {"nodegroup": {"resources": {"autoScalingGroups": [{"name": n} for n in asgs]}}}

    class _AutoScaling:
        def describe_auto_scaling_groups(self, AutoScalingGroupNames):
            return {"AutoScalingGroups": [{"LaunchTemplate": {"LaunchTemplateId": "lt-1", "Version": "1"}}]}

    class _Ec2:
        def describe_launch_template_versions(self, LaunchTemplateId, Versions):
            ebs = {"VolumeSize": 100, "VolumeType": volume_type}
            return {
                "LaunchTemplateVersions": [
                    {"LaunchTemplateData": {"BlockDeviceMappings": [{"DeviceName": "/dev/xvda", "Ebs": ebs}]}}
                ]
            }

    fakes = {"eks": _Eks(), "autoscaling": _AutoScaling(), "ec2": _Ec2()}
    monkeypatch.setattr(eks, "_client", lambda service, region: fakes[service])


async def _legacy_aws_pool(session):
    await _rows(
        session,
        cloud_provider="aws",
        compute_deployed="true",
        gke_cluster_name="bioaf-acme-c0ffee",
        aws_region="us-west-1",
        aws_account_id="043671579834",
        aws_eks_endpoint_snapshot='{"cluster_arn": "%s", "created_at": "2026-12-01T10:00:00+00:00"}' % _LEGACY_ARN,
    )


def _storage_quotas_adapter():
    from app.adapters.models import QuotaMetric

    adapter = MagicMock()
    adapter.get_regional_quotas = AsyncMock(
        return_value={
            code: QuotaMetric(metric=code, usage=0.0, limit=51200.0 if code != "L-34B43A08" else 1024.0, pool_usage=0.0)
            for code in ("L-34B43A08", "L-7A658B76", "L-D18FCD1D")
        }
    )
    return adapter


@pytest.mark.asyncio
async def test_a_legacy_aws_pools_disk_type_is_read_from_its_launch_configuration(session, monkeypatch):
    await _legacy_aws_pool(session)
    _legacy_eks(monkeypatch, volume_type="gp2")
    with patch("app.services.cluster_quota_service.get_compute_adapter", return_value=_storage_quotas_adapter()):
        verdict = await ClusterQuotaService.evaluate_pipeline_pool(session)
    assert verdict.status == "ok" and not verdict.unverified_metrics
    # Read-only: the settings still record the type as unresolved.
    from app.services import cluster_settings

    assert "k8s_pipeline_disk_type" in (await cluster_settings.active(session)).unresolved


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "eks_state",
    [
        {"asgs": ("eks-a", "eks-b")},  # two launch configurations: ambiguous
        {"volume_type": None},  # neither template nor AMI names it
        {"volume_type": "io2"},  # not a pool disk choice
        {"created": "2026-12-09T08:00:00Z"},  # a replaced cluster under the same name
    ],
)
async def test_a_legacy_disk_type_that_cannot_be_read_unambiguously_stays_unchecked(session, monkeypatch, eks_state):
    await _legacy_aws_pool(session)
    _legacy_eks(monkeypatch, **eks_state)
    with patch("app.services.cluster_quota_service.get_compute_adapter", return_value=_storage_quotas_adapter()):
        verdict = await ClusterQuotaService.evaluate_pipeline_pool(session)
    assert verdict.status == "unverified"


@pytest.mark.asyncio
async def test_a_proposed_disk_type_is_priced_without_reading_the_legacy_one(session, monkeypatch):
    from app.adapters.eks_control_plane import aws as eks

    await _legacy_aws_pool(session)
    monkeypatch.setattr(eks, "_client", MagicMock(side_effect=AssertionError("no read needed")))
    with patch("app.services.cluster_quota_service.get_compute_adapter", return_value=_storage_quotas_adapter()):
        verdict = await ClusterQuotaService.evaluate_pipeline_pool(session, proposed={"k8s_pipeline_disk_type": "gp3"})
    assert verdict.status == "ok"
