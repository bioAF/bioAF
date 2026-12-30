"""Guarded persistence for Work Node session rows (step 11 addendum, rule 3 and rule 4).

Every write here is one short transaction that merges the owned field into the current row and
carries its own guard (Organization, session type and the expected launch attempt). No caller
replaces ``provider_metadata`` from a snapshot it read earlier: a heartbeat, a journal entry and an
SSH policy report can land in any order and all of them survive.
"""

from __future__ import annotations

import json
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import logging

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.platform.work_node_journal import JournalError, JOURNAL_KEY, LaunchJournal, LaunchRequest, read_journal

logger = logging.getLogger("bioaf.work_nodes.records")

_GUARD = "id = :id AND organization_id = :org AND session_type = 'ssh'"


async def merge_metadata(db: AsyncSession, *, node_id: int, org_id: int, key: str, value) -> bool:
    """Set one top-level ``provider_metadata`` key on the current row, keeping every other key.

    Runs in the caller's transaction (the caller commits). True when the row matched.
    """
    result = await db.execute(
        text(
            "UPDATE compute_sessions SET provider_metadata = "
            "COALESCE(provider_metadata, '{}'::jsonb) || jsonb_build_object(CAST(:key AS text), CAST(:value AS jsonb)) "
            f"WHERE {_GUARD}"
        ),
        {"key": key, "value": json.dumps(value), "id": node_id, "org": org_id},
    )
    return bool(result.rowcount)


async def claim_file_work(db: AsyncSession, *, node_id: int, org_id: int, pass_id: str, now, stale_before):
    """Claim the row's owed File work for one pass (``file_work.pass``): only while it is owed and no other
    pass holds a claim newer than ``stale_before``. Returns the File work document as stored at the claim (the
    pass works from exactly that, never an earlier read), or None. In the caller's transaction."""
    result = await db.execute(
        text(
            "UPDATE compute_sessions SET provider_metadata = jsonb_set(provider_metadata, '{file_work,pass}', "
            "jsonb_build_object('id', CAST(:pass AS text), 'at', CAST(:now AS text)), true) "
            f"WHERE {_GUARD} AND provider_metadata #>> '{{file_work,state}}' IN ('pending', 'cleanup', 'late') "
            "AND (provider_metadata #> '{file_work,pass}' IS NULL "
            "OR provider_metadata #> '{file_work,pass}' = 'null'::jsonb "
            "OR CAST(provider_metadata #>> '{file_work,pass,at}' AS timestamptz) < CAST(:stale AS timestamptz)) "
            "RETURNING provider_metadata -> 'file_work'"
        ),
        {"pass": pass_id, "now": now.isoformat(), "stale": stale_before, "id": node_id, "org": org_id},
    )
    row = result.first()
    return dict(row[0]) if row is not None and row[0] else None


async def holds_file_work(db: AsyncSession, *, node_id: int, org_id: int, pass_id: str, lock: bool = False) -> bool:
    """Whether ``pass_id`` still holds the row's File work (read in the caller's transaction). ``lock`` keeps
    the row locked until the caller commits, so no takeover can land between this proof and that commit."""
    result = await db.execute(
        text(
            f"SELECT 1 FROM compute_sessions WHERE {_GUARD} AND provider_metadata #>> '{{file_work,pass,id}}' = :pass"
            + (" FOR UPDATE" if lock else "")
        ),
        {"pass": pass_id, "id": node_id, "org": org_id},
    )
    return result.first() is not None


async def write_file_work(db: AsyncSession, *, node_id: int, org_id: int, pass_id: str, value: dict) -> bool:
    """Store the File work document only while ``pass_id`` still holds it (the caller commits)."""
    result = await db.execute(
        text(
            "UPDATE compute_sessions SET provider_metadata = "
            "jsonb_set(provider_metadata, '{file_work}', CAST(:value AS jsonb), true) "
            f"WHERE {_GUARD} AND provider_metadata #>> '{{file_work,pass,id}}' = :pass"
        ),
        {"value": json.dumps(value), "pass": pass_id, "id": node_id, "org": org_id},
    )
    return bool(result.rowcount)


# The one deadline of the Work Node operation this task serves (``until``, ``within``): the earliest that applies, None
# outside one. It is authoritative for everything the operation does: its provider calls (``bounded``), the effects it
# may still authorize (``expired``), and its database writes, whose row-lock waits end with it (``_bounded_execute``).
# Work the operation spawns (the runtime's owned writes) inherits it.
SETTLEMENT_DEADLINE: ContextVar[datetime | None] = ContextVar("work_node_operation_deadline", default=None)


def _clock() -> datetime:
    return datetime.now(timezone.utc)


@contextmanager
def until(at: datetime | None):
    """Run the operation in this context to ``at`` (None: no deadline of its own), keeping any earlier deadline it
    runs within."""
    if at is None:
        yield
        return
    current = SETTLEMENT_DEADLINE.get()
    token = SETTLEMENT_DEADLINE.set(at if current is None else min(current, at))
    try:
        yield
    finally:
        SETTLEMENT_DEADLINE.reset(token)


def within(seconds: float | None):
    """``until`` ``seconds`` from now."""
    return until(None if seconds is None else _clock() + timedelta(seconds=seconds))


def remaining() -> float | None:
    """Seconds left before the operation's deadline (at most 0 once it has passed); None without one."""
    deadline = SETTLEMENT_DEADLINE.get()
    return None if deadline is None else (deadline - _clock()).total_seconds()


def expired() -> bool:
    """Whether the operation's deadline has passed: no further effect is authorized."""
    left = remaining()
    return left is not None and left <= 0


def bounded(timeout: float) -> float:
    """``timeout`` capped by what remains of the operation's deadline; TimeoutError when nothing remains."""
    left = remaining()
    if left is None:
        return timeout
    if left <= 0:
        raise TimeoutError("the operation's deadline")
    return min(timeout, left)


async def _bounded_execute(db: AsyncSession, statement, params=None):
    """``db.execute`` whose row-lock wait ends with the operation's deadline (a transaction-local ``lock_timeout``
    from what remains, at least 1 ms): TimeoutError when the lock is not granted in time, so nothing waits past the
    deadline and every attempt shares the one budget."""
    left = remaining()
    if left is None:
        return await db.execute(statement, params)
    await db.execute(text(f"SET LOCAL lock_timeout = {max(1, int(left * 1000))}"))
    try:
        return await db.execute(statement, params)
    except DBAPIError as exc:
        if getattr(exc.orig, "sqlstate", None) == "55P03":  # lock_not_available
            raise TimeoutError("the operation's deadline passed waiting for the row") from exc
        raise


async def _locked_journal(
    db: AsyncSession,
    *,
    node_id: int,
    org_id: int,
    attempt_id: str,
    expected: dict | None = None,
    unclaimed=False,
    starting=False,
):
    """The row's status, stop claim and journal, locked for a read-merge-write; None when not this attempt (or,
    with ``expected``, when its complete binding is no longer exactly that one; with ``starting``, when the node
    is no longer starting). The wait for the row lock ends with the operation's deadline (``_bounded_execute``)."""
    row = (
        await _bounded_execute(
            db,
            text(
                f"SELECT status, stop_claimed_at, gce_instance_name, provider_metadata, {_LAUNCH_DOC} AS launch_doc "
                "FROM compute_sessions "
                f"WHERE {_GUARD} AND launch_attempt_id = :attempt AND {_BINDING_HELD}"
                + (f" AND {_UNCLAIMED}" if unclaimed else "")
                + (" AND status = 'starting'" if starting else "")
                + " FOR UPDATE"
            ),
            {"id": node_id, "org": org_id, "attempt": attempt_id, "binding": _doc(expected)},
        )
    ).first()
    return row


async def _store_journal(db: AsyncSession, *, node_id: int, org_id: int, journal: LaunchJournal) -> None:
    await db.execute(
        text(
            "UPDATE compute_sessions SET provider_metadata = "
            "COALESCE(provider_metadata, '{}'::jsonb) || jsonb_build_object(CAST(:key AS text), CAST(:doc AS jsonb)) "
            f"WHERE {_GUARD}"
        ),
        {"key": JOURNAL_KEY, "doc": json.dumps(journal.to_dict()), "id": node_id, "org": org_id},
    )


def launch_doc_of(node) -> dict:
    """The document ``_LAUNCH_DOC`` computes, from a row (``work_node_journal.launch_doc``): what a reservation
    records as its contract (``reservation``) and every send and bind of that launch then requires."""
    from app.platform.work_node_journal import launch_doc

    return launch_doc(node)


async def read_stop_state(session_factory, *, node_id: int, org_id: int) -> dict | None:
    """The Stop's durable state (``provider_metadata["stop"]``) as committed now; None when there is none."""
    async with session_factory() as db:
        row = (
            await db.execute(
                text(f"SELECT provider_metadata -> 'stop' AS stop FROM compute_sessions WHERE {_GUARD}"),
                {"id": node_id, "org": org_id},
            )
        ).first()
        return dict(row.stop) if row is not None and isinstance(row.stop, dict) else None


async def read_launch_doc(session_factory, *, node_id: int, org_id: int) -> dict | None:
    """The launch's complete recorded evidence (``_LAUNCH_DOC``) as it stands now: what a placement decides on,
    and every send and bind of that placement requires unchanged."""
    async with session_factory() as db:
        row = (
            await db.execute(
                text(f"SELECT {_LAUNCH_DOC} AS doc FROM compute_sessions WHERE {_GUARD}"),
                {"id": node_id, "org": org_id},
            )
        ).first()
        return dict(row.doc) if row is not None and row.doc is not None else None


async def open_request(
    session_factory,
    *,
    node_id: int,
    org_id: int,
    attempt_id: str,
    entry: LaunchRequest,
    expected_launch: dict | None = None,
) -> bool:
    """Record a request as ``requested`` before it is sent, only while this launch still owns the node.

    The launch owns it while the row is ``starting`` for this attempt with no Stop claimed and no VM
    bound. Returns False (nothing recorded, nothing may be sent) otherwise: a Stop that won, a
    replaced attempt or a bound VM ends sending.
    """
    async with session_factory() as db:
        row = await _locked_journal(db, node_id=node_id, org_id=org_id, attempt_id=attempt_id)
        if row is None or row.status != "starting" or row.stop_claimed_at is not None or row.gce_instance_name:
            await db.rollback()
            return False
        try:
            journal = read_journal(row.provider_metadata)
        except JournalError:
            journal = None
        if journal is None:
            await db.rollback()
            return False  # unreadable or missing launch evidence: nothing is ever sent on it
        if journal.version != 1 and journal.reservation != dict(row.launch_doc or {}):
            await db.rollback()
            logger.warning(
                "Work node %s: the row no longer matches its reservation; request %s not sent", node_id, entry.key
            )
            return False
        if expected_launch is not None and dict(row.launch_doc or {}) != expected_launch:
            await db.rollback()
            logger.warning(
                "Work node %s: the recorded launch evidence changed; request %s not sent", node_id, entry.key
            )
            return False
        if not may_send(journal, entry):
            await db.rollback()
            logger.warning("Work node %s: request %s refused by its launch journal; not sent", node_id, entry.key)
            return False
        await _store_journal(db, node_id=node_id, org_id=org_id, journal=journal.with_request(entry))
        await db.commit()
        return True


def may_send(journal: LaunchJournal, entry: LaunchRequest) -> bool:
    """The one send decision, made against the locked journal: a launch sends a new request only while every
    earlier request was answered with a capacity refusal (nothing was made, another zone may be tried), and
    never a candidate (or idempotency token) it already sent. An outstanding request, a created answer or
    any other refusal ends sending."""
    from app.platform.work_node_journal import REFUSAL_CAPACITY

    for request in journal.requests:
        if request.state != "refused" or request.reason != REFUSAL_CAPACITY:
            return False
        if request.key == entry.key or (entry.idempotency and request.idempotency == entry.idempotency):
            return False
    return True


async def update_journal(
    session_factory,
    *,
    node_id: int,
    org_id: int,
    attempt_id: str,
    change,
    expected: dict | None = None,
    unclaimed: bool = False,
    starting: bool = False,
) -> LaunchJournal | None:
    """Apply ``change(journal) -> journal`` to the current row's journal under the row lock (with ``expected``,
    only while the row's complete binding is still exactly that one: a settlement's result is applied only to
    the evidence it read).

    ``change`` decides against the locked journal: returning None writes nothing (the claim it guards was
    already taken, or no longer applies) and this returns None."""
    async with session_factory() as db:
        row = await _locked_journal(
            db,
            node_id=node_id,
            org_id=org_id,
            attempt_id=attempt_id,
            expected=expected,
            unclaimed=unclaimed,
            starting=starting,
        )
        if row is None:
            await db.rollback()
            return None
        try:
            journal = read_journal(row.provider_metadata)
        except JournalError:
            journal = None
        if journal is None:
            # Missing or unreadable launch evidence is never rebuilt from nothing: nothing is written.
            await db.rollback()
            return None
        updated = change(journal)
        if updated is None:
            await db.rollback()
            return None
        await _store_journal(db, node_id=node_id, org_id=org_id, journal=updated)
        await db.commit()
        return updated


async def set_open_read(
    session_factory,
    *,
    node_id: int,
    org_id: int,
    attempt_id: str,
    held: str | None,
    token: str | None,
    expected: dict | None = None,
) -> LaunchJournal | None:
    """Record (``token``) or clear (``token`` None) a launch read's marker, only while the journal's marker is exactly
    ``held`` (and, with ``expected``, while the row's complete binding is exactly that one). Written in place: the
    rest of the stored journal document is never rewritten by it, so a marker opened and cleared leaves the evidence
    exactly as it was stored. The journal as it now stands, or None."""
    async with session_factory() as db:
        row = await _locked_journal(db, node_id=node_id, org_id=org_id, attempt_id=attempt_id, expected=expected)
        if row is None or not isinstance((row.provider_metadata or {}).get(JOURNAL_KEY), dict):
            await db.rollback()
            return None
        doc = dict(row.provider_metadata[JOURNAL_KEY])
        if doc.get("open_read") != held:
            await db.rollback()
            return None
        if token is None:
            doc.pop("open_read", None)
        else:
            doc["open_read"] = token
        try:
            journal = read_journal({JOURNAL_KEY: doc})
        except JournalError:
            journal = None
        if journal is None:
            await db.rollback()
            return None
        await db.execute(
            text(
                "UPDATE compute_sessions SET provider_metadata = "
                "provider_metadata || jsonb_build_object(CAST(:key AS text), CAST(:doc AS jsonb)) "
                f"WHERE {_GUARD}"
            ),
            {"key": JOURNAL_KEY, "doc": json.dumps(doc), "id": node_id, "org": org_id},
        )
        await db.commit()
        return journal


async def bind_instance(
    session_factory,
    *,
    node_id: int,
    org_id: int,
    attempt_id: str,
    instance_name: str,
    zone: str | None,
    location: str | None,
    provider_instance_id: str | None,
    expected: dict | None = None,
    expected_launch: dict | None = None,
    request: dict | None = None,
    settled_requests: list | None = None,
    answer: dict | None = None,
    unclaimed: bool = False,
) -> dict | None:
    """Fill the row's missing VM binding from a correlated create, only while the row's binding is still
    ``expected`` (``binding_doc``) when given: the evidence the settlement read was decided on. Never overwrites a recorded binding:
    any identity already recorded (instance name, or an immutable ID recorded without one) must agree.
    ``request`` (``request_doc``): the created request the reply answered, required unchanged and in ``zone``.
    ``settled_requests``: the request list a settlement concluded (its correlated request ``created`` with this
    VM, every other one it proved made nothing ``refused``), recorded with the binding in the same statement;
    only with ``expected``, so it replaces exactly the list the settlement read.
    Returns the complete binding this write recorded (``_BINDING_DOC``, read in the same statement), or None
    when nothing was written: the exact binding a caller that settled it may then require unchanged.

    Independent of status: a late reply adds matching evidence (so a Stop can find the VM) without
    winning ownership or changing the node's state.
    """
    if settled_requests is not None and expected is None:
        raise ValueError("a settlement's requests are recorded only over the exact binding it read")
    journal_sql = "provider_metadata"
    if settled_requests is not None:
        journal_sql = f"jsonb_set({journal_sql}, '{{launch_journal,requests}}', CAST(:answers AS jsonb))"
    if answer is not None:
        # The created request as this bind read it: every later phase requires the journal to still carry it.
        journal_sql = f"jsonb_set({journal_sql}, '{{launch_journal,answer}}', CAST(:answer AS jsonb), true)"
    answers = f", provider_metadata = {journal_sql}" if journal_sql != "provider_metadata" else ""
    async with session_factory() as db:
        result = await db.execute(
            text(
                "UPDATE compute_sessions SET gce_instance_name = :name, gce_zone = :zone, "
                "gce_project_id = COALESCE(:location, gce_project_id), "
                f"provider_instance_id = COALESCE(:iid, provider_instance_id){answers} "
                f"WHERE {_GUARD} AND launch_attempt_id = :attempt AND gce_instance_name IS NULL "
                "AND (provider_instance_id IS NULL OR provider_instance_id = CAST(:iid AS text)) "
                f"AND {_BINDING_HELD} AND {_LAUNCH_HELD} AND {_RESERVATION_HELD} AND {_NO_CONTRADICTING_ID} "
                f"AND {_REQUEST_HELD}{' AND ' + _UNCLAIMED if unclaimed else ''} "
                # A recorded removal is terminal for authority: no binding is ever written over one.
                "AND provider_metadata #> '{launch_journal,removal}' IS NULL "
                f"RETURNING {_BINDING_DOC} AS doc"
            ),
            {
                "binding": _doc(expected),
                "launch": _doc(expected_launch),
                "request": _doc(request),
                "answers": json.dumps(settled_requests) if settled_requests is not None else None,
                "answer": json.dumps(answer) if answer is not None else None,
                "name": instance_name,
                "zone": zone,
                "location": location,
                "iid": provider_instance_id,
                "id": node_id,
                "org": org_id,
                "attempt": attempt_id,
            },
        )
        row = result.first()
        await db.commit()
        return dict(row.doc) if row is not None else None


async def complete_binding(
    session_factory,
    *,
    node_id: int,
    org_id: int,
    attempt_id: str,
    instance_name: str,
    provider_instance_id: str,
    expected: dict | None = None,
    unclaimed: bool = False,
) -> dict | None:
    """Fill the immutable ID of a binding recorded without one (its name was recorded, its ID could not be
    read), only for the same launch attempt and the same name, and only while no ID is recorded. Returns the
    complete binding recorded (``_BINDING_DOC``), or None when nothing was written."""
    async with session_factory() as db:
        result = await db.execute(
            text(
                "UPDATE compute_sessions SET provider_instance_id = :iid "
                f"WHERE {_GUARD} AND launch_attempt_id = :attempt AND gce_instance_name = :name "
                f"AND provider_instance_id IS NULL AND {_BINDING_HELD} AND {_RESERVATION_HELD} "
                + (f"AND {_UNCLAIMED} " if unclaimed else "")
                + "AND provider_metadata #> '{launch_journal,removal}' IS NULL "  # removal: never completed into a binding
                + f"RETURNING {_BINDING_DOC} AS doc"
            ),
            {
                "iid": provider_instance_id,
                "name": instance_name,
                "id": node_id,
                "org": org_id,
                "attempt": attempt_id,
                "binding": _doc(expected),
            },
        )
        row = result.first()
        await db.commit()
        return dict(row.doc) if row is not None else None


async def transition(
    session_factory,
    *,
    node_id: int,
    org_id: int,
    attempt_id: str,
    from_statuses: tuple[str, ...],
    to: str,
    access_url: str | None = None,
    failure_reason: str | None = None,
    failure_message: str | None = None,
    binding: dict,
    observer: dict | None = None,
) -> bool:
    """Move the node to ``to`` only from ``from_statuses``, for this attempt, with no Stop claimed, and (with
    ``binding``) only while the row still records exactly that VM: its name, zone and immutable ID.

    The one writer of launch-driven status changes (readiness, launch failure, discovery). A Stop that
    already claimed the node, or a node that moved on, is never changed: a late result never revives a
    stopped node or publishes access.
    """
    params: dict = {
        "to": to,
        "url": access_url,
        "id": node_id,
        "org": org_id,
        "attempt": attempt_id,
        "from_statuses": list(from_statuses),
    }
    sets = "status = :to, access_url = :url"
    # Mandatory: the complete recorded binding the deciding phase read (``_BINDING_DOC``: VM, project, attempt,
    # owner, route, journal evidence, allocation). A row rebound or re-evidenced since never gets the result.
    bound = f" AND {_BINDING_HELD}"
    params.update(binding=_doc(binding_doc(binding)))
    if observer is not None:
        # A readiness result is written only by the launch's recorded observer: one displaced since (taken over
        # after its stamp went stale) changes nothing, whatever it observed.
        bound += (
            " AND jsonb_typeof(provider_metadata #> '{launch_journal,readiness_runner}') = 'object' "
            "AND (provider_metadata #> '{launch_journal,readiness_runner}') - 'seen_at' = CAST(:observer AS jsonb)"
        )
        params.update(observer=json.dumps({k: v for k, v in observer.items() if k != "seen_at"}))
    # Access is published only while the row still matches the contract its reservation recorded.
    reserved = f" AND {_RESERVATION_HELD}" if to == "running" else ""
    if failure_reason is not None or failure_message is not None:
        sets += ", failure_reason = :reason, failure_message = :msg"
        params.update(reason=failure_reason, msg=failure_message)
    async with session_factory() as db:
        result = await db.execute(
            text(
                f"UPDATE compute_sessions SET {sets} WHERE {_GUARD} "
                "AND launch_attempt_id IS NOT DISTINCT FROM CAST(:attempt AS text) "
                f"AND status = ANY(:from_statuses) AND stop_claimed_at IS NULL{bound}{reserved}"
            ),
            params,
        )
        await db.commit()
        return bool(result.rowcount)


# -- Stop claim (step 11, stage 6) ----------------------------------------------------------------------
#
# ``stop_claimed_at`` is the claim's generation: the claimant knows the exact value it wrote, renews it only
# while it still holds it, and every Stop write compares it, so a displaced or expired worker changes nothing.


# The readiness bookkeeping a launch journal carries (when the readiness window ends, which process observes it,
# and its liveness stamp): records of who is watching, never evidence about the launch or its VM. Discovery stays
# evidence (its rounds are what a settlement is decided on); a stale round never writes it (its claim is guarded
# by the evidence it read).
_READINESS_BOOKKEEPING = ("readiness_deadline", "readiness_runner")
# The launch journal's complete evidence: the whole recorded document (target, requests, version, sender,
# reservation and its time, discovery), less only its readiness bookkeeping; a journal that is not a document
# is compared exactly as stored.
_JOURNAL_EVIDENCE = (
    "(CASE WHEN jsonb_typeof(provider_metadata -> 'launch_journal') = 'object' THEN (provider_metadata -> 'launch_journal') "
    + "".join(f"- '{k}' " for k in _READINESS_BOOKKEEPING)
    + "ELSE provider_metadata -> 'launch_journal' END)"
)
# The complete recorded binding of a row as one document: the VM (name, zone, project, immutable ID), the launch
# attempt, owner and route, its journal's complete evidence (``_JOURNAL_EVIDENCE``) and the requested machine
# allocation: the complete launch contract and everything recorded since. ``binding_doc`` builds the
# same document in Python; a write guarded by it changes nothing once any of these changed since it was read.
_BINDING_DOC = (
    "jsonb_build_object('name', gce_instance_name, 'zone', gce_zone, 'location', gce_project_id, "
    "'id', provider_instance_id, 'attempt', launch_attempt_id, 'user', user_id, 'route', sync_route, "
    f"'journal', {_JOURNAL_EVIDENCE}, 'allocation', provider_metadata -> 'allocation')"
)
# Still the binding read (``binding_held``): exactly it, or it with only a finished read's marker cleared. A read
# persists everything it saw before it clears its marker, so a cleared marker with nothing else changed is no new
# evidence; a marker added, replaced or kept with any other change still fails.
_BINDING_HELD = (
    f"(CAST(:binding AS jsonb) IS NULL OR {_BINDING_DOC} = CAST(:binding AS jsonb) "
    "OR (jsonb_typeof(CAST(:binding AS jsonb) -> 'journal') = 'object' "
    f"AND {_BINDING_DOC} = jsonb_set(CAST(:binding AS jsonb), '{{journal}}', "
    "(CAST(:binding AS jsonb) -> 'journal') - 'open_read')))"
)
# No Stop owns the row: background discovery (and every write it makes) never works on a node a Stop claimed.
_UNCLAIMED = "(stop_claimed_at IS NULL AND status <> 'stopping')"
# The launch's complete contract: attempt, owner, route, the whole recorded target (deployment, image, storage),
# the journal's version, its sender and its reservation time, and the machine allocation it requested: everything
# the reservation recorded that no later phase changes (``work_node_journal.launch_doc``). Its requests change as
# the placement sends.
_LAUNCH_DOC = (
    "jsonb_build_object('attempt', launch_attempt_id, 'user', user_id, 'route', sync_route, "
    "'target', provider_metadata #> '{launch_journal,target}', 'version', provider_metadata #> '{launch_journal,version}', "
    "'runner', provider_metadata #> '{launch_journal,runner}', "
    "'reserved_at', provider_metadata #> '{launch_journal,reserved_at}', "
    "'allocation', provider_metadata -> 'allocation')"
)
_LAUNCH_HELD = f"(CAST(:launch AS jsonb) IS NULL OR {_LAUNCH_DOC} = CAST(:launch AS jsonb))"
# The created request a reply answered is still recorded exactly so (``request_doc``), in the zone bound when it
# recorded one (a legacy single-subnet EC2 deployment sends to a subnet whose zone it never recorded).
_REQUEST_HELD = (
    "(CAST(:request AS jsonb) IS NULL OR (jsonb_typeof(provider_metadata #> '{launch_journal,requests}') = 'array' "
    "AND EXISTS (SELECT 1 FROM jsonb_array_elements(provider_metadata #> '{launch_journal,requests}') AS r(req) "
    "WHERE jsonb_typeof(req) = 'object' AND req @> CAST(:request AS jsonb) "
    "AND (req ->> 'zone' IS NULL OR req ->> 'zone' = CAST(:zone AS text)))))"
)
# A genuine legacy launch: no machine allocation recorded (only this release's reservation records one), and no
# journal or one as the earlier release wrote it (version 1, or none recorded, and none of the evidence only this
# release's reservation records: ``work_node_journal.LEGACY_ABSENT``). A row with an allocation and a missing or
# legacy-shaped journal is a damaged modern record, never a legacy one.
_LEGACY_JOURNAL = (
    "(NOT (COALESCE(provider_metadata, '{}'::jsonb) ? 'allocation') AND "
    "(provider_metadata -> 'launch_journal' IS NULL OR provider_metadata -> 'launch_journal' = 'null'::jsonb "
    "OR (jsonb_typeof(provider_metadata -> 'launch_journal') = 'object' "
    "AND COALESCE(provider_metadata -> 'launch_journal' -> 'version', '1'::jsonb) = '1'::jsonb "
    "AND NOT (provider_metadata -> 'launch_journal') ?| ARRAY['target', 'reservation', 'reserved_at', 'answer', 'sent'])))"
)
# The row still matches the contract its reservation recorded (``launch_journal.reservation``): a genuine legacy
# launch recorded none; every other journal is a version 2 one with its target and the reservation equal to the
# row's contract now. The same decision as ``work_node_inventory._reservation_conflict``.
_RESERVATION_HELD = (
    f"({_LEGACY_JOURNAL} OR (provider_metadata -> 'launch_journal' -> 'version' = '2'::jsonb "
    "AND jsonb_typeof(provider_metadata #> '{launch_journal,target}') = 'object' "
    f"AND provider_metadata #> '{{launch_journal,reservation}}' = {_LAUNCH_DOC}))"
)
# A bound immutable ID never contradicts one a created request recorded.
_NO_CONTRADICTING_ID = (
    "(CAST(:iid AS text) IS NULL OR jsonb_typeof(provider_metadata #> '{launch_journal,requests}') IS DISTINCT FROM 'array' "
    "OR NOT EXISTS (SELECT 1 FROM jsonb_array_elements(provider_metadata #> '{launch_journal,requests}') AS r(req) "
    "WHERE jsonb_typeof(req) = 'object' AND req ->> 'state' <> 'refused' AND req ? 'instance_id' "
    "AND req ->> 'instance_id' <> CAST(:iid AS text)))"
)


def binding_doc(binding: dict) -> dict:
    """The document ``_BINDING_DOC`` computes, from a recorded binding (``binding_of``)."""
    return {
        "name": binding.get("instance_name"),
        "zone": binding.get("zone"),
        "location": binding.get("location"),
        "id": binding.get("provider_instance_id"),
        "attempt": binding.get("launch_attempt_id"),
        "user": binding.get("user_id"),
        "route": binding.get("sync_route"),
        "journal": journal_evidence(binding.get("raw_journal")),
        "allocation": binding.get("raw_allocation"),
    }


# Who may report, by source (``record_node_report``): a report round contacts running nodes and nodes a failed Stop
# kept running, only while they hold everything the contact needs; a node's token heartbeat is accepted from
# launch to Stop. Every reporting query uses these (``work_node_reports._eligible``, ``record_heartbeat``).
REPORT_STATUSES = ("running", "stop_failed")
HEARTBEAT_STATUSES = ("starting", "running", "stopping", "stop_failed")
REPORTABLE = (
    f"session_type = 'ssh' AND status IN ({', '.join(repr(s) for s in REPORT_STATUSES)}) "
    "AND node_trust_version IS NOT NULL AND sync_private_key IS NOT NULL AND host_public_key IS NOT NULL "
    "AND gce_instance_name IS NOT NULL"
)


@dataclass(frozen=True)
class ReportRound:
    """What a report round holds when it records its outcome: the launch, the binding it selected (``binding_doc``)
    and its own report claim (``report_attempted_at``)."""

    attempt: str | None
    binding: dict
    claimed_at: datetime


async def record_node_report(
    db: AsyncSession,
    *,
    node_id: int,
    org_id: int,
    received_at: datetime,
    policy: str | None,
    report_round: ReportRound | None = None,
    failure: str | None = None,
) -> bool:
    """The one write of a node's reporting fields (``heartbeat_at``, ``report_failure``, ``ssh_policy_status``), from
    the backend's report round (``report_round``) and the node's token heartbeat (None) alike, as one guarded
    statement re-evaluated on the row as committed when it waits on another transaction (a Stop's).

    Eligibility is the source's: a round requires ``REPORTABLE`` and still its launch, binding and claim; a heartbeat
    requires this Organization's SSH session in ``HEARTBEAT_STATUSES``. Freshness is never optional: the evidence is
    dated by the round's claim or the heartbeat's receipt, and its policy (only a known state) is written only while
    no newer liveness was recorded (``heartbeat_at`` after that date): a delayed write never replaces a newer report's
    or heartbeat's policy. ``failure`` (a round's only) is recorded and nothing else changes; a received report moves
    ``heartbeat_at`` to ``received_at``, never backwards. True when written. In the caller's transaction."""
    from app.adapters.work_nodes.node_ssh import REPORTED_POLICY_STATES

    policy = policy if failure is None and policy in REPORTED_POLICY_STATES else None
    if report_round is None:
        held, dated, params = f"status IN ({', '.join(repr(s) for s in HEARTBEAT_STATUSES)})", received_at, {}
    else:
        held = (
            f"{REPORTABLE} AND launch_attempt_id IS NOT DISTINCT FROM CAST(:attempt AS text) "
            f"AND report_attempted_at = CAST(:claimed AS timestamptz) AND {_BINDING_HELD}"
        )
        dated = report_round.claimed_at
        params = {
            "attempt": report_round.attempt,
            "claimed": report_round.claimed_at,
            "binding": _doc(report_round.binding),
        }
    result = await db.execute(
        text(
            "UPDATE compute_sessions SET "
            "heartbeat_at = CASE WHEN CAST(:failure AS text) IS NULL "
            "THEN GREATEST(COALESCE(heartbeat_at, CAST(:at AS timestamptz)), CAST(:at AS timestamptz)) "
            "ELSE heartbeat_at END, "
            "report_failure = CASE WHEN CAST(:is_round AS boolean) THEN CAST(:failure AS text) ELSE report_failure END, "
            "provider_metadata = CASE WHEN CAST(:policy AS text) IS NOT NULL "
            "AND (heartbeat_at IS NULL OR heartbeat_at <= CAST(:dated AS timestamptz)) "
            "THEN COALESCE(provider_metadata, '{}'::jsonb) || jsonb_build_object('ssh_policy_status', CAST(:policy AS text)) "
            "ELSE provider_metadata END "
            f"WHERE {_GUARD} AND {held} RETURNING id"
        ),
        {
            **params,
            "failure": failure,
            "is_round": report_round is not None,
            "at": received_at,
            "policy": policy,
            "dated": dated,
            "id": node_id,
            "org": org_id,
        },
    )
    return result.first() is not None


def binding_held(expected: dict | None, current: dict) -> bool:
    """Whether the row's binding ``current`` (``binding_doc``) is still the binding ``expected`` a worker read: the
    one comparison ``_BINDING_HELD`` makes, in Python."""
    if expected is None or current == expected:
        return True
    journal = expected.get("journal")
    if not isinstance(journal, dict) or "open_read" not in journal:
        return False
    return current == {**expected, "journal": {k: v for k, v in journal.items() if k != "open_read"}}


def journal_evidence(raw):
    """``_JOURNAL_EVIDENCE`` from a stored launch journal: the document less its readiness bookkeeping."""
    if isinstance(raw, dict):
        return {k: v for k, v in raw.items() if k not in _READINESS_BOOKKEEPING}
    return raw


def request_doc(request: LaunchRequest) -> dict:
    """The recorded request a reply answered, whole (state, placement, token, deployment, operation, immutable
    ID, times), as ``_REQUEST_HELD`` requires it unchanged at the bind."""
    return request.to_dict()


def binding_guard(binding: dict):
    """The complete binding comparison (``_BINDING_HELD``) as a SQL clause for an ORM statement on the row."""
    return text(_BINDING_HELD).bindparams(binding=_doc(binding_doc(binding)))


def _doc(binding: dict | None) -> str | None:
    return json.dumps(binding) if binding is not None else None


_CLAIM_HELD = (
    "status = 'stopping' AND stop_claimed_at = :held "
    "AND (CAST(:attempt AS text) IS NULL OR provider_metadata #>> '{stop,attempt,id}' = CAST(:attempt AS text)) "
    "AND (CAST(:vm AS text) IS NULL OR provider_instance_id = CAST(:vm AS text)) "
    f"AND {_BINDING_HELD}"
)


# The claim is still live: not older than the takeover window and inside its attempt's time.
_CLAIM_LIVE = (
    "(CAST(:fresh_after AS timestamptz) IS NULL OR stop_claimed_at > CAST(:fresh_after AS timestamptz)) "
    "AND (CAST(:deadline AS timestamptz) IS NULL OR CAST(:now AS timestamptz) < CAST(:deadline AS timestamptz))"
)


async def count_expired_attempt(
    db, *, node_id: int, org_id: int, held, now, fresh_after, attempt_id: str, settled: str, binding: dict | None
) -> int | None:
    """Count the interrupted attempt ``attempt_id`` as failed and mark it settled, in one statement and only on
    this Work Node row, while ``held`` is its live Stop claim (``_CLAIM_LIVE``: never older than ``fresh_after``,
    the same freshness every Stop write requires), the attempt is still unsettled and the row's complete
    binding is still ``binding`` (the one the Stop claimed). The new count, or None when nothing was written.
    In the caller's transaction."""
    result = await db.execute(
        text(
            "UPDATE compute_sessions SET stop_attempts = COALESCE(stop_attempts, 0) + 1, "
            "provider_metadata = jsonb_set(provider_metadata, '{stop,attempt}', CAST(:settled AS jsonb), true) "
            f"WHERE {_GUARD} AND status = 'stopping' AND stop_claimed_at = :held AND {_CLAIM_LIVE} "
            "AND provider_metadata #>> '{stop,attempt,id}' = :attempt "
            "AND COALESCE(provider_metadata #>> '{stop,attempt,finished}', 'false') <> 'true' "
            f"AND {_BINDING_HELD} RETURNING stop_attempts"
        ),
        {
            "settled": settled,
            "held": held,
            "now": now,
            "fresh_after": fresh_after,
            "deadline": None,
            "id": node_id,
            "org": org_id,
            "attempt": attempt_id,
            "binding": _doc(binding),
        },
    )
    return result.scalar_one_or_none()


async def hold_stop_claim(
    db, *, node_id: int, org_id: int, held, now, fresh_after, deadline, attempt_id=None, vm=None, binding=None
) -> bool:
    """Lock the row in the caller's transaction while ``held`` is still this attempt's live claim (the same
    guard every Stop write uses), so the outcome is recorded only by the claim's current holder."""
    result = await db.execute(
        text(f"SELECT id FROM compute_sessions WHERE {_GUARD} AND {_CLAIM_HELD} AND {_CLAIM_LIVE} FOR UPDATE"),
        {
            "now": now,
            "held": held,
            "id": node_id,
            "org": org_id,
            "fresh_after": fresh_after,
            "deadline": deadline,
            "attempt": attempt_id,
            "vm": vm,
            "binding": _doc(binding),
        },
    )
    return result.first() is not None


async def renew_stop_claim(
    session_factory,
    *,
    node_id: int,
    org_id: int,
    held,
    now,
    fresh_after=None,
    deadline=None,
    attempt_id: str | None = None,
    vm: str | None = None,
    binding: dict | None = None,
) -> object | None:
    """Move the claim's timestamp forward if ``held`` is still the claim; the new value, or None when lost.

    Never revives a claim older than ``fresh_after`` (another worker may be taking it over) and never runs
    past the attempt's ``deadline``."""
    async with session_factory() as db:
        result = await _bounded_execute(
            db,
            text(
                f"UPDATE compute_sessions SET stop_claimed_at = :now WHERE {_GUARD} AND {_CLAIM_HELD} AND {_CLAIM_LIVE}"
            ),
            {
                "now": now,
                "held": held,
                "id": node_id,
                "org": org_id,
                "fresh_after": fresh_after,
                "deadline": deadline,
                "attempt": attempt_id,
                "vm": vm,
                "binding": _doc(binding),
            },
        )
        await db.commit()
        return now if result.rowcount else None


async def write_stop_part(
    session_factory,
    *,
    node_id: int,
    org_id: int,
    held,
    key: str,
    value,
    merge: bool = False,
    attempt_id: str | None = None,
    vm: str | None = None,
    binding: dict | None = None,
    now=None,
    fresh_after=None,
    deadline=None,
) -> bool:
    """Store one part of the Stop state (``stop.<key>``) under the same claim guard as ``write_stop_state``,
    without rewriting the rest: ``merge`` adds ``value``'s entries to the stored object (a page of checks)."""
    expr = (
        "COALESCE(provider_metadata #> ARRAY['stop', CAST(:key AS text)], '{}'::jsonb) || CAST(:value AS jsonb)"
        if merge
        else "CAST(:value AS jsonb)"
    )
    async with session_factory() as db:
        result = await _bounded_execute(
            db,
            text(
                "UPDATE compute_sessions SET provider_metadata = jsonb_set("
                "jsonb_set(COALESCE(provider_metadata, '{}'::jsonb), '{stop}', "
                "COALESCE(provider_metadata -> 'stop', '{}'::jsonb), true), "
                f"ARRAY['stop', CAST(:key AS text)], {expr}, true) "
                f"WHERE {_GUARD} AND {_CLAIM_HELD} AND {_CLAIM_LIVE}"
            ),
            {
                "key": key,
                "value": json.dumps(value),
                "held": held,
                "id": node_id,
                "org": org_id,
                "attempt": attempt_id,
                "vm": vm,
                "binding": _doc(binding),
                "now": now,
                "fresh_after": fresh_after,
                "deadline": deadline,
            },
        )
        await db.commit()
        return bool(result.rowcount)


async def append_stop_ranges(
    session_factory,
    *,
    node_id: int,
    org_id: int,
    held,
    file_path: str,
    page: dict,
    replace: bool = False,
    attempt_id: str | None = None,
    vm: str | None = None,
    binding: dict | None = None,
    now=None,
    fresh_after=None,
    deadline=None,
) -> bool:
    """Append one page of a file's range proofs (``stop.ranges.<path>``) under the claim guard: only the new
    ranges are sent; ``replace`` starts the file's pages over (its earlier ranges no longer apply)."""
    base = (
        "'[]'::jsonb"
        if replace
        else "COALESCE(provider_metadata #> ARRAY['stop', 'ranges', CAST(:path AS text)], '[]'::jsonb)"
    )
    async with session_factory() as db:
        result = await _bounded_execute(
            db,
            text(
                "UPDATE compute_sessions SET provider_metadata = jsonb_set("
                "jsonb_set(jsonb_set(COALESCE(provider_metadata, '{}'::jsonb), '{stop}', "
                "COALESCE(provider_metadata -> 'stop', '{}'::jsonb), true), '{stop,ranges}', "
                "COALESCE(provider_metadata #> '{stop,ranges}', '{}'::jsonb), true), "
                f"ARRAY['stop', 'ranges', CAST(:path AS text)], {base} || jsonb_build_array(CAST(:page AS jsonb)), true) "
                f"WHERE {_GUARD} AND {_CLAIM_HELD} AND {_CLAIM_LIVE}"
            ),
            {
                "path": file_path,
                "page": json.dumps(page),
                "held": held,
                "id": node_id,
                "org": org_id,
                "attempt": attempt_id,
                "vm": vm,
                "binding": _doc(binding),
                "now": now,
                "fresh_after": fresh_after,
                "deadline": deadline,
            },
        )
        await db.commit()
        return bool(result.rowcount)


async def write_stop_state(
    session_factory,
    *,
    node_id: int,
    org_id: int,
    held,
    state: dict,
    attempt_id: str | None = None,
    vm: str | None = None,
    binding: dict | None = None,
    now=None,
    fresh_after=None,
    deadline=None,
) -> bool:
    """Store the Stop's durable state (``provider_metadata["stop"]``) while ``held`` is still the live claim
    (fresh and inside its attempt's time, the same guard as renewal), for the same attempt and bound VM.

    The range proof pages (``stop.ranges``) are never written here: only ``append_stop_ranges`` writes them,
    so a full write from a state read earlier never drops or restores pages appended since."""
    doc = {k: v for k, v in state.items() if k != "ranges"}
    async with session_factory() as db:
        result = await _bounded_execute(
            db,
            text(
                "UPDATE compute_sessions SET provider_metadata = "
                "COALESCE(provider_metadata, '{}'::jsonb) || jsonb_build_object('stop', CAST(:doc AS jsonb) || "
                "CASE WHEN provider_metadata #> '{stop,ranges}' IS NULL THEN '{}'::jsonb "
                "ELSE jsonb_build_object('ranges', provider_metadata #> '{stop,ranges}') END) "
                f"WHERE {_GUARD} AND {_CLAIM_HELD} AND {_CLAIM_LIVE}"
            ),
            {
                "doc": json.dumps(doc),
                "held": held,
                "id": node_id,
                "org": org_id,
                "attempt": attempt_id,
                "vm": vm,
                "binding": _doc(binding),
                "now": now,
                "fresh_after": fresh_after,
                "deadline": deadline,
            },
        )
        await db.commit()
        return bool(result.rowcount)
