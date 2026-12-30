"""Work Node provider inventory records, shared by the adapters and the first-update gate (plan 03A)."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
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
    # The request-side value the provider itself ties to this VM (normalized evidence, the adapter's to read: the
    # ClientToken the instance reports, the insert operation that names exactly this VM). None: unverified.
    answered_by: str | None = None
    # The provider's deletion state for it, normalized (``work_node_evidence.DELETION_*``); None when the read did not
    # say (an inventory record of a VM being terminated reports ``deleting``).
    deletion: str | None = None


@dataclass(frozen=True)
class LaunchOutcome:
    """What a launch attempt's recorded provider requests settled to.

    ``created``: a VM exists for it (``instance``); ``removed``: every VM it named was made and has since been
    deleted (``instance``: the first, ``removed``: all of them), never read as "nothing was made"; ``none``: the
    provider confirms none was made; ``unknown``: not yet provable either way, so the node's credentials are kept.
    """

    state: str
    instance: ManagedInstance | None = None
    # Immutable IDs the provider's own evidence shows were made for this launch's requests and have since been
    # deleted (a finished, successful delete of exactly that VM): the only way a reported ID settles to ``none``.
    removed: frozenset[str] = frozenset()
    # (request key, immutable ID) for every ID the provider's operations named for these requests: the lifecycle
    # keeps each one as that request's evidence.
    reported: frozenset[tuple[str, str]] = frozenset()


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
    # The rest of the one deployment snapshot a request is sent with (EC2: security group, instance profile),
    # recorded with the target so nothing is re-read from configuration between candidates or attempts.
    deployment: tuple[tuple[str, str], ...] = ()
    # Local (simulated) mode: no VM exists. Recorded so no real backend ever reads or acts on this binding,
    # and the simulated backend never acts on a real one.
    simulated: bool = False
    # The request field a reply's "created" answer carries as that reply's own correlation, as the adapter
    # supplies it (normalized evidence: a GCE insert operation, an EC2 immutable ID). Shared policy reads only
    # this field's name, never which provider it is.
    answer_correlation: str | None = None
    # The request field whose recorded value the provider must report for the VM (``ManagedInstance.answered_by``)
    # before any bind, initial or recovered: the one verification both paths share (``answer_verified``).
    answered_by_field: str | None = None

    def to_dict(self) -> dict:
        doc = {
            "provider": self.provider,
            "location": self.location,
            "region": self.region,
            "placements": [p.to_dict() for p in self.placements],
        }
        if self.simulated:
            doc["simulated"] = True
        if self.answer_correlation:
            doc["answer_correlation"] = self.answer_correlation
        if self.answered_by_field:
            doc["answered_by_field"] = self.answered_by_field
        if self.network:
            doc["network"] = self.network
        if self.deployment:
            doc["deployment"] = dict(self.deployment)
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
    # ``uncertain`` only: the reply contradicted itself (the adapter's reading of its own evidence). The request is
    # kept outstanding and marked so: nothing is ever settled from it automatically.
    conflict: bool = False
    # Every immutable ID the adapter's observations named for this request, in order (the instance's first).
    reported: tuple[str, ...] = ()


# The callback a launch's sender records evidence with while a request is outstanding (``send_request``'s
# ``report``): each call carries everything known so far, as an ``uncertain`` RequestOutcome.
ReportEvidence = Callable[[RequestOutcome], Awaitable[None]]
# The callback a settlement read passes each newly observed (request key, immutable ID), and the IDs it saw deleted or
# being deleted, to as soon as they are seen (``launch_facts``'s ``report``): the lifecycle persists them before the
# read goes on; a failure stops the read.
ReportIdentities = Callable[..., Awaitable[None]]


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
    # Evidence is never assumed: both are False unless the adapter's read established them.
    identity_matches: bool = False
    absence_proven: bool = False
    instance_id: str | None = None
    external_address: str | None = None
    internal_address: str | None = None
    native_type: str | None = None
    image_id: str | None = None
    gpu_count: int | None = None
    # GCE: the attached accelerator type (``nvidia-tesla-t4``); EC2's GPU ships with the instance type.
    gpu_model: str | None = None
    failure_reason: str | None = None
    failure_message: str | None = None
    # The provider's deletion facts for exactly this VM (``work_node_evidence.DELETION_*``): anything but "none" means
    # the VM may not be used, contacted or deleted again (``work_node_evidence.observation_authorizes``).
    deletion: str = "none"
    # The launch journal document exactly as this observation's own guarded evidence write left it (its read marker
    # cleared), when it wrote any: what its caller's later guarded writes adopt, so evidence it persisted itself never
    # fails them while evidence anyone else wrote still does. None when it wrote nothing.
    evidence_journal: dict | None = None
    # Whether that write added evidence (another identity, deletion facts), not only reconciled a read's marker.
    evidence_added: bool = False


def proves_released(observation) -> bool:
    """The one judgment of whether an observation proves the bound VM gone: the provider reports this exact
    VM (identity verified) terminated, or answers authoritatively that no such instance exists. An EC2
    NotFound is never enough (it also answers for an instance the provider does not show yet)."""
    if observation.state == "terminated":
        return bool(observation.identity_matches)
    return observation.state == "absent" and bool(observation.absence_proven)


# The facts a durable release proof names: exactly the VM, where it was, and which backend proved it.
_PROOF_FIELDS = ("vm", "instance_id", "instance_name", "zone", "location", "provider", "launch_attempt_id")


def _proof_facts(binding: dict) -> dict:
    return {
        "vm": binding.get("provider_instance_id") or binding.get("instance_name"),
        "instance_id": binding.get("provider_instance_id"),
        "instance_name": binding.get("instance_name"),
        "zone": binding.get("zone"),
        "location": binding.get("location"),
        "provider": binding.get("provider"),
        "launch_attempt_id": binding.get("launch_attempt_id"),
    }


def release_proof(binding: dict, observation, *, at: str, evidence_gap: str | None = None) -> dict | None:
    """The durable proof that the bound VM is gone, from an observation the one judgment accepts
    (``proves_released``), or None. Every Stop path records exactly this; every reader checks it with
    ``released_record``."""
    from app.platform.work_node_evidence import observation_releases

    if binding.get("conflict") or binding.get("simulated") or not observation_releases(binding, observation):
        return None  # the one release rule: this VM proven gone, and that proof speaking for the whole launch
    if not binding.get("provider_instance_id"):
        return None  # a durable proof names the immutable ID it is about
    return {
        **_proof_facts(binding),
        "state": observation.state,
        "identity_matches": bool(observation.identity_matches),
        "absence_proven": bool(observation.absence_proven),
        "at": at,
        # What is still owed with this release (no proven save), recorded in the same write as the proof.
        **({"evidence_gap": evidence_gap} if evidence_gap else {}),
    }


def simulated_release_proof(binding: dict, *, at: str) -> dict | None:
    """The release proof of a simulated (local mode) node, which has no VM: only for a simulated binding."""
    if not binding.get("simulated") or binding.get("conflict"):
        return None
    vm = binding.get("provider_instance_id") or binding.get("instance_name")
    return {**_proof_facts(binding), "state": "simulated", "simulated": True, "at": at} if vm else None


def released_record(node) -> dict | None:
    """The one check of a recorded release proof (``stop.gone``): valid terminal evidence for exactly the
    VM, location and backend the row records now, or None. Live Stop, interrupted and expired Stop recovery
    and key replacement all trust a recorded proof only through this."""
    gone = (((getattr(node, "provider_metadata", None) or {}).get("stop") or {}).get("gone")) or None
    if not isinstance(gone, dict):
        return None
    binding = binding_of(node)
    if binding.get("conflict"):
        return None
    if "removal" in gone:
        # The release of VMs proven deleted outside bioAF: valid only for an unbound row whose launch's validated
        # removal record is exactly the one the proof was recorded for (one reader, every journal version).
        from app.platform.work_node_journal import JournalError, read_journal

        try:
            journal = read_journal(getattr(node, "provider_metadata", None))
        except JournalError:
            return None
        from app.platform.work_node_evidence import proof_covers

        removal = journal.removal if journal is not None else None
        if removal is None or gone.get("removal") != removal:
            return None
        if binding.get("provider_instance_id") and str(binding["provider_instance_id"]) not in removal.ids:
            return None  # a bound row is released by a removal only when it covers the bound VM too
        if binding.get("instance_name") and binding.get("instance_name") != removal.instance_name:
            return None  # a row bound by name alone is released only for the VM under that name
        # The proof must cover every identity the launch has named so far: one learned later voids it (I4).
        if not proof_covers((gone.get("removal") or {}).get("ids"), journal):
            return None
        return gone if gone.get("absence_proven") is True else None
    facts = _proof_facts(binding)
    if any(str(gone.get(k) or "") != str(facts[k] or "") for k in _PROOF_FIELDS):
        return None
    state = gone.get("state")
    if binding.get("simulated"):
        return gone if state == "simulated" and gone.get("simulated") is True else None
    if not facts["instance_id"]:
        return None
    from app.platform.work_node_evidence import covers_bound
    from app.platform.work_node_journal import JournalError, read_journal

    try:
        journal = read_journal(getattr(node, "provider_metadata", None))
    except JournalError:
        return None
    if not covers_bound(journal, str(facts["instance_id"])):
        return None  # the launch has named another VM since, or a read on it is open: not covered (I4)
    if state == "terminated" and gone.get("identity_matches") is True:
        return gone
    if state == "absent" and gone.get("absence_proven") is True:
        return gone
    return None


def removal_release_proof(removal, *, at: str, evidence_gap: str | None) -> dict:
    """The durable release proof for VMs proven deleted outside bioAF (``released_record`` validates it)."""
    return {"removal": dict(removal), "at": at, "absence_proven": True, "evidence_gap": evidence_gap}


def reads_bound(binding: dict) -> bool:
    """Whether a recorded binding reads as ``bound`` (``vm_evidence``): no conflict in its validated reading, and both
    the VM's name and its verified immutable ID recorded. The one rule, for a row and for a binding alike."""
    return (
        not binding.get("conflict") and bool(binding.get("instance_name")) and bool(binding.get("provider_instance_id"))
    )


def vm_evidence(node) -> str:
    """The one reading of what a row records about its VM, which every consumer (Stop, key replacement)
    decides on: ``bound`` (its name and immutable ID), ``partial`` (its name, the ID not yet read),
    ``unbound_launch`` (no name, a launch attempt whose settlement says whether a VM exists), ``removed`` (no name,
    every VM its launch named proven deleted outside bioAF), ``none``
    (no VM identity and nothing ever launched), or ``unresolved``: an immutable ID with neither the name it was
    bound with nor the launch attempt that could correlate it again, or launch requests without an attempt. Unresolved evidence is never read as "no VM"."""
    binding = binding_of(node)
    if binding.get("conflict"):
        # The binding owner's validated reading comes first: conflicting or unreadable evidence never means "no
        # VM", whatever the row's identity columns say.
        return "unresolved"
    name, iid = getattr(node, "gce_instance_name", None), getattr(node, "provider_instance_id", None)
    if name:
        return "bound" if reads_bound(binding) else "partial"
    if getattr(node, "launch_attempt_id", None):
        from app.platform.work_node_journal import JournalError, read_journal

        try:
            journal = read_journal(getattr(node, "provider_metadata", None))
        except JournalError:
            return "unresolved"
        if journal is not None and journal.removal is not None:
            # Every VM it named was proven deleted outside bioAF (a durable removal, never a binding).
            return "removed"
        return "unbound_launch"  # its settlement correlates the VM again (a recorded ID must be the same one)
    if iid:
        return "unresolved"
    metadata = getattr(node, "provider_metadata", None)
    journal = metadata.get("launch_journal") if isinstance(metadata, dict) else None
    if journal is not None and not (isinstance(journal, dict) and journal.get("requests") == []):
        return "unresolved"  # a launch was journalled (or its record is unreadable): never "nothing launched"
    return "none"


def binding_of(node) -> dict:
    """The recorded binding a provider reads or acts on for ``node`` (a ComputeSession): the VM it bound and
    what its launch recorded about it (owner, image, deployment), which every observation is judged against."""
    from app.platform.work_node_journal import JournalError, read_journal

    metadata = getattr(node, "provider_metadata", None)
    # The versioned reader is the only interpretation of launch evidence: an unreadable journal is a binding
    # that is never read or acted on (``conflict``), whatever the row says.
    try:
        journal = read_journal(metadata)
        unreadable = None
    except JournalError:
        journal, unreadable = None, "journal"
    target = (journal.target if journal is not None else None) or {}
    if not isinstance(target, dict):
        target, unreadable = {}, "journal"
    requests = tuple(journal.requests) if journal is not None else ()
    raw_journal = (metadata or {}).get("launch_journal") if isinstance(metadata, dict) else None
    image = target.get("image") if isinstance(target.get("image"), dict) else {}
    placements = [p for p in target.get("placements") or [] if isinstance(p, dict)]
    return {
        "instance_name": node.gce_instance_name,
        "zone": node.gce_zone,
        "location": node.gce_project_id,
        "provider_instance_id": node.provider_instance_id,
        "launch_attempt_id": node.launch_attempt_id,
        "session_id": node.id,
        # When the session was created: dates a request an earlier release recorded without a send time.
        "created_at": getattr(node, "created_at", None),
        "organization_id": getattr(node, "organization_id", None),
        "user_id": getattr(node, "user_id", None),
        "sync_route": node.sync_route,
        # The deployment the launch bound: every read and action uses it, never the current configuration.
        "provider": target.get("provider") or None,
        # The Region it was sent in: its target's (version 2), else the one its requests recorded (version 1).
        "region": target.get("region") or _request_region(requests),
        "account": target.get("location") or None,
        "image_id": image.get("id") or None,
        "zones": sorted({str(p["zone"]) for p in placements if p.get("zone")}),
        "subnets": sorted({str(p["subnet_id"]) for p in placements if p.get("subnet_id")}),
        "network": target.get("network") or None,
        "simulated": _simulated(node, target),
        # Where the launch recorded it was sent: its target's project or account (version 2), else the
        # project its live request recorded (version 1). The one answer every recovery path uses.
        "recorded_location": target.get("location") or _request_location(requests),
        # The deployment snapshot every request was sent with (EC2: security group, instance profile).
        "deployment": dict(target.get("deployment") or {}) if isinstance(target.get("deployment"), dict) else {},
        # The exact places requests were sent (zone and, on EC2, the subnet with it): the created request's
        # when one was answered "created", else every request that may have made a VM.
        "pairs": _request_pairs(requests, placements),
        # The recorded target and requests themselves, which a write that depends on this binding guards on.
        "target_doc": target or None,
        "requests_doc": raw_journal.get("requests") if isinstance(raw_journal, dict) else None,
        # The raw recorded documents the database fingerprint reads (``work_node_records._BINDING_DOC``),
        # exactly as stored, so both sides compare the same thing however malformed it is.
        "raw_journal": raw_journal,
        "raw_allocation": metadata.get("allocation") if isinstance(metadata, dict) else None,
        # The row and its launch's journal must describe the same deployment: a binding they disagree on (or
        # whose journal cannot be read) is never interpreted (no observation of it is evidence of anything).
        "conflict": unreadable
        or _reservation_conflict(node, journal)
        or _binding_conflict(node, target, placements, requests, modern=journal is not None and journal.version != 1)
        or answer_conflict(node, journal),
    }


# Simulated (local mode) nodes recorded before launches marked their target simulated: only the local
# adapter names a node this way (a GCE VM is ``bioaf-worknode-<id>``, an EC2 one its instance ID).
LOCAL_NODE_PREFIX = "bioaf-worknode-local-"


def _simulated(node, target: dict) -> bool:
    if target:
        return bool(target.get("simulated"))
    return str(getattr(node, "gce_instance_name", "") or "").startswith(LOCAL_NODE_PREFIX)


def _request_location(requests) -> str | None:
    live = [r for r in requests if r.state != "refused"]
    created = [r for r in live if r.state == "created"]
    locations = {r.location for r in (created or live) if r.location}
    return next(iter(locations)) if len(locations) == 1 else None


def _request_region(requests) -> str | None:
    regions = {r.region for r in requests if r.region}
    return next(iter(regions)) if len(regions) == 1 else None


def _request_pairs(requests, placements: list[dict]) -> list[list]:
    live = [r for r in requests if r.state != "refused"]
    created = [r for r in live if r.state == "created"]
    chosen = created or live
    pairs = [[r.zone, r.subnet] for r in chosen if r.zone or r.subnet]
    if not pairs:
        pairs = [[p.get("zone"), p.get("subnet_id")] for p in placements if p.get("zone") or p.get("subnet_id")]
    return pairs


def _reservation_conflict(node, journal) -> str | None:
    """Every launch of this release recorded its complete contract with its reservation (``reservation``): a row
    whose attempt, owner, route, target, version, sender or reservation time no longer matches it is never read or
    acted on. Only a genuine legacy launch (no journal, or a version 1 one, which the reader accepts only without
    any evidence a reservation of this release records) has none. The same decision as ``_RESERVATION_HELD``."""
    from app.platform.work_node_journal import launch_doc

    if journal is None or journal.version == 1:
        # Only this release's reservation records the machine allocation: with one, a missing or legacy-shaped
        # journal is damaged modern evidence, never a legacy launch.
        metadata = getattr(node, "provider_metadata", None)
        if isinstance(metadata, dict) and "allocation" in metadata:
            return "journal"
        return None
    if journal.reservation is None or journal.reservation != launch_doc(node):
        return "reservation"
    return None


def _binding_conflict(node, target: dict, placements: list[dict], requests, *, modern: bool = False) -> str | None:
    row_location, row_zone = node.gce_project_id, node.gce_zone
    if target.get("location") and row_location and str(row_location) != str(target["location"]):
        return "location"
    # One launch is sent in one project or account: the row, the target and every request it recorded (refused
    # ones included; version 1 records it on the request) name the same one. Any two that differ is a conflict:
    # which project is authoritative is never guessed.
    locations = {str(r.location) for r in requests if r.location}
    locations |= {str(v) for v in (row_location, target.get("location")) if v}
    if len(locations) > 1:
        return "location"
    # The same for the Region: the target and every request name one.
    regions = {str(r.region) for r in requests if r.region} | (
        {str(target["region"])} if target.get("region") else set()
    )
    if len(regions) > 1:
        return "region"
    # A bound VM whose launch recorded requests, every one refused, has no request it could have come from.
    vm_bound = bool(node.gce_instance_name or node.provider_instance_id)
    if vm_bound and requests and all(r.state == "refused" for r in requests):
        return "requests"
    # A launch of this release binds a VM only with its settled answer recorded: exactly one request answered
    # "created" (by its reply, or by the settlement that bound it) and every other one refused. An empty list, a
    # second created answer or any request still outstanding is unsettled evidence nothing is authorized on.
    if modern and vm_bound:
        created_answers = [r for r in requests if r.state == "created"]
        if len(created_answers) != 1 or any(r.state == "requested" for r in requests):
            return "requests"
    # The zone must be one a request was actually sent to (the one answered "created", when one was), never
    # merely a candidate of the deployment.
    live = [r for r in requests if r.state != "refused"]
    created = {str(r.zone) for r in live if r.state == "created" and r.zone}
    sent = {str(r.zone) for r in live if r.zone}
    allowed = created or sent or {str(p["zone"]) for p in placements if p.get("zone")}
    if allowed and row_zone and str(row_zone) not in allowed:
        return "zone"
    # The immutable ID must be one a request of this launch recorded, whenever any request recorded one.
    recorded = {str(r.instance_id) for r in live if r.instance_id}
    if recorded and node.provider_instance_id and str(node.provider_instance_id) not in recorded:
        return "instance"
    return None


def request_correlated(request, *, attempt_id, target: dict | None) -> bool:
    """The one request-correlation decision (initial bind, recovery and every later authorization use it): a
    request is this launch's only when its idempotency token is the one the launch derives for that placement
    from its immutable contract (``candidate_key``: the attempt and the placement's index in the recorded
    target), and, when its reply answered "created", it carries that reply's own correlation (the GCE insert
    operation; the EC2 immutable ID). A settlement's answer (``SETTLED_CREATED``) carries only the settlement's.
    Simulated launches, and targets that recorded no placements, are judged on the token alone when it exists."""
    from app.platform.work_node_journal import SETTLED_CREATED, candidate_key

    target = target if isinstance(target, dict) else {}
    placements = [p for p in target.get("placements") or [] if isinstance(p, dict)]
    if placements:
        index = next(
            # The placement's own key (``Placement.key``: its subnet, else its zone; the index when it has none),
            # exactly as the placement that sent it derived it.
            (i for i, p in enumerate(placements) if str(p.get("subnet_id") or p.get("zone") or i) == str(request.key)),
            None,
        )
        if index is None or not attempt_id or request.idempotency != candidate_key(str(attempt_id), index):
            return False
    if request.state == "created" and request.reason != SETTLED_CREATED and not target.get("simulated"):
        # The reply's own correlation, named by the adapter that recorded the target (provider-independent).
        field = target.get("answer_correlation")
        if field and not (field in _CORRELATION_FIELDS and getattr(request, field, None)):
            return False
    return True


# Request fields an adapter may name as a reply's own correlation.
_CORRELATION_FIELDS = ("operation", "instance_id", "idempotency")


def answer_verified(instance, request, target: dict | None) -> bool:
    """The one verification of a provider's answer before any bind (the initial reply and every recovery alike):
    the provider itself reports, for this VM, the request-side value the launch's target names
    (``answered_by_field``), and it is the one the request recorded (a request that recorded none takes it).
    Simulated launches and targets that name no such field (legacy) are not verified this way."""
    target = target if isinstance(target, dict) else {}
    field = target.get("answered_by_field")
    if not field or target.get("simulated"):
        return True
    reported = getattr(instance, "answered_by", None)
    if field not in _CORRELATION_FIELDS or not reported:
        return False
    recorded = getattr(request, field, None)
    if recorded is None:
        # Only an answer-time field may be missing, and only on a request whose answer was lost: a field every
        # request records when it is opened (its token) is never missing from an intact one.
        return field not in _OPEN_TIME_FIELDS and request.state == "requested"
    return str(recorded) == str(reported)


# Request fields recorded when the request is opened (before anything is sent), never by its answer.
_OPEN_TIME_FIELDS = ("idempotency",)


def answer_conflict(node, journal) -> str | None:
    """A VM bound by a launch of this release is authorized only through the created request its bind recorded
    (``answer``), still carried unchanged by the journal's created request, and correlated with this launch
    (``request_correlated``). Removed, replaced or uncorrelated answer evidence is never acted on."""
    if journal is None or journal.version == 1:
        return None
    if not (getattr(node, "gce_instance_name", None) or getattr(node, "provider_instance_id", None)):
        return None
    created = [r for r in journal.requests if r.state == "created"]
    if len(created) != 1:
        return None  # judged by ``_binding_conflict`` (exactly one created answer)
    (request,) = created
    # Exact: the journal's created request is the whole answer the bind recorded, field for field (an empty,
    # partial or extended answer is not it). A partial binding (its ID recorded later) changes the row, never
    # the answered request, so it keeps the same answer.
    # The answer is immutable; evidence accumulates beside it (``reported_ids``: every other ID an observation reported
    # since), which never makes the recorded answer invalid: the verdict reads that evidence through ``identities``.
    answered = {k: v for k, v in request.to_dict().items() if k != "reported_ids"}
    recorded = (
        {k: v for k, v in journal.answer.items() if k != "reported_ids"} if isinstance(journal.answer, dict) else None
    )
    if recorded is None or recorded != answered:
        return "answer"
    if not request_correlated(request, attempt_id=getattr(node, "launch_attempt_id", None), target=journal.target):
        return "correlation"
    return None


def foreign_binding(binding: dict, *, backend: str, simulated: bool) -> str | None:
    """Why the backend ``backend`` (``simulated`` in local mode) must neither read nor act on ``binding``:
    the row and its journal disagree, or the binding was recorded by another backend. None when it may."""
    if binding.get("conflict"):
        return str(binding["conflict"])
    if bool(binding.get("simulated")) != simulated:
        return "simulated" if binding.get("simulated") else "not_simulated"
    if binding.get("provider") and binding["provider"] != backend:
        return "backend"
    return None


def installation_tag_key(provider: str | None) -> str:
    """The label or tag naming the installation a VM belongs to."""
    from app.platform.aws_installation import INSTALLATION_TAG

    return INSTALLATION_TAG


def _tail(value) -> str:
    return str(value or "").rstrip("/").rsplit("/", 1)[-1]


# Deployment snapshot values an observation must report and match while the VM carries them.
# (``security_group_ids``: the complete set the request attached, comma separated.)
_OBSERVED_DEPLOYMENT = ("security_group_ids", "instance_profile")


# An adapter that does not observe a VM's account passes nothing for it (``target_mismatch``).
_UNREPORTED: object = object()


def target_mismatch(
    binding: dict,
    *,
    instance_id,
    labels: dict,
    zone=None,
    subnet=None,
    network=None,
    image_id=None,
    check_image: bool = False,
    provider: str | None = None,
    account: object = _UNREPORTED,
    installation: str | None = None,
    deployment_facts: dict | None = None,
    check_deployment: bool = False,
    attached: bool = True,
) -> str | None:
    """The one judgment of whether an observed VM is the recorded target; None when it is, else why not.

    Every part is required: the immutable ID the binding recorded (a binding without one is never
    acted on), bioAF's managed label, this session, this launch attempt and this owner; the deployment
    the launch recorded (its zones, EC2 subnets, GCE network); and, when ``check_image`` (the VM is running
    and its boot image is read), the image the launch pinned. Both providers' observations use it, so a Stop,
    a contact and a deletion all act only on the same fully verified VM.

    ``attached`` is False only for a VM the provider reports with its network attachment already released (a
    terminated EC2 instance names no subnet or VPC): a subnet or VPC it no longer reports is then accepted as
    absent, but one it still reports must match exactly as for any other VM."""
    recorded = binding.get("provider_instance_id")
    if not recorded or str(instance_id or "") != str(recorded):
        return "immutable_id"
    if binding.get("provider") and provider and binding["provider"] != provider:
        return "deployment"
    if binding.get("account") and account is not _UNREPORTED and str(account or "") != str(binding["account"]):
        # An adapter that observes the VM's account reports it (absent or other: a mismatch); one that does not
        # observe accounts reports nothing. Shared policy never asks which provider it is.
        return "deployment"
    if installation is not None and labels.get(installation_tag_key(provider)) != installation:
        return "deployment"
    if labels.get("bioaf-managed") != "true":
        return "unmanaged"
    if not binding.get("session_id") or labels.get("bioaf-session") != str(binding["session_id"]):
        return "session"
    if binding.get("launch_attempt_id") and labels.get("bioaf-launch") != str(binding["launch_attempt_id"]):
        return "launch"
    if binding.get("user_id") is None or labels.get("bioaf-user") != str(binding["user_id"]):
        return "owner"
    if binding.get("zone") and _tail(zone or "") != _tail(binding["zone"]):
        return "deployment"  # a recorded zone needs the provider's own zone evidence, and the same zone
    if binding.get("zones") and _tail(zone or binding.get("zone")) not in binding["zones"]:
        return "deployment"
    if binding.get("subnets") and (attached or subnet) and str(subnet or "") not in binding["subnets"]:
        return "deployment"
    if binding.get("network") and (attached or network) and _tail(network) != _tail(binding["network"]):
        return "deployment"
    # The exact place one request was sent: its zone together with its subnet (a subnet of another candidate
    # zone, or a zone with another candidate's subnet, is not where any request asked for this VM).
    # A subnet lies in exactly one zone, so a request recorded by subnet alone (a deployment from before
    # candidate lists) is matched by its subnet and the zone the provider reports for the VM in it.
    pairs = [(_tail(z) if z else None, s or None) for z, s in binding.get("pairs") or []]
    if (attached or subnet) and pairs and any(s for _, s in pairs):
        observed_zone = _tail(zone or binding.get("zone") or "") or None
        observed_subnet = str(subnet or "") or None
        if not any(s == observed_subnet and (z is None or z == observed_zone) for z, s in pairs):
            return "deployment"
    # The deployment snapshot the request was sent with, while the VM still carries it (a terminated EC2
    # instance no longer reports its groups or profile): missing evidence is a mismatch, never a match.
    if check_deployment:
        for key, recorded in (binding.get("deployment") or {}).items():
            if key not in _OBSERVED_DEPLOYMENT:
                continue
            observed = (deployment_facts or {}).get(key)
            if isinstance(observed, (list, tuple, set, frozenset)):
                if {str(o) for o in observed} != {g for g in str(recorded).split(",") if g}:
                    return "deployment"
            elif not observed or _tail(observed) != _tail(recorded):
                return "deployment"
    if check_image and binding.get("image_id") and str(image_id or "") != str(binding["image_id"]):
        return "image"
    return None
