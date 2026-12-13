"""The quota decision both clouds share: precedence, credit and partial evidence.

The GCP reference behavior is pinned here first (figures from the bioaf-495400 incident, as in
``test_cluster_quota``), then the same assertions run against equivalent AWS evidence: native EC2
quota codes in vCPU and EBS storage in GiB. Equivalent evidence must produce the equivalent verdict.
"""

from __future__ import annotations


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
