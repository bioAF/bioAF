"""One cellxgene recipe and lock for the release build and the customer cloud build (plan 05D).

The running backend uploads backend/app/services/cellxgene_recipe's Dockerfile and requirements.lock as the build
context; the release builds the same files (docker/Dockerfile.cellxgene is a byte-identical copy). Editing the copy
in docker/ alone fails here, so the deployed recipe cannot drift from the released one.
"""

from __future__ import annotations

import io
import re
import tarfile
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import yaml

from app.services import cellxgene_image_service as service

REPO = Path(__file__).resolve().parents[2]
RECIPE = REPO / "backend" / "app" / "services" / "cellxgene_recipe"


def test_the_release_copy_is_the_recipe():
    assert (REPO / "docker" / "Dockerfile.cellxgene").read_bytes() == (RECIPE / "Dockerfile").read_bytes()
    assert service.DOCKERFILE_CONTENT == (RECIPE / "Dockerfile").read_text()


def test_the_release_builds_the_recipe_directory():
    steps = yaml.safe_load((REPO / ".github" / "workflows" / "release.yml").read_text())["jobs"]["publish-images"][
        "steps"
    ]
    step = next(s for s in steps if s.get("name") == "Build and push cellxgene")
    assert step["with"]["context"] == "./backend/app/services/cellxgene_recipe"
    assert step["with"]["file"] == "docker/Dockerfile.cellxgene"


def test_every_package_is_installed_from_the_hashed_lock():
    dockerfile = (RECIPE / "Dockerfile").read_text()
    assert "--require-hashes -r /tmp/requirements.lock" in dockerfile
    assert not re.search(r"pip install (?!--no-cache-dir --require-hashes)", dockerfile)
    lock = (RECIPE / "requirements.lock").read_text()
    entries = re.findall(r"^([A-Za-z0-9_.-]+)==([^\s\\]+)((?:\s*\\\n\s+--hash=sha256:[0-9a-f]{64})+)", lock, re.M)
    pinned_lines = re.findall(r"^[A-Za-z0-9_.-]+==", lock, re.M)
    assert entries and len(entries) == len(pinned_lines), "every locked package carries hashes"
    locked = {name.lower(): version for name, version, _ in entries}
    for line in (RECIPE / "requirements.in").read_text().splitlines():
        if line and not line.startswith("#"):
            name, version = line.split("==")
            assert locked[name.lower()] == version


@pytest.mark.asyncio
async def test_the_cloud_build_context_carries_the_recipe_and_its_lock():
    uploaded = {}

    async def upload_file(uri, buf, content_type):
        uploaded["tar"] = buf.read()

    adapter = MagicMock()
    adapter.build_uri.side_effect = lambda bucket, path: f"gs://{bucket}/{path}"
    adapter.upload_file = AsyncMock(side_effect=upload_file)
    with patch("app.adapters.registry.get_storage_adapter", return_value=adapter):
        await service._upload_build_context(MagicMock(), "work")
    with tarfile.open(fileobj=io.BytesIO(uploaded["tar"]), mode="r:gz") as tar:
        files = {m.name: tar.extractfile(m).read() for m in tar.getmembers()}
    assert files == {
        "Dockerfile": (RECIPE / "Dockerfile").read_bytes(),
        "requirements.lock": (RECIPE / "requirements.lock").read_bytes(),
    }
