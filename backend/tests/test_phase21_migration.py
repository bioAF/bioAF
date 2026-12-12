"""Migration 027 (Phase 21) seeds the auto-ingest platform_config keys.

The test schema is built by the real migration chain, so the assertions read what production's
upgrade left: a missing or wrong seed fails here, and nothing in the test inserts it first.
Idempotency is proven by running the migration's own ``upgrade()`` again on the migrated schema.
That upgrade only executes SQL, so its ``op`` is bound to the test's connection: the statements
run are the migration's own, and the file keeps the migrated schema's rollback route.
"""

import importlib.util
from pathlib import Path

import pytest
from sqlalchemy import text

MIGRATION = Path(__file__).resolve().parent.parent / "alembic" / "versions" / "027_phase21_auto_ingest_pubsub.py"

EXPECTED = {
    "pubsub_topic_name": "null",
    "pubsub_subscription_name": "null",
    "auto_ingest_enabled": "false",
    "ingest_cleanup_policy": "delete_after_copy",
}


async def _seeded(session) -> dict[str, list[str]]:
    result = await session.execute(
        text("SELECT key, value FROM platform_config WHERE key = ANY(:keys)").bindparams(keys=list(EXPECTED))
    )
    rows: dict[str, list[str]] = {}
    for key, value in result.fetchall():
        rows.setdefault(key, []).append(value)
    return rows


class _ExecuteOnly:
    """The one operation migration 027 uses, run on the given connection."""

    def __init__(self, connection) -> None:
        self._connection = connection

    def execute(self, sql: str) -> None:
        self._connection.execute(text(sql))


def _rerun_upgrade(sync_session) -> None:
    spec = importlib.util.spec_from_file_location("migration_027", MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.op = _ExecuteOnly(sync_session.connection())
    module.upgrade()


@pytest.mark.asyncio
async def test_the_migrated_schema_has_the_auto_ingest_keys_with_their_defaults(session):
    assert await _seeded(session) == {key: [value] for key, value in EXPECTED.items()}


@pytest.mark.asyncio
async def test_rerunning_the_migration_keeps_one_row_per_key_and_an_operator_value(session):
    await session.execute(text("UPDATE platform_config SET value = 'true' WHERE key = 'auto_ingest_enabled'"))
    await session.run_sync(_rerun_upgrade)
    await session.run_sync(_rerun_upgrade)

    assert await _seeded(session) == {
        **{key: [value] for key, value in EXPECTED.items()},
        "auto_ingest_enabled": ["true"],
    }
