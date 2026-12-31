"""Startup resolves the stored cloud before any provider consumer, and forgets it on unwind.

After the schema gate the stored ``cloud_provider`` selects every seam before the steps that build providers
(the direct log sink runs before registry initialization). An AWS installation therefore selects AWS on restart
with metadata unavailable and no bootstrap setting. A failure resolving identity is fatal rather than swallowed by
the optional metadata step, and the resolved identity does not outlive the lifespan that published it.
"""

from __future__ import annotations

from contextlib import AsyncExitStack, asynccontextmanager

import pytest

from app import startup
from app.config import settings
from app.platform import cloud_provider as cp
from app.platform.platform_config_service import PlatformConfigService

pytestmark = pytest.mark.asyncio


def _steps_through(name: str) -> list[startup.Step]:
    names = [s.name for s in startup.NORMAL_STEPS]
    return startup.NORMAL_STEPS[: names.index(name) + 1]


@asynccontextmanager
async def _lifespan(engine):
    """The lifespan's stacks as main.lifespan arranges them: after-work cleanup runs last on unwind."""
    ctx = startup.StartupContext(engine=engine, stack=AsyncExitStack(), subscriptions=AsyncExitStack())
    async with ctx.stack:
        await ctx.stack.enter_async_context(ctx.after_work)
        yield ctx


@pytest.fixture
def metadata_unavailable(monkeypatch):
    from app.services import bootstrap_metadata as bm

    monkeypatch.setattr(bm, "_read_explicit_cloud_provider", lambda: None)
    monkeypatch.setattr(bm, "_detect_cloud_provider", lambda: None)
    monkeypatch.setattr(bm, "_read_metadata_attribute", lambda url=None: None)


async def test_stored_aws_selects_aws_before_the_log_sink_with_metadata_unavailable(
    session, db_engine, monkeypatch, metadata_unavailable
):
    await PlatformConfigService.set(session, "cloud_provider", "aws")
    await PlatformConfigService.set(session, "gcp_project_id", "legacy-project")
    await session.commit()
    monkeypatch.setattr(settings, "log_delivery", "direct")
    seen: list[str] = []

    def fake_factory(backend=None):
        # The backend the real factory would resolve at this point of startup.
        seen.append(backend or cp.backend_for("log_sink"))
        raise LookupError("stop after recording the backend")

    monkeypatch.setattr("app.adapters.observability.create_log_sink_provider", fake_factory)
    async with _lifespan(db_engine) as ctx:
        await startup.run_steps(_steps_through("cloud_logging"), ctx)
        assert seen == ["aws"]
        assert cp.installation_identity().cloud == "aws"
        assert cp.installation_identity().source == "persisted"


async def test_legacy_gcp_without_row_or_metadata_keeps_gcp(session, db_engine, metadata_unavailable):
    async with _lifespan(db_engine) as ctx:
        await startup.run_steps(_steps_through("cloud_logging"), ctx)
        identity = cp.installation_identity()
        assert (identity.cloud, identity.source) == ("gcp", "default")
        assert cp.backend_for("credentials") == "gcp"


async def test_identity_failure_is_fatal_not_swallowed(session, db_engine, metadata_unavailable):
    await PlatformConfigService.set(session, "cloud_provider", "azure")
    await session.commit()
    with pytest.raises(cp.InvalidBackendError):
        async with _lifespan(db_engine) as ctx:
            await startup.run_steps(_steps_through("cloud_logging"), ctx)
    assert cp.installation_identity().source == "default"


async def test_identity_is_cleared_when_the_lifespan_unwinds(session, db_engine, metadata_unavailable):
    await PlatformConfigService.set(session, "cloud_provider", "aws")
    await session.commit()
    async with _lifespan(db_engine) as ctx:
        await startup.run_steps(_steps_through("cloud_logging"), ctx)
        assert cp.backend_for("storage") == "s3"
    assert cp.installation_identity().source == "default"
    assert cp.backend_for("storage") == "gcs"


async def test_bootstrap_aws_is_persisted_on_first_boot_without_metadata(session, db_engine, monkeypatch):
    from app.services import bootstrap_metadata as bm

    # The real explicit reader, so the bootstrap setting is consulted; every metadata read is unavailable.
    monkeypatch.setattr(bm, "_read_metadata_attribute", lambda url=None: None)
    monkeypatch.setattr(bm, "_detect_cloud_provider", lambda: None)
    monkeypatch.setattr(settings, "cloud_provider", "aws")
    monkeypatch.setattr(settings, "aws_account_id", "043671579834")
    monkeypatch.setattr(settings, "aws_region", "us-west-2")
    async with _lifespan(db_engine) as ctx:
        await startup.run_steps(_steps_through("cloud_logging"), ctx)
    stored = await PlatformConfigService.get_many(session, ["cloud_provider", "aws_account_id", "aws_region"])
    assert stored == {"cloud_provider": "aws", "aws_account_id": "043671579834", "aws_region": "us-west-2"}


async def test_bootstrap_mirror_never_overwrites_stored_account_or_region(
    session, db_engine, monkeypatch, metadata_unavailable
):
    await PlatformConfigService.set(session, "cloud_provider", "aws")
    await PlatformConfigService.set(session, "aws_account_id", "111111111111")
    await PlatformConfigService.set(session, "aws_region", "eu-west-1")
    await session.commit()
    monkeypatch.setattr(settings, "cloud_provider", "aws")
    monkeypatch.setattr(settings, "aws_account_id", "043671579834")
    monkeypatch.setattr(settings, "aws_region", "us-west-2")
    async with _lifespan(db_engine) as ctx:
        await startup.run_steps(_steps_through("cloud_logging"), ctx)
    stored = await PlatformConfigService.get_many(session, ["aws_account_id", "aws_region"])
    assert stored == {"aws_account_id": "111111111111", "aws_region": "eu-west-1"}


async def test_bootstrap_cloud_wins_over_host_detection_and_is_reported(session, db_engine, monkeypatch, caplog):
    """The intended cloud (BIOAF_CLOUD_PROVIDER) beats the metal detected; the mismatch is a safe diagnostic only."""
    import logging

    from app.services import bootstrap_metadata as bm

    monkeypatch.setattr(bm, "_read_metadata_attribute", lambda url=None: None)
    monkeypatch.setattr(bm, "_detect_cloud_provider", lambda: "gcp")
    monkeypatch.setattr(settings, "cloud_provider", "aws")
    with caplog.at_level(logging.WARNING, logger="bioaf.bootstrap_metadata"):
        async with _lifespan(db_engine) as ctx:
            await startup.run_steps(_steps_through("cloud_identity"), ctx)
            assert cp.installation_identity().cloud == "aws"
    assert await PlatformConfigService.get(session, "cloud_provider") == "aws"
    assert "mismatch" in caplog.text
