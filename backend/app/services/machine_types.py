"""Curated machine type catalog for work nodes (ADR-034, ADR-043).

Machine type names map directly to GCE machine types for non-GPU entries (and via
``gce_machine_type`` for GPU entries). ``ec2_instance_type`` carries the AWS
equivalent the EC2 work-node provider launches (CPU/memory matched; the GPU rows
map to the nearest single-accelerator EC2 family). GPU entries include accelerator
metadata for the GCE API; on AWS the GPU ships with the instance type, so the
accelerator fields are GCE-only.
"""

MACHINE_TYPES: list[dict] = [
    {
        "name": "e2-standard-4",
        "category": "standard",
        "cpu": 4,
        "memory_gb": 16,
        "gpu": None,
        "ec2_instance_type": "m5.xlarge",
        "description": "Light analysis, data wrangling (high availability)",
    },
    {
        "name": "e2-standard-8",
        "category": "standard",
        "cpu": 8,
        "memory_gb": 32,
        "gpu": None,
        "ec2_instance_type": "m5.2xlarge",
        "description": "General-purpose analysis (high availability)",
    },
    {
        "name": "n2-standard-4",
        "category": "standard",
        "cpu": 4,
        "memory_gb": 16,
        "gpu": None,
        "ec2_instance_type": "m5.xlarge",
        "description": "Light analysis, data wrangling",
    },
    {
        "name": "n2-standard-8",
        "category": "standard",
        "cpu": 8,
        "memory_gb": 32,
        "gpu": None,
        "ec2_instance_type": "m5.2xlarge",
        "description": "General-purpose analysis",
    },
    {
        "name": "e2-highmem-8",
        "category": "high-memory",
        "cpu": 8,
        "memory_gb": 64,
        "gpu": None,
        "ec2_instance_type": "r5.2xlarge",
        "description": "Large datasets, Seurat integration (high availability)",
    },
    {
        "name": "n2-highmem-8",
        "category": "high-memory",
        "cpu": 8,
        "memory_gb": 64,
        "gpu": None,
        "ec2_instance_type": "r5.2xlarge",
        "description": "Large datasets, Seurat integration",
    },
    {
        "name": "n2-highmem-16",
        "category": "high-memory",
        "cpu": 16,
        "memory_gb": 128,
        "gpu": None,
        "ec2_instance_type": "r5.4xlarge",
        "description": "Very large datasets, multi-sample integration",
    },
    {
        "name": "n2-highmem-32",
        "category": "high-memory",
        "cpu": 32,
        "memory_gb": 256,
        "gpu": None,
        "ec2_instance_type": "r5.8xlarge",
        "description": "Extreme memory workloads",
    },
    {
        "name": "n1-standard-8-nvidia-tesla-t4",
        "category": "gpu",
        "cpu": 8,
        "memory_gb": 30,
        "gpu": "NVIDIA Tesla T4",
        "gce_machine_type": "n1-standard-8",
        "accelerator_type": "nvidia-tesla-t4",
        "accelerator_count": 1,
        "ec2_instance_type": "g4dn.2xlarge",
        "description": "scVI, rapids-singlecell, light deep learning",
    },
    {
        "name": "n1-standard-16-nvidia-tesla-v100",
        "category": "gpu",
        "cpu": 16,
        "memory_gb": 60,
        "gpu": "NVIDIA Tesla V100",
        "gce_machine_type": "n1-standard-16",
        "accelerator_type": "nvidia-tesla-v100",
        "accelerator_count": 1,
        "ec2_instance_type": "p3.2xlarge",
        "description": "Heavy deep learning, large-scale model training",
    },
]

MACHINE_TYPE_NAMES: set[str] = {mt["name"] for mt in MACHINE_TYPES}


def get_machine_type(name: str) -> dict | None:
    for mt in MACHINE_TYPES:
        if mt["name"] == name:
            return mt
    return None


# Memory-per-vCPU ratio (GB) for the standard GCE machine families, used to size
# machine types that are not in the curated catalog above.
_FAMILY_MEM_PER_VCPU = {"standard": 4, "highmem": 8, "highcpu": 1}


def machine_type_capacity(name: str) -> tuple[int, int] | None:
    """Return (vCPU, memory_gb) for a GCE machine type.

    Prefers the curated catalog, then falls back to parsing the standard
    `{family}-{class}-{vcpu}` naming (e.g. n2-highmem-16). Returns None when the
    name cannot be interpreted.
    """
    mt = get_machine_type(name)
    if mt:
        return mt["cpu"], mt["memory_gb"]
    parts = (name or "").split("-")
    if len(parts) >= 3 and parts[-1].isdigit():
        vcpu = int(parts[-1])
        per_vcpu = _FAMILY_MEM_PER_VCPU.get(parts[-2])
        if per_vcpu and vcpu > 0:
            return vcpu, vcpu * per_vcpu
    return None


# --- One resolution for the list, the launch and the record (step 11, stage 3) -------------------

from dataclasses import dataclass  # noqa: E402

# Native EC2 shapes outside the standard m/r ladder that the cluster catalog parses (GiB, GPU model, count).
_EC2_ACCELERATED: dict[str, tuple[int, int, str, int]] = {
    "g4dn.2xlarge": (8, 32, "NVIDIA Tesla T4", 1),
    "p3.2xlarge": (8, 61, "NVIDIA Tesla V100", 1),
}


@dataclass(frozen=True)
class MachineResolution:
    """What a catalog choice is on one provider: the native machine a launch requests, and whether
    it can be offered at all. ``cpu``/``memory_gb`` are the advertised catalog figures; ``native_*``
    are the machine's own totals in the provider's unit (GB on GCE, GiB on EC2)."""

    name: str
    provider: str
    available: bool
    native_type: str
    native_cpu: int
    native_memory: int
    memory_unit: str
    gpu_model: str | None
    gpu_count: int
    accelerator_type: str | None = None
    unavailable_reason: str | None = None

    def allocation(self) -> dict:
        """The allocation a launch records (shown in history even after the catalog changes)."""
        record = {
            "provider": self.provider,
            "native_type": self.native_type,
            "cpu": self.native_cpu,
            "memory": self.native_memory,
            "memory_unit": self.memory_unit,
            "gpu_count": self.gpu_count,
        }
        if self.gpu_model:
            record["gpu_model"] = self.gpu_model
        if self.accelerator_type:
            record["accelerator_type"] = self.accelerator_type
        return record


def _ec2_native_shape(native: str) -> tuple[int, int, str | None, int] | None:
    if native in _EC2_ACCELERATED:
        return _EC2_ACCELERATED[native]
    from app.services.cluster_catalog import _ec2_shape

    shape = _ec2_shape(native)
    return (shape[0], shape[1], None, 0) if shape else None


def resolve_machine(name: str, provider: str) -> MachineResolution | None:
    """The catalog choice ``name`` on ``provider`` ("gcp" or "aws"); None when it is not in the catalog.

    On AWS a mapping is available only when the native machine has at least the advertised vCPUs and
    memory and the same GPU model and count. A smaller machine, a different GPU class or an unknown
    native shape is unavailable: it is never shrunk or replaced. GPU drivers are not part of this
    decision (the images install none on either cloud; see the operator documentation).
    """
    mt = get_machine_type(name)
    if mt is None:
        return None
    gpu = mt.get("gpu")
    count = int(mt.get("accelerator_count", 1)) if gpu else 0
    if provider != "aws":
        return MachineResolution(
            name=name,
            provider="gcp",
            available=True,
            native_type=mt.get("gce_machine_type", name),
            native_cpu=mt["cpu"],
            native_memory=mt["memory_gb"],
            memory_unit="GB",
            gpu_model=gpu,
            gpu_count=count,
            accelerator_type=mt.get("accelerator_type"),
        )
    native = mt.get("ec2_instance_type") or ""
    shape = _ec2_native_shape(native)
    if shape is None:
        return MachineResolution(name, "aws", False, native, 0, 0, "GiB", gpu, count, None, "no_native_shape")
    cpu, memory, native_gpu, native_count = shape
    reason = None
    if cpu < mt["cpu"]:
        reason = "fewer_vcpus_than_advertised"
    elif memory < mt["memory_gb"]:
        reason = "less_memory_than_advertised"
    elif (native_gpu, native_count) != (gpu, count):
        reason = "different_gpu"
    return MachineResolution(
        name=name,
        provider="aws",
        available=reason is None,
        native_type=native,
        native_cpu=cpu,
        native_memory=memory,
        memory_unit="GiB",
        gpu_model=native_gpu,
        gpu_count=native_count,
        unavailable_reason=reason,
    )


def offered_machines(provider: str) -> list[MachineResolution]:
    """The catalog as offered on ``provider``, in catalog order. On AWS, choices that resolve to the same
    native machine are shown once (the first); the others are still accepted by a launch."""
    shown: list[MachineResolution] = []
    seen: set[str] = set()
    for mt in MACHINE_TYPES:
        resolved = resolve_machine(mt["name"], provider)
        if resolved is None:
            continue
        if provider == "aws" and resolved.available:
            if resolved.native_type in seen:
                continue
            seen.add(resolved.native_type)
        shown.append(resolved)
    return shown


def work_node_provider() -> str:
    """The provider the installation's Work Nodes run on ("aws" or "gcp")."""
    from app.platform.cloud_provider import backend_for

    return "aws" if backend_for("work_node") == "ec2" else "gcp"


# -- Availability on the deployment (one decision for listing and launch) ------------------------------------

# Offerings read per (target, machine) are reused for this long: scoped to the exact target, never across.
OFFERING_CACHE_SECONDS = 300
_OFFERINGS: dict[tuple, tuple[float, frozenset[str] | None]] = {}


def offering_spec(resolved: MachineResolution) -> dict:
    """The machine facts an offering read needs (the native type and, for GCE, its accelerator)."""
    spec = {"native_machine_type": resolved.native_type}
    if resolved.accelerator_type:
        spec["accelerator_type"] = resolved.accelerator_type
    return spec


async def offered_zones(adapter, resolved: MachineResolution, target, *, fresh: bool = False) -> frozenset[str] | None:
    """The target's zones that offer ``resolved`` (None when the provider cannot say), the one offering
    decision for the machine listing and a launch's candidate zones. Bounded: one provider read per
    (target, machine) every ``OFFERING_CACHE_SECONDS``."""
    import time

    key = (
        target.provider,
        target.location,
        target.region,
        tuple(p.key for p in target.placements),
        resolved.native_type,
        resolved.accelerator_type,
    )
    cached = _OFFERINGS.get(key)
    # The cache serves the listing; a launch (``fresh``) reads again for its own attempt and refreshes it.
    if not fresh and cached is not None and time.monotonic() - cached[0] < OFFERING_CACHE_SECONDS:
        return cached[1]
    found = await adapter.offered_zones(offering_spec(resolved), target)
    value = frozenset(found) if found is not None else None
    _OFFERINGS[key] = (time.monotonic(), value)
    return value


@dataclass(frozen=True)
class Eligibility:
    """The placements of a target where a machine can launch now, and why none can (``reason``)."""

    placements: tuple
    reason: str | None = None

    @property
    def eligible(self) -> bool:
        return bool(self.placements)


async def eligible_placements(
    adapter, resolved: MachineResolution | None, target, *, spec: dict | None = None, fresh: bool = False
) -> Eligibility:
    """The one decision of where a machine can launch on ``target``: the catalog's verdict, then the
    provider's offerings, read through ``offered_zones`` (``fresh``: read again for a launch, not served
    from the listing's cache). ``resolved`` None: a direct spec, read for exactly what it asks. An
    unreadable offering keeps every placement; the provider's own refusal of a request is then
    authoritative. The machine listing and a launch's candidate zones both decide here."""
    if resolved is not None and not resolved.available:
        return Eligibility((), resolved.unavailable_reason)
    if resolved is not None:
        zones = await offered_zones(adapter, resolved, target, fresh=fresh)
    else:
        found = await adapter.offered_zones(spec or {}, target)
        zones = frozenset(found) if found is not None else None
    placements = tuple(p for p in target.placements if zones is None or p.zone is None or p.zone in zones)
    return Eligibility(placements, None if placements else "not_offered")


async def launch_eligibility(adapter, vm_spec: dict, target) -> Eligibility:
    """Where this launch's machine can be placed, revalidated for the launch (``eligible_placements``)."""
    resolved = resolve_machine(vm_spec.get("machine_type") or "", work_node_provider())
    if resolved is None or resolved.native_type != vm_spec.get("native_machine_type"):
        return await eligible_placements(adapter, None, target, spec=vm_spec, fresh=True)
    return await eligible_placements(adapter, resolved, target, fresh=True)


async def availability_on(adapter, resolved: MachineResolution, target) -> tuple[bool, str | None]:
    """Whether ``resolved`` can launch on ``target`` now, for the machine listing (``eligible_placements``)."""
    eligibility = await eligible_placements(adapter, resolved, target)
    return eligibility.eligible, eligibility.reason
