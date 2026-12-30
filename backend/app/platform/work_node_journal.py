"""The Work Node launch journal: what each launch asked each provider, read the same way everywhere.

A launch reserves one logical attempt and records every provider request before it is sent, then
the provider's answer as soon as it is known. The journal lives on the session row
(``provider_metadata["launch_journal"]``). This module is its only reader and the only place its
shape is defined; services and adapters use the typed records, never the raw dictionaries.

Version 2 adds the bound target, per-request idempotency, refusal reasons, timestamps and the
readiness and discovery deadlines. Rows written before it (version 1) are decoded here:

- GCE: ``{"key": zone, "state", "zone", "project"}``
- EC2: ``{"key": client_token, "state", "client_token", "region"}``

A version 1 ``failed`` request is one the provider proved it never acted on (GCE finished its
operation with an error, or EC2 refused it), which version 2 calls ``refused``.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from typing import TYPE_CHECKING, Any, Literal, NamedTuple

if TYPE_CHECKING:
    from app.platform.work_node_evidence import Removal

JOURNAL_KEY = "launch_journal"
JOURNAL_VERSION = 2

# requested: recorded, may have been sent. created: the provider answered with an instance.
# refused: the provider proved it made nothing for this request (reason says why).
RequestState = Literal["requested", "created", "refused"]
REQUEST_STATES = ("requested", "created", "refused")

# Why a request was refused. Only "capacity" lets placement move to another zone.
REFUSAL_CAPACITY = "capacity"
REFUSAL_QUOTA = "quota"
REFUSAL_PERMISSION = "permission"
REFUSAL_INVALID = "invalid_configuration"
REFUSAL_OTHER = "rejected"
# Not the provider's: the request was opened but never sent (placement's deadline passed first), so nothing can exist
# for it and it says nothing about the cloud.
REFUSAL_NOT_SENT = "not_sent"
REFUSAL_REASONS = (
    REFUSAL_CAPACITY,
    REFUSAL_QUOTA,
    REFUSAL_PERMISSION,
    REFUSAL_INVALID,
    REFUSAL_OTHER,
    REFUSAL_NOT_SENT,
)


class JournalError(ValueError):
    """A journal document that cannot be read safely (an unknown version or a malformed request)."""


def _iso(value: datetime | str | None) -> str | None:
    if value is None or isinstance(value, str):
        return value
    return value.isoformat()


def parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        from datetime import timezone

        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


@dataclass(frozen=True)
class LaunchRequest:
    """One provider request of a launch attempt, for exactly one candidate placement."""

    key: str
    state: RequestState
    zone: str | None = None
    # EC2: the subnet the request was sent to; its ClientToken is ``idempotency``.
    subnet: str | None = None
    idempotency: str | None = None
    # The deployment the request was sent in: ``location`` the GCP project or AWS account, ``region`` the Region.
    location: str | None = None
    region: str | None = None
    reason: str | None = None
    operation: str | None = None
    instance_id: str | None = None
    sent_at: str | None = None
    answered_at: str | None = None
    # Every immutable ID any observation of this request named, in the order seen, never shortened. More than one
    # is conflicting evidence: each must be resolved on its own before anything is bound, released or replaced.
    reported_ids: tuple[str, ...] = ()

    def to_dict(self) -> dict:
        doc = {k: v for k, v in asdict(self).items() if v is not None and k != "reported_ids"}
        if self.reported_ids:
            doc["reported_ids"] = list(self.reported_ids)
        return doc

    @property
    def named_ids(self) -> tuple[str, ...]:
        """Every immutable ID this request's evidence names (its answer's and every reported one), in order."""
        ids = [self.instance_id] if self.instance_id else []
        return tuple(dict.fromkeys([*ids, *self.reported_ids]))

    @property
    def conflicting(self) -> bool:
        """Evidence that names two VMs, or contradicts itself in a way IDs cannot express."""
        return len(self.named_ids) > 1 or self.reason == CONFLICTING_EVIDENCE

    @property
    def settled_without_vm(self) -> bool:
        return self.state == "refused"


@dataclass(frozen=True)
class Discovery:
    """The bounded automatic discovery of an unresolved launch (one read-only round per minute)."""

    cutoff: str | None = None
    rounds: int = 0
    next_check: str | None = None
    ended: str | None = None


@dataclass(frozen=True)
class LaunchJournal:
    version: int
    requests: tuple[LaunchRequest, ...] = ()
    runner: dict | None = None
    target: dict | None = None
    reserved_at: str | None = None
    readiness_deadline: str | None = None
    # The process observing readiness, so a restart's successor resumes it without overlapping it.
    readiness_runner: dict | None = None
    discovery: Discovery = field(default_factory=Discovery)
    # The launch's complete contract as its reservation committed it (``launch_doc``: attempt, owner, route,
    # recorded target, journal version): every later phase requires the row to still match it.
    reservation: dict | None = None
    # The created request exactly as the bind that recorded the VM read it (``request_doc``): every later phase
    # requires the journal's created request to still carry it (``work_node_inventory.answer_conflict``).
    answer: dict | None = None
    # How many requests this launch has opened, recorded with each one (``with_request``): a list shorter than
    # it is lost request history, never a reservation that sent nothing.
    sent: int = 0
    # The provider's proof that every VM this launch named was made and then deleted outside bioAF (``ids``,
    # ``instance_name``, ``zone``, ``operation``, ``proven_at``): a distinct, durable outcome. It is never a binding:
    # it authorizes no readiness, access or deletion, only the release accounting of a VM already gone.
    removal: "Removal | None" = None
    # Every immutable ID any read of this launch saw deleted or being deleted (evidence, never shortened): such a VM
    # is never authorized for use, contact or deletion, even when a later read no longer shows the deletion.
    deletions: tuple[str, ...] = ()
    # Every immutable ID the provider reported for this launch (by its own labels, tags or token) that no live
    # request's evidence names, attributed to none (evidence, never shortened): such a VM is never authorized and keeps
    # the launch unresolved until a read of exactly it, where it was listed (``located``), proves it deleted.
    listed: tuple[str, ...] = ()
    # Where each listed VM was listed: ID -> (zone, name). One without a location cannot be read by itself, so it keeps
    # the launch unresolved.
    located: dict = field(default_factory=dict)
    # A persisting settlement read in progress (its token): written before the read, cleared once nothing it observed
    # can have been lost. One left behind means an observation may never have reached the database: the launch stays
    # unresolved for authorization (only a proven removal resolves it). Bookkeeping, not part of the fingerprint.
    open_read: str | None = None

    @property
    def sent_any(self) -> bool:
        return bool(self.requests)

    @property
    def outstanding(self) -> tuple[LaunchRequest, ...]:
        """Requests that may have made a VM: everything not proved refused."""
        return tuple(r for r in self.requests if r.state != "refused")

    def request(self, key: str) -> LaunchRequest | None:
        return next((r for r in self.requests if r.key == key), None)

    def with_request(self, entry: LaunchRequest) -> "LaunchJournal":
        """This journal with ``entry`` merged in by key: earlier entries keep their order, and a known
        answer is never replaced by an earlier state (a late ``requested`` cannot undo ``created``)."""
        merged: list[LaunchRequest] = []
        placed = False
        for existing in self.requests:
            if existing.key != entry.key:
                merged.append(existing)
                continue
            placed = True
            merged.append(_merge_request(existing, entry))
        if not placed:
            merged.append(entry)
            return replace(self, requests=tuple(merged), sent=self.sent + 1)
        return replace(self, requests=tuple(merged))

    def to_dict(self) -> dict:
        # A legacy (version 1) journal stays one when this release updates it: it is written without a version
        # and never gains the evidence only a reservation of this release records (``LEGACY_ABSENT``).
        doc: dict[str, Any] = {"requests": [r.to_dict() for r in self.requests]}
        if self.version != 1:
            doc["version"] = JOURNAL_VERSION
            doc["sent"] = self.sent
        if self.runner is not None:
            doc["runner"] = self.runner
        if self.target is not None:
            doc["target"] = self.target
        if self.reservation is not None:
            doc["reservation"] = self.reservation
        if self.answer is not None:
            doc["answer"] = self.answer
        if self.removal is not None:
            doc["removal"] = self.removal.to_dict()
        if self.deletions:
            doc["deletions"] = list(self.deletions)
        if self.listed:
            doc["listed"] = [_listed_entry(i, self.located.get(i)) for i in self.listed]
        if self.open_read:
            doc["open_read"] = self.open_read
        if self.reserved_at:
            doc["reserved_at"] = self.reserved_at
        if self.readiness_deadline:
            doc["readiness_deadline"] = self.readiness_deadline
        if self.readiness_runner is not None:
            doc["readiness_runner"] = self.readiness_runner
        discovery = {k: v for k, v in asdict(self.discovery).items() if v not in (None, 0)}
        if discovery:
            doc["discovery"] = discovery
        return doc


_REMOVAL_REQUIRED = ("instance_name", "zone", "proven_at")


def _deletions(doc: dict) -> tuple[str, ...]:
    raw = _field(doc, "deletions", list) or []
    if not all(isinstance(i, str) and i for i in raw):
        raise JournalError("malformed launch deletions")
    return tuple(raw)


def _listed_entry(iid: str, where) -> dict:
    zone, name = where or (None, None)
    return {"id": iid, **({"zone": zone, "name": name} if zone and name else {})}


def _listed(doc: dict) -> dict:
    """The listed VMs (``listed``, in order) and where each was listed (``located``), as one validated record."""
    ids, located = [], {}
    for entry in _field(doc, "listed", list) or []:
        if isinstance(entry, str) and entry:
            ids.append(entry)  # recorded before locations were kept: unresolved until a read of it is possible
            continue
        if not (isinstance(entry, dict) and isinstance(entry.get("id"), str) and entry["id"]):
            raise JournalError("malformed launch listed VM")
        zone, name = entry.get("zone"), entry.get("name")
        if (zone is None) != (name is None) or any(
            v is not None and not (isinstance(v, str) and v) for v in (zone, name)
        ):
            raise JournalError("malformed launch listed VM")
        ids.append(entry["id"])
        if zone:
            located[entry["id"]] = (zone, name)
    return {"listed": tuple(ids), "located": located}


def validate_removal(raw: dict, requests, listed: dict | None = None) -> "Removal":
    """A removal record as every reader validates it (``JournalError`` when it does not agree with the launch)."""
    removal = _removal(raw, requests, listed)
    assert removal is not None
    return removal


def _removal(raw: dict | None, requests, listed: dict | None = None) -> "Removal | None":
    """A recorded removal, validated against the launch it belongs to: every ID it names is one this launch's
    requests named or one reported for it and attributed to none (``listed``: ``_listed``'s record), its zone is one of
    theirs, its operation (when recorded) is one of their own references, and
    its identity fields are all present. Anything else is unreadable evidence, never a removal anyone trusts."""
    if raw is None:
        return None
    ids = raw.get("ids")
    if not (isinstance(ids, list) and ids and all(isinstance(i, str) and i for i in ids)):
        raise JournalError("malformed launch removal")
    _text_fields(raw, ("instance_name", "zone", "operation", "proven_at"))
    if any(not raw.get(k) for k in _REMOVAL_REQUIRED):
        raise JournalError("a launch removal is missing its identity")
    _timestamps(raw.get("proven_at"))
    live = [r for r in requests if r.state != "refused"]
    listed = listed or {"listed": (), "located": {}}
    named = {i for r in live for i in r.named_ids} | set(listed["listed"])
    if not set(ids) <= named:
        raise JournalError("a launch removal names a VM its launch never named")
    places = [*(r.zone for r in live), *(zone for zone, _name in listed["located"].values())]
    zones = {str(z).rsplit("/", 1)[-1] for z in places if z}
    if zones and str(raw["zone"]).rsplit("/", 1)[-1] not in zones:
        # A launch that recorded zones: the removal is in one of them (a request recorded by subnet alone, as the
        # earlier release and single-subnet EC2 do, records no zone to compare; the provider's proof checked it).
        raise JournalError("a launch removal is in a zone its launch never used")
    own = {r.operation for r in live if r.operation} | {r.idempotency for r in live if r.idempotency}
    if raw.get("operation") and raw["operation"] not in own:
        raise JournalError("a launch removal cites an operation that is not its launch's own")
    from app.platform.work_node_evidence import Removal

    return Removal(
        ids=tuple(ids),
        instance_name=raw["instance_name"],
        zone=raw["zone"],
        proven_at=raw["proven_at"],
        operation=raw.get("operation") or None,
    )


def _target(raw) -> dict | None:
    """A recorded launch target, validated: a document whose nested evidence has the recorded shapes
    (placements a list of documents; deployment, image and storage documents). Anything else is unreadable."""
    if raw is None:
        return None
    if not isinstance(raw, dict) or not raw:
        raise JournalError("malformed launch target")
    placements = raw.get("placements")
    if placements is not None and not (isinstance(placements, list) and all(isinstance(p, dict) for p in placements)):
        raise JournalError("malformed launch target placements")
    for key in ("deployment", "image", "storage"):
        if raw.get(key) is not None and not isinstance(raw[key], dict):
            raise JournalError(f"malformed launch target {key}")
    for key in ("provider", "location", "region", "network"):
        if raw.get(key) is not None and not isinstance(raw[key], str):
            raise JournalError(f"malformed launch target {key}")
    image = raw.get("image") or {}
    if image.get("id") is not None and not (isinstance(image["id"], str) and image["id"]):
        raise JournalError("malformed launch target image id")
    storage = raw.get("storage") or {}
    for key in ("generation", "working_bucket"):
        if storage.get(key) is not None and not isinstance(storage[key], str):
            raise JournalError(f"malformed launch target storage {key}")
    for placement in placements or []:
        if any(placement.get(k) is not None and not isinstance(placement[k], str) for k in ("zone", "subnet_id")):
            raise JournalError("malformed launch target placement")
    return raw


def _keeping_evidence(existing: LaunchRequest, entry: LaunchRequest) -> LaunchRequest:
    """``existing`` (its state and answer unchanged) with every immutable ID ``entry`` adds kept as evidence: a merge
    never drops an identity (I1); two IDs on one request then read as conflicting evidence."""
    if existing.state == "refused":
        return existing  # a refusal names no VM (the reader rejects one that does): nothing to keep here
    ids = tuple(dict.fromkeys([*existing.named_ids, *entry.named_ids]))
    if ids == existing.named_ids:
        return existing
    return replace(existing, reported_ids=ids if len(ids) > 1 else ())


def _merge_request(existing: LaunchRequest, entry: LaunchRequest) -> LaunchRequest:
    if existing.state != "requested" and entry.state == "requested":
        return _keeping_evidence(existing, entry)  # a late "requested" never undoes an answer, nor drops evidence
    if existing.state == "created" and entry.state != "created":
        return _keeping_evidence(existing, entry)  # a later refusal never undoes a VM the provider said it made
    if existing.state == "created" and existing.instance_id and entry.instance_id not in (None, existing.instance_id):
        return _keeping_evidence(existing, entry)  # another immutable ID: a contradiction kept, never a replacement
    fields = {k: v for k, v in asdict(entry).items() if v is not None and k != "reported_ids"}
    merged = replace(existing, **fields)
    return _keeping_evidence(merged, entry) if entry.named_ids else merged


def launch_doc(node) -> dict:
    """The launch's complete contract, from a row: the document ``work_node_records._LAUNCH_DOC`` computes
    (attempt, owner, route, the journal's raw target, version, sender and reservation time, and the requested
    machine allocation: everything the reservation recorded that no later phase changes), JSON-normalized."""
    import json

    metadata = getattr(node, "provider_metadata", None)
    journal = metadata.get(JOURNAL_KEY) if isinstance(metadata, dict) else None
    journal = journal if isinstance(journal, dict) else {}
    return json.loads(
        json.dumps(
            {
                "attempt": node.launch_attempt_id,
                "user": node.user_id,
                "route": node.sync_route,
                "target": journal.get("target"),
                "version": journal.get("version"),
                "runner": journal.get("runner"),
                "reserved_at": journal.get("reserved_at"),
                # The machine it requested: readiness, after a restart too, verifies the VM against it.
                "allocation": metadata.get("allocation") if isinstance(metadata, dict) else None,
            }
        )
    )


def new_journal(*, runner: dict, reserved_at: datetime, target: dict | None = None) -> LaunchJournal:
    return LaunchJournal(version=JOURNAL_VERSION, runner=runner, target=target, reserved_at=_iso(reserved_at))


def read_journal(metadata: dict | None) -> LaunchJournal | None:
    """The launch journal of a session's ``provider_metadata``; None when the row has none.

    Raises JournalError for a document this code cannot read: callers treat that as unresolved
    evidence (never as "no request was sent").
    """
    if metadata is not None and not isinstance(metadata, dict):
        raise JournalError("session metadata is not a document")
    doc = (metadata or {}).get(JOURNAL_KEY)
    if doc is None:
        return None
    if not isinstance(doc, dict):
        raise JournalError("launch journal is not a document")
    version = doc.get("version", 1)
    try:
        if version == 1:
            return _read_v1(doc)
        if version == JOURNAL_VERSION:
            return _read_v2(doc)
    except JournalError:
        raise
    except (TypeError, ValueError, AttributeError, KeyError) as exc:
        # Any malformed field (a count that is not a number, a request that is not a document): unreadable
        # evidence, the one explicit unresolved result every consumer handles.
        raise JournalError(f"malformed launch journal ({type(exc).__name__})") from None
    raise JournalError(f"unknown launch journal version {version!r}")


def _text_fields(raw: dict, fields) -> None:
    """Every recorded request field is text (or absent): a number, list or document where a zone, project,
    subnet, token or immutable ID belongs is unreadable evidence, never coerced."""
    for name in fields:
        value = raw.get(name)
        if value is not None and not isinstance(value, str):
            raise JournalError(f"malformed launch request field {name}")


def _v1_request(raw: dict) -> LaunchRequest:
    if not isinstance(raw, dict):
        raise JournalError("malformed version 1 launch request")
    _text_fields(raw, ("key", "client_token", "zone", "project", "region", "state"))
    key = raw.get("key") or raw.get("client_token") or raw.get("zone")
    if not key:
        raise JournalError("malformed version 1 launch request")
    state = raw.get("state")
    if state == "failed":
        state = "refused"
    if state not in REQUEST_STATES:
        raise JournalError(f"unknown version 1 launch request state {raw.get('state')!r}")
    if "client_token" in raw:  # EC2
        return LaunchRequest(  # a version 1 EC2 entry recorded the Region (no account)
            key=key, state=state, idempotency=raw.get("client_token") or None, region=raw.get("region") or None
        )
    return LaunchRequest(  # GCE
        key=key, state=state, zone=raw.get("zone") or None, location=raw.get("project") or None
    )


_V2_FIELDS = frozenset(LaunchRequest.__dataclass_fields__)


def _v2_request(raw: dict, *, modern: bool = True) -> LaunchRequest:
    if not isinstance(raw, dict) or not raw.get("key") or raw.get("state") not in REQUEST_STATES:
        raise JournalError("malformed launch request")
    if raw.get("state") == "refused" and raw.get("instance_id"):
        # A refusal proves nothing was made; one naming a VM contradicts itself and is never read as either.
        raise JournalError("a refused launch request names a VM")
    if modern and raw.get("state") == "refused" and not (raw.get("reason") and raw.get("answered_at")):
        # A refusal of this release is affirmative evidence: the provider's (or a settlement's) reason, recorded
        # when it answered. A state alone proves nothing. (A legacy journal's refusals, recorded by the earlier
        # release as "failed" with neither, keep the legacy reading however often they are rewritten.)
        raise JournalError("a refused launch request records no refusal")
    _text_fields(raw, _V2_FIELDS - {"reported_ids"})
    _timestamps(raw.get("sent_at"), raw.get("answered_at"))
    reported = raw.get("reported_ids")
    if reported is not None and (not isinstance(reported, list) or not all(isinstance(i, str) and i for i in reported)):
        raise JournalError("malformed launch request field reported_ids")
    if reported and raw.get("state") == "refused":
        raise JournalError("a refused launch request names a VM")
    fields = {k: v for k, v in raw.items() if k in _V2_FIELDS and k != "reported_ids"}
    return LaunchRequest(**fields, reported_ids=tuple(reported or ()))


def coerce_requests(requests) -> tuple[LaunchRequest, ...]:
    """Typed requests from typed records or raw entries of either version (adapter boundary)."""
    out = []
    for raw in requests or ():
        if isinstance(raw, LaunchRequest):
            out.append(raw)
        elif isinstance(raw, dict) and ("client_token" in raw or "project" in raw or raw.get("state") == "failed"):
            out.append(_v1_request(raw))
        elif isinstance(raw, dict) and set(raw) <= _V2_FIELDS:
            out.append(_v2_request(raw))
        else:
            out.append(_v1_request(raw))
    return tuple(out)


def _field(doc: dict, name: str, kind: type):
    """A journal field: absent (or null) is None; present, it must be ``kind``. A present field of another type
    (``requests: {}``, a text runner) is unreadable evidence, never read as empty or absent."""
    value = doc.get(name)
    if value is not None and not isinstance(value, kind):
        raise JournalError(f"malformed launch journal field {name}")
    return value


def _requests(doc: dict) -> list:
    """The recorded request list. Every writer of either version records it (empty before the first send), so
    a reservation that never sent is ``[]``: a missing or null list is missing evidence, never "nothing sent"."""
    requests = _field(doc, "requests", list)
    if requests is None:
        raise JournalError("launch journal has no request list")
    return requests


# Evidence only a reservation of this release records with its launch. A genuine legacy (version 1) journal, as
# the earlier release wrote it, has none of it; a journal that has any of it is a modern record, and one with any
# of it removed (its target, or its version) is incomplete evidence, never read as legacy.
LEGACY_ABSENT = ("target", "reservation", "reserved_at", "answer", "sent")  # deletions: either version


def candidate_key(attempt_id: str, index: int) -> str:
    """The idempotency identity of one candidate request (EC2 ClientToken: at most 64 characters): derived from
    the launch's immutable contract (its attempt and the placement's index in its recorded target), so any phase
    can tell whether a recorded request is the one this launch sent there."""
    return f"{attempt_id}-{index}"


# The reason a settlement records on the request it found made the VM (its reply was lost): such an answer
# carries no reply's own correlation (operation, immutable ID), only the settlement's.
SETTLED_CREATED = "settled"
# Recorded on a still-outstanding request whose reply contradicted itself (a failed insert naming a VM that exists,
# an operation that named one VM and then another): no settlement binds, fails over from or releases it until an
# operator reconciles it.
CONFLICTING_EVIDENCE = "conflicting_evidence"


def _read_v1(doc: dict) -> LaunchJournal:
    present = [k for k in LEGACY_ABSENT if k in doc]
    if present:
        raise JournalError(f"a legacy launch journal never records {', '.join(present)}")
    # Its requests as the earlier release recorded them, or as this release rewrote them (``to_dict``).
    requests = [_v1_request(raw) if _v1_shaped(raw) else _v2_request(raw, modern=False) for raw in _requests(doc)]
    # Evidence fields are version independent: a removal recorded on an earlier release's journal is kept.
    return LaunchJournal(
        version=1,
        requests=tuple(requests),
        removal=_removal(_field(doc, "removal", dict), requests, _listed(doc)),
        deletions=_deletions(doc),
        **_listed(doc),
        **_bookkeeping(doc),
    )


def _v1_shaped(raw) -> bool:
    return not isinstance(raw, dict) or not set(raw) <= _V2_FIELDS or "project" in raw or raw.get("state") == "failed"


def _timestamps(*values) -> None:
    """Recorded times are times: text that is not one is unreadable evidence here, never a parse failure later
    that leaves a launch neither advanced nor expired."""
    for value in values:
        if value is not None:
            parse_time(value)  # ValueError: read_journal's one unreadable result


def _bookkeeping(doc: dict) -> dict:
    """The fields either version carries: its sender, readiness and discovery records."""
    discovery_raw = _field(doc, "discovery", dict) or {}
    _text_fields(discovery_raw, ("cutoff", "next_check", "ended"))
    readiness_runner = _field(doc, "readiness_runner", dict) or {}
    _text_fields(readiness_runner, ("seen_at",))
    _timestamps(
        _field(doc, "readiness_deadline", str),
        discovery_raw.get("cutoff"),
        discovery_raw.get("next_check"),
        readiness_runner.get("seen_at"),
    )
    return {
        "open_read": _field(doc, "open_read", str),
        "runner": _field(doc, "runner", dict),
        "readiness_deadline": _field(doc, "readiness_deadline", str),
        "readiness_runner": _field(doc, "readiness_runner", dict),
        "discovery": Discovery(
            cutoff=discovery_raw.get("cutoff"),
            rounds=int(discovery_raw.get("rounds") or 0),
            next_check=discovery_raw.get("next_check"),
            ended=discovery_raw.get("ended"),
        ),
    }


def _read_v2(doc: dict) -> LaunchJournal:
    requests = [_v2_request(raw) for raw in _requests(doc)]
    if doc.get("target") is None:
        # Every version 2 journal was written by a reservation that recorded its target: one without it is
        # incomplete evidence, never a legacy launch.
        raise JournalError("a version 2 launch journal has no recorded target")
    sent = doc.get("sent")
    if not isinstance(sent, int) or isinstance(sent, bool) or sent != len(requests):
        # Every request opened is counted with it: a list that does not match the count is lost (or added)
        # request history, never read as what was sent.
        raise JournalError("the launch journal's requests do not match its send count")
    _timestamps(_field(doc, "reserved_at", str))
    return LaunchJournal(
        version=JOURNAL_VERSION,
        requests=tuple(requests),
        target=_target(doc.get("target")),
        reserved_at=_field(doc, "reserved_at", str),
        reservation=_field(doc, "reservation", dict),
        answer=_field(doc, "answer", dict),
        removal=_removal(_field(doc, "removal", dict), requests, _listed(doc)),
        deletions=_deletions(doc),
        **_listed(doc),
        sent=sent,
        **_bookkeeping(doc),
    )


# -- Read markers (``LaunchJournal.open_read``) -----------------------------------------------------------------------


@dataclass(frozen=True)
class ReadMarker:
    """A launch read's marker, as the journal records it: a read of the launch is unfinished and may have observed
    evidence it never persisted. ``scope``: what it reads (``launch``, ``bound`` or ``send``). ``owner``: the process
    holding it (a runner record: container, start, PID, process token and backend registration generation), None when
    unknown. ``inherits``: it continues an interrupted read. ``carried``: observations it could not persist as evidence,
    written into the marker instead (``Carried``), validated against the launch; None when what it carries is malformed
    or names no live recorded request (then nothing may take it over)."""

    token: str
    scope: str
    owner: dict | None
    inherits: bool
    carried: "Carried | None"


class Carried(NamedTuple):
    """Evidence a read could not persist, carried in its marker: the same evidence ``persist`` writes. ``pairs``:
    ``(request key or None, ID)``; ``deletions``: IDs; ``located``: ``(ID, zone, name)`` for VMs attributed to none."""

    pairs: frozenset = frozenset()
    deletions: frozenset = frozenset()
    located: frozenset = frozenset()

    def __bool__(self) -> bool:
        return bool(self.pairs or self.deletions or self.located)

    def where(self) -> dict:
        return {iid: (zone, name) for iid, zone, name in self.located}


def marker_token(*, scope: str, owner: dict, inherits: bool = False, carried=None, unique: str) -> str:
    """The stored form of a read marker (``read_marker`` reads it back)."""
    import json

    doc: dict = {
        "t": unique,
        "s": scope,
        "p": owner.get("process"),
        "r": {k: v for k, v in owner.items() if k not in ("process", "generation")},
    }
    if owner.get("generation"):
        doc["g"] = owner["generation"]
    if inherits:
        doc["i"] = True
    if carried:
        pairs = sorted(([k, i] for k, i in carried.pairs), key=lambda p: (p[0] or "", p[1]))
        doc["l"] = {"pairs": pairs, "deletions": sorted(carried.deletions)}
        if carried.located:
            doc["l"]["located"] = sorted([list(entry) for entry in carried.located])
    return json.dumps(doc, sort_keys=True, default=str)


def read_marker(token: str | None, journal: "LaunchJournal | None" = None) -> ReadMarker | None:
    """The marker ``token`` names, or None when there is none. A token that is not a marker document is a settlement's
    of an unknown owner (never taken over). Carried observations are validated: every pair a live recorded request's
    key (or null: attributed to none) and a non-empty immutable ID, every deletion a non-empty ID; anything else makes
    ``carried`` None."""
    import json

    if not token:
        return None
    try:
        doc = json.loads(token)
    except (TypeError, ValueError):
        doc = None
    if not isinstance(doc, dict):
        return ReadMarker(token=token, scope="launch", owner=None, inherits=False, carried=None)
    runner = doc.get("r") if isinstance(doc.get("r"), dict) else None
    owner = None
    if runner is not None:
        owner = {**runner, "process": doc.get("p")}
        if doc.get("g"):
            owner["generation"] = doc["g"]
    return ReadMarker(
        token=token,
        scope=str(doc.get("s") or "launch"),
        owner=owner,
        inherits=bool(doc.get("i")),
        carried=_carried(doc, journal),
    )


def _carried(doc: dict, journal) -> Carried | None:
    if "l" not in doc:
        return Carried()
    lost = doc.get("l")
    if not isinstance(lost, dict) or journal is None:
        return None
    pairs, deletions, located = lost.get("pairs", []), lost.get("deletions", []), lost.get("located", [])
    if not isinstance(pairs, list) or not isinstance(deletions, list) or not isinstance(located, list):
        return None
    live = {r.key for r in journal.requests if r.state != "refused"}
    kept = set()
    for pair in pairs:
        if not (isinstance(pair, list) and len(pair) == 2 and isinstance(pair[1], str) and pair[1]):
            return None
        if pair[0] is not None and (not isinstance(pair[0], str) or pair[0] not in live):
            return None
        kept.add((pair[0], pair[1]))
    if not all(isinstance(d, str) and d for d in deletions):
        return None
    unattributed = {i for k, i in kept if k is None}
    places = set()
    for entry in located:
        # Only where a carried VM attributed to no request was listed: its ID, zone and name, all text.
        if not (isinstance(entry, list) and len(entry) == 3 and all(isinstance(v, str) and v for v in entry)):
            return None
        if entry[0] not in unattributed:
            return None
        places.add(tuple(entry))
    return Carried(frozenset(kept), frozenset(deletions), frozenset(places))
