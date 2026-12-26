"""The one owner of every launch evidence decision: identity, authority to act on a VM, removal and release.

Providers collect and normalize cloud facts (``LaunchFacts``: what each recorded request made, every instance the
cloud reported, its visibility and its deletion state) and never decide. The lifecycle persists every identity a
read reports before it asks for a verdict (I1). ``launch_verdict`` is the only place the invariants of the launch
evidence contract are applied; Stop, discovery, readiness, contact, key replacement and release-proof checks all
consume its ``Verdict`` and nothing else.

Verdict states:

- ``authorized``: exactly one identity, the cloud ties it to its request, it is visible, nothing is deleting it and
  no removal names it. The only state that permits binding, readiness, contact or deletion (``vm``).
- ``removed``: every identity the launch ever named is proven deleted and none is visible (``ids``).
- ``released``: a durable release proof covers every identity the launch ever named.
- ``nothing_made``: no identity anywhere and every request proven to have made nothing.
- ``unresolved``: anything else (incomplete, pending, contradictory). Keys are kept; nothing is acted on.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any


class EvidenceNotPersisted(Exception):
    """An observed identity could not be persisted: the read that observed it stops, and nothing is decided."""


# Deletion states a provider reports for an instance it saw.
DELETION_NONE = "none"  # no deletion evidence at all (and deletion history was readable)
DELETION_DELETED = "deleted"  # the provider's own proof that exactly this VM was deleted after the request
DELETION_DELETING = "deleting"  # deletion activity that proves nothing yet (pending, undated, terminating)
DELETION_UNKNOWN = "unknown"  # deletion history could not be read

# What one recorded request settled to, as the provider read it.
REQUEST_MADE = "made"  # its own evidence names a VM (or proves one was made)
REQUEST_REFUSED = "refused"  # its own evidence proves it made nothing
REQUEST_PENDING = "pending"  # still in progress
REQUEST_UNKNOWN = "unknown"  # unreadable, undated, foreign or otherwise inconclusive


@dataclass(frozen=True)
class InstanceFact:
    """One instance the cloud reported for this launch."""

    id: str
    request_key: str | None = None  # the request whose own evidence names it
    tied: bool = False  # the provider itself ties it to that request (its token, or its insert names it)
    visible: bool = False  # it exists now (running, stopped, provisioning)
    deletion: str = DELETION_UNKNOWN
    name: str | None = None
    zone: str | None = None
    session_id: str | None = None
    launch_attempt_id: str | None = None
    answered_by: str | None = None  # the request-side reference the provider ties to it
    native_type: str | None = None
    image_id: str | None = None
    state: str | None = None


@dataclass(frozen=True)
class LaunchFacts:
    """Everything a provider read about a launch's recorded requests, normalized, without any decision."""

    instances: tuple[InstanceFact, ...] = ()
    requests: Mapping[str, str] = field(default_factory=dict)  # request key -> REQUEST_*
    complete: bool = True  # every read the facts depend on finished

    def ids(self) -> frozenset[str]:
        return frozenset(i.id for i in self.instances)

    def reported(self) -> frozenset[tuple[str, str]]:
        """(request key, ID) for every instance a request's own evidence named (persisted before any verdict)."""
        return frozenset((i.request_key, i.id) for i in self.instances if i.request_key)


@dataclass(frozen=True, eq=False)  # compared as the mapping it is stored as
class Removal(Mapping):
    """The provider's proof that every VM a launch named was made and then deleted: a typed, validated record (a
    read-only mapping as stored). Never a binding: it authorizes no readiness, access or deletion."""

    ids: tuple[str, ...]
    instance_name: str
    zone: str
    proven_at: str
    operation: str | None = None

    def to_dict(self) -> dict:
        doc: dict[str, Any] = {
            "ids": list(self.ids),
            "instance_name": self.instance_name,
            "zone": self.zone,
            "proven_at": self.proven_at,
        }
        if self.operation:
            doc["operation"] = self.operation
        return doc

    def __getitem__(self, key: str) -> Any:
        return self.to_dict()[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self.to_dict())

    def __len__(self) -> int:
        return len(self.to_dict())


@dataclass(frozen=True)
class Verdict:
    state: str
    vm: InstanceFact | None = None  # ``authorized`` only
    ids: frozenset[str] = frozenset()  # ``removed``: every identity proven deleted
    reason: str = ""

    @property
    def authorizes(self) -> bool:
        return self.state == "authorized"

    @property
    def releases_credentials(self) -> bool:
        return self.state in ("released", "nothing_made")


def identities(journal) -> frozenset[str]:
    """Every immutable ID this launch has ever named (its requests' evidence and any recorded removal)."""
    if journal is None:
        return frozenset()
    named = {i for r in journal.requests if r.state != "refused" for i in r.named_ids}
    removal = getattr(journal, "removal", None)
    deleted = set(getattr(journal, "deletions", ()) or ())
    return frozenset(named | deleted | set(removal.ids if removal is not None else ()))


def proof_covers(proof_ids, journal) -> bool:
    """A release proof is valid only when it covers every identity the launch has named so far (a later identity
    voids it)."""
    known = identities(journal)
    return bool(known) and known <= set(proof_ids or ())


def launch_verdict(journal, facts: LaunchFacts | None = None, *, proof_ids=None) -> Verdict:
    """The one decision. ``journal``: the launch's recorded evidence (None: unreadable). ``facts``: a fresh provider
    read (None: decide from recorded evidence alone). ``proof_ids``: the IDs a durable release proof covers."""
    if journal is None:
        return Verdict("unresolved", reason="unreadable launch evidence")
    known = identities(journal) | (facts.ids() if facts is not None else frozenset())
    if proof_ids is not None and known and known <= set(proof_ids):
        return Verdict("released", ids=frozenset(known))
    conflicting = any(r.conflicting for r in journal.requests if r.state != "refused")
    removal = journal.removal
    if facts is None:
        return Verdict("unresolved", reason="no provider read")
    if not facts.complete or any(s in (REQUEST_PENDING, REQUEST_UNKNOWN) for s in facts.requests.values()):
        return Verdict("unresolved", reason="incomplete provider facts")
    # Complete correspondence: the facts answer exactly the launch's recorded live requests (none omitted, none
    # unknown to the launch), every instance names its ID and a recorded request (or none), and no request reported
    # refused has an instance its own evidence names. Anything else is missing or contradictory evidence.
    live = {r.key for r in journal.requests if r.state != "refused"}
    if set(facts.requests) != live:
        return Verdict("unresolved", reason="the facts do not answer exactly the recorded requests")
    if any(not i.id or (i.request_key is not None and i.request_key not in live) for i in facts.instances):
        return Verdict("unresolved", reason="an instance fact without an identity or a recorded request")
    if any(facts.requests.get(i.request_key) == REQUEST_REFUSED for i in facts.instances if i.request_key):
        return Verdict("unresolved", reason="a refusal contradicted by an instance its request named")
    by_id = {i.id: i for i in facts.instances}
    visible = [i for i in facts.instances if i.visible]
    lost = bool(getattr(journal, "open_read", None))  # an earlier read's observations may never have been persisted
    if known:
        # Removed: every identity ever named has its own proof of deletion and none is visible.
        if not visible and all(by_id.get(i) is not None and by_id[i].deletion == DELETION_DELETED for i in known):
            return Verdict("removed", ids=frozenset(known))
        if removal is not None:
            return Verdict("unresolved", reason="contradicts the recorded removal")
        if lost:
            return Verdict("unresolved", reason="an earlier read's evidence may be lost")
        if conflicting or len(known) != 1:
            return Verdict("unresolved", reason="more than one identity")
        (only,) = known
        fact = by_id.get(only)
        others_settled = all(
            s == REQUEST_REFUSED for k, s in facts.requests.items() if fact is None or k != fact.request_key
        )
        if (
            fact is not None
            and only not in set(getattr(journal, "deletions", ()) or ())  # a deletion ever seen: never authorized
            and fact.tied
            and fact.visible
            and fact.deletion == DELETION_NONE
            and len(visible) == 1
            and others_settled
        ):
            return Verdict("authorized", vm=fact, ids=frozenset(known))
        return Verdict("unresolved", reason="the identity is not proven usable")
    if (
        removal is None
        and not lost
        and not conflicting
        and not facts.instances
        and all(s == REQUEST_REFUSED for s in facts.requests.values())
    ):
        # Every recorded live request (exactly those, by the check above) proven to have made nothing.
        return Verdict("nothing_made")
    return Verdict("unresolved", reason="no identity and not every request refused")


def observation_authorizes(binding: dict, observation) -> bool:
    """The authority decision for a bound VM at readiness, contact and deletion, from the observation and the
    persisted launch evidence alike (the same rules ``launch_verdict`` applies): nothing now shows the VM deleted or
    being deleted, no read ever recorded its deletion, the launch names no identity but the bound one, no removal is
    recorded and no read's evidence may be lost."""
    if getattr(observation, "deletion", DELETION_NONE) != DELETION_NONE or binding.get("removal"):
        return False
    bound = str(binding.get("provider_instance_id") or "")
    raw = binding.get("raw_journal")
    if not bound or not isinstance(raw, dict):
        return bool(bound) and raw is None  # a launch with no journal (an earlier release's) has nothing more to say
    from app.platform.work_node_journal import JournalError, read_journal

    try:
        journal = read_journal({"launch_journal": raw})
    except JournalError:
        return False
    if journal is None:
        return False
    if bound in set(journal.deletions) or journal.removal is not None or journal.open_read:
        return False
    return identities(journal) <= {bound}


def outcome_of(verdict: Verdict, facts: LaunchFacts | None):
    """The lifecycle's settlement outcome (``LaunchOutcome``) for a verdict: the one projection every consumer of a
    settlement reads (created, removed, none or unknown, with every reported identity)."""
    from app.platform.work_node_inventory import LaunchOutcome, ManagedInstance

    reported = facts.reported() if facts is not None else frozenset()
    if verdict.state == "authorized" and verdict.vm is not None:
        vm = verdict.vm
        return LaunchOutcome(
            "created",
            ManagedInstance(
                name=vm.name or vm.id,
                session_id=vm.session_id,
                zone=vm.zone,
                provider_instance_id=vm.id,
                launch_attempt_id=vm.launch_attempt_id,
                native_type=vm.native_type,
                image_id=vm.image_id,
                state=vm.state,
                answered_by=vm.answered_by,
            ),
            reported=reported,
        )
    if verdict.state == "removed" and facts is not None:
        first = next((i for i in facts.instances if i.id in verdict.ids), None)
        instance = (
            ManagedInstance(
                name=first.name or first.id,
                session_id=first.session_id,
                zone=first.zone,
                provider_instance_id=first.id,
                answered_by=first.answered_by,
            )
            if first is not None
            else None
        )
        return LaunchOutcome("removed", instance, removed=verdict.ids, reported=reported)
    if verdict.state == "nothing_made":
        return LaunchOutcome("none", reported=reported)
    return LaunchOutcome("unknown", reported=reported)
