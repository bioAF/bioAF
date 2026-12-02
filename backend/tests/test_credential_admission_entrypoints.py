"""Every serving or state-changing entrypoint applies credential admission (nov_sec plan 08B.2).

Real entrypoints run in fresh interpreters with environments built from nothing and outbound connections refused.
Keys and signing keys are generated per test, so nothing here relies on a published value being accepted.
"""

from __future__ import annotations

import re
import secrets
import subprocess
import sys
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

BACKEND = Path(__file__).resolve().parents[1]
REPO = BACKEND.parent
EX_CONFIG = 78
PUBLISHED_KEY = re.search(r"BIOAF_ENCRYPTION_KEYS=(\S+)", (REPO / "docker/docker-compose.dev.yml").read_text()).group(1)
PUBLISHED_JWT = re.search(r"BIOAF_JWT_SECRET_KEY=(\S+)", (REPO / ".env.example").read_text()).group(1)

RUNNER = """
import socket, sys
def _refuse(*a, **k):
    raise OSError("network blocked by test")
socket.socket.connect = _refuse
socket.create_connection = _refuse
sys.argv = ["check_settings", *{argv!r}]
from app.cli.check_settings import main
code = main()
loaded = sorted(m for m in ("app.database", "sqlalchemy.ext.asyncio", "google.cloud", "boto3", "kubernetes")
                if m in sys.modules)
print("LOADED=" + ",".join(loaded))
sys.exit(code)
"""


def fresh_key() -> str:
    return Fernet.generate_key().decode()


def fresh_jwt() -> str:
    return secrets.token_hex(32)


def safe_env(**overrides: str) -> dict[str, str]:
    env = {
        "PATH": "/usr/bin:/bin",
        "PYTHONPATH": str(BACKEND),
        "BIOAF_COMPUTE_MODE": "local",
        "BIOAF_INSTALL_METRICS_DISABLED": "1",
        "BIOAF_JWT_SECRET_KEY": fresh_jwt(),
        "BIOAF_ENCRYPTION_KEYS": f"{fresh_key()},{fresh_key()}",
    }
    env.update(overrides)
    return env


def check(tmp_path: Path, env: dict[str, str], *argv: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-c", RUNNER.format(argv=list(argv))],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )


def assert_value_free(proc: subprocess.CompletedProcess, env: dict[str, str]) -> None:
    output = proc.stdout + proc.stderr
    for name in ("BIOAF_JWT_SECRET_KEY", "BIOAF_ENCRYPTION_KEYS"):
        for value in env.get(name, "").split(","):
            if value:
                assert value not in output
    assert "Traceback" not in output


# --- the settings check ----------------------------------------------------------------------------------------


def test_unpublished_production_settings_pass_the_check(tmp_path):
    env = safe_env()
    proc = check(tmp_path, env)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.rstrip().endswith("LOADED=")
    assert_value_free(proc, env)


@pytest.mark.parametrize("environment", [None, "production", "Development", "staging"])
@pytest.mark.parametrize(
    "unsafe",
    [
        {"BIOAF_JWT_SECRET_KEY": PUBLISHED_JWT},
        {"BIOAF_ENCRYPTION_KEYS": PUBLISHED_KEY},
        {"BIOAF_ENCRYPTION_KEYS": f"FRESH,{PUBLISHED_KEY}"},
    ],
    ids=["jwt", "fernet-primary", "fernet-reader"],
)
def test_published_values_are_a_configuration_rejection_outside_development(tmp_path, environment, unsafe):
    unsafe = {k: v.replace("FRESH", fresh_key()) for k, v in unsafe.items()}
    env = safe_env(**unsafe, **({"BIOAF_ENVIRONMENT": environment} if environment is not None else {}))
    proc = check(tmp_path, env)
    assert proc.returncode == EX_CONFIG, proc.stdout + proc.stderr
    assert next(iter(unsafe)) in proc.stderr
    assert proc.stdout.rstrip().endswith("LOADED=")
    assert_value_free(proc, env)


def test_the_documented_development_fixtures_pass_in_exact_development(tmp_path):
    env = safe_env(
        BIOAF_ENVIRONMENT="development", BIOAF_JWT_SECRET_KEY=PUBLISHED_JWT, BIOAF_ENCRYPTION_KEYS=PUBLISHED_KEY
    )
    proc = check(tmp_path, env)
    assert proc.returncode == 0, proc.stderr


def test_a_published_key_in_the_projected_file_is_refused(tmp_path):
    keys = tmp_path / "encryption-keys"
    keys.write_text(f"{fresh_key()},{PUBLISHED_KEY}\n")
    env = safe_env(BIOAF_ENCRYPTION_KEYS_FILE=str(keys))
    proc = check(tmp_path, env)
    assert proc.returncode == EX_CONFIG
    assert "entry 1" in proc.stderr and PUBLISHED_KEY not in proc.stderr


@pytest.mark.parametrize("keys", ["", "abc"])
def test_a_missing_or_malformed_keyring_is_a_configuration_rejection(tmp_path, keys):
    env = safe_env(BIOAF_ENCRYPTION_KEYS=keys)
    proc = check(tmp_path, env)
    assert proc.returncode == EX_CONFIG
    assert "BIOAF_ENCRYPTION_KEYS" in proc.stderr


@pytest.mark.parametrize("environment", [None, "production", "staging"])
def test_an_enabled_secret_manager_is_refused_outside_development_even_with_valid_keys(tmp_path, environment):
    env = safe_env(BIOAF_USE_SECRET_MANAGER="true", **({"BIOAF_ENVIRONMENT": environment} if environment else {}))
    proc = check(tmp_path, env)
    assert proc.returncode == EX_CONFIG
    assert "BIOAF_USE_SECRET_MANAGER" in proc.stderr
    assert proc.stdout.rstrip().endswith("LOADED=")  # no provider client was even imported


def test_an_enabled_secret_manager_passes_the_support_guard_in_development(tmp_path):
    env = safe_env(BIOAF_USE_SECRET_MANAGER="true", BIOAF_ENVIRONMENT="development")
    proc = check(tmp_path, env)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.rstrip().endswith("LOADED=")


# --- the recovery check ---------------------------------------------------------------------------------------------


def test_the_recovery_check_accepts_published_readers_under_a_fresh_primary_without_a_signing_key(tmp_path):
    env = safe_env(BIOAF_ENCRYPTION_KEYS=f"{fresh_key()},{PUBLISHED_KEY}", BIOAF_JWT_SECRET_KEY="")
    proc = check(tmp_path, env, "--recovery")
    assert proc.returncode == 0, proc.stderr
    assert "recovery" in proc.stdout
    assert_value_free(proc, env)


def test_the_recovery_check_refuses_a_published_primary(tmp_path):
    env = safe_env(BIOAF_ENCRYPTION_KEYS=f"{PUBLISHED_KEY},{fresh_key()}")
    proc = check(tmp_path, env, "--recovery")
    assert proc.returncode == EX_CONFIG
    assert "entry 0" in proc.stderr


# --- the signing-key check (recovery's pre-flight, before the keyring is projected) ------------------------------------


@pytest.mark.parametrize("environment", [None, "production", "Development"])
@pytest.mark.parametrize("secret", [PUBLISHED_JWT, "", "SENTINEL-tiny"], ids=["published", "unset", "short"])
def test_the_signing_key_check_refuses_an_unusable_key_without_reading_the_keyring(tmp_path, environment, secret):
    # No keyring at all: recovery runs this before anything is projected or changed.
    env = {k: v for k, v in safe_env(BIOAF_JWT_SECRET_KEY=secret).items() if k != "BIOAF_ENCRYPTION_KEYS"}
    if environment is not None:
        env["BIOAF_ENVIRONMENT"] = environment
    proc = check(tmp_path, env, "--signing-key")
    assert proc.returncode == EX_CONFIG, proc.stdout + proc.stderr
    assert "SECRET_KEY" in proc.stderr
    assert proc.stdout.rstrip().endswith("LOADED=")
    assert_value_free(proc, env)
    if secret:
        assert secret not in proc.stdout + proc.stderr


def test_the_signing_key_check_passes_a_fresh_key_without_a_keyring_or_settings(tmp_path):
    env = {k: v for k, v in safe_env().items() if k not in ("BIOAF_ENCRYPTION_KEYS", "BIOAF_COMPUTE_MODE")}
    proc = check(tmp_path, env, "--signing-key")
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.rstrip().endswith("LOADED=")


def test_the_signing_key_check_accepts_the_development_key_in_exact_development(tmp_path):
    env = safe_env(BIOAF_ENVIRONMENT="development", BIOAF_JWT_SECRET_KEY=PUBLISHED_JWT)
    proc = check(tmp_path, env, "--signing-key")
    assert proc.returncode == 0, proc.stderr


def test_the_check_rejects_an_unknown_argument_as_usage(tmp_path):
    proc = check(tmp_path, safe_env(), "--resolve-secrets")
    assert proc.returncode == 64


# --- API startup ------------------------------------------------------------------------------------------------------


def _context():
    from contextlib import AsyncExitStack

    from app import startup

    return startup.StartupContext(engine=None, stack=AsyncExitStack(), subscriptions=AsyncExitStack())


@pytest.mark.asyncio
async def test_api_startup_refuses_secret_manager_before_constructing_a_provider_client(monkeypatch):
    from app import startup
    from app.config import settings
    from app.services import secrets_service
    from app.settings_contract import SettingsError

    constructed = []
    monkeypatch.setattr(secrets_service, "SecretsService", lambda *a, **k: constructed.append(a))
    monkeypatch.setattr(settings, "use_secret_manager", True)
    monkeypatch.setattr(settings, "environment", "production")
    with pytest.raises(SettingsError, match="BIOAF_USE_SECRET_MANAGER"):
        await startup.fetch_secrets(_context())
    assert constructed == []


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["jwt_secret_key", "encryption_keys"])
async def test_api_startup_refuses_a_published_value_before_the_database(monkeypatch, field):
    from app import startup
    from app.config import settings
    from app.settings_contract import SettingsError

    monkeypatch.setattr(settings, "environment", "production")
    monkeypatch.setattr(settings, "jwt_secret_key", fresh_jwt())
    monkeypatch.setattr(settings, "encryption_keys", fresh_key())
    monkeypatch.setattr(settings, field, PUBLISHED_JWT if field == "jwt_secret_key" else PUBLISHED_KEY)
    with pytest.raises(SettingsError):
        await startup.validate_settings(_context())


@pytest.mark.asyncio
async def test_api_startup_admits_unpublished_settings(monkeypatch):
    from app import startup
    from app.config import settings

    monkeypatch.setattr(settings, "environment", "production")
    monkeypatch.setattr(settings, "jwt_secret_key", fresh_jwt())
    monkeypatch.setattr(settings, "encryption_keys", fresh_key())
    await startup.validate_settings(_context())


def test_api_startup_validates_before_the_database_step():
    from app import startup

    names = [s.name for s in startup.PRE_GATE_STEPS]
    assert names.index("secrets") < names.index("validate_settings") < names.index("database_connection")


# --- notebook gateway ----------------------------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["jwt_secret_key", "encryption_keys"])
async def test_the_gateway_refuses_a_published_value_before_initializing_adapters(monkeypatch, field):
    from app.adapters import registry
    from app.config import settings
    from app.notebook_gateway.app import create_app
    from app.settings_contract import SettingsError

    initialized = []

    async def _spy(*a, **k):
        initialized.append(True)

    monkeypatch.setattr(registry, "initialize_adapters", _spy)
    monkeypatch.setattr(settings, "environment", "production")
    monkeypatch.setattr(settings, "jwt_secret_key", fresh_jwt())
    monkeypatch.setattr(settings, "encryption_keys", fresh_key())
    monkeypatch.setattr(settings, field, PUBLISHED_JWT if field == "jwt_secret_key" else PUBLISHED_KEY)
    app = create_app()
    with pytest.raises(SettingsError):
        async with app.router.lifespan_context(app):
            pass
    assert initialized == []


# --- schema upgrade entrypoints --------------------------------------------------------------------------------------


def test_the_schema_upgrade_command_refuses_a_published_key_before_alembic(tmp_path):
    env = safe_env(BIOAF_ENCRYPTION_KEYS=PUBLISHED_KEY, BIOAF_DATABASE_URL="postgresql+asyncpg://x:y@127.0.0.1:9/z")
    proc = subprocess.run(
        [sys.executable, "-c", "import sys; from app import schema_upgrade; sys.exit(schema_upgrade.main(['run']))"],
        cwd=tmp_path,
        env={**env, "BIOAF_UPDATE_STATUS_DIR": str(tmp_path / "status")},
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == EX_CONFIG, proc.stdout + proc.stderr
    assert "BIOAF_ENCRYPTION_KEYS" in proc.stderr
    assert "Database upgrade failed" not in proc.stderr  # refused before the lifecycle, so nothing was recorded
    assert not (tmp_path / "status").exists() or not any((tmp_path / "status").iterdir())
    assert_value_free(proc, env)


def test_direct_alembic_mutation_refuses_a_published_key_before_connecting(tmp_path):
    env = safe_env(BIOAF_ENCRYPTION_KEYS=PUBLISHED_KEY, BIOAF_DATABASE_URL="postgresql+asyncpg://x:y@127.0.0.1:9/z")
    proc = subprocess.run(
        [sys.executable, "-m", "alembic", "-c", str(BACKEND / "alembic" / "alembic.ini"), "upgrade", "head"],
        cwd=BACKEND,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode != 0
    assert "BIOAF_ENCRYPTION_KEYS" in proc.stderr
    assert "refused" not in proc.stderr.lower() or "network" not in proc.stderr  # never reached the database
    assert "ConnectionRefusedError" not in proc.stderr and "OSError" not in proc.stderr
    for value in env["BIOAF_ENCRYPTION_KEYS"].split(","):
        assert value not in proc.stdout + proc.stderr
