"""Migration 160: private task cleanup records; a downgrade never discards unfinished work.

An earlier release neither retries these records nor knows the completion work they hold, so the
downgrade refuses while any is pending or owes completion work (review of 1048be28, rollback gap).
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text

_PATH = Path(__file__).resolve().parent.parent / "alembic" / "versions" / "160_pipeline_task_cleanups.py"


def _run(sync_conn, step):
    spec = importlib.util.spec_from_file_location("migration_160", _PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with Operations.context(MigrationContext.configure(sync_conn)):
        getattr(module, step)()


async def _run_row(session, admin_user, status="cancelled") -> int:
    return (
        await session.execute(
            text(
                "INSERT INTO pipeline_runs (organization_id, pipeline_name, status) VALUES (:org, 'nf', :st) RETURNING id"
            ).bindparams(org=admin_user.organization_id, st=status)
        )
    ).scalar_one()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "state, completion, job_may_run",
    [("pending", False, False), ("done", True, False), ("abandoned", False, True), ("abandoned", False, False)],
    ids=["pending", "completion owed", "abandoned with a Job that may run", "abandoned with tasks unverified"],
)
async def test_a_downgrade_refuses_while_cleanup_work_is_unfinished(
    session, admin_user, state, completion, job_may_run
):
    run_id = await _run_row(session, admin_user)
    await session.execute(
        text(
            "INSERT INTO pipeline_task_cleanups (run_id, state, stop_job, completion_pending, job_may_run) "
            "VALUES (:r, :s, true, :c, :j)"
        ).bindparams(r=run_id, s=state, c=completion, j=job_may_run)
    )
    await session.flush()
    conn = await session.connection()
    with pytest.raises(RuntimeError, match="unfinished"):
        await conn.run_sync(_run, "downgrade")
    count = (await session.execute(text("SELECT count(*) FROM pipeline_task_cleanups"))).scalar_one()
    assert count == 1


@pytest.mark.asyncio
async def test_a_downgrade_with_only_finished_records_succeeds_and_the_upgrade_restores_the_table(session, admin_user):
    run_id = await _run_row(session, admin_user)
    await session.execute(
        text("INSERT INTO pipeline_task_cleanups (run_id, state) VALUES (:r, 'done')").bindparams(r=run_id)
    )
    await session.flush()
    conn = await session.connection()
    await conn.run_sync(_run, "downgrade")
    exists = (await session.execute(text("SELECT to_regclass('pipeline_task_cleanups') IS NOT NULL"))).scalar_one()
    assert exists is False
    await conn.run_sync(_run, "upgrade")
    columns = {
        r[0]
        for r in await session.execute(
            text(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_name = 'pipeline_task_cleanups' AND table_schema = current_schema()"
            )
        )
    }
    assert {"completion_pending", "evidence", "job_may_run", "lease_until", "state", "stop_job"} <= columns
