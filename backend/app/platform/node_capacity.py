"""Measured GKE node capacity: what Kubernetes actually allocates on the machines bioAF deploys.

Shared by the cluster catalog (services) and the Kubernetes adapter's legacy sizing path, which may
not import services. EKS sizing is the catalog's own rule, not these GKE measurements.
"""

import math

# Allocatable (cpus, memory_gb) per GKE machine type: what a task pod can actually be granted.
GKE_MACHINE_ALLOCATABLE: dict[str, tuple[int, int]] = {
    "n2-highmem-16": (14, 110),
    "n2-highmem-32": (30, 220),
    "n2-highmem-8": (7, 55),
    "n2-standard-16": (14, 55),
    "n2-standard-8": (7, 27),
    "n2-standard-4": (3, 13),
    "e2-standard-16": (14, 55),
    "e2-standard-8": (7, 27),
    "e2-highmem-16": (14, 110),
    "e2-highmem-8": (7, 55),
}

# A machine outside the measured table is sized as the default pipeline machine (n2-highmem-16).
GKE_ALLOCATABLE_FALLBACK = (14, 110)


# GKE's ephemeral-storage reservation on a boot-disk node: 10% for the eviction threshold plus
# min(50%, 6 GiB + 35%, 100 GiB) for the system, taken from a filesystem a few GiB smaller than the
# nominal disk (about 6 GiB plus 2%). Measured allocatable (pd-standard, Container-Optimized OS):
# 30 GB -> 7.8 GiB and 100 GB -> 43.8 GiB (GKE 1.36, 2026-12-16), 500 GB -> 339 GiB. The model sits
# at or just under each: a request over allocatable schedules nowhere and the failure is silent
# (pods simply stay Pending). A flat 60% held at 500 GB and overstated 100 GB by ~16 GiB.
def gke_disk_allocatable_gb(disk_size_gb: int) -> int:
    """Conservative ephemeral storage (GiB) one GKE node with this boot disk can grant to pods."""
    size = float(disk_size_gb)
    reserved = 0.1 * size + min(0.5 * size, 6 + 0.35 * size, 100)
    filesystem_overhead = 6 + 0.02 * size
    return max(0, math.floor(size - reserved - filesystem_overhead))
