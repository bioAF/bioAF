"""Host maintenance admission (dec-sec step 00): a durable "no new host-dependent work" flag.

While a maintenance operation prepares to take the application host down, new launches (Work Nodes,
notebooks, pipeline runs, reference imports, image builds, deployments, URL imports, and the automatic
launchers that use the same admission points) are refused at ``runtime.require_admission``. Saves,
stops, completion, upload settlement and recovery are not admission points and keep working.

The flag lives in ``platform_config`` (``host_maintenance_admission``) so a restart keeps it closed; each
process mirrors it in memory, refreshed by a periodic job and on every change made in-process. Only the
operation that closed admission may reopen it.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone

from sqlalchemy.ext.asyncio import AsyncSession

from app.platform.platform_config_service import PlatformConfigService

logger = logging.getLogger("bioaf.host_maintenance_admission")

KEY = "host_maintenance_admission"
REFUSAL = "Host maintenance is about to start, so new work cannot start now. Saving and stopping work still works."

# What every signed-in user sees while maintenance holds admission (wording subject to the UI review).
NOTICE = (
    "bioAF server maintenance is starting soon. New work cannot be started now; save your work. "
    "bioAF will be unavailable during the maintenance and returns when it finishes."
)

_closed_operation: str | None = None


class MaintenanceAdmissionClosed(RuntimeError):
    """New host-dependent work is refused while host maintenance prepares or runs."""

    def __init__(self, kind: str, operation_id: str) -> None:
        super().__init__(f"{kind} refused: host maintenance {operation_id}")
        self.kind = kind
        self.operation_id = operation_id


class OperationMismatch(RuntimeError):
    """Another maintenance operation holds admission."""


def closed_operation() -> str | None:
    return _closed_operation


def forget() -> None:
    """Drop the in-memory mirror (tests; a fresh process)."""
    global _closed_operation
    _closed_operation = None


def check(kind: str) -> None:
    """Raise if host maintenance has closed admission (called by ``runtime.require_admission``)."""
    if _closed_operation is not None:
        raise MaintenanceAdmissionClosed(kind, _closed_operation)


async def current(session: AsyncSession) -> dict | None:
    raw = await PlatformConfigService.get(session, KEY)
    try:
        value = json.loads(raw) if raw else None
    except ValueError:
        # An unreadable record keeps admission closed under a placeholder: unknown is never "open".
        return {"operation_id": "unreadable"}
    return value if isinstance(value, dict) and value.get("operation_id") else None


async def refresh(session: AsyncSession) -> None:
    global _closed_operation
    record = await current(session)
    _closed_operation = record["operation_id"] if record else None


async def close(session: AsyncSession, operation_id: str) -> None:
    global _closed_operation
    record = await current(session)
    if record and record["operation_id"] != operation_id:
        raise OperationMismatch(record["operation_id"])
    if not record:
        await PlatformConfigService.set(
            session,
            KEY,
            json.dumps({"operation_id": operation_id, "since": datetime.now(timezone.utc).isoformat()}),
        )
        logger.info("host maintenance admission closed", extra={"operation_id": operation_id})
    _closed_operation = operation_id


async def reopen(session: AsyncSession, operation_id: str) -> None:
    global _closed_operation
    record = await current(session)
    if record and record["operation_id"] != operation_id:
        raise OperationMismatch(record["operation_id"])
    if record:
        await PlatformConfigService.set(session, KEY, None)
        logger.info("host maintenance admission reopened", extra={"operation_id": operation_id})
    _closed_operation = None
