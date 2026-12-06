"""Tests for notebook image build service."""

import re

import pytest
import pytest_asyncio
from sqlalchemy import text
from unittest.mock import patch

from app.services.notebook_image_service import (
    build_notebook_image,
    get_image_uri,
    poll_image_build,
    DOCKERFILE_CONTENT,
)


def test_get_image_uri():
    """Image URI follows Artifact Registry convention."""
    uri = get_image_uri({"project_id": "my-project", "region": "us-central1"})
    assert uri == "us-central1-docker.pkg.dev/my-project/bioaf-images/bioaf-scrna:latest"


def test_dockerfile_content_not_empty():
    """Embedded Dockerfile content matches expected structure."""
    assert "FROM quay.io/jupyter/scipy-notebook" in DOCKERFILE_CONTENT
    assert "scanpy" in DOCKERFILE_CONTENT
    assert "rstudio-server" in DOCKERFILE_CONTENT
    assert "Seurat" in DOCKERFILE_CONTENT


def test_dockerfile_includes_single_cell_python_stack():
    """The bioinformatics Python stack a comp-bio needs is present."""
    for pkg in ("anndata", "scvi-tools", "harmonypy", "scrublet", "celltypist", "decoupler", "muon"):
        assert pkg in DOCKERFILE_CONTENT, f"missing Python package: {pkg}"


def test_dockerfile_includes_bulk_and_bioconductor_stack():
    """Bulk RNA-seq DE and core Bioconductor packages are present."""
    for pkg in ("DESeq2", "edgeR", "limma", "clusterProfiler", "SingleCellExperiment", "scran", "SingleR"):
        assert pkg in DOCKERFILE_CONTENT, f"missing Bioconductor/bulk package: {pkg}"


def test_dockerfile_includes_seurat_companions():
    """R packages that scRNA tutorials reach for beyond bare Seurat."""
    for pkg in ("hdf5r", "harmony", "presto"):
        assert pkg in DOCKERFILE_CONTENT, f"missing R companion package: {pkg}"


def test_dockerfile_uses_binary_package_repo():
    """R packages install from the Posit P3M binary repo for fast, reliable builds."""
    assert "packagemanager.posit.co" in DOCKERFILE_CONTENT
    assert "Rprofile.site" in DOCKERFILE_CONTENT


def test_dockerfile_fails_build_on_missing_r_packages():
    """A verification step turns silent install.packages() failures into build failures."""
    assert "installed.packages()" in DOCKERFILE_CONTENT
    assert "Missing R packages" in DOCKERFILE_CONTENT


def test_dockerfile_installs_openblas_runtime():
    """igraph's compiled .so links against libopenblas.so.0. Without the OpenBLAS
    runtime it fails to load, which cascades to Seurat, scran, batchelor, ggraph,
    clusterProfiler, fgsea, ComplexHeatmap (all igraph-dependent) and fails the build
    at the R package verification step. The apt step must install OpenBLAS."""
    assert "libopenblas" in DOCKERFILE_CONTENT


# The image must be reproducible: every input is pinned, nothing floats to :latest.
# An unpinned :latest is what broke build 28b547ac (upstream drift left R 4.1.2 too
# old for current packages). See ADR-066-era notebook-image hardening.
def test_dockerfile_pins_base_image_by_digest():
    assert re.search(r"FROM quay\.io/jupyter/scipy-notebook:[\w.-]+@sha256:", DOCKERFILE_CONTENT)
    assert "scipy-notebook:latest" not in DOCKERFILE_CONTENT


def test_dockerfile_pins_modern_r_from_rbuilds():
    # Ubuntu jammy ships R 4.1.2 (2021), too old for current CRAN/Bioconductor.
    # Install a pinned modern R from Posit r-builds instead.
    assert "cdn.posit.co/r/ubuntu-2604/pkgs/r-" in DOCKERFILE_CONTENT
    assert "ARG R_VERSION=" in DOCKERFILE_CONTENT
    assert "r-base r-base-dev" not in DOCKERFILE_CONTENT


def test_dockerfile_pins_cran_to_dated_snapshot():
    assert "ARG CRAN_SNAPSHOT=" in DOCKERFILE_CONTENT
    assert "resolute/${CRAN_SNAPSHOT}" in DOCKERFILE_CONTENT
    assert "resolute/latest" not in DOCKERFILE_CONTENT


def test_dockerfile_pins_bioconductor_release():
    assert "ARG BIOC_VERSION=" in DOCKERFILE_CONTENT
    assert "BiocManager::install(version=" in DOCKERFILE_CONTENT


def test_dockerfile_pins_presto_commit():
    assert "ARG PRESTO_REF=" in DOCKERFILE_CONTENT
    assert "ref='${PRESTO_REF}'" in DOCKERFILE_CONTENT


def test_dockerfile_pins_python_package_versions():
    assert "scanpy==" in DOCKERFILE_CONTENT
    assert "scvi-tools==" in DOCKERFILE_CONTENT


def test_dockerfile_prewarms_zellkonverters_python_environment():
    """`readH5AD` is how every Level-3 scRNA reproduction reads its input, and zellkonverter's default
    reader is a PYTHON one: basilisk stands up a private conda environment the first time it is
    called. Nothing here called it, so the build guard only proved the package was installed, and the
    environment was built at RUNTIME, inside the pod, on every single run -- an uncached cost and an
    undeclared hard dependency on conda-forge being reachable from the cluster.

    Observed on the demo 2026-08-25: a diagnostic pod's log is a full conda solve and install before
    `readH5AD` returns anything.

    Building it here bakes it into the image, and calling `readH5AD` for real is also the only thing
    that proves the reader works at all -- which the package-presence guard never did."""
    assert "readH5AD" in DOCKERFILE_CONTENT
    assert "BASILISK_USE_SYSTEM_DIR" in DOCKERFILE_CONTENT


def test_dockerfile_sets_basilisk_system_dir_before_installing_zellkonverter():
    """With BASILISK_USE_SYSTEM_DIR set, basilisk only builds a client's environment when the client
    package is INSTALLED, and refuses to build it lazily. Setting it after zellkonverter was installed
    left no environment for the prewarm `readH5AD` to use, so every image build failed there:
    "environment 'zellkonverterAnnDataEnv-0.10.9' should have been created during 'zellkonverter'
    installation" (Cloud Build 363fbd97 on the demo, 2026-11-11, 39 minutes in)."""
    env_at = DOCKERFILE_CONTENT.index("ENV BASILISK_USE_SYSTEM_DIR=1")
    install_at = DOCKERFILE_CONTENT.index("'zellkonverter'")
    assert env_at < install_at


def test_basilisk_python_is_installed_outside_the_notebook_home():
    """Bioconductor 3.24's basilisk builds zellkonverter's environments as virtualenvs on a pyenv
    Python under $HOME. Built with HOME=/home/jovyan, the pod's home volume hid that interpreter, so
    readH5AD failed in every session ("Specified version of python ... does not exist") although the
    build's prewarm passed (GKE, 2026-11-29). The install runs with HOME set to a fixed path in the image."""
    step = next(s for s in DOCKERFILE_CONTENT.split("\nRUN ") if "BiocManager::install(version=" in s)
    assert step.startswith("HOME=/opt/bioaf-basilisk-python ")


def test_the_build_fails_when_a_basilisk_environment_points_into_home():
    """The guard that would have caught the hidden interpreter: no symlink or venv home under /home."""
    guard_at = DOCKERFILE_CONTENT.index("basilisk environment depends on /home")
    assert DOCKERFILE_CONTENT.index("BiocManager::install(version=") < guard_at
    guard = DOCKERFILE_CONTENT[DOCKERFILE_CONTENT.rindex("\nRUN ", 0, guard_at) :]
    assert "-lname '/home/*'" in guard and "pyvenv.cfg" in guard


BASILISK_PYTHONS = ("3.9.23", "3.11.13", "3.12.11", "3.13.3", "3.14.10")


def test_basilisk_pythons_are_prebuilt_and_never_compiled():
    """zellkonverter 1.24 asks basilisk for these exact Pythons, and pyenv compiled each from source with LTO
    (~45-60 minutes of a ~100-minute build). They are installed as hash-checked prebuilt interpreters, each
    named to basilisk, and pyenv is disabled so a version the recipe misses fails the build instead of
    compiling silently."""
    import json
    from pathlib import Path

    from app.services import scrna_recipe

    assert scrna_recipe.BASILISK_PYTHONS == BASILISK_PYTHONS
    bioc_at = DOCKERFILE_CONTENT.index("BiocManager::install(version=")
    head = DOCKERFILE_CONTENT[:bioc_at]
    assert "BASILISK_NO_PYENV=1" in head
    install = next(s for s in head.split("\nRUN ") if "uv python install" in s)
    for version in BASILISK_PYTHONS:
        assert version in install
        major_minor = ".".join(version.split(".")[:2])
        var = "BASILISK_CUSTOM_PYTHON_" + version.replace(".", "_")
        path = f"/opt/bioaf-basilisk-python/cpython-{version}-linux-x86_64-gnu/bin/python{major_minor}"
        assert f"{var}={path}" in head
    inputs = json.loads((Path(__file__).resolve().parents[2] / "docker" / "image-inputs.json").read_text())
    uv = next(e for e in inputs["images"] if e["name"] == "uv-scientific")
    assert f"COPY --from={uv['reference']} /uv /usr/local/bin/uv" in head


def test_dockerfile_builds_hdf5r_against_system_hdf5():
    """hdf5r must link the system HDF5 (libhdf5-dev, on the runtime linker path),
    not the base image's conda HDF5 (libhdf5_hl.so.310, which is not). Building it
    with --with-hdf5 pointed at the system h5cc avoids the load failure."""
    assert "install.packages('hdf5r'" in DOCKERFILE_CONTENT
    assert "--with-hdf5=/usr/bin/h5cc" in DOCKERFILE_CONTENT


@pytest_asyncio.fixture
async def seed_build_config(session):
    """Seed platform_config with build-related keys."""
    for key, value in [
        ("gcp_project_id", "test-project"),
        ("gcp_region", "us-central1"),
        ("gcp_credential_source", "vm_default"),
        ("working_bucket_name", "bioaf-working-abc123"),
    ]:
        await session.execute(
            text(
                "INSERT INTO platform_config (key, value) VALUES (:k, :v) "
                "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"
            ),
            {"k": key, "v": value},
        )
    await session.commit()


@pytest.mark.asyncio
async def test_poll_image_build_no_active_build(session):
    """poll_image_build returns None when no build is active."""
    result = await poll_image_build(session)
    assert result is None


@pytest.mark.asyncio
async def test_poll_image_build_already_complete(session):
    """poll_image_build returns cached status for completed builds."""
    await session.execute(
        text(
            "INSERT INTO platform_config (key, value) VALUES (:k, :v) "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"
        ),
        {"k": "notebook_image_build_id", "v": "build-123"},
    )
    await session.execute(
        text(
            "INSERT INTO platform_config (key, value) VALUES (:k, :v) "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"
        ),
        {"k": "notebook_image_build_status", "v": "SUCCESS"},
    )
    await session.commit()

    result = await poll_image_build(session)
    assert result == "SUCCESS"


@pytest.mark.asyncio
async def test_poll_image_build_clears_image_on_failure(session, seed_build_config):
    """poll_image_build clears bioaf_scrna_image when build fails."""
    for key, value in [
        ("notebook_image_build_id", "build-456"),
        ("notebook_image_build_status", "WORKING"),
        ("bioaf_scrna_image", "us-central1-docker.pkg.dev/test/repo/bioaf-scrna:latest"),
    ]:
        await session.execute(
            text(
                "INSERT INTO platform_config (key, value) VALUES (:k, :v) "
                "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"
            ),
            {"k": key, "v": value},
        )
    await session.commit()

    with patch(
        "app.services.notebook_image_service.check_build_status",
        return_value="FAILURE",
    ):
        result = await poll_image_build(session)

    assert result == "FAILURE"

    # Image URI should be cleared
    row = (await session.execute(text("SELECT value FROM platform_config WHERE key = 'bioaf_scrna_image'"))).fetchone()
    assert row is not None
    assert row[0] == "null"


@pytest.mark.asyncio
async def test_build_notebook_image_clears_stale_uri(session, seed_build_config):
    """build_notebook_image clears any stale image URI before submitting a build."""
    # Seed a stale image URI from a previous failed attempt
    await session.execute(
        text(
            "INSERT INTO platform_config (key, value) VALUES (:k, :v) "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"
        ),
        {"k": "bioaf_scrna_image", "v": "us-central1-docker.pkg.dev/old/repo/bioaf-scrna:latest"},
    )
    await session.commit()

    with (
        patch(
            "app.services.notebook_image_service.ensure_image_repository",
            return_value="projects/test-project/locations/us-central1/repositories/bioaf-images",
        ),
        patch(
            "app.services.notebook_image_service.submit_image_build",
            return_value="new-build-id",
        ),
    ):
        build_id = await build_notebook_image(session)

    assert build_id == "new-build-id"

    # The stale image URI must be cleared (set to "null")
    row = (await session.execute(text("SELECT value FROM platform_config WHERE key = 'bioaf_scrna_image'"))).fetchone()
    assert row is not None
    assert row[0] == "null"


@pytest.mark.asyncio
async def test_build_notebook_image_does_not_write_image_uri(session, seed_build_config):
    """build_notebook_image must NOT write the final image URI; only poll does that."""
    with (
        patch(
            "app.services.notebook_image_service.ensure_image_repository",
            return_value="projects/test-project/locations/us-central1/repositories/bioaf-images",
        ),
        patch(
            "app.services.notebook_image_service.submit_image_build",
            return_value="build-789",
        ),
    ):
        await build_notebook_image(session)

    row = (await session.execute(text("SELECT value FROM platform_config WHERE key = 'bioaf_scrna_image'"))).fetchone()
    # Should be "null", not a real image URI
    assert row is not None
    assert row[0] == "null"


@pytest.mark.asyncio
async def test_poll_image_build_writes_uri_on_success(session, seed_build_config):
    """poll_image_build writes the image URI only when the build succeeds."""
    for key, value in [
        ("notebook_image_build_id", "build-success-1"),
        ("notebook_image_build_status", "WORKING"),
    ]:
        await session.execute(
            text(
                "INSERT INTO platform_config (key, value) VALUES (:k, :v) "
                "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"
            ),
            {"k": key, "v": value},
        )
    await session.commit()

    from app.adapters.image_build.base import BuildResult

    with (
        patch(
            "app.services.notebook_image_service.check_build_status",
            return_value="SUCCESS",
        ),
        # The build's result is readable (an unreadable one defers publishing).
        patch(
            "app.services.notebook_image_service.check_build_result",
            return_value=BuildResult("SUCCESS", None, None),
        ),
    ):
        result = await poll_image_build(session)

    assert result == "SUCCESS"

    # Image URI should now be set
    row = (await session.execute(text("SELECT value FROM platform_config WHERE key = 'bioaf_scrna_image'"))).fetchone()
    assert row is not None
    assert row[0] == "us-central1-docker.pkg.dev/test-project/bioaf-images/bioaf-scrna:latest"


class _RecordingRegistry:
    """The image registry provider: records each repository ensure, in call order with the build."""

    def __init__(self, events: list):
        self.events = events

    def ensure_repository(self, credentials, config, image_name):
        self.events.append(("ensure_repository", credentials, dict(config), image_name))
        return f"projects/{config.get('project_id')}/locations/{config.get('region')}/repositories/bioaf-images"


async def _build_with_recording_registry(session, cloud: str):
    from unittest.mock import AsyncMock

    events: list = []
    credentials = object()

    async def submit(session, platform, *_requester):
        events.append(("submit_image_build", platform.cloud_provider))
        return "build-1"

    with (
        patch("app.services.image_build_platform.get_cloud_provider", AsyncMock(return_value=cloud)),
        patch("app.services.notebook_image_service._get_credentials", AsyncMock(return_value=credentials)),
        patch(
            "app.services.notebook_image_service.get_image_registry_provider", return_value=_RecordingRegistry(events)
        ),
        patch("app.services.notebook_image_service.submit_image_build", side_effect=submit),
    ):
        build_id = await build_notebook_image(session)
    return build_id, events, credentials


async def _config(session, key):
    row = (await session.execute(text("SELECT value FROM platform_config WHERE key = :k"), {"k": key})).fetchone()
    return row[0] if row else None


@pytest.mark.asyncio
async def test_gcp_build_ensures_the_docker_repository_before_submitting_and_records_its_path(
    session, seed_build_config
):
    build_id, events, credentials = await _build_with_recording_registry(session, "gcp")

    assert build_id == "build-1"
    assert events == [
        (
            "ensure_repository",
            credentials,
            {"project_id": "test-project", "region": "us-central1"},
            "bioaf-scrna",
        ),
        ("submit_image_build", "gcp"),
    ]
    assert await _config(session, "artifact_registry_repo") == "us-central1-docker.pkg.dev/test-project/bioaf-images"


@pytest.mark.asyncio
async def test_aws_build_ensures_the_ecr_repository_and_records_no_artifact_registry_path(session):
    for key, value in [
        ("aws_account_id", "043671579834"),
        ("aws_region", "us-west-1"),
        ("aws_codebuild_project", "bioaf-image-build"),
    ]:
        await session.execute(
            text(
                "INSERT INTO platform_config (key, value) VALUES (:k, :v) "
                "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"
            ),
            {"k": key, "v": value},
        )
    await session.commit()

    _, events, _ = await _build_with_recording_registry(session, "aws")

    assert events == [
        (
            "ensure_repository",
            None,
            {"account_id": "043671579834", "region": "us-west-1", "codebuild_project": "bioaf-image-build"},
            "bioaf-scrna",
        ),
        ("submit_image_build", "aws"),
    ]
    assert await _config(session, "artifact_registry_repo") in (None, "null")


def test_r_extracts_archives_with_its_internal_tar_during_the_build():
    """GNU tar in the Ubuntu 26.04 base cannot create directories or files on the 4.14 kernel AWS
    CodeBuild runs ("Cannot mkdir: Function not implemented"; seen live 2026-12-05 installing presto),
    so every R archive extraction failed there. R's internal tar has no such kernel dependency. The
    settings are build ARGs: they reach every RUN step but do not persist into the image users run."""
    first_r_install = DOCKERFILE_CONTENT.index('R -e "install.packages(')
    for setting in ("ARG TAR=internal", "ARG R_INSTALL_TAR=internal"):
        assert setting in DOCKERFILE_CONTENT, setting
        assert DOCKERFILE_CONTENT.index(setting) < first_r_install, setting
    assert "ENV TAR=" not in DOCKERFILE_CONTENT
    assert "ENV R_INSTALL_TAR=" not in DOCKERFILE_CONTENT


def test_presto_installs_from_the_extracted_source_without_a_tar_rebuild():
    # remotes' default build=TRUE runs R CMD build (tar) and reinstalls from the new tarball.
    assert (
        "install_github('immunogenomics/presto', ref='${PRESTO_REF}', upgrade='never', build=FALSE)"
        in DOCKERFILE_CONTENT
    )
