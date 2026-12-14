import pytest
import pytest_asyncio

from app.services.auth_service import AuthService


@pytest_asyncio.fixture
async def bench_token(bench_user) -> str:
    return AuthService.create_token(
        bench_user.id,
        bench_user.email,
        bench_user.role_id,
        bench_user.organization_id,
        role_name="bench",
    )


# --- Environment CRUD tests ---


@pytest.mark.asyncio
async def test_list_environments_empty(client, admin_token):
    """List environments returns empty when none created."""
    response = await client.get(
        "/api/v1/environments",
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert response.status_code == 200
    data = response.json()
    assert data["total"] == 0
    assert data["environments"] == []


@pytest.mark.asyncio
async def test_create_environment(client, admin_token):
    """Admin can create an environment."""
    response = await client.post(
        "/api/v1/environments",
        json={"name": "seurat-gpu", "description": "GPU-accelerated Seurat", "visibility": "organization"},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert response.status_code == 201
    data = response.json()
    assert data["name"] == "seurat-gpu"
    assert data["description"] == "GPU-accelerated Seurat"
    assert data["visibility"] == "organization"
    assert data["version_count"] == 0
    assert data["latest_version"] is None
    assert data["id"] > 0


@pytest.mark.asyncio
async def test_create_environment_duplicate_name(client, admin_token):
    """Cannot create two environments with the same name in one org."""
    await client.post(
        "/api/v1/environments",
        json={"name": "my-env"},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    response = await client.post(
        "/api/v1/environments",
        json={"name": "my-env"},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert response.status_code == 409
    assert "already exists" in response.json()["detail"]


@pytest.mark.asyncio
async def test_get_environment_detail(client, admin_token):
    """Get environment by ID with versions list."""
    create_resp = await client.post(
        "/api/v1/environments",
        json={"name": "test-env", "description": "Test"},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    env_id = create_resp.json()["id"]

    response = await client.get(
        f"/api/v1/environments/{env_id}",
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert response.status_code == 200
    data = response.json()
    assert data["name"] == "test-env"
    assert data["versions"] == []


@pytest.mark.asyncio
async def test_get_environment_not_found(client, admin_token):
    response = await client.get(
        "/api/v1/environments/99999",
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_update_environment(client, admin_token):
    """Update environment metadata."""
    create_resp = await client.post(
        "/api/v1/environments",
        json={"name": "updatable-env"},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    env_id = create_resp.json()["id"]

    response = await client.put(
        f"/api/v1/environments/{env_id}",
        json={"description": "Updated description", "visibility": "organization"},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert response.status_code == 200
    data = response.json()
    assert data["description"] == "Updated description"
    assert data["visibility"] == "organization"


@pytest.mark.asyncio
async def test_delete_environment(client, admin_token):
    """Admin can delete an environment."""
    create_resp = await client.post(
        "/api/v1/environments",
        json={"name": "deletable-env"},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    env_id = create_resp.json()["id"]

    response = await client.delete(
        f"/api/v1/environments/{env_id}",
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert response.status_code == 204

    # Verify deleted
    get_resp = await client.get(
        f"/api/v1/environments/{env_id}",
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert get_resp.status_code == 404


# --- Permission tests ---


@pytest.mark.asyncio
async def test_viewer_can_list_environments(client, viewer_token):
    """Viewers can list environments."""
    response = await client.get(
        "/api/v1/environments",
        headers={"Authorization": f"Bearer {viewer_token}"},
    )
    assert response.status_code == 200


@pytest.mark.asyncio
async def test_viewer_cannot_create_environment(client, viewer_token):
    """Viewers cannot create environments."""
    response = await client.post(
        "/api/v1/environments",
        json={"name": "viewer-env"},
        headers={"Authorization": f"Bearer {viewer_token}"},
    )
    assert response.status_code == 403


@pytest.mark.asyncio
async def test_viewer_cannot_delete_environment(client, admin_token, viewer_token):
    """Viewers cannot delete environments."""
    create_resp = await client.post(
        "/api/v1/environments",
        json={"name": "protected-env"},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    env_id = create_resp.json()["id"]

    response = await client.delete(
        f"/api/v1/environments/{env_id}",
        headers={"Authorization": f"Bearer {viewer_token}"},
    )
    assert response.status_code == 403


@pytest.mark.asyncio
async def test_comp_bio_can_create_environment(client, comp_bio_token):
    """comp_bio role can create environments."""
    response = await client.post(
        "/api/v1/environments",
        json={"name": "compbio-env", "description": "For comp bio"},
        headers={"Authorization": f"Bearer {comp_bio_token}"},
    )
    assert response.status_code == 201


@pytest.mark.asyncio
async def test_bench_cannot_create_environment(client, bench_token):
    """bench role cannot create environments (only view)."""
    response = await client.post(
        "/api/v1/environments",
        json={"name": "bench-env"},
        headers={"Authorization": f"Bearer {bench_token}"},
    )
    assert response.status_code == 403


# --- Version tests ---


@pytest.mark.asyncio
async def test_create_version(client, admin_token):
    """Create a version for an environment."""
    create_resp = await client.post(
        "/api/v1/environments",
        json={"name": "versioned-env"},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    env_id = create_resp.json()["id"]

    response = await client.post(
        f"/api/v1/environments/{env_id}/versions",
        json={
            "definition_format": "dockerfile",
            "definition_content": "FROM python:3.11\nRUN pip install scanpy",
        },
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert response.status_code == 201
    data = response.json()
    assert data["version_number"] == 1
    assert data["status"] == "draft"
    assert data["definition_format"] == "dockerfile"
    assert "scanpy" in data["definition_content"]


@pytest.mark.asyncio
async def test_version_auto_increment(client, admin_token):
    """Version numbers auto-increment per environment."""
    create_resp = await client.post(
        "/api/v1/environments",
        json={"name": "multi-version-env"},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    env_id = create_resp.json()["id"]

    # Create version 1
    v1 = await client.post(
        f"/api/v1/environments/{env_id}/versions",
        json={"definition_format": "dockerfile", "definition_content": "FROM python:3.11"},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert v1.json()["version_number"] == 1

    # Create version 2
    v2 = await client.post(
        f"/api/v1/environments/{env_id}/versions",
        json={"definition_format": "dockerfile", "definition_content": "FROM python:3.12"},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert v2.json()["version_number"] == 2

    # Create version 3
    v3 = await client.post(
        f"/api/v1/environments/{env_id}/versions",
        json={"definition_format": "conda", "definition_content": "name: myenv\ndependencies:\n  - python=3.11"},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert v3.json()["version_number"] == 3


@pytest.mark.asyncio
async def test_get_version_detail(client, admin_token):
    """Get a specific version by ID."""
    create_resp = await client.post(
        "/api/v1/environments",
        json={"name": "detail-env"},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    env_id = create_resp.json()["id"]

    ver_resp = await client.post(
        f"/api/v1/environments/{env_id}/versions",
        json={"definition_format": "dockerfile", "definition_content": "FROM ubuntu:22.04"},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    ver_id = ver_resp.json()["id"]

    response = await client.get(
        f"/api/v1/environments/{env_id}/versions/{ver_id}",
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert response.status_code == 200
    data = response.json()
    assert data["version_number"] == 1
    assert data["definition_content"] == "FROM ubuntu:22.04"
    assert data["build_id"] is None
    assert data["image_uri"] is None


@pytest.mark.asyncio
async def test_environment_detail_includes_versions(client, admin_token):
    """Environment detail endpoint includes version summaries."""
    create_resp = await client.post(
        "/api/v1/environments",
        json={"name": "with-versions"},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    env_id = create_resp.json()["id"]

    await client.post(
        f"/api/v1/environments/{env_id}/versions",
        json={"definition_format": "dockerfile", "definition_content": "FROM python:3.11"},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    await client.post(
        f"/api/v1/environments/{env_id}/versions",
        json={"definition_format": "dockerfile", "definition_content": "FROM python:3.12"},
        headers={"Authorization": f"Bearer {admin_token}"},
    )

    response = await client.get(
        f"/api/v1/environments/{env_id}",
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    data = response.json()
    assert len(data["versions"]) == 2
    # Sorted descending by version_number
    assert data["versions"][0]["version_number"] == 2
    assert data["versions"][1]["version_number"] == 1


@pytest.mark.asyncio
async def test_list_environments_shows_version_count(client, admin_token):
    """List endpoint includes version count and latest version."""
    create_resp = await client.post(
        "/api/v1/environments",
        json={"name": "counted-env"},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    env_id = create_resp.json()["id"]

    await client.post(
        f"/api/v1/environments/{env_id}/versions",
        json={"definition_format": "dockerfile", "definition_content": "FROM python:3.11"},
        headers={"Authorization": f"Bearer {admin_token}"},
    )

    response = await client.get(
        "/api/v1/environments",
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    data = response.json()
    env = next(e for e in data["environments"] if e["name"] == "counted-env")
    assert env["version_count"] == 1
    assert env["latest_version"]["version_number"] == 1
    assert env["latest_version"]["status"] == "draft"


@pytest.mark.asyncio
async def test_viewer_cannot_create_version(client, admin_token, viewer_token):
    """Viewers cannot create versions (requires environments.create)."""
    create_resp = await client.post(
        "/api/v1/environments",
        json={"name": "viewer-test-env"},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    env_id = create_resp.json()["id"]

    response = await client.post(
        f"/api/v1/environments/{env_id}/versions",
        json={"definition_format": "dockerfile", "definition_content": "FROM python:3.11"},
        headers={"Authorization": f"Bearer {viewer_token}"},
    )
    assert response.status_code == 403


@pytest.mark.asyncio
async def test_viewer_cannot_trigger_build(client, admin_token, viewer_token):
    """Viewers cannot trigger builds (requires environments.build)."""
    create_resp = await client.post(
        "/api/v1/environments",
        json={"name": "build-test-env"},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    env_id = create_resp.json()["id"]

    ver_resp = await client.post(
        f"/api/v1/environments/{env_id}/versions",
        json={"definition_format": "dockerfile", "definition_content": "FROM python:3.11"},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    ver_id = ver_resp.json()["id"]

    response = await client.post(
        f"/api/v1/environments/{env_id}/versions/{ver_id}/build",
        headers={"Authorization": f"Bearer {viewer_token}"},
    )
    assert response.status_code == 403


@pytest.mark.asyncio
async def test_invalid_definition_format(client, admin_token):
    """Reject invalid definition_format values."""
    create_resp = await client.post(
        "/api/v1/environments",
        json={"name": "invalid-fmt-env"},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    env_id = create_resp.json()["id"]

    response = await client.post(
        f"/api/v1/environments/{env_id}/versions",
        json={"definition_format": "invalid", "definition_content": "FROM python:3.11"},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_conda_version_creation(client, admin_token):
    """Create a conda-format version."""
    create_resp = await client.post(
        "/api/v1/environments",
        json={"name": "conda-env"},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    env_id = create_resp.json()["id"]

    conda_yml = "name: bioaf-conda\nchannels:\n  - conda-forge\ndependencies:\n  - python=3.11\n  - scanpy\n"
    response = await client.post(
        f"/api/v1/environments/{env_id}/versions",
        json={"definition_format": "conda", "definition_content": conda_yml},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert response.status_code == 201
    data = response.json()
    assert data["definition_format"] == "conda"
    assert "scanpy" in data["definition_content"]


@pytest.mark.asyncio
async def test_delete_environment_cascades_versions(client, admin_token):
    """Deleting an environment removes its versions."""
    create_resp = await client.post(
        "/api/v1/environments",
        json={"name": "cascade-env"},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    env_id = create_resp.json()["id"]

    ver_resp = await client.post(
        f"/api/v1/environments/{env_id}/versions",
        json={"definition_format": "dockerfile", "definition_content": "FROM python:3.11"},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    ver_id = ver_resp.json()["id"]

    # Delete environment
    response = await client.delete(
        f"/api/v1/environments/{env_id}",
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert response.status_code == 204

    # Version should also be gone
    ver_check = await client.get(
        f"/api/v1/environments/{env_id}/versions/{ver_id}",
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert ver_check.status_code == 404


@pytest.mark.asyncio
async def test_build_logs_endpoint(client, admin_token):
    """Build logs endpoint returns status for a version."""
    create_resp = await client.post(
        "/api/v1/environments",
        json={"name": "logs-env"},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    env_id = create_resp.json()["id"]

    ver_resp = await client.post(
        f"/api/v1/environments/{env_id}/versions",
        json={"definition_format": "dockerfile", "definition_content": "FROM python:3.11"},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    ver_id = ver_resp.json()["id"]

    response = await client.get(
        f"/api/v1/environments/{env_id}/versions/{ver_id}/logs",
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "draft"
    assert data["build_id"] is None


# --- Build error surfacing tests ---


@pytest.mark.asyncio
async def test_trigger_build_surfaces_real_error_message(monkeypatch, client, admin_token):
    """When the build pipeline raises a non-ValueError (e.g. a cloud API
    failure), the endpoint returns a structured, plain error instead of a 500
    with no body (which the frontend renders as "Unknown error"). The provider's
    own text (account IDs, role ARNs, request IDs) stays in the server log
    (step 08, owner decision)."""
    from app.services import environment_build_service

    create_resp = await client.post(
        "/api/v1/environments",
        json={"name": "fail-build-env", "environment_type": "work_node"},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    env_id = create_resp.json()["id"]

    ver_resp = await client.post(
        f"/api/v1/environments/{env_id}/versions",
        json={"definition_format": "conda", "definition_content": "name: x\ndependencies: []\n"},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    ver_id = ver_resp.json()["id"]

    async def explode(*args, **kwargs):
        raise RuntimeError("packer step failed: permission denied on bucket")

    monkeypatch.setattr(environment_build_service.EnvironmentBuildService, "build_version", explode)

    response = await client.post(
        f"/api/v1/environments/{env_id}/versions/{ver_id}/build",
        headers={"Authorization": f"Bearer {admin_token}"},
    )

    assert response.status_code == 500
    body = response.json()
    detail = body.get("detail", "")
    assert "packer step failed" not in detail and "permission denied" not in detail, body
    assert detail == (
        "Build failed to start. An administrator can find the technical details in the server logs "
        f"for environment version {ver_id}."
    )


# --- Default-environment seeder tests ---


@pytest.mark.asyncio
async def test_ensure_default_notebook_environment_seeds(session, admin_user):
    """Seeder creates a draft notebook environment when none exists."""
    from sqlalchemy import select

    from app.models.environment import Environment
    from app.models.environment_version import EnvironmentVersion
    from app.services.environment_service import ensure_default_notebook_environment

    await ensure_default_notebook_environment(session)
    await session.commit()

    result = await session.execute(
        select(Environment).where(
            Environment.organization_id == admin_user.organization_id,
            Environment.environment_type == "notebook",
        )
    )
    envs = list(result.scalars().all())
    assert len(envs) == 1, "exactly one default notebook env should be seeded"
    env = envs[0]
    assert env.visibility == "organization"

    versions = list(
        (await session.execute(select(EnvironmentVersion).where(EnvironmentVersion.environment_id == env.id))).scalars()
    )
    assert len(versions) == 1
    v = versions[0]
    assert v.status == "draft"
    assert v.definition_format == "conda"
    assert "python=3.11" in v.definition_content


@pytest.mark.asyncio
async def test_ensure_default_notebook_environment_idempotent(session, admin_user):
    """Running the notebook seeder twice does not create duplicates."""
    from sqlalchemy import select

    from app.models.environment import Environment
    from app.services.environment_service import ensure_default_notebook_environment

    await ensure_default_notebook_environment(session)
    await ensure_default_notebook_environment(session)
    await session.commit()

    result = await session.execute(
        select(Environment).where(
            Environment.organization_id == admin_user.organization_id,
            Environment.environment_type == "notebook",
        )
    )
    envs = list(result.scalars().all())
    assert len(envs) == 1


# --- DEFAULT_NOTEBOOK_CONDA_YML content tests ---
#
# The Default Notebook environment ships with the platform. Its conda yaml must
# resolve cleanly via conda-forge + bioconda and provide the single-cell stack
# users expect for notebook sessions (Python scanpy/scvi, R Seurat/Bioconductor).
# These tests pin the shape and the required package set so a regression in
# coverage (or a silent format change) fails fast.


def _parse_default_notebook_yml():
    import yaml

    from app.services.environment_service import DEFAULT_NOTEBOOK_CONDA_YML

    return yaml.safe_load(DEFAULT_NOTEBOOK_CONDA_YML)


def test_default_notebook_conda_yml_is_valid_yaml():
    """The seeded conda spec must parse as a YAML mapping with name/channels/dependencies."""
    data = _parse_default_notebook_yml()
    assert isinstance(data, dict)
    assert isinstance(data.get("name"), str) and data["name"]
    assert isinstance(data.get("channels"), list) and data["channels"]
    assert isinstance(data.get("dependencies"), list) and data["dependencies"]


def test_default_notebook_conda_yml_channels_include_bioconda():
    """conda-forge and bioconda are required; conda-forge must be listed first for priority."""
    data = _parse_default_notebook_yml()
    channels = data["channels"]
    assert "conda-forge" in channels
    assert "bioconda" in channels
    assert channels.index("conda-forge") < channels.index("bioconda")


def _dep_names(data) -> set[str]:
    """Return the set of conda dependency names (strips version pins and pip sub-lists)."""
    import re

    names: set[str] = set()
    for item in data["dependencies"]:
        if isinstance(item, str):
            # Strip anything from the first version-pin character onward:
            # 'python=3.11' -> 'python', 'r-base>=4.4' -> 'r-base'
            name = re.split(r"[=<>! ]", item, maxsplit=1)[0]
            names.add(name.strip().lower())
    return names


def test_default_notebook_conda_yml_has_python_runtime():
    """Python 3.11 + jupyter kernel must be present so notebook sessions can launch."""
    data = _parse_default_notebook_yml()
    deps = _dep_names(data)
    assert "python" in deps
    assert "jupyterlab" in deps or "jupyter" in deps
    assert "ipykernel" in deps
    # pip is required so the build step can pip-install anything not on bioconda.
    assert "pip" in deps


def test_default_notebook_conda_yml_has_python_scrna_stack():
    """The Python single-cell stack from the previous Dockerfile must be present."""
    data = _parse_default_notebook_yml()
    deps = _dep_names(data)
    required_python = {
        "scanpy",
        "anndata",
        "scvi-tools",
        "leidenalg",
        "python-igraph",
        "harmonypy",
        "scrublet",
        "gseapy",
        "scikit-learn",
        "statsmodels",
        "umap-learn",
        "biopython",
        "pysam",
    }
    missing = required_python - deps
    assert not missing, f"Python scRNA packages missing from default notebook env: {sorted(missing)}"


def test_default_notebook_conda_yml_has_r_seurat_stack():
    """R + Seurat + IRkernel are required so users can open R notebooks."""
    data = _parse_default_notebook_yml()
    deps = _dep_names(data)
    required_r = {
        "r-base",
        "r-irkernel",
        "r-seurat",
        "r-harmony",
        "r-hdf5r",
        "r-tidyverse",
        "r-matrix",
        "r-biocmanager",
    }
    missing = required_r - deps
    assert not missing, f"R Seurat-stack packages missing from default notebook env: {sorted(missing)}"


def test_default_notebook_conda_yml_has_bioconductor_stack():
    """Bioconductor packages that failed in the Dockerfile build must be present here."""
    data = _parse_default_notebook_yml()
    deps = _dep_names(data)
    required_bioc = {
        "bioconductor-singlecellexperiment",
        "bioconductor-scater",
        "bioconductor-scran",
        "bioconductor-glmgampoi",
        "bioconductor-batchelor",
        "bioconductor-dropletutils",
        "bioconductor-singler",
        "bioconductor-deseq2",
        "bioconductor-edger",
        "bioconductor-limma",
        "bioconductor-clusterprofiler",
        "bioconductor-fgsea",
        "bioconductor-complexheatmap",
        "bioconductor-org.hs.eg.db",
    }
    missing = required_bioc - deps
    assert not missing, f"Bioconductor packages missing from default notebook env: {sorted(missing)}"


@pytest.mark.asyncio
async def test_poll_in_progress_builds_calls_check_build_status_with_two_args(session, admin_user):
    """Regression: poll_in_progress_builds must call check_build_status(session, build_id).

    A stale 3-arg call (session, project_id, build_id) - left when check_build_status
    dropped its project_id parameter - raised TypeError and broke environment-build
    status transitions on every cloud. This pins the 2-arg signature end-to-end.
    """
    from unittest.mock import AsyncMock, patch

    from sqlalchemy import text

    from app.models.environment import Environment
    from app.models.environment_version import EnvironmentVersion
    from app.services.environment_build_service import EnvironmentBuildService

    # poll gates on the cloud image target (project+region); set both so the poll
    # proceeds to the status check.
    for k, v in (("gcp_project_id", "test-project"), ("gcp_region", "us-central1")):
        await session.execute(
            text(
                "INSERT INTO platform_config (key, value) VALUES (:k, :v) "
                "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"
            ).bindparams(k=k, v=v)
        )
    env = Environment(
        name="custom env",
        organization_id=admin_user.organization_id,
        created_by_user_id=admin_user.id,
        visibility="team",
    )
    session.add(env)
    await session.flush()
    ver = EnvironmentVersion(
        environment_id=env.id,
        version_number=1,
        status="building",
        definition_format="dockerfile",
        definition_content="FROM python:3.11-slim",
        build_id="build-xyz",
        created_by_user_id=admin_user.id,
    )
    session.add(ver)
    await session.flush()

    from app.adapters.image_build.base import BuildResult

    with (
        patch(
            "app.services.notebook_image_service.check_build_status",
            new=AsyncMock(return_value="SUCCESS"),
        ) as mock_cbs,
        # The build's result is readable (an unreadable one keeps the version building).
        patch(
            "app.services.notebook_image_service.check_build_result",
            new=AsyncMock(return_value=BuildResult("SUCCESS", None, None)),
        ),
    ):
        changed = await EnvironmentBuildService.poll_in_progress_builds(session)

    # The crux: two positional args (session, build_id), not three.
    mock_cbs.assert_awaited_once_with(session, "build-xyz")
    assert changed == 1
    await session.refresh(ver)
    assert ver.status == "ready"


# --- Conda definition validation (reject a Dockerfile pasted into a conda env) ---


def test_validate_conda_definition_accepts_real_env_and_rejects_dockerfile():
    """A work-node/pipeline conda env must be a real environment.yml; a Dockerfile
    pasted in (a common mix-up) is rejected at creation with a clear message
    instead of a cryptic YAML parser error at build time."""
    from app.exceptions import ValidationError
    from app.services.environment_service import _validate_conda_definition

    _validate_conda_definition("name: x\ndependencies:\n  - python=3.11\n")  # ok
    dockerfile = "# Pinned\nFROM jupyter/scipy-notebook@sha256:abc\n\nUSER root\nARG R_VERSION=4.4.3\n"
    with pytest.raises(ValidationError, match="conda environment.yml"):
        _validate_conda_definition(dockerfile)


def test_parse_work_node_conda_name_rejects_dockerfile():
    """The work-node build parses the conda env name; a Dockerfile (raising OR
    folding into a scalar) is rejected with an actionable error, not a raw YAML
    traceback surfaced as 'Build failed to start: expected <document start>'."""
    from app.exceptions import ValidationError
    from app.services.environment_build_service import _parse_work_node_conda_name

    assert _parse_work_node_conda_name("name: bench\ndependencies:\n  - python=3.11\n") == "bench"
    with pytest.raises(ValidationError, match="conda environment.yml"):
        _parse_work_node_conda_name("# c\nFROM jupyter/scipy-notebook@sha256:abc\n\nUSER root\nARG R_VERSION=4.4.3\n")
    with pytest.raises(ValidationError, match="conda environment.yml"):
        _parse_work_node_conda_name("FROM python:3.11 single scalar line")


# --- Rebuild-from-template: the conda template must be a buildable conda env ---


def test_default_conda_templates_pass_conda_validation():
    """The 'Rebuild from Latest Template' button on a work-node (conda) env must
    serve content the create-version validation accepts. Regression guard for the
    bug where the rebuild modal fetched the Dockerfile template and submitted it
    as definition_format='conda', failing with 'must be a valid conda
    environment.yml'. Each default conda template must round-trip the validator.
    """
    from app.services.environment_service import (
        DEFAULT_NOTEBOOK_CONDA_YML,
        DEFAULT_PIPELINE_CONDA_YML,
        DEFAULT_WORK_NODE_CONDA_YML,
        _validate_conda_definition,
    )

    for tmpl in (DEFAULT_WORK_NODE_CONDA_YML, DEFAULT_PIPELINE_CONDA_YML, DEFAULT_NOTEBOOK_CONDA_YML):
        _validate_conda_definition(tmpl)  # must not raise


@pytest.mark.asyncio
async def test_get_conda_template_for_work_node(client, admin_token):
    """The conda template endpoint returns a conda env.yml for work-node envs so
    the rebuild flow can serve the right format (mirrors /template/dockerfile)."""
    resp = await client.get(
        "/api/v1/environments/template/conda?environment_type=work_node",
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["definition_format"] == "conda"
    assert "dependencies:" in body["definition_content"]
    # Defaults to the work-node template when the type is unknown/absent.
    resp2 = await client.get(
        "/api/v1/environments/template/conda",
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert resp2.status_code == 200
    assert resp2.json()["definition_format"] == "conda"


@pytest.mark.asyncio
async def test_deleting_an_environment_a_custom_pipeline_uses_is_refused_clearly(
    client, admin_token, session, admin_user
):
    """A Custom Pipeline version (even one whose pipeline was deleted, which only disables it) keeps
    its Environment Version: runs record and reproduce through it. Deleting that Environment used to
    fail on the foreign key with a bare 500; it is refused with 409 and nothing is removed."""
    from sqlalchemy import select

    from app.models.custom_pipeline import CustomPipeline
    from app.models.custom_pipeline_version import CustomPipelineVersion
    from app.models.environment_version import EnvironmentVersion

    headers = {"Authorization": f"Bearer {admin_token}"}
    env_id = (await client.post("/api/v1/environments", json={"name": "in-use-env"}, headers=headers)).json()["id"]
    ver_id = (
        await client.post(
            f"/api/v1/environments/{env_id}/versions",
            json={"definition_format": "dockerfile", "definition_content": "FROM python:3.11"},
            headers=headers,
        )
    ).json()["id"]
    pipeline = CustomPipeline(
        organization_id=admin_user.organization_id,
        name="Uses it",
        pipeline_key=f"uses-it-{admin_user.id}",
        created_by_user_id=admin_user.id,
    )
    session.add(pipeline)
    await session.flush()
    session.add(
        CustomPipelineVersion(
            custom_pipeline_id=pipeline.id,
            version_number=1,
            code_source_type="inline",
            entrypoint_command="true",
            environment_version_id=ver_id,
            created_by_user_id=admin_user.id,
        )
    )
    await session.commit()
    deleted = await client.delete(f"/api/v1/custom-pipelines/{pipeline.id}", headers=headers)
    assert deleted.status_code == 200

    response = await client.delete(f"/api/v1/environments/{env_id}", headers=headers)
    assert response.status_code == 409, response.text
    # The refusal names nothing the caller may not be allowed to see (no pipeline names).
    assert "still in use" in response.json()["detail"]
    assert "Uses it" not in response.json()["detail"]
    assert (await session.execute(select(EnvironmentVersion).where(EnvironmentVersion.id == ver_id))).scalar_one()

    # The same rule for deleting the version itself.
    version_delete = await client.delete(f"/api/v1/environments/{env_id}/versions/{ver_id}", headers=headers)
    assert version_delete.status_code == 409, version_delete.text
    assert "still in use" in version_delete.json()["detail"]
    assert "Uses it" not in version_delete.json()["detail"]


@pytest.mark.parametrize("target", ["environment", "version"])
@pytest.mark.asyncio
async def test_an_environment_a_session_ran_in_is_not_deleted(client, admin_token, session, admin_user, target):
    """A notebook or work session records the Environment Version it ran in; deleting either the
    Environment or that version is refused with 409 (it used to fail with a bare 500)."""
    from app.models.notebook_session import ComputeSession

    headers = {"Authorization": f"Bearer {admin_token}"}
    env_id = (
        await client.post("/api/v1/environments", json={"name": f"session-env-{target}"}, headers=headers)
    ).json()["id"]
    ver_id = (
        await client.post(
            f"/api/v1/environments/{env_id}/versions",
            json={"definition_format": "dockerfile", "definition_content": "FROM python:3.11"},
            headers=headers,
        )
    ).json()["id"]
    session.add(
        ComputeSession(
            user_id=admin_user.id,
            organization_id=admin_user.organization_id,
            session_type="notebook",
            resource_profile="small",
            cpu_cores=2,
            memory_gb=4,
            status="stopped",
            environment_version_id=ver_id,
        )
    )
    await session.commit()
    url = (
        f"/api/v1/environments/{env_id}"
        if target == "environment"
        else f"/api/v1/environments/{env_id}/versions/{ver_id}"
    )
    response = await client.delete(url, headers=headers)
    assert response.status_code == 409, response.text
    assert "still in use" in response.json()["detail"]


@pytest.mark.asyncio
async def test_an_unused_version_and_environment_still_delete(client, admin_token):
    headers = {"Authorization": f"Bearer {admin_token}"}
    env_id = (await client.post("/api/v1/environments", json={"name": "unused-env"}, headers=headers)).json()["id"]
    ver_id = (
        await client.post(
            f"/api/v1/environments/{env_id}/versions",
            json={"definition_format": "dockerfile", "definition_content": "FROM python:3.11"},
            headers=headers,
        )
    ).json()["id"]
    assert (await client.delete(f"/api/v1/environments/{env_id}/versions/{ver_id}", headers=headers)).status_code == 204
    assert (await client.delete(f"/api/v1/environments/{env_id}", headers=headers)).status_code == 204
