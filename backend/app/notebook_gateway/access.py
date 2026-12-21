"""The check every notebook gateway request and WebSocket passes (plan 03.5A).

A valid access credential is necessary but not sufficient: it must be unexpired and issued after the
user last signed out, and the database must still show the same owner, Organization, an active user
and a running session with the recorded Pod, and the cluster must
still show the Pod UID the grant was issued for. Anything else refuses; nothing here stops a session
or touches its files.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import select

from app.models.notebook_session import ComputeSession
from app.models.user import User
from app.services.notebook_access_grant import OPENABLE_STATES, OPENABLE_TYPES, AccessGrant

# Pod UID confirmations are reused this long, so an IDE's burst of requests is not a burst of API reads.
POD_CONFIRMATION_SECONDS = 30.0


@dataclass(frozen=True)
class SessionAccess:
    session_type: str
    # The IDE's own secret, added upstream only (None for sessions launched before the gateway).
    ide_secret: str | None
    # The verified destination (the shared access decision): the proxy reaches only this instance's Pod
    # with this UID.
    cluster_instance: str | None = None
    pod_uid: str | None = None
    # The complete verified workload (Organization, owner, type, recorded instance and Pod UID): every proxied
    # request re-applies the shared Pod rule to it (``NotebookProvider.proxy_client``), cached or not.
    workload: object | None = None


class PodConfirmations:
    def __init__(self, ttl: float = POD_CONFIRMATION_SECONDS):
        self._ttl = ttl
        self._seen: dict[tuple, tuple[str, float]] = {}

    async def uid(self, adapter, workload) -> str:
        # Keyed by the identity confirmed: a confirmation for another instance or recorded UID never applies.
        key = (workload.session_id, workload.namespace, workload.pod_name, workload.cluster_instance, workload.pod_uid)
        now = time.monotonic()
        hit = self._seen.get(key)
        if hit and now - hit[1] < self._ttl:
            return hit[0]
        uid = await adapter.live_pod_uid(workload)
        self._seen[key] = (uid, now)
        return uid


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


async def current_access(factory, adapter, grant: AccessGrant, confirmations: PodConfirmations) -> SessionAccess | None:
    async with factory() as session:
        row = (
            await session.execute(
                select(ComputeSession, User)
                .join(User, User.id == ComputeSession.user_id)
                .where(ComputeSession.id == grant.session_id)
            )
        ).first()
    if row is None:
        return None
    nb, user = row
    if grant.expires_at is not None and grant.expires_at <= datetime.now(timezone.utc):
        return None
    revoked = user.notebook_access_revoked_at
    if revoked is not None and (grant.issued_at is None or grant.issued_at <= _aware(revoked)):
        return None
    if (
        nb.organization_id != grant.organization_id
        or nb.user_id != grant.user_id
        or user.organization_id != grant.organization_id
        or user.status != "active"
        or nb.status not in OPENABLE_STATES
        or nb.session_type not in OPENABLE_TYPES
    ):
        return None
    from app.services.notebook_lifecycle import access_workload

    # The shared identity decision (the same as ticket issuance and terminal instructions).
    workload, _why = await access_workload(adapter, nb)
    if workload is None or (workload.namespace, workload.pod_name) != (grant.namespace, grant.pod_name):
        return None
    if workload.pod_uid and workload.pod_uid != grant.pod_uid:
        return None  # granted for another Pod than the one recorded now
    try:
        if await confirmations.uid(adapter, workload) != grant.pod_uid:
            return None
    except Exception:
        return None
    return SessionAccess(
        session_type=nb.session_type,
        ide_secret=nb.notebook_access_secret,
        cluster_instance=workload.cluster_instance,
        pod_uid=workload.pod_uid,
        workload=workload,
    )
