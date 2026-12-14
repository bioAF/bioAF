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
    attachment,
    instance,
    reservation,
    spot_request,
    volume,
)
from tests.support.fake_aws_quota import usage_metric as fake_usage_metric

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
    scenario.failures["ec2.describe_spot_instance_requests"] = client_error("UnauthorizedOperation", 403)
    result = _read(scenario)
    assert SPOT not in result and OD in result


def test_a_partial_metric_response_without_more_pages_is_not_usage():
    scenario = Scenario(metric_status="PartialData")
    scenario.failures["ec2.describe_capacity_reservations"] = client_error("RequestLimitExceeded")
    result = _read(scenario)
    # Neither partial sample is used: On-Demand's inventory fails, Spot's own inventory stands.
    assert OD not in result
    assert result[SPOT].source == "inventory"


def test_a_metric_that_does_not_count_vcpu_is_not_used_for_a_vcpu_quota():
    scenario = Scenario(instances=[instance("i-1", "m5.2xlarge")])
    scenario.quotas[OD]["UsageMetric"]["MetricDimensions"]["Resource"] = "Count"
    result = _read(scenario)
    assert result[OD].source == "inventory" and result[OD].usage == 8.0


def test_the_inventory_counts_the_whole_region_including_open_spot_requests_and_unused_reservations():
    scenario = Scenario(
        instances=[
            instance("i-od", "m5.2xlarge"),
            instance("i-od-pending", "t3.large", state="pending"),
            instance("i-spot", "r5.4xlarge", spot=True),
            instance("i-gpu", "g5.xlarge"),  # its own quota, not Standard
        ],
        reservations=[reservation("cr-c5", "c5.xlarge", 2, 2)],
        spot_requests=[
            spot_request("sir-open", "r5.2xlarge"),
            spot_request("sir-done", "r5.4xlarge", state="active", instance_id="i-spot"),
        ],
    )
    for cls in ("Standard/OnDemand", "Standard/Spot"):
        scenario.samples[cls] = []
    result = _read(scenario)
    # On-Demand: the running m5.2xlarge (AWS does not count the pending t3.large) plus two unused c5.xlarge
    # reservation slots (4 each).
    assert result[OD].usage == 8 + 2 * 4
    # Spot: the running instance once (its fulfilled request is not counted again) plus the open request.
    assert result[SPOT].usage == 16 + 8


def test_an_instance_of_an_unknown_family_leaves_its_capacity_class_unchecked():
    scenario = Scenario(instances=[instance("i-new", "q9.xlarge"), instance("i-spot", "q9.xlarge", spot=True)])
    scenario.samples["Standard/Spot"] = []
    scenario.samples["Standard/OnDemand"] = []
    result = _read(scenario)
    assert OD not in result and SPOT not in result
    scenario = Scenario(instances=[instance("i-new", "q9.xlarge")])
    scenario.samples["Standard/Spot"] = []
    scenario.samples["Standard/OnDemand"] = []
    result = _read(scenario)
    assert OD not in result and result[SPOT].source == "inventory"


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


def test_a_node_launched_near_the_sample_is_measured_by_inventory_instead_of_guessed():
    scenario = _pool_scenario()
    scenario.instances[0]["LaunchTime"] = NOW - timedelta(minutes=2, seconds=30)  # 30 s before the sample
    result = _read(scenario)
    # One consistent inventory: the region's running Spot (both r5.4xlarge) and the pool's own node in it.
    assert (result[SPOT].source, result[SPOT].usage, result[SPOT].pool_usage) == ("inventory", 32.0, 16.0)
    # On-Demand had no changing pool node: its metric sample stands.
    assert result[OD].source == "metric" and result[OD].pool_usage == 8.0


def test_a_node_launched_near_the_sample_without_an_inventory_is_unchecked_not_uncredited():
    scenario = _pool_scenario()
    scenario.instances[0]["LaunchTime"] = NOW - timedelta(minutes=2, seconds=30)
    scenario.failures["ec2.describe_spot_instance_requests"] = client_error("RequestLimitExceeded")
    result = _read(scenario)
    assert SPOT not in result


def test_a_node_launched_well_after_the_sample_is_neither_in_it_nor_credited():
    scenario = _pool_scenario()
    scenario.instances[0]["LaunchTime"] = NOW + timedelta(minutes=5)
    result = _read(scenario)
    assert (result[SPOT].source, result[SPOT].pool_usage) == ("metric", 0.0)


def test_a_verifiably_absent_node_group_holds_nothing():
    """A failed replacement left the group absent: the region's usage stands, with no credit."""
    result = _read(_pool_scenario(nodegroup=None))
    assert result[SPOT].pool_usage == 0.0 and result[GP3].pool_usage == 0.0
    assert result[SPOT].usage == 48.0


def test_a_scaled_to_zero_pool_has_zero_credit_not_unknown():
    result = _read(Scenario())
    assert all(m.pool_usage == 0.0 for m in result.values())


@pytest.mark.parametrize("failure", ["autoscaling.describe_auto_scaling_groups", "eks.describe_nodegroup"])
def test_an_unreadable_pool_withholds_every_dimension(failure):
    scenario = _pool_scenario()
    scenario.failures[failure] = client_error("ThrottlingException")
    with pytest.raises(Exception):
        _read(scenario)


def test_unreadable_node_sizes_leave_only_the_vcpu_dimensions_unchecked():
    scenario = _pool_scenario()
    scenario.failures["ec2.describe_instance_types"] = client_error("ThrottlingException")
    result = _read(scenario)
    assert OD not in result and SPOT not in result
    assert result[GP3].pool_usage == 200.0 and result[GP2].pool_usage == 100.0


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
    eks_adapter.scenario.failures["ec2.describe_spot_instance_requests"] = client_error("RequestLimitExceeded")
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


# -- regressions from review (each reproduced first) --------------------------------------------------------


def _verdict(quotas, **plan):
    """The shared decision over the reader's evidence, as the preflight makes it."""
    from app.services.cluster_catalog import catalog_for
    from app.services.cluster_quota import PoolPlan, evaluate_demand

    base = {"machine_type": "r5.4xlarge", "max_nodes": 1, "disk_size_gb": 100, "disk_type": "gp3", "use_spot": False}
    p = PoolPlan(**{**base, **plan})
    return evaluate_demand(
        catalog_for("aws").quota_demand(p, quotas),
        p.max_nodes,
        quotas,
        {k: q.pool_usage for k, q in quotas.items() if q.pool_usage is not None},
    )


def test_review_1_a_pending_on_demand_instance_does_not_consume_quota():
    scenario = Scenario(instances=[instance("i-unrelated", "r5.4xlarge", state="pending")])
    scenario.quotas[OD] = {"Value": 16.0}  # no advertised metric: inventory
    result = _read(scenario, pool=None)
    assert result[OD].usage == 0.0
    assert _verdict(result).status == "ok"


def test_review_1_a_pending_spot_instance_leaves_spot_uncertain():
    scenario = Scenario(instances=[instance("i-starting", "r5.4xlarge", spot=True, state="pending")])
    scenario.samples["Standard/Spot"] = []
    assert SPOT not in _read(scenario, pool=None)


def test_review_2_a_pool_node_in_a_capacity_reservation_is_not_credited():
    """A fully used 16 vCPU reservation keeps charging after its r5.4xlarge is replaced by r5.2xlarge."""
    scenario = Scenario(
        instances=[instance("i-res", "r5.4xlarge", reservation="cr-1", pool=True)],
        reservations=[reservation("cr-1", "r5.4xlarge", 1, 0)],
        asg_instances={"eks-pipelines-asg": ["i-res"]},
    )
    scenario.quotas[OD] = {"Value": 16.0}
    result = _read(scenario)
    assert (result[OD].usage, result[OD].pool_usage) == (16.0, 0.0)
    assert _verdict(result, machine_type="r5.2xlarge", max_nodes=2).status == "block"


def test_review_2_a_reserved_node_is_not_credited_from_a_metric_sample_either():
    scenario = Scenario(
        instances=[instance("i-res", "r5.4xlarge", reservation="cr-1", pool=True)],
        asg_instances={"eks-pipelines-asg": ["i-res"]},
    )
    scenario.samples["Standard/OnDemand"] = [(NOW - timedelta(minutes=2), 16.0)]
    result = _read(scenario)
    assert (result[OD].source, result[OD].pool_usage) == ("metric", 0.0)


def test_review_3_an_auto_scaling_member_ec2_does_not_describe_leaves_the_pool_unknown():
    scenario = _pool_scenario(undescribed={"i-old"})
    with pytest.raises(aws_quota.QuotaReadIncomplete, match="incomplete"):
        _read(scenario)


@pytest.mark.parametrize("lifecycle", ["Pending", "Terminating", "Pending:Wait"])
def test_review_3_a_node_not_in_service_is_reconciled_by_inventory(lifecycle):
    scenario = _pool_scenario(asg_lifecycle={"i-new": lifecycle})
    result = _read(scenario)
    assert result[SPOT].source == "inventory" and result[SPOT].pool_usage == 16.0


def test_review_3_a_departing_pool_node_means_the_sample_may_include_it():
    scenario = _pool_scenario()
    scenario.instances.append(instance("i-gone", "r5.4xlarge", spot=True, state="shutting-down", pool=True))
    result = _read(scenario)
    assert result[SPOT].source == "inventory" and result[OD].source == "inventory"


def test_review_3_a_volume_that_changed_type_between_reads_is_inconsistent_evidence():
    scenario = _pool_scenario(by_id_overrides={"vol-old": {"VolumeType": "gp3"}})
    result = _read(scenario)
    assert GP2 not in result and GP3 not in result
    assert SPOT in result


def test_review_3_an_instance_the_inventory_shows_differently_is_inconsistent_evidence():
    scenario = _pool_scenario(by_id_overrides={"i-new": {"InstanceType": "m5.2xlarge"}})
    scenario.samples["Standard/Spot"] = []
    result = _read(scenario)
    assert SPOT not in result


def test_review_3_a_running_pool_node_missing_from_the_inventory_is_inconsistent_evidence():
    scenario = _pool_scenario(by_id_overrides={"i-new": {"State": {"Name": "running"}}})
    scenario.instances[0]["State"] = {"Name": "stopped"}  # the region listing no longer shows it running
    scenario.samples["Standard/Spot"] = []
    assert SPOT not in _read(scenario)


def test_review_7_an_advertised_metric_for_another_unit_is_never_storage_usage():
    scenario = _pool_scenario()
    scenario.quotas[GP3]["UsageMetric"] = fake_usage_metric("Standard/OnDemand")
    result = _read(scenario)
    assert result[GP3].source == "inventory" and result[GP3].usage == 550.0


@pytest.mark.parametrize(
    "metric",
    [
        {**fake_usage_metric("Standard/OnDemand"), "MetricNamespace": "Custom/Usage"},
        {**fake_usage_metric("Standard/OnDemand"), "MetricName": "CallCount"},
        fake_usage_metric("G/OnDemand"),
    ],
)
def test_review_7_a_vcpu_metric_must_be_ec2s_own_count_for_the_quotas_class(metric):
    scenario = Scenario(instances=[instance("i-1", "m5.2xlarge")])
    scenario.quotas[OD]["UsageMetric"] = metric
    result = _read(scenario, pool=None)
    assert result[OD].source == "inventory" and result[OD].usage == 8.0


def test_review_5_the_launch_disk_type_is_read_in_the_same_bounded_read(monkeypatch):
    from app.adapters.eks_control_plane import aws as eks_control_plane

    monkeypatch.setattr(eks_control_plane, "_client", lambda *a: pytest.fail("unbounded default client used"))
    scenario = _pool_scenario(launch_volume_type="gp2")
    result = aws_quota.collect(clients(scenario), CONFIG, pool="bioaf-pipelines", now=NOW, resolve_disk_type=True)
    assert result.pool_disk_type == "gp2"
    assert "ec2.describe_launch_template_versions" in scenario.calls


@pytest.mark.parametrize(
    "overrides",
    [{"launch_volume_type": None}, {"launch_volume_type": "io2"}, {"nodegroup": {"asgs": ["eks-a", "eks-b"]}}],
)
def test_review_5_an_ambiguous_or_unmodeled_launch_disk_type_is_not_reported(overrides):
    scenario = _pool_scenario(**overrides)
    if "nodegroup" in overrides:
        scenario.asg_instances = {"eks-a": ["i-new"], "eks-b": ["i-old"]}
    result = aws_quota.collect(clients(scenario), CONFIG, pool="bioaf-pipelines", now=NOW, resolve_disk_type=True)
    assert result.pool_disk_type is None


@pytest.mark.asyncio
async def test_review_4_overlapping_reads_for_different_recorded_identities_are_never_shared(eks_adapter, monkeypatch):
    import asyncio
    import threading

    release = threading.Event()
    seen = []

    def collect(clients, config, **kwargs):
        seen.append(config.get("aws_eks_endpoint_snapshot"))
        release.wait(5)
        return {"snapshot": config.get("aws_eks_endpoint_snapshot")}

    monkeypatch.setattr(aws_quota, "collect", collect)
    first = asyncio.create_task(eks_adapter.get_regional_quotas(pool="bioaf-pipelines"))
    await asyncio.sleep(0.1)
    eks_adapter._cluster_config = {**CONFIG, "aws_eks_endpoint_snapshot": "{not json"}
    second = asyncio.create_task(eks_adapter.get_regional_quotas(pool="bioaf-pipelines"))
    await asyncio.sleep(0.1)
    release.set()
    a, b = await asyncio.gather(first, second)
    assert len(seen) == 2
    assert a["snapshot"] == CONFIG["aws_eks_endpoint_snapshot"] and b["snapshot"] == "{not json"


@pytest.mark.asyncio
async def test_review_4_a_malformed_snapshot_reads_nothing_even_beside_a_valid_read(eks_adapter):
    valid = await eks_adapter.get_regional_quotas(pool="bioaf-pipelines")
    assert set(valid) == {OD, SPOT, GP3, GP2}
    eks_adapter._cluster_config = {**CONFIG, "aws_eks_endpoint_snapshot": "{not json"}
    assert await eks_adapter.get_regional_quotas(pool="bioaf-pipelines") is None


@pytest.mark.asyncio
async def test_review_5_the_adapter_reads_the_launch_disk_type_only_when_asked(eks_adapter):
    plain = await eks_adapter.get_regional_quotas(pool="bioaf-pipelines")
    assert getattr(plain, "pool_disk_type", None) is None
    assert "ec2.describe_launch_template_versions" not in eks_adapter.scenario.calls
    resolved = await eks_adapter.get_regional_quotas(pool="bioaf-pipelines", resolve_pool_disk_type=True)
    assert resolved.pool_disk_type == "gp2"


# -- regressions from the second review (each reproduced first) ----------------------------------------------


def test_review2_1_a_denied_spot_request_lookup_never_hides_an_on_demand_block():
    scenario = Scenario(instances=[instance("i-unrelated", "m5.2xlarge")])
    scenario.quotas[OD] = {"Value": 16.0}  # inventory
    scenario.failures["ec2.describe_spot_instance_requests"] = client_error("UnauthorizedOperation", 403)
    result = _read(scenario)
    assert result[OD].usage == 8.0
    assert _verdict(result).status == "block"


def test_review2_1_a_throttled_reservation_lookup_never_hides_a_spot_block():
    scenario = Scenario(instances=[instance("i-unrelated", "m5.2xlarge", spot=True)])
    scenario.quotas[SPOT] = {"Value": 16.0}  # inventory
    scenario.failures["ec2.describe_capacity_reservations"] = client_error("RequestLimitExceeded")
    result = _read(scenario)
    assert result[SPOT].usage == 8.0
    assert _verdict(result, use_spot=True).status == "block"


def test_review2_1_a_denied_attached_volume_lookup_leaves_only_storage_unchecked():
    scenario = Scenario(
        instances=[
            instance("i-unrelated", "r5.4xlarge"),
            instance("i-pool", "m5.2xlarge", spot=True, volumes=[("vol-pool", True)]),
        ],
        volumes=[volume("vol-pool", "gp3", 100)],
        asg_instances={"eks-pipelines-asg": ["i-pool"]},
    )
    scenario.quotas[OD] = {"Value": 16.0, "UsageMetric": fake_usage_metric("Standard/OnDemand")}
    scenario.samples["Standard/OnDemand"] = [(NOW - timedelta(minutes=2), 16.0)]
    scenario.failures["ec2.describe_volumes"] = client_error("UnauthorizedOperation", 403)
    result = _read(scenario)
    assert GP3 not in result and GP2 not in result
    assert _verdict(result, disk_type="gp3").status == "block"


def _departed_node_scenario(**overrides) -> Scenario:
    """A pipeline node terminated moments ago that the latest usage sample still counts."""
    scenario = Scenario(instances=[instance("i-gone", "r5.4xlarge", state="terminated", pool=True)], **overrides)
    scenario.quotas[OD] = {"Value": 16.0, "UsageMetric": fake_usage_metric("Standard/OnDemand")}
    scenario.samples["Standard/OnDemand"] = [(NOW - timedelta(minutes=2), 16.0)]
    return scenario


def test_review2_2_a_deleted_node_group_is_judged_like_an_empty_one():
    empty = _read(_departed_node_scenario())
    deleted = _read(_departed_node_scenario(nodegroup=None))
    assert _verdict(empty).status == "ok"
    assert _verdict(deleted).status == _verdict(empty).status
    assert deleted[OD].source == "inventory" and deleted[OD].usage == 0.0


def _duplicated_pool_node(**overrides) -> Scenario:
    """A 16 vCPU quota: one 8 vCPU pipeline node, one unrelated 8 vCPU node, the pipeline node listed twice."""
    pool_node = instance("i-pool", "m5.2xlarge", pool=True)
    scenario = Scenario(
        instances=[pool_node, instance("i-other", "m5.2xlarge"), dict(pool_node)],
        asg_instances={"eks-pipelines-asg": ["i-pool"]},
        page_size=1,
        **overrides,
    )
    scenario.quotas[OD] = {"Value": 16.0}
    return scenario


def test_review2_3_a_resource_repeated_across_pages_is_credited_once_against_an_inventory():
    result = _read(_duplicated_pool_node())
    assert (result[OD].usage, result[OD].pool_usage) == (16.0, 8.0)
    assert _verdict(result).status == "block"


def test_review2_3_a_resource_repeated_across_pages_is_credited_once_against_a_metric():
    scenario = _duplicated_pool_node()
    scenario.quotas[OD]["UsageMetric"] = fake_usage_metric("Standard/OnDemand")
    scenario.samples["Standard/OnDemand"] = [(NOW - timedelta(minutes=2), 16.0)]
    result = _read(scenario)
    assert (result[OD].source, result[OD].pool_usage) == ("metric", 8.0)
    assert _verdict(result).status == "block"


def test_review2_3_conflicting_observations_of_one_pool_node_are_inconsistent():
    scenario = _duplicated_pool_node()
    scenario.instances[2]["InstanceType"] = "r5.4xlarge"
    with pytest.raises(aws_quota.QuotaReadIncomplete, match="inconsistent"):
        _read(scenario)


def test_review2_3_conflicting_observations_in_the_region_leave_only_their_class_unchecked():
    scenario = _duplicated_pool_node()
    scenario.instances[2]["InstanceType"] = "r5.4xlarge"
    scenario.samples["Standard/Spot"] = []
    result = _read(scenario, pool=None)
    assert OD not in result
    assert result[SPOT].source == "inventory"


def test_review2_4_a_node_that_entered_a_reservation_between_reads_is_not_credited():
    scenario = Scenario(
        instances=[instance("i-res", "r5.4xlarge", reservation="cr-1", pool=True)],
        reservations=[reservation("cr-1", "r5.4xlarge", 1, 0)],
        asg_instances={"eks-pipelines-asg": ["i-res"]},
        by_id_overrides={"i-res": {"CapacityReservationId": None}},  # the pool read saw it before it entered
    )
    scenario.quotas[OD] = {"Value": 16.0}
    result = _read(scenario)
    assert OD not in result
    assert _verdict(result, machine_type="r5.2xlarge", max_nodes=2).status != "ok"


def test_review2_5_the_launch_disk_type_reuses_the_observed_group_and_auto_scaling_groups():
    scenario = _pool_scenario(launch_volume_type="gp2")
    result = aws_quota.collect(clients(scenario), CONFIG, pool="bioaf-pipelines", now=NOW, resolve_disk_type=True)
    assert result.pool_disk_type == "gp2"
    assert scenario.calls.count("eks.describe_nodegroup") == 1
    assert scenario.calls.count("autoscaling.describe_auto_scaling_groups") == 1


def test_review2_6_a_metric_gap_the_inventory_fills_is_not_reported_unchecked(caplog):
    scenario = Scenario(instances=[instance("i-1", "m5.2xlarge")])
    scenario.samples["Standard/OnDemand"] = []
    aws_quota._logged.clear()
    with caplog.at_level("WARNING", logger="bioaf.adapters.compute.aws_quota"):
        result = _read(scenario)
    assert result[OD].source == "inventory"
    assert "unchecked" not in caplog.text


def test_review2_6_a_denied_ec2_read_names_that_operation_not_quota_permissions(caplog):
    scenario = Scenario()
    scenario.samples["Standard/OnDemand"] = []
    scenario.failures["ec2.describe_capacity_reservations"] = client_error("UnauthorizedOperation", 403)
    aws_quota._logged.clear()
    with caplog.at_level("WARNING", logger="bioaf.adapters.compute.aws_quota"):
        result = _read(scenario)
    assert OD not in result
    assert "ec2:DescribeCapacityReservations" in caplog.text
    assert "servicequotas" not in caplog.text and "cloudwatch" not in caplog.text


# -- the common evidence rules, across every resource type (third review) --------------------------------------
#
# Each resource type the reader lists (instances, capacity reservations, Spot requests, volumes) follows the same
# rules: counted once by its ID; repeats that disagree, or an observation without an ID, leave only the dimension
# it would count toward unchecked.


def _listed_twice(kind: str, *, conflicting: bool = False, anonymous: bool = False):
    """A scenario listing one resource of ``kind`` twice (or once without an ID), the dimension it counts toward,
    its usage when counted once, and a dimension it must not affect."""
    if kind == "instance":
        item, extra = instance("i-a", "m5.2xlarge"), {"InstanceType": "r5.4xlarge"}
        scenario, code, other = Scenario(instances=[]), OD, SPOT
        target = scenario.instances
    elif kind == "reservation":
        item, extra = reservation("cr-a", "m5.2xlarge", 1, 1), {"TotalInstanceCount": 2}
        scenario, code, other = Scenario(reservations=[]), OD, SPOT
        target = scenario.reservations
    elif kind == "spot_request":
        item, extra = spot_request("sir-a", "m5.2xlarge"), {"LaunchSpecification": {"InstanceType": "r5.4xlarge"}}
        scenario, code, other = Scenario(spot_requests=[]), SPOT, OD
        target = scenario.spot_requests
    else:
        item, extra = volume("vol-a", "gp3", 100, state="available", attachments=[]), {"Size": 200}
        scenario, code, other = Scenario(volumes=[]), GP3, GP2
        target = scenario.volumes
    id_key = {"instance": "InstanceId", "reservation": "CapacityReservationId", "spot_request": "SpotInstanceRequestId"}
    if anonymous:
        target.append({k: v for k, v in item.items() if k != id_key.get(kind, "VolumeId")})
    else:
        target.extend([item, {**item, **extra} if conflicting else dict(item)])
    scenario.page_size = 1
    for cls in ("Standard/OnDemand", "Standard/Spot"):
        scenario.samples[cls] = []  # inventory
    return scenario, code, other


KINDS = ["instance", "reservation", "spot_request", "volume"]


@pytest.mark.parametrize("kind", KINDS)
def test_review3_every_resource_type_is_counted_once_by_its_id(kind):
    scenario, code, _ = _listed_twice(kind)
    result = _read(scenario, pool=None)
    assert result[code].usage == (100.0 if kind == "volume" else 8.0)


@pytest.mark.parametrize("kind", KINDS)
def test_review3_disagreeing_repeats_leave_only_their_dimension_unchecked(kind):
    scenario, code, other = _listed_twice(kind, conflicting=True)
    result = _read(scenario, pool=None)
    assert code not in result
    assert other in result


@pytest.mark.parametrize("kind", KINDS)
def test_review3_an_observation_without_an_id_leaves_only_its_dimension_unchecked(kind):
    scenario, code, other = _listed_twice(kind, anonymous=True)
    result = _read(scenario, pool=None)
    assert code not in result
    assert other in result


@pytest.mark.parametrize("kind", ["reservation", "spot_request"])
def test_review3_a_repeated_reservation_or_spot_request_never_blocks_a_pool_that_fits(kind):
    scenario, code, _ = _listed_twice(kind)
    scenario.quotas[code] = {"Value": 16.0}
    result = _read(scenario, pool=None)
    assert _verdict(result, machine_type="m5.2xlarge", use_spot=code == SPOT).status == "ok"


# -- completeness: missing membership is never an empty pool -------------------------------------------------


@pytest.mark.parametrize(
    "omitted", ["nodegroup.resources", "nodegroup.autoScalingGroups", "asg.Instances:eks-pipelines-asg"]
)
def test_review3_membership_the_response_omits_is_incomplete_not_empty(omitted):
    scenario = _pool_scenario(omitted={omitted})
    with pytest.raises(aws_quota.QuotaReadIncomplete, match="incomplete"):
        _read(scenario)


# -- reconciliation: volume ownership and deletion behavior ----------------------------------------------------


def _full_gp3_with_pool_volume() -> Scenario:
    """A fully used 1 TiB gp3 quota: a 100 GiB pipeline root volume (deleted with its node) and 924 GiB unrelated."""
    scenario = Scenario(
        instances=[instance("i-pool", "m5.2xlarge", volumes=[("vol-p", True)]), instance("i-other", "m5.2xlarge")],
        volumes=[volume("vol-p", "gp3", 100), volume("vol-u", "gp3", 924, state="available", attachments=[])],
        asg_instances={"eks-pipelines-asg": ["i-pool"]},
    )
    scenario.quotas[GP3] = {"Value": 1.0}
    return scenario


def test_review3_a_consistently_owned_pool_volume_is_credited():
    result = _read(_full_gp3_with_pool_volume())
    assert (result[GP3].usage, result[GP3].pool_usage) == (1024.0, 100.0)
    assert _verdict(result, machine_type="m5.2xlarge").status == "ok"


@pytest.mark.parametrize(
    "region_view, pool_view",
    [
        ([], [attachment("i-pool")]),  # detached after the pool read
        ([attachment("i-other")], [attachment("i-pool")]),  # moved to another instance
        ([attachment("i-pool", delete_on_termination=False)], [attachment("i-pool")]),  # now kept on termination
        ([attachment("i-pool")], [attachment("i-pool", delete_on_termination=False)]),  # pool reads disagree
    ],
    ids=["detached", "moved", "retained", "pool-reads-disagree"],
)
def test_review3_a_pool_volume_whose_ownership_changed_is_never_credited(region_view, pool_view):
    scenario = _full_gp3_with_pool_volume()
    scenario.volumes[0]["Attachments"] = [{"VolumeId": "vol-p", **a} for a in region_view]
    scenario.by_id_overrides = {"vol-p": {"Attachments": [{"VolumeId": "vol-p", **a} for a in pool_view]}}
    result = _read(scenario)
    assert GP3 not in result
    assert GP2 in result and OD in result
    assert _verdict(result, machine_type="m5.2xlarge").status != "ok"


# -- reconciliation: reservation occupancy -------------------------------------------------------------------


@pytest.mark.parametrize(
    "instances, reservations",
    [
        ([instance("i-r", "r5.4xlarge", reservation="cr-1")], [reservation("cr-1", "r5.4xlarge", 1, 1)]),  # inverse
        ([instance("i-r", "r5.4xlarge", reservation="cr-gone")], []),  # an occupant of no listed reservation
    ],
    ids=["unreported-occupant", "unknown-reservation"],
)
def test_review3_reservation_occupancy_that_disagrees_with_the_instances_is_unchecked(instances, reservations):
    scenario = Scenario(instances=instances, reservations=reservations)
    scenario.samples["Standard/OnDemand"] = []
    result = _read(scenario, pool=None)
    assert OD not in result
    assert SPOT in result


def test_review3_a_consistently_occupied_reservation_counts_once():
    scenario = Scenario(
        instances=[instance("i-r", "r5.4xlarge", reservation="cr-1"), instance("i-free", "m5.2xlarge")],
        reservations=[reservation("cr-1", "r5.4xlarge", 2, 1)],  # one slot occupied, one unused
    )
    scenario.samples["Standard/OnDemand"] = []
    assert _read(scenario, pool=None)[OD].usage == 8 + 2 * 16


# -- per-dimension failures inside the pool read ---------------------------------------------------------------


def test_review3_an_on_demand_pools_size_lookup_never_hides_a_spot_block():
    scenario = Scenario(instances=[instance("i-od", "m5.2xlarge")], asg_instances={"eks-pipelines-asg": ["i-od"]})
    scenario.quotas[SPOT] = {"Value": 8.0, "UsageMetric": fake_usage_metric("Standard/Spot")}
    scenario.samples["Standard/Spot"] = [(NOW - timedelta(minutes=2), 0.0)]
    assert _verdict(_read(scenario), use_spot=True).status == "block"
    scenario.failures["ec2.describe_instance_types"] = client_error("ThrottlingException")
    result = _read(scenario)
    assert OD not in result
    assert _verdict(result, use_spot=True).status == "block"


# -- diagnostics name the operation that failed, through the shared root-volume reader ------------------------


def test_review3_a_denied_image_read_during_disk_detection_names_that_operation(caplog):
    scenario = _pool_scenario(launch_image_id="ami-0eks")
    scenario.failures["ec2.describe_images"] = client_error("UnauthorizedOperation", 403)
    aws_quota._logged.clear()
    with caplog.at_level("WARNING", logger="bioaf.adapters.compute.aws_quota"):
        result = aws_quota.collect(clients(scenario), CONFIG, pool="bioaf-pipelines", now=NOW, resolve_disk_type=True)
    assert result.pool_disk_type is None
    assert "ec2:DescribeImages" in caplog.text
    assert "DescribeLaunchTemplateVersions" not in caplog.text


def test_review3_an_occupied_reservation_without_a_visible_occupant_still_counts_at_full_size():
    """Another account may run in a reservation this account owns and shares; all of it is this account's."""
    scenario = Scenario(reservations=[reservation("cr-1", "r5.4xlarge", 1, 0)])
    scenario.samples["Standard/OnDemand"] = []
    assert _read(scenario, pool=None)[OD].usage == 16.0


# -- fourth review ----------------------------------------------------------------------------------------------


@pytest.mark.parametrize("state", ["scheduled", "pending", "assessing", "delayed"])
def test_review4_every_reservation_state_that_consumes_quota_is_counted(state):
    scenario = Scenario(reservations=[reservation("cr-f", "r5.4xlarge", 2, 2, state=state)])
    scenario.quotas[OD] = {"Value": 32.0}
    result = _read(scenario, pool=None)
    assert result[OD].usage == 32.0
    assert _verdict(result, machine_type="m5.2xlarge").status == "block"


@pytest.mark.parametrize("state", ["cancelling", "payment-pending", "unavailable"])
def test_review4_a_reservation_whose_consumption_is_undocumented_leaves_on_demand_unchecked(state):
    scenario = Scenario(reservations=[reservation("cr-f", "r5.4xlarge", 2, 2, state=state)])
    scenario.quotas[OD] = {"Value": 32.0}
    result = _read(scenario, pool=None)
    assert OD not in result and SPOT in result


@pytest.mark.parametrize("state", ["expired", "cancelled", "failed"])
def test_review4_a_finished_reservation_consumes_nothing(state):
    scenario = Scenario(reservations=[reservation("cr-f", "r5.4xlarge", 2, 2, state=state)])
    scenario.quotas[OD] = {"Value": 32.0}
    assert _read(scenario, pool=None)[OD].usage == 0.0


@pytest.mark.parametrize(
    "mappings",
    [None, [], [{"DeviceName": "/dev/xvda", "Ebs": {}}]],
    ids=["missing-mapping", "empty-mapping", "mapping-without-volume-id"],
)
def test_review4_a_volume_the_region_attributes_to_a_pool_node_the_node_does_not_name_is_inconsistent(mappings):
    scenario = _full_gp3_with_pool_volume()
    scenario.by_id_overrides = {"i-pool": {"BlockDeviceMappings": mappings}}
    result = _read(scenario)
    assert GP3 not in result
    assert GP2 in result and OD in result


def test_review4_a_reservation_shared_from_another_account_is_not_this_accounts_usage():
    scenario = Scenario(
        instances=[instance("i-r", "r5.4xlarge", reservation="cr-shared")],
        reservations=[reservation("cr-shared", "r5.4xlarge", 2, 1, owner="111111111111")],
    )
    scenario.quotas[OD] = {"Value": 16.0}
    result = _read(scenario, pool=None)
    assert result[OD].usage == 0.0
    assert _verdict(result).status == "ok"


def test_review4_a_reservation_whose_owner_is_not_reported_leaves_on_demand_unchecked():
    item = reservation("cr-x", "r5.4xlarge", 1, 1)
    del item["OwnerId"]
    scenario = Scenario(reservations=[item])
    scenario.quotas[OD] = {"Value": 16.0}
    result = _read(scenario, pool=None)
    assert OD not in result and SPOT in result


@pytest.mark.parametrize("request_names_instance", [True, False])
def test_review4_a_fulfilled_spot_request_still_listed_open_is_never_counted_twice(request_names_instance):
    scenario = Scenario(
        instances=[instance("i-s", "m5.2xlarge", spot=True, spot_request="sir-1")],
        spot_requests=[spot_request("sir-1", "m5.2xlarge", instance_id="i-s" if request_names_instance else None)],
    )
    scenario.quotas[SPOT] = {"Value": 16.0}
    result = _read(scenario, pool=None)
    assert SPOT not in result and OD in result
    assert _verdict(result, use_spot=True, machine_type="m5.2xlarge").status != "block"


def test_review4_a_running_spot_instance_and_an_unrelated_open_request_both_count():
    scenario = Scenario(
        instances=[instance("i-s", "m5.2xlarge", spot=True, spot_request="sir-1")],
        spot_requests=[spot_request("sir-2", "m5.2xlarge")],
    )
    scenario.quotas[SPOT] = {"Value": 16.0}
    assert _read(scenario, pool=None)[SPOT].usage == 16.0


# -- fifth review: observation order and attachment transitions --------------------------------------------------


def _conflicting_pair(case: str):
    """Two observations of one resource disagreeing only on a field the decision uses, the dimension involved."""
    if case == "reservation-owner":
        a = reservation("cr-1", "r5.4xlarge", 1, 1)
        b = reservation("cr-1", "r5.4xlarge", 1, 1, owner="111111111111")
        return "reservations", a, b, OD
    if case == "reservation-owner-missing":
        a = reservation("cr-1", "r5.4xlarge", 1, 1)
        b = {k: v for k, v in a.items() if k != "OwnerId"}
        return "reservations", a, b, OD
    a = instance("i-s", "m5.2xlarge", spot=True, spot_request="sir-1")
    b = instance("i-s", "m5.2xlarge", spot=True)
    return "instances", a, b, SPOT


@pytest.mark.parametrize("case", ["reservation-owner", "reservation-owner-missing", "spot-request-id"])
@pytest.mark.parametrize("reverse", [False, True], ids=["in-order", "reversed"])
def test_review5_disagreeing_observations_are_unchecked_whatever_the_page_order(case, reverse):
    field_name, a, b, code = _conflicting_pair(case)
    scenario = Scenario(page_size=1)
    if case == "spot-request-id":
        scenario.spot_requests = [spot_request("sir-1", "m5.2xlarge", state="active", instance_id="i-s")]
    setattr(scenario, field_name, [b, a] if reverse else [a, b])
    scenario.samples["Standard/OnDemand"] = []
    scenario.samples["Standard/Spot"] = []
    result = _read(scenario, pool=None)
    assert code not in result


@pytest.mark.parametrize("state", ["attached", "attaching", "detaching"])
def test_review5_a_pool_nodes_volume_in_any_attachment_state_the_node_does_not_name_is_unchecked(state):
    scenario = _full_gp3_with_pool_volume()
    scenario.volumes[0]["Attachments"] = [{"VolumeId": "vol-p", **attachment("i-pool", state=state)}]
    scenario.by_id_overrides = {"i-pool": {"BlockDeviceMappings": []}}
    result = _read(scenario)
    assert GP3 not in result
    assert GP2 in result and OD in result


@pytest.mark.parametrize("state", ["attaching", "detaching"])
def test_review5_a_pool_volume_in_transition_is_never_credited(state):
    scenario = _full_gp3_with_pool_volume()
    scenario.volumes[0]["Attachments"] = [{"VolumeId": "vol-p", **attachment("i-pool", state=state)}]
    scenario.by_id_overrides = {"vol-p": {"Attachments": [{"VolumeId": "vol-p", **attachment("i-pool")}]}}
    result = _read(scenario)
    assert GP3 not in result
