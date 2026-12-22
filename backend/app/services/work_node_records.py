"""Guarded persistence for Work Node session rows (step 11 addendum, rule 3 and rule 4).

Every write here is one short transaction that merges the owned field into the current row and
carries its own guard (Organization, session type and the expected launch attempt). No caller
replaces ``provider_metadata`` from a snapshot it read earlier: a heartbeat, a journal entry and an
SSH policy report can land in any order and all of them survive.
"""

from __future__ import annotations

import json
import logging

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.platform.work_node_journal import JOURNAL_KEY, LaunchJournal, LaunchRequest, read_journal

logger = logging.getLogger("bioaf.work_nodes.records")

_GUARD = "id = :id AND organization_id = :org AND session_type = 'ssh'"


async def merge_metadata(db: AsyncSession, *, node_id: int, org_id: int, key: str, value) -> bool:
    """Set one top-level ``provider_metadata`` key on the current row, keeping every other key.

    Runs in the caller's transaction (the caller commits). True when the row matched.
    """
    result = await db.execute(
        text(
            "UPDATE compute_sessions SET provider_metadata = "
            "COALESCE(provider_metadata, '{}'::jsonb) || jsonb_build_object(CAST(:key AS text), CAST(:value AS jsonb)) "
            f"WHERE {_GUARD}"
        ),
        {"key": key, "value": json.dumps(value), "id": node_id, "org": org_id},
    )
    return bool(result.rowcount)


async def write_journal(session_factory, *, node_id: int, org_id: int, attempt_id: str, journal: LaunchJournal) -> bool:
    """Store ``journal`` as the row's launch journal if the row still belongs to ``attempt_id``."""
    async with session_factory() as db:
        result = await db.execute(
            text(
                "UPDATE compute_sessions SET provider_metadata = "
                "COALESCE(provider_metadata, '{}'::jsonb) || jsonb_build_object(CAST(:key AS text), CAST(:doc AS jsonb)) "
                f"WHERE {_GUARD} AND launch_attempt_id = :attempt"
            ),
            {
                "key": JOURNAL_KEY,
                "doc": json.dumps(journal.to_dict()),
                "id": node_id,
                "org": org_id,
                "attempt": attempt_id,
            },
        )
        await db.commit()
        return bool(result.rowcount)


async def record_request(
    session_factory, *, node_id: int, org_id: int, attempt_id: str, entry: LaunchRequest
) -> LaunchJournal | None:
    """Merge one request into the row's current journal, in its own committed transaction.

    The row is locked for the read-merge-write, so concurrent entries and other metadata keys are
    never lost. Returns the stored journal, or None when the row no longer belongs to this attempt.
    """
    async with session_factory() as db:
        row = (
            await db.execute(
                text(
                    f"SELECT provider_metadata FROM compute_sessions WHERE {_GUARD} AND launch_attempt_id = :attempt FOR UPDATE"
                ),
                {"id": node_id, "org": org_id, "attempt": attempt_id},
            )
        ).first()
        if row is None:
            await db.rollback()
            logger.warning("Work node %s no longer belongs to launch %s; request not recorded", node_id, attempt_id)
            return None
        current = read_journal(row.provider_metadata)
        if current is None:
            from app.platform.work_node_journal import JOURNAL_VERSION

            current = LaunchJournal(version=JOURNAL_VERSION)
        merged = current.with_request(entry)
        await db.execute(
            text(
                "UPDATE compute_sessions SET provider_metadata = "
                "COALESCE(provider_metadata, '{}'::jsonb) || jsonb_build_object(CAST(:key AS text), CAST(:doc AS jsonb)) "
                f"WHERE {_GUARD}"
            ),
            {"key": JOURNAL_KEY, "doc": json.dumps(merged.to_dict()), "id": node_id, "org": org_id},
        )
        await db.commit()
        return merged
