"""The private route the backend uses to save Work Node outputs (plan 03B).

GCP: Work Nodes launch on the application VM's own network. A backend-managed firewall rule
allows tcp:22 only from the application VM's primary internal IPv4 address (a single /32,
discovered from authenticated provider metadata, never typed) to the installation's backend-sync
tag at priority 800. No source tag or service account identifies the backend. A replacement
application VM moves the rule to its new address on the next launch.

AWS: the compute module peers the dedicated compute VPC with the application VPC and provides a
backend-sync security group referencing the application's group. Until that deployment exists,
new nodes keep the existing public route; that is the supported earlier generation, not a fallback.

A failed private route stops the launch with a plain message; it never switches to public sync.
"""

from __future__ import annotations

import logging

from app.exceptions import ValidationError

logger = logging.getLogger("bioaf.backend_sync_route")

SYNC_TAG = "bioaf-backend-sync"
SYNC_RULE = "bioaf-work-node-sync-from-app"
SYNC_PRIORITY = 800
PRIVATE_ROUTE = "private-v1"
PUBLIC_ROUTE = "public"
ROUTE_FAILED = (
    "bioAF could not prepare the private connection it uses to save this work node's files, so the work "
    "node was not launched. Ask an administrator to check bioAF's cloud permissions."
)


def _sync_route():
    from app.adapters.host_network.sync_route import SyncRouteNames

    return SyncRouteNames(
        tag=SYNC_TAG, rule=SYNC_RULE, priority=SYNC_PRIORITY, private=PRIVATE_ROUTE, public=PUBLIC_ROUTE
    )


def _simulated() -> bool:
    from app.config import settings
    from app.settings_contract import is_simulated

    return is_simulated(settings.compute_mode)


async def ensure_backend_sync_route(session) -> dict:
    if _simulated():
        return {"route": PUBLIC_ROUTE}
    from app.services.ssh_recovery import RecoveryError, current_host_identity

    try:
        identity = await current_host_identity(session)
    except RecoveryError:
        raise ValidationError(ROUTE_FAILED) from None
    # Each provider prepares its own private route (its mechanics, behind the host network BAL); the policy
    # around it (simulated mode, the host identity, a failure never falling back to public) is shared.
    from app.adapters.host_network.sync_route import RouteUnavailable, prepare_private_route

    try:
        return await prepare_private_route(session, identity, _sync_route())
    except RouteUnavailable:
        raise ValidationError(ROUTE_FAILED) from None
