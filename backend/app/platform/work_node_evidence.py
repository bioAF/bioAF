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

    def reported(self) -> frozenset[tuple[str | None, str]]:
        """(request key, ID) for every instance a request's own evidence named, and (None, ID) for every one reported
        for the launch but tied to no request (persisted before any verdict, never attributed by position)."""
        return frozenset((i.request_key, i.id) for i in self.instances if i.id)


async def with_listing(facts: LaunchFacts, list_pages, *, session_id, attempt_id, report=None) -> LaunchFacts:
    """``facts`` with every VM the provider's listing of the launch's recorded deployment names for this launch (its
    session and attempt labels or tags): the reconciliation an interrupted read requires, as part of the same fact
    collection (adapters supply ``list_pages(on_page)``, which awaits ``on_page`` with each page's ``ManagedInstance``
    records before it reads the next and raises when any page cannot be read).

    Each VM listed and not already among ``facts`` is reported as ``(None, ID)`` (attributed to no request, never by
    position) with where it was listed (``located``) as its page arrives, and every deletion a listing record reports
    (``ManagedInstance.deletion``, known VMs included) is reported as deletion evidence, so ``report`` is required
    whenever a listing may report one. A VM the listing shows is visible, whatever the request reads said
    (contradictory evidence the verdict never resolves in favour of removal). The result is incomplete when any page could not be read (what earlier pages showed is already
    reported), when a record of this launch carries no immutable ID, or when the listing omits a VM the request reads
    found visible (a listing that lags proves nothing). Only facts: the verdict decides."""
    from dataclasses import replace

    known = {i.id for i in facts.instances}
    listed: set[str] = set()
    deleting: set[str] = set()  # IDs a listing record reports being deleted (known ones included)
    added: dict[str, InstanceFact] = {}
    anonymous: list[object] = []

    async def on_page(page) -> None:
        new, where, gone = [], {}, set()
        for record in page:
            if str(getattr(record, "session_id", "") or "") != str(session_id):
                continue
            if getattr(record, "launch_attempt_id", None) not in (None, attempt_id):
                continue  # another launch attempt of the node: never this launch's
            iid = str(getattr(record, "provider_instance_id", "") or "")
            if not iid:
                anonymous.append(record)
                continue
            listed.add(iid)
            if getattr(record, "deletion", None) in (DELETION_DELETING, DELETION_DELETED) and iid not in deleting:
                deleting.add(iid)
                gone.add(iid)
            if iid not in known and iid not in added:
                added[iid] = InstanceFact(
                    id=iid,
                    visible=True,
                    name=getattr(record, "name", None),
                    zone=getattr(record, "zone", None),
                    session_id=str(session_id),
                    launch_attempt_id=getattr(record, "launch_attempt_id", None),
                    state=getattr(record, "state", None),
                )
                new.append((None, iid))
                where[iid] = (getattr(record, "zone", None), getattr(record, "name", None))
        if (new or gone) and report is not None:
            await report(frozenset(new), frozenset(gone), located=where)  # a failure stops the read

    complete = facts.complete
    try:
        await list_pages(on_page)
    except Exception:
        complete = False
    if anonymous or any(i.visible and i.id not in listed for i in facts.instances):
        complete = False

    # A VM the listing shows exists, whatever the request reads said. Its deletion is already reported as evidence
    # (above), which the verdict refuses before anything else about that VM.
    instances = tuple(replace(i, visible=True) if i.id in listed else i for i in (*facts.instances, *added.values()))
    return replace(facts, instances=instances, complete=complete)


def observed_fact(iid: str, zone: str, name: str, observation) -> InstanceFact | None:
    """The fact an observation of exactly the VM ``iid`` where it was listed (reported for the launch, attributed to
    no request) establishes, judged as a bound VM's release is (``proves_released``): deleted when it proves this VM
    gone, otherwise visible unless absent, with the observation's own deletion facts. None when the read failed."""
    from app.platform.work_node_inventory import proves_released

    if observation.state == "unknown":
        return None
    gone = proves_released(observation)
    absent = observation.state in ("absent", "terminated")
    return InstanceFact(
        id=iid,
        visible=not gone and not absent,
        deletion=DELETION_DELETED if gone else (DELETION_UNKNOWN if absent else observation.deletion),
        name=name,
        zone=zone,
        state=observation.state,
    )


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
    """Every immutable ID this launch has ever named (its requests' evidence, IDs reported for it but attributed to no
    request, deletion evidence and any recorded removal)."""
    if journal is None:
        return frozenset()
    named = {i for r in journal.requests if r.state != "refused" for i in r.named_ids}
    removal = getattr(journal, "removal", None)
    deleted = set(getattr(journal, "deletions", ()) or ()) | set(getattr(journal, "listed", ()) or ())
    return frozenset(named | deleted | set(removal.ids if removal is not None else ()))


def evidence_complete(journal) -> bool:
    """Whether the launch's recorded evidence can be decided on at all: readable, and no read is open on it (a read
    still running, or one whose observations may never have been persisted: either may hold an identity the journal
    lacks, so nothing that relies on the journal naming every identity holds while one is open)."""
    return journal is not None and not getattr(journal, "open_read", None)


def proof_covers(proof_ids, journal) -> bool:
    """A release proof is valid only when it covers every identity the launch has named so far (a later identity
    voids it) and the launch's evidence is complete (an open read may name one the proof does not)."""
    known = identities(journal)
    return evidence_complete(journal) and bool(known) and known <= set(proof_ids or ())


def covers_bound(journal, bound: str) -> bool:
    """Whether a proof about the one bound VM ``bound`` speaks for the whole launch: its evidence is complete and it
    names no identity but that one. A row with no launch journal (an earlier release's) has nothing more to say."""
    if journal is None:
        return True
    return evidence_complete(journal) and identities(journal) <= {bound}


def _bound_journal(binding: dict):
    """The launch journal a binding carries (``raw_journal``): ``(True, journal)``; ``(True, None)`` for a launch that
    recorded none (an earlier release's); ``(False, None)`` when it is unreadable."""
    raw = binding.get("raw_journal")
    if raw is None:
        return True, None
    if not isinstance(raw, dict):
        return False, None
    from app.platform.work_node_journal import JournalError, read_journal

    try:
        journal = read_journal({"launch_journal": raw})
    except JournalError:
        return False, None
    return journal is not None, journal


def observation_releases(binding: dict, observation) -> bool:
    """The release decision for a bound VM (Stop's confirmation, key replacement): the provider proves exactly this
    VM gone (``proves_released``) and that proof speaks for the whole launch (``covers_bound``). Every caller that
    lets go of a bound row's keys on an observation consumes this, so they never disagree."""
    from app.platform.work_node_inventory import proves_released

    if not proves_released(observation):
        return False
    bound = str(binding.get("provider_instance_id") or "")
    readable, journal = _bound_journal(binding)
    if not readable:
        return False
    if not bound:
        # Bound by name alone: the proof is about that name, so it speaks for the launch only when the launch names
        # no immutable ID at all and no read is open on it.
        return bool(binding.get("instance_name")) and (
            journal is None or (evidence_complete(journal) and not identities(journal))
        )
    return covers_bound(journal, bound)


def launch_verdict(journal, facts: LaunchFacts | None = None, *, proof_ids=None) -> Verdict:
    """The one decision. ``journal``: the launch's recorded evidence (None: unreadable). ``facts``: a fresh provider
    read (None: decide from recorded evidence alone). ``proof_ids``: the IDs a durable release proof covers."""
    if journal is None:
        return Verdict("unresolved", reason="unreadable launch evidence")
    if not evidence_complete(journal):
        # Before anything else, release proof and removal included: an open read may hold an identity the journal
        # lacks, and no proof about the identities it does name can speak for one it does not.
        return Verdict("unresolved", reason="a read's evidence may be lost")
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
    if known:
        # Removed: every identity ever named has its own proof of deletion and none is visible.
        if not visible and all(by_id.get(i) is not None and by_id[i].deletion == DELETION_DELETED for i in known):
            return Verdict("removed", ids=frozenset(known))
        if removal is not None:
            return Verdict("unresolved", reason="contradicts the recorded removal")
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
    being deleted, and the persisted evidence authorizes it (``persisted_authorizes``)."""
    if getattr(observation, "deletion", DELETION_NONE) != DELETION_NONE:
        return False
    return persisted_authorizes(binding)


def persisted_authorizes(binding: dict) -> bool:
    """The persisted half of the authority decision for a bound VM, shared by live Stop and every recovery of one
    (one complete decision, never a part of it): the row reads as bound (``vm_evidence``: its validated binding has
    no conflict, and it records both the VM's name and its verified immutable ID), no read ever recorded its
    deletion, the launch names no identity but the bound one, no removal is recorded and no read's evidence may be
    lost."""
    from app.platform.work_node_inventory import reads_bound

    if not reads_bound(binding) or binding.get("removal"):
        return False
    bound = str(binding.get("provider_instance_id") or "")
    readable, journal = _bound_journal(binding)
    if not bound or not readable:
        return False
    if journal is not None and (bound in set(journal.deletions) or journal.removal is not None):
        return False
    return covers_bound(journal, bound)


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
