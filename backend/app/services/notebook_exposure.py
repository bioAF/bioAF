"""Containment of notebook sessions launched before the protected gateway (plan 03.5F, owner decision 3).

Those sessions have a public LoadBalancer Service and no notebook authentication. The preferred
containment blocks that ingress while preserving the workload and storage: the session's own
(ownership-verified) Service is changed to ClusterIP, replaced only if unchanged since it was read.
Nothing is deleted or stopped. The old Pods also hold the namespace's Kubernetes credential, which
cannot be removed in place, so the report marks them for save (Stop) and relaunch.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.notebooks.readiness import INTERACTIVE_SESSION_TYPES
from app.models.notebook_session import NotebookSession

logger = logging.getLogger("bioaf.notebook_exposure")

# Sessions whose resources may still exist and be reachable.
POSSIBLY_LIVE = ("pending", "starting", "running", "idle", "stopping")


@dataclass
class ExposureFinding:
    session_id: int
    user_id: int
    service_name: str
    # True: public listener; False: none; None: could not be read.
    exposed: bool | None
    contained: bool
    relaunch_needed: bool
    detail: str


async def contain_exposed_sessions(session: AsyncSession, adapter, *, apply: bool) -> list[ExposureFinding]:
    rows = (
        (
            await session.execute(
                select(NotebookSession)
                .where(
                    NotebookSession.session_type.in_(INTERACTIVE_SESSION_TYPES),
                    NotebookSession.status.in_(POSSIBLY_LIVE),
                )
                .order_by(NotebookSession.id)
            )
        )
        .scalars()
        .all()
    )
    from app.services.notebook_lifecycle import bind_identity

    findings: list[ExposureFinding] = []
    for ns in rows:
        workload, why = adapter.resolve_workload(ns)
        if workload is None:
            findings.append(ExposureFinding(ns.id, ns.user_id, "", None, False, True, f"workload not resolved ({why})"))
            continue
        # The shared identity decision, always strict here: only a Service under its recorded UID, on its
        # recorded cluster, is ever read as the session's own or changed.
        state, bound, why = await bind_identity(adapter, (ns.provider_metadata or {}).get("lifecycle") or {}, workload)
        if state != "ok" or bound is None:
            findings.append(ExposureFinding(ns.id, ns.user_id, workload.service_name, None, False, True, why))
            continue
        observed = await adapter.inspect_exposure(bound.model_copy(update={"strict": True}), apply=apply)
        exposed, contained, relaunch, detail = (
            observed.exposed,
            observed.contained,
            observed.relaunch_needed,
            observed.detail,
        )
        if contained:
            ns.access_url = None
            ns.proxy_url = None
            ns.provider_metadata = {
                **(ns.provider_metadata or {}),
                "exposure": {"contained_at": datetime.now(timezone.utc).isoformat(), "service": "ClusterIP"},
            }
            logger.info("Notebook session %s: public listener removed (containment)", ns.id)
        findings.append(ExposureFinding(ns.id, ns.user_id, workload.service_name, exposed, contained, relaunch, detail))
    await session.flush()
    return findings
