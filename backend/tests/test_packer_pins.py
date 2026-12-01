"""Packer and its plugins run at exact, reviewed releases on both clouds (plan 05.5 stage D).

GCP builds work-node images with the ``hashicorp/packer`` Cloud Build step; AWS builds them in CodeBuild with
the Packer release archive. Both run ``packer init``, which installs the googlecompute or amazon plugin. Every
one of those is pinned exactly and recorded in docker/image-inputs.json with evidence read from the released
binary. After ``packer init`` each build checks the installed plugin binary's hash before ``packer build``.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.adapters.image_build import aws as aws_image_build
from app.services import environment_build_service as ebs
from tests.test_environment_build_aws import _make_draft_conda_worknode_env, _seed_config

REPO = Path(__file__).resolve().parents[2]
MANIFEST = json.loads((REPO / "docker" / "image-inputs.json").read_text())


def _download(name: str) -> dict:
    return next(d for d in MANIFEST["downloads"] if d["name"] == name)


def _image(name: str) -> dict:
    return next(i for i in MANIFEST["images"] if i["name"] == name)


def _plugin_pin(template: str, plugin: str) -> str:
    block = re.search(rf"{plugin}\s*=\s*\{{(.*?)\}}", template, re.S)
    assert block, f"{plugin} is not a required plugin"
    return re.search(r'version\s*=\s*"([^"]+)"', block.group(1)).group(1)


@pytest.mark.parametrize(
    ("template", "plugin"),
    [(ebs.PACKER_VM_TEMPLATE, "googlecompute"), (ebs.PACKER_VM_TEMPLATE_AWS, "amazon")],
    ids=["gcp", "aws"],
)
def test_each_template_requires_exactly_the_recorded_plugin_release(template, plugin):
    entry = _download(f"packer-plugin-{plugin}")
    assert _plugin_pin(template, plugin) == f"= {entry['version']}"


def test_the_codebuild_buildspec_fetches_and_verifies_the_recorded_packer():
    entry = _download("packer")
    spec = aws_image_build._PACKER_BUILDSPEC
    assert aws_image_build._PACKER_VERSION == entry["version"]
    assert aws_image_build._PACKER_SHA256 == entry["sha256"]
    assert entry["url"] in spec
    # The archive is checked before it is extracted.
    assert spec.index(f"{entry['sha256']}  /tmp/packer.zip") < spec.index("unzip")


def test_the_codebuild_buildspec_verifies_the_installed_plugin_before_building():
    entry = _download("packer-plugin-amazon")
    spec = aws_image_build._PACKER_BUILDSPEC
    binary = f"packer-plugin-amazon_v{entry['version']}_x5.0_linux_amd64"
    check = f"{entry['binary_sha256']}  $PACKER_PLUGIN_PATH/github.com/hashicorp/amazon/{binary}"
    assert check in spec
    assert spec.index("packer init") < spec.index(check) < spec.index("packer build")


@pytest.mark.asyncio
async def test_the_gcp_cloud_build_uses_the_pinned_packer_image_and_verifies_the_plugin(session, admin_user):
    await _seed_config(
        session,
        gcp_project_id="bioaf-test",
        gcp_region="us-central1",
        gcp_service_account_email="sa@bioaf-test.iam.gserviceaccount.com",
        working_bucket_name="bioaf-working-xyz",
    )
    env, version = await _make_draft_conda_worknode_env(session, admin_user, "Bench Env")
    storage = MagicMock()
    storage.build_uri.side_effect = lambda b, k: f"gs://{b}/{k}"
    storage.write_text = AsyncMock()
    storage.cloud_build_copy_step.side_effect = lambda src, dest: {"name": "copy", "args": [src, dest]}
    captured: dict = {}

    def fake_request(credentials, method, url, body=None):
        captured["body"] = body
        return {"metadata": {"build": {"id": "gcp-build-1"}}}

    with (
        patch("app.adapters.registry.get_storage_adapter", return_value=storage),
        patch.object(ebs, "_get_credentials", AsyncMock(return_value=MagicMock())),
        patch.object(ebs, "_authorized_request", side_effect=fake_request),
        patch.object(ebs, "_render_packer_vm_template", return_value="template"),
    ):
        await ebs.EnvironmentBuildService.build_version(
            session, admin_user.organization_id, admin_user.id, env.id, version.id
        )

    steps = captured["body"]["steps"]
    reference = _image("packer")["reference"]
    packer_steps = [s for s in steps if "packer" in s["name"]]
    assert packer_steps and all(s["name"] == reference for s in packer_steps)
    init = next(i for i, s in enumerate(steps) if s.get("args", [None])[0] == "init")
    build = next(i for i, s in enumerate(steps) if s.get("args", [None])[0] == "build")
    plugin = _download("packer-plugin-googlecompute")
    binary = f"packer-plugin-googlecompute_v{plugin['version']}_x5.0_linux_amd64"
    checks = [i for i, s in enumerate(steps) if plugin["binary_sha256"] in " ".join(s.get("args", []))]
    assert checks and init < checks[0] < build
    assert binary in " ".join(steps[checks[0]]["args"])
    # Every Packer step installs to and reads from the same workspace plugin directory.
    for step in [*packer_steps, steps[checks[0]]]:
        assert "PACKER_PLUGIN_PATH=/workspace/.packer-plugins" in step.get("env", [])


def test_the_packer_image_is_the_signed_release_binary():
    image = _image("packer")
    assert image["kind"] == "build-step"
    assert image["version"] == _download("packer")["version"]
    assert "backend/app/services/environment_build_service.py" in image["consumers"]
    assert image["binary_sha256"] == _download("packer")["binary_sha256"]
