"""Migration 163: the UID of each viewer attempt's own key Secret (additive; the downgrade drops the column)."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text

_PATH = Path(__file__).resolve().parent.parent / "alembic" / "versions" / "163_cellxgene_viewer_key_secret_uid.py"


def _run(sync_conn, step):
    spec = importlib.util.spec_from_file_location("migration_163", _PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with Operations.context(MigrationContext.configure(sync_conn)):
        getattr(module, step)()


async def _columns(session) -> set[str]:
    rows = await session.execute(
        text(
            "SELECT column_name FROM information_schema.columns WHERE table_name = 'cellxgene_viewer_workloads' "
            "AND table_schema = current_schema()"
        )
    )
    return {r[0] for r in rows}


@pytest.mark.asyncio
async def test_the_key_secret_uid_column_is_added_and_removed(session):
    assert "key_secret_uid" in await _columns(session)
    conn = await session.connection()
    await conn.run_sync(_run, "downgrade")
    assert "key_secret_uid" not in await _columns(session)
    await conn.run_sync(_run, "upgrade")
    assert "key_secret_uid" in await _columns(session)
