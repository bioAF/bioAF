import logging

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_session
from app.api.dependencies import require_permission
from app.exceptions import DomainError
from app.schemas.environment import (
    BuildLogsResponse,
    EnvironmentCreateRequest,
    EnvironmentDetailResponse,
    EnvironmentListResponse,
    EnvironmentResponse,
    EnvironmentUpdateRequest,
    EnvironmentVersionSummary,
    UserSummary,
    VersionCreateRequest,
    VersionResponse,
    notebook_capability,
)
from app.services.environment_service import EnvironmentService

logger = logging.getLogger("bioaf.environments.api")

router = APIRouter(prefix="/api/v1/environments", tags=["environments"])


def _version_response(version) -> VersionResponse:
    return VersionResponse(
        id=version.id,
        environment_id=version.environment_id,
        version_number=version.version_number,
        build_number=version.build_number,
        status=version.status,
        definition_format=version.definition_format,
        definition_content=version.definition_content,
        build_id=version.build_id,
        image_uri=version.image_uri,
        created_by=UserSummary(
            id=version.created_by.id,
            name=version.created_by.name,
            email=version.created_by.email,
        )
        if version.created_by
        else None,
        created_at=version.created_at,
    )


def _env_response(env) -> EnvironmentResponse:
    versions = env.versions or []
    latest = None
    if versions:
        sorted_versions = sorted(versions, key=lambda v: v.version_number, reverse=True)
        v = sorted_versions[0]
        latest = EnvironmentVersionSummary(
            id=v.id,
            version_number=v.version_number,
            build_number=v.build_number,
            status=v.status,
            definition_format=v.definition_format,
            image_uri=v.image_uri,
            notebook_capability=notebook_capability(v.notebook_capability),
            created_at=v.created_at,
        )

    return EnvironmentResponse(
        id=env.id,
        name=env.name,
        description=env.description,
        visibility=env.visibility,
        environment_type=env.environment_type,
        version_count=len(versions),
        latest_version=latest,
        created_by=UserSummary(
            id=env.created_by.id,
            name=env.created_by.name,
            email=env.created_by.email,
        )
        if env.created_by
        else None,
        created_at=env.created_at,
        updated_at=env.updated_at,
    )


@router.get("", response_model=EnvironmentListResponse)
async def list_environments(
    type: str | None = None,
    current_user: dict = require_permission("environments", "view"),
    session: AsyncSession = Depends(get_session),
):
    org_id = int(current_user["org_id"])
    envs = await EnvironmentService.list_environments(session, org_id, environment_type=type)
    return EnvironmentListResponse(
        environments=[_env_response(e) for e in envs],
        total=len(envs),
    )


@router.post("", response_model=EnvironmentResponse, status_code=201)
async def create_environment(
    data: EnvironmentCreateRequest,
    current_user: dict = require_permission("environments", "create"),
    session: AsyncSession = Depends(get_session),
):
    org_id = int(current_user["org_id"])
    user_id = int(current_user["sub"])

    env = await EnvironmentService.create_environment(
        session,
        org_id,
        user_id,
        name=data.name,
        description=data.description,
        visibility=data.visibility,
        environment_type=data.environment_type,
    )
    await session.commit()
    # Re-fetch to load relationships
    env = await EnvironmentService.get_environment(session, org_id, env.id)

    return _env_response(env)


@router.get("/{environment_id}", response_model=EnvironmentDetailResponse)
async def get_environment(
    environment_id: int,
    current_user: dict = require_permission("environments", "view"),
    session: AsyncSession = Depends(get_session),
):
    org_id = int(current_user["org_id"])
    env = await EnvironmentService.get_environment(session, org_id, environment_id)
    if not env:
        raise HTTPException(404, "Environment not found")

    versions = sorted(env.versions or [], key=lambda v: v.version_number, reverse=True)

    return EnvironmentDetailResponse(
        id=env.id,
        name=env.name,
        description=env.description,
        visibility=env.visibility,
        environment_type=env.environment_type,
        versions=[
            EnvironmentVersionSummary(
                id=v.id,
                version_number=v.version_number,
                build_number=v.build_number,
                status=v.status,
                definition_format=v.definition_format,
                image_uri=v.image_uri,
                notebook_capability=notebook_capability(v.notebook_capability),
                created_at=v.created_at,
            )
            for v in versions
        ],
        created_by=UserSummary(
            id=env.created_by.id,
            name=env.created_by.name,
            email=env.created_by.email,
        )
        if env.created_by
        else None,
        created_at=env.created_at,
        updated_at=env.updated_at,
    )


@router.put("/{environment_id}", response_model=EnvironmentResponse)
async def update_environment(
    environment_id: int,
    data: EnvironmentUpdateRequest,
    current_user: dict = require_permission("environments", "create"),
    session: AsyncSession = Depends(get_session),
):
    org_id = int(current_user["org_id"])

    env = await EnvironmentService.update_environment(
        session,
        org_id,
        environment_id,
        name=data.name,
        description=data.description,
        visibility=data.visibility,
    )
    await session.commit()
    env = await EnvironmentService.get_environment(session, org_id, env.id)

    return _env_response(env)


@router.delete("/{environment_id}", status_code=204)
async def delete_environment(
    environment_id: int,
    current_user: dict = require_permission("environments", "delete"),
    session: AsyncSession = Depends(get_session),
):
    org_id = int(current_user["org_id"])
    user_id = int(current_user["sub"])

    await EnvironmentService.delete_environment(session, org_id, user_id, environment_id)
    await session.commit()


# --- Version endpoints ---


@router.post("/{environment_id}/versions", response_model=VersionResponse, status_code=201)
async def create_version(
    environment_id: int,
    data: VersionCreateRequest,
    current_user: dict = require_permission("environments", "create"),
    session: AsyncSession = Depends(get_session),
):
    org_id = int(current_user["org_id"])
    user_id = int(current_user["sub"])

    version = await EnvironmentService.create_version(
        session,
        org_id,
        user_id,
        environment_id,
        definition_format=data.definition_format,
        definition_content=data.definition_content,
    )
    await session.commit()

    # Re-fetch to load relationships
    version = await EnvironmentService.get_version(session, org_id, environment_id, version.id)
    return _version_response(version)


@router.post("/{environment_id}/versions/{version_id}/build", response_model=VersionResponse)
async def trigger_build(
    environment_id: int,
    version_id: int,
    current_user: dict = require_permission("environments", "build"),
    session: AsyncSession = Depends(get_session),
):
    org_id = int(current_user["org_id"])
    user_id = int(current_user["sub"])

    from app.services.environment_build_service import EnvironmentBuildService

    try:
        await EnvironmentBuildService.build_version(session, org_id, user_id, environment_id, version_id)
        await session.commit()
    except DomainError:
        # Let the central handler map domain errors (e.g. 404/409/400)
        # instead of swallowing them into the generic 500 below.
        raise
    except HTTPException:
        raise
    except Exception:
        # A plain message rather than a bare 500 (which the frontend renders as "Unknown error").
        # The provider's own text (account IDs, role ARNs, request IDs, raw API payloads) goes to
        # the server log with the full stack, never to the client.
        logger.exception("Build trigger failed for env=%d version=%d", environment_id, version_id)
        raise HTTPException(
            500,
            "Build failed to start. An administrator can find the technical details in the server logs "
            f"for environment version {version_id}.",
        )

    version = await EnvironmentService.get_version(session, org_id, environment_id, version_id)
    if not version:
        raise HTTPException(404, "Version not found")

    return _version_response(version)


@router.get("/{environment_id}/versions/{version_id}", response_model=VersionResponse)
async def get_version(
    environment_id: int,
    version_id: int,
    current_user: dict = require_permission("environments", "view"),
    session: AsyncSession = Depends(get_session),
):
    org_id = int(current_user["org_id"])
    version = await EnvironmentService.get_version(session, org_id, environment_id, version_id)
    if not version:
        raise HTTPException(404, "Version not found")

    return _version_response(version)


@router.get("/{environment_id}/versions/{version_id}/logs", response_model=BuildLogsResponse)
async def get_build_logs(
    environment_id: int,
    version_id: int,
    current_user: dict = require_permission("environments", "view"),
    session: AsyncSession = Depends(get_session),
):
    org_id = int(current_user["org_id"])
    version = await EnvironmentService.get_version(session, org_id, environment_id, version_id)
    if not version:
        raise HTTPException(404, "Version not found")

    from app.services.environment_build_service import EnvironmentBuildService

    logs_url = await EnvironmentBuildService.get_build_logs_url(session, version.build_id)

    return BuildLogsResponse(
        build_id=version.build_id,
        status=version.status,
        logs_url=logs_url,
    )


@router.post("/{environment_id}/versions/{version_id}/rebuild", response_model=VersionResponse)
async def rebuild_version(
    environment_id: int,
    version_id: int,
    current_user: dict = require_permission("environments", "build"),
    session: AsyncSession = Depends(get_session),
):
    """Create a rebuild of an existing version (v1 -> v1.2, v1.3, etc.)."""
    org_id = int(current_user["org_id"])
    user_id = int(current_user["sub"])

    rebuild = await EnvironmentService.rebuild_version(session, org_id, user_id, environment_id, version_id)
    await session.commit()

    rebuild = await EnvironmentService.get_version(session, org_id, environment_id, rebuild.id)
    return _version_response(rebuild)


@router.delete("/{environment_id}/versions/{version_id}", status_code=204)
async def delete_version(
    environment_id: int,
    version_id: int,
    current_user: dict = require_permission("environments", "delete"),
    session: AsyncSession = Depends(get_session),
):
    """Delete a single environment version and its image."""
    org_id = int(current_user["org_id"])
    version = await EnvironmentService.get_version(session, org_id, environment_id, version_id)
    if not version:
        raise HTTPException(404, "Version not found")

    await EnvironmentService.delete_version(session, org_id, environment_id, version_id)
    await session.commit()


@router.get("/template/dockerfile")
async def get_template_dockerfile(
    current_user: dict = require_permission("environments", "view"),
):
    """Return the current bioAF base Dockerfile template."""
    from app.services.notebook_image_service import DOCKERFILE_CONTENT

    return {"definition_content": DOCKERFILE_CONTENT, "definition_format": "dockerfile"}


@router.get("/template/conda")
async def get_template_conda(
    environment_type: str = "work_node",
    current_user: dict = require_permission("environments", "view"),
):
    """Return the default conda environment.yml template for an environment type.

    Work-node and pipeline environments are conda-only (built into an AMI / wrapper
    image via ``conda env create``), so the UI's "rebuild from latest template" must
    serve a conda env file for them, not the Dockerfile template. Mirrors
    ``/template/dockerfile`` so the rebuild flow can request the right format per type.
    """
    from app.services.environment_service import (
        DEFAULT_NOTEBOOK_CONDA_YML,
        DEFAULT_PIPELINE_CONDA_YML,
        DEFAULT_WORK_NODE_CONDA_YML,
    )

    templates = {
        "work_node": DEFAULT_WORK_NODE_CONDA_YML,
        "pipeline": DEFAULT_PIPELINE_CONDA_YML,
        "notebook": DEFAULT_NOTEBOOK_CONDA_YML,
    }
    content = templates.get(environment_type, DEFAULT_WORK_NODE_CONDA_YML)
    return {"definition_content": content, "definition_format": "conda"}
