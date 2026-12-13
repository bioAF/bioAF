"""The regional EC2 and EBS quotas a cluster pool's nodes draw on: the AWS quota taxonomy.

Pure and SDK-free, so the service-layer demand (``cluster_catalog``) and the AWS reader
(``aws_quota``) share one mapping. Codes are Service Quotas identifiers, which are also what the
console and a quota-increase request use, so an operator told ``L-34B43A08`` can act on it directly.

Checked against the AWS documentation on 2026-12-13:

- ``ec2`` ``L-1216C47A`` Running On-Demand Standard (A, C, D, H, I, M, R, T, Z) instances, in vCPU.
  Running instances count; capacity reservations count even when unused.
- ``ec2`` ``L-34B43A08`` All Standard (A, C, D, H, I, M, R, T, Z) Spot Instance Requests, in vCPU.
  Running Spot instances plus open requests still pending fulfillment.
- ``ebs`` ``L-7A658B76`` / ``L-D18FCD1D``: provisioned gp3 / gp2 storage in the region, in TiB.
  Demand is in GiB (the unit a node's root volume is sized in), so limits are converted once: 1 TiB =
  1024 GiB. Decimal GB never enters this path.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

ON_DEMAND_STANDARD_VCPU = "L-1216C47A"
SPOT_STANDARD_VCPU = "L-34B43A08"
GP3_STORAGE = "L-7A658B76"
GP2_STORAGE = "L-D18FCD1D"

# Required dimensions whose quota cannot be named: reported unchecked, never dropped from demand.
UNRESOLVED_VCPU = "EC2 vCPU (machine type not resolved)"
UNRESOLVED_STORAGE = "EBS storage (disk type not resolved)"

GIB_PER_TIB = 1024.0


@dataclass(frozen=True)
class QuotaDimension:
    code: str
    service: str  # the Service Quotas service code
    unit: str  # the unit demand and normalized limits are in
    limit_scale: float  # multiply the quota's own value by this to reach ``unit``
    volume_type: str | None = None
    spot: bool | None = None


DIMENSIONS: dict[str, QuotaDimension] = {
    ON_DEMAND_STANDARD_VCPU: QuotaDimension(ON_DEMAND_STANDARD_VCPU, "ec2", "vCPU", 1.0, spot=False),
    SPOT_STANDARD_VCPU: QuotaDimension(SPOT_STANDARD_VCPU, "ec2", "vCPU", 1.0, spot=True),
    GP3_STORAGE: QuotaDimension(GP3_STORAGE, "ebs", "GiB", GIB_PER_TIB, volume_type="gp3"),
    GP2_STORAGE: QuotaDimension(GP2_STORAGE, "ebs", "GiB", GIB_PER_TIB, volume_type="gp2"),
}

_STORAGE_BY_VOLUME_TYPE = {d.volume_type: d.code for d in DIMENSIONS.values() if d.volume_type}

# The cluster catalog's CPU families (general purpose, memory and compute optimized, x86). All bill to the
# Standard bucket. Other families (GPU, Inf, ARM-only, ...) are not pool choices and are left unresolved.
_SUPPORTED_FAMILY = re.compile(r"^(?P<family>[mrc])\d+[abdeinz]*\.")


def vcpu_quota(instance_type: str | None, spot: bool) -> str | None:
    """The Standard vCPU quota an instance of this type draws on, or None when it is not a supported family."""
    if not instance_type or not _SUPPORTED_FAMILY.match(instance_type):
        return None
    return SPOT_STANDARD_VCPU if spot else ON_DEMAND_STANDARD_VCPU


def storage_quota(volume_type: str | None) -> str | None:
    """The regional storage quota an EBS volume of this type draws on, or None when it is not modeled."""
    return _STORAGE_BY_VOLUME_TYPE.get(volume_type or "")


def per_node(
    instance_type: str, vcpus: int | None, volume_type: str, volume_size_gib: int, spot: bool
) -> tuple[dict[str, float], tuple[str, ...]]:
    """What one node consumes by quota code, and the required dimensions that could not be named.

    ``vcpus`` is the instance's total vCPU (quota counts total vCPU, not what Kubernetes can allocate).
    """
    demand: dict[str, float] = {}
    unchecked: list[str] = []
    cpu_code = vcpu_quota(instance_type, spot)
    if cpu_code and vcpus:
        demand[cpu_code] = float(vcpus)
    else:
        unchecked.append(UNRESOLVED_VCPU)
    disk_code = storage_quota(volume_type)
    if disk_code and volume_size_gib > 0:
        demand[disk_code] = float(volume_size_gib)
    else:
        unchecked.append(UNRESOLVED_STORAGE)
    return demand, tuple(unchecked)
