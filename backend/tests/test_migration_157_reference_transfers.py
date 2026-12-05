"""Migration 157: reference transfers get durable bindings and an import manifest.

Existing reference upload checkpoints are bound to the dataset whose file row names their object;
nothing else is invented (no operation token for legacy rows, so legacy ownership never authorizes
prefix cleanup). Data file and Lab Document checkpoints are untouched.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text

_PATH = Path(__file__).resolve().parent.parent / "alembic" / "versions" / "157_reference_transfers.py"
_CHECKPOINT_COLUMNS = ("reference_dataset_id", "reference_operation")
_TABLES = ("reference_transfer_operations", "reference_import_chunks")


def _run(sync_conn, step):
    spec = importlib.util.spec_from_file_location("migration_157", _PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with Operations.context(MigrationContext.configure(sync_conn)):
        getattr(module, step)()


async def _columns(session, table: str) -> set[str]:
    rows = await session.execute(
        text(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name = :t AND table_schema = current_schema()"
        ).bindparams(t=table)
    )
    return {r[0] for r in rows}


async def _tables(session) -> set[str]:
    rows = await session.execute(
        text("SELECT table_name FROM information_schema.tables WHERE table_schema = current_schema()")
    )
    return {r[0] for r in rows}


async def _checkpoint(session, cp_id, org, uri, purpose="reference", extra_cols="", extra_vals=""):
    await session.execute(
        text(
            "INSERT INTO upload_checkpoints (id, organization_id, kind, stage, filename, source_uri, reference, purpose"
            f"{extra_cols}) VALUES (:id, :org, 'session', 'issued', 'genome.fa', :uri, 'UPL-000000', :purpose"
            f"{extra_vals})"
        ).bindparams(id=cp_id, org=org, uri=uri, purpose=purpose)
    )


@pytest.mark.asyncio
async def test_legacy_reference_uploads_are_bound_to_their_dataset_and_nothing_else_is_invented(session, admin_user):
    org = admin_user.organization_id
    await session.commit()
    conn = await session.connection()
    await conn.run_sync(_run, "downgrade")
    assert not set(_CHECKPOINT_COLUMNS) & await _columns(session, "upload_checkpoints")
    assert "transfer_operation" not in await _columns(session, "reference_datasets")
    assert not set(_TABLES) & await _tables(session)

    dataset_id = (
        await session.execute(
            text(
                "INSERT INTO reference_datasets (organization_id, name, category, scope, version, gcs_prefix, status) "
                "VALUES (:org, 'GRCh38', 'genome', 'internal', 'v1', 'genome/grch38/v1/abcd1234/', 'uploading') "
                "RETURNING id"
            ).bindparams(org=org)
        )
    ).scalar_one()
    bound_uri = "gs://refs/genome/grch38/v1/abcd1234/genome.fa"
    await session.execute(
        text(
            "INSERT INTO reference_dataset_files (reference_dataset_id, filename, gcs_uri, storage_uri) "
            "VALUES (:ds, 'genome.fa', :uri, :uri)"
        ).bindparams(ds=dataset_id, uri=bound_uri)
    )
    await _checkpoint(session, "legacy-bound", org, bound_uri)
    await _checkpoint(session, "legacy-unmatched", org, "gs://refs/genome/other/v1/ffff0000/genome.fa")
    await _checkpoint(session, "legacy-file", org, bound_uri, purpose="file")
    conn = await session.connection()
    await conn.run_sync(_run, "upgrade")

    rows = (
        await session.execute(
            text("SELECT id, reference_dataset_id, reference_operation FROM upload_checkpoints ORDER BY id")
        )
    ).all()
    assert [tuple(r) for r in rows] == [
        ("legacy-bound", dataset_id, None),
        ("legacy-file", None, None),
        ("legacy-unmatched", None, None),
    ]
    assert set(_TABLES) <= await _tables(session)
    transfer = (
        await session.execute(
            text("SELECT transfer_operation FROM reference_datasets WHERE id = :id").bindparams(id=dataset_id)
        )
    ).scalar_one()
    assert transfer is None


@pytest.mark.asyncio
async def test_one_checkpoint_per_reference_output_file(session, admin_user):
    """Retries can never create two competing checkpoints for the same output of one operation."""
    org = admin_user.organization_id
    op_cols = ", reference_operation"
    op_vals = ", 'op-1'"
    await _checkpoint(session, "first", org, "gs://refs/a/op-1/genome.fa", extra_cols=op_cols, extra_vals=op_vals)
    await _checkpoint(session, "other-op", org, "gs://refs/a/op-2/genome.fa", extra_cols=op_cols, extra_vals=", 'op-2'")
    with pytest.raises(Exception, match="uq_upload_checkpoints_reference_output"):
        await _checkpoint(session, "second", org, "gs://refs/a/op-1/genome.fa", extra_cols=op_cols, extra_vals=op_vals)
    await session.rollback()
