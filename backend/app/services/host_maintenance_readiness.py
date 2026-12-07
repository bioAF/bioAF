"""Host maintenance readiness (dec-sec step 00): is anything still running that the host outage would harm?

Each category is ``clear``, ``blocking`` (with a count and plain item labels) or ``unknown`` (it could not
be checked). Unknown is never clear: maintenance waits or refuses. Readiness runs in the serving process
so it also sees in-process work (``TaskOwner.busy()``). Labels name kinds and record IDs, never secrets.

Remote workloads (Work Nodes, notebooks, pipeline runs) are blocking while active: none has been verified
to survive a long application outage, so maintenance waits for their owners to save and stop them.
"""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.runtime import TaskOwner

SNAPSHOT_FILE = "host-maintenance-readiness.json"
WORK_NODE_ACTIVE = ("pending", "starting", "running", "stopping", "stop_failed")
NOTEBOOK_ACTIVE = ("pending", "starting", "running", "idle")
PIPELINE_ACTIVE = ("pending", "running")
MAX_ITEMS = 20
# The maintenance watch job itself is not work the outage would harm.
_SELF_ROLES = {"host-maintenance-watch"}


@dataclass(frozen=True)
class Category:
    name: str
    state: str  # clear | blocking | unknown
    count: int = 0
    items: list[str] = field(default_factory=list)
    reason: str | None = None


@dataclass(frozen=True)
class Readiness:
    categories: list[Category]

    @property
    def ready(self) -> bool:
        return all(c.state == "clear" for c in self.categories)


def _rows(name: str, labels: list[str]) -> Category:
    if not labels:
        return Category(name, "clear")
    return Category(name, "blocking", count=len(labels), items=labels[:MAX_ITEMS])


async def _work_nodes(session: AsyncSession, inventory: Callable[[], Awaitable[list]]) -> Category:
    from app.models.notebook_session import ComputeSession
    from app.platform.work_node_inventory import InventoryUnavailable

    rows = (
        await session.execute(
            select(ComputeSession.id, ComputeSession.status).where(
                ComputeSession.session_type == "ssh", ComputeSession.status.in_(WORK_NODE_ACTIVE)
            )
        )
    ).all()
    labels = [f"Work Node session {r.id} ({r.status})" for r in rows]
    known = {str(r.id) for r in rows}
    from app.platform.platform_config_service import PlatformConfigService

    if await PlatformConfigService.get(session, "compute_deployed") != "true":
        # No compute is deployed, so the provider has no Work Node instances to list (and cannot answer).
        return _rows("work_nodes", labels)
    try:
        instances = await inventory()
    except InventoryUnavailable:
        return Category("work_nodes", "unknown", reason="provider_inventory_unavailable")
    except Exception:
        return Category("work_nodes", "unknown", reason="provider_inventory_failed")
    labels += [f"Work Node instance {i.name}" for i in instances if i.session_id not in known]
    return _rows("work_nodes", labels)


async def _notebooks(session: AsyncSession) -> Category:
    from app.models.notebook_session import ComputeSession

    rows = (
        await session.execute(
            select(ComputeSession.id, ComputeSession.status).where(
                ComputeSession.session_type != "ssh", ComputeSession.status.in_(NOTEBOOK_ACTIVE)
            )
        )
    ).all()
    return _rows("notebooks", [f"Notebook session {r.id} ({r.status})" for r in rows])


async def _pipeline_runs(session: AsyncSession) -> Category:
    from app.models.pipeline_run import PipelineRun

    rows = (
        await session.execute(select(PipelineRun.id, PipelineRun.status).where(PipelineRun.status.in_(PIPELINE_ACTIVE)))
    ).all()
    return _rows("pipeline_runs", [f"Pipeline run {r.id} ({r.status})" for r in rows])


async def _infrastructure(session: AsyncSession) -> Category:
    from app.services.infrastructure_operations import active_operation

    operation = await active_operation(session)
    if operation is None:
        return Category("infrastructure_operations", "clear")
    return _rows("infrastructure_operations", [f"Infrastructure operation {operation.id} ({operation.status})"])


async def _environment_builds(session: AsyncSession) -> Category:
    from app.models.environment_version import EnvironmentVersion

    count = (await session.execute(select(func.count()).where(EnvironmentVersion.status == "building"))).scalar_one()
    return _rows("environment_builds", [f"Environment build ({n + 1} of {count})" for n in range(count)])


async def _storage_writers(session: AsyncSession) -> Category:
    from app.services.storage_write_admission import outstanding_writers

    writers = await outstanding_writers(session)
    return _rows("storage_writers", [f"{w.kind} upload {w.upload_id} ({w.state})" for w in writers])


def _background(owner: TaskOwner | None) -> Category:
    if owner is None:
        return Category("background_work", "unknown", reason="no_task_owner")
    return _rows("background_work", [f"Background work: {role}" for role in owner.busy() if role not in _SELF_ROLES])


def _restore_review() -> Category:
    from app.services.backup_service import _restore_state

    if _restore_state.get("active") or _restore_state.get("phase") not in ("idle", None):
        return _rows("restore_review", ["Database restore review"])
    return Category("restore_review", "clear")


async def assess(
    session: AsyncSession,
    *,
    owner: TaskOwner | None,
    inventory: Callable[[], Awaitable[list]],
) -> Readiness:
    categories = [
        await _work_nodes(session, inventory),
        await _notebooks(session),
        await _pipeline_runs(session),
        await _infrastructure(session),
        await _environment_builds(session),
        await _storage_writers(session),
        _background(owner),
        _restore_review(),
    ]
    return Readiness(categories)


def as_dict(result: Readiness) -> dict:
    return {
        "ready": result.ready,
        "categories": [
            {"name": c.name, "state": c.state, "count": c.count, "items": c.items, "reason": c.reason}
            for c in result.categories
        ],
    }


def write_snapshot(operation_id: str, result: Readiness) -> None:
    """Publish readiness for the host agent (update-status/, 0644, atomic)."""
    from app.config import settings

    payload = {
        "schema": 1,
        "operation_id": operation_id,
        "computed_at": datetime.now(timezone.utc).isoformat(),
        **as_dict(result),
    }
    directory = settings.update_status_dir
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".host-maintenance-readiness.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, sort_keys=True)
            handle.write("\n")
        os.chmod(tmp, 0o644)
        os.replace(tmp, os.path.join(directory, SNAPSHOT_FILE))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


async def default_inventory() -> list:
    """The configured Work Node provider's inventory; simulated compute has none."""
    from app.adapters.registry import get_work_node_adapter
    from app.config import settings
    from app.platform.work_node_inventory import InventoryUnavailable
    from app.settings_contract import is_simulated

    if is_simulated(settings.compute_mode):
        return []
    try:
        adapter = get_work_node_adapter()
        await adapter.load_config(force=True)
    except Exception as exc:
        raise InventoryUnavailable(type(exc).__name__) from exc
    return await adapter.inventory_instances()


async def watch(session: AsyncSession) -> None:
    """One pass of the maintenance watch job: mirror admission; while it is closed, publish readiness."""
    from app import runtime
    from app.services import host_maintenance_admission

    await host_maintenance_admission.refresh(session)
    operation = host_maintenance_admission.closed_operation()
    if operation is None:
        return
    result = await assess(session, owner=runtime.current_owner(), inventory=default_inventory)
    write_snapshot(operation, result)
