"""Evidence that bioAF serves the same data after host maintenance (dec-sec step 00).

The host records this before maintenance stops bioAF (admission is closed and work has drained, so these
records are quiet) and again after each upgrade stage or a restore, once bioAF has started; admission
reopens only if they match. Each item is a fixed, sanitized value: counts and digests, never record content.

- ``tables``: row count and an MD5 of every row's text, ordered, for the lab's core records.
- ``keyring``: every declared encrypted column's first stored value, and the sensitive platform settings,
  decrypt with the current keyring (``ok``), none is stored (``none_stored``), or one does not (``failed``).
- ``storage``: one probe object is written, read back and deleted in the system bucket.
- ``work_nodes``: the configured Work Node provider's inventory answers.

``storage`` and ``work_nodes`` are ``unavailable`` until storage or compute is deployed (or with simulated
compute); an item that could not be checked before maintenance is not required afterwards.
"""

from __future__ import annotations

import secrets
from collections.abc import Awaitable, Callable
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

# Written only by people (not by startup, background reconciliation or sign-in), so they are quiet while
# admission is closed and must be identical afterwards.
CORE_TABLES = ("organizations", "projects", "experiments", "samples", "project_samples")


async def tables(session: AsyncSession) -> dict[str, dict]:
    present = {
        row[0]
        for row in (
            await session.execute(
                text("SELECT table_name FROM information_schema.tables WHERE table_schema = current_schema()")
            )
        ).fetchall()
    }
    out: dict[str, dict] = {}
    for table in CORE_TABLES:
        if table not in present:
            continue
        count, checksum = (
            await session.execute(
                text(f"SELECT count(*), md5(coalesce(string_agg(t::text, '|' ORDER BY t::text), '')) FROM {table} t")
            )
        ).one()
        out[table] = {"count": int(count), "checksum": checksum}
    return out


async def keyring(session: AsyncSession) -> str:
    from app.cli.rotate_encryption_keys import present_encrypted_columns
    from app.platform import encryption_service
    from app.platform.platform_config_service import SENSITIVE_PLATFORM_CONFIG_KEYS

    values: list[str] = []
    for table, column in await present_encrypted_columns(session):
        value = (
            await session.execute(
                text(f"SELECT {column} FROM {table} WHERE {column} IS NOT NULL AND {column} != '' LIMIT 1")
            )
        ).scalar()
        if value:
            values.append(value)
    if SENSITIVE_PLATFORM_CONFIG_KEYS:
        rows = (
            await session.execute(
                text(
                    "SELECT value FROM platform_config WHERE key = ANY(:keys) AND value IS NOT NULL AND value != ''"
                ).bindparams(keys=list(SENSITIVE_PLATFORM_CONFIG_KEYS))
            )
        ).fetchall()
        values += [r[0] for r in rows if encryption_service.looks_like_ciphertext(r[0])]
    if not values:
        return "none_stored"
    for value in values:
        try:
            encryption_service.decrypt(value)
        except Exception:  # noqa: BLE001 - any failure is a keyring that does not open stored data
            return "failed"
    return "ok"


def default_storage() -> Any:
    from app.adapters.registry import get_storage_adapter

    return get_storage_adapter()


async def storage(adapter: Callable[[], Any], *, operation: str) -> str:
    from app.adapters.models import StorageStore

    try:
        store = adapter()
    except Exception:  # noqa: BLE001 - not configured
        return "unavailable"
    if not hasattr(store, "write_bytes"):
        return "unavailable"
    payload = secrets.token_bytes(16)
    try:
        uri = await store.resolve_uri(StorageStore.CONFIG_BACKUPS, f"maintenance-probes/{operation}-{payload.hex()}")
        await store.write_bytes(uri, payload)
        try:
            same = await store.read_bytes(uri) == payload
        finally:
            await store.delete(uri)
    except Exception:  # noqa: BLE001 - any failure: storage is not usable as before
        return "failed"
    return "ok" if same else "failed"


async def default_inventory() -> list:
    from app.services.host_maintenance_readiness import default_inventory as inventory

    return await inventory()


async def work_nodes(inventory: Callable[[], Awaitable[list]]) -> str:
    try:
        await inventory()
    except Exception:  # noqa: BLE001 - unreachable inventory
        return "failed"
    return "ok"


async def collect(session: AsyncSession, *, operation: str) -> dict:
    from app.platform.platform_config_service import PlatformConfigService

    # Storage and Work Nodes are checked once they are deployed; before that there is nothing to check, and
    # an Installation that has not deployed them yet can still be maintained.
    deployed = await PlatformConfigService.get_many(session, ["storage_deployed", "compute_deployed"])
    storage_deployed = deployed.get("storage_deployed") == "true"
    compute_deployed = deployed.get("compute_deployed") == "true" and not _simulated()
    return {
        "tables": await tables(session),
        "keyring": await keyring(session),
        "storage": await storage(default_storage, operation=operation) if storage_deployed else "unavailable",
        "work_nodes": await work_nodes(default_inventory) if compute_deployed else "unavailable",
    }


def _simulated() -> bool:
    from app.config import settings
    from app.settings_contract import is_simulated

    return is_simulated(settings.compute_mode)


CHECKS = ("keyring", "storage", "work_nodes")


def baseline_problems(recorded: dict) -> list[str]:
    """Checks that failed when the baseline was taken. Maintenance must not proceed on such a baseline: a
    failed check proves nothing afterwards, and two failures would otherwise compare equal."""
    return [item for item in CHECKS if recorded.get(item) not in ("ok", "none_stored", "unavailable")]


def compare(before: dict, after: dict) -> list[str]:
    """What no longer matches, by name. Empty means bioAF serves what it served before maintenance. A check
    that failed on either side is a mismatch; one that could not be run before is not required after."""
    problems = []
    before_tables, after_tables = before.get("tables", {}), after.get("tables", {})
    for table in sorted(before_tables):
        if after_tables.get(table) != before_tables[table]:
            problems.append(f"tables:{table}")
    for item in CHECKS:
        was, now = before.get(item), after.get(item)
        if item in baseline_problems(before) or now == "failed":
            problems.append(item)
        elif item == "keyring" and was != now:
            problems.append(item)
        elif item != "keyring" and was == "ok" and now != "ok":
            problems.append(item)
    return problems
