"""The standalone scRNA image build uses the recipe the running backend builds (plan 05E).

``python -m app.cli.render_scrna_image --storage gcs|s3 --output-dir DIR`` writes the same build context
notebook_image_service uploads (Dockerfile and bioaf-notebook-check), with no database, secrets or deployment
settings. docker/Dockerfile.bioaf-scrna is its GCS output, checked here, and scripts/build-scrna-image.sh builds from
a fresh rendering for an explicit storage target, so there is no second hand-maintained recipe.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
BACKEND = REPO / "backend"


def _render(tmp_path: Path, storage: str) -> Path:
    out = tmp_path / storage
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("BIOAF_")}
    env.update(PYTHONPATH=str(BACKEND))
    done = subprocess.run(
        [sys.executable, "-m", "app.cli.render_scrna_image", "--storage", storage, "--output-dir", str(out)],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert done.returncode == 0, done.stderr
    return out


@pytest.mark.parametrize(
    ("storage", "packages"),
    [("gcs", "app.adapters.storage.gcs:GcsStorageProvider"), ("s3", "app.adapters.storage.s3:S3StorageProvider")],
)
def test_the_rendered_context_is_what_the_backend_uploads(tmp_path, storage, packages):
    import importlib

    from app.services import notebook_image_service, notebook_runtime

    module, cls = packages.split(":")
    provider = getattr(importlib.import_module(module), cls)()
    expected = notebook_image_service.DOCKERFILE_CONTENT.replace(
        "__STORAGE_PIP_PACKAGES__", provider.image_storage_pip_packages()
    )
    out = _render(tmp_path, storage)
    assert (out / "Dockerfile").read_text() == expected
    check = out / "bioaf-notebook-check"
    assert check.read_text() == notebook_runtime.CHECK_SCRIPT and os.access(check, os.X_OK)


def test_the_reference_dockerfile_is_the_gcs_rendering(tmp_path):
    out = _render(tmp_path, "gcs")
    assert (REPO / "docker" / "Dockerfile.bioaf-scrna").read_text() == (out / "Dockerfile").read_text()


def test_an_unknown_storage_target_is_refused(tmp_path):
    done = subprocess.run(
        [sys.executable, "-m", "app.cli.render_scrna_image", "--storage", "azure", "--output-dir", str(tmp_path / "x")],
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(BACKEND)},
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert done.returncode != 0


def test_the_script_builds_a_fresh_rendering_for_an_explicit_target():
    script = (REPO / "scripts" / "build-scrna-image.sh").read_text()
    assert "app.cli.render_scrna_image" in script and '--storage "$STORAGE"' in script
    assert "--platform linux/amd64" in script
    assert "docker/Dockerfile.bioaf-scrna" not in script.split("set -euo pipefail", 1)[1]
    assert "RepoDigests" in script  # the pushed digest is printed as build evidence


def test_the_r_package_is_verified_against_its_recorded_hash_before_it_is_installed():
    """Review round 1 (P2): the downloaded R .deb is checked before gdebi installs it, like RStudio's."""
    import json
    import re

    from app.services.scrna_recipe import DOCKERFILE_CONTENT

    sha = re.search(r"^ARG R_SHA256=([0-9a-f]{64})$", DOCKERFILE_CONTENT, re.M)
    assert sha, "the recipe records the R package's SHA-256"
    step = next(line for line in DOCKERFILE_CONTENT.split("\nRUN ") if "cdn.posit.co/r/" in line)
    assert step.index("sha256sum -c") < step.index("gdebi")
    downloads = {d["name"]: d for d in json.loads((REPO / "docker" / "image-inputs.json").read_text())["downloads"]}
    assert downloads["posit-r"]["sha256"] == sha.group(1)
    assert downloads["rstudio-server"]["sha256"]
