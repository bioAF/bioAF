"""Verify a Work Node's SSH host identity independently of the application (step 11, stage 5.3).

For an installation operator when bioAF is down, with existing read-only cloud permissions. The
trusted record is either the database's committed binding (``BINDING_QUERY``, when PostgreSQL is
readable) or, with the database down too, the provider's authenticated record of the original
creation (CloudTrail's RunInstances event, or the GCE zonal insert operation). The current instance
must then agree with that record on its immutable ID, installation, session, owner and launch, and
publish a host key whose fingerprint matches. Anything missing, altered, ambiguous or unreadable
refuses verification. The result is shown to the authorized scientist to compare with SSH before
login; it never authorizes a backend action or replaces the backend's pin. Raw instance metadata,
user data, startup scripts and audit events are never returned.
"""

from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.work_nodes.host_verification import Verification, verify_ec2, verify_gce

__all__ = ["BINDING_QUERY", "Verification", "binding_from_database", "verify_ec2", "verify_gce"]

# The exact read-only projection the runbook uses (parameters :org, :id, :owner). It selects only the
# recorded target and the public host key, and one journal field; never a secret or the documents.
BINDING_QUERY = (
    "SELECT gce_instance_name AS instance_name, gce_zone AS zone, gce_project_id AS location, "
    "provider_instance_id, launch_attempt_id, id AS session_id, user_id, host_public_key, "
    "provider_metadata #>> '{allocation,native_type}' AS native_type "
    "FROM compute_sessions "
    "WHERE organization_id = :org AND id = :id AND user_id = :owner AND session_type = 'ssh'"
)


async def binding_from_database(
    session: AsyncSession, *, organization_id: int, session_id: int, owner_user_id: int
) -> dict | None:
    """The committed binding of one SSH session of ``owner_user_id`` in ``organization_id``, or None."""
    row = (
        (await session.execute(text(BINDING_QUERY), {"org": organization_id, "id": session_id, "owner": owner_user_id}))
        .mappings()
        .one_or_none()
    )
    return dict(row) if row is not None else None
