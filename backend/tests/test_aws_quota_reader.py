"""The AWS quota reader against SDK-shaped fakes (every request validated against botocore's model).

Limits are the account's applied Service Quotas values (EBS converted from TiB to GiB once); usage follows
each quota's advertised CloudWatch metric or a bounded inventory of the whole region; credit is what the
identity-verified pipeline node group actually holds and the usage sample already includes. A dimension that
cannot be measured completely is absent from the result, never zero usage.
"""

from __future__ import annotations

from datetime import timedelta

import pytest

from app.adapters.compute import aws_quota, ec2_quota
from tests.support.fake_aws_quota import (
    ACCOUNT,
    CONFIG,
    NOW,
    Scenario,
    client_error,
    clients,
    instance,
    volume,
)

OD, SPOT, GP3, GP2 = (
    ec2_quota.ON_DEMAND_STANDARD_VCPU,
    ec2_quota.SPOT_STANDARD_VCPU,
    ec2_quota.GP3_STORAGE,
    ec2_quota.GP2_STORAGE,
)


@pytest.fixture(autouse=True)
def _fresh_limit_cache():
    aws_quota.limit_cache.clear(())
    yield
    aws_quota.limit_cache.clear(())


def _read(scenario: Scenario, pool: str | None = "bioaf-pipelines", config=None):
    return aws_quota.collect(clients(scenario), config or CONFIG, pool=pool, now=NOW)


# -- 3b: applied limits -------------------------------------------------------------------------------


def test_limits_are_the_applied_values_with_ebs_storage_converted_from_tib_to_gib():
    result = _read(Scenario())
    assert result[OD].limit == 256.0 and result[SPOT].limit == 128.0
    assert result[GP3].limit == 50 * 1024.0 and result[GP2].limit == 50 * 1024.0
    assert result[GP3].unit == "GiB" and result[SPOT].unit == "vCPU"


def test_a_quota_with_no_applied_value_is_unchecked_and_no_default_is_substituted():
    scenario = Scenario()
    del scenario.quotas[GP3]
    result = _read(scenario)
    assert GP3 not in result
    assert {OD, SPOT, GP2} <= set(result)


@pytest.mark.parametrize(
    "quota", [{"Value": None}, {"ErrorReason": {"ErrorCode": "DEPENDENCY_ACCESS_DENIED_ERROR"}}, {}]
)
def test_an_unusable_limit_response_leaves_that_dimension_unchecked(quota):
    scenario = Scenario()
    scenario.quotas[SPOT] = quota
    assert SPOT not in _read(scenario)


def test_a_denied_limit_read_leaves_every_dimension_unchecked_and_names_the_permission(caplog):
    scenario = Scenario()
    scenario.failures["service-quotas.get_service_quota"] = client_error("AccessDeniedException", 403)
    aws_quota._logged.clear()
    with caplog.at_level("WARNING", logger="bioaf.adapters.compute.aws_quota"):
        assert _read(scenario) == {}
    assert "servicequotas:GetServiceQuota" in caplog.text
    assert ACCOUNT not in caplog.text


def test_limits_are_cached_per_account_and_region_within_their_ttl():
    scenario = Scenario()
    _read(scenario)
    first = scenario.calls.count("service-quotas.get_service_quota")
    _read(scenario)
    assert scenario.calls.count("service-quotas.get_service_quota") == first == 4


# -- 3c: usage -----------------------------------------------------------------------------------------


def test_vcpu_usage_follows_the_quotas_advertised_metric():
    result = _read(Scenario())
    assert (result[SPOT].usage, result[SPOT].source) == (48.0, "metric")
    assert result[OD].usage == 10.0
    assert result[SPOT].sampled_at == NOW - timedelta(minutes=2)


@pytest.mark.parametrize("samples", [[], [(NOW - timedelta(minutes=20), 48.0)]])
def test_an_empty_or_stale_metric_is_not_zero_usage_and_falls_back_to_the_inventory(samples):
    scenario = Scenario(instances=[instance("i-unrelated", "c5.xlarge", spot=True)])
    scenario.samples["Standard/Spot"] = samples
    result = _read(scenario)
    assert result[SPOT].source == "inventory" and result[SPOT].usage == 4.0


def test_without_metric_or_inventory_the_dimension_is_unchecked():
    scenario = Scenario()
    scenario.samples["Standard/Spot"] = []
    scenario.failures["ec2.describe_instances"] = client_error("UnauthorizedOperation", 403)
    result = _read(scenario)
    assert SPOT not in result and OD in result


def test_a_partial_metric_response_without_more_pages_is_not_usage():
    scenario = Scenario(metric_status="PartialData")
    scenario.failures["ec2.describe_instances"] = client_error("RequestLimitExceeded")
    result = _read(scenario)
    assert SPOT not in result and OD not in result


def test_a_metric_that_does_not_count_vcpu_is_not_used_for_a_vcpu_quota():
    scenario = Scenario(instances=[instance("i-1", "m5.2xlarge")])
    scenario.quotas[OD]["UsageMetric"]["MetricDimensions"]["Resource"] = "Count"
    result = _read(scenario)
    assert result[OD].source == "inventory" and result[OD].usage == 8.0


def test_the_inventory_counts_the_whole_region_including_pending_spot_and_unused_reservations():
    scenario = Scenario(
        instances=[
            instance("i-od", "m5.2xlarge"),
            instance("i-od-pending", "t3.large", state="pending"),
            instance("i-spot", "r5.4xlarge", spot=True),
            instance("i-gpu", "g5.xlarge"),  # its own quota, not Standard
        ],
        reservations=[{"InstanceType": "c5.xlarge", "AvailableInstanceCount": 2, "State": "active"}],
        spot_requests=[
            {"State": "open", "LaunchSpecification": {"InstanceType": "r5.2xlarge"}},
            {"State": "active", "LaunchSpecification": {"InstanceType": "r5.4xlarge"}, "InstanceId": "i-spot"},
        ],
    )
    for cls in ("Standard/OnDemand", "Standard/Spot"):
        scenario.samples[cls] = []
    result = _read(scenario)
    # On-Demand: 8 + 2 running/pending plus two unused c5.xlarge reservation slots (4 each).
    assert result[OD].usage == 8 + 2 + 2 * 4
    # Spot: the running instance once (its fulfilled request is not counted again) plus the open request.
    assert result[SPOT].usage == 16 + 8


def test_an_instance_of_an_unknown_family_leaves_the_vcpu_inventory_unchecked():
    scenario = Scenario(instances=[instance("i-new", "q9.xlarge")])
    scenario.samples["Standard/Spot"] = []
    assert SPOT not in _read(scenario)


def test_ebs_usage_is_every_provisioned_volume_of_its_type_attached_or_not():
    scenario = Scenario(
        volumes=[
            volume("vol-a", "gp3", 100),
            volume("vol-unattached", "gp3", 500, state="available"),
            volume("vol-gone", "gp3", 900, state="deleted"),
            volume("vol-b", "gp2", 20),
        ]
    )
    result = _read(scenario)
    assert (result[GP3].usage, result[GP3].source) == (600.0, "inventory")
    assert result[GP2].usage == 20.0


def test_a_listing_past_its_page_bound_leaves_the_dimension_unchecked():
    scenario = Scenario(volumes=[volume(f"vol-{n}", "gp3", 10) for n in range(30)], page_size=1)
    result = aws_quota.collect(
        clients(scenario),
        CONFIG,
        pool="bioaf-pipelines",
        now=NOW,
        budgets=aws_quota.AwsQuotaBudgets(max_pages=5),
    )
    assert GP3 not in result and GP2 not in result
    assert SPOT in result


# -- 3d: what the pipeline pool itself holds -------------------------------------------------------------


def _pool_scenario(**overrides) -> Scenario:
    """A rolling replacement: a new Spot r5.4xlarge beside an old On-Demand m5.2xlarge, each with its root
    volume (gp3 new, gp2 old), plus a data volume kept on termination."""
    scenario = Scenario(
        instances=[
            instance("i-new", "r5.4xlarge", spot=True, volumes=[("vol-new", True)]),
            instance("i-old", "m5.2xlarge", volumes=[("vol-old", True), ("vol-kept", False)]),
            instance("i-other", "r5.4xlarge", spot=True),
        ],
        volumes=[
            volume("vol-new", "gp3", 200),
            volume("vol-old", "gp2", 100),
            volume("vol-kept", "gp3", 300),
            volume("vol-unrelated", "gp3", 50, state="available"),
        ],
        asg_instances={"eks-pipelines-asg": ["i-new", "i-old"]},
    )
    for key, value in overrides.items():
        setattr(scenario, key, value)
    return scenario


def test_credit_attributes_each_pool_resource_by_its_actual_class_and_type():
    result = _read(_pool_scenario())
    assert result[SPOT].pool_usage == 16.0  # the new Spot node only
    assert result[OD].pool_usage == 8.0  # the old On-Demand node, in its own bucket
    assert result[GP3].pool_usage == 200.0  # the kept data volume is not reclaimable
    assert result[GP2].pool_usage == 100.0
    assert result[GP3].usage == 550.0  # unrelated and unattached volumes still count as usage


def test_a_metric_sample_credits_only_running_nodes_launched_before_it():
    scenario = _pool_scenario()
    scenario.instances[0]["LaunchTime"] = NOW - timedelta(minutes=2, seconds=30)  # 30 s before the sample
    scenario.instances[1]["State"] = {"Name": "pending"}
    result = _read(scenario)
    assert result[SPOT].pool_usage == 0.0 and result[OD].pool_usage == 0.0


def test_a_verifiably_absent_node_group_holds_nothing():
    """A failed replacement left the group absent: the region's usage stands, with no credit."""
    result = _read(_pool_scenario(nodegroup=None))
    assert result[SPOT].pool_usage == 0.0 and result[GP3].pool_usage == 0.0
    assert result[SPOT].usage == 48.0


def test_a_scaled_to_zero_pool_has_zero_credit_not_unknown():
    result = _read(Scenario())
    assert all(m.pool_usage == 0.0 for m in result.values())


@pytest.mark.parametrize(
    "failure", ["autoscaling.describe_auto_scaling_groups", "ec2.describe_instance_types", "eks.describe_nodegroup"]
)
def test_an_unreadable_pool_withholds_every_dimension(failure):
    scenario = _pool_scenario()
    scenario.failures[failure] = client_error("ThrottlingException")
    with pytest.raises(Exception):
        _read(scenario)


def test_an_auto_scaling_group_missing_from_the_response_is_not_an_empty_pool():
    scenario = _pool_scenario(asg_instances={})
    with pytest.raises(aws_quota.QuotaReadIncomplete):
        _read(scenario)


def test_credit_larger_than_the_sample_is_inconsistent_and_leaves_the_dimension_unchecked():
    scenario = _pool_scenario()
    scenario.samples["Standard/Spot"] = [(NOW - timedelta(minutes=2), 4.0)]
    result = _read(scenario)
    assert SPOT not in result and OD in result


# -- identity ---------------------------------------------------------------------------------------------


def test_a_replaced_cluster_is_never_credited_and_clears_cached_limits():
    _read(Scenario())
    assert aws_quota.limit_cache.entries
    scenario = _pool_scenario(live_created="2026-12-12T09:00:00+00:00")
    with pytest.raises(aws_quota.QuotaReadIncomplete, match="identity_cluster_replaced"):
        _read(scenario)
    assert not aws_quota.limit_cache.entries


def test_credentials_for_another_account_read_nothing():
    scenario = Scenario(caller_account="111111111111")
    with pytest.raises(aws_quota.QuotaReadIncomplete, match="account_mismatch"):
        _read(scenario)
    assert scenario.calls == ["sts.get_caller_identity"]


def test_without_a_pool_nothing_is_attributed():
    result = _read(Scenario(), pool=None)
    assert all(m.pool_usage is None for m in result.values())


# -- the compute adapter's AWS path: credentials, bounds, coalescing, no Google ---------------------------


@pytest.fixture
def eks_adapter(mode_adapter_factory, monkeypatch):
    from tests.support.fake_aws_quota import eks_adapter as build

    return build(mode_adapter_factory, monkeypatch, Scenario())


@pytest.mark.asyncio
async def test_the_adapter_reads_aws_quotas_through_step_05_credentials_without_google(eks_adapter):
    quotas = await eks_adapter.get_regional_quotas(pool="bioaf-pipelines")
    assert set(quotas) == {OD, SPOT, GP3, GP2}
    assert all(q.pool_usage == 0.0 for q in quotas.values())


@pytest.mark.asyncio
async def test_a_failed_credential_acquisition_is_unknown(eks_adapter, monkeypatch):
    from unittest.mock import AsyncMock

    from app.adapters.credentials.aws import AwsCredentialsProvider
    from app.adapters.credentials.base import CredentialAcquisitionError, CredentialFailureCategory

    monkeypatch.setattr(
        AwsCredentialsProvider,
        "acquire",
        AsyncMock(side_effect=CredentialAcquisitionError(CredentialFailureCategory.TIMEOUT)),
    )
    assert await eks_adapter.get_regional_quotas(pool="bioaf-pipelines") is None


@pytest.mark.asyncio
async def test_an_unverified_deployment_is_unknown_on_the_adapter(eks_adapter):
    eks_adapter.scenario.live_created = "2026-12-12T09:00:00+00:00"
    assert await eks_adapter.get_regional_quotas(pool="bioaf-pipelines") is None


@pytest.mark.asyncio
async def test_simulated_mode_reads_nothing(mode_adapter_factory, monkeypatch):
    from app.adapters.compute.kubernetes import KubernetesComputeProvider
    from app.settings_contract import ComputeMode

    monkeypatch.setattr(
        "app.platform.cloud_provider.backend_for", lambda seam: "eks" if seam == "cluster_auth" else "x"
    )
    provider = mode_adapter_factory(KubernetesComputeProvider, mode=ComputeMode.LOCAL)
    assert await provider.get_regional_quotas(pool="bioaf-pipelines") is None


def _blocking_collect(release, entered):
    import threading

    lock = threading.Lock()
    state = {"inside": 0, "peak": 0, "runs": 0}

    def collect(*args, **kwargs):
        with lock:
            state["inside"] += 1
            state["runs"] += 1
            state["peak"] = max(state["peak"], state["inside"])
        entered.release()
        release.wait(5)
        with lock:
            state["inside"] -= 1
        return {}

    return collect, state


@pytest.mark.asyncio
async def test_a_slow_read_is_bounded_and_repeated_polls_join_it_instead_of_adding_threads(eks_adapter, monkeypatch):
    import asyncio
    import threading

    release, entered = threading.Event(), threading.Semaphore(0)
    collect, state = _blocking_collect(release, entered)
    monkeypatch.setattr(aws_quota, "collect", collect)
    monkeypatch.setattr(aws_quota, "DEFAULT_BUDGETS", aws_quota.AwsQuotaBudgets(overall_seconds=0.3))
    loop = asyncio.get_running_loop()
    started = loop.time()
    results = await asyncio.gather(*(eks_adapter.get_regional_quotas(pool="bioaf-pipelines") for _ in range(5)))
    assert results == [None] * 5
    assert loop.time() - started < 2.0
    # Five polls, one blocking read still owned and running.
    assert state["runs"] == 1 and aws_quota.reads.in_flight() == 1
    release.set()
    for _ in range(50):
        if aws_quota.reads.in_flight() == 0:
            break
        await asyncio.sleep(0.05)
    assert aws_quota.reads.in_flight() == 0


@pytest.mark.asyncio
async def test_no_more_than_two_reads_run_at_once_and_a_timed_out_read_keeps_its_slot(eks_adapter, monkeypatch):
    import asyncio
    import threading

    release, entered = threading.Event(), threading.Semaphore(0)
    collect, state = _blocking_collect(release, entered)
    monkeypatch.setattr(aws_quota, "collect", collect)
    monkeypatch.setattr(aws_quota, "DEFAULT_BUDGETS", aws_quota.AwsQuotaBudgets(overall_seconds=0.3))
    # Distinct requests (different pools) are not coalesced: they compete for the two slots.
    results = await asyncio.gather(*(eks_adapter.get_regional_quotas(pool=f"pool-{n}") for n in range(4)))
    assert results == [None] * 4
    assert state["peak"] <= 2
    # The two that timed out still hold their slots, so a new read cannot start a third thread.
    assert await eks_adapter.get_regional_quotas(pool="pool-late") is None
    assert state["peak"] <= 2
    release.set()
    for _ in range(100):
        if aws_quota.reads.in_flight() == 0:
            break
        await asyncio.sleep(0.05)
    assert aws_quota.reads.in_flight() == 0


@pytest.mark.asyncio
async def test_stale_google_settings_on_an_aws_installation_are_never_used(eks_adapter):
    from unittest.mock import patch

    eks_adapter._cluster_config.update(
        {"gcp_project_id": "old-project", "gcp_region": "us-central1", "gcp_service_account_key": "{}"}
    )
    with patch("google.cloud.compute_v1.RegionsClient", side_effect=AssertionError("no Compute API on AWS")):
        quotas = await eks_adapter.get_regional_quotas(pool="bioaf-pipelines")
        metrics = await eks_adapter.get_cluster_metrics()
    assert set(quotas) == {OD, SPOT, GP3, GP2}
    assert metrics.unavailable == "pricing_unavailable"


@pytest.mark.asyncio
async def test_restored_access_recovers_on_the_next_read(eks_adapter):
    eks_adapter.scenario.failures["service-quotas.get_service_quota"] = client_error("AccessDeniedException", 403)
    eks_adapter.scenario.failures["cloudwatch.get_metric_data"] = client_error("AccessDenied", 403)
    denied = await eks_adapter.get_regional_quotas(pool="bioaf-pipelines")
    assert denied == {}
    eks_adapter.scenario.failures.clear()
    restored = await eks_adapter.get_regional_quotas(pool="bioaf-pipelines")
    assert set(restored) == {OD, SPOT, GP3, GP2}
    assert restored[SPOT].source == "metric"


@pytest.mark.asyncio
async def test_each_read_acquires_current_credentials(eks_adapter):
    from app.adapters.credentials.aws import AwsCredentialsProvider

    await eks_adapter.get_regional_quotas(pool="bioaf-pipelines")
    await eks_adapter.get_regional_quotas(pool="bioaf-pipelines")
    assert AwsCredentialsProvider.acquire.await_count == 2


@pytest.mark.asyncio
async def test_cached_limits_never_make_a_stale_usage_sample_current(eks_adapter):
    first = await eks_adapter.get_regional_quotas(pool="bioaf-pipelines")
    assert first[SPOT].source == "metric"
    eks_adapter.scenario.samples["Standard/Spot"] = [(NOW - timedelta(minutes=30), 48.0)]
    eks_adapter.scenario.failures["ec2.describe_instances"] = client_error("RequestLimitExceeded")
    second = await eks_adapter.get_regional_quotas(pool="bioaf-pipelines")
    assert SPOT not in second


@pytest.mark.asyncio
async def test_a_cancelled_poll_leaves_the_read_owned_until_it_finishes(eks_adapter, monkeypatch):
    import asyncio
    import threading

    release, entered = threading.Event(), threading.Semaphore(0)
    collect, state = _blocking_collect(release, entered)
    monkeypatch.setattr(aws_quota, "collect", collect)
    poll = asyncio.create_task(eks_adapter.get_regional_quotas(pool="bioaf-pipelines"))
    await asyncio.to_thread(entered.acquire, True, 2)
    poll.cancel()
    with pytest.raises(asyncio.CancelledError):
        await poll
    assert aws_quota.reads.in_flight() == 1 and state["inside"] == 1
    release.set()
    for _ in range(50):
        if aws_quota.reads.in_flight() == 0:
            break
        await asyncio.sleep(0.05)
    assert aws_quota.reads.in_flight() == 0 and state["inside"] == 0


def test_a_fresh_installation_without_a_snapshot_is_credited_by_its_recorded_endpoint_and_ca(monkeypatch):
    from tests.support import fake_aws_quota

    endpoint, ca = "https://ABC.gr7.us-west-1.eks.amazonaws.com", "Q0EtREFUQQ=="
    config = {k: v for k, v in CONFIG.items() if k != "aws_eks_endpoint_snapshot"}
    config.update({"gke_cluster_endpoint": endpoint, "gke_cluster_ca_cert": ca})
    original = fake_aws_quota._Client._describe_cluster

    def live(self, name):
        cluster = original(self, name)["cluster"]
        return {"cluster": {**cluster, "endpoint": endpoint, "certificateAuthority": {"data": ca}}}

    monkeypatch.setattr(fake_aws_quota._Client, "_describe_cluster", live)
    assert _read(_pool_scenario(), config=config)[SPOT].pool_usage == 16.0
    with pytest.raises(aws_quota.QuotaReadIncomplete, match="identity_endpoint_mismatch"):
        _read(_pool_scenario(), config={**config, "gke_cluster_ca_cert": "b3RoZXI="})
