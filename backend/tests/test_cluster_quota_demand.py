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
