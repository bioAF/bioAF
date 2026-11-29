"""A successful cellxgene build is launched by the digest it produced, not the movable latest tag (plan 05D)."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.adapters.image_build.base import BuildResult
from app.platform.platform_config_service import PlatformConfigService
from app.services import cellxgene_image_service as service

DIGEST = "sha256:" + "c" * 64
URI = "us-central1-docker.pkg.dev/p/r/bioaf-cellxgene:latest"


async def _poll(session, result: BuildResult):
    await PlatformConfigService.set(session, "cellxgene_image_build_id", "b-1")
    await PlatformConfigService.set(session, "cellxgene_image_build_status", "WORKING")
    platform = MagicMock(has_target=True, config={})
    provider = MagicMock()
    provider.build_result.return_value = result
    with (
        patch.object(service, "resolve_image_platform", AsyncMock(return_value=platform)),
        patch.object(service, "resolve_image_credentials", AsyncMock(return_value=object())),
        patch.object(service, "check_build_status", AsyncMock(return_value="SUCCESS")),
        patch.object(service, "get_image_build_provider", return_value=provider),
        patch.object(service, "get_image_uri", return_value=URI),
        patch("app.services.infrastructure_operations.settle_external_build", AsyncMock()),
        patch("app.services.component_queue.process_queued_components", AsyncMock()),
    ):
        status = await service.poll_image_build(session)
    return status, await PlatformConfigService.get(session, "cellxgene_image")


@pytest.mark.asyncio
async def test_the_built_digest_is_what_launches(session):
    status, image = await _poll(session, BuildResult("SUCCESS", DIGEST, None))
    assert status == "SUCCESS"
    assert image == f"us-central1-docker.pkg.dev/p/r/bioaf-cellxgene@{DIGEST}"
    assert await PlatformConfigService.get(session, "cellxgene_image_digest") == DIGEST


@pytest.mark.asyncio
async def test_a_build_that_reports_no_digest_keeps_the_tag_and_records_none(session):
    status, image = await _poll(session, BuildResult("SUCCESS", None, None))
    assert status == "SUCCESS" and image == URI
    assert await PlatformConfigService.get(session, "cellxgene_image_digest") in (None, "null")
