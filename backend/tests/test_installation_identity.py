"""Installation identity: which cloud the installation is, before and after the database is available.

Precedence (plan step 05 resolution table): after the schema gate the stored ``cloud_provider`` row wins; with no
row, a valid optional ``BIOAF_CLOUD_PROVIDER`` bootstrap value is used; with neither, the GCP compatibility default.
Before the database, an unloaded cache never discards a known bootstrap cloud.
"""

from __future__ import annotations

import logging

import pytest

from app.config import settings
from app.platform import cloud_provider as cp
from app.platform.platform_config_service import PlatformConfigService


def _stored(monkeypatch, values: dict[str, str]) -> None:
    async def fake_get_many(session, keys):
        return {k: v for k, v in values.items() if k in keys}

    monkeypatch.setattr(PlatformConfigService, "get_many", fake_get_many)


def test_unloaded_cache_without_bootstrap_is_the_gcp_default():
    identity = cp.installation_identity()
    assert identity.cloud == "gcp"
    assert identity.source == "default"
    assert cp.backend_for("credentials") == "gcp"


def test_unloaded_cache_honors_known_bootstrap_aws(monkeypatch):
    monkeypatch.setattr(settings, "cloud_provider", "aws")
    identity = cp.installation_identity()
    assert identity.cloud == "aws"
    assert identity.source == "bootstrap"
    for seam in cp.SEAMS:
        assert cp.backend_for(seam) == cp.POLICY["aws"][seam]


@pytest.mark.asyncio
async def test_stored_aws_row_selects_aws_with_no_bootstrap_or_metadata(monkeypatch):
    _stored(monkeypatch, {"cloud_provider": "aws"})
    await cp.load_resolved_backends(object())
    identity = cp.installation_identity()
    assert (identity.cloud, identity.source) == ("aws", "persisted")
    assert cp.backend_for("credentials") == "aws"


@pytest.mark.asyncio
async def test_no_row_uses_bootstrap_cloud(monkeypatch):
    monkeypatch.setattr(settings, "cloud_provider", "aws")
    _stored(monkeypatch, {})
    await cp.load_resolved_backends(object())
    identity = cp.installation_identity()
    assert (identity.cloud, identity.source) == ("aws", "bootstrap")
    assert cp.backend_for("storage") == "s3"


@pytest.mark.asyncio
async def test_no_row_and_no_bootstrap_is_the_gcp_default(monkeypatch):
    _stored(monkeypatch, {})
    await cp.load_resolved_backends(object())
    identity = cp.installation_identity()
    assert (identity.cloud, identity.source) == ("gcp", "default")
    assert cp.backend_for("storage") == "gcs"


@pytest.mark.asyncio
async def test_stored_cloud_wins_over_a_differing_bootstrap_value_with_a_diagnostic(monkeypatch, caplog):
    monkeypatch.setattr(settings, "cloud_provider", "aws")
    _stored(monkeypatch, {"cloud_provider": "gcp"})
    with caplog.at_level(logging.WARNING, logger="bioaf.cloud_provider"):
        await cp.load_resolved_backends(object())
    identity = cp.installation_identity()
    assert (identity.cloud, identity.source) == ("gcp", "persisted")
    assert identity.bootstrap_cloud == "aws"
    assert cp.backend_for("credentials") == "gcp"
    assert any("BIOAF_CLOUD_PROVIDER" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_failed_load_publishes_nothing(monkeypatch):
    _stored(monkeypatch, {"cloud_provider": "aws"})
    await cp.load_resolved_backends(object())
    _stored(monkeypatch, {"cloud_provider": "gcp", "storage_backend": "s3"})
    with pytest.raises(cp.InvalidBackendError):
        await cp.load_resolved_backends(object())
    # The earlier successful resolution is untouched: neither a partial cache nor a different identity.
    assert cp.installation_identity().cloud == "aws"
    assert cp.backend_for("storage") == "s3"


@pytest.mark.asyncio
async def test_reset_clears_identity_and_backends(monkeypatch):
    _stored(monkeypatch, {"cloud_provider": "aws"})
    await cp.load_resolved_backends(object())
    cp.reset_resolved_backends()
    assert cp.installation_identity().source == "default"
    assert cp.backend_for("credentials") == "gcp"


def test_identity_carries_no_credential_material():
    fields = set(cp.InstallationIdentity.__dataclass_fields__)
    assert fields == {"cloud", "source", "bootstrap_cloud"}


@pytest.mark.asyncio
async def test_a_differing_bootstrap_value_is_reported_once_per_lifespan(monkeypatch, caplog):
    """Startup resolves identity and the registry reloads it; the operator sees the conflict once, not per load."""
    monkeypatch.setattr(settings, "cloud_provider", "gcp")
    _stored(monkeypatch, {"cloud_provider": "aws"})
    with caplog.at_level(logging.WARNING, logger="bioaf.cloud_provider"):
        await cp.load_resolved_backends(object())
        await cp.load_resolved_backends(object())
    assert sum("BIOAF_CLOUD_PROVIDER" in r.getMessage() for r in caplog.records) == 1
    cp.reset_resolved_backends()
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="bioaf.cloud_provider"):
        await cp.load_resolved_backends(object())
    assert sum("BIOAF_CLOUD_PROVIDER" in r.getMessage() for r in caplog.records) == 1
