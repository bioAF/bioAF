"""Measured GKE node capacity: what Kubernetes actually allocates on the machines bioAF deploys.

Shared by the cluster catalog (services) and the Kubernetes adapter's legacy sizing path, which may
not import services. EKS sizing is the catalog's own rule, not these GKE measurements.
"""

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

# Share of a GKE node's raw disk Kubernetes allocates. Measured, not assumed: a 500 GB pd-standard
# node reports 339 GiB allocatable against 488 GiB capacity. Deliberately below that ratio, because a
# request over allocatable schedules nowhere and the failure is silent (pods simply stay Pending).
GKE_DISK_ALLOCATABLE_FRACTION = 0.6
