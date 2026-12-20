"""The readiness pollers' write to a compute session row.

The notebook Kubernetes adapter and the GCE/EC2 work-node adapters each poll a session they just
launched and record the outcome. Their update was the same SQL three times; it lives here once.

Scoped by session id AND organization. The id comes from a row the server created, so this is not
a fix for a demonstrated exploit; it makes the organization boundary hold at the write as well,
for every poller, without trusting that a bare id still names the session the poller was started
for.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from sqlalchemy import text

logger = logging.getLogger("bioaf.adapters.session_status")


async def update_compute_session(
    session_factory,
    *,
    organization_id: int | None,
    session_id: int,
    status: str,
    access_url: str | None,
    failure_reason: str | None = None,
    failure_message: str | None = None,
) -> bool:
    """Write status/access_url (and the failure fields only when given). True if a row changed.

    Owns its transaction (a fresh session from ``session_factory``, committed here). Never raises:
    a poller has no caller to report to, so failures are logged.
    """
    if not session_factory:
        logger.warning("No session_factory, cannot update session %s", session_id)
        return False
    if organization_id is None:
        logger.warning("No organization for session %s; not updating it", session_id)
        return False

    params: dict = {"status": status, "url": access_url, "id": session_id, "org": organization_id}
    assignments = "status = :status, access_url = :url"
    if failure_reason is not None or failure_message is not None:
        # Only when set, so a row the service layer already explained is not clobbered.
        assignments += ", failure_reason = :reason, failure_message = :msg"
        params.update(reason=failure_reason, msg=failure_message)
    try:
        async with session_factory() as db:
            result = await db.execute(
                text(f"UPDATE compute_sessions SET {assignments} WHERE id = :id AND organization_id = :org"),
                params,
            )
            await db.commit()
    except Exception:
        logger.exception("Failed to update session %s in DB", session_id)
        return False
    if not result.rowcount:
        logger.warning("Session %s of organization %s not found; nothing updated", session_id, organization_id)
        return False
    logger.info(
        "Updated session %s: status=%s access_url=%s failure_reason=%s", session_id, status, access_url, failure_reason
    )
    return True


_UNSET = object()
# The one definition of a notebook workload's recorded identity: the cluster instance and the UID of every object
# its launch creates. Recording (a launch reply's ``identity_fill``, a partial launch, adoption, the upgrade step),
# claims (``notebook_lifecycle.Ownership``), workloads built from a record and every delete use exactly these.
IDENTITY_FIELDS = ("cluster_instance", "pod_uid", "service_uid", "access_secret_uid", "key_secret_uid")
# The recorded identity a late launch reply may fill (``identity_fill``) but never replace.
IDENTITY_KEYS = frozenset(IDENTITY_FIELDS)
# Evidence operators need, kept by every later cleanup write unless that write sets it itself: the work a
# Pod took with it, and where a home whose restore was never confirmed was saved.
# ``save_confirmed``: a save of the Pod's work was confirmed (``confirm_save``), as distinct from a cleanup that
# owed no save (nothing ran, or no Pod existed); a Pod first recorded later owes its save unless this is set.
EVIDENCE_KEYS = ("work_lost", "home_recovery_prefix", "save_confirmed")
_KEPT_EVIDENCE = (
    "jsonb_strip_nulls(jsonb_build_object("
    + ", ".join(f"'{key}', provider_metadata #> '{{lifecycle,cleanup,{key}}}'" for key in EVIDENCE_KEYS)
    + "))"
)


def _transition_statement(
    *,
    organization_id: int,
    session_id: int,
    expected_statuses: tuple[str, ...] | None,
    expected_job_ref: str | None,
    status: str | None,
    access_url,
    failure_reason: str | None,
    failure_message: str | None,
    lifecycle: dict | None,
    started_at=None,
    stopped_at=None,
    identity_fill: dict | None = None,
    claim: str | None = None,
    claim_cutoff: str | None = None,
    owes_none: bool = False,
    expected_pod_uid=_UNSET,
    confirm_save: bool = False,
    owe_save: bool = False,
    expected_instance=_UNSET,
    ownership: tuple[str, dict] | None = None,
):
    """The one conditional UPDATE every lifecycle transition uses (None when nothing to write).

    ``identity_fill`` records identity keys (``IDENTITY_KEYS``) only where none is stored at that moment: a
    late launch reply fills missing proof and never replaces a recorded UID or instance.

    A write made under a save or release claim names it: ``claim`` (its token, still the one stored) and
    ``claim_cutoff`` (the claim must have been taken at or after it: not expired). ``owes_none`` applies
    only while no save is owed (a release-only outcome); ``expected_pod_uid`` only while the recorded Pod
    UID is the one acted on. A displaced, expired or superseded worker's write applies to nothing.

    ``confirm_save`` records a confirmed save: the owed save is cleared unless one was recorded behind the
    saver while it held the claim (``save_again``), which stays owed for a later claimant. ``owe_save`` records
    a save as owed unless the stored record already confirmed one (decided by the statement, on the row)."""
    import json

    params: dict = {
        "id": session_id,
        "org": organization_id,
        "expected": list(expected_statuses or ()),
        "ref": expected_job_ref,
    }
    assignments: list[str] = []
    if status is not None:
        assignments.append("status = :status")
        params["status"] = status
    if access_url is not _UNSET:
        assignments.append("access_url = :url")
        params["url"] = access_url
    if started_at is not None:
        assignments.append("started_at = COALESCE(started_at, :started_at)")
        params["started_at"] = started_at
    if stopped_at is not None:
        assignments.append("stopped_at = :stopped_at")
        params["stopped_at"] = stopped_at
    if failure_reason is not None or failure_message is not None:
        assignments.append("failure_reason = :reason, failure_message = :msg")
        params.update(reason=failure_reason, msg=failure_message)
    merged = ""
    if lifecycle:
        rest = {k: v for k, v in lifecycle.items() if k != "cleanup"}
        merged = "COALESCE(provider_metadata -> 'lifecycle', '{}'::jsonb) || CAST(:lifecycle AS jsonb)"
        params["lifecycle"] = json.dumps(rest)
        if "cleanup" in lifecycle and confirm_save:
            if "save_outputs" in lifecycle["cleanup"]:
                raise ValueError("a confirmed save decides save_outputs itself")
            merged = (
                f"({merged}) || jsonb_build_object('cleanup', {_KEPT_EVIDENCE} || jsonb_build_object('save_outputs', "
                "COALESCE(provider_metadata #>> '{lifecycle,cleanup,save_again}', '') = 'true', "
                "'save_confirmed', true) || CAST(:cleanup AS jsonb))"
            )
            params["cleanup"] = json.dumps(lifecycle["cleanup"])
        elif "cleanup" in lifecycle:
            # An owed save survives every cleanup outcome unless the new record explicitly
            # confirms it (save_outputs: false). The rule lives here, in the one update every
            # writer uses, so concurrent writers cannot drop it.
            merged = (
                f"({merged}) || jsonb_build_object('cleanup', {_KEPT_EVIDENCE} || "
                "(CASE WHEN provider_metadata #>> '{lifecycle,cleanup,save_outputs}' = 'true' "
                "THEN jsonb_build_object('save_outputs', true) ELSE '{}'::jsonb END) "
                "|| CAST(:cleanup AS jsonb)"
                + (
                    " || jsonb_build_object('save_outputs', "
                    "COALESCE(provider_metadata #>> '{lifecycle,cleanup,save_outputs}', '') <> 'false')"
                    if owe_save
                    else ""
                )
                + ")"
            )
            params["cleanup"] = json.dumps(lifecycle["cleanup"])
    fill = verified_identity(identity_fill)
    if fill:
        merged = merged if lifecycle else "COALESCE(provider_metadata -> 'lifecycle', '{}'::jsonb)"
        merged = identity_fill_sql(merged, fill, params)
    if lifecycle or fill:
        assignments.append(
            f"provider_metadata = COALESCE(provider_metadata, '{{}}'::jsonb) || jsonb_build_object('lifecycle', {merged})"
        )
    if not assignments:
        return None
    status_clause = "AND status = ANY(:expected) " if expected_statuses is not None else ""
    guards = ""
    if claim is not None:
        guards += (
            " AND provider_metadata #>> '{lifecycle,save_claim,token}' = :claim_token"
            " AND provider_metadata #>> '{lifecycle,save_claim,at}' >= :claim_cutoff"
        )
        params.update(claim_token=claim, claim_cutoff=claim_cutoff or "")
    if owes_none:
        guards += " AND provider_metadata #>> '{lifecycle,cleanup,save_outputs}' IS DISTINCT FROM 'true'"
    if expected_pod_uid is not _UNSET:
        guards += (
            " AND provider_metadata #>> '{lifecycle,pod_uid}' IS NOT DISTINCT FROM CAST(:expected_pod_uid AS text)"
        )
        params["expected_pod_uid"] = expected_pod_uid
    if expected_instance is not _UNSET:
        guards += " AND provider_metadata #>> '{lifecycle,cluster_instance}' IS NOT DISTINCT FROM CAST(:expected_instance AS text)"
        params["expected_instance"] = expected_instance
    if ownership is not None:
        # The one lifecycle ownership rule (``notebook_lifecycle.Ownership``), as a condition and its parameters.
        condition, ownership_params = ownership
        guards += f" AND {condition}"
        params.update(ownership_params)
    sql = (
        f"UPDATE compute_sessions SET {', '.join(assignments)} "
        f"WHERE id = :id AND organization_id = :org {status_clause}"
        "AND compute_job_ref IS NOT DISTINCT FROM :ref" + guards
    )
    return text(sql), params


def verified_identity(identity: dict | None) -> dict:
    """The identity values a launch reported (``IDENTITY_FIELDS`` only, empty values dropped)."""
    fill = {k: v for k, v in (identity or {}).items() if v}
    unknown = set(fill) - IDENTITY_KEYS
    if unknown:
        raise ValueError(f"not identity keys: {sorted(unknown)}")
    return fill


def identity_fill_sql(merged: str, fill: dict, params: dict) -> str:
    """``merged`` (a lifecycle jsonb expression) with each ``fill`` value added only where none is stored: the one
    fill rule (a recorded UID or instance is never replaced)."""
    for key in sorted(fill):
        merged = (
            f"({merged}) || (CASE WHEN provider_metadata #>> '{{lifecycle,{key}}}' IS NULL "
            f"THEN jsonb_build_object('{key}', CAST(:fill_{key} AS text)) ELSE '{{}}'::jsonb END)"
        )
        params[f"fill_{key}"] = str(fill[key])
    return merged


ENDED_STATUSES = ("stopped", "failed", "completed")


async def record_identity(
    db,
    *,
    organization_id: int,
    session_id: int,
    identity: dict | None,
    owes_pod_work: bool = False,
    references: tuple[str | None, ...] = (),
) -> str:
    """The one guarded decision for a launch's result, complete or partial, whatever moved its record meanwhile:
    ``recorded``, ``unchanged`` (compatible, nothing new) or ``conflict``.

    Compatible only when the record still describes this launch: its workload reference is unset or one of
    ``references`` (the reference the launch was made under and the Pod name it reports), and every value the result
    reports (``identity``: the cluster instance and each UID) is either unrecorded or the same. A compatible result's
    values are recorded only where nothing is. On an ended record (``ENDED_STATUSES``) what was added needs settling:
    a cleanup left ``complete`` is reopened (``pending``); a Pod recorded only now owes its save when
    ``owes_pod_work`` (a headless run's results) unless a save was already confirmed (``cleanup.save_confirmed``);
    an operator's block stays a block (with the save recorded as owed). An incompatible result records nothing
    actionable: its evidence is kept for an operator (``lifecycle.launch_conflict``), never granted authority, and the
    launch window closes (its outcome is known; nothing more is adopted by labels)."""
    import json

    fill = verified_identity(identity)
    if not fill:
        return "unchanged"
    refs = [r for r in references if r]
    params: dict = {"id": session_id, "org": organization_id, "ended": list(ENDED_STATUSES), "refs": refs}
    compatible = " AND ".join(
        [
            "(compute_job_ref IS NULL OR compute_job_ref = ANY(CAST(:refs AS text[])))",
            *(
                f"(provider_metadata #>> '{{lifecycle,{key}}}' IS NULL "
                f"OR provider_metadata #>> '{{lifecycle,{key}}}' = CAST(:fill_{key} AS text))"
                for key in sorted(fill)
            ),
        ]
    )
    merged = identity_fill_sql("COALESCE(provider_metadata -> 'lifecycle', '{}'::jsonb)", fill, params)
    missing = " OR ".join(f"provider_metadata #>> '{{lifecycle,{key}}}' IS NULL" for key in sorted(fill))
    cleanup = "COALESCE(provider_metadata #> '{lifecycle,cleanup}', '{}'::jsonb)"
    blocked = "provider_metadata #>> '{lifecycle,cleanup,state}' = 'blocked'"
    new_pod = "provider_metadata #>> '{lifecycle,pod_uid}' IS NULL" if fill.get("pod_uid") else "false"
    owes = (
        f"({new_pod}) AND COALESCE(provider_metadata #>> '{{lifecycle,cleanup,save_confirmed}}', '') <> 'true'"
        if owes_pod_work
        else "false"
    )
    reopened = (
        f"CASE WHEN status = ANY(:ended) AND (({new_pod}) "
        "OR provider_metadata #>> '{lifecycle,cleanup,state}' = 'complete') "
        f"THEN jsonb_build_object('cleanup', {cleanup} "
        f"|| CASE WHEN {blocked} THEN '{{}}'::jsonb "
        "ELSE jsonb_build_object('state', 'pending', 'updated_at', CAST(:now AS text)) END "
        f"|| CASE WHEN {owes} THEN jsonb_build_object('save_outputs', true) ELSE '{{}}'::jsonb END) "
        "ELSE '{}'::jsonb END"
    )
    params["now"] = datetime.now(timezone.utc).isoformat()
    result = await db.execute(
        text(
            "UPDATE compute_sessions SET provider_metadata = COALESCE(provider_metadata, '{}'::jsonb) "
            f"|| jsonb_build_object('lifecycle', ({merged}) || {reopened}) "
            f"WHERE id = :id AND organization_id = :org AND {compatible} AND ({missing})"
        ),
        params,
    )
    if result.rowcount:
        logger.info("Session %s: a launch's verified identity recorded", session_id)
        return "recorded"
    held = await db.execute(
        text(f"SELECT {compatible} FROM compute_sessions WHERE id = :id AND organization_id = :org"), params
    )
    row = held.first()
    if row is None or row[0]:
        return "unchanged"
    evidence = {**fill, "pod_name": next((r for r in reversed(refs)), None), "at": params["now"]}
    await db.execute(
        text(
            "UPDATE compute_sessions SET provider_metadata = COALESCE(provider_metadata, '{}'::jsonb) "
            "|| jsonb_build_object('lifecycle', COALESCE(provider_metadata -> 'lifecycle', '{}'::jsonb) "
            "|| jsonb_build_object('launch_conflict', CAST(:evidence AS jsonb), 'late_launch_until', NULL)) "
            "WHERE id = :id AND organization_id = :org"
        ),
        {"id": session_id, "org": organization_id, "evidence": json.dumps(evidence)},
    )
    logger.warning(
        "Session %s: a launch result names another workload, cluster or UID than the one recorded; kept for an "
        "operator, nothing acted on",
        session_id,
    )
    return "conflict"


async def transition_in(db, **kwargs) -> bool:
    """One conditional lifecycle update in the caller's transaction (no commit). True if it applied.

    Applies only while the row is in ``expected_statuses`` (None: any status) under
    ``expected_job_ref``. ``lifecycle`` keys merge into ``provider_metadata.lifecycle`` and every
    other metadata key is kept; a ``cleanup`` entry keeps an owed save unless it sets
    ``save_outputs: False``.
    """
    kwargs.setdefault("access_url", _UNSET)
    for key in ("status", "failure_reason", "failure_message", "lifecycle", "started_at"):
        kwargs.setdefault(key, None)
    owes_pod_work = kwargs.pop("identity_owes_pod_work", False)
    reference = kwargs.pop("identity_reference", None)
    identity = kwargs.pop("identity_fill", None)
    if verified_identity(identity):
        # A launch's result goes through the one guarded decision first (``record_identity``), whether or not its
        # requested transition still applies; an incompatible result moves nothing.
        decided = await record_identity(
            db,
            organization_id=kwargs["organization_id"],
            session_id=kwargs["session_id"],
            identity=identity,
            owes_pod_work=owes_pod_work,
            references=(kwargs.get("expected_job_ref"), reference),
        )
        if decided == "conflict":
            return False
    statement = _transition_statement(**kwargs)
    if statement is None:
        return False
    result = await db.execute(*statement)
    return bool(result.rowcount)
