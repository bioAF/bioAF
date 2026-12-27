"""How the backend reaches a Work Node: the one owner of "which instance, at which address".

Every contact (the liveness and policy report, the save, the checks before deletion) starts from one read of
the bound instance (``observe_instance``): only the instance this launch made (its immutable ID, session and
launch labels), only while it is running, and only over the route the launch recorded. A private-route node
is reached at its internal address and never retried over its public one. The SSH exchange itself is
``node_ssh``'s, with the node's recorded host key and the backend's sync key.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from app.adapters.models import NodeReportResult
from app.adapters.work_nodes.node_ssh import (
    REPORT_MISMATCH,
    REPORT_REPORTED,
    REPORT_UNAVAILABLE,
    REPORT_UNREACHABLE,
    NodeSyncError,
    read_node_report,
    report_error_outcome,
)

logger = logging.getLogger("bioaf.work_nodes")

PRIVATE_ROUTE = "private-v1"


def route_address(observation, sync_route: str | None) -> str | None:
    """The address the recorded route uses: internal for the private route, public otherwise."""
    return observation.internal_address if sync_route == PRIVATE_ROUTE else observation.external_address


@dataclass(frozen=True)
class Contact:
    """One read of the bound instance and what it allows: ``address`` set when it may be contacted, else
    ``refused`` (the report outcome why not). ``observation`` is the read itself, for a caller (Stop) that
    also decides from the instance's state."""

    observation: object
    address: str | None
    refused: str | None


async def contact(adapter, binding: dict) -> Contact:
    """The one decision of whether, and where, the bound instance may be contacted (report, save, the checks
    before deletion): only the recorded target (``target_mismatch``), only while running, only over the
    recorded route."""
    from app.platform.work_node_inventory import InstanceObservation

    if adapter.is_local:
        return Contact(InstanceObservation(state="running"), None, REPORT_UNAVAILABLE)  # nothing to contact
    from app.services.work_node_lifecycle import observe_bound

    from app.services.work_node_lifecycle import adopt_observed

    observation = await observe_bound(adapter, binding)  # the one observation owner (its evidence persisted)
    # Judged on the evidence as this observation's own guarded writes left it (an interrupted read it took over, or
    # evidence it persisted): anything another worker wrote meanwhile already made it unknown.
    binding = adopt_observed(binding, observation)
    if observation.state == "unknown":
        return Contact(observation, None, REPORT_UNAVAILABLE)
    if observation.state == "absent" or not observation.identity_matches:
        return Contact(observation, None, REPORT_MISMATCH)  # another instance, or none: never contacted
    from app.platform.work_node_evidence import observation_authorizes

    if not observation_authorizes(binding, observation):
        # Deleted, being deleted, or with unreadable deletion history: never contacted (the one authority rule).
        return Contact(observation, None, REPORT_UNAVAILABLE)
    if observation.state != "running":
        return Contact(observation, None, REPORT_UNREACHABLE)
    address = route_address(observation, binding.get("sync_route"))
    if not address:
        return Contact(observation, None, REPORT_UNREACHABLE)
    return Contact(observation, address, None)


async def reachable(adapter, binding: dict) -> tuple[str | None, str | None]:
    """(address, None) when the bound instance may be contacted, else (None, the report outcome why not)."""
    seen = await contact(adapter, binding)
    return seen.address, seen.refused


async def read_report(
    adapter, binding: dict, *, sync_private_key: str | None, host_public_key: str | None, timeout: float = 15
) -> NodeReportResult:
    """The node's liveness and policy report, read from the bound instance over its recorded route."""
    address, refused = await reachable(adapter, binding)
    if address is None:
        return NodeReportResult(outcome=refused or REPORT_UNAVAILABLE)
    try:
        report = await read_node_report(
            address, sync_private_key=sync_private_key, host_public_key=host_public_key, timeout=timeout
        )
    except NodeSyncError as exc:
        logger.info("Work node report for session %s failed: %s", binding.get("session_id"), type(exc).__name__)
        return NodeReportResult(outcome=report_error_outcome(exc))
    return NodeReportResult(
        outcome=REPORT_REPORTED,
        ssh_policy_status=report.ssh_policy_status,
        transport=report.transport.as_dict() if report.transport else None,
    )
