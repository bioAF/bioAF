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

from app.adapters.compute import ec2_quota
from app.services.cluster_quota import PoolPlan, QuotaDemand, gce_demand
from app.platform.node_capacity import (
    GKE_ALLOCATABLE_FALLBACK,
    GKE_MACHINE_ALLOCATABLE,
    gke_disk_allocatable_gb,
)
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
    _quota_demand: Callable[["ClusterCatalog", PoolPlan, dict], QuotaDemand]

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

    def quota_demand(self, plan: PoolPlan, quotas: dict) -> QuotaDemand:
        """What one node of ``plan`` (native terms) consumes by this provider's quota keys."""
        return self._quota_demand(self, plan, quotas)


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


def _gke_allocatable(shape: MachineShape) -> tuple[int, int]:
    return GKE_MACHINE_ALLOCATABLE.get(shape.name, GKE_ALLOCATABLE_FALLBACK)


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
    _disk_allocatable=gke_disk_allocatable_gb,
    _aliases={},
    _quota_demand=lambda _catalog, plan, quotas: gce_demand(plan, quotas),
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


# Share of an EBS root volume its filesystem offers, kept below the measured 29.93/30 (EKS AMI, 2026-12-17).
_EKS_FILESYSTEM_SHARE = 0.99


def _eks_disk_allocatable(size_gib: int) -> int:
    """The EKS AMI's kubelet keeps nodefs.available<10% as a hard eviction threshold and reserves
    1 GiB of ephemeral storage, so allocatable is 90% of the root filesystem less 1 GiB, and the
    filesystem is a little smaller than the volume. Measured: a 30 GiB volume reports 29.93 GiB of
    capacity and 25.93 GiB allocatable. Taking 90% of the nominal volume asked for more than a node
    grants (107 GiB of about 106.75 on 120 GiB), and no task scheduled."""
    return max(1, math.floor(size_gib * _EKS_FILESYSTEM_SHARE * 0.9 - 1))


def _ec2_quota_demand(catalog: ClusterCatalog, plan: PoolPlan, quotas: dict) -> QuotaDemand:
    """Total vCPU from the catalog's shape (not pod-allocatable capacity) and the root volume in GiB."""
    shape = catalog.shape(plan.machine_type)
    per_node, unchecked = ec2_quota.per_node(
        plan.machine_type, shape.cpu if shape else None, plan.disk_type, plan.disk_size_gb, plan.use_spot
    )
    return QuotaDemand(per_node, unchecked)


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
    _quota_demand=_ec2_quota_demand,
)

_CATALOGS = {"gcp": _GCP, "aws": _AWS}


def catalog_for(provider: str | None) -> ClusterCatalog:
    """The catalog for an installation's provider (unset means GCP, as for every legacy install)."""
    return _CATALOGS.get(provider or "gcp", _GCP)
