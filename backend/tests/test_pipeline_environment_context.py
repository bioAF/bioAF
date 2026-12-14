"""The build context a conda pipeline Environment Version uploads, per storage backend.

A pipeline Job saves ``/outputs`` with the storage adapter's own CLI command, run in the Environment
image (``CustomPipelineService._build_entrypoint_wrapper``). The image must therefore carry that CLI,
outside the user's conda environment, for the installation's backend: the Google CLI on GCS, the
AWS CLI on S3. These tests read the real tarball the build uploads, from the real adapters.
``test_pipeline_environment_image.py`` builds and runs it.
"""

from __future__ import annotations

import io
import json
import re
import tarfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.adapters.storage.gcs import GcsStorageProvider
from app.adapters.storage.s3 import S3StorageProvider
from app.services.environment_build_service import (
    BuildContextAttempt,
    _build_conda_dockerfile,
    _upload_version_build_context,
)
from app.services.environment_service import DEFAULT_PIPELINE_CONDA_YML
from app.settings_contract import ComputeMode

REPO = Path(__file__).resolve().parents[2]
PINS = {e["name"]: e["reference"] for e in json.loads((REPO / "docker/image-inputs.json").read_text())["images"]}

# A user definition that brings no storage packages of its own.
MINIMAL_YML = "name: qa-minimal\nchannels:\n  - conda-forge\ndependencies:\n  - python=3.12\n"
DEFINITIONS = {"default": DEFAULT_PIPELINE_CONDA_YML, "minimal": MINIMAL_YML}
PROVIDERS = {"gcs": GcsStorageProvider, "s3": S3StorageProvider}


def _version(definition: str) -> SimpleNamespace:
    return SimpleNamespace(
        id=7,
        environment_id=3,
        version_number=1,
        build_number=1,
        definition_format="conda",
        definition_content=definition,
    )


async def capture_context(mode_adapter_factory, backend: str, definition: str) -> dict[str, bytes]:
    """Every member of the archive ``_upload_version_build_context`` uploads, by name."""
    storage = mode_adapter_factory(PROVIDERS[backend], mode=ComputeMode.KUBERNETES)
    uploaded: dict[str, bytes] = {}

    async def upload(uri, body, content_type=None):
        uploaded["archive"] = body.getvalue()

    with (
        patch("app.adapters.registry.get_storage_adapter", return_value=storage),
        patch.object(type(storage), "upload_file", AsyncMock(side_effect=upload)),
    ):
        attempt = BuildContextAttempt(
            organization_id=1, environment_id=3, version_id=7, version_number=1, build_number=1
        )
        await _upload_version_build_context(
            None, "bioaf-working", _version(definition), "QA Env", "pipeline", attempt=attempt
        )
    with tarfile.open(fileobj=io.BytesIO(uploaded["archive"]), mode="r:gz") as tar:
        return {m.name: tar.extractfile(m).read() for m in tar.getmembers() if m.isfile()}


def _instructions(dockerfile: str) -> list[str]:
    """Dockerfile instructions with continuation lines joined."""
    return [line.strip() for line in dockerfile.replace("\\\n", " ").splitlines() if line.strip()]


@pytest.mark.parametrize("definition", sorted(DEFINITIONS))
@pytest.mark.parametrize("backend", sorted(PROVIDERS))
@pytest.mark.asyncio
async def test_the_context_keeps_the_definition_and_the_pinned_base(mode_adapter_factory, backend, definition):
    members = await capture_context(mode_adapter_factory, backend, DEFINITIONS[definition])
    assert members["environment.yml"] == DEFINITIONS[definition].encode()
    steps = _instructions(members["Dockerfile"].decode())
    assert [s for s in steps if s.startswith("FROM ")] == [f"FROM {PINS['miniconda3']}"]
    name = "bioaf-pipeline" if definition == "default" else "qa-minimal"
    assert steps[-3:] == [
        f'SHELL ["conda", "run", "-n", "{name}", "/bin/bash", "-c"]',
        f"ENV PATH /opt/conda/envs/{name}/bin:$PATH",
        "WORKDIR /home",
    ]


@pytest.mark.parametrize("backend", sorted(PROVIDERS))
@pytest.mark.asyncio
async def test_the_storage_cli_is_installed_once_before_the_user_environment(mode_adapter_factory, backend):
    members = await capture_context(mode_adapter_factory, backend, MINIMAL_YML)
    dockerfile = members["Dockerfile"].decode()
    layer = mode_adapter_factory(PROVIDERS[backend], mode=ComputeMode.KUBERNETES).pipeline_runtime_layer()
    assert layer and dockerfile.count(layer) == 1
    assert dockerfile.index(layer) < dockerfile.index("COPY environment.yml")


@pytest.mark.asyncio
async def test_an_s3_installation_image_carries_the_aws_cli_and_no_google_cli(mode_adapter_factory):
    dockerfile = (await capture_context(mode_adapter_factory, "s3", MINIMAL_YML))["Dockerfile"].decode()
    assert f"--from={PINS['aws-cli']}" in dockerfile
    assert "google-cloud-cli" not in dockerfile
    assert "packages.cloud.google.com" not in dockerfile


@pytest.mark.asyncio
async def test_a_gcs_installation_image_keeps_the_google_cli_and_gains_no_aws_cli(mode_adapter_factory):
    dockerfile = (await capture_context(mode_adapter_factory, "gcs", MINIMAL_YML))["Dockerfile"].decode()
    assert "apt-get install -y --no-install-recommends google-cloud-cli" in dockerfile
    assert "aws-cli" not in dockerfile


@pytest.mark.parametrize("backend", sorted(PROVIDERS))
def test_every_image_the_runtime_layer_names_is_a_recorded_pin(mode_adapter_factory, backend):
    layer = mode_adapter_factory(PROVIDERS[backend], mode=ComputeMode.KUBERNETES).pipeline_runtime_layer()
    for reference in re.findall(r"--from=(\S+)", layer):
        assert reference in PINS.values(), f"{reference} is not recorded in docker/image-inputs.json"


@pytest.mark.parametrize("backend", sorted(PROVIDERS))
def test_the_runtime_layer_is_fixed_text_independent_of_installation_settings(mode_adapter_factory, backend):
    first = mode_adapter_factory(PROVIDERS[backend], mode=ComputeMode.KUBERNETES)
    second = mode_adapter_factory(PROVIDERS[backend], mode=ComputeMode.LOCAL)
    assert first.pipeline_runtime_layer() == second.pipeline_runtime_layer()
    for forbidden in ("bioaf-working", "AKIA", "private_key", "${", "$("):
        assert forbidden not in first.pipeline_runtime_layer()


def test_a_direct_render_uses_the_selected_storage_backend():
    storage = S3StorageProvider(mode=ComputeMode.KUBERNETES)
    with patch("app.adapters.registry.get_storage_adapter", return_value=storage):
        dockerfile, yml = _build_conda_dockerfile(MINIMAL_YML, "QA Env")
    assert storage.pipeline_runtime_layer() in dockerfile
    assert yml == MINIMAL_YML
