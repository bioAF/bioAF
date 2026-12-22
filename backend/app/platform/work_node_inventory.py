"""Work Node provider inventory records, shared by the adapters and the first-update gate (plan 03A)."""

from __future__ import annotations

from dataclasses import dataclass


class InventoryUnavailable(Exception):
    """The provider could not list Work Node instances; safety cannot be proven."""


@dataclass(frozen=True)
class ManagedInstance:
    """One existing (not terminated/deleted) instance labelled as a bioAF Work Node."""

    name: str
    session_id: str | None
    zone: str | None = None
    provider_instance_id: str | None = None
    launch_attempt_id: str | None = None
    # What the provider reports the instance is (empty when the read did not say).
    native_type: str | None = None
    image_id: str | None = None
    state: str | None = None


@dataclass(frozen=True)
class LaunchOutcome:
    """What a launch attempt's recorded provider requests settled to.

    ``created``: a VM exists for it (``instance``); ``none``: the provider confirms none was made;
    ``unknown``: not yet provable either way, so the node's credentials are kept.
    """

    state: str
    instance: ManagedInstance | None = None


def journal_entry(key: str, state: str, **fields) -> dict:
    """One recorded provider request of a launch attempt: written before it is sent ("requested"),
    then updated with the provider's answer ("created" or "failed")."""
    return {"key": key, "state": state, **fields}


@dataclass(frozen=True)
class Placement:
    """One candidate place a Work Node request can be sent: a zone and, on EC2, the subnet in it."""

    zone: str | None
    subnet_id: str | None = None

    @property
    def key(self) -> str:
        return self.subnet_id or self.zone or ""

    def to_dict(self) -> dict:
        return {k: v for k, v in (("zone", self.zone), ("subnet_id", self.subnet_id)) if v}


@dataclass(frozen=True)
class LaunchTarget:
    """Where one launch may place its VM, read once from one verified deployment snapshot.

    ``provider`` is the Work Node backend (``gce`` or ``ec2``); ``location`` the GCP project or AWS
    account; ``placements`` the ordered candidates (one per zone). Bound to the launch when it is
    reserved and reconciled on afterwards, even if the installation's defaults change.
    """

    provider: str
    location: str
    region: str
    placements: tuple[Placement, ...]
    network: str | None = None

    def to_dict(self) -> dict:
        doc = {
            "provider": self.provider,
            "location": self.location,
            "region": self.region,
            "placements": [p.to_dict() for p in self.placements],
        }
        if self.network:
            doc["network"] = self.network
        return doc


@dataclass(frozen=True)
class RequestOutcome:
    """What one candidate request's reply proves.

    ``created``: the provider answered with this request's instance. ``refused``: it proved it made
    nothing (``reason``: capacity, quota, permission, invalid_configuration, rejected); only a capacity
    refusal lets placement move to another zone. ``uncertain``: anything else (a timeout, transport
    loss, throttling, a server error, an unfinished operation): the request stays outstanding and is
    reconciled, never replayed or treated as free capacity.
    """

    kind: str
    reason: str | None = None
    instance: ManagedInstance | None = None
    operation: str | None = None
    detail: str | None = None


@dataclass(frozen=True)
class InstanceObservation:
    """One read of a bound Work Node instance.

    ``state``: pending, running, stopping, stopped, terminated, absent (the provider confirms there is
    no such instance) or unknown (the read failed). ``identity_matches`` is False when the instance
    under the recorded name or ID carries another session's or launch's labels or another immutable ID:
    such an instance is never contacted, bound or deleted. ``gpu_count`` and ``native_type`` are the
    provider's own report, for comparison with the requested allocation. ``absence_proven`` is False when
    an ``absent`` answer cannot by itself prove the instance is gone (EC2's NotFound also answers for an
    instance its reads do not show yet): the lifecycle then needs its own termination evidence.
    """

    state: str
    identity_matches: bool = True
    absence_proven: bool = True
    instance_id: str | None = None
    external_address: str | None = None
    internal_address: str | None = None
    native_type: str | None = None
    image_id: str | None = None
    gpu_count: int | None = None
    failure_reason: str | None = None
    failure_message: str | None = None


def binding_of(node) -> dict:
    """The recorded binding a provider reads or acts on for ``node`` (a ComputeSession)."""
    return {
        "instance_name": node.gce_instance_name,
        "zone": node.gce_zone,
        "location": node.gce_project_id,
        "provider_instance_id": node.provider_instance_id,
        "launch_attempt_id": node.launch_attempt_id,
        "session_id": node.id,
        "sync_route": node.sync_route,
    }
