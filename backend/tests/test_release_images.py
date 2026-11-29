"""Release and pull request image builds (plan 05).

The release publishes backend-init (the maintenance target) from the same checkout and at the same tag as the API
image, so Compose's backend-init:${BIOAF_IMAGE_TAG} always matches the backend. Every image targets linux/amd64,
the only acceptance architecture. Pull request builds, including fork and Dependabot ones, build and check the
maintenance target as well, with no secrets and no push.
"""

from __future__ import annotations

from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[2]
WORKFLOWS = REPO / ".github" / "workflows"


def _builds(workflow: str, job: str) -> list[dict]:
    steps = yaml.safe_load((WORKFLOWS / workflow).read_text())["jobs"][job]["steps"]
    return [s for s in steps if s.get("uses", "").startswith("docker/build-push-action@")]


def test_the_release_publishes_backend_init_beside_the_api_at_the_same_tag():
    builds = {s["name"]: s["with"] for s in _builds("release.yml", "publish-images")}
    api, init = builds["Build and push backend"], builds["Build and push backend-init"]
    assert api["target"] == "serving" and init["target"] == "maintenance"
    assert api["context"] == init["context"] == "./backend"
    assert api["file"] == init["file"] == "docker/Dockerfile.backend"
    tag = "${{ needs.release.outputs.tag }}"
    assert f"ghcr.io/bioaf/bioaf-backend:{tag}" in api["tags"]
    assert f"ghcr.io/bioaf/bioaf-backend-init:{tag}" in init["tags"]
    assert "ghcr.io/bioaf/bioaf-backend-init:latest" in init["tags"]


def test_every_release_image_targets_linux_amd64():
    for step in _builds("release.yml", "publish-images"):
        assert step["with"]["platforms"] == "linux/amd64", step["name"]


def test_pull_requests_build_and_check_the_maintenance_target_without_pushing():
    wf = yaml.safe_load((WORKFLOWS / "build.yml").read_text())
    assert wf["permissions"] == {"contents": "read"}
    job = wf["jobs"]["build-backend"]
    builds = [s["with"] for s in _builds("build.yml", "build-backend")]
    assert {b.get("target") for b in builds} == {"serving", "maintenance"}
    assert all(b["push"] is False and b["platforms"] == "linux/amd64" for b in builds)
    runs = "\n".join(s.get("run", "") for s in job["steps"])
    assert "check_image_contents.py image" in runs and "bioaf-backend-init" in runs
    assert "tests/integration/backend_init.sh" in runs
