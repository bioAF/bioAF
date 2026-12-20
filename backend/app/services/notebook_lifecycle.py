"""Interactive notebook session lifecycle: one set of decisions for every observer.

The session list, the periodic reconciliation pass, and (until it is retired) the launch's own
readiness check all decide through ``readiness.decide_launch`` and write through one conditional
update, so a stop that lands first always wins and no observer revives a finished session.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.models import ServiceState, SessionStatus
from app.adapters.notebooks.readiness import INTERACTIVE_SESSION_TYPES, decide_launch, launch_started_at
from app.adapters.registry import get_notebook_adapter
from app.adapters.session_status import IDENTITY_FIELDS, transition_in
from app.models.notebook_session import NotebookSession

logger = logging.getLogger("bioaf.notebook_lifecycle")

STARTING = ("pending", "starting")
LIVE = ("running", "idle")
FINISHED = ("failed", "stopped")

# Bounded work per pass; the oldest outstanding items go first, so nothing is starved.
OBSERVE_BATCH = 50
CLEANUP_BATCH = 25
# Bound on observing or releasing one session; output saving has its own request timeouts.
ITEM_TIMEOUT_SECONDS = 60.0
# A status read that takes longer is uncertainty: the session is still judged against its deadline.
STATUS_READ_TIMEOUT_SECONDS = 30.0


def _pending_cleanup(now: datetime) -> dict:
    return {"cleanup": {"state": "pending", "updated_at": now.isoformat()}}


async def observe_session(
    db: AsyncSession, ns: NotebookSession, *, now: datetime | None = None, record_observation: bool = False
) -> bool:
    """Read ``ns``'s workload and apply the shared decision; True if the row changed.

    Writes go through the caller's transaction and only apply while the row is still in the
    state that was read, under the same workload.
    """
    if not ns.compute_job_ref:
        return False
    now = now or datetime.now(timezone.utc)
    adapter = get_notebook_adapter()
    uncertain = SessionStatus(session_id=str(ns.id), status=ServiceState.UNKNOWN)
    # The same identity and cluster checks as Stop and cleanup, before anything can be reported
    # ready or an address published. Not verifiable is not ready (the deadline still applies).
    verdict = await verify_workload(adapter, ns, now=now)
    if verdict.kind in ("blocked", "deferred"):
        logger.warning("Session %s: workload not verified (%s); not reporting it ready", ns.id, verdict.kind)
        observed = uncertain
    else:
        if verdict.kind == "ok":
            # Inside an open launch window the launch's own objects are adopted (UIDs recorded) before they
            # are read for readiness, so a session never becomes running without its recorded identity.
            adopted = await adopt_in_window(db, adapter, ns, verdict.workload, now=now)
            if adopted is not None:
                verdict.workload = adopted
        else:
            adopted = None
        if verdict.kind == "ok" and adopted is None:
            logger.warning("Session %s: its launch's objects are not verified yet; not reporting it ready", ns.id)
            observed = uncertain
        else:
            if verdict.kind == "ok":
                read = adapter.get_session_status(
                    session_id=ns.id,
                    pod_name=verdict.workload.pod_name,
                    namespace=verdict.workload.namespace,
                    session_type=ns.session_type,
                    workload=verdict.workload,
                )
            else:
                read = adapter.get_session_status(
                    session_id=ns.id,
                    pod_name=ns.compute_job_ref,
                    namespace=ns.provider_namespace or "bioaf-notebooks",
                    session_type=ns.session_type,
                )
            try:
                observed = await asyncio.wait_for(read, timeout=STATUS_READ_TIMEOUT_SECONDS)
            except Exception as exc:  # including a read that hangs past its bound
                # Uncertainty, not failure: the overall startup deadline still applies.
                logger.warning("Session %s status read failed (%s)", ns.id, type(exc).__name__)
                observed = uncertain

    target = {"organization_id": ns.organization_id, "session_id": ns.id, "expected_job_ref": ns.compute_job_ref}
    # The typed launch evidence (never provider_details).
    details = {
        "failure_reason": observed.failure_reason,
        "failure_message": observed.failure_message,
        "waiting_reason": observed.waiting_reason,
        "waiting_message": observed.waiting_message,
    }
    applied = False
    if ns.status in STARTING:
        started = launch_started_at(ns.provider_metadata, started_at=ns.started_at, created_at=ns.created_at)
        status = observed.status
        if ns.status == "pending" and observed.workload_missing:
            # Reserved but not created yet (the launch request may still be creating it): only
            # the overall deadline ends this, never the absence itself.
            status = ServiceState.STARTING
        decision = decide_launch(status, observed.access_url, details, started=started, now=now)
        if decision.action == "ready":
            applied = await transition_in(
                db,
                expected_statuses=STARTING,
                status="running",
                access_url=decision.access_url,
                started_at=now,
                **target,
            )
        elif decision.action == "fail":
            logger.warning("Notebook session %s failed to start: %s", ns.id, decision.reason)
            applied = await transition_in(
                db,
                expected_statuses=STARTING,
                status="failed",
                access_url=None,
                failure_reason=decision.reason,
                failure_message=decision.message,
                lifecycle=_pending_cleanup(now),
                **target,
            )
        elif record_observation:
            # The periodic pass rotates through starting sessions by this timestamp.
            await transition_in(db, expected_statuses=STARTING, lifecycle={"observed_at": now.isoformat()}, **target)
            return False
    elif ns.status in LIVE:
        if observed.status == ServiceState.ERROR:
            logger.warning("Notebook session %s's workload failed while running", ns.id)
            # It ran: whatever can still be saved is saved before its resources are released.
            lifecycle = _pending_cleanup(now)
            lifecycle["cleanup"]["save_outputs"] = True
            applied = await transition_in(
                db,
                expected_statuses=LIVE,
                status="failed",
                failure_reason=details.get("failure_reason") or "unknown",
                failure_message=details.get("failure_message") or "The session stopped unexpectedly.",
                lifecycle=lifecycle,
                **target,
            )
        elif observed.status == ServiceState.RUNNING and observed.access_url and not ns.access_url:
            applied = await transition_in(db, expected_statuses=LIVE, access_url=observed.access_url, **target)
    if applied:
        await db.refresh(ns)
    return applied


# -- the one guard before any exec or deletion ----------------------------------------------------


IDENTITY_STEP_DETAIL = (
    "no cluster instance is recorded for it; run the upgrade identity step "
    "(docs/operations/notebook-sessions.md#binding-records-from-before-the-upgrade)"
)


# From a reservation until its launch outcome is recorded: the launch's own objects may appear on the
# recorded instance without recorded UIDs (a lost create reply), and may be adopted by their labels. A
# recorded outcome closes it; a lost reply leaves it open. Absence is final only once it has passed.
LATE_LAUNCH_WINDOW = timedelta(hours=1)


def _deadline_clock(now: datetime | None) -> datetime:
    """The time a launch window is judged at: never earlier than the real clock (a pass that began inside the
    window and reaches a session later does not reopen it)."""
    real = datetime.now(timezone.utc)
    return max(now, real) if now is not None else real


def late_launch_open(lifecycle: dict, now: datetime | None = None) -> bool:
    """Whether a launch whose reply was lost is still inside its window for adopting what it created."""
    until = lifecycle.get("late_launch_until")
    if not until:
        return False
    try:
        return _deadline_clock(now) < datetime.fromisoformat(until)
    except (TypeError, ValueError):
        return False


UNRECORDED_AFTER_WINDOW = (
    "an object carrying this session's labels exists, but its UID was never recorded and its launch window "
    "has closed; review it (bioAF does not delete it)"
)


def release_outcome(release, lifecycle: dict, now: datetime | None = None) -> dict:
    """The one interpretation of a release for every caller (Stop, idle stops, recovery, headless runs).

    ``complete`` only once everything is gone and no launch window is open (a launch whose reply was lost
    may still create its objects); ``blocked`` for a confirmed conflict (another owner's labels, or a UID
    other than the one recorded); an object never seen before (the session's labels, no UID recorded) is
    ``pending`` inside the window, where a later pass adopts and releases it, and left for an operator
    (``blocked``, never deleted) once the window has closed; anything else ``pending`` (retried)."""
    at = now or datetime.now(timezone.utc)
    outcome = release.as_cleanup(at)
    window_open = late_launch_open(lifecycle, now)
    if outcome.get("state") == "complete" and window_open:
        outcome["state"] = "pending"
    if release.unrecorded and not release.blocked:
        if window_open:
            outcome["state"] = "pending"
        else:
            outcome.update(state="blocked", detail=UNRECORDED_AFTER_WINDOW)
    return outcome


async def bind_identity(adapter, lifecycle: dict, workload, now: datetime | None = None) -> tuple[str, object, str]:
    """The one cluster identity rule for interactive sessions and headless runs: ``(state, workload, why)``.

    Identity is only ever recorded, never inferred: the cluster instance (from the reservation, the
    create, or the upgrade identity step) and the UIDs of what was created (from the launch, a lost
    create's adoption, the late-launch watch, or the upgrade identity step). A record without its
    instance is never acted on automatically (``blocked`` until the upgrade step binds it). With it, the
    returned workload carries the recorded instance and UIDs and is strict: an object whose UID was never
    recorded is not adopted by its labels, except inside an open late-launch window, where the launch's
    own objects may still appear on the recorded instance.
    """
    if adapter.manages_workloads is not True:
        return "ok", workload, ""
    recorded = lifecycle.get("cluster_instance")
    if not recorded:
        return "blocked", None, IDENTITY_STEP_DETAIL
    return (
        "ok",
        workload.model_copy(
            update={
                "cluster_instance": recorded,
                **recorded_uids(lifecycle, workload),
                "strict": not late_launch_open(lifecycle, now),
            }
        ),
        "",
    )


# The UIDs a notebook workload records for what its launch created (``session_status.IDENTITY_FIELDS`` without the
# cluster instance): every recording path (launch reply, partial launch, adoption, the upgrade step), every claim
# and every workload built from a record use exactly these; each object is acted on only under its own.
UID_KEYS = IDENTITY_FIELDS[1:]


def launch_identity(info) -> dict:
    """The identity a launch result reports (a complete ``SessionInfo`` or a ``LaunchIncomplete``'s): the cluster
    instance and the UID of every object it created, recorded only where nothing is (``apply_launch_result``)."""
    return {key: getattr(info, key, None) for key in IDENTITY_FIELDS}


def recorded_uids(lifecycle: dict | None, workload=None) -> dict:
    """Each recorded UID of a session (``lifecycle``), falling back to ``workload``'s where none is recorded."""
    lifecycle = lifecycle or {}
    return {
        key: lifecycle.get(key) or (getattr(workload, key, None) if workload is not None else None) for key in UID_KEYS
    }


def access_identity(lifecycle: dict | None) -> tuple[str, str] | None:
    """The one read-only rule for opening a session (ticket issuance, gateway revalidation, terminal
    instructions): its recorded cluster instance and Pod UID. None when either is missing: the session's
    Pod is not provably its own, so nothing is opened (labels never stand in for them)."""
    lifecycle = lifecycle or {}
    instance, pod_uid = lifecycle.get("cluster_instance"), lifecycle.get("pod_uid")
    if isinstance(instance, str) and instance and isinstance(pod_uid, str) and pod_uid:
        return instance, pod_uid
    return None


async def access_workload(adapter, ns):
    """``(workload, why)``: the strict workload a session is opened through, under ``access_identity``.

    On a backend that manages no cluster workloads (local simulation) the recorded workload is returned as
    before; the backend confirms nothing there."""
    workload, why = adapter.resolve_workload(ns)
    if workload is None or adapter.manages_workloads is not True:
        return workload, why
    identity = access_identity((ns.provider_metadata or {}).get("lifecycle"))
    if identity is None:
        return None, "its cluster instance or Pod UID is not recorded"
    instance, pod_uid = identity
    if workload.pod_uid and workload.pod_uid != pod_uid:
        return None, "its recorded Pod UID disagrees"
    return workload.model_copy(update={"cluster_instance": instance, "pod_uid": pod_uid, "strict": True}), ""


class Verdict:
    """``ok`` (act on ``workload``), ``unmanaged`` (no lifecycle: act as before), or a ``cleanup``
    record to store instead of acting: ``blocked`` (never automatically) or ``pending`` (later)."""

    __slots__ = ("kind", "workload", "cleanup")

    def __init__(self, kind: str, workload=None, cleanup: dict | None = None):
        self.kind = kind
        self.workload = workload
        self.cleanup = cleanup


async def verify_workload(adapter, ns: NotebookSession, *, now: datetime | None = None) -> Verdict:
    """Resolve ``ns``'s workload under the shared identity rules and check it is on the recorded cluster.

    Every path that execs into or deletes a session's resources (stop, both idle stops, periodic
    cleanup) asks this first. A conflicting identity or a changed cluster blocks automatic action;
    a cluster that cannot be confirmed right now defers it.
    """
    now = now or datetime.now(timezone.utc)
    if adapter.manages_workloads is not True or ns.session_type not in INTERACTIVE_SESSION_TYPES:
        return Verdict("unmanaged")
    workload, why = adapter.resolve_workload(ns)
    if workload is None:
        return Verdict("blocked", cleanup={"state": "blocked", "detail": why, "updated_at": now.isoformat()})
    lifecycle = (ns.provider_metadata or {}).get("lifecycle") or {}
    recorded = lifecycle.get("cluster")
    if not recorded and lifecycle.get("reserved_at"):
        # A reserved launch always records its cluster; one without it is never acted on here.
        logger.warning("Notebook session %s's launch recorded no cluster; not acting automatically", ns.id)
        return Verdict(
            "blocked",
            cleanup={"state": "blocked", "detail": "launch recorded no cluster", "updated_at": now.isoformat()},
        )
    if recorded:
        current = await adapter.workload_cluster()
        if current is None:
            logger.warning("Notebook session %s: cluster identity unavailable; acting on it later", ns.id)
            return Verdict("deferred", cleanup={"state": "pending", "updated_at": now.isoformat()})
        if current != recorded:
            logger.warning(
                "Notebook session %s was launched on %s but the cluster is now %s; not acting automatically",
                ns.id,
                recorded,
                current,
            )
            return Verdict(
                "blocked",
                cleanup={
                    "state": "blocked",
                    "detail": f"cluster changed (launched on {recorded}, now {current})",
                    "updated_at": now.isoformat(),
                },
            )
    recorded_instance = lifecycle.get("cluster_instance")
    state, bound, why = await bind_identity(adapter, lifecycle, workload, now)
    if state != "ok":
        logger.warning("Notebook session %s: %s; not acting automatically", ns.id, why)
        return Verdict("blocked", cleanup={"state": "blocked", "detail": why, "updated_at": now.isoformat()})
    workload = bound
    if recorded_instance:
        current_instance = await adapter.workload_cluster_instance()
        if current_instance is None:
            logger.warning("Notebook session %s: cluster instance unavailable; acting on it later", ns.id)
            return Verdict("deferred", cleanup={"state": "pending", "updated_at": now.isoformat()})
        if current_instance != recorded_instance:
            # Same name, location and owner, but a different endpoint or CA: a replacement. Its
            # resources are not this session's, and the old ones went with the old cluster.
            logger.warning("Notebook session %s's cluster %s was replaced; not acting automatically", ns.id, recorded)
            return Verdict(
                "blocked",
                cleanup={
                    "state": "blocked",
                    "detail": f"cluster replaced ({recorded} has a new endpoint or CA)",
                    "updated_at": now.isoformat(),
                },
            )
    return Verdict("ok", workload=workload)


# -- the periodic pass ---------------------------------------------------------------------------


def _lifecycle_field(name: str):
    return func.jsonb_extract_path_text(NotebookSession.provider_metadata, "lifecycle", name)


def _cleanup_state():
    return func.jsonb_extract_path_text(NotebookSession.provider_metadata, "lifecycle", "cleanup", "state")


def _cleanup_updated():
    return func.jsonb_extract_path_text(NotebookSession.provider_metadata, "lifecycle", "cleanup", "updated_at")


async def _ids(factory, query) -> list[int]:
    async with factory() as db:
        return list((await db.execute(query)).scalars().all())


async def _least_recently_attempted(factory, *conditions, field: str, now: datetime, limit: int) -> list[int]:
    """The one retry schedule for work that may keep failing (recorded outputs, owed input links): the oldest
    attempt first (never attempted before all), each stamped with this attempt (``lifecycle.<field>``) before it
    runs, so items that keep failing rotate to the back and never starve the rest. Rows other workers hold are
    skipped in the ordered selection itself (``FOR UPDATE SKIP LOCKED`` with the limit), so a batch of held rows
    never hides the next eligible one; only the rows this call claimed and stamped are returned, in order."""
    async with factory() as db:
        ids = list(
            (
                await db.execute(
                    select(NotebookSession.id)
                    .where(*conditions)
                    .order_by(_lifecycle_field(field).asc().nulls_first(), NotebookSession.id)
                    .limit(limit)
                    .with_for_update(skip_locked=True)
                )
            )
            .scalars()
            .all()
        )
        if ids:
            await db.execute(
                text(
                    "UPDATE compute_sessions SET provider_metadata = COALESCE(provider_metadata, '{}'::jsonb) "
                    "|| jsonb_build_object('lifecycle', COALESCE(provider_metadata -> 'lifecycle', '{}'::jsonb) "
                    "|| jsonb_build_object(CAST(:field AS text), CAST(:now AS text))) WHERE id = ANY(:ids)"
                ),
                {"field": field, "now": now.isoformat(), "ids": ids},
            )
        await db.commit()
    return ids


async def _load(db: AsyncSession, session_id: int) -> NotebookSession | None:
    return (await db.execute(select(NotebookSession).where(NotebookSession.id == session_id))).scalar_one_or_none()


# Longer than the longest save (git, home, outputs up to 30 minutes, scripts, listing): a claim this
# old belongs to a worker that died mid-save, and a retry may take over.
SAVE_CLAIM_SECONDS = 45 * 60

# A claim this close to expiry authorizes no delete: the longest bounded release (each Kubernetes call is
# bounded; a release is a few of them) finishes well inside it, so no other worker can take the claim over
# (that needs it expired) while a delete it authorized is still running.
RELEASE_MARGIN_SECONDS = 10 * 60

_LIFECYCLE = "COALESCE(provider_metadata -> 'lifecycle', '{}'::jsonb)"
_CLEANUP = "COALESCE(provider_metadata #> '{lifecycle,cleanup}', '{}'::jsonb)"
_CLAIMABLE = (
    "(provider_metadata #>> '{lifecycle,save_claim,at}' IS NULL "
    "OR provider_metadata #>> '{lifecycle,save_claim,at}' < :cutoff)"
)
# The holder owes the save (a Stop, an idle stop, recovery); a release or a manual sync owes none. A claim
# recorded before holders were told apart was always a save.
_HOLDER_OWES = "(provider_metadata #>> '{lifecycle,save_claim,obligation}' IS DISTINCT FROM 'false')"
# The holder has authorized its release (``authorize_release``): the work it saved is the session's last save.
_RELEASING = "(provider_metadata #>> '{lifecycle,save_claim,releasing}' = 'true')"
_PENDING = "jsonb_build_object('state', 'pending', 'updated_at', CAST(:now AS text))"


def claim_cutoff(now: datetime, *, margin: bool) -> str:
    """The oldest claim time that still holds at ``now``: for a write (``margin`` False) unexpired; for
    authorizing a delete (``margin`` True) at least ``RELEASE_MARGIN_SECONDS`` before expiry."""
    seconds = SAVE_CLAIM_SECONDS - (RELEASE_MARGIN_SECONDS if margin else 0)
    return (now - timedelta(seconds=seconds)).isoformat()


_NOT_BLOCKED = "provider_metadata #>> '{lifecycle,cleanup,state}' IS DISTINCT FROM 'blocked'"
# The one recovery eligibility rule (both recovery queries, the in-memory check and every acquisition): a save
# still owed, or a cleanup not complete. An operator's ``blocked`` is excluded by ``Ownership``.
WORK_REMAINS_SQL = (
    "(provider_metadata #>> '{lifecycle,cleanup,save_outputs}' = 'true' "
    "OR provider_metadata #>> '{lifecycle,cleanup,state}' IS DISTINCT FROM 'complete')"
)


@dataclass(frozen=True)
class Ownership:
    """The one rule every guarded lifecycle transition checks against the current row: acquisition, the
    confirmed-save record, each delete authorization, every outcome, a manual sync's record.

    The same workload reference, a status in ``statuses``, a cleanup not left for an operator (``blocked``:
    never overridden here; only an explicit Stop's intent reopens the block it found, in ``request_stop``), the
    complete workload identity verified (``identity``: every ``IDENTITY_FIELDS`` value, so a Secret UID recorded
    after the claim was taken ends it as a Pod or Service UID does), for a worker
    holding no claim yet work still remaining (``work_remains``: ``WORK_REMAINS_SQL``, so a delayed write never
    reopens a settled record) and, once claimed, this worker's claim (``token``) unexpired (``margin``: far
    enough from expiry to start a delete). A worker whose session was blocked or settled, whose identity
    changed or whose claim was lost by any other worker's commit applies nothing more.
    """

    session_id: int
    organization_id: int
    ref: str | None
    statuses: tuple[str, ...] | None = None
    identity: tuple[str | None, ...] | None = None
    token: str | None = None
    work_remains: bool = False
    # A write made without a claim: never while another worker holds an unexpired claim.
    no_active_claim: bool = False

    @classmethod
    def of(
        cls, ns, *, workload=None, statuses: tuple[str, ...] | None = None, work_remains: bool = False
    ) -> "Ownership":
        identity = None
        if workload is not None:
            identity = tuple(getattr(workload, key, None) for key in IDENTITY_FIELDS)
        return cls(ns.id, ns.organization_id, ns.compute_job_ref, statuses, identity, work_remains=work_remains)

    @classmethod
    def unclaimed(cls, ns, *, statuses: tuple[str, ...] | None) -> "Ownership":
        """The rule for a cleanup write made without a claim (a verification outcome, an adoption not verifiable
        now, a launch or adoption outcome): the same reference and status, not blocked, work still remaining,
        the identity it observed (every ``IDENTITY_FIELDS`` value as read from ``ns``: an identity the
        upgrade step or an adoption recorded meanwhile makes the observation stale) and no worker holding an
        unexpired claim (its own outcome is the one recorded)."""
        lifecycle = (ns.provider_metadata or {}).get("lifecycle") or {}
        identity = tuple(lifecycle.get(key) for key in IDENTITY_FIELDS)
        return cls(
            ns.id,
            ns.organization_id,
            ns.compute_job_ref,
            statuses,
            identity,
            work_remains=True,
            no_active_claim=True,
        )

    def claimed(self, token: str) -> "Ownership":
        from dataclasses import replace

        return replace(self, token=token)

    def sql(
        self,
        params: dict,
        *,
        now: datetime | None = None,
        margin: bool = False,
        owes_none: bool = False,
    ) -> str:
        """The condition (its parameters added to ``params``, all prefixed ``own_``)."""
        now = now or datetime.now(timezone.utc)
        params.update(own_id=self.session_id, own_org=self.organization_id, own_ref=self.ref)
        conditions = [
            "id = :own_id",
            "organization_id = :own_org",
            "compute_job_ref IS NOT DISTINCT FROM CAST(:own_ref AS text)",
            _NOT_BLOCKED,
        ]
        if self.work_remains:
            conditions.append(WORK_REMAINS_SQL)
        if self.statuses is not None:
            conditions.append("status = ANY(:own_statuses)")
            params["own_statuses"] = list(self.statuses)
        if self.identity is not None:
            for key, value in zip(IDENTITY_FIELDS, self.identity, strict=True):
                conditions.append(
                    f"provider_metadata #>> '{{lifecycle,{key}}}' IS NOT DISTINCT FROM CAST(:own_{key} AS text)"
                )
                params[f"own_{key}"] = value
        if self.token is not None:
            conditions.append("provider_metadata #>> '{lifecycle,save_claim,token}' = :own_token")
            conditions.append("provider_metadata #>> '{lifecycle,save_claim,at}' >= :own_cutoff")
            params.update(own_token=self.token, own_cutoff=claim_cutoff(now, margin=margin))
        if self.no_active_claim:
            conditions.append(
                "(provider_metadata #>> '{lifecycle,save_claim,at}' IS NULL "
                "OR provider_metadata #>> '{lifecycle,save_claim,at}' < :own_claim_cutoff)"
            )
            params["own_claim_cutoff"] = claim_cutoff(now, margin=False)
        if owes_none:
            conditions.append("provider_metadata #>> '{lifecycle,cleanup,save_outputs}' IS DISTINCT FROM 'true'")
        return "(" + " AND ".join(conditions) + ")"


@dataclass(frozen=True)
class Acquired:
    """This worker's exclusive claim, the decision it was taken under (whether it owes the session's save) and
    the ownership every later transition of this worker must still hold."""

    token: str
    owes_save: bool
    ownership: Ownership


async def acquire(
    db: AsyncSession,
    ns,
    *,
    workload=None,
    statuses: tuple[str, ...] | None = None,
    default_owed: bool = False,
    sync: bool = False,
    now: datetime | None = None,
) -> Acquired | None:
    """The one acquisition, for a save or release and for a manual sync: one committed statement that checks the
    current row (``Ownership``) and takes the claim together, so nothing is decided from a copy read earlier.

    A save or release is claimed only while work remains (``WORK_REMAINS_SQL``: a save owed or a cleanup not
    complete), so a delayed worker never reopens a settled record. Whether a save is owed is the stored
    record's (``save_outputs`` true owes; false is a confirmed save); ``default_owed`` only when nothing is
    recorded (a headless run's own ending). Claimable (no claim, or an expired one):

    - owed: a save claim, committed with the complete recovery obligation (``save_outputs``, ``state:
      pending``) before any command;
    - not owed: a release claim (``state: pending``); an authorized release whose worker's claim expired is
      taken over only by a release;
    - ``sync`` (a manual sync): a claim that owes nothing and changes no obligation.

    Held by another worker nothing is claimed; an owed save is recorded behind a holder that owes none (a
    release not yet authorized, a manual sync), so that holder never deletes before it. Returns the claim, or
    None (the caller does no remote work).
    """
    import json

    from sqlalchemy import text

    now = now or datetime.now(timezone.utc)
    token = uuid.uuid4().hex
    ownership = Ownership.of(ns, workload=workload, statuses=statuses, work_remains=not sync)
    stored = "provider_metadata #>> '{lifecycle,cleanup,save_outputs}'"
    owed = f"(CASE WHEN {stored} = 'true' THEN true WHEN {stored} = 'false' THEN false ELSE :default_owed END)"
    releasing = f"COALESCE({_RELEASING}, false)"
    params: dict = {
        "now": now.isoformat(),
        "default_owed": bool(default_owed),
        "cutoff": (now - timedelta(seconds=SAVE_CLAIM_SECONDS)).isoformat(),
    }
    current = ownership.sql(params, now=now)
    if sync:
        params["claim"] = json.dumps({"token": token, "at": now.isoformat(), "obligation": False, "kind": "sync"})
        lifecycle = f"{_LIFECYCLE} || jsonb_build_object('save_claim', CAST(:claim AS jsonb))"
        applies = f"{_CLAIMABLE}"
    else:
        params["save_claim"] = json.dumps({"token": token, "at": now.isoformat(), "obligation": True, "kind": "save"})
        params["release_claim"] = json.dumps(
            {"token": token, "at": now.isoformat(), "obligation": False, "kind": "release"}
        )
        claimed_save = (
            f"{_LIFECYCLE} || jsonb_build_object('save_claim', CAST(:save_claim AS jsonb)) "
            f"|| jsonb_build_object('cleanup', ({_CLEANUP} - 'save_again') "
            f"|| jsonb_build_object('save_outputs', true) || {_PENDING})"
        )
        # An interrupted release keeps its ``releasing`` mark: its successor only releases.
        claimed_release = (
            f"{_LIFECYCLE} || jsonb_build_object('save_claim', CAST(:release_claim AS jsonb) "
            f"|| CASE WHEN {releasing} THEN '{{\"releasing\": true}}'::jsonb ELSE '{{}}'::jsonb END) "
            f"|| jsonb_build_object('cleanup', {_CLEANUP} || {_PENDING})"
        )
        owed_behind = (
            f"{_LIFECYCLE} || jsonb_build_object('cleanup', {_CLEANUP} "
            f"|| jsonb_build_object('save_outputs', true) || {_PENDING})"
        )
        lifecycle = (
            f"CASE WHEN {_CLAIMABLE} AND NOT {releasing} AND {owed} THEN {claimed_save} "
            f"WHEN {_CLAIMABLE} THEN {claimed_release} ELSE {owed_behind} END"
        )
        applies = f"({_CLAIMABLE} OR (NOT {releasing} AND NOT {_HOLDER_OWES} AND {owed}))"
    await db.flush()
    result = await db.execute(
        text(
            "UPDATE compute_sessions SET provider_metadata = COALESCE(provider_metadata, '{}'::jsonb) "
            f"|| jsonb_build_object('lifecycle', {lifecycle}) WHERE {current} AND {applies} "
            "RETURNING provider_metadata #>> '{lifecycle,save_claim,token}', "
            "provider_metadata #>> '{lifecycle,save_claim,kind}'"
        ),
        params,
    )
    row = result.one_or_none()
    if row is None:
        # Nothing was written: changed, blocked, settled, held, or nothing to do now. No remote work follows.
        logger.info("Notebook session %s: not claimed (changed, blocked, settled or held by another worker)", ns.id)
        return None
    await db.commit()
    await db.refresh(ns, ["provider_metadata"])
    if row[0] != token:
        logger.info("Notebook session %s: another worker holds the claim; its save is owed for later", ns.id)
        return None
    return Acquired(token=token, owes_save=row[1] == "save", ownership=ownership.claimed(token))


class DecisionNoLongerHolds(Exception):
    """Raised into the adapter's ``before_release``: this worker's ownership no longer holds; keep the Pod."""


async def authorize_release(db: AsyncSession, ns, *, ownership: Ownership, owes_none: bool) -> bool:
    """Move this worker's claim from saving to releasing, in one committed statement, right before a delete.

    It applies only while ``ownership`` still holds (the same rule as acquisition: reference, status, not
    blocked, complete identity, this worker's claim) with the claim at least ``RELEASE_MARGIN_SECONDS`` from
    expiry (no other worker can take it over before the delete ends), and, for a release that owes no save (or
    follows this worker's confirmed save), while none is owed. From then on another worker's acquisition only
    ever takes the release over.
    """
    from sqlalchemy import text

    params: dict = {}
    condition = ownership.sql(params, margin=True, owes_none=owes_none)
    await db.flush()
    result = await db.execute(
        text(
            "UPDATE compute_sessions SET provider_metadata = jsonb_set(provider_metadata, "
            f"'{{lifecycle,save_claim,releasing}}', 'true'::jsonb) WHERE {condition} RETURNING id"
        ),
        params,
    )
    authorized = result.scalar_one_or_none() is not None
    await db.commit()
    await db.refresh(ns, ["provider_metadata"])
    if not authorized:
        logger.info("Notebook session %s: its release is no longer authorized (ownership or a save owed)", ns.id)
    return authorized


def _guard(ownership: Ownership, *, owes_none: bool = False) -> dict:
    """``transition_in`` arguments applying ``ownership`` (and ``owes_none``) to one write."""
    params: dict = {}
    return {"ownership": (ownership.sql(params, owes_none=owes_none), params)}


async def record_confirmed_save(
    db: AsyncSession,
    ns,
    files: list[dict],
    *,
    ownership: Ownership,
    working_bucket: str,
    home_recovery_prefix: str | None = None,
) -> None:
    """The one record of a confirmed save: committed before the Pod is deleted.

    One statement, guarded by ``ownership`` (the rule acquisition took the claim under: still this worker's
    claim, unexpired, the same reference, status and complete identity, not blocked): the owed save is
    cleared, the release still owed is queued (``pending``) and the saved files' inventory is recorded, together
    (whether it is registered is decided by its one owner, ``NotebookService.finish_outputs``, from the run's
    status then). A crash after it leaves only the release (recovery never saves
    again, and never reports the saved work lost). Ownership that no longer holds writes nothing and raises
    ``DecisionNoLongerHolds``: the Pod is kept, nothing counts as saved. A workload this service does not
    manage holds no claim: its ``Ownership.unclaimed``.
    """
    now = datetime.now(timezone.utc)
    lifecycle: dict = {"cleanup": {"state": "pending", "updated_at": now.isoformat()}}
    if home_recovery_prefix:
        # Where the unverified home was saved: recorded with the save it belongs to (a release that never
        # finishes cannot lose it), and kept by every later cleanup write (``EVIDENCE_KEYS``).
        lifecycle["cleanup"]["home_recovery_prefix"] = home_recovery_prefix
    # ``id`` names this inventory: registration clears only the inventory it processed.
    lifecycle["outputs_pending"] = {
        "id": uuid.uuid4().hex,
        "files": files,
        "working_bucket": working_bucket,
        "at": now.isoformat(),
    }
    await db.flush()
    applied = await transition_in(
        db,
        organization_id=ns.organization_id,
        session_id=ns.id,
        expected_statuses=None,
        expected_job_ref=ns.compute_job_ref,
        lifecycle=lifecycle,
        confirm_save=True,
        **_guard(ownership),
    )
    if not applied:
        raise DecisionNoLongerHolds(f"notebook session {ns.id}: its ownership no longer holds")
    await db.commit()
    await db.refresh(ns, ["provider_metadata"])


async def release_save_claim(db: AsyncSession, ns: NotebookSession, token: str) -> None:
    """Clear this worker's claim (only its own), in the caller's transaction."""
    from sqlalchemy import text

    await db.flush()
    await db.execute(
        text(
            "UPDATE compute_sessions SET provider_metadata = jsonb_set(provider_metadata, '{lifecycle,save_claim}', "
            "'null'::jsonb) WHERE id = :id AND organization_id = :org "
            "AND provider_metadata #>> '{lifecycle,save_claim,token}' = :token"
        ),
        {"id": ns.id, "org": ns.organization_id, "token": token},
    )
    await db.refresh(ns, ["provider_metadata"])


async def record_cleanup(
    db: AsyncSession,
    ns: NotebookSession,
    cleanup: dict,
    *,
    ownership: Ownership,
    owes_none: bool = False,
) -> bool:
    """The one write of a session's cleanup record: every writer passes the ``Ownership`` it acts under (its
    claim's, or ``Ownership.unclaimed`` for an outcome recorded without one), so no write reopens a settled
    record, replaces a block or applies after the session changed.

    A conditional update on the session's workload in the caller's transaction. It keeps an owed save unless
    ``cleanup`` sets ``save_outputs: False`` (a confirmed save); see ``transition_in``. The write applies only
    while the whole rule still holds (``owes_none``: and no save owed). True if it applied. Pending in-memory changes are flushed first and the row's metadata
    is reloaded after.
    """
    now = datetime.now(timezone.utc)
    await db.flush()
    applied = await transition_in(
        db,
        organization_id=ns.organization_id,
        session_id=ns.id,
        expected_statuses=None,
        expected_job_ref=ns.compute_job_ref,
        lifecycle={"cleanup": {"updated_at": now.isoformat(), **cleanup}},
        **_guard(ownership, owes_none=owes_none),
    )
    await db.refresh(ns, ["provider_metadata"])
    if not applied:
        logger.info("Notebook session %s: its ownership no longer holds; its outcome was not recorded", ns.id)
    return applied


async def record_under_claim(db: AsyncSession, ns, lifecycle: dict, *, ownership: Ownership) -> bool:
    """Merge ``lifecycle`` keys (not the cleanup record) only while ``ownership`` still holds; committed. True if
    it applied (a manual sync's outcome)."""
    if "cleanup" in lifecycle:
        raise ValueError("the cleanup record is written through record_cleanup")
    await db.flush()
    applied = await transition_in(
        db,
        organization_id=ns.organization_id,
        session_id=ns.id,
        expected_statuses=None,
        expected_job_ref=ns.compute_job_ref,
        lifecycle=lifecycle,
        **_guard(ownership),
    )
    await db.commit()
    await db.refresh(ns, ["provider_metadata"])
    return applied


STOPPABLE = ("pending", "starting", "running", "idle", "failed")


async def request_stop(db: AsyncSession, ns, *, idle_from: tuple[str, ...] | None = None) -> str:
    """Commit a Stop's intent before any remote work, decided from the current row in one statement.

    An explicit Stop applies while the row still has the workload reference read and a status that can be
    stopped. An idle stop (``idle_from``: the statuses its scheduler selected the session in) applies only
    while that selection still holds: the same status, not blocked (a session that failed or was left for an
    operator meanwhile is not the scheduler's to stop). The row becomes ``stopped`` with its release owed and,
    when it was ``running`` or ``idle`` at that moment (it ran), its save owed. An explicit Stop reopens a block
    it finds (the only override of a block: one recorded after this statement stands). Returns ``stopped``;
    ``finished`` when an explicit Stop finds it already stopped (its recorded obligation stands and is settled
    as recorded); ``conflict`` otherwise (changed, gone, or no longer eligible): the caller does no remote work
    and announces nothing. A worker that dies after this leaves a finished session the periodic pass settles.
    """
    from sqlalchemy import text

    now = datetime.now(timezone.utc)
    read_ref = ns.compute_job_ref
    eligible = "cur.status = ANY(:stoppable)"
    if idle_from is not None:
        eligible += " AND cur.blocked IS DISTINCT FROM 'blocked'"
    await db.flush()
    result = await db.execute(
        text(
            "WITH cur AS (SELECT id, status, provider_metadata #>> '{lifecycle,cleanup,state}' AS blocked "
            "FROM compute_sessions WHERE id = :id AND organization_id = :org "
            "AND compute_job_ref IS NOT DISTINCT FROM :ref FOR UPDATE) "
            "UPDATE compute_sessions c SET status = 'stopped', stopped_at = :stopped_at, "
            "provider_metadata = COALESCE(c.provider_metadata, '{}'::jsonb) || jsonb_build_object('lifecycle', "
            "COALESCE(c.provider_metadata -> 'lifecycle', '{}'::jsonb) || jsonb_build_object('cleanup', "
            "COALESCE(c.provider_metadata #> '{lifecycle,cleanup}', '{}'::jsonb) "
            "|| jsonb_build_object('state', 'pending', 'updated_at', CAST(:now AS text)) "
            "|| CASE WHEN cur.status IN ('running', 'idle') THEN jsonb_build_object('save_outputs', true) "
            "ELSE '{}'::jsonb END)) "
            f"FROM cur WHERE c.id = cur.id AND {eligible} RETURNING cur.status"
        ),
        {
            "id": ns.id,
            "org": ns.organization_id,
            "ref": read_ref,
            "now": now.isoformat(),
            "stopped_at": now,
            "stoppable": list(idle_from if idle_from is not None else STOPPABLE),
        },
    )
    stopped = result.scalar_one_or_none() is not None
    if not stopped and idle_from is None:
        # An explicit Stop of a session already stopped and left blocked retries exactly the block it finds here
        # (under the row lock): reopened in the intent, so a block another worker records later stands.
        await db.execute(
            text(
                "UPDATE compute_sessions SET provider_metadata = jsonb_set(provider_metadata, "
                "'{lifecycle,cleanup}', provider_metadata #> '{lifecycle,cleanup}' "
                "|| jsonb_build_object('state', 'pending', 'updated_at', CAST(:now AS text))) "
                "WHERE id = :id AND organization_id = :org AND compute_job_ref IS NOT DISTINCT FROM :ref "
                "AND status = 'stopped' AND provider_metadata #>> '{lifecycle,cleanup,state}' = 'blocked'"
            ),
            {"id": ns.id, "org": ns.organization_id, "ref": read_ref, "now": now.isoformat()},
        )
    await db.commit()
    try:
        await db.refresh(ns)  # re-read from the row (an identity-mapped copy would be stale)
    except Exception:
        logger.warning("Notebook session %s is gone; nothing was stopped", ns.id)
        return "conflict"
    if stopped:
        return "stopped"
    if idle_from is None and ns.compute_job_ref == read_ref and ns.status == "stopped":
        return "finished"
    logger.info("Notebook session %s changed or is no longer eligible; this Stop did nothing", ns.id)
    return "conflict"


def work_remains(lifecycle: dict | None) -> bool:
    """``WORK_REMAINS_SQL`` (and not ``blocked``) on a record already read: whether a save or a release is still
    owed. The same rule acquisition enforces; callers use it only to skip a pointless acquisition."""
    cleanup = (lifecycle or {}).get("cleanup") or {}
    if cleanup.get("state") == "blocked":
        return False
    return cleanup.get("save_outputs") is True or cleanup.get("state") != "complete"


# -- the one save-and-release orchestration ---------------------------------------------------------------


@dataclass
class Settlement:
    """What one save-and-release attempt did (``settle``), read from the record it left.

    ``acted``: this worker held the claim and called the backend. ``save_confirmed``: a save was confirmed and
    recorded under this worker's claim (its inventory is in the record; registration reads only that, through
    ``NotebookService.finish_outputs``). ``save_owed``: a save is owed after the call
    (the stored record). ``work_lost``: the Pod was gone before an owed save. ``release_complete``: everything
    is released (stored ``state: complete``). Callers decide registration, statuses and deadlines from it.
    """

    acted: bool = False
    result: object | None = None
    save_confirmed: bool = False
    save_owed: bool = False
    work_lost: bool = False
    release_complete: bool = False
    cleanup_state: str | None = None
    output_prefix: str = ""


def _stored_cleanup(ns) -> dict:
    return dict(((ns.provider_metadata or {}).get("lifecycle") or {}).get("cleanup") or {})


def _settlement(ns, **known) -> Settlement:
    cleanup = _stored_cleanup(ns)
    return Settlement(
        save_owed=cleanup.get("save_outputs") is True,
        release_complete=cleanup.get("state") == "complete",
        cleanup_state=cleanup.get("state"),
        **known,
    )


async def settle(
    db: AsyncSession,
    ns,
    adapter,
    workload,
    *,
    target_id: str,
    terminate_kwargs: dict,
    statuses: tuple[str, ...] | None,
    default_owed: bool,
    working_bucket: str,
    managed: bool = True,
    max_save_attempts: int | None = None,
) -> Settlement:
    """The one save-and-release orchestration for interactive sessions and headless runs.

    The caller has verified the workload (and adopted it inside its launch window). Then, here only:
    ownership and whether a save runs, decided from the current row by ``acquire`` together with the current
    status (``statuses``), eligibility and the verified identity (``default_owed``: only when nothing is
    recorded), committed with the recovery obligation before any command; the confirmed save recorded through
    ``record_confirmed_save``; the delete authorized by ``authorize_release``; one interpretation of the
    outcome (``record_outcome``), recorded only under the claim; the claim released. ``managed`` False (a
    backend that manages no workloads) takes no claim. Registration, statuses, deadlines and driver outcomes
    stay with the callers, from the returned ``Settlement``.
    """
    claim = None
    if managed:
        acquired = await acquire(db, ns, workload=workload, statuses=statuses, default_owed=default_owed)
        if acquired is None:
            return _settlement(ns)
        claim, ran, ownership = acquired.token, acquired.owes_save, acquired.ownership
    else:
        # A backend that manages no workloads takes no claim; its writes still follow the one rule (reference,
        # status, not blocked, work remaining), and whether a save is owed is the record's.
        ownership = Ownership.unclaimed(ns, statuses=statuses)
        stored = _stored_cleanup(ns).get("save_outputs")
        ran = stored is True or (stored is None and default_owed)
    confirmed: list[list] = []

    async def record_saved(files: list[dict], home_recovery_prefix: str | None = None) -> None:
        # Reached only after every save step succeeded; once recorded the save is confirmed, whatever happens
        # to the release that follows.
        await record_confirmed_save(
            db,
            ns,
            files,
            ownership=ownership,
            working_bucket=working_bucket,
            home_recovery_prefix=home_recovery_prefix,
        )
        confirmed.append(list(files))

    async def confirm_release() -> bool:
        # A release that owes no save, or one after this worker's confirmed save: a save owed again stops it.
        return await authorize_release(db, ns, ownership=ownership, owes_none=(not ran or bool(confirmed)))

    kwargs = dict(terminate_kwargs)
    kwargs["ran"] = ran
    if workload is not None:
        kwargs["workload"] = workload
    if ran:
        kwargs["before_release"] = record_saved
    if claim is not None:
        kwargs["confirm_release"] = confirm_release
    result = None
    try:
        try:
            result = await adapter.terminate_session(target_id, **kwargs)
        except Exception as exc:
            logger.warning("Notebook session %s was not released now (error_type=%s)", ns.id, type(exc).__name__)
        if not confirmed and not managed and save_outcome_of(result) == "confirmed":
            # A backend that manages no workloads reports its save itself (no claim, no callback): recorded
            # through the same confirmed-save record, so registration reads it like any other.
            await record_saved(
                [
                    {"filename": o.filename, "gcs_uri": o.storage_uri, "size_bytes": o.size_bytes}
                    for o in getattr(result, "output_files", None) or []
                ],
                getattr(result, "home_recovery_prefix", None),
            )
        await record_outcome(
            db,
            ns,
            result,
            ran=ran,
            save_confirmed=bool(confirmed),
            ownership=ownership,
            max_save_attempts=max_save_attempts,
        )
    finally:
        if claim is not None:
            await release_save_claim(db, ns, claim)
    cleanup = _stored_cleanup(ns)
    return _settlement(
        ns,
        acted=True,
        result=result,
        save_confirmed=bool(confirmed),
        work_lost=bool(cleanup.get("work_lost")) and ran and not confirmed,
        output_prefix=(getattr(result, "output_prefix", "") or "") if result is not None else "",
    )


SAVE_ATTEMPTS_EXHAUSTED = "its work could not be saved after {attempts} attempts; review the Pod"
WORK_LOST = "the pod was gone before its work was saved"
# The save outcomes in which no save ran (``TerminationResult.save_outcome``): no verified client, ownership that
# could not be verified, a Pod that is not the session's. They keep the attempts already counted and add none.
SAVE_NOT_RUN = frozenset({"client_unavailable", "ownership_unverified", "pod_replaced"})


def save_outcome_of(result) -> str:
    """The save outcome a backend reported (``TerminationResult.save_outcome``), read once for every decision: a call
    that failed (``result`` None) or a result that reports none is ``save_unknown`` (a save may have run)."""
    outcome = getattr(result, "save_outcome", None) if result is not None else None
    return outcome if isinstance(outcome, str) else "save_unknown"


async def record_outcome(
    db: AsyncSession,
    ns,
    result,
    *,
    ran: bool,
    save_confirmed: bool,
    ownership: Ownership,
    max_save_attempts: int | None = None,
) -> bool:
    """The one interpretation of a save-and-release call (``result`` None: the call failed), recorded only while
    this worker's ``ownership`` still holds. True if recorded.

    The backend reports what happened (``save_outcome_of``); every consequence is decided here:

    - An owed save that was not confirmed is still owed and retried. Only a save that ran (``save_failed``,
      ``save_unknown``: a step failed, its result was lost, its files were not recorded, the claim was lost, the call
      failed) spends an attempt, bounded by ``max_save_attempts`` (then left for an operator). When none ran
      (``SAVE_NOT_RUN``: no verified client, ownership not verified, a replaced Pod) the attempts already counted are
      kept and none is added.
    - A Pod gone before an owed save: the release is recorded with the loss (``work_lost``) and no save owed.
    - Otherwise (a confirmed save, or a release that owed none): the release outcome (``release_outcome``),
      no save owed, recorded only while none is owed again; nothing released yet stays pending.
    """
    stored = _stored_cleanup(ns)
    guard = {"ownership": ownership}
    claim = ownership.token
    outcome = save_outcome_of(result)
    gone_unsaved = outcome == "pod_gone"
    release = getattr(result, "release", None) if result is not None else None
    lifecycle = (ns.provider_metadata or {}).get("lifecycle") or {}
    if ran and not save_confirmed and not gone_unsaved:
        spent = outcome not in SAVE_NOT_RUN
        attempts = int(stored.get("save_attempts") or 0) + (1 if spent else 0)
        record: dict = {"state": "pending", "save_outputs": True}
        if attempts or stored.get("save_attempts") is not None:
            record["save_attempts"] = attempts
        if release is not None:
            # What the release found stays visible (a conflict blocks; nothing is complete while a save is owed).
            outcome = release_outcome(release, lifecycle)
            record.update(
                {k: v for k, v in outcome.items() if k in ("pod", "service", "secret", "key_secret", "detail")}
            )
            if outcome.get("state") == "blocked":
                record["state"] = "blocked"
        if spent and record["state"] != "blocked" and max_save_attempts is not None and attempts >= max_save_attempts:
            record.update(state="blocked", detail=SAVE_ATTEMPTS_EXHAUSTED.format(attempts=attempts))
        return await record_cleanup(db, ns, record, **guard)
    if release is None:
        # Nothing released this time: the release is still owed (and a confirmed save stays confirmed).
        return await record_cleanup(
            db, ns, {"state": "pending", "save_outputs": False}, owes_none=claim is not None, **guard
        )
    cleanup = release_outcome(release, lifecycle)
    cleanup["save_outputs"] = False
    owes_none = claim is not None
    if ran and not save_confirmed:
        # The only copy of the owed work went with its Pod; nothing can save it now. Kept visible.
        logger.warning("Notebook session %s: its pod was gone before its work was saved", ns.id)
        cleanup["work_lost"] = WORK_LOST
        owes_none = False
    home = getattr(result, "home_recovery_prefix", None)
    if home:
        # The home was saved beside the user's home (its restore was never confirmed): an operator
        # reconciles it with the last verified home (docs/operations/notebook-sessions.md).
        cleanup["home_recovery_prefix"] = home
    return await record_cleanup(db, ns, cleanup, owes_none=owes_none, **guard)


async def _merge_lifecycle_where(db: AsyncSession, ns, patch: dict, condition: str, params: dict | None = None) -> bool:
    """Merge ``patch`` into ``lifecycle`` in one conditional statement on the current row; True if it applied.

    Decisions that depend on what is stored are made by the statement itself, never from a copy read
    earlier (another worker may have changed the row meanwhile)."""
    import json

    from sqlalchemy import text

    await db.flush()
    result = await db.execute(
        text(
            "UPDATE compute_sessions SET provider_metadata = COALESCE(provider_metadata, '{}'::jsonb) "
            "|| jsonb_build_object('lifecycle', COALESCE(provider_metadata -> 'lifecycle', '{}'::jsonb) "
            "|| CAST(:patch AS jsonb)) WHERE id = :id AND organization_id = :org AND (" + condition + ")"
        ),
        {"patch": json.dumps(patch), "id": ns.id, "org": ns.organization_id, **(params or {})},
    )
    return bool(result.rowcount)


def unique_inputs(input_file_ids) -> list[int]:
    """The intended input File IDs, each once, in the order given (a repeated ID is one input)."""
    return list(dict.fromkeys(int(fid) for fid in (input_file_ids or [])))


_INPUT_LINKS = "provider_metadata #>> '{lifecycle,input_links}'"


async def _set_input_links(db: AsyncSession, ns, state: str, *, unless: str | None = None) -> None:
    params = {"id": ns.id, "org": ns.organization_id, "state": state}
    guard = ""
    if unless is not None:
        guard = f" AND {_INPUT_LINKS} IS DISTINCT FROM :unless"
        params["unless"] = unless
    await db.execute(
        text(
            "UPDATE compute_sessions SET provider_metadata = COALESCE(provider_metadata, '{}'::jsonb) "
            "|| jsonb_build_object('lifecycle', COALESCE(provider_metadata -> 'lifecycle', '{}'::jsonb) "
            "|| jsonb_build_object('input_links', CAST(:state AS text))) "
            f"WHERE id = :id AND organization_id = :org{guard}"
        ),
        params,
    )


async def _insert_input_links(db: AsyncSession, ns, wanted: list[int]) -> None:
    """The links, each once (an existing one is kept), only to Files of the session's organization."""
    await db.execute(
        text(
            "INSERT INTO notebook_session_files (session_id, file_id, access_type) "
            "SELECT :sid, f.id, 'input' FROM files f WHERE f.id = ANY(:ids) AND f.organization_id = :org "
            "ON CONFLICT ON CONSTRAINT uq_notebook_session_files_session_file_access DO NOTHING"
        ),
        {"sid": ns.id, "ids": wanted, "org": ns.organization_id},
    )


async def link_inputs(db: AsyncSession, ns) -> bool:
    """A confirmed workload's input provenance links, from the inputs remembered with its reservation
    (``lifecycle.input_file_ids``): interactive and headless, on a launch reply that names the created Pod, an
    adoption that found it, and every retry. True once they are linked.

    The obligation (``lifecycle.input_links: owed``) is written in the caller's transaction first, so it is
    committed with the evidence that created it; the links and ``linked`` are then written together in an
    isolated savepoint. A provenance failure is logged, never undoes the caller's work or blocks its cleanup,
    and stays owed: both recovery passes retry it (``retry_input_links``), independently of cleanup.
    Idempotent: an existing link is kept.
    """
    wanted = unique_inputs(((ns.provider_metadata or {}).get("lifecycle") or {}).get("input_file_ids"))
    if not wanted:
        return True
    await db.flush()
    await _set_input_links(db, ns, "owed", unless="linked")
    linked = True
    try:
        async with db.begin_nested():
            await _insert_input_links(db, ns, wanted)
            await _set_input_links(db, ns, "linked")
    except Exception as exc:
        linked = False
        logger.warning("Notebook session %s: its input links were not recorded yet (%s)", ns.id, type(exc).__name__)
    await db.refresh(ns, ["provider_metadata"])
    return linked


async def lock_launch_record(db: AsyncSession, ns) -> None:
    """The session row's lock for a launch-result decision, taken (waiting, never skipped) before compatibility is
    evaluated and held until the caller's transaction ends: no other worker changes the record between the decision
    and its consequences (identity, provenance, the caller's transition)."""
    await db.execute(
        text("SELECT id FROM compute_sessions WHERE id = :id AND organization_id = :org FOR UPDATE"),
        {"id": ns.id, "org": ns.organization_id},
    )


async def _reference_compatible(db: AsyncSession, ns, references: tuple[str | None, ...]) -> bool:
    refs = [r for r in references if r]
    row = await db.execute(
        text(
            "SELECT 1 FROM compute_sessions WHERE id = :id AND organization_id = :org "
            "AND (compute_job_ref IS NULL OR compute_job_ref = ANY(CAST(:refs AS text[])))"
        ),
        {"id": ns.id, "org": ns.organization_id, "refs": refs},
    )
    return row.first() is not None


async def apply_launch_result(
    db: AsyncSession,
    ns,
    identity: dict | None,
    *,
    references: tuple[str | None, ...],
    owes_pod_work: bool,
    links_without_pod: bool = False,
) -> str:
    """The one decision for a launch's result, complete or partial, on time or late, for interactive sessions and
    headless runs: ``recorded``, ``unchanged`` or ``conflict``, and its consequences, in the caller's transaction.

    Atomic: the session row is locked first (``lock_launch_record``) and stays locked until the caller commits, so
    compatibility (``session_status.record_identity``: the record's workload reference is unset or one of
    ``references``, the reference the launch was made under and the Pod name it reports, and every reported value is
    unrecorded or the same), recording, settling an ended record, conflict evidence, provenance and the caller's
    transition all apply to the record as it was decided on. Provenance follows the decision: only a compatible result
    that names the created Pod (or, ``links_without_pod``, a backend that manages no workloads, under a compatible
    reference) links the inputs, through the retryable ``link_inputs``; a conflicting result links nothing.

    One outcome for every caller: ``ns`` is reloaded from the locked row for every result, a conflict included, so
    what the caller returns, audits and decides from is what is stored. Its transitions expect the reference read
    here under the lock (unset or one of ``references``). The caller moves nothing on ``conflict``. No remote call is
    made here."""
    from app.adapters.session_status import record_identity

    await db.flush()
    await lock_launch_record(db, ns)
    decided = await record_identity(
        db,
        organization_id=ns.organization_id,
        session_id=ns.id,
        identity=identity,
        owes_pod_work=owes_pod_work,
        references=references,
    )
    if decided != "conflict":
        names_pod = bool((identity or {}).get("pod_uid"))
        if names_pod or (links_without_pod and await _reference_compatible(db, ns, references)):
            await db.refresh(ns, ["provider_metadata"])
            await link_inputs(db, ns)
    await db.refresh(ns)
    return decided


async def retry_input_links(
    factory, *, session_types: tuple[str, ...], limit: int = CLEANUP_BATCH, now: datetime | None = None
) -> int:
    """The recovery of owed input links (``input_links: owed``), whatever the session's status or cleanup: each
    through ``link_inputs`` in its own short transaction, on the one retry schedule
    (``_least_recently_attempted``), so links that keep failing never starve later sessions. Returns how many
    are linked now."""
    ids = await _least_recently_attempted(
        factory,
        NotebookSession.session_type.in_(session_types),
        _lifecycle_field("input_links") == "owed",
        field="input_links_attempted_at",
        now=now or datetime.now(timezone.utc),
        limit=limit,
    )
    linked = 0
    for session_id in ids:
        try:
            async with factory() as db:
                # Held by another worker since it was claimed: skipped (never waited on); then rechecked, locked.
                held = await db.scalar(
                    select(NotebookSession.id)
                    .where(NotebookSession.id == session_id, _lifecycle_field("input_links") == "owed")
                    .with_for_update(skip_locked=True)
                )
                ns = await db.get(NotebookSession, session_id) if held is not None else None
                if ns is not None and await link_inputs(db, ns):
                    linked += 1
                await db.commit()
        except Exception:
            logger.exception("Retrying the input links of notebook session %s failed", session_id)
    return linked


async def adopt_in_window(
    db: AsyncSession, adapter, ns, workload, *, now: datetime | None = None, launch: str | None = None, on_adopted=None
):
    """The one way identity is taken from what exists inside an open launch window (interactive and headless).

    The launch's own objects on the recorded instance are read, then recorded in one short transaction whose
    statement applies only to the same record, workload reference, recorded cluster (the one the read came
    from), still-open window and previously read UIDs (``_record_adoption``). A UID already recorded is never
    replaced. A record that never named its Pod (a lost launch reply) takes the name it was read under, with
    ``launch`` when given; ``on_adopted`` runs in the same transaction only for the write that applied (input
    links, once). Committed before anything acts. The workload returned carries exactly the UIDs recorded and
    is strict, so nothing is acted on by its labels. A failed or foreign read, a read from another cluster, or
    a record that changed meanwhile (unless to exactly what was found) returns None: the caller does nothing
    now and decides afresh later. Outside a window (a strict workload) it is returned unchanged.
    """
    if workload.strict:
        return workload
    read_lifecycle = dict((ns.provider_metadata or {}).get("lifecycle") or {})
    read_ref = ns.compute_job_ref
    found = await adapter.read_owned_identity(workload)
    if found.state not in ("bound", "nothing"):
        logger.warning("Notebook session %s: its launch's objects could not be verified now (%s)", ns.id, found.state)
        return None
    if not found.cluster_instance or found.cluster_instance != read_lifecycle.get("cluster_instance"):
        logger.warning("Notebook session %s: its launch's objects were read on another cluster; not adopted", ns.id)
        return None
    if any(
        read_lifecycle.get(key) and getattr(found, key) and read_lifecycle.get(key) != getattr(found, key)
        for key in UID_KEYS
    ):
        logger.warning("Notebook session %s: an object under its names is a replacement; not adopted", ns.id)
        return None
    pod_name = found.pod_name if (found.pod_uid and not read_ref) else None
    # The deadline is rechecked when the adoption commits, on the real clock (never an earlier pass time).
    applied = await _record_adoption(
        db, ns, read_lifecycle, read_ref, found, pod_name=pod_name, launch=launch, now=_deadline_clock(now)
    )
    if applied and found.pod_uid:
        # Positive evidence: the launch's own Pod was found (an empty inventory confirms nothing). Its intended
        # inputs become its provenance (once), in the same transaction.
        await link_inputs(db, ns)
    if applied and on_adopted is not None:
        await on_adopted()
    await db.commit()  # durable before any command or delete (a crash after acting leaves it recorded)
    await db.refresh(ns)
    lifecycle = (ns.provider_metadata or {}).get("lifecycle") or {}
    if not applied:
        # Another writer changed the record: only the same reference and exactly the found UIDs stand.
        same_ref = ns.compute_job_ref == (pod_name or read_ref)
        if not same_ref or any(getattr(found, key) and lifecycle.get(key) != getattr(found, key) for key in UID_KEYS):
            logger.warning("Notebook session %s: its record changed during adoption; deferred", ns.id)
            return None
    return workload.model_copy(
        update={
            "pod_name": ns.compute_job_ref or workload.pod_name,
            **{key: lifecycle.get(key) for key in UID_KEYS},
            "strict": True,
        }
    )


async def _record_adoption(
    db: AsyncSession,
    ns,
    read_lifecycle: dict,
    read_ref,
    found,
    *,
    pod_name: str | None,
    launch: str | None,
    now: datetime,
) -> bool:
    """The conditional adoption statement; True if it applied (see ``adopt_in_window``)."""
    import json

    from sqlalchemy import text

    # Only what was not recorded when read: a recorded UID is never replaced.
    patch = {key: getattr(found, key) for key in UID_KEYS if getattr(found, key) and not read_lifecycle.get(key)}
    if launch:
        patch["launch"] = launch
    name_sets = ""
    if pod_name:
        name_sets = "compute_job_ref = CAST(:pod_name AS text), k8s_pod_name = CAST(:pod_name AS text), "
    await db.flush()
    result = await db.execute(
        text(
            "UPDATE compute_sessions SET "
            + name_sets
            + "provider_metadata = COALESCE(provider_metadata, '{}'::jsonb) "
            + ("|| jsonb_build_object('pod_name', CAST(:pod_name AS text)) " if pod_name else "")
            + "|| jsonb_build_object('lifecycle', COALESCE(provider_metadata -> 'lifecycle', '{}'::jsonb) "
            "|| CAST(:patch AS jsonb)) "
            "WHERE id = :id AND organization_id = :org "
            "AND compute_job_ref IS NOT DISTINCT FROM CAST(:read_ref AS text) "
            "AND provider_metadata #>> '{lifecycle,cluster_instance}' = :instance "
            "AND CAST(provider_metadata #>> '{lifecycle,late_launch_until}' AS timestamptz) > CAST(:now AS timestamptz) "
            # Each UID still as read, or already exactly what was found (another writer recorded the same object).
            + "".join(
                f"AND (provider_metadata #>> '{{lifecycle,{key}}}' IS NOT DISTINCT FROM CAST(:read_{key} AS text) "
                f"OR provider_metadata #>> '{{lifecycle,{key}}}' = CAST(:found_{key} AS text)) "
                for key in UID_KEYS
            )
        ),
        {
            "patch": json.dumps(patch),
            "id": ns.id,
            "org": ns.organization_id,
            "read_ref": read_ref,
            "instance": found.cluster_instance,
            **{f"read_{key}": read_lifecycle.get(key) for key in UID_KEYS},
            **{f"found_{key}": getattr(found, key) for key in UID_KEYS},
            "now": now,
            **({"pod_name": pod_name} if pod_name else {}),
        },
    )
    return bool(result.rowcount)


async def cleanup_session(db: AsyncSession, ns: NotebookSession, *, now: datetime) -> None:
    """Settle a finished session's resources through the one interactive path (``terminate_and_save_outputs``:
    the shared checks, then ``settle``), saving first when a save is owed. A retry, never a new request."""
    from app.services.notebook_service import NotebookService

    await NotebookService.terminate_and_save_outputs(db, ns, adapter=get_notebook_adapter())


async def reconcile_pass(factory, *, now: datetime | None = None) -> dict:
    """One pass: observe starting launches, then release finished sessions' resources.

    Each item has its own short transaction; a failure is logged and the pass moves on.
    """
    now = now or datetime.now(timezone.utc)
    counts = {"observed": 0, "cleaned": 0, "errors": 0}
    # Owed input provenance, independently of cleanup (and of whether the backend manages workloads).
    counts["linked"] = await retry_input_links(factory, session_types=tuple(INTERACTIVE_SESSION_TYPES), now=now)
    if getattr(get_notebook_adapter(), "manages_workloads", False) is not True:
        return counts

    starting = await _ids(
        factory,
        select(NotebookSession.id)
        .where(
            NotebookSession.status.in_(STARTING),
            NotebookSession.session_type.in_(INTERACTIVE_SESSION_TYPES),
            NotebookSession.compute_job_ref.isnot(None),
        )
        # Least recently observed first, so sessions that keep erroring cannot crowd out others.
        .order_by(_lifecycle_field("observed_at").asc().nulls_first(), NotebookSession.id)
        .limit(OBSERVE_BATCH),
    )
    for session_id in starting:
        try:
            async with factory() as db:
                ns = await _load(db, session_id)
                if ns is not None and ns.status in STARTING:
                    await asyncio.wait_for(
                        observe_session(db, ns, now=now, record_observation=True), timeout=ITEM_TIMEOUT_SECONDS
                    )
                    await db.commit()
                    counts["observed"] += 1
        except Exception:
            counts["errors"] += 1
            logger.exception("Observing notebook session %s failed", session_id)

    state = _cleanup_state()
    # Every finished interactive session, including legacy records that name their workload only in
    # older columns (or not at all: the launch naming rule then applies, and labels are verified).
    finished_rows = (
        NotebookSession.status.in_(FINISHED),
        NotebookSession.session_type.in_(INTERACTIVE_SESSION_TYPES),
    )
    # Two queues, so a backlog of never-inspected older sessions never delays a pending retry:
    # pending cleanup, least recently attempted first; then first inspections, oldest first.
    from sqlalchemy import text as _text

    pending = await _ids(
        factory,
        select(NotebookSession.id)
        # The one recovery rule (``WORK_REMAINS_SQL``, not blocked), for records already inspected.
        .where(*finished_rows, state.isnot(None), state.is_distinct_from("blocked"), _text(WORK_REMAINS_SQL))
        .order_by(_cleanup_updated().asc().nulls_first(), NotebookSession.id)
        .limit(CLEANUP_BATCH),
    )
    uninspected = await _ids(
        factory,
        select(NotebookSession.id)
        .where(*finished_rows, state.is_(None))
        .order_by(NotebookSession.id)
        .limit(CLEANUP_BATCH),
    )
    finished = pending + uninspected
    for session_id in finished:
        try:
            async with factory() as db:
                ns = await _load(db, session_id)
                if ns is not None and ns.status in FINISHED:
                    await cleanup_session(db, ns, now=now)
                    await db.commit()
                    counts["cleaned"] += 1
        except Exception:
            counts["errors"] += 1
            logger.exception("Cleaning up notebook session %s failed", session_id)
    # Saved outputs whose registration or move to results did not finish (the Pod may be gone): any
    # worker finishes them from the record. Only a finished session's: one still running (its Stop died
    # after recording the files) keeps working, and its next confirmed save replaces the record.
    # Least recently attempted first, stamped before the attempt, so ones that keep failing rotate.
    outputs = await _least_recently_attempted(
        factory,
        NotebookSession.status.in_(FINISHED),
        NotebookSession.session_type.in_(INTERACTIVE_SESSION_TYPES),
        func.jsonb_typeof(NotebookSession.provider_metadata["lifecycle"]["outputs_pending"]) == "object",
        field="outputs_attempted_at",
        now=now,
        limit=CLEANUP_BATCH,
    )
    for session_id in outputs:
        try:
            async with factory() as db:
                # Another worker holding the session (a Stop, a cleanup) is settling it: skipped, never waited on.
                held = await db.scalar(
                    select(NotebookSession.id).where(NotebookSession.id == session_id).with_for_update(skip_locked=True)
                )
                ns = await _load(db, session_id) if held is not None else None
                # Only a finished session's (one still running keeps working; its next save replaces the
                # inventory). Whether the recorded inventory may be registered now is the owner's decision.
                if ns is not None and ns.status in FINISHED:
                    from app.services.notebook_service import NotebookService

                    await NotebookService.finish_outputs(db, ns)
                    await db.commit()
                    counts["cleaned"] += 1
        except Exception:
            counts["errors"] += 1
            logger.exception("Finishing notebook session %s's outputs failed", session_id)
    try:
        await report_unrecorded_resources(factory)
    except Exception:
        # A read failure is never taken as an empty inventory; nothing is concluded this pass.
        logger.warning("Could not inventory notebook resources this pass", exc_info=True)
    return counts


# Report at most this many unrecorded sessions per pass.
REPORT_LIMIT = 20


async def report_unrecorded_resources(factory) -> None:
    """Log labelled notebook resources whose session has no record, for an operator to review.

    Never deletes: with no trustworthy record there is no verified owner. New launches record
    their workload before creating it, so this only finds leftovers from before that.
    """
    labelled = await get_notebook_adapter().labelled_workloads()
    if not labelled:
        return
    ids = sorted(labelled)
    known = set(await _ids(factory, select(NotebookSession.id).where(NotebookSession.id.in_(ids))))
    unrecorded = [i for i in ids if i not in known]
    for session_id in unrecorded[:REPORT_LIMIT]:
        logger.warning(
            "Notebook resources %s carry session %s, which has no session record; not deleting them. "
            "An operator should review them.",
            ", ".join(sorted(labelled[session_id])),
            session_id,
        )


# -- the upgrade identity step ------------------------------------------------------------------


class BindingFinding:
    __slots__ = ("session_id", "session_type", "state", "detail")

    def __init__(self, session_id: int, session_type: str, state: str, detail: str = ""):
        self.session_id, self.session_type, self.state, self.detail = session_id, session_type, state, detail


async def bind_records_at_upgrade(db: AsyncSession, adapter, *, apply: bool) -> list[BindingFinding]:
    """The operator's one-time upgrade step: record identity for every record made before it was recorded.

    Every interactive session and headless run with work outstanding (not finished, or ``WORK_REMAINS_SQL``:
    a save owed or a cleanup not complete, the same rule recovery selects by) and that has no recorded cluster instance is read on the current cluster
    (``read_owned_identity``): its instance, and the UIDs of the objects under its names that carry its
    identity, are recorded (``lifecycle.identity_bound``). Something under its names that is not its own,
    or an unreadable cluster, records nothing: the record stays ``blocked`` for an operator. Run only on
    the operator's confirmation that the cluster was not replaced since these records were made
    (``apply``); without it, nothing is written and the findings are reported.
    """

    findings: list[BindingFinding] = []
    if adapter.manages_workloads is not True:
        return findings
    kinds = (*INTERACTIVE_SESSION_TYPES, "headless")
    rows = (
        (
            await db.execute(
                select(NotebookSession)
                .where(
                    NotebookSession.session_type.in_(kinds),
                    func.jsonb_extract_path_text(
                        NotebookSession.provider_metadata, "lifecycle", "cluster_instance"
                    ).is_(None),
                    # Not finished, or the one recovery rule (``WORK_REMAINS_SQL``: a save owed or a cleanup
                    # not complete; a record blocked for want of identity is what this step unblocks).
                    or_(NotebookSession.status.notin_(FINISHED), text(WORK_REMAINS_SQL)),
                )
                .order_by(NotebookSession.id)
            )
        )
        .scalars()
        .all()
    )
    for ns in rows:
        # The row as read: the binding applies only if it is still exactly this when written, whichever
        # objects are found live (an absent object keeps the UID known for it).
        read_lifecycle = dict((ns.provider_metadata or {}).get("lifecycle") or {})
        snapshot = {"ref": ns.compute_job_ref, **{key: read_lifecycle.get(key) for key in UID_KEYS}}
        if ns.session_type == "headless":
            from app.services.notebook_execution_service import _workload

            workload = _workload(ns)
        else:
            workload, why = adapter.resolve_workload(ns)
            if workload is None:
                findings.append(BindingFinding(ns.id, ns.session_type, "foreign", why or "no verifiable identity"))
                continue
        found = await adapter.read_owned_identity(workload)
        state = found.state
        if state not in ("bound", "nothing"):
            findings.append(BindingFinding(ns.id, ns.session_type, state or "unreadable"))
            continue
        binding = {
            "cluster_instance": found.cluster_instance,
            "identity_bound": {"by": "upgrade", "at": datetime.now(timezone.utc).isoformat()},
            # Only what was not known: a known UID is kept (a survivor's was verified to match it).
            **{key: getattr(found, key) for key in UID_KEYS if getattr(found, key) and not snapshot[key]},
        }
        if apply and not await _bind_once(db, ns, binding, snapshot):
            # Bound (or launched) by something else since this step read it: the newer identity stands.
            findings.append(BindingFinding(ns.id, ns.session_type, "changed", "its identity was recorded meanwhile"))
            continue
        findings.append(BindingFinding(ns.id, ns.session_type, state))
    if apply:
        await db.commit()
    return findings


async def _bind_once(db: AsyncSession, ns, binding: dict, snapshot: dict) -> bool:
    """Record an upgrade binding only while no instance is recorded and the row is still as read (``snapshot``:
    its workload reference and known UIDs), in one statement; reopen a cleanup that is blocked only for want
    of identity, as stored at that moment (a Stop meanwhile included; an owed save is kept)."""
    import json

    from sqlalchemy import text

    await db.flush()
    result = await db.execute(
        text(
            "UPDATE compute_sessions SET provider_metadata = COALESCE(provider_metadata, '{}'::jsonb) "
            "|| jsonb_build_object('lifecycle', COALESCE(provider_metadata -> 'lifecycle', '{}'::jsonb) "
            "|| CAST(:binding AS jsonb) "
            "|| CASE WHEN provider_metadata #>> '{lifecycle,cleanup,state}' = 'blocked' "
            "AND provider_metadata #>> '{lifecycle,cleanup,detail}' = :detail "
            "THEN jsonb_build_object('cleanup', (provider_metadata #> '{lifecycle,cleanup}') "
            '|| \'{"state": "pending", "detail": null}\'::jsonb) ELSE \'{}\'::jsonb END) '
            "WHERE id = :id AND organization_id = :org "
            "AND provider_metadata #>> '{lifecycle,cluster_instance}' IS NULL "
            # Still the row that was read: the same workload reference and the same known UIDs.
            "AND compute_job_ref IS NOT DISTINCT FROM CAST(:ref AS text) "
            + " ".join(
                f"AND provider_metadata #>> '{{lifecycle,{key}}}' IS NOT DISTINCT FROM CAST(:{key} AS text)"
                for key in UID_KEYS
            )
        ),
        {
            "binding": json.dumps(binding),
            "detail": IDENTITY_STEP_DETAIL,
            "id": ns.id,
            "org": ns.organization_id,
            "ref": snapshot["ref"],
            **{key: snapshot[key] for key in UID_KEYS},
        },
    )
    return bool(result.rowcount)
