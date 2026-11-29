"""A successful cellxgene build is launched by the digest it produced, never the movable latest tag (plan 05D).

Review round 1: when the digest cannot be read yet (a transient metadata failure), the build is not published by
tag. The next polls read the build's result again; after a bounded number of attempts the build is reported failed
so it can be rebuilt, and nothing ever launches the movable tag.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.adapters.image_build.base import BuildResult
from app.platform.platform_config_service import PlatformConfigService
from app.services import cellxgene_image_service as service

DIGEST = "sha256:" + "c" * 64
URI = "us-central1-docker.pkg.dev/p/r/bioaf-cellxgene:latest"
NO_DIGEST = BuildResult("SUCCESS", None, None)
UNREADABLE = BuildResult("UNKNOWN", None, None)


async def _poll(session, *results: BuildResult, start=True):
    if start:
        await PlatformConfigService.set(session, "cellxgene_image_build_id", "b-1")
        await PlatformConfigService.set(session, "cellxgene_image_build_status", "WORKING")
    platform = MagicMock(has_target=True, config={})
    provider = MagicMock()
    provider.build_result.side_effect = list(results)
    statuses = []
    with (
        patch.object(service, "resolve_image_platform", AsyncMock(return_value=platform)),
        patch.object(service, "resolve_image_credentials", AsyncMock(return_value=object())),
        patch.object(service, "check_build_status", AsyncMock(return_value="SUCCESS")),
        patch.object(service, "get_image_build_provider", return_value=provider),
        patch.object(service, "get_image_uri", return_value=URI),
        patch("app.services.infrastructure_operations.settle_external_build", AsyncMock()),
        patch("app.services.component_queue.process_queued_components", AsyncMock()),
    ):
        for _ in results:
            statuses.append(await service.poll_image_build(session))
    return statuses, await PlatformConfigService.get(session, "cellxgene_image")


@pytest.mark.asyncio
async def test_the_built_digest_is_what_launches(session):
    statuses, image = await _poll(session, BuildResult("SUCCESS", DIGEST, None))
    assert statuses == ["SUCCESS"]
    assert image == f"us-central1-docker.pkg.dev/p/r/bioaf-cellxgene@{DIGEST}"
    assert await PlatformConfigService.get(session, "cellxgene_image_digest") == DIGEST


@pytest.mark.asyncio
@pytest.mark.parametrize("first", [NO_DIGEST, UNREADABLE], ids=["no digest", "unreadable"])
async def test_a_missing_digest_defers_publication_and_is_read_again(session, first):
    statuses, image = await _poll(session, first, BuildResult("SUCCESS", DIGEST, None))
    assert image == f"us-central1-docker.pkg.dev/p/r/bioaf-cellxgene@{DIGEST}"
    assert statuses[-1] == "SUCCESS"


@pytest.mark.asyncio
async def test_no_tag_is_ever_published_while_the_digest_is_missing(session):
    statuses, image = await _poll(session, NO_DIGEST)
    assert image in (None, "null")


@pytest.mark.asyncio
async def test_a_digest_that_never_arrives_fails_the_build_instead_of_publishing_the_tag(session):
    statuses, image = await _poll(session, *([NO_DIGEST] * service.MAX_DIGEST_ATTEMPTS))
    assert statuses[-1] == "FAILURE"
    assert image in (None, "null")
    assert await PlatformConfigService.get(session, "cellxgene_image_build_status") == "FAILURE"


@pytest.mark.asyncio
@pytest.mark.parametrize("left_over", ["b-0:9", "9"], ids=["previous build", "unscoped count"])
async def test_a_new_build_gets_its_own_digest_allowance(session, left_over):
    """Review round 2 (P2): a rebuild inherited the previous build's count (nine), so its first missing
    digest exhausted the allowance and failed it. The count belongs to the build it was recorded for."""
    await PlatformConfigService.set(session, service.DIGEST_ATTEMPTS_KEY, left_over)
    statuses, image = await _poll(session, NO_DIGEST, BuildResult("SUCCESS", DIGEST, None))
    assert statuses == ["SUCCESS", "SUCCESS"]
    assert image == f"us-central1-docker.pkg.dev/p/r/bioaf-cellxgene@{DIGEST}"
