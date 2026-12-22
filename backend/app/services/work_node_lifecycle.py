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
import logging
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone

from app.adapters.failure_classification import FAILURE_REASON_QUOTA_EXCEEDED, FAILURE_REASON_UNKNOWN
from app.exceptions import ValidationError
from app.platform.work_node_inventory import LaunchTarget, ManagedInstance, Placement, RequestOutcome
from app.platform.work_node_journal import REFUSAL_CAPACITY, REFUSAL_QUOTA, LaunchRequest, parse_time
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


def candidate_key(attempt_id: str, index: int) -> str:
    """The idempotency identity of one candidate request (EC2 ClientToken: at most 64 characters)."""
    return f"{attempt_id}-{index}"


async def place(
    adapter,
    session_factory,
    *,
    node_id: int,
    org_id: int,
    attempt_id: str,
    vm_spec: dict,
    target: LaunchTarget,
) -> Placed:
    """Send one candidate request at a time, in order, and decide from each reply (the one loop)."""
    candidates = list(target.placements)
    offered = await adapter.offered_zones(vm_spec, target)
    if offered is not None:
        candidates = [p for p in candidates if p.zone is None or p.zone in offered]
    if not candidates:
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
            sent_at=_now().isoformat(),
        )
        if not await records.open_request(
            session_factory, node_id=node_id, org_id=org_id, attempt_id=attempt_id, entry=entry
        ):
            return Placed("stopped", sent=sent)
        sent += 1
        try:
            outcome = await adapter.send_request(vm_spec, placement, idempotency=idempotency)
        except ValidationError as exc:
            # Refused before anything was sent (configuration, unverified image): nothing can exist.
            logger.warning("Work node %s request %s not sent: %s", node_id, key, exc)
            outcome = RequestOutcome("refused", reason="invalid_configuration", detail="not_sent")
        except Exception as exc:
            # A failure the adapter did not classify is no proof either way: the request stays outstanding.
            logger.warning("Work node %s request %s raised %s; kept unresolved", node_id, key, type(exc).__name__)
            outcome = RequestOutcome("uncertain", detail=type(exc).__name__)
        await _record_answer(session_factory, node_id, org_id, attempt_id, key, outcome)
        if outcome.kind == "created" and outcome.instance is not None:
            return Placed("created", instance=outcome.instance, sent=sent, local=outcome.detail == "local")
        if outcome.kind == "refused" and outcome.reason == REFUSAL_CAPACITY:
            logger.info("Work node %s: no capacity in %s, trying the next zone", node_id, key)
            continue
        if outcome.kind == "refused":
            return Placed("refused", reason=outcome.reason, sent=sent)
        return Placed("uncertain", sent=sent)
    return Placed("exhausted", sent=sent)


async def _record_answer(session_factory, node_id, org_id, attempt_id, key, outcome: RequestOutcome) -> None:
    if outcome.kind == "uncertain":
        return  # stays "requested"
    answer = LaunchRequest(
        key=key,
        state="created" if outcome.kind == "created" else "refused",
        reason=outcome.reason,
        operation=outcome.operation,
        instance_id=(outcome.instance.provider_instance_id or outcome.instance.name) if outcome.instance else None,
        answered_at=_now().isoformat(),
    )
    await records.update_journal(
        session_factory,
        node_id=node_id,
        org_id=org_id,
        attempt_id=attempt_id,
        change=lambda journal: journal.with_request(answer),
    )


def failure_for(placed: Placed, *, machine_type: str, region: str) -> tuple[str, str] | None:
    """The (failure_reason, message) a finished placement records, or None when the node is not failed."""
    if placed.kind == "exhausted":
        return (
            FAILURE_REASON_RESOURCE_EXHAUSTED,
            f"No {machine_type} capacity is available in any {region} zone right now. "
            "Try again later or choose a different machine type.",
        )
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


def mismatch(observed_type: str | None, allocation: dict | None, observed_gpus: int | None = None) -> bool:
    """True when what the provider reports differs from the machine the launch requested."""
    if not allocation:
        return False
    if observed_type and allocation.get("native_type") and observed_type != allocation["native_type"]:
        return True
    if observed_gpus is not None and observed_gpus != int(allocation.get("gpu_count") or 0):
        # GCE reports attached accelerators; EC2's ship with the type (compared above), so it reports none.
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
) -> str:
    """Poll the bound instance until it is ready, fails or the deadline passes; record the result once.

    Returns the status it recorded (or ``"superseded"`` when the node had already moved on). Only the
    running plus external-address criterion publishes ``running`` and the SSH URL. An expired poll or a
    failed start never proves the VM is free: the node keeps its credentials.
    """
    last_state: str | None = None
    while True:
        observation = await adapter.observe_instance(binding)
        if observation.state != "unknown":
            last_state = observation.state
        if observation.state not in ("unknown", "absent") and not observation.identity_matches:
            logger.warning("Work node %s: the instance under its binding is not this launch's", node_id)
            return await _fail(session_factory, node_id, org_id, attempt_id, *_MISMATCH)
        if observation.state == "running" and observation.external_address:
            if mismatch(observation.native_type, allocation, observation.gpu_count):
                logger.warning("Work node %s: the VM's machine differs from the requested one", node_id)
                return await _fail(session_factory, node_id, org_id, attempt_id, *_MISMATCH)
            user = f"{ssh_username}@" if ssh_username else ""
            changed = await records.transition(
                session_factory,
                node_id=node_id,
                org_id=org_id,
                attempt_id=attempt_id,
                from_statuses=("starting",),
                to="running",
                access_url=f"ssh://{user}{observation.external_address}:22",
            )
            return "running" if changed else "superseded"
        if observation.state in ("stopped", "terminated"):
            reason, message = await adapter.readiness_failure(binding, last_state)
            return await _fail(session_factory, node_id, org_id, attempt_id, reason, message)
        if _now() >= deadline:
            reason, message = await adapter.readiness_failure(binding, last_state)
            return await _fail(session_factory, node_id, org_id, attempt_id, reason, message)
        await asyncio.sleep(READINESS_INTERVAL)


_MISMATCH = (
    FAILURE_REASON_UNKNOWN,
    "This work node's VM does not match what was requested, so it was not made available. It may still incur "
    "charges: ask your administrator to check it.",
)


async def _fail(session_factory, node_id, org_id, attempt_id, reason, message) -> str:
    changed = await records.transition(
        session_factory,
        node_id=node_id,
        org_id=org_id,
        attempt_id=attempt_id,
        from_statuses=("starting",),
        to="failed",
        failure_reason=reason,
        failure_message=message,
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
):
    """Run ``observe_readiness`` as owned background work (the request returns at once)."""
    from app import runtime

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
        ),
        role="work-node-readiness",
    )


def journal_with_readiness(deadline: datetime, runner: dict):
    """A journal change recording the readiness deadline and the process observing it."""

    def change(journal):
        return replace(journal, readiness_deadline=deadline.isoformat(), readiness_runner=runner)

    return change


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
