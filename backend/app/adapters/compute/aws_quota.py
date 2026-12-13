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
  uncertain); every provisioned gp2/gp3 volume, attached or not. A resource listed more than once is counted
  once; observations of one resource that disagree leave its dimension unchecked. A lookup only one dimension
  needs (reservations, Spot requests, volumes) leaves only that dimension unchecked when it fails.
- **Credit** follows the identity-verified pipeline node group to its Auto Scaling groups, every instance they
  name and those instances' own volumes, by each resource's actual type, capacity class and volume type. A
  node in a capacity reservation and a volume kept on termination stay charged after a replacement, so they
  are not credited. Against an inventory, each pool resource must appear exactly as the pool read describes it
  (same quota, amount and reservation membership) or the dimensions involved are unchecked. Against a metric
  sample, a node pending, departing (including one of a group since deleted), not InService, or launched near
  the sample may or may not be in it, so that dimension is measured by inventory instead. When the group's
  identity or membership cannot be read, no dimension is reported; when only its nodes' sizes or volumes
  cannot, only the dimensions they measure are unchecked.
- **Diagnostics** name each dimension's final outcome once (a metric gap the inventory fills is not a
  failure) and, for a refused read, the AWS operation that was refused.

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


class QuotaReadIncomplete(Exception):
    """An enumeration or read could not be completed within its bounds; ``operation`` names the AWS call."""

    def __init__(self, category: str, operation: str | None = None):
        super().__init__(category)
        self.category = category
        self.operation = operation


@contextmanager
def _operation(name: str):
    """Report any failure inside as a ``QuotaReadIncomplete`` naming the AWS operation ``name``."""
    try:
        yield
    except QuotaReadIncomplete as exc:
        if exc.operation is None:
            exc.operation = name
        raise
    except Exception as exc:
        raise QuotaReadIncomplete(failure_category(exc), name) from exc


def _as_incomplete(exc: BaseException) -> QuotaReadIncomplete:
    return exc if isinstance(exc, QuotaReadIncomplete) else QuotaReadIncomplete(failure_category(exc))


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
    "throttled": "retry later",
    "no_applied_value": "the quota has no applied value in this account and region",
    "stale": "the usage metric has no recent sample",
    "incomplete": "the inventory could not be listed completely within bounds",
    "deadline": "the read did not finish within its time budget",
    "inconsistent": "observations of the same resources disagree; retry",
    "changing": "a Spot instance is still launching; retry",
    "busy": "other quota reads are still running; retry",
    "account_mismatch": "the credentials' account is not the configured aws_account_id",
    "auth": "the instance role's credentials were rejected or expired",
    "timeout": "retry later",
    "transport": "the AWS API could not be reached",
}

_logged: dict[tuple[str, str, str | None], float] = {}
_LOG_INTERVAL_SECONDS = 600.0


def _remedy(category: str, operation: str | None) -> str:
    if category == "denied":
        refused = operation or "the read"
        return (
            f"the installation role may not call {refused}; grant it through ./install-aws.sh --reconcile-permissions"
        )
    if category.startswith("identity_"):
        return "the cluster is not the one this installation recorded; nothing is credited until it matches"
    return _REMEDIATION.get(category, "see the logs")


def note_unchecked(dimension: str, category: str, operation: str | None = None) -> None:
    """Log a dimension's final unchecked outcome, at most once per interval per (dimension, category, operation)."""
    key = (dimension, category, operation)
    now = time.monotonic()
    if now - _logged.get(key, -_LOG_INTERVAL_SECONDS) < _LOG_INTERVAL_SECONDS:
        return
    _logged[key] = now
    logger.warning(
        "AWS quota %s left unchecked (%s%s): %s",
        dimension,
        category,
        f" at {operation}" if operation else "",
        _remedy(category, operation),
    )


# --- paging -----------------------------------------------------------------------------------------


def _pages(
    call: Callable[..., dict],
    result_key: str,
    operation: str,
    budgets: AwsQuotaBudgets,
    deadline: _Deadline,
    **params,
):
    """Every item of a NextToken-paginated listing, or QuotaReadIncomplete past the page or item bound."""
    with _operation(operation):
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


def _unique(items: list[dict], id_key: str, projection: Callable[[dict], tuple]):
    """Each resource once, and the observations that cannot stand: those without an id, and every
    observation of a resource listed more than once with disagreeing content (a listing can repeat a
    resource across pages; summing the repeats would invent consumption)."""
    first: dict[str, dict] = {}
    conflicted: dict[str, list[dict]] = {}
    rejected: list[dict] = []
    for item in items:
        key = item.get(id_key)
        if not key:
            rejected.append(item)
            continue
        seen = first.setdefault(key, item)
        if seen is not item and projection(seen) != projection(item):
            conflicted.setdefault(key, [seen]).append(item)
    for group in conflicted.values():
        rejected.extend(group)
    return [item for key, item in first.items() if key not in conflicted], rejected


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


@dataclass(frozen=True)
class _Seen:
    """How an observation counts one resource: its quota, amount and whether a capacity reservation holds it."""

    code: str
    amount: float
    reserved: bool = False


@dataclass
class _Inventory:
    """What the region's inventory counts against each quota, why any dimension could not be completed, and
    each counted resource as observed, for reconciling the pool's own resources against it."""

    usage: dict[str, float]
    failed: dict[str, QuotaReadIncomplete]
    resources: dict[str, _Seen]


def _vcpus_by_type(ec2, types: Iterable[str], budgets: AwsQuotaBudgets, deadline: _Deadline) -> dict[str, int]:
    """Default vCPU of each instance type (the quota's measure)."""
    wanted = sorted({t for t in types if t})
    found: dict[str, int] = {}
    for start in range(0, len(wanted), 100):
        for item in _pages(
            ec2.describe_instance_types,
            "InstanceTypes",
            "ec2:DescribeInstanceTypes",
            budgets,
            deadline,
            InstanceTypes=wanted[start : start + 100],
        ):
            vcpus = (item.get("VCpuInfo") or {}).get("DefaultVCpus")
            if item.get("InstanceType") and isinstance(vcpus, int):
                found[item["InstanceType"]] = vcpus
    if set(wanted) - set(found):
        raise QuotaReadIncomplete("incomplete", "ec2:DescribeInstanceTypes")
    return found


def _instance_projection(item: dict) -> tuple:
    return (
        item.get("InstanceType"),
        item.get("InstanceLifecycle"),
        (item.get("State") or {}).get("Name"),
        item.get("CapacityReservationId"),
    )


def _instance_codes(item: dict) -> set[str]:
    """The vCPU quotas an instance observation could draw on."""
    lifecycle = item.get("InstanceLifecycle")
    if lifecycle is None:
        return {ec2_quota.ON_DEMAND_STANDARD_VCPU}
    if lifecycle == "spot":
        return {ec2_quota.SPOT_STANDARD_VCPU}
    return {ec2_quota.ON_DEMAND_STANDARD_VCPU, ec2_quota.SPOT_STANDARD_VCPU}


def _instance_vcpu_inventory(ec2, codes: Iterable[str], budgets: AwsQuotaBudgets, deadline: _Deadline) -> _Inventory:
    """Standard vCPU usage of the whole region, for the vCPU quotas in ``codes``, each measured on its own.

    On-Demand: running instances (AWS does not count pending, stopping or stopped ones) plus every unused slot
    of an active capacity reservation (an occupied slot is its running instance). Spot: running Spot instances
    plus open requests pending fulfillment; a Spot instance still pending makes the Spot count uncertain. Only
    the instance listing is shared: a failed reservation lookup leaves only On-Demand unchecked, a failed Spot
    request lookup only Spot.
    """
    od, spot = ec2_quota.ON_DEMAND_STANDARD_VCPU, ec2_quota.SPOT_STANDARD_VCPU
    wanted = set(codes) & {od, spot}
    failed: dict[str, QuotaReadIncomplete] = {}

    def fail(involved: Iterable[str], reason: QuotaReadIncomplete) -> None:
        for code in set(involved) & wanted:
            failed.setdefault(code, reason)

    listed = _pages(
        ec2.describe_instances,
        "Reservations",
        "ec2:DescribeInstances",
        budgets,
        deadline,
        Filters=[{"Name": "instance-state-name", "Values": ["pending", "running"]}],
    )
    reservations: list[dict] = []
    if od in wanted:
        try:
            reservations = _pages(
                ec2.describe_capacity_reservations,
                "CapacityReservations",
                "ec2:DescribeCapacityReservations",
                budgets,
                deadline,
                Filters=[{"Name": "state", "Values": ["active"]}],
            )
        except QuotaReadIncomplete as exc:
            fail([od], exc)
    pending_types: list[str] = []
    if spot in wanted:
        try:
            requests = _pages(
                ec2.describe_spot_instance_requests,
                "SpotInstanceRequests",
                "ec2:DescribeSpotInstanceRequests",
                budgets,
                deadline,
                Filters=[{"Name": "state", "Values": ["open"]}],
            )
            pending_types = [str((r.get("LaunchSpecification") or {}).get("InstanceType") or "") for r in requests]
            if any(not t for t in pending_types):
                raise QuotaReadIncomplete("incomplete", "ec2:DescribeSpotInstanceRequests")
        except QuotaReadIncomplete as exc:
            fail([spot], exc)

    instances, rejected = _unique(listed, "InstanceId", _instance_projection)
    for item in rejected:
        fail(_instance_codes(item), QuotaReadIncomplete("inconsistent", "ec2:DescribeInstances"))
    counted: list[tuple[str, dict]] = []
    for item in instances:
        kind = instance_quota_class(item.get("InstanceType", ""))
        lifecycle = item.get("InstanceLifecycle")
        state = (item.get("State") or {}).get("Name")
        if kind is None or lifecycle not in (None, "spot"):
            fail(_instance_codes(item), QuotaReadIncomplete("incomplete", "ec2:DescribeInstances"))
            continue
        if kind != "standard":
            continue
        if lifecycle == "spot":
            if state == "pending":
                fail([spot], QuotaReadIncomplete("changing", "ec2:DescribeInstances"))
                continue
            counted.append((spot, item))
        elif state == "running":  # pending On-Demand does not count
            counted.append((od, item))

    types = {
        od: [i["InstanceType"] for c, i in counted if c == od]
        + [str(r.get("InstanceType") or "") for r in reservations],
        spot: [i["InstanceType"] for c, i in counted if c == spot] + pending_types,
    }
    vcpus: dict[str, dict[str, int]] = {}
    for code in sorted(wanted - set(failed)):
        try:
            vcpus[code] = _vcpus_by_type(ec2, types[code], budgets, deadline)
        except QuotaReadIncomplete as exc:
            fail([code], exc)

    usage = {code: 0.0 for code in wanted}
    resources: dict[str, _Seen] = {}
    for code, item in counted:
        if code not in vcpus:
            continue
        amount = float(vcpus[code][item["InstanceType"]])
        usage[code] += amount
        resources[item["InstanceId"]] = _Seen(code, amount, bool(item.get("CapacityReservationId")))
    if od in vcpus:
        for reservation in reservations:
            kind = instance_quota_class(reservation.get("InstanceType", ""))
            available = reservation.get("AvailableInstanceCount")
            if kind is None or not isinstance(available, int):
                fail([od], QuotaReadIncomplete("incomplete", "ec2:DescribeCapacityReservations"))
                break
            if kind == "standard":
                usage[od] += available * vcpus[od][reservation["InstanceType"]]
    if spot in vcpus:
        for instance_type in pending_types:
            kind = instance_quota_class(instance_type)
            if kind is None:
                fail([spot], QuotaReadIncomplete("incomplete", "ec2:DescribeSpotInstanceRequests"))
                break
            if kind == "standard":
                usage[spot] += vcpus[spot][instance_type]
    return _Inventory(usage, failed, resources)


def _volume_projection(item: dict) -> tuple:
    return (item.get("VolumeType"), item.get("Size"), item.get("State"))


_STORAGE_CODES = (ec2_quota.GP3_STORAGE, ec2_quota.GP2_STORAGE)
_VCPU_CODES = (ec2_quota.ON_DEMAND_STANDARD_VCPU, ec2_quota.SPOT_STANDARD_VCPU)


def _volume_codes(item: dict) -> set[str]:
    code = ec2_quota.storage_quota(item.get("VolumeType"))
    return {code} if code else set(_STORAGE_CODES)


def _volume_inventory(ec2, codes: Iterable[str], budgets: AwsQuotaBudgets, deadline: _Deadline) -> _Inventory:
    """Provisioned gp2 and gp3 GiB in the region, attached or not (a deleted volume holds nothing)."""
    wanted = set(codes) & set(_STORAGE_CODES)
    listed = _pages(
        ec2.describe_volumes,
        "Volumes",
        "ec2:DescribeVolumes",
        budgets,
        deadline,
        Filters=[{"Name": "volume-type", "Values": ["gp2", "gp3"]}],
    )
    failed: dict[str, QuotaReadIncomplete] = {}
    volumes, rejected = _unique(listed, "VolumeId", _volume_projection)
    for item in rejected:
        for code in _volume_codes(item) & wanted:
            failed.setdefault(code, QuotaReadIncomplete("inconsistent", "ec2:DescribeVolumes"))
    usage = {code: 0.0 for code in wanted}
    resources: dict[str, _Seen] = {}
    for item in volumes:
        size = item.get("Size")
        code = ec2_quota.storage_quota(item.get("VolumeType"))
        if not isinstance(size, int) or code is None:
            for involved in _volume_codes(item) & wanted:
                failed.setdefault(involved, QuotaReadIncomplete("incomplete", "ec2:DescribeVolumes"))
            continue
        if item.get("State") == "deleted" or code not in wanted:
            continue
        usage[code] += float(size)
        resources[item["VolumeId"]] = _Seen(code, float(size))
    return _Inventory(usage, failed, resources)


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
    # Pool instances shutting down or recently terminated, which a usage sample may still include; None when
    # that could not be read (a sample is then not trusted for credit).
    departing: bool | None = False
    disk_type: str | None = None
    # Dimensions whose pool consumption could not be read, and why (the rest stand).
    failed: dict[str, QuotaReadIncomplete] = field(default_factory=dict)


_DEPARTING_STATES = ["shutting-down", "stopping", "terminated"]


def _departing(ec2, cluster: str, pool: str, budgets: AwsQuotaBudgets, deadline: _Deadline) -> bool | None:
    """Whether any node of the pool (the group present or not) is shutting down or recently terminated."""
    try:
        return bool(
            _pages(
                ec2.describe_instances,
                "Reservations",
                "ec2:DescribeInstances",
                budgets,
                deadline,
                Filters=[
                    {"Name": "tag:eks:cluster-name", "Values": [cluster]},
                    {"Name": "tag:eks:nodegroup-name", "Values": [pool]},
                    {"Name": "instance-state-name", "Values": _DEPARTING_STATES},
                ],
            )
        )
    except QuotaReadIncomplete as exc:
        if exc.category == "deadline":
            raise
        return None


def _pool_projection(item: dict) -> tuple:
    mappings = tuple(
        sorted(
            (str((m.get("Ebs") or {}).get("VolumeId")), bool((m.get("Ebs") or {}).get("DeleteOnTermination")))
            for m in item.get("BlockDeviceMappings") or []
        )
    )
    return (*_instance_projection(item), item.get("LaunchTime"), mappings)


def _pool_resources(
    clients,
    cluster: str,
    pool: str,
    budgets: AwsQuotaBudgets,
    deadline: _Deadline,
    *,
    resolve_disk_type: bool,
) -> _Pool:
    """The node group's actual instances and their volumes; empty when the group is verifiably absent.

    Every instance its Auto Scaling groups name must be described, or the pool is not known. A node's size or
    volumes that cannot be read leave only the dimensions they measure unchecked.
    """
    eks = clients("eks")
    group = None
    with _operation("eks:DescribeNodegroup"):
        deadline.check()
        try:
            group = eks.describe_nodegroup(clusterName=cluster, nodegroupName=pool)["nodegroup"]
        except Exception as exc:
            if _error_code(exc) != "ResourceNotFoundException":
                raise
    ec2 = clients("ec2")
    if group is None:
        # A failed replacement can leave the group absent: it holds nothing, but its nodes may still be
        # leaving, and a usage sample may still count them.
        return _Pool([], [], departing=_departing(ec2, cluster, pool, budgets, deadline))

    asg_names = [a.get("name") for a in (group.get("resources") or {}).get("autoScalingGroups") or []]
    if any(not name for name in asg_names):
        raise QuotaReadIncomplete("incomplete", "eks:DescribeNodegroup")
    lifecycle: dict[str, str] = {}
    asgs: list[dict] = []
    if asg_names:
        autoscaling = clients("autoscaling")
        with _operation("autoscaling:DescribeAutoScalingGroups"):
            for start in range(0, len(asg_names), 50):
                deadline.check()
                response = autoscaling.describe_auto_scaling_groups(AutoScalingGroupNames=asg_names[start : start + 50])
                asgs.extend(response.get("AutoScalingGroups") or [])
            if sorted(str(g.get("AutoScalingGroupName")) for g in asgs) != sorted(set(asg_names)):
                raise QuotaReadIncomplete("incomplete")
        for asg in asgs:
            for member in asg.get("Instances") or []:
                if member.get("InstanceId"):
                    state = str(member.get("LifecycleState") or "")
                    # Disagreeing reports of one member mean neither can be trusted as InService.
                    lifecycle[member["InstanceId"]] = (
                        state if lifecycle.get(member["InstanceId"], state) == state else ""
                    )

    disk_type = _launch_disk_type(clients, asgs, pool) if resolve_disk_type else None
    departing = _departing(ec2, cluster, pool, budgets, deadline)
    if not lifecycle:
        return _Pool([], [], departing=departing, disk_type=disk_type)

    ids = sorted(lifecycle)
    listed: list[dict] = []
    for start in range(0, len(ids), 100):
        listed.extend(
            _pages(
                ec2.describe_instances,
                "Reservations",
                "ec2:DescribeInstances",
                budgets,
                deadline,
                Filters=[{"Name": "instance-id", "Values": ids[start : start + 100]}],
            )
        )
    described, rejected = _unique(listed, "InstanceId", _pool_projection)
    if rejected:
        raise QuotaReadIncomplete("inconsistent", "ec2:DescribeInstances")
    if {i["InstanceId"] for i in described} != set(ids):
        # An Auto Scaling group member EC2 did not describe: the pool's consumption is not known.
        raise QuotaReadIncomplete("incomplete", "ec2:DescribeInstances")

    failed: dict[str, QuotaReadIncomplete] = {}
    try:
        vcpus = _vcpus_by_type(ec2, [str(i.get("InstanceType") or "") for i in described], budgets, deadline)
    except QuotaReadIncomplete as exc:
        if exc.category == "deadline":
            raise
        vcpus = {}
        failed.update(dict.fromkeys(_VCPU_CODES, exc))
    instances: list[_PoolInstance] = []
    attached: dict[str, bool] = {}
    for item in described:
        state = str((item.get("State") or {}).get("Name") or "")
        lifecycle_type = item.get("InstanceLifecycle")
        kind = instance_quota_class(item.get("InstanceType", ""))
        if lifecycle_type not in (None, "spot") or kind is None:
            raise QuotaReadIncomplete("incomplete", "ec2:DescribeInstances")
        if state in _DEPARTING_STATES:
            departing = True
        instances.append(
            _PoolInstance(
                instance_id=item["InstanceId"],
                code=_cpu_code(lifecycle_type == "spot") if kind == "standard" else None,
                vcpus=float(vcpus.get(item["InstanceType"], 0)),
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
    try:
        volumes = _pool_volumes(ec2, attached, budgets, deadline)
    except QuotaReadIncomplete as exc:
        if exc.category == "deadline":
            raise
        failed.update(dict.fromkeys(_STORAGE_CODES, exc))
    return _Pool(instances, volumes, departing=departing, disk_type=disk_type, failed=failed)


def _pool_volumes(ec2, attached: dict[str, bool], budgets: AwsQuotaBudgets, deadline: _Deadline) -> list[_PoolVolume]:
    """The pool instances' own volumes, each once; every attached volume must be described consistently."""
    volume_ids = sorted(attached)
    listed: list[dict] = []
    for start in range(0, len(volume_ids), 100):
        listed.extend(
            _pages(
                ec2.describe_volumes,
                "Volumes",
                "ec2:DescribeVolumes",
                budgets,
                deadline,
                Filters=[{"Name": "volume-id", "Values": volume_ids[start : start + 100]}],
            )
        )
    described, rejected = _unique(listed, "VolumeId", _volume_projection)
    if rejected:
        raise QuotaReadIncomplete("inconsistent", "ec2:DescribeVolumes")
    volumes: list[_PoolVolume] = []
    for item in described:
        size = item.get("Size")
        if not isinstance(size, int):
            raise QuotaReadIncomplete("incomplete", "ec2:DescribeVolumes")
        volumes.append(
            _PoolVolume(
                volume_id=item["VolumeId"],
                code=ec2_quota.storage_quota(item.get("VolumeType")),
                size=float(size),
                reclaimable=attached.get(item["VolumeId"], False),
            )
        )
    if {v.volume_id for v in volumes} != set(volume_ids):
        raise QuotaReadIncomplete("incomplete", "ec2:DescribeVolumes")
    return volumes


def _launch_disk_type(clients, asgs: list[dict], pool: str) -> str | None:
    """The root volume type the group launches with, from the Auto Scaling group this read already observed,
    when the group has exactly one (more than one launch configuration is ambiguous)."""
    if len(asgs) != 1:
        return None
    from app.adapters.eks_control_plane import aws as eks_control_plane

    try:
        root = eks_control_plane.asg_root_volume(asgs[0], clients, pool)
    except Exception as exc:
        reason = _as_incomplete(exc)
        note_unchecked("pipeline disk type", reason.category, reason.operation or "ec2:DescribeLaunchTemplateVersions")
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

    A node launched near the sample's period, a pending or departing node (or departures that could not be
    read), or one its Auto Scaling group does not report InService may or may not be in the sample: the
    dimension is then measured by inventory.
    """
    if pool.departing is not False:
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

    A pool resource the inventory does not show the same way (missing while it counts, or with another quota,
    amount or reservation membership) is inconsistent evidence: every code involved is unchecked (None).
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
                reject(instance.code, seen.code)
            continue
        if seen != _Seen(instance.code, instance.vcpus, instance.reserved):
            reject(instance.code, seen.code if seen else None)
            continue
        if not instance.reserved:
            add(instance.code, instance.vcpus)
    for volume in pool.volumes:
        seen = inventory.resources.get(volume.volume_id)
        if volume.code is None:
            if seen is not None:
                reject(seen.code)
            continue
        if seen != _Seen(volume.code, volume.size):
            reject(volume.code, seen.code if seen else None)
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
    unknowable (the account or deployment cannot be verified, or the pool's membership cannot be read); a
    single dimension that cannot be measured is left out, and its final reason is logged once. With
    ``resolve_disk_type``, the pool's launch disk type is read too (same identity check, credentials, deadline
    and Auto Scaling group observation) and reported as ``pool_disk_type``.
    """
    now = now or datetime.now(timezone.utc)
    deadline = _Deadline(deadline_at if deadline_at is not None else time.monotonic() + budgets.overall_seconds)
    region = str(config.get("aws_region") or "")
    configured_account = str(config.get("aws_account_id") or "").strip()
    if configured_account.lower() in ("null", "none"):
        configured_account = ""

    with _operation("sts:GetCallerIdentity"):
        deadline.check()
        caller_account = str(clients("sts").get_caller_identity().get("Account") or "")
    if not caller_account or (configured_account and caller_account != configured_account):
        raise QuotaReadIncomplete("account_mismatch")

    pool_resources: _Pool | None = None
    if pool:
        cluster = str(config.get("gke_cluster_name") or "")
        with _operation("eks:DescribeCluster"):
            deadline.check()
            live = clients("eks").describe_cluster(name=cluster)["cluster"]
        mismatch = verify_cluster(config, live, caller_account=caller_account)
        if mismatch:
            limit_cache.clear((caller_account, region))
            raise QuotaReadIncomplete(f"identity_{mismatch}")
        pool_resources = _pool_resources(clients, cluster, pool, budgets, deadline, resolve_disk_type=resolve_disk_type)

    # The reason each dimension is not (yet) measured; only what remains at the end is reported.
    reasons: dict[str, QuotaReadIncomplete] = dict(pool_resources.failed) if pool_resources is not None else {}

    servicequotas = clients("service-quotas")
    limits: dict[str, _Limit] = {}
    for code, dim in ec2_quota.DIMENSIONS.items():
        if code in reasons:
            continue
        key = (caller_account, region, dim.service, code)
        cached = limit_cache.get(key, budgets.limit_cache_seconds)
        if cached is not None:
            limits[code] = cached["limit"]
            continue
        try:
            with _operation("servicequotas:GetServiceQuota"):
                deadline.check()
                limits[code] = _read_limit(servicequotas, dim)
            limit_cache.put(key, {"limit": limits[code]})
        except QuotaReadIncomplete as exc:
            reasons[code] = exc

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
            with _operation("cloudwatch:GetMetricData"):
                cloudwatch = cloudwatch or clients("cloudwatch")
                value, at = _metric_usage(cloudwatch, metric, now, budgets, deadline)
        except QuotaReadIncomplete as exc:
            reasons[code] = exc  # superseded if the inventory measures it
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
            inventory = read(ec2, codes, budgets, deadline)
        except Exception as exc:
            for code in codes:
                reasons[code] = _as_incomplete(exc)
            continue
        reconciled = _inventory_credit(pool_resources, inventory, codes) if pool_resources is not None else {}
        for code in codes:
            if code in inventory.failed:
                reasons[code] = inventory.failed[code]
                continue
            if pool_resources is not None:
                if reconciled.get(code) is None:
                    reasons[code] = QuotaReadIncomplete("inconsistent")
                    continue
                credit[code] = reconciled[code]
            usage[code] = _Usage(inventory.usage[code], sampled, "inventory")

    out = RegionalQuotas(pool_disk_type=pool_resources.disk_type if pool_resources is not None else None)
    for code, sample in usage.items():
        held = credit.get(code) if pool_resources is not None else None
        if held is not None and held > sample.value:
            # The pool's own resources exceed what the sample counts: the two do not describe the same moment.
            reasons[code] = QuotaReadIncomplete("inconsistent")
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
    for code in ec2_quota.DIMENSIONS:
        if code not in out:
            reason = reasons.get(code) or QuotaReadIncomplete("unavailable")
            note_unchecked(code, reason.category, reason.operation)
    return out
