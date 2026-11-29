"""A changed built-in scientific image becomes a new EnvironmentVersion of the default environment (plan 05E).

The default environment ("bioAF scRNA-seq") is created on the first successful build. A later build whose
definition or pushed digest differs adds a new version beside the old ones instead of being skipped: prior versions,
their digests and their runs stay as they were, and each version launches the image its own build proved. A rebuild
that changes nothing adds nothing. Administrator-made environments are never touched.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import select

from app.adapters.image_build.base import BuildResult
from app.models.environment import Environment
from app.models.environment_version import EnvironmentVersion
from app.services import notebook_image_service as service
from app.services import notebook_runtime

URI = "us-docker.pkg.dev/p/r/bioaf-scrna:latest"
D1, D2 = "sha256:" + "1" * 64, "sha256:" + "2" * 64


def _evidence(digest: str) -> BuildResult:
    return BuildResult("SUCCESS", digest, {"contract": 2, "jupyter": "verified", "rstudio": "verified"})


async def _publish(session, digest: str, packages: str = "google-cloud-storage==3.17.2"):
    adapter = MagicMock()
    adapter.image_storage_pip_packages.return_value = packages
    with patch("app.adapters.registry.get_storage_adapter", return_value=adapter):
        await service._ensure_default_environment(session, URI, _evidence(digest), f"build-{digest[-1]}")
    await session.flush()


async def _versions(session):
    rows = (await session.execute(select(EnvironmentVersion).order_by(EnvironmentVersion.version_number))).scalars()
    return list(rows)


@pytest.mark.asyncio
async def test_a_changed_build_adds_a_version_and_keeps_the_old_one(session, admin_user):
    await _publish(session, D1)
    [v1] = await _versions(session)
    v1_snapshot = (v1.id, v1.image_uri, v1.definition_content, dict(v1.notebook_capability), v1.status)

    await _publish(session, D2, packages="google-cloud-storage==3.18.0")

    versions = await _versions(session)
    assert [v.version_number for v in versions] == [1, 2]
    old, new = versions
    assert (old.id, old.image_uri, old.definition_content, dict(old.notebook_capability), old.status) == v1_snapshot
    assert new.status == "ready" and new.environment_id == old.environment_id
    assert "google-cloud-storage==3.18.0" in new.definition_content
    # Each version launches the image its own build proved.
    assert notebook_runtime.launch_image(old.image_uri, old.notebook_capability).endswith(D1)
    assert notebook_runtime.launch_image(new.image_uri, new.notebook_capability).endswith(D2)
    assert len((await session.execute(select(Environment))).scalars().all()) == 1


@pytest.mark.asyncio
async def test_a_new_digest_alone_is_a_new_version(session, admin_user):
    await _publish(session, D1)
    await _publish(session, D2)
    assert [v.version_number for v in await _versions(session)] == [1, 2]


@pytest.mark.asyncio
async def test_a_rebuild_that_changes_nothing_adds_nothing(session, admin_user):
    await _publish(session, D1)
    await _publish(session, D1)
    assert [v.version_number for v in await _versions(session)] == [1]


@pytest.mark.asyncio
async def test_an_administrator_environment_is_never_versioned_by_the_build(session, admin_user):
    env = Environment(name="Lab env", organization_id=admin_user.organization_id, created_by_user_id=admin_user.id)
    session.add(env)
    await session.flush()
    await _publish(session, D1)
    assert await _versions(session) == []
