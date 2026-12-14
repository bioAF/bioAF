"""AWS supplies the observations the shared status, quota and cost paths already use on GCP.

Builds on ``test_eks_cluster_status``'s fakes: an EKS cluster with system, interactive and pipeline
node groups, their Auto Scaling groups, and a Kubernetes API that answers per node-group label.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from app.adapters.eks_control_plane import aws as eks
from tests.test_eks_cluster_status import (
    ASG_DESIRED,
    _clients,
    _core,
    _fake_autoscaling,
    _fake_eks,
    provider,  # noqa: F401  (fixture)
)


def _client_error(code: str, status: int = 400):
    from botocore.exceptions import ClientError

    return ClientError({"Error": {"Code": code, "Message": "x"}, "ResponseMetadata": {"HTTPStatusCode": status}}, "Op")


# -- counting a pool's nodes for quota credit uses the provider's own node label ------------------


@pytest.mark.asyncio
async def test_an_eks_pool_counts_its_registered_nodes_by_node_group_label(provider):  # noqa: F811
    # pipelines: one Ready and one registered but not yet Ready. Both hold an instance.
    assert await provider.count_pool_nodes("bioaf-pipelines") == 2


@pytest.mark.asyncio
async def test_an_empty_eks_pool_counts_zero_and_an_unreachable_one_is_unknown(provider):  # noqa: F811
    assert await provider.count_pool_nodes("bioaf-interactive") == 0
    provider._get_k8s_core_client = lambda: _core({}, fail={"bioaf-pipelines"})
    assert await provider.count_pool_nodes("bioaf-pipelines") is None


# -- metrics on AWS: no Google lookup, and unmeasured values stay unset ---------------------------


@pytest.mark.asyncio
async def test_aws_metrics_are_unavailable_without_asking_google(provider, monkeypatch):  # noqa: F811
    monkeypatch.setattr(eks, "_client", _clients(_fake_eks(), _fake_autoscaling(ASG_DESIRED)))
    monkeypatch.setattr(
        "app.adapters.compute.kubernetes._load_gcp_credentials",
        MagicMock(side_effect=AssertionError("Google credentials must not be loaded on AWS")),
    )
    metrics = await provider.get_cluster_metrics()
    assert metrics.unavailable
    assert metrics.cost_burn_rate_hourly is None
    assert metrics.cpu_utilization_pct is None and metrics.memory_utilization_pct is None
    assert all(p.cost_rate_hourly is None for p in metrics.node_pools)


# -- inventory failures are reported, never a partial cluster -------------------------------------


@pytest.mark.asyncio
async def test_a_failed_node_group_page_fails_the_read_rather_than_hiding_a_pool(provider, monkeypatch):  # noqa: F811
    fake = _fake_eks()

    def pages(**kwargs):
        yield {"nodegroups": ["bioaf-system", "bioaf-interactive"]}
        raise _client_error("ThrottlingException")

    fake.get_paginator.return_value.paginate.side_effect = pages
    monkeypatch.setattr(eks, "_client", _clients(fake, _fake_autoscaling(ASG_DESIRED)))
    with pytest.raises(Exception):
        await provider.get_cluster_detail()


@pytest.mark.asyncio
async def test_a_denied_eks_read_is_reported_as_denied_on_the_stack_view(provider, monkeypatch, session):  # noqa: F811
    from app.platform.platform_config_service import PlatformConfigService
    from app.services import stack_deployment

    fake = _fake_eks()
    fake.describe_cluster.side_effect = _client_error("AccessDeniedException", 403)
    monkeypatch.setattr(eks, "_client", _clients(fake, _fake_autoscaling(ASG_DESIRED)))
    monkeypatch.setattr("app.adapters.registry.get_compute_adapter", lambda: provider)
    for key, value in (("compute_deployed", "true"), ("compute_stack", "kubernetes")):
        await PlatformConfigService.set(session, key, value)
    status = await stack_deployment.get_cluster_status(session)
    assert status.cluster is None
    assert status.cluster_unavailable == "provider_denied"


@pytest.mark.asyncio
async def test_the_cost_sync_keeps_todays_compute_estimates_on_aws_while_inventory_is_readable(
    provider,  # noqa: F811
    monkeypatch,
    session,
    admin_user,
):
    from decimal import Decimal
    from types import SimpleNamespace

    from sqlalchemy import select

    from app.models.cost_record import CostRecord
    from app.services import cost_service
    from app.services.billing_period import billing_period

    monkeypatch.setattr(eks, "_client", _clients(_fake_eks(), _fake_autoscaling(ASG_DESIRED)))
    assert (await provider.get_cluster_detail()).node_pools  # the EKS inventory itself reads fine
    org_id = admin_user.organization_id
    period = billing_period()
    for component, amount in (("compute", "12.50"), ("node", "3.25")):
        session.add(
            CostRecord(
                organization_id=org_id,
                record_date=period.today,
                component=component,
                cost_amount=Decimal(amount),
                metadata_json={"source": "estimated"},
            )
        )
    await session.flush()

    async def storage_metrics():
        return SimpleNamespace(total_cost_monthly_usd=30.0)

    monkeypatch.setattr(cost_service, "get_compute_adapter", lambda: provider)
    monkeypatch.setattr(
        cost_service, "get_storage_adapter", lambda: SimpleNamespace(get_storage_metrics=storage_metrics)
    )

    await cost_service.CostService._sync_from_adapters(session, org_id, period)
    await session.flush()

    rows = (
        await session.execute(
            select(CostRecord.component, CostRecord.cost_amount).where(
                CostRecord.organization_id == org_id, CostRecord.record_date == period.today
            )
        )
    ).all()
    amounts = dict(rows)
    assert amounts["compute"] == Decimal("12.50") and amounts["node"] == Decimal("3.25")
    assert amounts["storage"] > 0
