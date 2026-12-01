"""Credential admission (nov_sec plan 08B): published development keys are refused outside exact development.

The published values are read from where they are published (development Compose, the root example, the shared
test keyrings), so these tests prove that what a deployer could copy is refused, not that a list matches itself.
Every rejection message is checked for the rejected value: errors name settings and positions, never keys.
"""

from __future__ import annotations

import base64
import re
import secrets
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

from app import credential_admission as ca
from app.platform import keyring_file
from app.settings_contract import SettingsError

REPO = Path(__file__).resolve().parents[2]
DEV_COMPOSE = (REPO / "docker" / "docker-compose.dev.yml").read_text()
ROOT_EXAMPLE = (REPO / ".env.example").read_text()


def _published_fernet_keys() -> list[str]:
    tests = Path(__file__).resolve().parent
    conftest = (tests / "conftest.py").read_text()
    sanitizer = (tests / "test_log_sanitizer.py").read_text()

    keys = [re.search(r"BIOAF_ENCRYPTION_KEYS=(\S+)", DEV_COMPOSE).group(1)]
    keys += re.search(r'"BIOAF_ENCRYPTION_KEYS",\s*"([^"]+)"', conftest).group(1).split(",")
    keys.append("eBw4UgwPgLbUxEFsTZ74cefV1Vemr73qHGhZl0rAE8k=")  # tests/support/historical_runner.py until plan 08
    keys += re.findall(r'^KEY_[AB] = "([^"]+)"', sanitizer, flags=re.M)
    keys += [base64.urlsafe_b64encode(b"a" * 32).decode(), base64.urlsafe_b64encode(b"b" * 32).decode()]
    keys.append(base64.urlsafe_b64encode(bytes(32)).decode())  # app/cli/export_openapi.py's import-time placeholder
    keys = list(dict.fromkeys(keys))  # the development Compose key is also the shared test keyring's writer
    assert len(keys) == 8
    return keys


PUBLISHED_FERNET = _published_fernet_keys()
DEV_JWT = re.search(r"BIOAF_JWT_SECRET_KEY=(\S+)", ROOT_EXAMPLE).group(1)
FRESH_JWT = secrets.token_hex(32)  # generated: any fixed literal here would itself be published
STRICT_ENVIRONMENTS = ["production", "staging", "poc", "", "Development", " development", "development ", "DEV"]


def _fresh() -> str:
    return Fernet.generate_key().decode()


def _alternative_encoding(key: str) -> str:
    """The same 32 bytes, spelled with the standard alphabet where the urlsafe one has - or _."""
    alt = key.replace("-", "+").replace("_", "/")
    if alt == key:
        # No -/_ to swap: vary the final character's two unused bits, which every decoder ignores.
        raw = base64.urlsafe_b64decode(key)
        alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
        last = alphabet.index(key[42])
        alt = key[:42] + alphabet[last ^ 1] + key[43:]
        assert base64.urlsafe_b64decode(alt) == raw
    return alt


def _no_values(message: str, *values: str) -> None:
    for value in values:
        assert value not in message
    assert "generate-env --force" not in message


# --- the registry ----------------------------------------------------------------------------------------------


def test_the_development_compose_files_still_publish_the_values_these_tests_read():
    assert "BIOAF_ENVIRONMENT=development" in DEV_COMPOSE
    assert DEV_JWT in DEV_COMPOSE


@pytest.mark.parametrize("key", PUBLISHED_FERNET)
def test_every_published_fernet_key_is_recognized(key):
    assert keyring_file.published_entries([_fresh(), key]) == [1]


@pytest.mark.parametrize("key", PUBLISHED_FERNET)
def test_an_alternative_accepted_encoding_of_a_published_key_is_recognized(key):
    alt = _alternative_encoding(key)
    assert alt != key
    Fernet(alt.encode())  # still accepted by Fernet itself
    assert keyring_file.published_entries([alt]) == [0]


def test_a_freshly_generated_key_is_not_published():
    assert keyring_file.published_entries([_fresh(), keyring_file.generate_key()]) == []


# --- JWT ---------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("environment", STRICT_ENVIRONMENTS)
@pytest.mark.parametrize("variant", [str, str.upper])
def test_the_published_development_jwt_is_refused_outside_exact_development(environment, variant):
    with pytest.raises(SettingsError) as info:
        ca.check_jwt_secret(variant(DEV_JWT), environment=environment)
    message = str(info.value)
    assert "BIOAF_JWT_SECRET_KEY" in message and "development" in message
    assert "SECRET_KEY" in message and "sign" in message  # where to change it, and the session effect
    _no_values(message, DEV_JWT, DEV_JWT.upper())


# Every usable signing key published in the repository (nov_sec plan 08B.1 inventory), not only the development
# configuration: a value copied from a test or an integration harness signs tokens anyone can forge.
PUBLISHED_TEST_JWTS = [
    "SENTINEL-jwt-secret-0123456789abcdef0123456789",  # test_check_settings, test_compute_mode_settings
    "integration-check-0123456789abcdef0123456789abcdef",  # tests/integration/backend_init.sh
    "plan9-first-update-check-0123456789abcdef0123456789",  # tests/integration/first_update_from_release.sh
    "historical-upgrade-matrix-not-a-real-secret-0123456789",  # tests/support/historical_runner.py
    "jwt-canary-4d5e6f7a8b9c0d1e2f3a4b5c6d7e8f90",  # test_log_sanitizer
    "direct-jwt-canary-0123456789abcdef0123456789abcdef",  # test_direct_log_sink
    "startup-gate-test-secret-0123456789abcdef",  # test_startup_gate
    "startup-sequence-test-secret-0123456789abcdef",  # test_startup_sequence
    "schema-export-placeholder-not-a-secret-0000000000",  # app/cli/export_openapi.py
]


@pytest.mark.parametrize("environment", STRICT_ENVIRONMENTS)
@pytest.mark.parametrize("secret", PUBLISHED_TEST_JWTS)
def test_every_published_test_jwt_is_refused_outside_exact_development(environment, secret):
    with pytest.raises(SettingsError) as info:
        ca.check_jwt_secret(secret, environment=environment)
    _no_values(str(info.value), secret)


def test_the_published_development_jwt_is_accepted_in_exact_development():
    ca.check_jwt_secret(DEV_JWT, environment="development")


@pytest.mark.parametrize("environment", ["development", "production"])
@pytest.mark.parametrize(
    "secret", ["", "SENTINEL-tiny", "dev-secret-key-change-in-production", "CHANGE_ME_TO_RANDOM_STRING", "change_me"]
)
def test_defaults_placeholders_and_short_secrets_are_refused_in_every_environment(environment, secret):
    with pytest.raises(SettingsError) as info:
        ca.check_jwt_secret(secret, environment=environment)
    assert "BIOAF_JWT_SECRET_KEY" in str(info.value)
    if secret:
        _no_values(str(info.value), secret)


@pytest.mark.parametrize("environment", ["development", "production"])
def test_a_fresh_jwt_is_accepted(environment):
    ca.check_jwt_secret(FRESH_JWT, environment=environment)


# --- Fernet keyring ------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("environment", STRICT_ENVIRONMENTS)
@pytest.mark.parametrize("position", [0, 1, 2])
def test_a_published_key_in_any_position_is_refused_outside_exact_development(environment, position):
    published = PUBLISHED_FERNET[0]
    ring = [_fresh(), _fresh()]
    ring.insert(position, published)
    raw = ",".join(ring)
    with pytest.raises(SettingsError) as info:
        ca.check_encryption_keys(raw, environment=environment)
    message = str(info.value)
    assert "BIOAF_ENCRYPTION_KEYS" in message and f"entry {position}" in message
    assert "encryption-key-rotation" in message and "recover-encryption-keys" in message
    _no_values(message, *ring)


def test_published_keys_are_accepted_in_exact_development():
    assert ca.check_encryption_keys(",".join(PUBLISHED_FERNET), environment="development") == PUBLISHED_FERNET


def test_an_unpublished_ring_is_accepted_outside_development():
    ring = [_fresh(), _fresh()]
    assert ca.check_encryption_keys(",".join(ring), environment="production") == ring


@pytest.mark.parametrize("environment", ["development", "production"])
@pytest.mark.parametrize("raw", ["", " ", "not-a-key", "abc", f"{'A' * 44}", "x" * 44])
def test_missing_or_malformed_keyrings_are_refused_in_every_environment(environment, raw):
    with pytest.raises(SettingsError) as info:
        ca.check_encryption_keys(raw, environment=environment)
    message = str(info.value)
    assert "BIOAF_ENCRYPTION_KEYS" in message
    if raw.strip():
        _no_values(message, raw)


# --- recovery context ------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("environment", ["production", "development"])
def test_recovery_allows_published_readers_under_an_unpublished_primary(environment):
    ring = [_fresh(), *PUBLISHED_FERNET[:2]]
    assert ca.check_encryption_keys(",".join(ring), environment=environment, recovery=True) == ring


@pytest.mark.parametrize("environment", ["production", "development"])
def test_recovery_refuses_a_published_primary(environment):
    ring = [PUBLISHED_FERNET[0], _fresh()]
    with pytest.raises(SettingsError) as info:
        ca.check_encryption_keys(",".join(ring), environment=environment, recovery=True)
    assert "entry 0" in str(info.value)
    _no_values(str(info.value), *ring)


def test_recovery_still_refuses_a_malformed_keyring():
    with pytest.raises(SettingsError):
        ca.check_encryption_keys(f"{_fresh()},abc", environment="production", recovery=True)


# --- the unsupported provider -------------------------------------------------------------------------------------------


@pytest.mark.parametrize("environment", STRICT_ENVIRONMENTS)
def test_secret_manager_is_unsupported_outside_exact_development(environment):
    with pytest.raises(SettingsError) as info:
        ca.check_provider_support(environment=environment, use_secret_manager=True)
    message = str(info.value)
    assert "BIOAF_USE_SECRET_MANAGER" in message and "BIOAF_JWT_SECRET_KEY" in message


def test_secret_manager_stays_available_for_development_experiments():
    ca.check_provider_support(environment="development", use_secret_manager=True)


@pytest.mark.parametrize("environment", ["production", "development"])
def test_a_disabled_secret_manager_is_always_supported(environment):
    ca.check_provider_support(environment=environment, use_secret_manager=False)


# --- whole-settings admission ------------------------------------------------------------------------------------------


class _Settings:
    def __init__(self, **values):
        self.environment = "production"
        self.use_secret_manager = False
        self.jwt_secret_key = FRESH_JWT
        self.encryption_keys = _fresh()
        self.__dict__.update(values)


def test_admission_passes_unpublished_production_settings():
    ca.admit(_Settings())


@pytest.mark.parametrize(
    "values",
    [
        {"jwt_secret_key": DEV_JWT},
        {"encryption_keys": PUBLISHED_FERNET[0]},
        {"use_secret_manager": True},
    ],
    ids=["jwt", "fernet", "provider"],
)
def test_admission_refuses_each_unsafe_production_setting(values):
    with pytest.raises(SettingsError):
        ca.admit(_Settings(**values))


def test_admission_accepts_the_documented_development_fixtures():
    ca.admit(_Settings(environment="development", jwt_secret_key=DEV_JWT, encryption_keys=",".join(PUBLISHED_FERNET)))


def test_recovery_admission_ignores_the_jwt_and_allows_published_readers():
    ca.admit(
        _Settings(jwt_secret_key="", encryption_keys=f"{_fresh()},{PUBLISHED_FERNET[0]}"),
        recovery=True,
    )


def test_recovery_admission_keeps_the_provider_guard():
    with pytest.raises(SettingsError):
        ca.admit(_Settings(use_secret_manager=True), recovery=True)
