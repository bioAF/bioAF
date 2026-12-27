"""The shared Work Node launch lifecycle (step 11, stage 4): send, advance, bind, wait and finish.

One implementation for both clouds. The Work Node BAL supplies the facts: the launch target and
its ordered placements (``launch_target``), what one candidate request's reply proves
(``send_request``), what a bound instance looks like (``observe_instance``) and why one did not
become ready (``readiness_failure``). Every decision about those facts is made here, and every
state change goes through the guarded writes in ``work_node_records``:

- a request is journalled (committed) before it is sent, and only while the launch still owns the
  node (``starting``, no Stop claimed, nothing bound);
- placement moves to another zone only after a verified capacity refusal of the previous request;
  any uncertain answer keeps the outstanding request for reconciliation and opens nothing else;
- a created VM is bound before readiness starts; readiness publishes ``running`` only from
  ``starting``, so a Stop that already won is never undone and a late result never revives a node.
"""

from __future__ import annotations

import asyncio
import contextlib
import uuid
import logging
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone

from app.adapters.failure_classification import FAILURE_REASON_QUOTA_EXCEEDED, FAILURE_REASON_UNKNOWN
from app.exceptions import ValidationError
from app.platform.work_node_inventory import LaunchTarget, ManagedInstance, Placement, RequestOutcome, binding_of
from app.platform.work_node_journal import (
    CONFLICTING_EVIDENCE,
    REFUSAL_CAPACITY,
    REFUSAL_QUOTA,
    SETTLED_CREATED,
    LaunchRequest,
    parse_time,
)
from app.services import work_node_records as records

logger = logging.getLogger("bioaf.work_nodes.lifecycle")

# Poll immediately, then every READINESS_INTERVAL seconds, for READINESS_BUDGET from the successful create.
READINESS_INTERVAL = 5.0
READINESS_BUDGET = timedelta(minutes=5)
# The placement loop's finite deadline: no new candidate is opened after it.
PLACEMENT_DEADLINE = timedelta(minutes=15)

FAILURE_REASON_RESOURCE_EXHAUSTED = "resource_exhausted"

_REFUSAL_FAILURES = {
    REFUSAL_QUOTA: (
        FAILURE_REASON_QUOTA_EXCEEDED,
        "The cloud account's quota does not allow this machine. Ask your administrator to raise the quota, "
        "or choose a smaller machine type.",
    ),
    "permission": (
        FAILURE_REASON_UNKNOWN,
        "bioAF was not permitted to create this work node. Ask your administrator to check the installation's "
        "cloud permissions.",
    ),
    "invalid_configuration": (
        FAILURE_REASON_UNKNOWN,
        "The cloud refused this work node's configuration, so nothing was launched. Ask your administrator to "
        "check the Work Node deployment.",
    ),
}


def _now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(frozen=True)
class Placed:
    """The placement loop's result.

    ``created`` (``instance``), ``exhausted`` (every candidate refused for capacity), ``refused`` (a
    terminal refusal, ``reason``), ``uncertain`` (a request is outstanding), ``stopped`` (the launch
    no longer owns the node: a Stop won before the next send).
    """

    kind: str
    instance: ManagedInstance | None = None
    reason: str | None = None
    sent: int = 0
    local: bool = False
    # A refusal raised before anything was sent carries its own user-facing message.
    message: str | None = None
    # ``created``: the request the reply answered, as recorded (``records.request_doc``); the bind requires it.
    request: dict | None = None


from app.platform.work_node_journal import candidate_key  # noqa: E402  (the one derivation)


async def place(
    adapter,
    session_factory,
    *,
    node_id: int,
    org_id: int,
    attempt_id: str,
    vm_spec: dict,
    target: LaunchTarget,
    expected_launch: dict | None = None,
) -> Placed:
    """Send one candidate request at a time, in order, and decide from each reply (the one loop).

    ``expected_launch``: the launch's complete recorded evidence the placement is decided on
    (``records.read_launch_doc``); every send requires it unchanged, and ``target`` must be what it records."""
    if expected_launch is None:
        expected_launch = await records.read_launch_doc(session_factory, node_id=node_id, org_id=org_id)
    recorded_target = (expected_launch or {}).get("target") or {}
    if not isinstance(recorded_target, dict) or any(recorded_target.get(k) != v for k, v in target.to_dict().items()):
        logger.warning("Work node %s: the target to place is not the launch's recorded target; nothing sent", node_id)
        return Placed("stopped")
    # Every request carries the one deployment snapshot the target was read with.
    vm_spec = {**vm_spec, "deployment": dict(target.deployment)}
    keys = [p.key or str(i) for i, p in enumerate(target.placements)]
    if len(set(keys)) != len(keys):
        # Each request is one journal entry, by key: two candidates sharing one could overwrite a created
        # VM's answer with another's. Nothing is opened or sent.
        logger.warning("Work node %s: launch candidates share a request key; nothing sent", node_id)
        return Placed("refused", reason="invalid_configuration")
    from app.services.machine_types import launch_eligibility

    # Where the machine can launch: the same decision the machine listing makes, read fresh for this launch.
    candidates = list((await launch_eligibility(adapter, vm_spec, target)).placements)
    if not candidates:
        return Placed("refused", reason="invalid_configuration")
    # Compatibility is judged where the machine is offered (the same zones the listing counts), never in a
    # zone that does not offer it.
    if await adapter.incompatible_image(vm_spec, replace(target, placements=tuple(candidates))):
        # The pinned image cannot boot on this machine, or that cannot be verified: nothing is sent anywhere.
        return Placed("refused", reason="invalid_configuration")
    deadline = _now() + PLACEMENT_DEADLINE
    sent = 0
    for index, placement in enumerate(target.placements):
        if placement not in candidates:
            continue
        if sent and _now() >= deadline:
            break
        key = placement.key or str(index)
        idempotency = candidate_key(attempt_id, index)
        entry = LaunchRequest(
            key=key,
            state="requested",
            zone=placement.zone,
            subnet=placement.subnet_id,
            idempotency=idempotency,
            location=target.location,
            region=target.region,
            sent_at=_now().isoformat(),
        )
        # The send is a durable read like every other (``_DurableRead``): its marker is recorded before the request,
        # every identity the reply or the wait reports is persisted (through the request's own guarded answer write,
        # or the independent write when that fails or is cancelled), and the reply decides anything only once the
        # read completes.
        read = _DurableRead.of_launch(session_factory, node_id, org_id, attempt_id)
        if not await read.open():
            return Placed("stopped", sent=sent)
        try:
            placed = await _send_one(
                adapter,
                session_factory,
                read,
                node_id,
                org_id,
                attempt_id,
                vm_spec,
                placement,
                key,
                idempotency,
                entry,
                target,
                expected_launch,
                sent,
            )
        except BaseException:
            await read.close()
            raise
        if placed is None:  # the request could not be opened
            await read.close()
            return Placed("stopped", sent=sent)
        sent += 1
        outcome, answered = placed
        if not await read.close():
            # Not every identity the reply reported is known to be persisted, or evidence changed while it was read:
            # the request stays outstanding and nothing is decided from the reply.
            logger.warning("Work node %s request %s: its reply's read did not complete; unresolved", node_id, key)
            return Placed("uncertain", sent=sent)
        if answered is not None and answered.state == "requested" and outcome.kind != "uncertain":
            # The recorded evidence contradicts the reply (another immutable ID seen while waiting, a conflict
            # already recorded): the request stays outstanding and nothing is decided from the reply.
            logger.warning("Work node %s request %s: its reply contradicts recorded evidence", node_id, key)
            return Placed("uncertain", sent=sent)
        if answered is None:
            # The request this reply answers is no longer the one sent (its zone, token or state changed): the
            # reply is not recorded over it and nothing is decided from it; reconciliation reads the journal.
            logger.warning("Work node %s request %s changed after it was sent; reply not recorded", node_id, key)
            return Placed("uncertain", sent=sent)
        if outcome.kind == "created" and outcome.instance is not None:
            # The same one decision as every recovery path: the reply's VM is bound only when ``launch_verdict``
            # authorizes it on the launch's complete evidence (one identity, tied, visible, nothing deleting it).
            if not await _reply_authorized(session_factory, node_id, org_id, answered, outcome.instance):
                logger.warning("Work node %s request %s: the reply's VM is not authorized; unresolved", node_id, key)
                return Placed("uncertain", sent=sent)
            return Placed(
                "created",
                instance=outcome.instance,
                sent=sent,
                local=outcome.detail == "local",
                request=records.request_doc(answered),
            )
        if outcome.kind == "refused" and outcome.reason == REFUSAL_CAPACITY:
            logger.info("Work node %s: no capacity in %s, trying the next zone", node_id, key)
            continue
        if outcome.kind == "refused":
            message = outcome.detail[len("not_sent:") :] if (outcome.detail or "").startswith("not_sent:") else None
            return Placed("refused", reason=outcome.reason, sent=sent, message=message)
        return Placed("uncertain", sent=sent)
    return Placed("exhausted", sent=sent)


def _outcome_ids(outcome: RequestOutcome) -> tuple[str, ...]:
    """Every immutable ID a reply or a wait's evidence names (its instance's, then any other it reported)."""
    first = (
        [str(outcome.instance.provider_instance_id)]
        if outcome.instance and outcome.instance.provider_instance_id
        else []
    )
    return tuple(dict.fromkeys([*first, *outcome.reported]))


async def _send_one(
    adapter,
    session_factory,
    read,
    node_id,
    org_id,
    attempt_id,
    vm_spec,
    placement,
    key,
    idempotency,
    entry,
    target,
    expected_launch,
    sent,
):
    """Open one request and send it under the sender's read: (the reply's outcome, the request as recorded with it, or
    None when its answer could not be recorded by its own write), or None when the request could not be opened."""
    if not await records.open_request(
        session_factory,
        node_id=node_id,
        org_id=org_id,
        attempt_id=attempt_id,
        entry=entry,
        expected_launch=expected_launch,  # the complete evidence this send was decided on
    ):
        return None
    # The request as this sender last recorded it: evidence the adapter reports while it waits (its operation, each
    # immutable ID an observation names) is recorded at once, so a failed write or a cancellation never loses it.
    recorded = [entry]

    async def report(evidence: RequestOutcome) -> None:
        pairs = {(key, i) for i in _outcome_ids(evidence)}
        updated = await read.keep_with(
            lambda: _record_answer(session_factory, node_id, org_id, attempt_id, recorded[0], evidence), pairs
        )
        if updated is not None:
            recorded[0] = updated

    try:
        outcome = await adapter.send_request(vm_spec, placement, idempotency=idempotency, report=report)
    except ValidationError as exc:
        # Refused before anything was sent (configuration, unverified image): nothing can exist.
        logger.warning("Work node %s request %s not sent: %s", node_id, key, exc)
        outcome = RequestOutcome("refused", reason="invalid_configuration", detail=f"not_sent:{exc}")
    except Exception as exc:
        # A failure the adapter did not classify is no proof either way: the request stays outstanding.
        logger.warning("Work node %s request %s raised %s; kept unresolved", node_id, key, type(exc).__name__)
        outcome = RequestOutcome("uncertain", detail=type(exc).__name__)
    if outcome.kind == "created" and outcome.instance is not None:
        from app.platform.work_node_inventory import answer_verified

        answered = replace(entry, operation=outcome.operation or entry.operation)
        if not answer_verified(outcome.instance, answered, target.to_dict()):
            # The same verification recovery applies: a reply whose VM the provider does not tie to this
            # request (another ClientToken, an operation naming another VM) binds nothing; the request stays
            # outstanding (its operation kept) for settlement to judge by the same rule.
            logger.warning("Work node %s request %s: the provider does not tie the VM to it", node_id, key)
            # Its reported immutable ID is kept as evidence: recovery then requires exactly that VM.
            outcome = RequestOutcome(
                "uncertain", operation=outcome.operation, detail="unverified_answer", instance=outcome.instance
            )
    pairs = {(key, i) for i in _outcome_ids(outcome)}
    answered = await read.keep_with(
        lambda: _record_answer(session_factory, node_id, org_id, attempt_id, recorded[0], outcome), pairs
    )
    return outcome, answered


async def _reply_authorized(session_factory, node_id: int, org_id: int, answered: LaunchRequest, instance) -> bool:
    """Whether ``launch_verdict`` authorizes the VM a reply created, on the launch's journal as it now stands."""
    from sqlalchemy import select

    from app.models.notebook_session import ComputeSession
    from app.platform.work_node_evidence import (
        DELETION_NONE,
        REQUEST_MADE,
        REQUEST_REFUSED,
        REQUEST_UNKNOWN,
        InstanceFact,
        LaunchFacts,
        launch_verdict,
    )
    from app.platform.work_node_journal import JournalError, read_journal

    async with session_factory() as db:
        row = (
            await db.execute(
                select(ComputeSession).where(ComputeSession.id == node_id, ComputeSession.organization_id == org_id)
            )
        ).scalar_one_or_none()
    try:
        journal = read_journal(row.provider_metadata) if row is not None else None
    except JournalError:
        journal = None
    if journal is None:
        return False
    fact = InstanceFact(
        id=str(instance.provider_instance_id or ""),
        request_key=answered.key,
        tied=True,  # the reply's answer passed ``answer_verified`` above
        visible=True,
        deletion=DELETION_NONE,
        name=instance.name,
        zone=instance.zone,
        answered_by=instance.answered_by,
    )
    states = {
        r.key: (REQUEST_MADE if r.key == answered.key else REQUEST_REFUSED if r.state == "refused" else REQUEST_UNKNOWN)
        for r in journal.requests
        if r.state != "refused" or r.key == answered.key
    }
    return launch_verdict(journal, LaunchFacts(instances=(fact,), requests=states)).authorizes


async def _record_answer(
    session_factory, node_id, org_id, attempt_id, opened: LaunchRequest, outcome: RequestOutcome
) -> LaunchRequest | None:
    """Record the reply to the request ``opened`` sent, only while the journal's request under its key is still
    exactly that one, unanswered (state, zone, subnet, token, deployment): the request as recorded with the
    answer, or None when it changed and nothing was written."""
    key = opened.key
    # Every immutable ID the reply names: its instance's, then any other its observations reported, in order.
    named = tuple(
        dict.fromkeys(
            [
                *(
                    [str(outcome.instance.provider_instance_id)]
                    if outcome.instance and outcome.instance.provider_instance_id
                    else []
                ),
                *outcome.reported,
            ]
        )
    )
    reported = named[0] if named else None
    if outcome.kind == "uncertain" and not outcome.operation and not reported and not outcome.conflict:
        return opened  # nothing to record: it stays "requested", and nothing is decided from the reply
    if outcome.kind == "uncertain":
        # Still "requested", but everything its reply reported is kept (its own operation, any immutable ID it
        # named): settlement reads exactly that operation, and requires exactly that VM, later.
        answer = LaunchRequest(
            key=key,
            state="requested",
            operation=outcome.operation,
            instance_id=reported,
            reported_ids=named if len(named) > 1 else (),
            reason=CONFLICTING_EVIDENCE if outcome.conflict else None,
        )
    else:
        answer = LaunchRequest(
            key=key,
            state="created" if outcome.kind == "created" else "refused",
            # A refusal always records why (the reader requires it): an unclassified one is a rejection.
            reason=outcome.reason or ("rejected" if outcome.kind == "refused" else None),
            operation=outcome.operation,
            # Only the provider's own immutable ID: a name never stands in for it (a missing ID stays missing
            # and is recovered from correlated evidence later).
            instance_id=(outcome.instance.provider_instance_id or None) if outcome.instance else None,
            reported_ids=named if len(named) > 1 else (),
            answered_at=_now().isoformat(),
        )

    def change(journal):
        current = journal.request(key)
        if current is None or not _still_opened(current, opened):
            return None
        return journal.with_request(_merged(current, answer))

    updated = await records.update_journal(
        session_factory, node_id=node_id, org_id=org_id, attempt_id=attempt_id, change=change
    )
    return updated.request(key) if updated is not None else None


def _merged(current: LaunchRequest, answer: LaunchRequest) -> LaunchRequest:
    """The answer as recorded over what this request already carries: evidence is never dropped. Every operation
    and immutable ID already recorded stays, and every new ID is added; two IDs (or two operations, or a
    contradiction already recorded) keep the request outstanding as conflicting evidence, each ID kept for its own
    resolution (no bind, refusal or failover)."""
    operation = current.operation or answer.operation
    ids = tuple(dict.fromkeys([*current.named_ids, *answer.named_ids]))
    first = ids[0] if ids else None
    contradiction = (
        current.reason == CONFLICTING_EVIDENCE
        or answer.reason == CONFLICTING_EVIDENCE
        or bool(current.operation and answer.operation and current.operation != answer.operation)
    )
    if len(ids) > 1 or contradiction:
        return replace(
            answer,
            state="requested",
            operation=operation,
            instance_id=first,
            reported_ids=ids if len(ids) > 1 else (),
            reason=CONFLICTING_EVIDENCE if contradiction else None,
            answered_at=None,
        )
    if answer.state == "refused" and first:
        # A refusal of a request a reply already named a VM for proves nothing: it stays outstanding with that ID.
        return replace(answer, state="requested", operation=operation, instance_id=first, reason=None, answered_at=None)
    return replace(answer, operation=operation, instance_id=first)


def _still_opened(current: LaunchRequest, opened: LaunchRequest) -> bool:
    """The journal's request is exactly the one ``opened`` sent, with nothing recorded on it since (no answer,
    operation or immutable ID another writer added)."""
    return current.to_dict() == opened.to_dict()


def failure_for(placed: Placed, *, machine_type: str, region: str) -> tuple[str, str] | None:
    """The (failure_reason, message) a finished placement records, or None when the node is not failed."""
    if placed.kind == "exhausted":
        return (
            FAILURE_REASON_RESOURCE_EXHAUSTED,
            f"No {machine_type} capacity is available in any {region} zone right now. "
            "Try again later or choose a different machine type.",
        )
    if placed.kind == "refused" and placed.message:
        return FAILURE_REASON_UNKNOWN, placed.message
    if placed.kind == "refused":
        return _REFUSAL_FAILURES.get(
            placed.reason or "",
            (
                FAILURE_REASON_UNKNOWN,
                "The cloud refused this work node, so nothing was launched. Try again later.",
            ),
        )
    return None


# -- Readiness --------------------------------------------------------------------------------------


def readiness_deadline_from(start: datetime) -> datetime:
    return start + READINESS_BUDGET


def mismatch(
    observed_type: str | None,
    allocation: dict | None,
    observed_gpus: int | None = None,
    observed_gpu_model: str | None = None,
) -> bool:
    """True when what the provider reports differs from the machine the launch requested: its native type,
    and (GCE, where accelerators attach separately) the GPU count and model."""
    if not allocation:
        return False
    if observed_type and allocation.get("native_type") and observed_type != allocation["native_type"]:
        return True
    if observed_gpus is not None and observed_gpus != int(allocation.get("gpu_count") or 0):
        # GCE reports attached accelerators; EC2's ship with the type (compared above), so it reports none.
        return True
    expected_model = allocation.get("accelerator_type")
    if observed_gpus and expected_model and observed_gpu_model != expected_model:
        return True
    return False


async def observe_readiness(
    adapter,
    session_factory,
    *,
    node_id: int,
    org_id: int,
    attempt_id: str,
    binding: dict,
    deadline: datetime,
    ssh_username: str,
    allocation: dict | None,
    expected_image: str | None = None,
    observer: dict | None,
) -> str:
    """Poll the bound instance until it is ready, fails or the deadline passes; record the result once.

    ``observer``: the observer identity the caller committed for this launch (``readiness_runner``), passed
    explicitly by every readiness path; every result is then written only while it is still the recorded one.
    None only for a launch that records no observer at all.

    Returns the status it recorded (or ``"superseded"`` when the node had already moved on). Only the
    running plus external-address criterion publishes ``running`` and the SSH URL. An expired poll or a
    failed start never proves the VM is free: the node keeps its credentials.
    """
    _OBSERVING.add(node_id)
    try:
        return await _observe(
            adapter,
            session_factory,
            node_id,
            org_id,
            attempt_id,
            binding,
            deadline,
            ssh_username,
            allocation,
            expected_image,
            observer,
        )
    finally:
        _OBSERVING.discard(node_id)


async def _observe(
    adapter,
    session_factory,
    node_id,
    org_id,
    attempt_id,
    binding,
    deadline,
    ssh_username,
    allocation,
    expected_image,
    observer,
):
    last_state: str | None = None
    # The observer identity the caller committed (never inferred from a snapshot read before it was recorded):
    # every result is written only while it is still the recorded observer, and this observer stops once
    # displaced.
    mine = observer
    if binding.get("conflict"):
        # The row no longer matches what its launch recorded (its reservation, journal or project evidence):
        # nothing is observed or published; the launch fails with its keys kept, possible charges said.
        logger.warning("Work node %s: its binding conflicts (%s); not made available", node_id, binding["conflict"])
        return await _fail(session_factory, node_id, org_id, attempt_id, *_MISMATCH, binding=binding, observer=mine)
    while True:
        if mine is not None and not await _renew_observer(session_factory, node_id, org_id, attempt_id, binding):
            logger.warning("Work node %s: its readiness was taken over; this observer stops", node_id)
            return "superseded"
        observation = await observe_bound(
            adapter, {**binding, "organization_id": org_id}, session_factory=session_factory
        )
        if observation.evidence_journal is not None and not observation.evidence_added:
            # The observation only reconciled an interrupted read (took its marker over and finished it): the binding
            # as that read left it is the one this observer's writes now require. New evidence is never adopted here:
            # it supersedes this observer.
            binding = adopt_observed(binding, observation)
        if observation.failure_reason == SUPERSEDED:
            # The binding this observer holds is no longer the row's (or another read is open on it): it stops, and
            # whoever changed it (or the next readiness claim) decides.
            logger.warning("Work node %s: its readiness observation was superseded; this observer stops", node_id)
            return "superseded"
        if observation.state != "unknown":
            last_state = observation.state
        if observation.state not in ("unknown", "absent") and not observation.identity_matches:
            logger.warning("Work node %s: the instance under its binding is not this launch's", node_id)
            return await _fail(session_factory, node_id, org_id, attempt_id, *_MISMATCH, binding=binding, observer=mine)
        from app.platform.work_node_evidence import observation_authorizes

        if observation.state not in ("unknown", "absent") and not observation_authorizes(binding, observation):
            # The bound VM is deleted, being deleted, or its deletion history cannot be read: never made available
            # (the one authority rule); the launch fails unresolved with its keys kept.
            logger.warning("Work node %s: its VM shows deletion evidence; not made available", node_id)
            return await _fail(
                session_factory,
                node_id,
                org_id,
                attempt_id,
                FAILURE_REASON_UNKNOWN,
                UNRESOLVED_MESSAGE,
                binding=binding,
                observer=mine,
            )
        if _now() >= deadline:
            # The deadline is checked before any success: a VM first seen ready after it is not made available.
            reason, message = await adapter.readiness_failure(binding, last_state)
            return await _fail(
                session_factory, node_id, org_id, attempt_id, reason, message, binding=binding, observer=mine
            )
        if (
            observation.state == "running"
            and observation.external_address
            and _facts_reported(observation, allocation, expected_image)
        ):
            if mismatch(observation.native_type, allocation, observation.gpu_count, observation.gpu_model) or (
                expected_image and observation.image_id != expected_image
            ):
                logger.warning("Work node %s: the VM's machine differs from the requested one", node_id)
                return await _fail(
                    session_factory, node_id, org_id, attempt_id, *_MISMATCH, binding=binding, observer=mine
                )
            user = f"{ssh_username}@" if ssh_username else ""
            changed = await records.transition(
                session_factory,
                node_id=node_id,
                org_id=org_id,
                attempt_id=attempt_id,
                from_statuses=("starting",),
                to="running",
                access_url=f"ssh://{user}{observation.external_address}:22",
                binding=binding,
                observer=mine,
            )
            return "running" if changed else "superseded"
        if observation.state in ("stopped", "terminated"):
            reason, message = await adapter.readiness_failure(binding, last_state)
            return await _fail(
                session_factory, node_id, org_id, attempt_id, reason, message, binding=binding, observer=mine
            )
        await asyncio.sleep(READINESS_INTERVAL)


def _facts_reported(observation, allocation: dict | None, expected_image: str | None) -> bool:
    """Whether the provider has said what the VM is (its machine type, and its image when one was pinned):
    a ready VM is never accepted on facts it has not reported yet."""
    if allocation and allocation.get("native_type") and not observation.native_type:
        return False
    return not (expected_image and not observation.image_id)


_MISMATCH = (
    FAILURE_REASON_UNKNOWN,
    "This work node's VM does not match what was requested, so it was not made available. It may still incur "
    "charges: ask your administrator to check it.",
)


async def _fail(
    session_factory, node_id, org_id, attempt_id, reason, message, *, binding: dict, observer: dict | None = None
) -> str:
    """The one launch-driven failure: only from ``starting``, for this attempt, with no Stop claimed, and only while
    the row's complete binding is still ``binding`` (the evidence the failing decision read; ``binding_of``)."""
    changed = await records.transition(
        session_factory,
        node_id=node_id,
        org_id=org_id,
        attempt_id=attempt_id,
        from_statuses=("starting",),
        to="failed",
        failure_reason=reason,
        failure_message=message,
        binding=binding,  # a readiness result applies only to the binding it observed
        observer=observer,  # and only from the launch's recorded observer, when an observer decided it
    )
    return "failed" if changed else "superseded"


def start_readiness(
    adapter,
    session_factory,
    *,
    node_id: int,
    org_id: int,
    attempt_id: str,
    binding: dict,
    deadline: datetime,
    ssh_username: str,
    allocation: dict | None,
    expected_image: str | None = None,
    observer: dict | None,
):
    """Run ``observe_readiness`` as owned background work (the request returns at once). The observer is
    registered here, before the task runs, so no other pass in this process starts a second one meanwhile."""
    from app import runtime

    _OBSERVING.add(node_id)

    return runtime.spawn(
        observe_readiness(
            adapter,
            session_factory,
            node_id=node_id,
            org_id=org_id,
            attempt_id=attempt_id,
            binding=binding,
            deadline=deadline,
            ssh_username=ssh_username,
            allocation=allocation,
            expected_image=expected_image,
            observer=observer,
        ),
        role="work-node-readiness",
    )


async def claim_readiness(
    session_factory,
    *,
    node_id: int,
    org_id: int,
    attempt_id: str,
    created_at: datetime | None,
    seen,
    expected: dict,
    ended: str | None = None,
) -> tuple[datetime, dict] | None:
    """The one readiness claim, for every writer (the launcher after its bind, discovery after it binds, the
    heartbeat resuming or taking over): compare-and-set against the observer the caller read (``seen``: None when
    none was recorded), stamped as seen at the claim, with the launch's one deadline (one already committed is
    never moved; otherwise ``launch_readiness_deadline`` of the locked journal). Returns the committed deadline and
    the binding as committed after the claim (what the observer's writes are then guarded on), or None when
    another claimant holds readiness, the binding is no longer ``expected`` (the binding document the caller
    decided on), the node is no longer starting or a Stop owns it. ``ended``: discovery's end stamp, written in
    the same guarded write when discovery bound the VM.)"""
    from app.services.work_node_service import launch_runner

    def claim(journal):
        if journal.readiness_runner != seen:
            return None
        deadline = launch_readiness_deadline(journal, created_at)
        if ended is not None:
            journal = replace(journal, discovery=replace(journal.discovery, ended=journal.discovery.ended or ended))
        return replace(
            journal,
            readiness_deadline=deadline.isoformat(),
            readiness_runner={**launch_runner(), "seen_at": _now().isoformat()},
        )

    claimed = await records.update_journal(
        session_factory,
        node_id=node_id,
        org_id=org_id,
        attempt_id=attempt_id,
        change=claim,
        # Only on the binding the caller decided on, while the node is still starting and no Stop owns it.
        expected=expected,
        unclaimed=True,
        starting=True,
    )
    if claimed is None:
        return None
    binding = await recorded_binding(session_factory, node_id, org_id)
    deadline = readiness_deadline_of(claimed)
    if binding is None or deadline is None:
        return None
    return deadline, binding


# An observer renews its stamp every poll (``READINESS_INTERVAL``); one not seen for this long has stopped,
# whatever container it ran in, and is taken over inside the launch's original window.
OBSERVER_STALE = timedelta(seconds=30)
# A sender in a container this process cannot vouch for records every request before it sends it (and its answer
# after): with no recorded activity for this long (longer than one provider call), it is no longer sending.
SENDER_GRACE = timedelta(minutes=2)


def _observer(runner) -> dict:
    """An observer's identity, without its liveness stamp."""
    return {k: v for k, v in (runner or {}).items() if k != "seen_at"}


def observer_stale(runner, now: datetime) -> bool:
    seen = parse_time((runner or {}).get("seen_at")) if isinstance(runner, dict) else None
    return seen is None or now - seen >= OBSERVER_STALE


async def _renew_observer(session_factory, node_id, org_id, attempt_id, binding: dict) -> bool:
    """Stamp this process's observation of the launch as alive (bookkeeping, never evidence), only while it is
    still the recorded observer."""
    from app.services.work_node_service import launch_runner

    mine = launch_runner()

    def renew(journal):
        if _observer(journal.readiness_runner) != _observer(mine):
            return None
        return replace(journal, readiness_runner={**mine, "seen_at": _now().isoformat()})

    try:
        renewed = await records.update_journal(
            session_factory,
            node_id=node_id,
            org_id=org_id,
            attempt_id=attempt_id,
            change=renew,
            # The claim's guard: never once the node left `starting`, a Stop owns it or its binding moved.
            expected=records.binding_doc(binding),
            unclaimed=True,
            starting=True,
        )
    except Exception:
        # Unknown: the observer keeps observing; whatever it writes still requires it is the recorded observer.
        logger.warning("Work node %s: could not renew its readiness observer", node_id)
        return True
    return renewed is not None


def readiness_deadline_of(journal) -> datetime | None:
    return parse_time(journal.readiness_deadline) if journal else None


__all__ = [
    "Placed",
    "Placement",
    "candidate_key",
    "failure_for",
    "mismatch",
    "observe_readiness",
    "place",
    "readiness_deadline_from",
    "start_readiness",
]


# -- Background progress of unfinished launches (the existing work-node-heartbeat job) -------------

DISCOVERY_WINDOW = timedelta(hours=1)
DISCOVERY_INTERVAL = timedelta(minutes=1)
DISCOVERY_MAX_ROUNDS = 60
# One settlement read of the provider (discovery, partial binding, a Stop's settlement) never waits longer.
SETTLE_READ_TIMEOUT = 120.0
# Added to a read's own budget for the marker's lifetime (``read_marker_lifetime``): the writes after it.
READ_MARKER_MARGIN = 60.0

# Readiness observers running in this process (node ids), so this process never starts a second one.
_OBSERVING: set[int] = set()

UNRESOLVED_MESSAGE = (
    "This work node's launch could not be confirmed, so it is not available. A VM may still exist and incur "
    "charges: ask your administrator to check it."
)
NOTHING_CREATED_MESSAGE = "The cloud confirmed nothing was created for this work node. Launch it again."
REMOVED_MESSAGE = (
    "This work node was deleted before it became available. bioAF could not verify whether any outputs were saved. "
    "Launch a new work node to try again."
)


def runner_may_still_run(runner: dict | None, *, active_here: bool) -> bool:
    """Whether the process recorded in ``runner`` may still be doing the work (it cannot be shown to
    have finished): this process only while it is; another live container cannot be vouched for."""
    from app.services.runner_identity import container_restarted, current_runner, pid_alive, same_container
    from app.services.work_node_service import _PROCESS_TOKEN

    if active_here:
        return True
    if not isinstance(runner, dict):
        return True
    if runner.get("process") == _PROCESS_TOKEN:
        return False
    now = current_runner()
    if same_container(runner, now):
        pid = runner.get("pid")
        return not isinstance(pid, int) or pid_alive(pid)
    return not container_restarted(runner, now)


def _request_start(journal, created_at) -> datetime | None:
    """When the launch's readiness window starts: the successful create (the time the provider's own reply answered
    with its VM), else, for an interrupted launch with no success time, when the request that may have made it was
    sent (a candidate refused for capacity made nothing and never shortens the alternate's window). A settlement's
    or discovery's own time never starts or restarts it."""
    answered = [
        t
        for t in (
            parse_time(r.answered_at)
            for r in journal.requests
            if r.state == "created" and r.reason != SETTLED_CREATED  # a settlement's own time never starts it
        )
        if t
    ]
    if answered:
        return min(answered)
    live = [r for r in journal.requests if r.state != "refused"]
    times: list[datetime] = [t for t in (parse_time(r.sent_at) for r in live if r.sent_at) if t is not None]
    if times:
        return min(times)
    return parse_time(journal.reserved_at) or created_at


def launch_readiness_deadline(journal, created_at) -> datetime:
    """The one readiness window of a launch, for unbound recovery, partial binding, discovery and resumed
    readiness alike: a deadline already committed stands; otherwise it runs from the live request's send."""
    return readiness_deadline_of(journal) or readiness_deadline_from(
        _request_start(journal, created_at) or created_at or _now()
    )


async def advance_launches(adapter, session_factory) -> None:
    """One bounded pass over unfinished launches: resume or expire readiness, run at most one discovery
    round per launch per minute, and fail an unbound launch whose readiness window passed. Never sends,
    stops, drains or replaces anything."""
    from sqlalchemy import or_, select

    from app.models.notebook_session import ComputeSession
    from app.platform.work_node_journal import JournalError, read_journal

    async with session_factory() as db:
        rows = (
            (
                await db.execute(
                    select(ComputeSession).where(
                        ComputeSession.session_type == "ssh",
                        or_(
                            ComputeSession.status == "starting",
                            (ComputeSession.status == "failed")
                            & (
                                ComputeSession.gce_instance_name.is_(None)
                                | ComputeSession.provider_instance_id.is_(None)
                            )
                            & ComputeSession.launch_attempt_id.is_not(None),
                        ),
                    )
                )
            )
            .scalars()
            .all()
        )
        nodes = list(rows)
    for node in nodes:
        try:
            journal = read_journal(node.provider_metadata)
        except JournalError:
            journal = None
        if journal is None or not node.launch_attempt_id or binding_of(node).get("conflict") == "journal":
            # Unreadable, missing or attempt-less launch evidence is unresolved, never skipped: once the launch's window (from
            # its reservation) has passed, it fails as unresolved like any other, keeping its credentials and its
            # recorded evidence exactly as they are. Nothing is sent, bound or deleted on it.
            await _expire_unreadable(session_factory, node)
            continue
        try:
            if node.gce_instance_name and node.status == "starting":
                await _resume_readiness(adapter, session_factory, node, journal)
            elif not node.gce_instance_name:
                await _advance_unbound(adapter, session_factory, node, journal)
            elif not node.provider_instance_id and not sender_may_still_run(node, journal):
                # A launch that failed bound by name only: its ID is still completed from settlement, in the
                # same bounded discovery rounds as an unbound launch (never a send, a revival or a change).
                token = await _claim_discovery_round(session_factory, node, journal, _now())
                if token is not None:
                    try:
                        node = await _claimed_row(session_factory, node)
                        if await complete_partial_binding(adapter, session_factory, node, unclaimed=True):
                            await _end_discovery(session_factory, node, "completed")
                    finally:
                        await _release_round(session_factory, node, token)
        except Exception:
            logger.exception("Advancing the launch of work node %s raised; next pass retries", node.id)


async def _expire_unreadable(session_factory, node) -> None:
    if node.status != "starting":
        return
    try:
        if _now() < readiness_deadline_from(node.created_at or _now()):
            return
        await _fail(
            session_factory,
            node.id,
            node.organization_id,
            node.launch_attempt_id,
            FAILURE_REASON_UNKNOWN,
            UNRESOLVED_MESSAGE,
            binding=binding_of(node),  # only on the evidence this decision read
        )
        logger.warning("Work node %s: launch evidence unreadable past its readiness window; failed unresolved", node.id)
    except Exception:
        logger.exception("Expiring the unreadable launch of work node %s raised; next pass retries", node.id)


async def current_binding(session_factory, node_id: int, org_id: int) -> dict | None:
    """The row's complete recorded binding now (``binding_of``), bound or not: what a failure decided now rests on,
    and requires unchanged when it is written. None when the row is gone."""
    from sqlalchemy import select

    from app.models.notebook_session import ComputeSession

    async with session_factory() as db:
        row = (
            await db.execute(
                select(ComputeSession)
                .where(ComputeSession.id == node_id, ComputeSession.organization_id == org_id)
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        return binding_of(row) if row is not None else None


async def recorded_binding(session_factory, node_id: int, org_id: int) -> dict | None:
    """The row's recorded binding (``binding_of``), read fresh: what readiness observes is always the
    binding as recorded, with the owner, image and deployment the launch bound."""
    from sqlalchemy import select

    from app.models.notebook_session import ComputeSession
    from app.platform.work_node_inventory import binding_of

    async with session_factory() as db:
        row = (
            await db.execute(
                select(ComputeSession).where(ComputeSession.id == node_id, ComputeSession.organization_id == org_id)
            )
        ).scalar_one_or_none()
        return binding_of(row) if row is not None and row.gce_instance_name else None


def expected_image_of(journal) -> str | None:
    """The image the launch pinned (its journal target), which every readiness path verifies."""
    image = (journal.target or {}).get("image") if journal is not None else None
    return str(image.get("id")) if isinstance(image, dict) and image.get("id") else None


async def _resume_readiness(adapter, session_factory, node, journal) -> None:
    from app.platform.work_node_inventory import binding_of

    if node.id in _OBSERVING:
        return
    if journal.removal is not None:
        await _fail_removed(session_factory, node)  # every binding form shares the terminal transition (I6)
        return
    if not node.provider_instance_id:
        # Bound by name only (the ID could not be read after the insert): completed from settlement first, in
        # the launch's bounded discovery rounds (one in-flight read at a time, whoever runs it).
        token = await _claim_discovery_round(session_factory, node, journal, _now())
        completed = False
        if token is not None:
            try:
                node = await _claimed_row(session_factory, node)
                completed = await complete_partial_binding(adapter, session_factory, node, unclaimed=True)
            finally:
                await _release_round(session_factory, node, token)
        if isinstance(completed, dict) and completed.get("removed"):
            # Its VM was proven deleted (a removal recorded, never a binding): the same terminal transition as an
            # unbound launch's.
            node = await _claimed_row(session_factory, node)
            await _fail_removed(session_factory, node)
            return
        if not completed:
            # Through the same readiness window as every launch: past it, the launch fails as unresolved (its
            # keys and evidence kept, possible charges said) instead of waiting forever.
            deadline = launch_readiness_deadline(journal, node.created_at)
            if _now() >= deadline:
                # Decided on the row as it stands once its round was released (that release is a journal write),
                # and only while it is still bound by name alone: a binding completed meanwhile is not failed here.
                decided_on = await current_binding(session_factory, node.id, node.organization_id)
                if decided_on is None or decided_on.get("provider_instance_id"):
                    return
                await _fail(
                    session_factory,
                    node.id,
                    node.organization_id,
                    node.launch_attempt_id,
                    FAILURE_REASON_UNKNOWN,
                    UNRESOLVED_MESSAGE,
                    binding=decided_on,
                )
            return
        refreshed = await recorded_binding(session_factory, node.id, node.organization_id)
        if refreshed is None or not refreshed.get("provider_instance_id"):
            return
        node.provider_instance_id = refreshed["provider_instance_id"]
    # No recorded observer (a restart between the binding's commit and the readiness handoff) is no
    # observer at all: the launch is resumed, never left waiting on nobody.
    deadline = launch_readiness_deadline(journal, node.created_at)
    if (
        journal.readiness_runner is not None
        and runner_may_still_run(journal.readiness_runner, active_here=False)
        and not observer_stale(journal.readiness_runner, _now())
    ):
        # An observer that may still be running and renewed its stamp recently (another container's included) is
        # left to it: no second one is started. One whose stamp went stale has stopped and is taken over below,
        # with the launch's original deadline. Past the window the launch fails as unresolved, guarded by the
        # evidence read, keeping its keys.
        if _now() >= deadline:
            await _fail(
                session_factory,
                node.id,
                node.organization_id,
                node.launch_attempt_id,
                FAILURE_REASON_UNKNOWN,
                UNRESOLVED_MESSAGE,
                binding=binding_of(node),
            )
        return
    from app.services.work_node_service import launch_runner

    claimed = await claim_readiness(
        session_factory,
        node_id=node.id,
        org_id=node.organization_id,
        attempt_id=node.launch_attempt_id,
        created_at=node.created_at,
        seen=journal.readiness_runner,
        expected=records.binding_doc(binding_of(node)),
    )
    if claimed is None or node.id in _OBSERVING:
        return  # another claimant (or this process's own observer, registered right after its claim) has it
    deadline, binding = claimed
    _OBSERVING.add(node.id)
    try:
        username = await _ssh_username(session_factory, node.user_id)
    except BaseException:
        _OBSERVING.discard(node.id)  # nothing was started: the next pass may claim it again
        raise
    logger.info("Resuming readiness of work node %s until %s", node.id, deadline.isoformat())
    start_readiness(
        adapter,
        session_factory,
        node_id=node.id,
        org_id=node.organization_id,
        attempt_id=node.launch_attempt_id,
        binding=binding,  # as committed after the claim (its journal rewritten by it)
        deadline=deadline,
        ssh_username=username,
        allocation=(node.provider_metadata or {}).get("allocation"),
        expected_image=expected_image_of(journal),
        observer=launch_runner(),  # the identity this claim committed
    )


INTERRUPTED_MESSAGE = "This work node's launch was interrupted before the cloud was asked for a VM. Launch it again."


def sender_may_still_run(node, journal) -> bool:
    """Whether the launch's sender may still be talking to the provider. A journal with no recorded runner
    (an interrupted reservation) is past it once its readiness window from the reservation has passed."""
    from app.services.work_node_service import _LAUNCHING

    if node.id in _LAUNCHING:
        return True
    if _now() >= sender_bound(node, journal):
        # Past every send's own time: whatever the earlier worker was (another container this one cannot vouch
        # for included), it is no longer sending. Recovery is read-only and every write it makes is guarded.
        return False
    if journal.runner is None:
        return True
    if not runner_may_still_run(journal.runner, active_here=False):
        return False
    from app.services.runner_identity import current_runner, same_container

    if same_container(journal.runner, current_runner()):
        return True  # this container's own live process
    # A sender in a container this one cannot vouch for: it records every request before sending it and its
    # answer after, so with no recorded activity for longer than one provider call it is no longer sending.
    return _now() < _last_activity(node, journal) + SENDER_GRACE


def _last_activity(node, journal) -> datetime:
    times = [parse_time(journal.reserved_at)]
    for request in journal.requests:
        times += [parse_time(request.sent_at), parse_time(request.answered_at)]
    known = [t for t in times if t is not None]
    return max(known) if known else (node.created_at or _now())


def sender_bound(node, journal) -> datetime:
    """When a launch's sender can no longer be sending: its placement's own deadline from its reservation, with
    the readiness window after it (and never before the launch's own readiness window ends)."""
    reserved = parse_time(journal.reserved_at) or node.created_at or _now()
    return max(reserved + PLACEMENT_DEADLINE + READINESS_BUDGET, launch_readiness_deadline(journal, node.created_at))


def _placed_without_vm(journal) -> Placed:
    """What a launch with nothing outstanding settled to, from its journal alone."""
    if not journal.requests:
        return Placed("refused", reason=None, message=INTERRUPTED_MESSAGE)
    if all(r.reason == REFUSAL_CAPACITY for r in journal.requests):
        return Placed("exhausted", sent=len(journal.requests))
    return Placed("refused", reason=journal.requests[-1].reason, sent=len(journal.requests))


async def _settle_without_vm(session_factory, node, journal) -> None:
    """A starting launch whose sender is gone with nothing outstanding (never sent, or every request
    refused): nothing can exist, so it fails with what its journal proves and stops counting as active."""
    if node.status != "starting":
        return
    reason, message = failure_for(
        _placed_without_vm(journal),
        machine_type=node.machine_type or "",
        region=str((journal.target or {}).get("location") or "the region"),
    ) or (FAILURE_REASON_UNKNOWN, NOTHING_CREATED_MESSAGE)
    # Only on the evidence this decision read: a launch that sent and bound meanwhile is never failed as empty.
    if (
        await _fail(
            session_factory,
            node.id,
            node.organization_id,
            node.launch_attempt_id,
            reason,
            message,
            binding=binding_of(node),
        )
        == "failed"
    ):
        logger.warning("Work node %s: interrupted launch settled with nothing outstanding (%s)", node.id, reason)


async def settled_outcome(adapter, node, *, timeout: float | None = None, persist: bool = False):
    """What a launch whose provider result was never recorded settled to (LaunchOutcome), changing nothing.

    ``persist``: only an authorized lifecycle worker (a discovery round holding its round, a Stop holding its claim)
    keeps immutable IDs only this read saw; a read-only check (key replacement) never writes.

    The one settlement decision (Stop, key replacement, discovery's caller): ``none`` when nothing could
    exist (nothing outstanding, or the provider settled every recorded request to no VM); ``created`` with
    the VM the provider correlated through this launch's own recorded requests; ``unknown`` otherwise (the
    sender may still run, the journal is unreadable, the provider cannot settle it). A listing is never
    evidence here: only the recorded requests are."""
    from app.platform.work_node_inventory import LaunchOutcome
    from app.platform.work_node_journal import JournalError, read_journal

    try:
        journal = read_journal(node.provider_metadata)
    except JournalError:
        logger.warning("Work node %s has an unreadable launch journal; its launch stays unresolved", node.id)
        return LaunchOutcome("unknown")
    if journal is None or sender_may_still_run(node, journal):
        return LaunchOutcome("unknown")
    if _contract_conflict(node):
        return LaunchOutcome("unknown")
    from app.platform.work_node_evidence import evidence_complete

    if not persist and not evidence_complete(journal):
        # A read is open on it (whatever it saw may be missing from the journal): a read-only check decides nothing; a
        # persisting read may take an interrupted read's marker over below (``_DurableRead.open``).
        return LaunchOutcome("unknown")
    # No shortcut for a launch with nothing outstanding: the same read and verdict (``nothing_made`` only on complete
    # evidence, after any open read is reconciled) decide it like every other.
    from app.platform.work_node_evidence import EvidenceNotPersisted, launch_verdict, outcome_of

    budget = SETTLE_READ_TIMEOUT if timeout is None else max(0.0, timeout)
    read = _DurableRead.of_row(node, journal) if persist else None
    if read is not None:
        read.raw = dict(((node.provider_metadata or {}).get("launch_journal")) or {})
    if read is not None and not await read.open():
        # Its marker could not be recorded first (another read holds one, or the write failed): nothing is read.
        return LaunchOutcome("unknown")

    def decided_on():
        return read.decision_journal() if read is not None else journal

    def _decided_binding(binding):
        # The binding as this read decides on it: its own marker set aside (any other read's keeps it incomplete).
        raw = binding.get("raw_journal")
        if read is not None and isinstance(raw, dict) and read.token and raw.get("open_read") == read.token:
            return {**binding, "raw_journal": {k: v for k, v in raw.items() if k != "open_read"}}
        return binding

    async def decide():
        async with asyncio.timeout(budget):
            # One time rule for every request: its own send time, or for a request an earlier release recorded
            # without one, the session's creation (plan stage 4.6), so operations from before it are never its own.
            created = node.created_at.isoformat() if node.created_at else None
            timed = [r if r.sent_at else replace(r, sent_at=created) for r in journal.requests]
            if journal.outstanding:
                facts = await adapter.launch_facts(
                    timed,
                    session_id=node.id,
                    attempt_id=node.launch_attempt_id,
                    deployment=journal.target,
                    report=read.keep_pairs if read is not None else None,
                )
            else:
                # Nothing outstanding: there is no source to read, so the facts are complete and empty. The same read
                # (its marker, any takeover) and the same verdict decide it as any other launch.
                from app.platform.work_node_evidence import LaunchFacts

                facts = LaunchFacts()
            if read is not None:
                # A VM still visible while deleted or being deleted, or any VM being deleted (an unreadable history is
                # not evidence of deletion: it only blocks the read that met it).
                await read.keep(
                    facts.reported(),
                    # Every deletion fact (deleted or being deleted, visible or not) is evidence (I1).
                    {i.id for i in facts.instances if i.deletion in ("deleting", "deleted")},
                )
                read.require_decidable()
                # Every source of every recorded request was read to the end and kept: the obligation of any
                # interrupted read this one took over is met.
                from app.platform.work_node_evidence import REQUEST_UNKNOWN

                read.covered = facts.complete and REQUEST_UNKNOWN not in set(facts.requests.values())
            # The one decision (``launch_verdict``) on the launch's complete evidence and this read's facts.
            verdict = launch_verdict(decided_on(), facts)
            outcome = outcome_of(verdict, facts)
            if verdict.state == "removed":
                proven = await _removal_proven(adapter, node, facts, verdict.ids, read)
                if read is not None:
                    read.require_decidable()
                if not proven or not launch_verdict(decided_on(), facts).state == "removed":
                    logger.warning(
                        "Work node %s: a removed VM is not proven this launch's and gone; unresolved", node.id
                    )
                    return LaunchOutcome("unknown", reported=outcome.reported)
                return outcome
            if verdict.state != "authorized" or outcome.instance is None:
                if verdict.state == "unresolved":
                    logger.warning("Work node %s: launch unresolved (%s)", node.id, verdict.reason)
                return outcome
            # The provider ties the VM to the request; the identity judgment (``target_mismatch``, through an
            # observation of exactly that VM) must also accept it against the binding this launch recorded. The
            # verification read is part of this read: what it reports is persisted under the same protection.
            key = verdict.vm.request_key if verdict.vm is not None else None
            observation = await _verification(adapter, node, outcome.instance, read, key)
            expected = str(outcome.instance.provider_instance_id)
            if read is not None and observation is not None:
                await read.keep_observation(observation, expected=expected, request_key=key)
                read.require_decidable()
            seen = str(getattr(observation, "instance_id", "") or "") if observation is not None else ""
            from app.platform.work_node_evidence import observation_authorizes

            if (
                observation is None
                or not observation.identity_matches
                or observation.state in ("unknown", "absent")
                or (seen and seen != expected)
                or launch_verdict(decided_on(), facts).state != "authorized"
                or not observation_authorizes(_decided_binding(settlement_binding(node, outcome.instance)), observation)
            ):
                logger.warning("Work node %s: the settled VM is not proven this launch's; unresolved", node.id)
                return LaunchOutcome("unknown", reported=outcome.reported)
            return outcome

    try:
        outcome = await decide()
    except EvidenceNotPersisted:
        logger.warning("Work node %s: an observed identity could not be persisted; nothing decided", node.id)
        outcome = LaunchOutcome("unknown")
    except TimeoutError:
        logger.warning("Settling the launch of work node %s did not finish in time; it stays unresolved", node.id)
        outcome = LaunchOutcome("unknown")
    except Exception:
        logger.exception("Settling the launch of work node %s raised", node.id)
        outcome = LaunchOutcome("unknown")
    except BaseException:
        if read is not None:
            await read.close()
        raise
    # The read is complete (its marker cleared by a write guarded by exactly what it wrote) before anything decided
    # from it is returned: a read that cannot complete, or that another worker's evidence superseded, decides nothing.
    if read is not None and not await read.close() and outcome.state != "unknown":
        logger.warning("Work node %s: its settlement read did not complete; nothing decided", node.id)
        return LaunchOutcome("unknown", reported=outcome.reported)
    return outcome


# How many times a read's guarded close is tried before the read is treated as incomplete.
CLOSE_ATTEMPTS = 3

# Reads this process is running, and reads of this process that lost an observation (still owed): the liveness of a
# read marker this process wrote. Never evidence: the marker in the database is what keeps a launch unresolved.
_ACTIVE_READS: set[str] = set()
_OWED_READS: set[str] = set()

# Which earlier read's marker a new read may take over (once its owner cannot still be running it): a read takes over
# only a marker whose sources it reads completely itself. A settlement reads every request's sources (a send's, and a
# bound VM's under its name and immutable ID); an observation of a bound VM reads only that VM; a send takes over none.
_COVERS = {"launch": {"launch", "send", "bound"}, "bound": {"bound"}, "send": set()}


def _marker_token(scope: str, *, inherits: bool = False, lost=None) -> str:
    """A new read marker: unique, naming the read's scope and the process that owns it. ``inherits``: it took over an
    interrupted read's obligation (cleared only once its covering read completed). ``lost``: observations this read
    could not persist as evidence, carried in the marker itself (``(pairs, deletions)``) so whoever takes it over
    persists them first."""
    import json

    from app.services.runner_identity import current_runner
    from app.services.work_node_service import _PROCESS_TOKEN

    owner: dict = {"t": uuid.uuid4().hex, "s": scope, "p": _PROCESS_TOKEN, "r": current_runner()}
    if inherits:
        owner["i"] = True
    if lost:
        pairs, deletions = lost
        owner["l"] = {"pairs": sorted([list(p) for p in pairs]), "deletions": sorted(deletions)}
    return json.dumps(owner, sort_keys=True, default=str)


def _marker_doc(token: str) -> dict:
    import json

    try:
        doc = json.loads(token)
    except (TypeError, ValueError):
        return {}
    return doc if isinstance(doc, dict) else {}


def _marker_owner(token: str) -> tuple[str, str | None, dict | None]:
    """(scope, owning process, runner) of a read marker; an unreadable one is a settlement's of an unknown owner."""
    doc = _marker_doc(token)
    if not doc:
        return "launch", None, None
    runner = doc.get("r") if isinstance(doc.get("r"), dict) else None
    return str(doc.get("s") or "launch"), (str(doc["p"]) if doc.get("p") else None), runner


def _marker_lost(token: str | None) -> tuple[frozenset, frozenset]:
    """The observations a marker carries because they could not be persisted as evidence: (pairs, deletions)."""
    lost = _marker_doc(token or "").get("l") or {}
    pairs = frozenset(tuple(p) for p in lost.get("pairs") or () if isinstance(p, list) and len(p) == 2)
    return pairs, frozenset(str(d) for d in lost.get("deletions") or ())


# The backend runner this process registered, at startup, as the installation's one backend (``register_backend``):
# the authoritative handoff. bioAF runs exactly one backend container per installation, so a container registered
# after another has replaced it, and every read the replaced one owned has ended.
_REGISTERED_BACKEND: dict = {}
BACKEND_RUNNER_KEY = "work_node_backend_runner"


async def register_backend(session) -> None:
    """Record this container as the installation's backend (startup, before any Work Node work): the durable handoff
    from whichever container ran before it. Only after it is recorded does this process treat another container's
    read markers as ended."""
    import json

    from sqlalchemy import select

    from app.models.component import PlatformConfig
    from app.services.runner_identity import current_runner

    runner = current_runner()
    if not runner.get("container_id") or not runner.get("container_start"):
        return  # this container cannot identify itself: no handoff is claimed
    doc = json.dumps({**runner, "registered_at": _now().isoformat()}, sort_keys=True, default=str)
    row = (
        await session.execute(select(PlatformConfig).where(PlatformConfig.key == BACKEND_RUNNER_KEY))
    ).scalar_one_or_none()
    if row is None:
        session.add(PlatformConfig(key=BACKEND_RUNNER_KEY, value=doc))
    else:
        row.value = doc
    await session.flush()
    _REGISTERED_BACKEND.clear()
    _REGISTERED_BACKEND.update(runner)


def _runner_running(runner: dict | None) -> bool:
    """Whether the process recorded in ``runner`` may still be running, from authoritative facts only: this container
    restarted since (no); the same container and process start, by its PID (whether it is alive); another container,
    replaced by this registered backend (no), or else by its PID. Never by elapsed time."""
    from app.services.runner_identity import container_restarted, current_runner, pid_alive, same_container

    if not isinstance(runner, dict):
        return True
    now = current_runner()
    pid = runner.get("pid")
    if same_container(runner, now):
        return not isinstance(pid, int) or pid_alive(pid)
    if container_restarted(runner, now):
        return False
    if (
        _REGISTERED_BACKEND
        and _REGISTERED_BACKEND.get("container_id") == now.get("container_id")
        and runner.get("container_id") != now.get("container_id")
    ):
        return False  # this registered backend replaced that container (the startup handoff)
    return not isinstance(pid, int) or pid_alive(pid)


def marker_owner_running(token: str, *, node=None, journal=None) -> bool:
    """Whether the read that wrote ``token`` may still be running, or still owes an observation it could not persist:
    then nothing may take its marker over. A marker this process wrote lives while this process runs that read or owes
    it; another process's while that process may still run (``_runner_running``). The same rule for a send, a
    settlement and an observation; never decided by elapsed time."""
    from app.services.work_node_service import _PROCESS_TOKEN

    _scope, process, runner = _marker_owner(token)
    if token in _OWED_READS or token in _ACTIVE_READS:
        return True
    if process == _PROCESS_TOKEN:
        return False  # this process wrote it, is not running that read, and owes nothing from it
    return _runner_running(runner)


class _DurableRead:
    """The one protection every persisting read of a launch runs under (I1), whoever reads: settlement (with its
    verification and removal-proof reads) and every observation of a bound VM (readiness, contact, Stop's checks and
    deletion confirmation).

    - Before anything is read, the read's marker (``open_read``) is recorded, guarded by the evidence the reader read.
      While it is recorded, the launch's evidence is incomplete (``evidence_complete``): no verdict, authorization or
      release proof holds, and every guarded write of another worker fails (it is part of the evidence fingerprint).
    - Every observation is persisted as soon as it is seen: through the reader's guarded write, or, when that fails
      or is cancelled, through an independent write (shielded). Every later observation is still persisted the same
      way: a fallback never ends the read's duty to keep what it sees.
    - The marker is cleared (shielded, by its own token) only when every observation was persisted. When any failed
      both writes it stays, and the launch stays unresolved for every later worker (fresh or not) until an operator
      resolves it: nothing in the database can say what that observation was.
    - A read whose guarded write failed even once decides nothing (``require_decidable``); the next read decides
      from what is now persisted.
    """

    def __init__(self, *, journal, primary, independent, refreshed, scope="launch", alive=None, takeover=True):
        self.journal = journal  # the journal as this reader last wrote or read it
        self.raw: dict | None = None  # the stored journal document as this reader last wrote or read it
        self._primary = primary  # (journal, pairs, deletions) -> journal | None, guarded by what the reader read
        self._independent = independent  # same evidence, unguarded (session, organization, attempt only)
        self._refreshed = refreshed  # called with each journal this read writes
        self.token: str | None = None
        self.degraded = False  # a guarded write failed: decide nothing
        self.lost = False  # an observation failed both writes: the marker stays
        self.wrote_evidence = False  # an observation added evidence through this read's guarded write
        self.completed = False  # closed by a guarded write with nothing lost: its result may be acted on
        self.superseded = False  # the evidence it was guarded by changed (another worker's write): it decided nothing
        self.scope = scope  # "launch", "bound" or "send" (``_COVERS``)
        self._alive = alive or (lambda token: marker_owner_running(token))
        self._takeover = takeover
        self.took_over = False  # it replaced an interrupted read's marker (a guarded write of its own)
        self.inherits = False  # it carries an interrupted read's obligation: cleared only once ``covered``
        self.covered = False  # its caller completed the read of every source its scope covers
        self.lost_pairs: frozenset = (
            frozenset()
        )  # observations it could not persist as evidence (carried in its marker)
        self.lost_deletions: frozenset = frozenset()

    @classmethod
    def of_row(cls, node, journal):
        from sqlalchemy.orm.attributes import set_committed_value

        from app.platform.work_node_journal import JOURNAL_KEY

        def refreshed(doc):
            # The caller's row now reads as this read wrote it (without marking it changed): every later guarded write
            # of this worker requires exactly the evidence it persisted, and nothing anyone else wrote.
            set_committed_value(node, "provider_metadata", {**(node.provider_metadata or {}), JOURNAL_KEY: doc})

        def target(change, guarded):
            from app.database import async_session_factory

            return records.update_journal(
                async_session_factory,
                node_id=node.id,
                org_id=node.organization_id,
                attempt_id=node.launch_attempt_id,
                change=change,
                expected=_settled_on(node) if guarded else None,
            )

        def marker(held, token, guarded):
            from app.database import async_session_factory

            return records.set_open_read(
                async_session_factory,
                node_id=node.id,
                org_id=node.organization_id,
                attempt_id=node.launch_attempt_id,
                held=held,
                token=token,
                expected=_settled_on(node) if guarded else None,
            )

        return cls(
            journal=journal,
            primary=lambda j, pairs, gone: _keep_reported(target, pairs, gone),
            independent=lambda j, pairs, gone: _hold_evidence(target, pairs, gone),
            refreshed=refreshed,
            scope="launch",
            alive=lambda token: marker_owner_running(token, node=node, journal=journal),
        )._with_target(target, marker)

    @classmethod
    def of_binding(cls, binding: dict, journal, session_factory, *, takeover: bool = True):
        state = {"binding": binding}

        def refreshed(doc):
            state["binding"] = {**state["binding"], "raw_journal": doc}

        def target(change, guarded):
            current = state["binding"]
            return records.update_journal(
                session_factory,
                node_id=current["session_id"],
                org_id=_org_of(current),
                attempt_id=current.get("launch_attempt_id"),
                change=change,
                expected=records.binding_doc(current) if guarded else None,
            )

        def marker(held, token, guarded):
            current = state["binding"]
            return records.set_open_read(
                session_factory,
                node_id=current["session_id"],
                org_id=_org_of(current),
                attempt_id=current.get("launch_attempt_id"),
                held=held,
                token=token,
                expected=records.binding_doc(current) if guarded else None,
            )

        read = cls(
            journal=journal,
            primary=lambda j, pairs, gone: record_observation(target, pairs, gone),
            independent=lambda j, pairs, gone: _hold_evidence(target, pairs, gone),
            refreshed=refreshed,
            scope="bound",
            takeover=takeover,
        )._with_target(target, marker)
        read.binding_state = state
        return read

    @classmethod
    def of_launch(cls, session_factory, node_id: int, org_id: int, attempt_id: str):
        """The sender's read of its own request (the provider's reply and what it reports while waiting): its writes
        name the launch by session, organization and attempt (the request's own guards are ``_record_answer``'s)."""

        def target(change, guarded):
            return records.update_journal(
                session_factory, node_id=node_id, org_id=org_id, attempt_id=attempt_id, change=change
            )

        def marker(held, token, guarded):
            return records.set_open_read(
                session_factory, node_id=node_id, org_id=org_id, attempt_id=attempt_id, held=held, token=token
            )

        return cls(
            journal=None,
            primary=lambda j, pairs, gone: _keep_reported(target, pairs, gone),
            independent=lambda j, pairs, gone: _hold_evidence(target, pairs, gone),
            refreshed=lambda doc: None,
            scope="send",
            takeover=False,
        )._with_target(target, marker)

    async def keep_with(self, primary, pairs):
        """Persist an observation through ``primary()`` (a guarded write of the caller's own: its result is returned),
        or, when that fails or is cancelled, its identities ``pairs`` through the independent write (shielded): None
        then, and the read decides nothing. Both failing leaves the marker (``lost``)."""
        failure: BaseException | None = None
        try:
            result = await primary()
        except BaseException as exc:
            failure, result = exc, None
        if result is not None:
            return result
        # Failed, cancelled, or rejected by its own guard (the request changed since, an earlier fallback included): the
        # identities are persisted through the independent write all the same, and the read decides nothing.
        self.degraded = True
        if pairs:
            try:
                from app.runtime import shielded

                written = await shielded(
                    self._independent(self.journal, frozenset(pairs), frozenset()), role="work-node-evidence"
                )
                self.journal = written
            except BaseException:
                self.lost = True
                logger.warning("A launch reply could not be persisted; its read stays open")
                await self._carry_lost(frozenset(pairs), frozenset())
        if isinstance(failure, asyncio.CancelledError):
            raise failure
        return None

    def _with_target(self, target, marker):
        self._target, self._marker = target, marker
        return self

    def _wrote(self, written, doc: dict | None = None) -> None:
        """Record what this read wrote: the journal, and the stored document exactly as this read's own write left
        it (an evidence write stores the journal's document; a marker write changes only the marker)."""
        self.journal = written
        self.raw = doc if doc is not None else written.to_dict()
        self._refreshed(self.raw)

    async def open(self) -> bool:
        held = getattr(self.journal, "open_read", None) if self.journal is not None else None
        if held is not None:
            # Another read's marker: taken over only by a read that reads that read's sources completely itself, and
            # only once its owner cannot still be running it or owe an observation from it (then whatever it saw is in
            # the database, or is read again here). Otherwise this read does not start.
            scope = _marker_owner(held)[0]
            if not self._takeover or scope not in _COVERS.get(self.scope, set()) or self._alive(held):
                self.superseded = True
                return False
            logger.warning(
                "A launch read takes over an interrupted %s read's marker and reads its sources again", scope
            )
            pairs, deletions = _marker_lost(held)
            if pairs or deletions:
                # What the interrupted read observed but could not persist as evidence is persisted first; until it is,
                # its marker (and its obligation) stays exactly as it was.
                try:
                    from app.runtime import shielded

                    self._wrote(
                        await shielded(self._independent(self.journal, pairs, deletions), role="work-node-evidence")
                    )
                except BaseException as exc:
                    if isinstance(exc, asyncio.CancelledError):
                        raise
                    logger.warning("An interrupted read's carried observations could not be persisted; it stays open")
                    return False
                held = self.journal.open_read if self.journal is not None else held
        token = _marker_token(self.scope, inherits=held is not None)
        try:
            written = await self._marker(held, token, True)
        except BaseException as exc:
            # The marker may have been written before the failure or cancellation reached this read. Nothing has been
            # read, so a fresh read cannot lose anything: its own marker (by its token) is cleared. A read that took
            # over an interrupted one leaves the obligation it inherited in place (its marker, or the earlier one).
            from app.runtime import shielded

            if held is None:
                with contextlib.suppress(BaseException):
                    await shielded(self._marker(token, None, False), role="work-node-evidence")
            if isinstance(exc, asyncio.CancelledError):
                raise
            logger.warning("A launch read could not record its marker; nothing is read")
            return False
        if written is None:
            self.superseded = True  # the evidence it read is no longer the row's, or another read is open
            return False
        _ACTIVE_READS.add(token)
        self.took_over = self.inherits = held is not None
        self.token = token
        self._wrote(written, {**(self.raw or {}), "open_read": token})
        return True

    def decision_journal(self):
        """The journal a verdict of this read is made on: as persisted, with only this read's own marker set aside
        (any other read's marker keeps it incomplete)."""
        if self.journal is not None and self.journal.open_read == self.token:
            return replace(self.journal, open_read=None)
        return self.journal

    def adopted_journal(self) -> dict | None:
        """The journal document as this read's own guarded writes left it, its marker cleared: what its caller's
        later guarded writes adopt. None when it added no evidence or could not decide."""
        if not (self.wrote_evidence or self.took_over) or self.degraded or self.lost or self.journal is None:
            return None
        return {k: v for k, v in (self.raw or {}).items() if k != "open_read"}

    def require_decidable(self) -> None:
        from app.platform.work_node_evidence import EvidenceNotPersisted

        if self.degraded or self.lost:
            raise EvidenceNotPersisted("an observation was not persisted by this read's own write")

    async def keep(self, pairs, deletions=frozenset()) -> None:
        pairs, deletions = frozenset(pairs), frozenset(deletions)
        if self.journal is not None and _with_evidence(self.journal, pairs, deletions) == self.journal:
            return  # nothing this read has not already persisted
        try:
            written = await self._primary(self.journal, pairs, deletions)
            self._wrote(written)
            self.wrote_evidence = True
            return
        except BaseException as exc:
            self.degraded = True
            try:
                from app.runtime import shielded

                self._wrote(
                    await shielded(self._independent(self.journal, pairs, deletions), role="work-node-evidence")
                )
            except BaseException:
                self.lost = True
                logger.warning("A launch observation could not be persisted; its read stays open")
                await self._carry_lost(pairs, deletions)
            if isinstance(exc, asyncio.CancelledError):
                raise

    async def _carry_lost(self, pairs, deletions) -> None:
        """Both evidence writes failed: the observation is written into this read's own marker instead (a separate,
        in-place write), so a later worker that takes the marker over persists it before reading. When even that
        cannot be written, the marker stays as it was (owed while this process runs)."""
        if self.token is None:
            return
        self.lost_pairs |= frozenset(pairs)
        self.lost_deletions |= frozenset(deletions)
        token = _marker_token(self.scope, inherits=self.inherits, lost=(self.lost_pairs, self.lost_deletions))
        try:
            from app.runtime import shielded

            written = await shielded(self._marker(self.token, token, False), role="work-node-evidence")
        except BaseException:
            return
        if written is not None:
            _ACTIVE_READS.discard(self.token)
            _ACTIVE_READS.add(token)
            self.token = token

    async def keep_pairs(self, pairs, deletions=frozenset()) -> None:
        await self.keep(pairs, deletions)

    async def keep_observation(self, observation, *, expected: str, request_key: str | None) -> None:
        """What an observation of the VM ``expected`` adds: another immutable ID it reported (kept on the request that
        named ``expected``, never replacing its answer) and deletion evidence for a VM still visible."""
        seen = str(getattr(observation, "instance_id", "") or "")
        if request_key is None and self.journal is not None:
            owner = next((r for r in self.journal.requests if expected in r.named_ids), None)
            request_key = owner.key if owner is not None else None
        pairs = {(request_key, seen)} if request_key and seen and seen != expected else set()
        deleting = getattr(observation, "deletion", "none") in ("deleted", "deleting")
        await self.keep(pairs, {expected} if deleting else set())

    async def close(self) -> bool:
        """Complete the read: True only when its marker was cleared by a write guarded by exactly the evidence this
        read last wrote (nothing anyone else wrote meanwhile), the only state in which anything decided from this read
        may be acted on. Shielded, retried a few times. When the guard no longer holds (another worker's evidence
        arrived) the marker is still cleared by its own token (everything this read saw is persisted) and the read is
        superseded (False). When it cannot be written at all, or an observation was lost, the marker stays (False).
        A read already closed answers what its close did."""
        if self.token is None:
            return self.completed
        token = self.token
        _ACTIVE_READS.discard(token)
        if self.lost:
            # Owed: this process keeps its marker alive (never taken over) for as long as it runs; the observations it
            # could not persist travel in the marker for whoever takes it over later.
            _OWED_READS.add(token)
            self.token = None
            return False
        if self.inherits and not self.covered:
            # It took over an interrupted read's obligation and did not finish the covering read (cancelled, failed,
            # incomplete facts): the obligation stays, in this read's marker, for the next one to take over.
            self.token = None
            logger.warning("A read that took over an interrupted one did not finish it; its marker stays")
            return False
        from app.runtime import shielded

        for _ in range(CLOSE_ATTEMPTS):
            try:
                written = await shielded(self._marker(token, None, True), role="work-node-evidence")
            except BaseException:
                written = None
            if written is not None:
                self.token = None
                # Only this read's own marker is set aside: whatever else the row holds is never adopted, so this
                # worker's later guarded writes still fail on it.
                doc = {k: v for k, v in (self.raw or {}).items() if k != "open_read"}
                base = self.journal if self.journal is not None else written
                self._wrote(replace(base, open_read=None), doc)
                self.completed = not (self.degraded or self.lost)
                return self.completed
        try:
            cleared = await shielded(self._marker(token, None, False), role="work-node-evidence")
        except BaseException:
            cleared = None
        if cleared is None:
            logger.warning("A launch read's marker could not be cleared; the launch stays unresolved")
        else:
            self.token = None
            self.superseded = True
            logger.warning("A launch read was superseded by evidence written while it read; nothing decided from it")
        return False


def _with_evidence(journal, reported, deletions=frozenset()):
    """``journal`` with observed (request key, ID) pairs and deletion evidence added (never removing anything)."""
    updated = journal
    gone = tuple(sorted(set(deletions) - set(journal.deletions)))
    if gone:
        updated = replace(updated, deletions=tuple(dict.fromkeys([*updated.deletions, *gone])))
    for key, iid in reported:
        request = updated.request(key)
        if request is not None and request.state != "refused" and iid not in request.named_ids:
            updated = updated.with_request(_merged(request, replace(request, instance_id=None, reported_ids=(iid,))))
    return updated


async def _write_evidence(target, reported, deletions, *, guarded: bool, change_of):
    from app.platform.work_node_evidence import EvidenceNotPersisted

    try:
        written = await target(change_of(lambda j: _with_evidence(j, reported, deletions)), guarded)
    except Exception as exc:
        raise EvidenceNotPersisted(type(exc).__name__) from exc
    if written is None:
        raise EvidenceNotPersisted("the row's evidence changed")
    return written


async def _keep_reported(target, reported, deletions=frozenset()):
    """A settlement read's guarded evidence write: identities it observed (``(request key, ID)`` pairs) onto the
    requests whose own evidence named them, and deletion evidence, only while the row's evidence is still what the
    reader read. Raises ``EvidenceNotPersisted`` when it cannot write."""

    def change_of(apply):
        def change(journal):
            return apply(journal)

        return change

    return await _write_evidence(target, reported, deletions, guarded=True, change_of=change_of)


async def record_observation(target, reported, deletions=frozenset()):
    """A bound-VM observation's guarded evidence write (another immutable ID it reported, deletion evidence for the
    bound VM), only while the row's binding is still the one observed. Raises ``EvidenceNotPersisted``."""

    def change_of(apply):
        def change(journal):
            return apply(journal)

        return change

    return await _write_evidence(target, reported, deletions, guarded=True, change_of=change_of)


async def _hold_evidence(target, reported, deletions=frozenset()):
    """The independent evidence write: the same observations, through a separate unguarded write (session,
    organization and attempt only), used when the guarded one fails or is cancelled. Raises when it cannot write."""

    def change_of(apply):
        def change(journal):
            return apply(journal)

        return change

    return await _write_evidence(target, reported, deletions, guarded=False, change_of=change_of)


async def observe_bound(
    adapter, binding: dict, *, persist: bool = True, session_factory=None, own_deletion: bool = False
):
    """The one way a bound VM is observed (readiness, contact, Stop's checks and confirmation): the provider's
    observation under the durable read (``_DurableRead``), every fact it reports that the launch's evidence lacks
    persisted before anyone decides from it. When the read cannot be protected or an observation was not persisted
    by its own write, the observation is ``unknown``: nothing is decided on it. ``persist`` False only for read-only
    checks. ``own_deletion``: a Stop confirming its own deletion (the expected deletion of its target is not new
    evidence)."""
    from app.platform.work_node_inventory import InstanceObservation

    if not persist:
        return await adapter.observe_instance(binding)
    readable, journal = _journal_of_binding(binding)
    if not readable:
        return InstanceObservation(state="unknown")
    if journal is None or binding.get("conflict") or not binding.get("session_id"):
        # A row with no launch journal (an earlier release's) has no evidence to keep; a conflicting binding is
        # never decided on by its callers.
        return await adapter.observe_instance(binding)
    from app.database import async_session_factory

    read = _DurableRead.of_binding(binding, journal, session_factory or async_session_factory)
    read.raw = dict(binding.get("raw_journal") or {})
    if not await read.open():
        return _unknown(read)
    expected = str(binding.get("provider_instance_id") or "")
    owner = next((r for r in journal.requests if expected and expected in r.named_ids), None)

    async def report(seen: str) -> None:
        # An identity the provider read inside its own operation (before the rest of that read finished): persisted
        # at once, so a cancellation or a later failure of that operation never loses it.
        if owner is not None and seen and seen != expected:
            await read.keep({(owner.key, seen)})

    try:
        observation = await adapter.observe_instance(binding, report=report)
        if expected:
            if own_deletion:
                await report(str(getattr(observation, "instance_id", "") or ""))
            else:
                await read.keep_observation(observation, expected=expected, request_key=None)
        # A provider answer about the bound VM (anything but unknown) completes a bound read's sources.
        read.covered = observation.state != "unknown"
    except BaseException:
        await read.close()
        raise
    # The observation counts only once the read completes: its marker cleared by a write guarded by exactly the
    # evidence it wrote. Superseded (another worker's evidence arrived), incomplete or not persisted: unknown.
    if not await read.close():
        return _unknown(read)
    adopted = read.adopted_journal()
    if adopted is None:
        return observation
    return replace(observation, evidence_journal=adopted, evidence_added=read.wrote_evidence)


async def delete_bound(adapter, binding: dict, *, on_sent=None, session_factory=None, adopt=None):
    """The provider's deletion of a bound VM under the durable read: an identity the provider's own pre-delete check
    reads (another VM under the bound name) is persisted before the refusal is returned. The provider's answer
    (True, False or None) is returned unchanged; any identity it reported also fails its caller's guarded writes."""
    readable, journal = _journal_of_binding(binding)
    if not readable or journal is None or binding.get("conflict") or not binding.get("session_id"):
        return await adapter.delete_instance(binding, on_sent=on_sent)
    from app.database import async_session_factory

    read = _DurableRead.of_binding(binding, journal, session_factory or async_session_factory, takeover=False)
    read.raw = dict(binding.get("raw_journal") or {})
    if not await read.open():
        return False  # nothing is deleted under a read that cannot be protected
    if adopt is not None:
        # The caller's own writes during the deletion (recording the sent operation) are guarded by the binding with
        # this read's own marker, and by nothing else.
        adopt(read.binding_state["binding"])
    expected = str(binding.get("provider_instance_id") or "")
    owner = next((r for r in journal.requests if expected and expected in r.named_ids), None)

    async def report(seen: str) -> None:
        if owner is not None and seen and seen != expected:
            await read.keep({(owner.key, seen)})

    try:
        answer = await adapter.delete_instance(binding, on_sent=on_sent, report=report)
    finally:
        await read.close()
        if adopt is not None:
            adopt(None)  # back to what the caller held: evidence the deletion reported still fails its guard
    return answer


def adopt_observed(binding: dict, observation) -> dict:
    """``binding`` with the evidence its own observation persisted (``evidence_journal``): the binding its caller's
    later guarded writes require. Unchanged when the observation wrote nothing."""
    adopted = getattr(observation, "evidence_journal", None)
    return {**binding, "raw_journal": adopted} if adopted is not None else binding


SUPERSEDED = "superseded"


def _unknown(read):
    """An observation that decides nothing: ``failure_reason`` ``SUPERSEDED`` when the binding it was guarded by is no
    longer the row's (its caller stops), plain unknown otherwise (its caller may read again)."""
    from app.platform.work_node_inventory import InstanceObservation

    return InstanceObservation(state="unknown", failure_reason=SUPERSEDED if read.superseded else None)


def _journal_of_binding(binding: dict):
    from app.platform.work_node_evidence import _bound_journal

    return _bound_journal(binding)


def _org_of(binding: dict):
    return binding.get("organization_id")


def settlement_binding(node, instance) -> dict:
    """The binding a settled VM would have, exactly as its bind records it: the row's recorded launch with the
    VM's own name, zone and ID and the settled answers (``settled_answers``) recorded with it."""
    from types import SimpleNamespace

    from app.platform.work_node_inventory import binding_of

    settled = settled_answers(node, instance)
    answers = settled[0] if settled is not None else None
    metadata = node.provider_metadata
    if settled is not None and isinstance(metadata, dict) and isinstance(metadata.get("launch_journal"), dict):
        preview = {**metadata["launch_journal"], "requests": settled[0]}
        if settled[1] is not None:
            preview["answer"] = settled[1]
        metadata = {**metadata, "launch_journal": preview}
    row = SimpleNamespace(
        id=node.id,
        user_id=getattr(node, "user_id", None),
        organization_id=getattr(node, "organization_id", None),
        gce_instance_name=instance.name,
        gce_zone=instance.zone or node.gce_zone,
        # Where the launch recorded it was sent (its target's project or account), when the row has none yet.
        gce_project_id=node.gce_project_id or _recorded_location(node),
        provider_instance_id=str(instance.provider_instance_id or "") or None,
        launch_attempt_id=node.launch_attempt_id,
        sync_route=getattr(node, "sync_route", None),
        provider_metadata=metadata,
    )
    binding = binding_of(row)
    return binding if answers is not None else {**binding, "conflict": binding.get("conflict") or "requests"}


def _removal_binding(node, instance) -> dict:
    """The launch's recorded deployment and ownership with a removed VM's identity: what an observation of that VM is
    judged against (``target_mismatch``: account, owner, session, attempt, zone). Not a bind preview: a VM proven
    deleted records no answer, so only unreadable launch evidence makes it unusable."""
    from types import SimpleNamespace

    from app.platform.work_node_inventory import binding_of

    row = SimpleNamespace(
        id=node.id,
        user_id=getattr(node, "user_id", None),
        organization_id=getattr(node, "organization_id", None),
        gce_instance_name=instance.name,
        gce_zone=instance.zone or node.gce_zone,
        gce_project_id=node.gce_project_id or _recorded_location(node),
        provider_instance_id=str(instance.provider_instance_id or "") or None,
        launch_attempt_id=node.launch_attempt_id,
        sync_route=getattr(node, "sync_route", None),
        provider_metadata=node.provider_metadata,
    )
    binding = binding_of(row)
    if binding.get("conflict") == "journal":
        return binding
    return {k: v for k, v in binding.items() if k != "conflict"}


def _recorded_location(node) -> str | None:
    from app.platform.work_node_inventory import binding_of

    return binding_of(node).get("recorded_location") or None


async def _removal_proven(adapter, node, facts, ids, read=None) -> bool:
    """Every VM a removal names is proven gone and this launch's by the same judgment a bound VM's release uses
    (``proves_released`` on an observation through the binding it would have had: identity, account, owner and
    deployment where the provider can still read it, authoritative absence where it cannot)."""
    from app.platform.work_node_inventory import ManagedInstance, proves_released

    by_id = {f.id: f for f in facts.instances}
    for iid in sorted(ids):
        fact = by_id.get(iid)
        if fact is None:
            return False
        instance = ManagedInstance(
            name=fact.name or iid, session_id=fact.session_id, zone=fact.zone, provider_instance_id=iid
        )

        async def report(seen: str, iid=iid, key=fact.request_key) -> None:
            if read is not None and key and seen and seen != iid:
                await read.keep({(key, seen)})  # met inside the removal lookup: persisted before it goes on

        observation = await adapter.observe_instance(_removal_binding(node, instance), report=report)
        if read is not None:
            # Part of the settlement read: another identity it reports is persisted under the same protection.
            await read.keep_observation(observation, expected=iid, request_key=fact.request_key)
        if not proves_released(observation):
            return False
    return True


async def _verification(adapter, node, instance, read=None, request_key: str | None = None):
    """The verification read of the VM a verdict authorized (an observation through the binding it would record),
    or None when there is nothing to observe. Its deletion facts and any other identity it reports are judged by the
    caller with the same rules as every other observation."""
    if not instance.provider_instance_id:
        return None
    binding = settlement_binding(node, instance)
    if binding.get("conflict"):
        return None
    expected = str(instance.provider_instance_id)

    async def report(seen: str) -> None:
        # Another VM the verification lookup meets is persisted before the rest of that lookup runs.
        if read is not None and request_key and seen and seen != expected:
            await read.keep({(request_key, seen)})

    return await adapter.observe_instance(binding, report=report)


async def complete_partial_binding(
    adapter, session_factory, node, *, timeout: float | None = None, unclaimed: bool = False
) -> dict | None:
    """Complete a binding recorded without its immutable ID from this launch's correlated settlement (the
    same name, this attempt's labels): the complete binding this settlement recorded, or None (nothing is
    acted on before that). Callers hold the launch's in-flight read (a discovery round, or
    ``coordinated_settlement``)."""
    if node.provider_instance_id or not node.gce_instance_name:
        return None
    # The same settlement, evidence persistence and removal handling as every other recovery path.
    outcome = await settled_outcome(adapter, node, timeout=timeout, persist=True)
    if outcome.state == "removed" and outcome.instance is not None:
        if outcome.instance.name != node.gce_instance_name:
            return None
        written = await bind_found(
            session_factory, node, outcome.instance, removed=outcome.removed, unclaimed=unclaimed
        )
        return {"removed": True} if written else None
    instance = outcome.instance if outcome.state == "created" else None
    if instance is None or instance.name != node.gce_instance_name or not instance.provider_instance_id:
        return None
    if instance.launch_attempt_id not in (None, node.launch_attempt_id):
        return None
    # Every fact the settlement reports must agree with what the row recorded: session and zone too.
    if instance.session_id not in (None, str(node.id)):
        return None
    if node.gce_zone and instance.zone and instance.zone != node.gce_zone:
        return None
    return await records.complete_binding(
        session_factory,
        node_id=node.id,
        org_id=node.organization_id,
        attempt_id=node.launch_attempt_id,
        instance_name=instance.name,
        provider_instance_id=str(instance.provider_instance_id),
        expected=_settled_on(node),
        unclaimed=unclaimed,  # background discovery: never on a node a Stop owns
    )


class NothingMade(str):
    """A settlement's ``"none"`` (the launch made nothing), carrying the exact evidence (``binding_doc``) it was decided
    on: valid only while the row still records exactly that (a later identity voids it)."""

    evidence: dict

    def __new__(cls, evidence: dict) -> "NothingMade":
        verdict = super().__new__(cls, "none")
        verdict.evidence = evidence
        return verdict


async def settle_unbound(adapter, session_factory, node, *, timeout: float | None = None) -> str | dict | NothingMade:
    """Settle an unbound launch for a Stop: ``NothingMade`` (with the evidence it was decided on), the complete binding
    this settlement recorded (the settled VM, through ``bind_found``; a removed VM is bound the same way, so the
    release records its proof and the save it leaves owed), ``"removed"``, or ``"unknown"`` (including a settled VM
    that conflicts with the row)."""
    from app.platform.work_node_journal import read_journal

    outcome = await settled_outcome(adapter, node, timeout=timeout, persist=True)
    if outcome.state == "none":
        return NothingMade(_settled_on(node))  # the row as this settlement read and wrote it
    if outcome.state == "removed" and outcome.instance is not None:
        # Recorded as a removal (never a binding): the Stop records its release accounting, nothing is deleted.
        if await bind_found(session_factory, node, outcome.instance, removed=outcome.removed):
            return "removed"
        return "unknown"
    if outcome.state == "created" and outcome.instance is not None:
        bound = await bind_found(session_factory, node, outcome.instance, journal=read_journal(node.provider_metadata))
        if bound:
            return bound
    return "unknown"


def _contract_conflict(node) -> str | None:
    """Why the row's recorded launch evidence cannot be decided on (the one binding owner's ``conflict``: its
    reservation, project, Region or requests disagree): such a launch never settles to anything, "no VM"
    included, so its key is never discarded and nothing is bound or failed on it as though it were settled."""
    from app.platform.work_node_inventory import binding_of

    conflict = binding_of(node).get("conflict")
    if conflict:
        logger.warning(
            "Work node %s: its recorded launch evidence conflicts (%s); it stays unresolved", node.id, conflict
        )
    return conflict


async def _advance_unbound(adapter, session_factory, node, journal) -> None:
    if journal.removal is not None:
        # A recorded removal is terminal (I3, I6): a starting launch is failed as removed from any intermediate
        # state (whatever discovery recorded before an interruption), and nothing else is ever done for it here.
        await _fail_removed(session_factory, node)
        return
    if sender_may_still_run(node, journal):
        return  # the sender may still be talking to the provider
    # Conflicting evidence is unresolved: nothing is settled, discovered or bound on it, and the launch fails
    # only as unresolved once its readiness window ends (its key kept).
    conflict = _contract_conflict(node)
    from app.platform.work_node_evidence import evidence_complete

    if not conflict and not journal.outstanding and evidence_complete(journal):
        await _settle_without_vm(session_factory, node, journal)
        return
    now = _now()
    if node.status == "starting" and now >= launch_readiness_deadline(journal, node.created_at):
        await _fail(
            session_factory,
            node.id,
            node.organization_id,
            node.launch_attempt_id,
            FAILURE_REASON_UNKNOWN,
            UNRESOLVED_MESSAGE,
            binding=binding_of(node),  # only on the evidence this decision read
        )
        logger.warning("Work node %s: launch unresolved past its readiness window; possible charges", node.id)
    if not conflict:
        await _discovery_round(adapter, session_factory, node, journal, now)


async def bind_found(
    session_factory, node, instance, *, journal=None, unclaimed: bool = False, removed: frozenset[str] = frozenset()
) -> dict | None:
    """Apply a settled outcome to the row: bind ``instance`` (a ManagedInstance the provider correlated with this
    launch), the one binding owner for discovery and for a Stop that finds an unrecorded launch's VM; or, with
    ``removed`` (every ID proven deleted), record the removal, which is never a binding.

    Only this launch attempt's VM, only while the row has no binding, through the
    guarded write (never an ORM assignment). The complete binding this call recorded, or None.
    """
    if removed:
        return await _record_removal(session_factory, node, instance, removed, unclaimed=unclaimed)
    if _journal_removal(node) is not None:
        logger.warning("Work node %s: its launch recorded a removal; nothing is bound", node.id)
        return None  # a recorded removal is terminal for authority (I3)
    # An instance correlated through this launch's own recorded requests (``journal``) may lack the label;
    # one found by listing must carry this launch's.
    labelled = instance.launch_attempt_id == node.launch_attempt_id
    if not (labelled or (journal is not None and instance.launch_attempt_id is None)) or not instance.zone:
        return None
    if instance.session_id not in (None, str(node.id)):
        return None
    location = node.gce_project_id or _recorded_location(node)  # one owner, both journal versions
    settled = settled_answers(node, instance)
    if settled is None:
        logger.warning("Work node %s: the settled VM matches no one correlated request; not bound", node.id)
        return None
    answers, answer = settled
    return await records.bind_instance(
        session_factory,
        node_id=node.id,
        org_id=node.organization_id,
        attempt_id=node.launch_attempt_id,
        instance_name=instance.name,
        zone=instance.zone,
        location=location,
        provider_instance_id=instance.provider_instance_id,
        expected=_settled_on(node),
        settled_requests=answers,
        answer=answer,
        unclaimed=unclaimed,  # from background discovery: never on a node a Stop owns
    )


async def _record_removal(session_factory, node, instance, removed: frozenset[str], *, unclaimed: bool):
    """Record the provider's proof that every VM this launch named was made and then deleted: a durable removal on
    the journal, written only while the row's evidence is still what the settlement read and the row is unbound.
    A recorded removal grows to a proven superset (a VM found later and proven deleted too), never shrinks.
    The removal record it wrote, or None."""
    from app.platform.work_node_evidence import Removal

    zone = str(instance.zone or "").rsplit("/", 1)[-1]

    def change(journal):
        existing = journal.removal
        if existing is not None:
            if set(existing.ids) == set(removed):
                return journal
            if not set(existing.ids) < set(removed):
                return None  # a removal only ever grows: a narrower or different proof is never written over one
        record = Removal(
            ids=tuple(sorted(removed)),
            instance_name=(existing.instance_name if existing is not None else None) or str(instance.name or ""),
            zone=(existing.zone if existing is not None else None) or str(instance.zone or ""),
            proven_at=_now().isoformat(),
            operation=(existing.operation if existing is not None else None) or instance.answered_by or None,
        )
        updated = journal
        for request in journal.requests:
            if request.state == "refused" or str(request.zone or "").rsplit("/", 1)[-1] != zone:
                continue
            # Every ID the removal names is this request's evidence first (I1), and the operation that proved it
            # is recorded as its reference when the reply lost it, so the removal validates against the launch.
            ids = tuple(i for i in sorted(removed) if i not in request.named_ids)
            merged = _merged(request, replace(request, instance_id=None, reported_ids=ids)) if ids else request
            if instance.answered_by and not merged.operation:
                merged = replace(merged, operation=instance.answered_by)
            updated = updated.with_request(merged)
        from app.platform.work_node_journal import JournalError, validate_removal

        try:
            # The record is validated by the same reader every consumer trusts, before it is written: one that its
            # own reader would reject is never persisted.
            validate_removal(record.to_dict(), updated.requests)
        except JournalError as exc:
            logger.warning("Work node %s: the removal would not validate (%s); not recorded", node.id, exc)
            return None
        return replace(updated, removal=record)

    written = await records.update_journal(
        session_factory,
        node_id=node.id,
        org_id=node.organization_id,
        attempt_id=node.launch_attempt_id,
        change=change,
        expected=_settled_on(node),
        unclaimed=unclaimed,
    )
    return written.removal if written is not None else None


def _journal_removal(node):
    from app.platform.work_node_journal import JournalError, read_journal

    try:
        journal = read_journal(node.provider_metadata)
    except JournalError:
        return None
    return journal.removal if journal is not None else None


def settled_answers(node, instance) -> tuple[list, dict | None] | None:
    """The request list a settlement concluded, recorded with its binding: the one request the settled VM answers
    (the only one outstanding, else the only outstanding one in the VM's zone) becomes ``created`` with the VM's
    immutable ID, and every other outstanding request, which the provider's settlement proved made nothing,
    ``refused``. Returns (the request list, the answer the bind records: None for a legacy journal), or None
    when no single request is correlated with this launch (``request_correlated``, the same decision every
    later authorization makes) or it recorded another immutable ID."""
    from dataclasses import replace

    from app.platform.work_node_inventory import answer_verified, request_correlated
    from app.platform.work_node_journal import SETTLED_CREATED, JournalError, read_journal

    try:
        journal = read_journal(node.provider_metadata)
    except JournalError:
        return None
    if journal is None:
        return None
    iid = str(instance.provider_instance_id or "") or None
    outstanding = [r for r in journal.requests if r.state != "refused"]
    created = [r for r in outstanding if r.state == "created"]
    chosen = created or outstanding
    if len(chosen) > 1:
        zone = str(instance.zone or "").rstrip("/").rsplit("/", 1)[-1]
        chosen = [r for r in chosen if r.zone and str(r.zone).rsplit("/", 1)[-1] == zone]
    if len(chosen) != 1 or (len(created) > 1):
        return None
    (answer,) = chosen
    if answer.instance_id and iid and answer.instance_id != iid:
        return None
    if any(r is not answer and r.instance_id for r in outstanding):
        return None  # another request reported its own VM: never settled away as having made none
    if answer.conflicting:
        return None  # its evidence names more than one VM (or contradicts itself): never bound
    if journal.version != 1 and not answer_verified(instance, answer, journal.target):
        return None  # the provider does not tie this VM to the request: the same rule as the initial reply
    field = (journal.target or {}).get("answered_by_field") if journal.version != 1 else None
    now = _now().isoformat()
    settled = []
    recorded_answer = None
    for request in journal.requests:
        if request is answer:
            if field and getattr(request, field, None) is None and getattr(instance, "answered_by", None):
                request = replace(request, **{field: instance.answered_by})  # the provider's own answer for it
            request = replace(
                request,
                state="created",
                instance_id=request.instance_id or iid,
                answered_at=request.answered_at or now,
                # Created by this settlement (its reply was lost): marked so, never mistaken for a reply's answer.
                reason=request.reason if request.state == "created" else SETTLED_CREATED,
            )
            if journal.version != 1 and not request_correlated(
                request, attempt_id=node.launch_attempt_id, target=journal.target
            ):
                return None
            recorded_answer = request.to_dict() if journal.version != 1 else None
        elif request.state != "refused":
            request = replace(request, state="refused", reason=SETTLED_NONE, answered_at=now)
        settled.append(request.to_dict())
    return settled, recorded_answer


# The reason recorded on a request the provider's settlement proved made no VM (another request made it).
SETTLED_NONE = "settled_none"


def _settled_on(node) -> dict:
    """The complete binding a settlement read was decided on (the row as read before it): a write that
    records the settled VM changes nothing once any of it changed meanwhile."""
    from app.platform.work_node_inventory import binding_of

    return records.binding_doc(binding_of(node))


def read_marker_lifetime(budget: float) -> timedelta:
    """How long a claimed read holds off every other one: its own budget plus a margin for the writes after
    it. The one rule for discovery rounds and Stop or key-replacement reads alike."""
    return timedelta(seconds=max(0.0, budget) + READ_MARKER_MARGIN)


async def _claim_read(session_factory, node, now: datetime, *, budget: float) -> str | None:
    import uuid

    token = uuid.uuid4().hex
    claimed = await records.claim_settlement_marker(
        session_factory,
        node_id=node.id,
        org_id=node.organization_id,
        token=token,
        now=now,
        until=now + read_marker_lifetime(budget),
    )
    return token if claimed else None


async def coordinated_settlement(session_factory, node, settle, *, budget: float) -> object:
    """Run one settlement read (``settle(timeout)``) as the launch's one in-flight read, within ``budget``
    seconds (the marker lasts as long: ``read_marker_lifetime``): None when another read is in flight or no
    budget remains (unresolved). Never writes the launch journal."""
    if budget <= 0:
        return None
    token = await _claim_read(session_factory, node, _now(), budget=budget)
    if token is None:
        return None
    try:
        return await asyncio.wait_for(settle(budget), timeout=budget)
    except TimeoutError:
        return None
    finally:
        await _release_round(session_factory, node, token)


async def _claim_discovery_round(session_factory, node, journal, now: datetime) -> str | None:
    """Claim this minute's bounded discovery round (one provider read per round, at most
    ``DISCOVERY_MAX_ROUNDS`` within ``DISCOVERY_WINDOW``): the round's token, or None. The read itself is the
    launch's one in-flight read (``_claim_read``), whoever runs it."""
    from app.platform.work_node_journal import Discovery

    discovery = journal.discovery
    if discovery.ended:
        return None
    reserved = parse_time(journal.reserved_at) or node.created_at or now
    cutoff = parse_time(discovery.cutoff) or reserved + DISCOVERY_WINDOW
    due = parse_time(discovery.next_check)
    if due is not None and now < due:
        return None
    if now >= cutoff or discovery.rounds >= DISCOVERY_MAX_ROUNDS:
        await _end_discovery(session_factory, node, "exhausted")
        logger.warning("Work node %s: discovery ended without proof; outstanding work kept for the operator", node.id)
        return None
    token = await _claim_read(session_factory, node, now, budget=SETTLE_READ_TIMEOUT)
    if token is None:
        return None  # another read is in flight

    # Persist the round (count and next check) before reading, so a restart never repeats or resets it.
    # Decided against the locked journal: a round another worker claimed (or ended) since it was read here is
    # never claimed again, so each round reads the provider at most once.
    def claim(j):
        current = j.discovery
        if current.ended or current.rounds != discovery.rounds or current.next_check != discovery.next_check:
            return None
        if current.rounds >= DISCOVERY_MAX_ROUNDS or now >= cutoff:
            return None
        return replace(
            j,
            discovery=Discovery(
                cutoff=cutoff.isoformat(),
                rounds=current.rounds + 1,
                next_check=(now + DISCOVERY_INTERVAL).isoformat(),
                ended=None,
            ),
        )

    claimed = await records.update_journal(
        session_factory,
        node_id=node.id,
        org_id=node.organization_id,
        attempt_id=node.launch_attempt_id,
        change=claim,
        # Only on the evidence this round was decided on: a launch that bound (or whose evidence changed) since
        # it was read is never given a round, so a stale heartbeat never works on it; never while a Stop owns it.
        expected=_settled_on(node),
        unclaimed=True,
    )
    if claimed is None:
        await _release_round(session_factory, node, token)
        return None
    return token


async def _holds_round(session_factory, node, token: str) -> bool:
    """Whether ``token``'s read is still the one in flight, inside its time (read fresh)."""
    return await records.holds_settlement_marker(
        session_factory, node_id=node.id, org_id=node.organization_id, token=token, now=_now()
    )


async def _release_round(session_factory, node, token: str) -> None:
    """End ``token``'s in-flight marker (only its own)."""
    await records.release_settlement_marker(session_factory, node_id=node.id, org_id=node.organization_id, token=token)


async def _discovery_round(adapter, session_factory, node, journal, now: datetime) -> None:
    token = await _claim_discovery_round(session_factory, node, journal, now)
    if token is None:
        return
    try:
        await _run_round(adapter, session_factory, node, journal, now, token)
    finally:
        await _release_round(session_factory, node, token)


async def _claimed_row(session_factory, node):
    """The row as it stands once a round is claimed (the claim itself changed its journal): a settlement is
    decided on, and its writes guarded by, exactly this evidence."""
    async with session_factory() as db:
        fresh = await db.get(type(node), node.id)
    return fresh if fresh is not None else node


async def _run_round(adapter, session_factory, node, journal, now: datetime, token: str) -> None:
    node = await _claimed_row(session_factory, node)
    removal = journal.removal
    if removal is not None:
        # Already proven removed (a round interrupted after recording it): failed as removed, nothing else.
        await _fail_removed(session_factory, node)
        return
    outcome = await settled_outcome(adapter, node, persist=True)  # the one settlement entry point, bounded
    if not await _holds_round(session_factory, node, token):
        return  # its time passed: another round may have claimed and acted since; nothing is applied
    if outcome.state == "created" and outcome.instance is not None:
        bound = await bind_found(session_factory, node, outcome.instance, journal=journal, unclaimed=True)
        if not bound:
            return  # another launch's VM, or the row was bound meanwhile: never bound here
        claimed = None
        if node.status == "starting":
            # Discovery's end and the readiness claim in one guarded write on the binding it just recorded.
            claimed = await claim_readiness(
                session_factory,
                node_id=node.id,
                org_id=node.organization_id,
                attempt_id=node.launch_attempt_id,
                created_at=node.created_at,
                seen=journal.readiness_runner,
                expected=bound,
                ended=f"{_now().isoformat()} created",
            )
        if claimed is None:
            if node.status != "starting":
                await _end_discovery(session_factory, node, "created")
            # A starting node whose claim was lost belongs to the claimant that won it: nothing more is written here
            # (any journal write would change the binding the winner's observer is guarded on).
            return
        from app.services.work_node_service import launch_runner

        deadline, binding = claimed
        # The launch's original window: past it, the observer fails the launch at its first poll.
        start_readiness(
            adapter,
            session_factory,
            node_id=node.id,
            org_id=node.organization_id,
            attempt_id=node.launch_attempt_id,
            binding=binding,
            deadline=deadline,
            ssh_username=await _ssh_username(session_factory, node.user_id),
            allocation=(node.provider_metadata or {}).get("allocation"),
            expected_image=expected_image_of(journal),
            observer=launch_runner(),  # the identity just committed
        )
        return
    if outcome.state == "removed" and outcome.instance is not None:
        # The VM was made and then deleted outside bioAF: recorded as a removal (never a binding, so nothing can
        # observe, publish or delete it) and failed as removed, never as "nothing was created".
        if not await bind_found(
            session_factory, node, outcome.instance, journal=journal, unclaimed=True, removed=outcome.removed
        ):
            return
        # Failed before discovery's bookkeeping ends, so a restart after any of these writes converges (I6).
        await _fail_removed(session_factory, node)
        await _end_discovery(session_factory, node, "removed")
        return
    if outcome.state == "none":
        # Applied as strictly as a binding: only while the row's complete evidence is still exactly what the
        # settlement read (a created answer or immutable ID recorded meanwhile leaves it unresolved).
        settled_on = _settled_on(node)
        if node.status == "starting":
            if (
                await _fail(
                    session_factory,
                    node.id,
                    node.organization_id,
                    node.launch_attempt_id,
                    FAILURE_REASON_UNKNOWN,
                    NOTHING_CREATED_MESSAGE,
                    binding=binding_of(node),  # ``transition`` fingerprints it: the same evidence as ``settled_on``
                )
                != "failed"
            ):
                return
        await _end_discovery(session_factory, node, "none", expected=settled_on)


async def _fail_removed(session_factory, node) -> None:
    """Fail a starting launch whose VMs were all proven deleted outside bioAF, on the row as it stands."""
    if node.status != "starting":
        return
    decided_on = await current_binding(session_factory, node.id, node.organization_id)
    if decided_on is None or decided_on.get("provider_instance_id"):
        return  # unbound or bound by name alone (an earlier release's): the same terminal transition
    await _fail(
        session_factory,
        node.id,
        node.organization_id,
        node.launch_attempt_id,
        FAILURE_REASON_UNKNOWN,
        REMOVED_MESSAGE,
        binding=decided_on,
    )


async def _end_discovery(session_factory, node, why: str, *, expected: dict | None = None) -> None:
    stamp = f"{_now().isoformat()} {why}"
    await records.update_journal(
        session_factory,
        node_id=node.id,
        org_id=node.organization_id,
        attempt_id=node.launch_attempt_id,
        change=lambda j: replace(j, discovery=replace(j.discovery, ended=j.discovery.ended or stamp)),
        expected=expected,
        unclaimed=True,  # discovery's bookkeeping never changes a node a Stop owns
    )


async def _ssh_username(session_factory, user_id: int) -> str:
    from app.services.session_credential_service import SessionCredentialService

    async with session_factory() as db:
        cred = await SessionCredentialService.get_by_user_id(db, user_id)
        return getattr(cred, "username", "") or ""
