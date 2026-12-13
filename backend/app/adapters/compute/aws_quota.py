"""Read the AWS evidence the shared quota decision needs: applied limits, current usage and the pipeline
pool's own consumption, for the configured account and region.

The decision itself is ``cluster_quota.evaluate_demand``; this module only measures. Every dimension
stands alone: one that cannot be measured completely is left out of the result (the evaluator then reports
it unchecked), never reported as zero usage or as an unlimited quota.

- **Limits** come from Service Quotas ``GetServiceQuota`` (the account's applied value). A quota with no
  applied value, an error reason or a value of an unexpected shape is unchecked. Published defaults are
  never substituted. EBS storage limits are TiB and are converted once to GiB.
- **Usage** follows the quota's advertised ``UsageMetric`` through CloudWatch ``GetMetricData`` only when it is
  EC2's documented vCPU ``ResourceCount`` for the quota's own class; EBS storage has no documented usage
  metric. Empty data, a non-complete status or a sample older than the freshness bound is not usage. Otherwise
  a bounded inventory of the whole region is counted, including resources unrelated to bioAF: running
  On-Demand instances (AWS does not count pending ones) and every unused slot of an active capacity
  reservation; running Spot instances and open Spot requests (a Spot instance still pending leaves Spot
  uncertain); every provisioned gp2/gp3 volume, attached or not. An incomplete enumeration leaves the
  dimension unchecked.
- **Credit** follows the identity-verified pipeline node group to its Auto Scaling groups, every instance they
  name and those instances' own volumes, by each resource's actual type, capacity class and volume type. A
  node in a capacity reservation and a volume kept on termination stay charged after a replacement, so they
  are not credited. Against an inventory, each pool resource must appear exactly as the pool read describes it
  (same quota and amount) or the dimensions involved are unchecked. Against a metric sample, a node pending,
  departing, not InService, or launched near the sample may or may not be in it, so that dimension is measured
  by inventory instead. When the group cannot be verified or read, no dimension is reported.

Pure of the event loop: ``collect`` is blocking and runs off-loop under the caller's deadline.
"""

from __future__ import annotations

import logging
import threading
from contextlib import contextmanager
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from app.adapters.compute import ec2_quota
from app.adapters.credentials.blocking import SingleFlightBlocking
from app.adapters.models import QuotaMetric, RegionalQuotas
from app.platform.eks_identity import SNAPSHOT_KEY, verify_cluster

logger = logging.getLogger("bioaf.adapters.compute.aws_quota")


@dataclass(frozen=True)
class AwsQuotaBudgets:
    """Bounds for one quota read (plan step 07 engineering budgets; measured values are in its record)."""

    overall_seconds: float = 20.0  # including credential acquisition
    concurrent_reads: int = 2  # per installation
    max_pages: int = 20  # per paginated listing
    max_items: int = 10_000  # per paginated listing
    usage_max_age_seconds: float = 900.0  # a usage sample older than this is stale
    metric_period_seconds: int = 60
    # A resource launched this close to (or after) the usage sample may not be in it, so it is not credited.
    metric_inclusion_lag_seconds: float = 60.0
    limit_cache_seconds: float = 300.0


DEFAULT_BUDGETS = AwsQuotaBudgets()

# Instance families by quota class. Standard families bill to the two Standard vCPU quotas; the others have
# their own quotas. A family in neither set cannot be placed in a bucket, so an inventory containing one is
# incomplete for vCPU rather than silently attributed.
_STANDARD_FAMILIES = frozenset({"a", "c", "d", "h", "i", "im", "is", "m", "r", "t", "z"})
_OTHER_FAMILIES = frozenset({"dl", "f", "g", "gr", "hpc", "inf", "mac", "p", "trn", "u", "vt", "x"})

_COUNTED_INSTANCE_STATES = ("pending", "running")


class QuotaReadIncomplete(Exception):
    """An enumeration or read could not be completed within its bounds."""

    def __init__(self, category: str):
        super().__init__(category)
        self.category = category


@dataclass
class _Deadline:
    at: float

    def check(self) -> None:
        if time.monotonic() >= self.at:
            raise QuotaReadIncomplete("deadline")


def _family_letters(instance_type: str) -> str:
    head = (instance_type or "").split(".", 1)[0]
    letters = ""
    for ch in head:
        if ch.isdigit():
            break
        letters += ch
    return letters.rstrip("-")


def instance_quota_class(instance_type: str) -> str | None:
    """``standard``, ``other`` or None when the type's quota bucket is not known."""
    family = _family_letters(instance_type)
    if family in _OTHER_FAMILIES or family.startswith("u-"):
        return "other"
    if family in _STANDARD_FAMILIES:
        return "standard"
    return None


def _cpu_code(spot: bool) -> str:
    return ec2_quota.SPOT_STANDARD_VCPU if spot else ec2_quota.ON_DEMAND_STANDARD_VCPU


def _error_code(exc: BaseException) -> str:
    response = getattr(exc, "response", None) or {}
    return str((response.get("Error") or {}).get("Code") or "")


def failure_category(exc: BaseException) -> str:
    """A stable, secret-free category for an SDK failure."""
    if isinstance(exc, QuotaReadIncomplete):
        return exc.category
    from app.adapters.credentials.aws import AwsCredentialsProvider

    provider = AwsCredentialsProvider()
    if provider.is_permission_denied(exc):
        return "denied"
    code = _error_code(exc)
    if code in {"Throttling", "ThrottlingException", "TooManyRequestsException", "RequestLimitExceeded"}:
        return "throttled"
    if code in {"NoSuchResourceException"}:
        return "no_applied_value"
    kind = provider.credential_failure_kind(exc)
    if kind:
        return kind
    return "unavailable"


# Operator next steps by category (bounded, no provider payloads).
_REMEDIATION = {
    "denied": "grant the read through ./install-aws.sh --reconcile-permissions (servicequotas:GetServiceQuota, "
    "cloudwatch:GetMetricData)",
    "throttled": "retry later",
    "no_applied_value": "the quota has no applied value in this account and region",
    "stale": "the usage metric has no recent sample",
    "incomplete": "the inventory could not be listed completely within bounds",
    "deadline": "the read did not finish within its time budget",
    "inconsistent": "the pool's resources and the usage sample disagree; retry",
    "busy": "other quota reads are still running; retry",
    "account_mismatch": "the credentials' account is not the configured aws_account_id",
    "auth": "the instance role's credentials were rejected or expired",
    "timeout": "retry later",
    "transport": "the AWS API could not be reached",
}

_logged: dict[tuple[str, str], float] = {}
_LOG_INTERVAL_SECONDS = 600.0


def note_unchecked(dimension: str, category: str) -> None:
    """Log a dimension left unchecked, at most once per interval per (dimension, category)."""
    key = (dimension, category)
    now = time.monotonic()
    if now - _logged.get(key, -_LOG_INTERVAL_SECONDS) < _LOG_INTERVAL_SECONDS:
        return
    _logged[key] = now
    logger.warning(
        "AWS quota %s left unchecked (%s): %s",
        dimension,
        category,
        _REMEDIATION.get(
            category,
            "the cluster is not the one this installation recorded; nothing is credited until it matches"
            if category.startswith("identity_")
            else "see the logs",
        ),
    )


# --- paging -----------------------------------------------------------------------------------------


def _pages(call: Callable[..., dict], result_key: str, budgets: AwsQuotaBudgets, deadline: _Deadline, **params):
    """Every item of a NextToken-paginated listing, or QuotaReadIncomplete past the page or item bound."""
    items: list[dict] = []
    token = None
    for _ in range(budgets.max_pages):
        deadline.check()
        response = call(**params, **({"NextToken": token} if token else {}))
        if result_key == "Reservations":
            for reservation in response.get("Reservations") or []:
                items.extend(reservation.get("Instances") or [])
        else:
            items.extend(response.get(result_key) or [])
        if len(items) > budgets.max_items:
            raise QuotaReadIncomplete("incomplete")
        token = response.get("NextToken")
        if not token:
            return items
    raise QuotaReadIncomplete("incomplete")


# --- limits -----------------------------------------------------------------------------------------


@dataclass
class _LimitCache:
    entries: dict[tuple, tuple[float, dict]] = field(default_factory=dict)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def get(self, key: tuple, ttl: float) -> dict | None:
        with self.lock:
            found = self.entries.get(key)
            if found and time.monotonic() - found[0] < ttl:
                return found[1]
            return None

    def put(self, key: tuple, value: dict) -> None:
        with self.lock:
            self.entries[key] = (time.monotonic(), value)

    def clear(self, scope: tuple) -> None:
        with self.lock:
            for key in [k for k in self.entries if k[: len(scope)] == scope]:
                del self.entries[key]


limit_cache = _LimitCache()


@dataclass(frozen=True)
class _Limit:
    value: float  # in the dimension's unit
    unit: str | None
    usage_metric: dict | None


def _read_limit(servicequotas, dim: ec2_quota.QuotaDimension) -> _Limit:
    quota = servicequotas.get_service_quota(ServiceCode=dim.service, QuotaCode=dim.code).get("Quota") or {}
    if quota.get("QuotaCode") not in (None, dim.code) or quota.get("ErrorReason"):
        raise QuotaReadIncomplete("no_applied_value")
    value = quota.get("Value")
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        raise QuotaReadIncomplete("no_applied_value")
    return _Limit(float(value) * dim.limit_scale, quota.get("Unit"), quota.get("UsageMetric"))


# --- admission ---------------------------------------------------------------------------------------

# Identical reads in flight are coalesced; the work is owned until it settles (step 05's runner).
reads = SingleFlightBlocking("aws-quota-read")

_slots = threading.BoundedSemaphore(DEFAULT_BUDGETS.concurrent_reads)


@contextmanager
def read_slot(timeout: float):
    """One of the installation's concurrent read slots, held by the blocking work itself until it exits."""
    if not _slots.acquire(timeout=max(0.0, timeout)):
        raise QuotaReadIncomplete("busy")
    try:
        yield
    finally:
        _slots.release()


# --- usage from the advertised metric ------------------------------------------------------------------

# The only usage metric shape accepted: EC2's documented vCPU ResourceCount for the quota's own class. EBS
# storage has no documented usage metric, so its usage always comes from the volume inventory.
_VCPU_METRIC_CLASS = {
    ec2_quota.ON_DEMAND_STANDARD_VCPU: "Standard/OnDemand",
    ec2_quota.SPOT_STANDARD_VCPU: "Standard/Spot",
}


def _suitable_metric(dim: ec2_quota.QuotaDimension, metric: dict | None) -> dict | None:
    """The advertised usage metric when it provably counts this quota's vCPU; None otherwise (use inventory)."""
    if not metric or dim.unit != "vCPU":
        return None
    dimensions = metric.get("MetricDimensions") or {}
    if (
        metric.get("MetricNamespace") != "AWS/Usage"
        or metric.get("MetricName") != "ResourceCount"
        or dimensions.get("Service") != "EC2"
        or dimensions.get("Type") != "Resource"
        or dimensions.get("Resource") != "vCPU"
        or dimensions.get("Class") != _VCPU_METRIC_CLASS.get(dim.code)
        or metric.get("MetricStatisticRecommendation") not in (None, "Maximum")
    ):
        return None
    return metric


def _metric_usage(
    cloudwatch, metric: dict, now: datetime, budgets: AwsQuotaBudgets, deadline: _Deadline
) -> tuple[float, datetime]:
    """The latest sample of the advertised metric within the freshness bound, and its period start."""
    window = timedelta(seconds=budgets.usage_max_age_seconds)
    query = {
        "Id": "usage",
        "MetricStat": {
            "Metric": {
                "Namespace": metric["MetricNamespace"],
                "MetricName": metric["MetricName"],
                "Dimensions": [
                    {"Name": k, "Value": v} for k, v in sorted((metric.get("MetricDimensions") or {}).items())
                ],
            },
            "Period": budgets.metric_period_seconds,
            "Stat": "Maximum",
        },
        "ReturnData": True,
    }
    samples: list[tuple[datetime, float]] = []
    token = None
    for _ in range(budgets.max_pages):
        deadline.check()
        response = cloudwatch.get_metric_data(
            MetricDataQueries=[query],
            StartTime=now - window,
            EndTime=now,
            ScanBy="TimestampDescending",
            **({"NextToken": token} if token else {}),
        )
        results = [r for r in response.get("MetricDataResults") or [] if r.get("Id") == "usage"]
        if len(results) != 1:
            raise QuotaReadIncomplete("incomplete")
        result = results[0]
        timestamps, values = result.get("Timestamps") or [], result.get("Values") or []
        if len(timestamps) != len(values):
            raise QuotaReadIncomplete("incomplete")
        samples.extend(zip(timestamps, values))
        status = result.get("StatusCode")
        token = response.get("NextToken")
        if status == "Complete" and not token:
            break
        if status not in ("Complete", "PartialData") or not token:
            raise QuotaReadIncomplete("incomplete")
    else:
        raise QuotaReadIncomplete("incomplete")
    if not samples:
        raise QuotaReadIncomplete("stale")
    at, value = max(samples, key=lambda s: s[0])
    at = _aware(at)
    if (now - at).total_seconds() > budgets.usage_max_age_seconds or value is None or value < 0:
        raise QuotaReadIncomplete("stale")
    return float(value), at


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


# --- the region's inventory --------------------------------------------------------------------------


@dataclass
class _Inventory:
    """What the region's inventory counts against each quota, which dimensions it could not complete, and
    each counted resource's (quota code, amount), for reconciling the pool's own resources against it."""

    usage: dict[str, float]
    unknown: set[str]
    resources: dict[str, tuple[str, float]]


def _vcpus_by_type(ec2, types: Iterable[str], budgets: AwsQuotaBudgets, deadline: _Deadline) -> dict[str, int]:
    """Default vCPU of each instance type (the quota's measure)."""
    wanted = sorted({t for t in types if t})
    found: dict[str, int] = {}
    for start in range(0, len(wanted), 100):
        for item in _pages(
            ec2.describe_instance_types,
            "InstanceTypes",
            budgets,
            deadline,
            InstanceTypes=wanted[start : start + 100],
        ):
            vcpus = (item.get("VCpuInfo") or {}).get("DefaultVCpus")
            if item.get("InstanceType") and isinstance(vcpus, int):
                found[item["InstanceType"]] = vcpus
    if set(wanted) - set(found):
        raise QuotaReadIncomplete("incomplete")
    return found


def _instance_vcpu_inventory(ec2, budgets: AwsQuotaBudgets, deadline: _Deadline) -> _Inventory:
    """Standard vCPU usage of the whole region.

    On-Demand: running instances (AWS does not count pending, stopping or stopped ones) plus every unused slot
    of an active capacity reservation (an occupied slot is its running instance). Spot: running Spot instances
    plus open requests pending fulfillment; a Spot instance still pending makes the Spot count uncertain.
    """
    instances = _pages(
        ec2.describe_instances,
        "Reservations",
        budgets,
        deadline,
        Filters=[{"Name": "instance-state-name", "Values": ["pending", "running"]}],
    )
    reservations = _pages(
        ec2.describe_capacity_reservations,
        "CapacityReservations",
        budgets,
        deadline,
        Filters=[{"Name": "state", "Values": ["active"]}],
    )
    pending_spot = _pages(
        ec2.describe_spot_instance_requests,
        "SpotInstanceRequests",
        budgets,
        deadline,
        Filters=[{"Name": "state", "Values": ["open"]}],
    )
    pending_types = [str((r.get("LaunchSpecification") or {}).get("InstanceType") or "") for r in pending_spot]
    if any(not t for t in pending_types):
        raise QuotaReadIncomplete("incomplete")
    all_types = [str(i.get("InstanceType") or "") for i in instances] + [
        str(r.get("InstanceType") or "") for r in reservations
    ]
    vcpus = _vcpus_by_type(ec2, [*all_types, *pending_types], budgets, deadline)

    od, spot = ec2_quota.ON_DEMAND_STANDARD_VCPU, ec2_quota.SPOT_STANDARD_VCPU
    usage = {od: 0.0, spot: 0.0}
    unknown: set[str] = set()
    resources: dict[str, tuple[str, float]] = {}
    for instance in instances:
        instance_id = instance.get("InstanceId")
        kind = instance_quota_class(instance.get("InstanceType", ""))
        lifecycle = instance.get("InstanceLifecycle")
        state = (instance.get("State") or {}).get("Name")
        if not instance_id or kind is None or lifecycle not in (None, "spot"):
            raise QuotaReadIncomplete("incomplete")
        if instance_id in resources or kind != "standard":
            continue
        if lifecycle == "spot":
            if state == "pending":
                unknown.add(spot)
                continue
            code = spot
        else:
            if state != "running":
                continue  # pending On-Demand does not count
            code = od
        amount = float(vcpus[instance["InstanceType"]])
        usage[code] += amount
        resources[instance_id] = (code, amount)
    for reservation in reservations:
        kind = instance_quota_class(reservation.get("InstanceType", ""))
        available = reservation.get("AvailableInstanceCount")
        if kind is None or not isinstance(available, int):
            raise QuotaReadIncomplete("incomplete")
        if kind == "standard":
            usage[od] += available * vcpus[reservation["InstanceType"]]
    for instance_type in pending_types:
        kind = instance_quota_class(instance_type)
        if kind is None:
            raise QuotaReadIncomplete("incomplete")
        if kind == "standard":
            usage[spot] += vcpus[instance_type]
    return _Inventory(usage, unknown, resources)


def _volume_inventory(ec2, budgets: AwsQuotaBudgets, deadline: _Deadline) -> _Inventory:
    """Provisioned gp2 and gp3 GiB in the region, attached or not (a deleted volume holds nothing)."""
    volumes = _pages(
        ec2.describe_volumes,
        "Volumes",
        budgets,
        deadline,
        Filters=[{"Name": "volume-type", "Values": ["gp2", "gp3"]}],
    )
    usage = {ec2_quota.GP3_STORAGE: 0.0, ec2_quota.GP2_STORAGE: 0.0}
    resources: dict[str, tuple[str, float]] = {}
    for volume in volumes:
        volume_id, size = volume.get("VolumeId"), volume.get("Size")
        code = ec2_quota.storage_quota(volume.get("VolumeType"))
        if not volume_id or not isinstance(size, int) or code is None:
            raise QuotaReadIncomplete("incomplete")
        if volume.get("State") == "deleted" or volume_id in resources:
            continue
        usage[code] += float(size)
        resources[volume_id] = (code, float(size))
    return _Inventory(usage, set(), resources)


# --- the pipeline pool's own consumption ---------------------------------------------------------------


@dataclass
class _PoolInstance:
    instance_id: str
    code: str | None  # the vCPU quota it draws on (None: not a Standard family)
    vcpus: float
    state: str
    launched_at: datetime | None
    in_service: bool  # its Auto Scaling group reports it InService
    reserved: bool  # it runs in a capacity reservation, which stays charged after it is replaced

    def counts(self) -> bool:
        """Whether AWS counts it now (running; a pending Spot instance is uncertain and handled apart)."""
        return self.state == "running"


@dataclass
class _PoolVolume:
    volume_id: str
    code: str | None
    size: float
    reclaimable: bool  # deleted with its instance


@dataclass
class _Pool:
    instances: list[_PoolInstance]
    volumes: list[_PoolVolume]
    # Pool instances shutting down or recently terminated: a usage sample may still include them.
    departing: bool = False
    disk_type: str | None = None


_DEPARTING_STATES = ["shutting-down", "stopping", "terminated"]


def _pool_resources(
    clients,
    cluster: str,
    pool: str,
    region: str | None,
    budgets: AwsQuotaBudgets,
    deadline: _Deadline,
    *,
    resolve_disk_type: bool,
) -> _Pool:
    """The node group's actual instances and their volumes; empty when the group is verifiably absent.

    Every instance its Auto Scaling groups name must be described, or the pool is not known.
    """
    eks = clients("eks")
    deadline.check()
    try:
        group = eks.describe_nodegroup(clusterName=cluster, nodegroupName=pool)["nodegroup"]
    except Exception as exc:
        if _error_code(exc) == "ResourceNotFoundException":
            # A failed replacement can leave the group absent: it holds nothing.
            return _Pool([], [])
        raise
    asg_names = [a.get("name") for a in (group.get("resources") or {}).get("autoScalingGroups") or []]
    if any(not name for name in asg_names):
        raise QuotaReadIncomplete("incomplete")
    lifecycle: dict[str, str] = {}
    if asg_names:
        deadline.check()
        autoscaling = clients("autoscaling")
        found = []
        for start in range(0, len(asg_names), 50):
            response = autoscaling.describe_auto_scaling_groups(AutoScalingGroupNames=asg_names[start : start + 50])
            found.extend(response.get("AutoScalingGroups") or [])
        if {g.get("AutoScalingGroupName") for g in found} != set(asg_names):
            raise QuotaReadIncomplete("incomplete")
        for asg in found:
            for member in asg.get("Instances") or []:
                if member.get("InstanceId"):
                    lifecycle[member["InstanceId"]] = str(member.get("LifecycleState") or "")

    disk_type = None
    if resolve_disk_type:
        disk_type = _launch_disk_type(clients, cluster, pool, region, len(asg_names))

    ec2 = clients("ec2")
    departing = bool(
        _pages(
            ec2.describe_instances,
            "Reservations",
            budgets,
            deadline,
            Filters=[
                {"Name": "tag:eks:cluster-name", "Values": [cluster]},
                {"Name": "tag:eks:nodegroup-name", "Values": [pool]},
                {"Name": "instance-state-name", "Values": _DEPARTING_STATES},
            ],
        )
    )
    if not lifecycle:
        return _Pool([], [], departing=departing, disk_type=disk_type)

    ids = sorted(lifecycle)
    described: list[dict] = []
    for start in range(0, len(ids), 100):
        described.extend(
            _pages(
                ec2.describe_instances,
                "Reservations",
                budgets,
                deadline,
                Filters=[{"Name": "instance-id", "Values": ids[start : start + 100]}],
            )
        )
    if {i.get("InstanceId") for i in described} != set(ids):
        # An Auto Scaling group member EC2 did not describe: the pool's consumption is not known.
        raise QuotaReadIncomplete("incomplete")
    vcpus = _vcpus_by_type(ec2, [str(i.get("InstanceType") or "") for i in described], budgets, deadline)
    instances: list[_PoolInstance] = []
    attached: dict[str, bool] = {}
    for item in described:
        state = str((item.get("State") or {}).get("Name") or "")
        lifecycle_type = item.get("InstanceLifecycle")
        if lifecycle_type not in (None, "spot"):
            raise QuotaReadIncomplete("incomplete")
        kind = instance_quota_class(item.get("InstanceType", ""))
        if kind is None:
            raise QuotaReadIncomplete("incomplete")
        if state in _DEPARTING_STATES:
            departing = True
        instances.append(
            _PoolInstance(
                instance_id=item["InstanceId"],
                code=_cpu_code(lifecycle_type == "spot") if kind == "standard" else None,
                vcpus=float(vcpus[item["InstanceType"]]),
                state=state,
                launched_at=_aware(item["LaunchTime"]) if item.get("LaunchTime") else None,
                in_service=lifecycle.get(item["InstanceId"]) == "InService",
                reserved=bool(item.get("CapacityReservationId")),
            )
        )
        for mapping in item.get("BlockDeviceMappings") or []:
            ebs = mapping.get("Ebs") or {}
            if ebs.get("VolumeId"):
                attached[ebs["VolumeId"]] = bool(ebs.get("DeleteOnTermination"))

    volumes: list[_PoolVolume] = []
    volume_ids = sorted(attached)
    for start in range(0, len(volume_ids), 100):
        for volume in _pages(
            ec2.describe_volumes,
            "Volumes",
            budgets,
            deadline,
            Filters=[{"Name": "volume-id", "Values": volume_ids[start : start + 100]}],
        ):
            size = volume.get("Size")
            if not isinstance(size, int):
                raise QuotaReadIncomplete("incomplete")
            volumes.append(
                _PoolVolume(
                    volume_id=volume["VolumeId"],
                    code=ec2_quota.storage_quota(volume.get("VolumeType")),
                    size=float(size),
                    reclaimable=attached.get(volume["VolumeId"], False),
                )
            )
    if {v.volume_id for v in volumes} != set(volume_ids):
        raise QuotaReadIncomplete("incomplete")
    return _Pool(instances, volumes, departing=departing, disk_type=disk_type)


def _launch_disk_type(clients, cluster: str, pool: str, region: str | None, asg_count: int) -> str | None:
    """The root volume type the group launches with, when it has exactly one launch configuration."""
    if asg_count != 1:
        return None
    from app.adapters.eks_control_plane import aws as eks_control_plane

    try:
        root = eks_control_plane.node_group_root_volume(cluster, pool, region, clients=clients)
    except Exception as exc:
        note_unchecked("pipeline disk type", failure_category(exc))
        return None
    volume_type = root.get("volume_type")
    return volume_type if ec2_quota.storage_quota(volume_type) else None


# --- credit --------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Usage:
    value: float
    sampled_at: datetime
    source: str  # "metric" or "inventory"


def _metric_credit(pool: _Pool, code: str, sample: _Usage, budgets: AwsQuotaBudgets) -> float | None:
    """The pool's reclaimable vCPU a metric sample includes, or None when that cannot be established.

    A node launched near the sample's period, a pending or departing node, or one its Auto Scaling group
    does not report InService may or may not be in the sample: the dimension is then measured by inventory.
    """
    if pool.departing:
        return None
    period_end = sample.sampled_at + timedelta(seconds=budgets.metric_period_seconds)
    lag = timedelta(seconds=budgets.metric_inclusion_lag_seconds)
    total = 0.0
    for instance in pool.instances:
        if instance.code != code:
            continue
        if not instance.counts() or not instance.in_service or instance.launched_at is None:
            return None
        if instance.launched_at > period_end + lag:
            continue  # launched after the sample: neither in it nor credited
        if instance.launched_at > sample.sampled_at - lag:
            return None
        if not instance.reserved:
            total += instance.vcpus
    return total


def _inventory_credit(pool: _Pool, inventory: _Inventory, codes: Iterable[str]) -> dict[str, float | None]:
    """The pool's reclaimable consumption per code, reconciled resource by resource against the inventory.

    A pool resource the inventory does not show the same way (missing while it counts, or with another quota
    or amount) is inconsistent evidence: every code involved is unchecked (None).
    """
    credit: dict[str, float | None] = {code: 0.0 for code in codes}

    def reject(*involved: str | None) -> None:
        for code in involved:
            if code in credit:
                credit[code] = None

    def add(code: str | None, amount: float) -> None:
        if code in credit and credit[code] is not None:
            credit[code] = (credit[code] or 0.0) + amount

    for instance in pool.instances:
        seen = inventory.resources.get(instance.instance_id)
        if instance.code is None:
            continue
        if not instance.counts():
            if seen is not None:
                reject(instance.code, seen[0])
            continue
        if seen != (instance.code, instance.vcpus):
            reject(instance.code, seen[0] if seen else None)
            continue
        if not instance.reserved:
            add(instance.code, instance.vcpus)
    for volume in pool.volumes:
        seen = inventory.resources.get(volume.volume_id)
        if volume.code is None:
            if seen is not None:
                reject(seen[0])
            continue
        if seen != (volume.code, volume.size):
            reject(volume.code, seen[0] if seen else None)
            continue
        if volume.reclaimable:
            add(volume.code, volume.size)
    return credit


# --- one read ----------------------------------------------------------------------------------------


def identity_fingerprint(config: dict) -> str:
    """A digest of what identifies the deployment (the recorded snapshot, or the endpoint and CA without
    one): reads for different recorded identities are never coalesced into one result."""
    import hashlib

    parts = [str(config.get(key) or "") for key in (SNAPSHOT_KEY, "gke_cluster_endpoint", "gke_cluster_ca_cert")]
    return hashlib.sha256("\x00".join(parts).encode()).hexdigest()


def collect(
    clients: Callable[[str], Any],
    config: dict,
    *,
    pool: str | None,
    budgets: AwsQuotaBudgets = DEFAULT_BUDGETS,
    now: datetime | None = None,
    deadline_at: float | None = None,
    resolve_disk_type: bool = False,
) -> RegionalQuotas:
    """The verified dimensions for the configured account and region. Blocking; run off the event loop.

    ``clients(service)`` returns a bounded SDK client. Raises only for failures that make every dimension
    unknowable (the account or deployment cannot be verified, or the pool cannot be read); a single
    dimension that cannot be measured is left out. With ``resolve_disk_type``, the pool's launch disk type is
    read too (same identity check, credentials and deadline) and reported as ``pool_disk_type``.
    """
    now = now or datetime.now(timezone.utc)
    deadline = _Deadline(deadline_at if deadline_at is not None else time.monotonic() + budgets.overall_seconds)
    region = str(config.get("aws_region") or "")
    configured_account = str(config.get("aws_account_id") or "").strip()
    if configured_account.lower() in ("null", "none"):
        configured_account = ""

    deadline.check()
    caller_account = str(clients("sts").get_caller_identity().get("Account") or "")
    if not caller_account or (configured_account and caller_account != configured_account):
        raise QuotaReadIncomplete("account_mismatch")

    pool_resources: _Pool | None = None
    if pool:
        cluster = str(config.get("gke_cluster_name") or "")
        deadline.check()
        live = clients("eks").describe_cluster(name=cluster)["cluster"]
        mismatch = verify_cluster(config, live, caller_account=caller_account)
        if mismatch:
            limit_cache.clear((caller_account, region))
            raise QuotaReadIncomplete(f"identity_{mismatch}")
        pool_resources = _pool_resources(
            clients, cluster, pool, region or None, budgets, deadline, resolve_disk_type=resolve_disk_type
        )

    servicequotas = clients("service-quotas")
    limits: dict[str, _Limit] = {}
    for code, dim in ec2_quota.DIMENSIONS.items():
        key = (caller_account, region, dim.service, code)
        cached = limit_cache.get(key, budgets.limit_cache_seconds)
        if cached is not None:
            limits[code] = cached["limit"]
            continue
        try:
            deadline.check()
            limits[code] = _read_limit(servicequotas, dim)
            limit_cache.put(key, {"limit": limits[code]})
        except Exception as exc:
            note_unchecked(code, failure_category(exc))

    usage: dict[str, _Usage] = {}
    credit: dict[str, float | None] = {}
    inventory_needed: list[str] = []
    cloudwatch = None
    for code, limit in limits.items():
        metric = _suitable_metric(ec2_quota.DIMENSIONS[code], limit.usage_metric)
        if metric is None:
            inventory_needed.append(code)
            continue
        try:
            cloudwatch = cloudwatch or clients("cloudwatch")
            value, at = _metric_usage(cloudwatch, metric, now, budgets, deadline)
        except Exception as exc:
            note_unchecked(code, failure_category(exc))
            inventory_needed.append(code)
            continue
        sample = _Usage(value, at, "metric")
        if pool_resources is not None:
            held = _metric_credit(pool_resources, code, sample, budgets)
            if held is None:
                # The pool is changing around the sample: measure the dimension from one inventory instead.
                inventory_needed.append(code)
                continue
            credit[code] = held
        usage[code] = sample

    ec2 = clients("ec2") if inventory_needed else None
    vcpu_codes = [c for c in inventory_needed if ec2_quota.DIMENSIONS[c].unit == "vCPU"]
    disk_codes = [c for c in inventory_needed if ec2_quota.DIMENSIONS[c].unit == "GiB"]
    for codes, read in ((vcpu_codes, _instance_vcpu_inventory), (disk_codes, _volume_inventory)):
        if not codes:
            continue
        try:
            sampled = datetime.now(timezone.utc)
            inventory = read(ec2, budgets, deadline)
        except Exception as exc:
            for code in codes:
                note_unchecked(code, failure_category(exc))
            continue
        reconciled = _inventory_credit(pool_resources, inventory, codes) if pool_resources is not None else {}
        for code in codes:
            if code in inventory.unknown:
                note_unchecked(code, "incomplete")
                continue
            if pool_resources is not None:
                if reconciled.get(code) is None:
                    note_unchecked(code, "inconsistent")
                    continue
                credit[code] = reconciled[code]
            usage[code] = _Usage(inventory.usage[code], sampled, "inventory")

    out = RegionalQuotas(pool_disk_type=pool_resources.disk_type if pool_resources is not None else None)
    for code, sample in usage.items():
        held = credit.get(code) if pool_resources is not None else None
        if held is not None and held > sample.value:
            # The pool's own resources exceed what the sample counts: the two do not describe the same moment.
            note_unchecked(code, "inconsistent")
            continue
        out[code] = QuotaMetric(
            metric=code,
            usage=sample.value,
            limit=limits[code].value,
            unit=ec2_quota.DIMENSIONS[code].unit,
            pool_usage=held,
            sampled_at=sample.sampled_at,
            source=sample.source,
        )
    return out
