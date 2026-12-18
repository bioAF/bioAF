"""Migration 162: private cellxgene viewer workload records; a downgrade never loses an unreleased viewer.

An earlier release has no record of what a publication created, so the downgrade refuses while any
recorded viewer is not confirmed released (it would be the only reference to a live listener).
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text

_PATH = Path(__file__).resolve().parent.parent / "alembic" / "versions" / "162_cellxgene_viewer_workloads.py"


def _run(sync_conn, step):
    spec = importlib.util.spec_from_file_location("migration_162", _PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with Operations.context(MigrationContext.configure(sync_conn)):
        getattr(module, step)()


async def _record(session, admin_user, state):
    await session.execute(
        text(
            "INSERT INTO cellxgene_viewer_workloads (organization_id, publication_id, attempt, namespace, "
            "deployment_name, service_name, state) VALUES (:org, 7, 'a1', 'bioaf-cellxgene', 'cellxgene-7', "
            "'cellxgene-7', :state)"
        ).bindparams(org=admin_user.organization_id, state=state)
    )
    await session.flush()


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["creating", "observing", "serving", "releasing", "retained"])
async def test_a_downgrade_refuses_while_a_viewer_is_not_confirmed_released(session, admin_user, state):
    await _record(session, admin_user, state)
    conn = await session.connection()
    with pytest.raises(RuntimeError, match="not confirmed released"):
        await conn.run_sync(_run, "downgrade")


@pytest.mark.asyncio
async def test_a_downgrade_with_only_released_viewers_succeeds_and_the_upgrade_restores_it(session, admin_user):
    await _record(session, admin_user, "released")
    conn = await session.connection()
    await conn.run_sync(_run, "downgrade")
    gone = (await session.execute(text("SELECT to_regclass('cellxgene_viewer_workloads') IS NULL"))).scalar_one()
    assert gone is True
    await conn.run_sync(_run, "upgrade")
    columns = {
        r[0]
        for r in await session.execute(
            text(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_name = 'cellxgene_viewer_workloads' AND table_schema = current_schema()"
            )
        )
    }
    assert {"attempt", "cluster_instance", "deployment_uid", "service_uid", "state", "cleanup_cause"} <= columns
