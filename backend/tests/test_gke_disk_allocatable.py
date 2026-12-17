"""GKE pipeline nodes are sized from what Kubernetes actually allocates for ephemeral storage.

GKE's reservation is not a flat share of the disk: it keeps 10% for the eviction threshold plus
min(50%, 6 GiB + 35%, 100 GiB) for the system, taken from a filesystem a few GiB smaller than the
disk. The old flat 60% held on a 500 GB node and overstated a 100 GB one by ~16 GiB, so a default
pool's tasks requested 60 GB against 43.8 GiB and never scheduled (blackbird, run 12).
"""

from __future__ import annotations

import re

import pytest

from app.adapters.compute.kubernetes import KubernetesComputeProvider
from app.adapters.job_specs import PipelinePoolCapacity
from app.platform.node_capacity import gke_disk_allocatable_gb
from app.services.cluster_catalog import catalog_for

GIB = 1024**3

# Measured on GKE nodes (pd-standard, Container-Optimized OS): nominal disk GB -> allocatable GiB.
MEASURED_ALLOCATABLE_GIB = {
    30: 8397760472 / GIB,  # blackbird bioaf-system, GKE 1.36, 2026-12-16
    100: 47060071478 / GIB,  # blackbird bioaf-interactive, GKE 1.36, 2026-12-16
    500: 339,  # the 500 GB pipelines node behind runs 43-45
}


@pytest.mark.parametrize("disk_gb", sorted(MEASURED_ALLOCATABLE_GIB))
def test_the_model_never_exceeds_what_a_measured_node_allocates(disk_gb):
    measured = MEASURED_ALLOCATABLE_GIB[disk_gb]
    modelled = gke_disk_allocatable_gb(disk_gb)
    assert modelled <= measured, f"{disk_gb} GB: modelled {modelled} > measured {measured:.1f} GiB"
    # Close enough not to waste the disk the operator paid for.
    assert modelled >= measured - 5, f"{disk_gb} GB: modelled {modelled} wastes {measured - modelled:.1f} GiB"


def test_the_catalog_and_the_legacy_path_share_one_gke_rule():
    for disk_gb in (50, 100, 150, 200, 300, 500, 1000):
        assert catalog_for("gcp").disk_allocatable_gb(disk_gb) == gke_disk_allocatable_gb(disk_gb)


def _disk_request_gb(cfg: str) -> int:
    m = re.search(r'process\.disk = \{ "(\d+)\.GB" \}', cfg)
    assert m, cfg
    return int(m.group(1))


def _config(**kw) -> str:
    return KubernetesComputeProvider._build_nextflow_k8s_config(
        namespace="bioaf-pipelines", has_gcs_secret=False, pipeline_machine_type="n2-highmem-16", **kw
    )


@pytest.mark.parametrize("disk_gb", [100, 150, 200])
def test_a_task_on_a_default_or_mid_size_gke_pool_requests_what_fits(disk_gb):
    """The reviewer's sizes: 100, 150 and 200 GB all requested more than GKE allocates."""
    pool = PipelinePoolCapacity(cpus=14, memory_gb=110, disk_allocatable_gb=gke_disk_allocatable_gb(disk_gb))
    for cfg in (_config(pipeline_pool=pool), _config(pipeline_disk_gb=disk_gb)):
        request = _disk_request_gb(cfg)
        # GKE's own reservation on the nominal size is an upper bound on what the node can grant.
        nominal_ceiling = disk_gb - 0.1 * disk_gb - min(0.5 * disk_gb, 6 + 0.35 * disk_gb, 100)
        assert request <= nominal_ceiling
    if disk_gb == 100:
        assert request <= MEASURED_ALLOCATABLE_GIB[100]


@pytest.mark.parametrize("disk_gb", [300, 500, 1000])
def test_large_gke_pools_keep_the_genome_scale_request(disk_gb):
    """The protection against two genome-scale steps sharing one node's disk is unchanged."""
    pool = PipelinePoolCapacity(cpus=14, memory_gb=110, disk_allocatable_gb=gke_disk_allocatable_gb(disk_gb))
    assert _disk_request_gb(_config(pipeline_pool=pool)) == 120
    assert _disk_request_gb(_config(pipeline_disk_gb=disk_gb)) == 120


# --- EKS (live, AWS throwaway, 2026-12-17) ---------------------------------------------------------
#
# A node grants 90% of its root filesystem minus 1 GiB, and the filesystem is a little smaller than the
# volume (30 GiB volume: 29.93 GiB capacity, 25.93 GiB allocatable). A rule taking 90% of the nominal
# volume asked for 107 GiB on a 120 GiB pool where about 106.75 GiB exists, so no task ever scheduled.
EKS_MEASURED_ALLOCATABLE_GIB = {30: 25.93}
EKS_FILESYSTEM_SHARE = 29.93 / 30


@pytest.mark.parametrize("volume_gib", [30, 50, 100, 120, 200, 500, 1000])
def test_the_eks_request_fits_what_a_node_of_that_volume_allocates(volume_gib):
    allocatable = volume_gib * EKS_FILESYSTEM_SHARE * 0.9 - 1
    if volume_gib in EKS_MEASURED_ALLOCATABLE_GIB:
        allocatable = EKS_MEASURED_ALLOCATABLE_GIB[volume_gib]
    modelled = catalog_for("aws").disk_allocatable_gb(volume_gib)
    assert modelled <= allocatable, f"{volume_gib} GiB: modelled {modelled} > {allocatable:.2f} GiB allocatable"
    assert modelled >= allocatable - 0.02 * volume_gib - 1, f"{volume_gib} GiB: modelled {modelled} wastes too much"
