"""What each provider offers for the cluster's pipeline and interactive pools.

Typed metadata only: the machine and disk choices the Components page offers, the CPU and memory
behind a configured name, the provider defaults, and the conservative capacity a node can actually
allocate to workloads. No cloud calls. Catalog membership says what bioAF supports configuring, not
what a region has in stock or within quota.

GCP reproduces the choices and sizing rules bioAF has always used (GCE names, the Work Node
catalog's shapes and GCE's family naming). AWS uses native EC2 identifiers; historical GCE names are
accepted only where the Work Node catalog (or the cluster table below) maps the same CPU shape
explicitly. GPU and ARM shapes are not cluster pool choices on either cloud.
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable
from dataclasses import dataclass

from app.services.machine_types import MACHINE_TYPES, machine_type_capacity


@dataclass(frozen=True)
class MachineShape:
    """A node's total vCPU and memory (GB on GCE, GiB on EC2: each provider's own unit)."""

    name: str
    cpu: int
    memory_gb: int


@dataclass(frozen=True)
class MachineOption:
    value: str
    cpu: int
    memory_gb: int
    label: str
    description: str
    recommended: bool = False


@dataclass(frozen=True)
class DiskTypeOption:
    value: str
    label: str


@dataclass(frozen=True)
class ClusterDefaults:
    """The value each editable setting has when nothing was configured."""

    pipeline_machine_type: str
    pipeline_max_nodes: int
    pipeline_use_spot: bool
    pipeline_disk_size_gb: int
    pipeline_disk_type: str
    interactive_machine_type: str
    interactive_max_nodes: int


@dataclass(frozen=True)
class ClusterCatalog:
    provider: str
    pipeline_machines: tuple[MachineOption, ...]
    interactive_machines: tuple[MachineOption, ...]
    disk_types: tuple[DiskTypeOption, ...]
    disk_unit: str
    defaults: ClusterDefaults
    _shape: Callable[[str], tuple[int, int] | None]
    _allocatable: Callable[[MachineShape], tuple[int, int]]
    _disk_allocatable: Callable[[int], int]
    _aliases: dict[str, str]

    def shape(self, name: str | None) -> MachineShape | None:
        """The CPU and memory behind a machine name, or None when this provider cannot resolve it."""
        found = self._shape((name or "").strip())
        return MachineShape(name or "", found[0], found[1]) if found else None

    def alias(self, name: str | None) -> str | None:
        """The native machine a historical name maps to on this provider, if an explicit mapping exists."""
        return self._aliases.get((name or "").strip())

    def allocatable(self, shape: MachineShape) -> tuple[int, int]:
        """Conservative (vCPU, memory) a pod can be granted on one node of ``shape``."""
        return self._allocatable(shape)

    def disk_allocatable_gb(self, disk_size_gb: int) -> int:
        """Conservative ephemeral storage one node of this disk size can grant to pods."""
        return self._disk_allocatable(disk_size_gb)

    def disk_type_values(self) -> tuple[str, ...]:
        return tuple(d.value for d in self.disk_types)


# --- GCP ------------------------------------------------------------------------------------------


def _gce(value: str, cpu: int, mem: int, description: str, recommended: bool = False) -> MachineOption:
    return MachineOption(value, cpu, mem, f"{cpu} vCPU / {mem} GB RAM", description, recommended)


# e2 entries land before n2 equivalents so the dropdown surfaces the high-availability family first;
# e2-standard-8 is recommended because the n2 family has repeatedly stocked out for interactive
# scale-ups in us-central1-a.
_GCP_INTERACTIVE = (
    _gce("e2-standard-4", 4, 16, "Light analysis (high availability)"),
    _gce("e2-standard-8", 8, 32, "General-purpose analysis (high availability)", recommended=True),
    _gce("e2-highmem-8", 8, 64, "Large datasets (high availability)"),
    _gce("n2-standard-4", 4, 16, "Light analysis"),
    _gce("n2-standard-8", 8, 32, "General-purpose analysis"),
    _gce("n2-highmem-8", 8, 64, "Large datasets"),
    _gce("n2-highmem-16", 16, 128, "Very large datasets"),
    _gce("n2-standard-32", 32, 128, "Compute-intensive analysis"),
    _gce("n2-highmem-32", 32, 256, "Extreme memory workloads"),
)
_GCP_PIPELINE = (
    _gce("n2-highmem-8", 8, 64, "Small pipelines"),
    _gce("n2-highmem-16", 16, 128, "Standard pipelines", recommended=True),
    _gce("n2-highmem-32", 32, 256, "Large or multi-sample pipelines"),
)

# Measured allocatable (cpus, memory_gb) per GKE machine type, the Nextflow resourceLimits table.
_GKE_ALLOCATABLE: dict[str, tuple[int, int]] = {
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
# A machine outside the measured table is sized as the default pipeline machine (unchanged GCP rule).
_GKE_ALLOCATABLE_FALLBACK = (14, 110)

# Share of a GKE node's raw disk Kubernetes allocates. Measured: a 500 GB pd-standard node reports
# 339 GiB allocatable against 488 GiB capacity; kept below that ratio because a request over
# allocatable schedules nowhere.
_GKE_DISK_ALLOCATABLE_FRACTION = 0.6


def _gke_allocatable(shape: MachineShape) -> tuple[int, int]:
    return _GKE_ALLOCATABLE.get(shape.name, _GKE_ALLOCATABLE_FALLBACK)


_GCP = ClusterCatalog(
    provider="gcp",
    pipeline_machines=_GCP_PIPELINE,
    interactive_machines=_GCP_INTERACTIVE,
    disk_types=(
        DiskTypeOption("pd-standard", "Standard (HDD) - cheapest, slowest"),
        DiskTypeOption("pd-balanced", "Balanced (SSD) - ~2x cost, much faster"),
        DiskTypeOption("pd-ssd", "SSD - fastest, highest cost"),
    ),
    disk_unit="GB",
    defaults=ClusterDefaults("n2-highmem-16", 20, True, 100, "pd-standard", "e2-standard-8", 5),
    _shape=machine_type_capacity,
    _allocatable=_gke_allocatable,
    _disk_allocatable=lambda size: int(size * _GKE_DISK_ALLOCATABLE_FRACTION),
    _aliases={},
)


# --- AWS ------------------------------------------------------------------------------------------


def _ec2(value: str, cpu: int, mem: int, description: str, recommended: bool = False) -> MachineOption:
    return MachineOption(value, cpu, mem, f"{cpu} vCPU / {mem} GiB RAM", description, recommended)


_AWS_PIPELINE = (
    _ec2("r5.2xlarge", 8, 64, "Small pipelines"),
    _ec2("r5.4xlarge", 16, 128, "Standard pipelines", recommended=True),
    _ec2("r5.8xlarge", 32, 256, "Large or multi-sample pipelines"),
)
_AWS_INTERACTIVE = (
    _ec2("m5.xlarge", 4, 16, "Light analysis"),
    _ec2("m5.2xlarge", 8, 32, "General-purpose analysis", recommended=True),
    _ec2("r5.2xlarge", 8, 64, "Large datasets"),
    _ec2("r5.4xlarge", 16, 128, "Very large datasets"),
    _ec2("m5.8xlarge", 32, 128, "Compute-intensive analysis"),
    _ec2("r5.8xlarge", 32, 256, "Extreme memory workloads"),
)

# GiB of memory per vCPU in the EC2 families whose size names follow the standard ladder.
_EC2_MEMORY_PER_VCPU = {"m": 4, "r": 8, "c": 2}
# <family><generation><attributes>.<size>: attribute "g" is Graviton (ARM), so it is excluded.
_EC2_NAME = re.compile(r"^(?P<family>[mrc])(?P<gen>\d+)(?P<attrs>[abdeinz]*)\.(?P<size>large|xlarge|\d+xlarge)$")


def _ec2_shape(name: str) -> tuple[int, int] | None:
    match = _EC2_NAME.match(name)
    if not match:
        return None
    size = match["size"]
    vcpu = 2 if size == "large" else 4 * (int(size[: -len("xlarge")]) if size != "xlarge" else 1)
    return vcpu, vcpu * _EC2_MEMORY_PER_VCPU[match["family"]]


def _cluster_aliases() -> dict[str, str]:
    """Historical GCE names with an explicit CPU-shape mapping to EC2: the Work Node catalog's CPU
    rows, plus the cluster choices that catalog does not carry."""
    aliases = {mt["name"]: mt["ec2_instance_type"] for mt in MACHINE_TYPES if not mt.get("gpu")}
    aliases.update(
        {
            "n2-standard-16": "m5.4xlarge",
            "e2-standard-16": "m5.4xlarge",
            "e2-highmem-16": "r5.4xlarge",
            "n2-standard-32": "m5.8xlarge",
        }
    )
    return aliases


def _eks_allocatable(shape: MachineShape) -> tuple[int, int]:
    """Kubelet and system reservations leave less than the instance's total. This keeps at least one
    vCPU (two above 8) and 14% of memory back: above the EKS AMI's own kube-reserved and eviction
    figures for these sizes, and equal to GKE's measured table for the same shapes."""
    cpu = shape.cpu - (1 if shape.cpu <= 8 else 2)
    return max(1, cpu), max(1, math.floor(shape.memory_gb * 0.86))


def _eks_disk_allocatable(size_gib: int) -> int:
    """The EKS AMI's kubelet keeps nodefs.available<10% as a hard eviction threshold and reserves
    1 GiB of ephemeral storage, so allocatable is 90% of the root volume less 1 GiB. Not GKE's
    measured ratio: that was a pd-standard measurement and does not transfer to EBS."""
    return max(1, math.floor(size_gib * 0.9) - 1)


_AWS = ClusterCatalog(
    provider="aws",
    pipeline_machines=_AWS_PIPELINE,
    interactive_machines=_AWS_INTERACTIVE,
    disk_types=(
        DiskTypeOption("gp3", "General Purpose SSD (gp3) - baseline 3000 IOPS"),
        DiskTypeOption("gp2", "General Purpose SSD (gp2) - IOPS scale with size"),
    ),
    disk_unit="GiB",
    defaults=ClusterDefaults("r5.4xlarge", 20, True, 100, "gp3", "m5.2xlarge", 5),
    _shape=_ec2_shape,
    _allocatable=_eks_allocatable,
    _disk_allocatable=_eks_disk_allocatable,
    _aliases=_cluster_aliases(),
)

_CATALOGS = {"gcp": _GCP, "aws": _AWS}


def catalog_for(provider: str | None) -> ClusterCatalog:
    """The catalog for an installation's provider (unset means GCP, as for every legacy install)."""
    return _CATALOGS.get(provider or "gcp", _GCP)
