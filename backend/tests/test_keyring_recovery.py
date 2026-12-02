"""Offline keyring recovery from a published Fernet key (nov_sec plan 08B.3).

Unit level: the host-runnable keyring steps (keyring_file recover-begin / recover-retire) on temporary env files,
and the rotation command's recovery admission and unpublished-reader verification. Rehearsal: the whole Python
sequence on disposable database rows written under a published key, ending in strict admission and readable data.
"""

from __future__ import annotations

import importlib
import os
import re
import stat
import subprocess
import sys
from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import text as sa_text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.platform import keyring_file

BACKEND = Path(__file__).resolve().parents[1]
REPO = BACKEND.parent
PUBLISHED = re.search(r"BIOAF_ENCRYPTION_KEYS=(\S+)", (REPO / "docker/docker-compose.dev.yml").read_text()).group(1)
PUBLISHED_READER = "RULBtMyNqzJbIBpDe1gwY2YCCYkBI0UqjJsdAP-41AU="  # backend/tests/conftest.py's second key
KEYRING_FILE = BACKEND / "app" / "platform" / "keyring_file.py"


def fresh() -> str:
    return Fernet.generate_key().decode()


def write_env(tmp_path: Path, keyring: str) -> Path:
    env = tmp_path / ".env"
    env.write_text(f"POSTGRES_USER=bioaf\nSECRET_KEY=x\nBIOAF_ENCRYPTION_KEYS={keyring}\n")
    env.chmod(0o600)
    return env


def host(*args: str, cwd: Path) -> subprocess.CompletedProcess:
    """The keyring file as the host runs it: python3 -I, standard library only."""
    return subprocess.run(
        [sys.executable, "-I", str(KEYRING_FILE), *args], cwd=cwd, capture_output=True, text=True, timeout=60
    )


# --- recover-begin --------------------------------------------------------------------------------------------------


def test_begin_prepends_a_fresh_primary_keeps_every_reader_and_backs_up_the_original(tmp_path):
    original = f"{PUBLISHED},{PUBLISHED_READER}"
    env = write_env(tmp_path, original)
    inode = env.stat().st_ino
    backups = tmp_path / "backups"
    backups.mkdir(mode=0o700)
    done = host("recover-begin", "--env-file", str(env), "--backup-dir", str(backups), cwd=tmp_path)
    assert done.returncode == 0, done.stderr
    ring = keyring_file.read_keyring(env).split(",")
    assert ring[1:] == [PUBLISHED, PUBLISHED_READER]
    assert keyring_file.published_entries(ring) == [1, 2]
    keyring_file.validate(",".join(ring))
    assert env.stat().st_ino == inode  # appended in place, never replaced
    (backup,) = list(backups.iterdir())
    assert stat.S_IMODE(backup.stat().st_mode) == 0o600
    assert f"BIOAF_ENCRYPTION_KEYS={original}" in backup.read_text()
    for value in (PUBLISHED, PUBLISHED_READER, ring[0]):
        assert value not in done.stdout + done.stderr


def test_begin_is_idempotent_once_the_primary_is_fresh(tmp_path):
    ring = f"{fresh()},{PUBLISHED}"
    env = write_env(tmp_path, ring)
    backups = tmp_path / "backups"
    backups.mkdir()
    done = host("recover-begin", "--env-file", str(env), "--backup-dir", str(backups), cwd=tmp_path)
    assert done.returncode == 0, done.stderr
    assert keyring_file.read_keyring(env) == ring
    assert len(list(backups.iterdir())) == 1  # the ring as found is still recorded


def test_begin_refuses_when_nothing_is_published(tmp_path):
    ring = f"{fresh()},{fresh()}"
    env = write_env(tmp_path, ring)
    backups = tmp_path / "backups"
    backups.mkdir()
    done = host("recover-begin", "--env-file", str(env), "--backup-dir", str(backups), cwd=tmp_path)
    assert done.returncode == keyring_file.EX_CONFIG
    assert "rotate-encryption-keys" in done.stderr
    assert keyring_file.read_keyring(env) == ring
    assert list(backups.iterdir()) == []


@pytest.mark.parametrize("keyring", [None, "abc"])
def test_begin_refuses_a_missing_or_invalid_keyring_without_generating(tmp_path, keyring):
    env = tmp_path / ".env"
    env.write_text("POSTGRES_USER=bioaf\n" + (f"BIOAF_ENCRYPTION_KEYS={keyring}\n" if keyring else ""))
    backups = tmp_path / "backups"
    backups.mkdir()
    before = env.read_text()
    done = host("recover-begin", "--env-file", str(env), "--backup-dir", str(backups), cwd=tmp_path)
    assert done.returncode == keyring_file.EX_CONFIG
    assert env.read_text() == before


def test_begin_refuses_when_the_backup_cannot_be_written(tmp_path):
    env = write_env(tmp_path, PUBLISHED)
    before = env.read_text()
    done = host("recover-begin", "--env-file", str(env), "--backup-dir", str(tmp_path / "missing"), cwd=tmp_path)
    assert done.returncode != 0
    assert env.read_text() == before


# --- recover-retire -------------------------------------------------------------------------------------------------


def test_retire_keeps_only_unpublished_entries_in_order(tmp_path):
    primary, other = fresh(), fresh()
    env = write_env(tmp_path, f"{primary},{PUBLISHED},{other},{PUBLISHED_READER}")
    done = host("recover-retire", "--env-file", str(env), cwd=tmp_path)
    assert done.returncode == 0, done.stderr
    assert keyring_file.read_keyring(env) == f"{primary},{other}"
    for value in (primary, other, PUBLISHED):
        assert value not in done.stdout + done.stderr


def test_retire_refuses_a_published_primary(tmp_path):
    ring = f"{PUBLISHED},{fresh()}"
    env = write_env(tmp_path, ring)
    done = host("recover-retire", "--env-file", str(env), cwd=tmp_path)
    assert done.returncode == keyring_file.EX_CONFIG
    assert keyring_file.read_keyring(env) == ring


def test_retire_with_nothing_published_changes_nothing(tmp_path):
    ring = f"{fresh()},{fresh()}"
    env = write_env(tmp_path, ring)
    before = env.read_text()
    done = host("recover-retire", "--env-file", str(env), cwd=tmp_path)
    assert done.returncode == 0
    assert env.read_text() == before


# --- the rotation command's admission ----------------------------------------------------------------------------------


def _rotate(tmp_path: Path, keys: str, *args: str) -> subprocess.CompletedProcess:
    env = {
        "PATH": "/usr/bin:/bin",
        "PYTHONPATH": str(BACKEND),
        "BIOAF_COMPUTE_MODE": "local",
        "BIOAF_INSTALL_METRICS_DISABLED": "1",
        "BIOAF_JWT_SECRET_KEY": "e" * 64,
        "BIOAF_ENCRYPTION_KEYS": keys,
        "BIOAF_DATABASE_URL": "postgresql+asyncpg://x:y@127.0.0.1:9/z",
    }
    return subprocess.run(
        [sys.executable, "-m", "app.cli.rotate_encryption_keys", *args],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )


@pytest.mark.parametrize("args", [[], ["--dry-run"]])
def test_ordinary_rotation_refuses_a_published_reader_before_the_database(tmp_path, args):
    done = _rotate(tmp_path, f"{fresh()},{PUBLISHED}", *args)
    assert done.returncode == 78, done.stderr
    assert "recover-encryption-keys" in done.stderr
    assert "Connect call failed" not in done.stderr and PUBLISHED not in done.stderr


@pytest.mark.parametrize("args", [["--recovery"], ["--recovery", "--dry-run"], ["--verify-unpublished"]])
def test_recovery_modes_refuse_a_published_primary(tmp_path, args):
    done = _rotate(tmp_path, f"{PUBLISHED},{fresh()}", *args)
    assert done.returncode == 78
    assert "entry 0" in done.stderr


@pytest.mark.parametrize("args", [["--recovery"], ["--verify-unpublished"]])
def test_recovery_modes_admit_a_published_reader_then_reach_the_database(tmp_path, args):
    done = _rotate(tmp_path, f"{fresh()},{PUBLISHED}", *args)
    assert done.returncode not in (0, 78)  # admitted, then the unreachable test database stops it
    assert PUBLISHED not in done.stdout + done.stderr


def test_rotation_rejects_an_unknown_argument(tmp_path):
    done = _rotate(tmp_path, fresh(), "--retire-old")
    assert done.returncode == 2


# --- recover-status (the host's phase probe) -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("ring", "expected"),
    [
        (lambda: f"{PUBLISHED},{fresh()}", "published"),
        (lambda: f"{fresh()},{PUBLISHED_READER}", "published"),
        (lambda: f"{fresh()},{fresh()}", "unpublished"),
    ],
    ids=["published-primary", "published-reader", "clean"],
)
def test_status_says_whether_any_published_key_remains_without_changing_or_printing_keys(tmp_path, ring, expected):
    raw = ring()
    env = write_env(tmp_path, raw)
    before = env.read_text()
    done = host("recover-status", "--env-file", str(env), cwd=tmp_path)
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == expected
    assert env.read_text() == before
    for value in raw.split(","):
        assert value not in done.stdout + done.stderr


def test_status_refuses_a_missing_keyring(tmp_path):
    env = tmp_path / ".env"
    env.write_text("POSTGRES_USER=bioaf\n")
    done = host("recover-status", "--env-file", str(env), cwd=tmp_path)
    assert done.returncode not in (0, 64)
    assert done.stdout == ""


# --- verification and the rehearsal on disposable rows -----------------------------------------------------------------


def _factory(engine):
    return async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


@pytest.fixture
def keyring(monkeypatch):
    """Point settings and the encryption service at a ring for the test; restore both afterwards."""
    from app import config
    from app.cli import rotate_encryption_keys as rotate_cli
    from app.platform import encryption_service

    original = config.settings.encryption_keys

    def use(raw: str):
        config.settings.encryption_keys = raw
        importlib.reload(encryption_service)
        importlib.reload(rotate_cli)
        return rotate_cli

    yield use
    use(original)


async def _write_secrets(engine):
    """One value in every kind of encrypted storage, including the columns the first inventory missed."""
    from app.models.literature import LiteratureSourcesConfig
    from app.models.llm_provider_config import LlmProviderConfig
    from app.models.organization import Organization
    from app.models.user import User
    from app.models.webhook import WebhookSubscription
    from app.platform.platform_config_service import PlatformConfigService
    from app.services.bootstrap_roles import seed_builtin_roles

    async with _factory(engine)() as session:
        org = Organization(name="RecoverMe", smtp_password="org-smtp-secret")
        session.add(org)
        await session.flush()
        roles = await seed_builtin_roles(session, org.id)
        user = User(email="recover@test.com", password_hash="x", role_id=roles["admin"], organization_id=org.id)
        session.add(user)
        await session.flush()
        session.add_all(
            [
                LlmProviderConfig(
                    organization_id=org.id,
                    provider="anthropic",
                    api_key="llm-key-under-published",
                    created_by_user_id=user.id,
                    updated_by_user_id=user.id,
                ),
                LiteratureSourcesConfig(organization_id=org.id, source="openalex", api_key="lit-key-under-published"),
                WebhookSubscription(
                    organization_id=org.id,
                    name="hook",
                    url="https://example.invalid/hook",
                    secret="hook-secret-under-published",
                    created_by_user_id=user.id,
                ),
            ]
        )
        await PlatformConfigService.set(session, "gcp_service_account_key", "sa-key-under-published")
        await session.commit()
        return org.id


def test_the_inventory_is_every_encrypted_column_the_models_declare():
    """Rotation and verification share one inventory, derived from the models, so a new encrypted column is covered."""
    import app.models  # noqa: F401  (registers every table)
    from app.cli import rotate_encryption_keys as rotate_cli
    from app.database import Base
    from app.types import EncryptedString

    declared = {
        (table.name, column.name)
        for table in Base.metadata.tables.values()
        for column in table.columns
        if isinstance(column.type, EncryptedString)
    }
    assert set(rotate_cli.encrypted_columns()) == declared
    assert {
        ("llm_provider_config", "api_key"),
        ("literature_sources_config", "api_key"),
        ("webhook_subscriptions", "secret"),
    } <= declared


@pytest.mark.asyncio
async def test_columns_an_older_schema_lacks_are_skipped_not_fatal(db_engine, keyring, monkeypatch):
    """Recovery runs the checked-out release's code against the installed (possibly older) schema."""
    rotate_cli = keyring(fresh())
    declared = rotate_cli.encrypted_columns()
    monkeypatch.setattr(rotate_cli, "encrypted_columns", lambda: [*declared, ("organizations", "not_yet_added")])
    async with _factory(db_engine)() as session:
        present = await rotate_cli.present_encrypted_columns(session)
        assert ("organizations", "not_yet_added") not in present
        assert ("organizations", "smtp_password") in present
        await rotate_cli.rotate_all(session, dry_run=True)
        await rotate_cli.verify_with_unpublished_readers(session)


@pytest.mark.asyncio
async def test_verification_names_rows_only_a_published_reader_can_open(db_engine, keyring):
    keyring(PUBLISHED)
    org_id = await _write_secrets(db_engine)
    new = fresh()
    rotate_cli = keyring(f"{new},{PUBLISHED}")
    async with _factory(db_engine)() as session:
        checked, failures = await rotate_cli.verify_with_unpublished_readers(session)
    assert f"organizations.smtp_password id={org_id}" in failures
    assert any(f.startswith("platform_config.gcp_service_account_key") for f in failures)
    for column in ("llm_provider_config.api_key", "literature_sources_config.api_key", "webhook_subscriptions.secret"):
        assert any(f.startswith(f"{column} id=") for f in failures), column
    assert checked >= 5
    assert not any("org-smtp-secret" in f or PUBLISHED in f for f in failures)


@pytest.mark.asyncio
async def test_recovery_rehearsal_on_disposable_rows_ends_in_strict_admission(db_engine, keyring, tmp_path):
    from app import credential_admission
    from app.models.organization import Organization
    from app.platform.platform_config_service import PlatformConfigService

    # An installation that copied the published development key.
    keyring(f"{PUBLISHED},{PUBLISHED_READER}")
    org_id = await _write_secrets(db_engine)

    # recover-begin: a fresh unpublished primary, every reader kept.
    env = write_env(tmp_path, f"{PUBLISHED},{PUBLISHED_READER}")
    backups = tmp_path / "backups"
    backups.mkdir()
    assert host("recover-begin", "--env-file", str(env), "--backup-dir", str(backups), cwd=tmp_path).returncode == 0
    ring = keyring_file.read_keyring(env)
    credential_admission.check_encryption_keys(ring, environment="production", recovery=True)
    rotate_cli = keyring(ring)

    # The recovery rotation, then verification with the unpublished readers alone.
    async with _factory(db_engine)() as session:
        await rotate_cli.rotate_all(session, dry_run=False)
        await session.commit()
    async with _factory(db_engine)() as session:
        checked, failures = await rotate_cli.verify_with_unpublished_readers(session)
    assert failures == [] and checked >= 5

    # recover-retire, then strict admission and the data still reads through the retired ring.
    assert host("recover-retire", "--env-file", str(env), cwd=tmp_path).returncode == 0
    retired = keyring_file.read_keyring(env)
    assert retired == ring.split(",")[0]
    credential_admission.check_encryption_keys(retired, environment="production")
    keyring(retired)
    async with _factory(db_engine)() as session:
        org = await session.get(Organization, org_id)
        assert org.smtp_password == "org-smtp-secret"
        assert await PlatformConfigService.get(session, "gcp_service_account_key") == "sa-key-under-published"
        raw = (
            await session.execute(sa_text("SELECT smtp_password FROM organizations WHERE id = :id"), {"id": org_id})
        ).scalar_one()
        with pytest.raises(Exception):
            Fernet(PUBLISHED.encode()).decrypt(raw.encode())
    # The original ring stays recoverable for older backups.
    (backup,) = list(backups.iterdir())
    assert PUBLISHED in backup.read_text()
    assert os.stat(backup).st_mode & 0o077 == 0
