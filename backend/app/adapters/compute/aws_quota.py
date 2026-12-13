"""Read the AWS evidence the shared quota decision needs: applied limits, current usage and the pipeline
pool's own consumption, for the configured account and region.

The decision itself is ``cluster_quota.evaluate_demand``; this module only measures. Every dimension
stands alone: one that cannot be measured completely is left out of the result (the evaluator then reports
it unchecked), never reported as zero usage or as an unlimited quota.

- **Limits** come from Service Quotas ``GetServiceQuota`` (the account's applied value). A quota with no
  applied value, an error reason or a value of an unexpected shape is unchecked. Published defaults are
  never substituted. EBS storage limits are TiB and are converted once to GiB.
- **Usage** follows the quota's own advertised ``UsageMetric`` through CloudWatch ``GetMetricData`` (its
  namespace, name, dimensions and recommended statistic). Empty data, a non-complete status, a sample
  older than the freshness bound or a metric that does not measure the quota's unit is not usage. Where
  no suitable metric is available, a bounded inventory of the whole region is counted instead, including
  resources unrelated to bioAF: running and pending instances, unused capacity-reservation slots
  (On-Demand), open Spot requests still pending fulfillment (Spot), and every provisioned volume of the
  type, attached or not (EBS). An incomplete enumeration leaves the dimension unchecked.
- **Credit** follows the identity-verified pipeline node group to its Auto Scaling groups, their instances
  and those instances' own volumes. Each instance and volume is attributed by its actual type, capacity
  class and volume type (old and new shapes during a rolling replacement are each counted where they
  bill). Only resources already included in the usage sample are credited, each once. A volume that is
  kept on termination is not reclaimable and is not credited. When the group cannot be verified or read,
  no dimension is reported: without the pool's own share, headroom is not known.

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
from app.adapters.models import QuotaMetric
from app.platform.eks_identity import verify_cluster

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


# --- usage from the advertised metric ------------------------------------------------------------------


def _suitable_metric(dim: ec2_quota.QuotaDimension, metric: dict | None) -> dict | None:
    """The advertised usage metric when it measures this quota's unit; None otherwise."""
    if not metric or not metric.get("MetricNamespace") or not metric.get("MetricName"):
        return None
    dimensions = metric.get("MetricDimensions") or {}
    if dim.unit == "vCPU" and dimensions.get("Resource") not in (None, "vCPU"):
        return None
    if metric.get("MetricStatisticRecommendation") not in (None, "Maximum", "Sum"):
        return None
    return metric


def _metric_usage(
    cloudwatch, metric: dict, now: datetime, budgets: AwsQuotaBudgets, deadline: _Deadline
) -> tuple[float, datetime]:
    """The latest sample of the advertised metric within the freshness bound, and its time."""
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
            "Stat": metric.get("MetricStatisticRecommendation") or "Maximum",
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
    at = at if at.tzinfo else at.replace(tzinfo=timezone.utc)
    if (now - at).total_seconds() > budgets.usage_max_age_seconds or value is None or value < 0:
        raise QuotaReadIncomplete("stale")
    return float(value), at


# --- the region's inventory --------------------------------------------------------------------------


@dataclass
class _Inventory:
    """What the region's inventory counts against each quota, and the resources counted."""

    usage: dict[str, float]
    instance_ids: set[str]
    volume_ids: set[str]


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
    missing = set(wanted) - set(found)
    if missing:
        raise QuotaReadIncomplete("incomplete")
    return found


def _instance_vcpu_inventory(ec2, budgets: AwsQuotaBudgets, deadline: _Deadline) -> _Inventory:
    instances = _pages(
        ec2.describe_instances,
        "Reservations",
        budgets,
        deadline,
        Filters=[{"Name": "instance-state-name", "Values": list(_COUNTED_INSTANCE_STATES)}],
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

    usage = {ec2_quota.ON_DEMAND_STANDARD_VCPU: 0.0, ec2_quota.SPOT_STANDARD_VCPU: 0.0}
    counted: set[str] = set()
    for instance in instances:
        kind = instance_quota_class(instance.get("InstanceType", ""))
        lifecycle = instance.get("InstanceLifecycle")
        if kind is None or lifecycle not in (None, "spot"):
            raise QuotaReadIncomplete("incomplete")
        instance_id = instance.get("InstanceId")
        if not instance_id or instance_id in counted:
            continue
        counted.add(instance_id)
        if kind == "standard":
            usage[_cpu_code(lifecycle == "spot")] += vcpus[instance["InstanceType"]]
    for reservation in reservations:
        kind = instance_quota_class(reservation.get("InstanceType", ""))
        available = reservation.get("AvailableInstanceCount")
        if kind is None or not isinstance(available, int):
            raise QuotaReadIncomplete("incomplete")
        if kind == "standard":
            # Occupied slots are the running instances counted above; unused slots still hold quota.
            usage[ec2_quota.ON_DEMAND_STANDARD_VCPU] += available * vcpus[reservation["InstanceType"]]
    for instance_type in pending_types:
        kind = instance_quota_class(instance_type)
        if kind is None:
            raise QuotaReadIncomplete("incomplete")
        if kind == "standard":
            usage[ec2_quota.SPOT_STANDARD_VCPU] += vcpus[instance_type]
    return _Inventory(usage, counted, set())


def _volume_inventory(ec2, budgets: AwsQuotaBudgets, deadline: _Deadline) -> _Inventory:
    volumes = _pages(
        ec2.describe_volumes,
        "Volumes",
        budgets,
        deadline,
        Filters=[{"Name": "volume-type", "Values": ["gp2", "gp3"]}],
    )
    usage = {ec2_quota.GP3_STORAGE: 0.0, ec2_quota.GP2_STORAGE: 0.0}
    counted: set[str] = set()
    for volume in volumes:
        volume_id, size = volume.get("VolumeId"), volume.get("Size")
        code = ec2_quota.storage_quota(volume.get("VolumeType"))
        if not volume_id or not isinstance(size, int) or code is None:
            raise QuotaReadIncomplete("incomplete")
        if volume.get("State") == "deleted" or volume_id in counted:
            continue
        counted.add(volume_id)
        usage[code] += float(size)  # provisioned GiB, attached or not
    return _Inventory(usage, set(), counted)


# --- the pipeline pool's own consumption ---------------------------------------------------------------


@dataclass
class _PoolInstance:
    instance_id: str
    code: str | None  # the vCPU quota it draws on (None: not a Standard family)
    vcpus: int
    running: bool
    launched_at: datetime | None


@dataclass
class _PoolVolume:
    volume_id: str
    code: str | None
    size: float
    reclaimable: bool


@dataclass
class _Pool:
    instances: list[_PoolInstance]
    volumes: list[_PoolVolume]


def _pool_resources(clients, cluster: str, pool: str, budgets: AwsQuotaBudgets, deadline: _Deadline) -> _Pool:
    """The node group's actual instances and their volumes; empty when the group is verifiably absent."""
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
    instance_ids: set[str] = set()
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
            instance_ids.update(i["InstanceId"] for i in asg.get("Instances") or [] if i.get("InstanceId"))
    if not instance_ids:
        return _Pool([], [])

    ec2 = clients("ec2")
    ids = sorted(instance_ids)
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
    vcpus = _vcpus_by_type(ec2, [str(i.get("InstanceType") or "") for i in described], budgets, deadline)
    instances: list[_PoolInstance] = []
    attached: dict[str, bool] = {}
    for item in described:
        state = (item.get("State") or {}).get("Name")
        if state not in _COUNTED_INSTANCE_STATES:
            continue
        kind = instance_quota_class(item.get("InstanceType", ""))
        lifecycle = item.get("InstanceLifecycle")
        if lifecycle not in (None, "spot"):
            raise QuotaReadIncomplete("incomplete")
        instances.append(
            _PoolInstance(
                instance_id=item["InstanceId"],
                code=_cpu_code(lifecycle == "spot") if kind == "standard" else None,
                vcpus=vcpus[item["InstanceType"]],
                running=state == "running",
                launched_at=item.get("LaunchTime"),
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
    return _Pool(instances, volumes)


def _credit(pool: _Pool, code: str, included: Callable[[str, _PoolInstance | _PoolVolume], bool]) -> float:
    """The pool's reclaimable consumption in ``code`` that the usage sample already includes, each once."""
    total = 0.0
    seen: set[str] = set()
    for instance in pool.instances:
        if instance.code == code and instance.instance_id not in seen and included(code, instance):
            seen.add(instance.instance_id)
            total += instance.vcpus
    for volume in pool.volumes:
        if volume.code == code and volume.reclaimable and volume.volume_id not in seen and included(code, volume):
            seen.add(volume.volume_id)
            total += volume.size
    return total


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


# --- one read ----------------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Usage:
    value: float
    sampled_at: datetime
    source: str  # "metric" or "inventory"
    resource_ids: frozenset[str] = frozenset()


def collect(
    clients: Callable[[str], Any],
    config: dict,
    *,
    pool: str | None,
    budgets: AwsQuotaBudgets = DEFAULT_BUDGETS,
    now: datetime | None = None,
    deadline_at: float | None = None,
) -> dict[str, QuotaMetric]:
    """The verified dimensions for the configured account and region. Blocking; run off the event loop.

    ``clients(service)`` returns a bounded SDK client. Raises only for failures that make every dimension
    unknowable (the account or deployment cannot be verified); a single dimension that cannot be measured
    is left out.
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
        pool_resources = _pool_resources(clients, cluster, pool, budgets, deadline)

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
    inventory_needed: list[str] = []
    cloudwatch = None
    for code, limit in limits.items():
        dim = ec2_quota.DIMENSIONS[code]
        metric = _suitable_metric(dim, limit.usage_metric)
        if metric is None:
            inventory_needed.append(code)
            continue
        try:
            cloudwatch = cloudwatch or clients("cloudwatch")
            value, at = _metric_usage(cloudwatch, metric, now, budgets, deadline)
            usage[code] = _Usage(value, at, "metric")
        except Exception as exc:
            note_unchecked(code, failure_category(exc))
            inventory_needed.append(code)

    ec2 = clients("ec2") if inventory_needed else None
    vcpu_codes = [c for c in inventory_needed if ec2_quota.DIMENSIONS[c].unit == "vCPU"]
    disk_codes = [c for c in inventory_needed if ec2_quota.DIMENSIONS[c].unit == "GiB"]
    for codes, read in ((vcpu_codes, _instance_vcpu_inventory), (disk_codes, _volume_inventory)):
        if not codes:
            continue
        try:
            sampled = datetime.now(timezone.utc)
            inventory = read(ec2, budgets, deadline)
            for code in codes:
                usage[code] = _Usage(
                    inventory.usage[code],
                    sampled,
                    "inventory",
                    frozenset(inventory.instance_ids | inventory.volume_ids),
                )
        except Exception as exc:
            for code in codes:
                note_unchecked(code, failure_category(exc))

    def included(code: str, resource: _PoolInstance | _PoolVolume) -> bool:
        sample = usage[code]
        if sample.source == "inventory":
            resource_id = resource.instance_id if isinstance(resource, _PoolInstance) else resource.volume_id
            return resource_id in sample.resource_ids
        # A metric sample: only a running instance launched safely before the sample is in it.
        if not isinstance(resource, _PoolInstance) or not resource.running or resource.launched_at is None:
            return False
        launched = (
            resource.launched_at if resource.launched_at.tzinfo else resource.launched_at.replace(tzinfo=timezone.utc)
        )
        return (sample.sampled_at - launched).total_seconds() >= budgets.metric_inclusion_lag_seconds

    out: dict[str, QuotaMetric] = {}
    for code, sample in usage.items():
        credit = _credit(pool_resources, code, included) if pool_resources is not None else None
        if credit is not None and credit > sample.value:
            # The pool's own resources exceed what the sample counts: the two do not describe the same moment.
            note_unchecked(code, "inconsistent")
            continue
        out[code] = QuotaMetric(
            metric=code,
            usage=sample.value,
            limit=limits[code].value,
            unit=ec2_quota.DIMENSIONS[code].unit,
            pool_usage=credit,
            sampled_at=sample.sampled_at,
            source=sample.source,
        )
    return out
