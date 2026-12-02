"""CLI: re-encrypt every sensitive column under the current primary key.

Background: BIOAF_ENCRYPTION_KEYS is a comma-separated MultiFernet keyring.
The first key is the writer; the rest are accepted readers. After
prepending a new key (step 2 of the rotation runbook), existing rows are
still encrypted under the old key -- they decrypt fine, but new writes
go through the new key. This script walks every encrypted column,
decrypts each row via the keyring, and re-encrypts it via the primary
writer, so the old key can be safely removed in step 5.

Idempotent: rows that already encrypt-decrypt cleanly under the current
primary writer are still rewritten (a no-op functionally; the ciphertext
changes only because Fernet tokens include an IV, not because the key
changed). This is fine for hundreds-of-rows scale; abort early if any
row fails to decrypt (likely indicates a missing key on the keyring).

Credential admission runs first (exit 78, before the database): an ordinary rotation needs a keyring with no
published key. Offline keyring recovery (``./bioaf recover-encryption-keys``) uses ``--recovery``, which admits
published readers under an unpublished primary, and ``--verify-unpublished``, which proves every encrypted value
opens with the unpublished readers alone before any published reader is retired.

Usage:
    python -m app.cli.rotate_encryption_keys [--dry-run]
    python -m app.cli.rotate_encryption_keys --recovery [--dry-run]
    python -m app.cli.rotate_encryption_keys --verify-unpublished
"""

from __future__ import annotations

import argparse
import asyncio
import sys

from cryptography.fernet import Fernet, MultiFernet
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.config import settings
from app.credential_admission import admit, parse_keys
from app.platform import encryption_service, keyring_file
from app.settings_contract import SettingsError
from app.platform.platform_config_service import SENSITIVE_PLATFORM_CONFIG_KEYS


def encrypted_columns() -> list[tuple[str, str]]:
    """Every (table, column) the models declare as EncryptedString: the one inventory rotation and verification share.

    Derived from the models rather than listed by hand, so a new encrypted column is rotated and verified without a
    second edit here (a hand-kept list once missed three columns, which recovery could then strand).
    """
    import app.models  # noqa: F401  (registers every table on the metadata)
    from app.database import Base
    from app.types import EncryptedString

    found = []
    for table in Base.metadata.tables.values():
        for column in table.columns:
            if isinstance(column.type, EncryptedString):
                if [c.name for c in table.primary_key.columns] != ["id"]:
                    raise RuntimeError(f"{table.name}.{column.name}: encrypted column on a table not keyed by id")
                found.append((table.name, column.name))
    return sorted(found)


_ENCRYPTED_COLUMNS: list[tuple[str, str]] = encrypted_columns()


async def present_encrypted_columns(session: AsyncSession) -> list[tuple[str, str]]:
    """The declared encrypted columns that exist in this database.

    Keyring recovery runs the checked-out release's code against the installed schema, which may be older (an
    upgrade refused by strict admission): a column a newer release adds holds no data yet, so it is skipped.
    """
    rows = await session.execute(
        text("SELECT table_name, column_name FROM information_schema.columns WHERE table_schema = current_schema()")
    )
    existing = {(table, column) for table, column in rows}
    return [pair for pair in encrypted_columns() if pair in existing]


async def _rotate_table_column(session: AsyncSession, table: str, column: str, dry_run: bool) -> tuple[int, int]:
    """Re-encrypt every non-null row in (table, column).

    Returns (rewritten, skipped). A row is "skipped" only when its value
    is NULL or empty; ciphertext rows are decrypted and re-encrypted so
    they end up under the current primary writer.
    """
    rows = (await session.execute(text(f"SELECT id, {column} FROM {table} WHERE {column} IS NOT NULL"))).fetchall()

    rewritten = 0
    skipped = 0
    for row_id, value in rows:
        if value is None or value == "":
            skipped += 1
            continue
        # Decrypt via the keyring (any accepted reader works), then
        # re-encrypt via the primary writer.
        try:
            plaintext = encryption_service.decrypt(value)
        except Exception as exc:
            print(
                f"ERROR: {table}.{column} id={row_id}: cannot decrypt with current keyring ({exc}). "
                "Add the missing reader key to BIOAF_ENCRYPTION_KEYS and re-run.",
                file=sys.stderr,
            )
            raise SystemExit(2) from exc
        new_cipher = encryption_service.encrypt(plaintext)
        if not dry_run:
            await session.execute(
                text(f"UPDATE {table} SET {column} = :v WHERE id = :id"),
                {"v": new_cipher, "id": row_id},
            )
        rewritten += 1
    return rewritten, skipped


async def _rotate_platform_config(session: AsyncSession, dry_run: bool) -> tuple[int, int]:
    if not SENSITIVE_PLATFORM_CONFIG_KEYS:
        return 0, 0
    rows = (
        await session.execute(
            text(
                "SELECT id, key, value FROM platform_config "
                "WHERE key = ANY(:keys) AND value IS NOT NULL AND value != ''"
            ).bindparams(keys=list(SENSITIVE_PLATFORM_CONFIG_KEYS))
        )
    ).fetchall()

    rewritten = 0
    for row_id, key, value in rows:
        try:
            plaintext = encryption_service.decrypt(value)
        except Exception as exc:
            print(
                f"ERROR: platform_config.{key} id={row_id}: cannot decrypt with current keyring ({exc}).",
                file=sys.stderr,
            )
            raise SystemExit(2) from exc
        new_cipher = encryption_service.encrypt(plaintext)
        if not dry_run:
            await session.execute(
                text("UPDATE platform_config SET value = :v WHERE id = :id"),
                {"v": new_cipher, "id": row_id},
            )
        rewritten += 1
    return rewritten, 0


async def verify_with_unpublished_readers(session: AsyncSession) -> tuple[int, list[str]]:
    """Decrypt every encrypted value with the keyring's unpublished keys alone. Read-only.

    Returns (values checked, failures as "table.column id=N" / "platform_config.<key> id=N"); never a value.
    """
    keys = parse_keys(settings.encryption_keys)
    published = set(keyring_file.published_entries(keys))
    unpublished = [Fernet(k.encode()) for i, k in enumerate(keys) if i not in published]
    reader = MultiFernet(unpublished) if unpublished else None

    def opens(value: str) -> bool:
        if reader is None:
            return False
        try:
            reader.decrypt(value.encode("ascii"))
        except Exception:
            return False
        return True

    checked, failures = 0, []
    for table, column in await present_encrypted_columns(session):
        rows = (await session.execute(text(f"SELECT id, {column} FROM {table} WHERE {column} IS NOT NULL"))).fetchall()
        for row_id, value in rows:
            if value == "":
                continue
            checked += 1
            if not opens(value):
                failures.append(f"{table}.{column} id={row_id}")
    if SENSITIVE_PLATFORM_CONFIG_KEYS:
        rows = (
            await session.execute(
                text(
                    "SELECT id, key, value FROM platform_config "
                    "WHERE key = ANY(:keys) AND value IS NOT NULL AND value != ''"
                ).bindparams(keys=list(SENSITIVE_PLATFORM_CONFIG_KEYS))
            )
        ).fetchall()
        for row_id, key, value in rows:
            checked += 1
            if not opens(value):
                failures.append(f"platform_config.{key} id={row_id}")
    return checked, failures


async def _verify_main() -> int:
    engine = create_async_engine(settings.database_url)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        async with factory() as session:
            checked, failures = await verify_with_unpublished_readers(session)
    finally:
        await engine.dispose()
    if failures:
        print(
            f"ERROR: {len(failures)} of {checked} encrypted values do not open without a published key:",
            file=sys.stderr,
        )
        for failure in failures:
            print(f"  {failure}", file=sys.stderr)
        print(
            "Keep every reader key; nothing was retired. Rerun the recovery rotation, then verify again.",
            file=sys.stderr,
        )
        return 2
    print(f"Verified: all {checked} encrypted values open with the unpublished keys alone.")
    return 0


async def rotate_all(session: AsyncSession, dry_run: bool) -> int:
    """Rewrite every encrypted value under the primary writer; returns the number rewritten. The caller commits."""
    total = 0
    for table, column in await present_encrypted_columns(session):
        rewritten, skipped = await _rotate_table_column(session, table, column, dry_run)
        print(f"  {table}.{column}: rewrote {rewritten}, skipped {skipped}")
        total += rewritten
    pc_rewritten, _ = await _rotate_platform_config(session, dry_run)
    print(f"  platform_config (sensitive keys): rewrote {pc_rewritten}")
    return total + pc_rewritten


async def _main(dry_run: bool) -> None:
    print(f"Rotating encryption under primary writer (keyring has {len(parse_keys(settings.encryption_keys))} key(s))")

    engine = create_async_engine(settings.database_url)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async with factory() as session:
        total = await rotate_all(session, dry_run)
        if not dry_run:
            await session.commit()

    await engine.dispose()

    mode = "would rewrite" if dry_run else "rewrote"
    print(f"\nDone. {mode} {total} rows under the current primary key.")
    if dry_run:
        print("(--dry-run: no changes persisted.)")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Decrypt every row to prove the keyring covers it, but do not write back.",
    )
    parser.add_argument(
        "--recovery",
        action="store_true",
        help="Keyring recovery: published readers are allowed under an unpublished primary.",
    )
    parser.add_argument(
        "--verify-unpublished",
        action="store_true",
        help="Keyring recovery: check every value opens with the unpublished keys alone; write nothing.",
    )
    args = parser.parse_args()
    if args.verify_unpublished and args.dry_run:
        parser.error("--verify-unpublished writes nothing; it takes no --dry-run")
    try:
        admit(settings, recovery=args.recovery or args.verify_unpublished)
    except SettingsError as exc:
        print(f"bioAF configuration error. {exc}", file=sys.stderr)
        print("Nothing was read or rewritten.", file=sys.stderr)
        raise SystemExit(78) from None
    if args.verify_unpublished:
        raise SystemExit(asyncio.run(_verify_main()))
    asyncio.run(_main(args.dry_run))


if __name__ == "__main__":
    main()
