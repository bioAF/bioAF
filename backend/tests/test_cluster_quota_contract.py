"""The quota decision both clouds share: precedence, credit and partial evidence.

The GCP reference behavior is pinned here first (figures from the bioaf-495400 incident, as in
``test_cluster_quota``), then the same assertions run against equivalent AWS evidence: native EC2
quota codes in vCPU and EBS storage in GiB. Equivalent evidence must produce the equivalent verdict.
"""

from __future__ import annotations

import pytest

from app.adapters.models import QuotaMetric
from app.services.cluster_quota import PoolPlan, evaluate_pool_quota


def _gcp_quotas(**overrides) -> dict[str, QuotaMetric]:
    quotas = {
        "SSD_TOTAL_GB": QuotaMetric(metric="SSD_TOTAL_GB", usage=30.0, limit=500.0),
        "DISKS_TOTAL_GB": QuotaMetric(metric="DISKS_TOTAL_GB", usage=90.0, limit=4096.0),
        "CPUS": QuotaMetric(metric="CPUS", usage=7.0, limit=200.0),
        "N2_CPUS": QuotaMetric(metric="N2_CPUS", usage=0.0, limit=200.0),
        "PREEMPTIBLE_CPUS": QuotaMetric(metric="PREEMPTIBLE_CPUS", usage=0.0, limit=0.0),
    }
    quotas.update(overrides)
    return quotas


def _gcp_plan(**overrides) -> PoolPlan:
    base = {
        "machine_type": "n2-highmem-16",
        "max_nodes": 20,
        "disk_size_gb": 500,
        "disk_type": "pd-standard",
        "use_spot": True,
    }
    return PoolPlan(**{**base, **overrides})


# -- precedence with partial evidence (GCP reference) --------------------------------------------


def test_a_proven_blocker_stands_when_another_dimension_is_unread():
    quotas = _gcp_quotas()
    del quotas["N2_CPUS"]
    verdict = evaluate_pool_quota(_gcp_plan(disk_type="pd-balanced", disk_size_gb=500), quotas)
    assert verdict.status == "block"
    assert verdict.binding_metric == "SSD_TOTAL_GB"
    assert "N2_CPUS" in verdict.unverified_metrics


def test_a_reduced_concurrency_warning_stands_when_another_dimension_is_unread():
    quotas = _gcp_quotas()
    del quotas["N2_CPUS"]
    verdict = evaluate_pool_quota(_gcp_plan(disk_type="pd-standard", disk_size_gb=500, max_nodes=20), quotas)
    assert verdict.status == "warn"
    assert verdict.achievable_nodes == 8
    assert "N2_CPUS" in verdict.unverified_metrics


def test_a_fit_with_an_unread_dimension_is_only_partly_verified():
    quotas = _gcp_quotas()
    del quotas["N2_CPUS"]
    verdict = evaluate_pool_quota(_gcp_plan(disk_type="pd-standard", disk_size_gb=100, max_nodes=4), quotas)
    assert verdict.status == "unverified"
    assert verdict.achievable_nodes is not None and verdict.achievable_nodes >= 4
    assert "N2_CPUS" in verdict.message


def test_credit_larger_than_usage_cannot_create_headroom_beyond_the_limit():
    quotas = _gcp_quotas(DISKS_TOTAL_GB=QuotaMetric(metric="DISKS_TOTAL_GB", usage=100.0, limit=1000.0))
    verdict = evaluate_pool_quota(
        _gcp_plan(disk_type="pd-standard", disk_size_gb=500, max_nodes=5),
        quotas,
        pool_current_usage={"DISKS_TOTAL_GB": 5000.0},
    )
    # Usage net of credit floors at zero: 1000 free fits two 500 GB nodes, not more.
    assert verdict.status == "warn"
    assert verdict.achievable_nodes == 2


def test_gcp_leaves_an_unresolved_disk_type_out_of_its_decision():
    """The existing GCP behavior: a disk type it does not recognize prices no disk quota."""
    verdict = evaluate_pool_quota(_gcp_plan(disk_type="unknown", disk_size_gb=500, max_nodes=4), _gcp_quotas())
    assert verdict.status == "ok"
    assert verdict.binding_metric in {"CPUS", "N2_CPUS"}


def test_no_readable_dimension_is_unverified_and_never_blocks():
    verdict = evaluate_pool_quota(_gcp_plan(disk_type="pd-balanced", disk_size_gb=500), {})
    assert verdict.status == "unverified"
    assert verdict.achievable_nodes is None


# -- the same decision on AWS: native quota codes, vCPU and GiB --------------------------------------

ON_DEMAND, SPOT, GP3, GP2 = "L-1216C47A", "L-34B43A08", "L-7A658B76", "L-D18FCD1D"


def _aws_plan(**overrides) -> PoolPlan:
    base = {"machine_type": "r5.4xlarge", "max_nodes": 20, "disk_size_gb": 100, "disk_type": "gp3", "use_spot": True}
    return PoolPlan(**{**base, **overrides})


def _aws_quotas(**overrides) -> dict[str, QuotaMetric]:
    quotas = {
        ON_DEMAND: QuotaMetric(metric=ON_DEMAND, usage=8.0, limit=256.0, pool_usage=0.0),
        SPOT: QuotaMetric(metric=SPOT, usage=0.0, limit=256.0, pool_usage=0.0),
        GP3: QuotaMetric(metric=GP3, usage=500.0, limit=51200.0, pool_usage=0.0),
        GP2: QuotaMetric(metric=GP2, usage=0.0, limit=51200.0, pool_usage=0.0),
    }
    quotas.update(overrides)
    return quotas


def _aws_verdict(plan, quotas, credit=None):
    from app.services.cluster_catalog import catalog_for
    from app.services.cluster_quota import evaluate_demand

    catalog = catalog_for("aws")
    return evaluate_demand(catalog.quota_demand(plan, quotas or {}), plan.max_nodes, quotas, credit)


@pytest.mark.parametrize(
    ("spot", "disk_type", "cpu_code", "disk_code"),
    [
        (True, "gp3", SPOT, GP3),
        (False, "gp3", ON_DEMAND, GP3),
        (True, "gp2", SPOT, GP2),
        (False, "gp2", ON_DEMAND, GP2),
    ],
)
def test_an_aws_node_charges_its_capacity_class_vcpu_and_its_volume_types_storage(spot, disk_type, cpu_code, disk_code):
    from app.services.cluster_catalog import catalog_for

    demand = catalog_for("aws").quota_demand(_aws_plan(use_spot=spot, disk_type=disk_type, disk_size_gb=120), {})
    # Total vCPU (16 for r5.4xlarge), not what a pod can be allocated; the disk in GiB.
    assert demand.per_node == {cpu_code: 16.0, disk_code: 120.0}
    assert demand.unchecked == ()


@pytest.mark.parametrize("machine_type", ["m5.2xlarge", "c5.4xlarge", "r6i.8xlarge"])
def test_every_supported_cpu_family_uses_the_standard_vcpu_bucket(machine_type):
    from app.services.cluster_catalog import catalog_for

    catalog = catalog_for("aws")
    demand = catalog.quota_demand(_aws_plan(machine_type=machine_type, use_spot=False), {})
    assert demand.per_node[ON_DEMAND] == catalog.shape(machine_type).cpu


@pytest.mark.parametrize("disk_type", ["unknown", "io2"])
def test_an_unresolved_aws_disk_type_stays_a_required_unchecked_dimension(disk_type):
    verdict = _aws_verdict(_aws_plan(disk_type=disk_type, max_nodes=4), _aws_quotas())
    assert verdict.status == "unverified"
    assert verdict.achievable_nodes is not None and verdict.achievable_nodes >= 4
    assert verdict.unverified_metrics


def test_an_unknown_aws_shape_leaves_vcpu_unchecked_rather_than_free():
    verdict = _aws_verdict(_aws_plan(machine_type="g5.xlarge", max_nodes=4), _aws_quotas())
    assert verdict.status == "unverified"


def test_aws_blocks_when_a_verified_bucket_cannot_hold_one_node():
    verdict = _aws_verdict(_aws_plan(), _aws_quotas(**{SPOT: QuotaMetric(metric=SPOT, usage=0.0, limit=8.0)}))
    assert verdict.status == "block"
    assert verdict.binding_metric == SPOT and verdict.achievable_nodes == 0


def test_aws_warns_when_a_verified_bucket_holds_fewer_than_the_maximum():
    verdict = _aws_verdict(_aws_plan(), _aws_quotas(**{SPOT: QuotaMetric(metric=SPOT, usage=0.0, limit=64.0)}))
    assert verdict.status == "warn" and verdict.achievable_nodes == 4 and verdict.binding_metric == SPOT


def test_aws_is_ok_when_every_required_bucket_fits():
    verdict = _aws_verdict(_aws_plan(max_nodes=4), _aws_quotas())
    assert verdict.status == "ok" and verdict.achievable_nodes >= 4


def test_aws_with_no_readable_bucket_is_unverified():
    assert _aws_verdict(_aws_plan(), None).status == "unverified"
    assert _aws_verdict(_aws_plan(), {}).status == "unverified"


@pytest.mark.parametrize(("credit", "nodes"), [({SPOT: 16.0}, 2), (None, 1)])
def test_credit_by_quota_key_returns_the_pools_own_capacity(credit, nodes):
    """64 vCPU limit, 48 in use of which the pool holds 16: a 16 vCPU proposal fits two nodes; one without credit."""
    quotas = _aws_quotas(**{SPOT: QuotaMetric(metric=SPOT, usage=48.0, limit=64.0)})
    verdict = _aws_verdict(_aws_plan(max_nodes=5), quotas, credit)
    assert verdict.achievable_nodes == nodes and verdict.binding_metric == SPOT


def test_equivalent_evidence_reaches_the_equivalent_verdict_on_both_clouds():
    """The pd-balanced incident in each cloud's terms: one node's disk exceeds the bucket's free storage."""
    gcp = evaluate_pool_quota(_gcp_plan(disk_type="pd-balanced", disk_size_gb=500), _gcp_quotas())
    aws = _aws_verdict(
        _aws_plan(disk_size_gb=500), _aws_quotas(**{GP3: QuotaMetric(metric=GP3, usage=30.0, limit=500.0)})
    )
    assert (gcp.status, gcp.achievable_nodes) == (aws.status, aws.achievable_nodes) == ("block", 0)
    assert "470" in gcp.message and "470" in aws.message
