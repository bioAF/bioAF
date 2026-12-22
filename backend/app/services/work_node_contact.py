"""How the backend reaches a Work Node: the one owner of "which instance, at which address".

Every contact (the liveness and policy report, the save, the checks before deletion) starts from one read of
the bound instance (``observe_instance``): only the instance this launch made (its immutable ID, session and
launch labels), only while it is running, and only over the route the launch recorded. A private-route node
is reached at its internal address and never retried over its public one. The SSH exchange itself is
``node_ssh``'s, with the node's recorded host key and the backend's sync key.
"""

from __future__ import annotations

import logging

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


async def reachable(adapter, binding: dict) -> tuple[str | None, str | None]:
    """(address, None) when the bound instance may be contacted, else (None, the report outcome why not)."""
    if getattr(adapter, "is_local", False) is True:
        return None, REPORT_UNAVAILABLE  # a simulated node has nothing to contact
    observation = await adapter.observe_instance(binding)
    if observation.state == "unknown":
        return None, REPORT_UNAVAILABLE
    if observation.state == "absent" or not observation.identity_matches:
        return None, REPORT_MISMATCH  # another instance, or none: never contacted
    if observation.state != "running":
        return None, REPORT_UNREACHABLE
    address = route_address(observation, binding.get("sync_route"))
    if not address:
        return None, REPORT_UNREACHABLE
    return address, None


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
