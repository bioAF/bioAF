"""Read the AWS evidence the shared quota decision needs: applied limits, current usage and the pipeline
pool's own consumption, for the configured account and region.

The decision itself is ``cluster_quota.evaluate_demand``; this module only measures. A dimension that cannot be
measured completely is left out of the result (the evaluator then reports it unchecked), never reported as zero
usage or as an unlimited quota.

- **Limits** come from Service Quotas ``GetServiceQuota`` (the account's applied value). A quota with no
  applied value, an error reason or a value of an unexpected shape is unchecked. Published defaults are
  never substituted. EBS storage limits are TiB and are converted once to GiB.
- **Usage** follows the quota's advertised ``UsageMetric`` through CloudWatch ``GetMetricData`` only when it is
  EC2's documented vCPU ``ResourceCount`` for the quota's own class; EBS storage has no documented usage
  metric. Empty data, a non-complete status or a sample older than the freshness bound is not usage. Otherwise
  a bounded inventory of the whole region is counted, including resources unrelated to bioAF. On-Demand: running
  instances outside a capacity reservation plus the full size of every reservation the account owns in a state
  that consumes quota (active, scheduled, pending, assessing, delayed; occupied or not, and including other
  accounts' instances in one it shares); a reservation shared from another account is that account's. Spot:
  running Spot instances plus open requests, a fulfilled request counted once. Storage: every provisioned
  gp2/gp3 volume, attached or not.
- **Credit** follows the identity-verified pipeline node group to its Auto Scaling groups, every instance they
  name and those instances' own volumes, by each resource's actual type, capacity class and volume type. A node
  in a capacity reservation and a volume not deleted with its node stay charged after a replacement, so they are
  not credited. Against a metric sample, a node pending, departing (including one of a group since deleted), not
  InService, or launched near the sample may or may not be in it, so that dimension is measured by inventory.

Every resource observation follows the same rules (the mechanics are in ``aws_evidence``; the resource kinds below):

1. **Identity.** Each resource is keyed by its own ID; an observation without one cannot be attributed.
2. **Once.** A resource listed more than once is counted once; repeats that disagree on anything the decision
   uses (each kind's projection, including a reservation's owner and an instance's Spot request) are
   rejected, so the outcome never depends on page order.
3. **Completeness.** A listing past its bounds, a field AWS documents as optional but the decision needs
   (node group resources, an Auto Scaling group's instances), or a resource a reference names but no listing
   describes, is incomplete, never empty.
4. **Reconciliation.** The pool's resources must appear in the region's inventory exactly as the pool read saw
   them (quota, amount, reservation, attachment owner and deletion behavior), in both directions (a volume the
   region attributes to a pool node must be one that node names); a reservation's occupancy must be consistent
   with the instances listed in it; a Spot request listed open must not name an instance already counted. A
   volume's attachment keeps its instance through attaching and detaching, so a transition is recognized as
   the pool's and is never credited.
5. **Per dimension.** A rejected, incomplete or inconsistent observation, or a failed lookup, leaves unchecked
   only the dimensions it would count toward; the rest stand. Only reads every dimension needs (the account,
   the cluster's identity, the pool's membership) withhold everything.
6. **Diagnostics** name each dimension's final outcome once, with the AWS operation that failed (every SDK
   call is traced to its IAM action, including those made through the shared root-volume reader).

Pure of the event loop: ``collect`` is blocking and runs off-loop under the caller's deadline.
"""

from __future__ import annotations

import functools
import hashlib
import logging
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterable
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from app.adapters.compute import ec2_quota
from app.adapters.compute.aws_evidence import (
    Deadline,
    Failures,
    Kind,
    QuotaReadIncomplete,
    as_incomplete,
    failure_category as failure_category,  # re-exported: the compute adapter classifies failures through it
    listing,
    listing_by_id,
    once,
    pages,
    traced,
    traced_operation,
)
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
# incomplete for its capacity class rather than silently attributed.
_STANDARD_FAMILIES = frozenset({"a", "c", "d", "h", "i", "im", "is", "m", "r", "t", "z"})
_OTHER_FAMILIES = frozenset({"dl", "f", "g", "gr", "hpc", "inf", "mac", "p", "trn", "u", "vt", "x"})

OD, SPOT = ec2_quota.ON_DEMAND_STANDARD_VCPU, ec2_quota.SPOT_STANDARD_VCPU
_VCPU_CODES = (OD, SPOT)
_STORAGE_CODES = (ec2_quota.GP3_STORAGE, ec2_quota.GP2_STORAGE)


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


# Operator next steps by category (bounded, no provider payloads).
_REMEDIATION = {
    "throttled": "retry later",
    "no_applied_value": "the quota has no applied value in this account and region",
    "stale": "the usage metric has no recent sample",
    "incomplete": "the listing was incomplete or omitted a field the check needs; retry",
    "deadline": "the read did not finish within its time budget",
    "inconsistent": "observations of the same resources disagree; retry",
    "changing": "a Spot instance is still launching; retry",
    "unattributed": "a capacity reservation's state or owner does not establish whose quota it consumes",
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


def _instance_codes(item: dict) -> set[str]:
    lifecycle = item.get("InstanceLifecycle")
    if lifecycle is None:
        return {OD}
    if lifecycle == "spot":
        return {SPOT}
    return set(_VCPU_CODES)


def _instance_projection(item: dict) -> tuple:
    return (
        item.get("InstanceType"),
        item.get("InstanceLifecycle"),
        (item.get("State") or {}).get("Name"),
        item.get("CapacityReservationId"),
        item.get("SpotInstanceRequestId"),
    )


@dataclass(frozen=True)
class _Attachment:
    """A volume's attachment as EC2 reports it: the instances involved, whatever the attachment state (so a
    volume attaching to or detaching from a pool node is still recognized as that node's), whether every
    attachment is settled, and whether the volume is deleted with its instance."""

    owners: tuple[str, ...] = ()
    settled: bool = True
    reclaimable: bool = False


def _attachment(item: dict) -> _Attachment:
    attachments = item.get("Attachments") or []
    if not attachments:
        return _Attachment()
    owners = tuple(sorted(str(a.get("InstanceId") or "") for a in attachments))
    settled = len(attachments) == 1 and attachments[0].get("State") == "attached" and all(owners)
    return _Attachment(owners, settled, settled and bool(attachments[0].get("DeleteOnTermination")))


def _volume_codes(item: dict) -> set[str]:
    code = ec2_quota.storage_quota(item.get("VolumeType"))
    return {code} if code else set(_STORAGE_CODES)


INSTANCE = Kind("InstanceId", _instance_projection, _instance_codes)
POOL_INSTANCE = Kind(
    "InstanceId",
    lambda i: (
        *_instance_projection(i),
        i.get("LaunchTime"),
        tuple(
            sorted(
                (str((m.get("Ebs") or {}).get("VolumeId")), bool((m.get("Ebs") or {}).get("DeleteOnTermination")))
                for m in i.get("BlockDeviceMappings") or []
            )
        ),
    ),
    _instance_codes,
)
RESERVATION = Kind(
    "CapacityReservationId",
    lambda r: (
        r.get("InstanceType"),
        r.get("TotalInstanceCount"),
        r.get("AvailableInstanceCount"),
        r.get("State"),
        r.get("OwnerId"),
    ),
    lambda r: {OD},
)
SPOT_REQUEST = Kind(
    "SpotInstanceRequestId",
    lambda r: ((r.get("LaunchSpecification") or {}).get("InstanceType"), r.get("State"), r.get("InstanceId")),
    lambda r: {SPOT},
)
VOLUME = Kind(
    "VolumeId",
    lambda v: (v.get("VolumeType"), v.get("Size"), v.get("State"), _attachment(v)),
    _volume_codes,
)
AUTO_SCALING_GROUP = Kind(
    "AutoScalingGroupName",
    lambda g: (
        repr(g.get("Instances")),
        repr(g.get("LaunchTemplate")),
        repr(g.get("MixedInstancesPolicy")),
    ),
    lambda g: set(_VCPU_CODES) | set(_STORAGE_CODES),
)


@dataclass(frozen=True)
class _Seen:
    """How an observation counts one resource, for reconciliation: its quota and amount; for an instance the
    capacity reservation holding it; for a volume its owner and whether it is deleted with that owner."""

    code: str
    amount: float
    reservation: str | None = None
    attachment: _Attachment | None = None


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
    cloudwatch, metric: dict, now: datetime, budgets: AwsQuotaBudgets, deadline: Deadline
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
    """What the region's inventory counts against each quota, why any dimension could not be completed, and
    each counted resource as observed, for reconciling the pool's own resources against it."""

    usage: dict[str, float]
    failed: Failures
    resources: dict[str, _Seen]


def _vcpus_by_type(ec2, types: Iterable[str], budgets: AwsQuotaBudgets, deadline: Deadline) -> dict[str, int]:
    """Default vCPU of each instance type (the quota's measure)."""
    wanted = sorted({t for t in types if t})
    found: dict[str, int] = {}
    for start in range(0, len(wanted), 100):
        for item in pages(
            ec2.describe_instance_types, "InstanceTypes", budgets, deadline, InstanceTypes=wanted[start : start + 100]
        ):
            vcpus = (item.get("VCpuInfo") or {}).get("DefaultVCpus")
            if item.get("InstanceType") and isinstance(vcpus, int):
                found[item["InstanceType"]] = vcpus
    if set(wanted) - set(found):
        raise QuotaReadIncomplete("incomplete", "ec2:DescribeInstanceTypes")
    return found


def _sizes(ec2, failures: Failures, types: dict[str, list[str]], budgets, deadline) -> dict[str, dict[str, int]]:
    """Each dimension's instance-type sizes, looked up per dimension so one failure affects only its own."""
    found: dict[str, dict[str, int]] = {}
    for code in sorted(types):
        if failures.ok(code):
            sizes = failures.attempt([code], functools.partial(_vcpus_by_type, ec2, types[code], budgets, deadline))
            if sizes is not None:
                found[code] = sizes
    return found


# Reservation states AWS documents as counting toward the On-Demand quota, and states it documents nothing
# about (their presence leaves On-Demand unchecked rather than guessed). Finished states hold nothing.
_CONSUMING_RESERVATION_STATES = ("active", "scheduled", "pending", "assessing", "delayed")
_UNDOCUMENTED_RESERVATION_STATES = ("cancelling", "payment-pending", "unavailable")


def _instance_vcpu_inventory(
    ec2, codes: Iterable[str], budgets: AwsQuotaBudgets, deadline: Deadline, *, account: str
) -> _Inventory:
    """Standard vCPU usage of the whole region for ``account``, for the vCPU quotas in ``codes``, each measured
    on its own.

    On-Demand: running instances outside a reservation plus the full size of every reservation ``account`` owns
    in a state that consumes quota (all of a reservation's usage, including other accounts' instances in a shared
    one, is its owner's). A reservation shared from another account is not this account's usage. Each
    reservation's occupancy must be consistent with the instances listed in it. Spot: running Spot instances plus
    open requests, a fulfilled request counted once (through its instance); a Spot instance still pending makes
    the Spot count uncertain. Only the instance listing is shared by the two dimensions.
    """
    failures = Failures(set(codes) & set(_VCPU_CODES))
    instances = listing(
        ec2.describe_instances,
        "Reservations",
        INSTANCE,
        budgets,
        deadline,
        Filters=[{"Name": "instance-state-name", "Values": ["pending", "running"]}],
    )
    failures.reject(instances, INSTANCE)
    reservations = (
        failures.attempt(
            [OD],
            lambda: listing(
                ec2.describe_capacity_reservations,
                "CapacityReservations",
                RESERVATION,
                budgets,
                deadline,
                Filters=[
                    {
                        "Name": "state",
                        "Values": [*_CONSUMING_RESERVATION_STATES, *_UNDOCUMENTED_RESERVATION_STATES],
                    }
                ],
            ),
        )
        if OD in failures.wanted
        else None
    )
    requests = (
        failures.attempt(
            [SPOT],
            lambda: listing(
                ec2.describe_spot_instance_requests,
                "SpotInstanceRequests",
                SPOT_REQUEST,
                budgets,
                deadline,
                Filters=[{"Name": "state", "Values": ["open"]}],
            ),
        )
        if SPOT in failures.wanted
        else None
    )

    counted: list[tuple[str, dict]] = []
    occupants: Counter[str] = Counter()
    for item in instances.items:
        kind = instance_quota_class(item.get("InstanceType", ""))
        lifecycle = item.get("InstanceLifecycle")
        state = (item.get("State") or {}).get("Name")
        if kind is None or lifecycle not in (None, "spot"):
            failures.add(_instance_codes(item), QuotaReadIncomplete("incomplete", instances.operation))
            continue
        if item.get("CapacityReservationId"):
            occupants[item["CapacityReservationId"]] += 1
        if kind != "standard":
            continue
        if lifecycle == "spot":
            if state == "pending":
                failures.add([SPOT], QuotaReadIncomplete("changing", instances.operation))
                continue
            counted.append((SPOT, item))
        elif state == "running":  # pending On-Demand does not count
            counted.append((OD, item))

    held: list[tuple[str, int]] = []  # (type, full size in instances) of each Standard reservation
    if reservations is not None:
        failures.reject(reservations, RESERVATION)
        for item in reservations.items:
            kind = instance_quota_class(item.get("InstanceType", ""))
            total, available = item.get("TotalInstanceCount"), item.get("AvailableInstanceCount")
            if (
                kind is None
                or not isinstance(total, int)
                or not isinstance(available, int)
                or not 0 <= available <= total
            ):
                failures.add([OD], QuotaReadIncomplete("incomplete", reservations.operation))
                continue
            state, owner = item.get("State"), item.get("OwnerId")
            if state in _UNDOCUMENTED_RESERVATION_STATES or not owner:
                failures.add([OD], QuotaReadIncomplete("unattributed", reservations.operation))
                continue
            listed_occupants = occupants.get(item["CapacityReservationId"], 0)
            # Other accounts may occupy a shared reservation unseen, so fewer listed occupants than occupied slots
            # is expected; more, or any occupant of a reservation not yet active, is not.
            if listed_occupants > total - available or (state != "active" and listed_occupants):
                failures.add([OD], QuotaReadIncomplete("inconsistent", reservations.operation))
                continue
            if kind == "standard" and owner == account:
                held.append((item["InstanceType"], total))
        listed = reservations.ids(RESERVATION) | {str(r.get(RESERVATION.id_key)) for r in reservations.rejected}
        if set(occupants) - listed:
            failures.add([OD], QuotaReadIncomplete("inconsistent", instances.operation))

    pending: list[str] = []
    if requests is not None:
        failures.reject(requests, SPOT_REQUEST)
        open_ids = requests.ids(SPOT_REQUEST)
        listed_ids = instances.ids(INSTANCE)
        fulfilled = {i.get("SpotInstanceRequestId") for i in instances.items} & open_ids
        if fulfilled or any(r.get("InstanceId") in listed_ids for r in requests.items):
            # A request still listed open beside the instance fulfilling it: counting both would count it twice.
            failures.add([SPOT], QuotaReadIncomplete("inconsistent", requests.operation))
        for item in requests.items:
            instance_type = str((item.get("LaunchSpecification") or {}).get("InstanceType") or "")
            kind = instance_quota_class(instance_type)
            if kind is None:
                failures.add([SPOT], QuotaReadIncomplete("incomplete", requests.operation))
                break
            if kind == "standard":
                pending.append(instance_type)

    sizes = _sizes(
        ec2,
        failures,
        {
            OD: [i["InstanceType"] for c, i in counted if c == OD] + [t for t, _ in held],
            SPOT: [i["InstanceType"] for c, i in counted if c == SPOT] + pending,
        },
        budgets,
        deadline,
    )
    usage = {code: 0.0 for code in failures.wanted}
    resources: dict[str, _Seen] = {}
    for code, item in counted:
        if code not in sizes:
            continue
        amount = float(sizes[code][item["InstanceType"]])
        reservation = item.get("CapacityReservationId")
        resources[item["InstanceId"]] = _Seen(code, amount, reservation=reservation)
        if code == SPOT or not reservation:  # a reserved node is inside its reservation's full size
            usage[code] += amount
    if OD in sizes:
        usage[OD] += sum(total * sizes[OD][instance_type] for instance_type, total in held)
    if SPOT in sizes:
        usage[SPOT] += sum(sizes[SPOT][instance_type] for instance_type in pending)
    return _Inventory(usage, failures, resources)


def _volume_inventory(
    ec2, codes: Iterable[str], budgets: AwsQuotaBudgets, deadline: Deadline, *, account: str
) -> _Inventory:
    """Provisioned gp2 and gp3 GiB in the region, attached or not (a deleted volume holds nothing). Volumes
    belong to the account that lists them, so ``account`` needs no check here."""
    failures = Failures(set(codes) & set(_STORAGE_CODES))
    volumes = listing(
        ec2.describe_volumes,
        "Volumes",
        VOLUME,
        budgets,
        deadline,
        Filters=[{"Name": "volume-type", "Values": ["gp2", "gp3"]}],
    )
    failures.reject(volumes, VOLUME)
    usage = {code: 0.0 for code in failures.wanted}
    resources: dict[str, _Seen] = {}
    for item in volumes.items:
        size, code = item.get("Size"), ec2_quota.storage_quota(item.get("VolumeType"))
        if not isinstance(size, int) or code is None:
            failures.add(_volume_codes(item), QuotaReadIncomplete("incomplete", volumes.operation))
            continue
        if item.get("State") == "deleted" or code not in failures.wanted:
            continue
        usage[code] += float(size)
        resources[item["VolumeId"]] = _Seen(code, float(size), attachment=_attachment(item))
    return _Inventory(usage, failures, resources)


# --- the pipeline pool's own consumption ---------------------------------------------------------------


@dataclass
class _PoolInstance:
    instance_id: str
    code: str | None  # the vCPU quota it draws on (None: not a Standard family)
    vcpus: float
    state: str
    launched_at: datetime | None
    in_service: bool  # its Auto Scaling group reports it InService
    reservation: str | None  # the capacity reservation it runs in, which stays charged after it is replaced

    def counts(self) -> bool:
        """Whether AWS counts it now (running; a pending Spot instance is uncertain and handled apart)."""
        return self.state == "running"

    def seen(self) -> _Seen:
        return _Seen(self.code or "", self.vcpus, reservation=self.reservation)


@dataclass
class _PoolVolume:
    volume_id: str
    code: str | None
    size: float
    attachment: _Attachment

    @property
    def reclaimable(self) -> bool:  # attached to its node only, and deleted with it
        return self.attachment.reclaimable

    def seen(self) -> _Seen:
        return _Seen(self.code or "", self.size, attachment=self.attachment)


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
    # Every Auto Scaling group member, whatever its class: a volume the region attributes to one of them must
    # be one the pool read found through that member.
    members: set[str] = field(default_factory=set)


_DEPARTING_STATES = ["shutting-down", "stopping", "terminated"]
_ALL_CODES = (*_VCPU_CODES, *_STORAGE_CODES)


def _departing(ec2, cluster: str, pool: str, budgets: AwsQuotaBudgets, deadline: Deadline) -> bool | None:
    """Whether any node of the pool (the group present or not) is shutting down or recently terminated."""
    try:
        return bool(
            pages(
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
    except QuotaReadIncomplete:
        return None


def _membership(
    clients, group: dict, budgets: AwsQuotaBudgets, deadline: Deadline
) -> tuple[list[dict], dict[str, str]]:
    """The group's Auto Scaling groups and each member's lifecycle state, under the completeness rule: a field
    AWS documents as optional but membership depends on is incomplete, never an empty pool."""
    resources = group.get("resources")
    if not isinstance(resources, dict) or not isinstance(resources.get("autoScalingGroups"), list):
        raise QuotaReadIncomplete("incomplete", "eks:DescribeNodegroup")
    listed_names = [a.get("name") if isinstance(a, dict) else None for a in resources["autoScalingGroups"]]
    if any(not isinstance(name, str) or not name for name in listed_names):
        raise QuotaReadIncomplete("incomplete", "eks:DescribeNodegroup")
    names = sorted({str(name) for name in listed_names})
    if not names:
        return [], {}
    autoscaling = clients("autoscaling")
    found: list[dict] = []
    for start in range(0, len(names), 50):
        deadline.check()
        found.extend(
            autoscaling.describe_auto_scaling_groups(AutoScalingGroupNames=names[start : start + 50]).get(
                "AutoScalingGroups"
            )
            or []
        )
    listed = once(found, AUTO_SCALING_GROUP, "autoscaling:DescribeAutoScalingGroups")
    if listed.rejected:
        raise QuotaReadIncomplete("inconsistent", listed.operation)
    if listed.ids(AUTO_SCALING_GROUP) != set(names):
        raise QuotaReadIncomplete("incomplete", listed.operation)
    lifecycle: dict[str, str] = {}
    for asg in listed.items:
        members = asg.get("Instances")
        if not isinstance(members, list):
            raise QuotaReadIncomplete("incomplete", listed.operation)
        for member in members:
            instance_id = member.get("InstanceId") if isinstance(member, dict) else None
            if not instance_id:
                raise QuotaReadIncomplete("incomplete", listed.operation)
            state = str(member.get("LifecycleState") or "")
            # Disagreeing reports of one member mean neither can be trusted as InService.
            lifecycle[instance_id] = state if lifecycle.get(instance_id, state) == state else ""
    return listed.items, lifecycle


def _pool_resources(
    clients,
    cluster: str,
    pool: str,
    budgets: AwsQuotaBudgets,
    deadline: Deadline,
    *,
    resolve_disk_type: bool,
) -> _Pool:
    """The node group's actual instances and their volumes; empty only when the group is verifiably absent or
    verifiably has no members. Membership that cannot be established withholds every dimension; a node's size or
    volumes that cannot be read or do not hold together leave only the dimensions they measure unchecked."""
    deadline.check()
    try:
        group = clients("eks").describe_nodegroup(clusterName=cluster, nodegroupName=pool)["nodegroup"]
    except QuotaReadIncomplete as exc:
        if exc.code != "ResourceNotFoundException":
            raise
        group = None
    ec2 = clients("ec2")
    if group is None:
        # A failed replacement can leave the group absent: it holds nothing, but its nodes may still be
        # leaving, and a usage sample may still count them.
        return _Pool([], [], departing=_departing(ec2, cluster, pool, budgets, deadline))

    asgs, lifecycle = _membership(clients, group, budgets, deadline)
    disk_type = _launch_disk_type(clients, asgs, pool) if resolve_disk_type else None
    departing = _departing(ec2, cluster, pool, budgets, deadline)
    if not lifecycle:
        return _Pool([], [], departing=departing, disk_type=disk_type)

    described = listing_by_id(
        ec2.describe_instances, "Reservations", POOL_INSTANCE, "instance-id", sorted(lifecycle), budgets, deadline
    )
    if described.rejected:
        raise QuotaReadIncomplete("inconsistent", described.operation)
    if described.ids(POOL_INSTANCE) != set(lifecycle):
        # An Auto Scaling group member EC2 did not describe: the pool's membership is not known.
        raise QuotaReadIncomplete("incomplete", described.operation)

    failures = Failures(_ALL_CODES)
    classed: list[tuple[str | None, dict]] = []
    for item in described.items:
        kind = instance_quota_class(item.get("InstanceType", ""))
        lifecycle_type = item.get("InstanceLifecycle")
        if lifecycle_type not in (None, "spot") or kind is None:
            failures.add(_instance_codes(item), QuotaReadIncomplete("incomplete", described.operation))
            classed.append((None, item))
            continue
        classed.append((SPOT if lifecycle_type == "spot" else OD if kind == "standard" else None, item))
        if kind != "standard":
            classed[-1] = (None, item)
    sizes = _sizes(
        ec2,
        failures,
        {code: [i["InstanceType"] for c, i in classed if c == code] for code in _VCPU_CODES},
        budgets,
        deadline,
    )

    instances: list[_PoolInstance] = []
    devices: dict[str, list[tuple[str, bool]]] = {}  # volume -> (instance, deleted with it) per referencing node
    for code, item in classed:
        state = str((item.get("State") or {}).get("Name") or "")
        if state in _DEPARTING_STATES:
            departing = True
        if code is not None:
            instances.append(
                _PoolInstance(
                    instance_id=item["InstanceId"],
                    code=code,
                    vcpus=float((sizes.get(code) or {}).get(item["InstanceType"], 0)),
                    state=state,
                    launched_at=_aware(item["LaunchTime"]) if item.get("LaunchTime") else None,
                    in_service=lifecycle.get(item["InstanceId"]) == "InService",
                    reservation=item.get("CapacityReservationId"),
                )
            )
        for mapping in item.get("BlockDeviceMappings") or []:
            ebs = mapping.get("Ebs") or {}
            if ebs.get("VolumeId"):
                devices.setdefault(ebs["VolumeId"], []).append(
                    (item["InstanceId"], bool(ebs.get("DeleteOnTermination")))
                )

    volumes = _pool_volumes(ec2, devices, failures, budgets, deadline)
    return _Pool(
        instances, volumes, departing=departing, disk_type=disk_type, failed=dict(failures), members=set(lifecycle)
    )


def _pool_volumes(ec2, devices: dict[str, list[tuple[str, bool]]], failures: Failures, budgets, deadline):
    """The pool instances' own volumes, each once, whose own attachment agrees with the node that names it."""
    if not devices:
        return []
    listed = failures.attempt(
        _STORAGE_CODES,
        lambda: listing_by_id(ec2.describe_volumes, "Volumes", VOLUME, "volume-id", sorted(devices), budgets, deadline),
    )
    if listed is None:
        return []
    failures.reject(listed, VOLUME)
    volumes: list[_PoolVolume] = []
    for item in listed.items:
        size, code = item.get("Size"), ec2_quota.storage_quota(item.get("VolumeType"))
        if not isinstance(size, int):
            failures.add(_volume_codes(item), QuotaReadIncomplete("incomplete", listed.operation))
            continue
        attached = _attachment(item)
        named = devices.get(item["VolumeId"]) or []
        consistent = (
            len(named) == 1
            and attached.settled
            and attached.owners == (named[0][0],)
            and attached.reclaimable == named[0][1]
        )
        if code is not None and not consistent:
            failures.add([code], QuotaReadIncomplete("inconsistent", listed.operation))
            continue
        volumes.append(_PoolVolume(item["VolumeId"], code, float(size), attached))
    described = listed.ids(VOLUME) | {str(v.get(VOLUME.id_key)) for v in listed.rejected}
    if set(devices) - described:
        # A volume a node names but no listing describes: its type, and so its quota, is unknown.
        failures.add(_STORAGE_CODES, QuotaReadIncomplete("incomplete", listed.operation))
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
        reason = as_incomplete(exc)
        note_unchecked("pipeline disk type", reason.category, reason.operation)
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
        if not instance.reservation:
            total += instance.vcpus
    return total


def _inventory_credit(pool: _Pool, inventory: _Inventory, codes: Iterable[str]) -> dict[str, float | None]:
    """The pool's reclaimable consumption per code, reconciled resource by resource against the inventory.

    A pool resource the inventory does not show exactly as the pool read saw it (missing while it counts, or
    with another quota, amount, reservation, owner or deletion behavior) is inconsistent evidence: every code
    involved is unchecked (None).
    """
    credit: dict[str, float | None] = {code: 0.0 for code in codes}

    def reject(*involved: str | None) -> None:
        for code in involved:
            if code in credit:
                credit[code] = None

    def add(code: str, amount: float) -> None:
        if credit.get(code) is not None:
            credit[code] = (credit[code] or 0.0) + amount

    for instance in pool.instances:
        seen = inventory.resources.get(instance.instance_id)
        if not instance.counts():
            if seen is not None:
                reject(instance.code, seen.code)
            continue
        if seen != instance.seen():
            reject(instance.code, seen.code if seen else None)
        elif not instance.reservation and instance.code:
            add(instance.code, instance.vcpus)
    for volume in pool.volumes:
        seen = inventory.resources.get(volume.volume_id)
        if volume.code is None:
            if seen is not None:
                reject(seen.code)
            continue
        if seen != volume.seen():
            reject(volume.code, seen.code if seen else None)
        elif volume.reclaimable:
            add(volume.code, volume.size)
    # The reverse direction: a volume the region shows attached to a pool node that the node did not name.
    named = {volume.volume_id for volume in pool.volumes}
    for volume_id, seen in inventory.resources.items():
        if seen.attachment and set(seen.attachment.owners) & pool.members and volume_id not in named:
            reject(seen.code)
    return credit


# --- one read ----------------------------------------------------------------------------------------


def identity_fingerprint(config: dict) -> str:
    """A digest of what identifies the deployment (the recorded snapshot, or the endpoint and CA without
    one): reads for different recorded identities are never coalesced into one result."""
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
    clients = traced(clients)
    now = now or datetime.now(timezone.utc)
    deadline = Deadline(deadline_at if deadline_at is not None else time.monotonic() + budgets.overall_seconds)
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
            with traced_operation("servicequotas:GetServiceQuota"):
                deadline.check()
                limits[code] = _read_limit(servicequotas, dim)
            limit_cache.put(key, {"limit": limits[code]})
        except QuotaReadIncomplete as exc:
            reasons[code] = exc

    usage: dict[str, _Usage] = {}
    credit: dict[str, float | None] = {}
    inventory_needed: list[str] = []
    for code, limit in limits.items():
        metric = _suitable_metric(ec2_quota.DIMENSIONS[code], limit.usage_metric)
        if metric is None:
            inventory_needed.append(code)
            continue
        try:
            with traced_operation("cloudwatch:GetMetricData"):
                value, at = _metric_usage(clients("cloudwatch"), metric, now, budgets, deadline)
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

    vcpu_codes = [c for c in inventory_needed if ec2_quota.DIMENSIONS[c].unit == "vCPU"]
    disk_codes = [c for c in inventory_needed if ec2_quota.DIMENSIONS[c].unit == "GiB"]
    for codes, read in ((vcpu_codes, _instance_vcpu_inventory), (disk_codes, _volume_inventory)):
        if not codes:
            continue
        try:
            sampled = datetime.now(timezone.utc)
            inventory = read(clients("ec2"), codes, budgets, deadline, account=caller_account)
        except Exception as exc:
            for code in codes:
                reasons[code] = as_incomplete(exc)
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
