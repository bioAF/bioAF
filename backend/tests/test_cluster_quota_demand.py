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
