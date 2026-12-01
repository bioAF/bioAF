"""Credential admission: the one check that the signing key and keyring are safe to serve with (nov_sec plan 08B).

Values published with bioAF (the development Compose file, the root example, documentation and shared test
keyrings) protect nothing. They are accepted only when ``BIOAF_ENVIRONMENT`` is exactly ``development``; every
other value, including an unset environment (``production``), typos and case or whitespace variants, gets strict
admission. Defaults, placeholders, short signing keys and missing or malformed keyrings are refused everywhere.

Side-effect free and value-free: every refusal is a :class:`SettingsError` naming settings and keyring positions,
never a value, and nothing here generates, rotates or regenerates a key. Callers: the settings check
(``app.cli.check_settings``), API startup, the notebook gateway, the schema upgrade entrypoints and the rotation
command. ``recovery`` is only for the offline keyring recovery (``./bioaf recover-encryption-keys``): published
readers may stay under a new unpublished primary, and the signing key is not needed to repair ciphertext.
"""

from __future__ import annotations

import hashlib
from typing import Protocol

from app.platform import keyring_file
from app.settings_contract import SettingsError

DEVELOPMENT = "development"
JWT_SETTING = "BIOAF_JWT_SECRET_KEY"
KEYS_SETTING = "BIOAF_ENCRYPTION_KEYS"
PROVIDER_SETTING = "BIOAF_USE_SECRET_MANAGER"
MIN_JWT_SECRET_LENGTH = 32
FERNET_KEY_LENGTH = 44
RUNBOOK = "docs/operations/encryption-key-rotation.md"

# Refused in every environment, compared case-insensitively: shipped defaults and placeholders.
INSECURE_JWT_SECRETS = frozenset(
    {
        "dev-secret-key-change-in-production",
        "change_me_to_random_string",
        "change_me",
    }
)

# Signing keys published as development configuration (.env.example, development Compose), as the SHA-256 of the
# lowercased value: refused outside exact development. Inventory: nov_sec plan 08B.1.
PUBLISHED_JWT_SHA256 = frozenset(
    {
        "c4a2c0dfa9e225da0a78f604a38855ef2da36cb903331c50ceb61cf2ed51c55d",  # .env.example, docker-compose.dev.yml
    }
)

JWT_ADVICE = (
    "Set a new random value (for example `openssl rand -hex 32`): the bundled Compose stack reads it from SECRET_KEY "
    f"in docker/.env; a direct launch sets {JWT_SETTING}. Replacing the signing key signs every user out (existing "
    "sessions and access tokens stop working)."
)


class AdmittedSettings(Protocol):
    environment: str
    use_secret_manager: bool
    jwt_secret_key: str
    encryption_keys: str


def is_development(environment: str) -> bool:
    return environment == DEVELOPMENT


def check_provider_support(*, environment: str, use_secret_manager: bool) -> None:
    """Secret Manager is not a supported key source outside exact development; refuse before any provider call."""
    if use_secret_manager and not is_development(environment):
        raise SettingsError(
            f"{PROVIDER_SETTING} is enabled, but Secret Manager is not a supported key source outside "
            f"BIOAF_ENVIRONMENT=development. Set {PROVIDER_SETTING}=false and supply the signing key in {JWT_SETTING} "
            "(the bundled Compose stack reads it from SECRET_KEY in docker/.env)."
        )


def jwt_structure_problem(secret: str) -> str | None:
    """Why ``secret`` is unusable in any environment, or None. Never includes the value."""
    if not secret:
        return f"{JWT_SETTING} is not set."
    if secret.lower() in INSECURE_JWT_SECRETS:
        return f"{JWT_SETTING} is a known insecure default."
    if len(secret) < MIN_JWT_SECRET_LENGTH:
        return f"{JWT_SETTING} is too short (minimum {MIN_JWT_SECRET_LENGTH} characters)."
    return None


def is_published_jwt(secret: str) -> bool:
    return hashlib.sha256(secret.lower().encode("utf-8")).hexdigest() in PUBLISHED_JWT_SHA256


def check_jwt_secret(secret: str, *, environment: str) -> None:
    problem = jwt_structure_problem(secret)
    if problem:
        raise SettingsError(f"{problem} {JWT_ADVICE}")
    if is_published_jwt(secret) and not is_development(environment):
        raise SettingsError(
            f"{JWT_SETTING} is a signing key published with bioAF's development files; it is accepted only when "
            f"BIOAF_ENVIRONMENT is exactly development. {JWT_ADVICE}"
        )


def parse_keys(raw: str) -> list[str]:
    """Comma-separated entries, blanks dropped (the environment-variable form has always tolerated them)."""
    return [k.strip() for k in (raw or "").split(",") if k.strip()]


def keyring_structure_problem(keys: list[str]) -> str | None:
    """Why the parsed keyring is unusable in any environment, or None. Never includes a key."""
    if not keys:
        return (
            f"{KEYS_SETTING} is not set. An installation that has stored encrypted data must restore its keyring "
            f"from backup ({RUNBOOK}); a new key would make that data unreadable."
        )
    for index, key in enumerate(keys):
        if len(key) != FERNET_KEY_LENGTH or not keyring_file.is_fernet_key(key):
            return f"{KEYS_SETTING} entry {index} is not a urlsafe-base64 Fernet key of 32 bytes."
    return None


def _entries(positions: list[int]) -> str:
    return " and ".join(f"entry {i}" for i in positions)


def check_encryption_keys(raw: str, *, environment: str, recovery: bool = False) -> list[str]:
    """The parsed keyring when it may be used; SettingsError otherwise. Every reader is checked, not only the primary."""
    keys = parse_keys(raw)
    problem = keyring_structure_problem(keys)
    if problem:
        raise SettingsError(problem)
    published = keyring_file.published_entries(keys)
    if recovery:
        if 0 in published:
            raise SettingsError(
                f"{KEYS_SETTING} entry 0 (the primary writer) is a published key. Keyring recovery needs a new, "
                "unpublished primary first; ./bioaf recover-encryption-keys prepends one."
            )
        return keys
    if published and not is_development(environment):
        raise SettingsError(
            f"{KEYS_SETTING} {_entries(published)}: published with bioAF's development or test files; such keys "
            "are accepted only when BIOAF_ENVIRONMENT is exactly development. Do not delete them or regenerate "
            "secrets: data encrypted under them would become unreadable. Run ./bioaf recover-encryption-keys, which "
            f"re-encrypts the data under a new key while the services are stopped ({RUNBOOK})."
        )
    return keys


def admit(settings: AdmittedSettings, *, recovery: bool = False) -> None:
    """Refuse unsupported or unsafe credentials before serving or changing state (SettingsError, value-free)."""
    check_provider_support(environment=settings.environment, use_secret_manager=settings.use_secret_manager)
    if not recovery:
        check_jwt_secret(settings.jwt_secret_key, environment=settings.environment)
    check_encryption_keys(settings.encryption_keys, environment=settings.environment, recovery=recovery)
