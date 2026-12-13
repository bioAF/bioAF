"""The cluster status names each pool by its exact node group/pool name (step 06).

`bioaf-pipeline-head` also contains "pipeline": a substring match reported it as the pipeline pool
whenever `bioaf-pipelines` was missing (seen live while a replacement was in progress) and depended
on listing order otherwise.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from app.adapters.models import ClusterDetail, NodePoolStatus
from tests.test_stack_api import _set_config

URL = "/api/v1/infrastructure/stack/status"


def _pool(name, machine, max_nodes):
    return NodePoolStatus(
        name=name, machine_type=machine, min_nodes=0, max_nodes=max_nodes, current_nodes=0, status="RUNNING", spot=False
    )


async def _status(client, admin_token, session, pools):
    await _set_config(session, "compute_deployed", "true")
    await _set_config(session, "compute_stack", "kubernetes")
    await session.commit()
    detail = ClusterDetail(name="bioaf-acme-c0ffee", status="RUNNING", node_count=0, node_pools=pools)
    with patch(
        "app.adapters.compute.kubernetes.KubernetesComputeProvider.get_cluster_detail",
        new_callable=AsyncMock,
        return_value=detail,
    ):
        response = await client.get(URL, headers={"Authorization": f"Bearer {admin_token}"})
    assert response.status_code == 200
    return response.json()["cluster"]


@pytest.mark.asyncio
async def test_the_pipeline_pool_is_bioaf_pipelines_whatever_the_listing_order(client, admin_token, session):
    pools = [
        _pool("bioaf-pipelines", "r5.4xlarge", 20),
        _pool("bioaf-pipeline-head", "t3.large", 5),
        _pool("bioaf-interactive", "m5.2xlarge", 5),
    ]
    cluster = await _status(client, admin_token, session, pools)
    assert (cluster["pipeline_pool"]["name"], cluster["pipeline_pool"]["machine_type"]) == (
        "bioaf-pipelines",
        "r5.4xlarge",
    )
    assert cluster["interactive_pool"]["name"] == "bioaf-interactive"


@pytest.mark.asyncio
async def test_a_missing_pipelines_pool_is_reported_unknown_not_as_the_head_pool(client, admin_token, session):
    pools = [_pool("bioaf-interactive", "m5.2xlarge", 5), _pool("bioaf-pipeline-head", "t3.large", 5)]
    cluster = await _status(client, admin_token, session, pools)
    assert cluster["pipeline_pool"]["name"] == "bioaf-pipelines"
    assert cluster["pipeline_pool"]["status"] == "UNKNOWN"
    assert cluster["pipeline_pool"]["machine_type"] == "unknown"
