"""The process-exit key validators (app.config) keep their interface but share the admission core's diagnostics.

They stay structural and environment-agnostic (encryption_service validates at import, so the offline keyring
recovery can still import it with a published reader). Their advice no longer tells an operator to regenerate
every secret, which would make stored ciphertext unreadable (nov_sec plan 08B.3).
"""

from __future__ import annotations

import logging

import pytest
from cryptography.fernet import Fernet

from app.config import INSECURE_JWT_SECRETS, MIN_JWT_SECRET_LENGTH, validate_encryption_keys, validate_jwt_secret


def _fatal(caplog) -> str:
    return "\n".join(r.getMessage() for r in caplog.records if r.levelno >= logging.CRITICAL)


@pytest.mark.parametrize("secret", ["", "CHANGE_ME", "SENTINEL-tiny"])
def test_jwt_refusals_name_the_real_setting_sources_and_never_advise_regenerating_everything(caplog, secret):
    with pytest.raises(SystemExit):
        validate_jwt_secret(secret)
    message = _fatal(caplog)
    assert "SECRET_KEY" in message and "BIOAF_JWT_SECRET_KEY" in message
    assert "generate-env" not in message
    if secret:
        assert secret not in message


@pytest.mark.parametrize("raw", ["", "abc", "FRESH,xyz"])
def test_keyring_refusals_point_to_restore_or_the_runbook_never_to_regeneration(caplog, raw):
    raw = raw.replace("FRESH", Fernet.generate_key().decode())
    with pytest.raises(SystemExit):
        validate_encryption_keys(raw)
    message = _fatal(caplog)
    assert "BIOAF_ENCRYPTION_KEYS" in message
    assert "generate-env" not in message
    for part in raw.split(","):
        if part:
            assert part not in message


def test_the_import_time_keyring_check_stays_structural_so_recovery_can_load_a_published_reader():
    published = "yQWeSjhut-D91YUcqvDUfQ62wQHNq1G3vUstCSJpk9U="  # docker/docker-compose.dev.yml
    fresh = Fernet.generate_key().decode()
    assert validate_encryption_keys(f"{fresh},{published}") == [fresh, published]


def test_the_insecure_default_blocklist_is_still_exported():
    assert "change_me" in INSECURE_JWT_SECRETS


def test_the_written_out_minimum_matches_the_enforced_one(caplog):
    with pytest.raises(SystemExit):
        validate_jwt_secret("x" * (MIN_JWT_SECRET_LENGTH - 1))
    assert f"shorter than {MIN_JWT_SECRET_LENGTH} characters" in _fatal(caplog)
