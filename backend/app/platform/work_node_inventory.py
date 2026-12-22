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
