"""Migration 155: document uploads keep their filing state on the checkpoint; old rows gain nothing."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text

_PATH = Path(__file__).resolve().parent.parent / "alembic" / "versions" / "155_lab_document_upload_checkpoints.py"
_COLUMNS = (
    "mime_type",
    "document_intent",
    "document_id",
    "document_version",
    "digest_due_at",
    "published_destinations",
    "source_streamed_md5",
)


def _run(sync_conn, step):
    spec = importlib.util.spec_from_file_location("migration_155", _PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with Operations.context(MigrationContext.configure(sync_conn)):
        getattr(module, step)()


async def _insert(session, upload_id, org_id, purpose="lab_document", extra_cols="", extra_vals=""):
    await session.execute(
        text(
            "INSERT INTO upload_checkpoints (id, organization_id, kind, stage, filename, source_uri, reference, purpose"
            f"{extra_cols}) VALUES (:id, :org, 'session', 'issued', 'sop.pdf', 'gs://w/lab-knowledge/documents/"
            f"uploads/x/sop.pdf', 'UPL-000000', :purpose{extra_vals})"
        ).bindparams(id=upload_id, org=org_id, purpose=purpose)
    )


async def _columns(session) -> set[str]:
    rows = await session.execute(
        text(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name = 'upload_checkpoints' AND table_schema = current_schema()"
        )
    )
    return {r[0] for r in rows}


@pytest.mark.asyncio
async def test_existing_checkpoints_keep_nothing_invented_and_the_downgrade_removes_the_columns(session, admin_user):
    org = admin_user.organization_id
    await session.commit()
    conn = await session.connection()
    await conn.run_sync(_run, "downgrade")
    assert not set(_COLUMNS) & await _columns(session)
    await _insert(session, "legacy-doc", org)
    await _insert(session, "legacy-file", org, purpose="file")
    conn = await session.connection()
    await conn.run_sync(_run, "upgrade")

    rows = (await session.execute(text(f"SELECT {', '.join(_COLUMNS)} FROM upload_checkpoints ORDER BY id"))).all()
    assert [tuple(r) for r in rows] == [(None,) * len(_COLUMNS)] * 2

    await _insert(session, "filed", org, extra_cols=", document_intent", extra_vals=", 'new_version'")
    with pytest.raises(Exception, match="ck_upload_checkpoints_document_intent"):
        await _insert(session, "bad", org, extra_cols=", document_intent", extra_vals=", 'overwrite'")
    await session.rollback()
