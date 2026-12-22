"""Work node API endpoints (ADR-034).

Provides launch, stop, list, detail, heartbeat, and machine type endpoints
under /api/v1/work-nodes/.
"""

from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_session
from app.api.dependencies import has_effective_permission, require_permission
from app.platform.platform_config_service import PlatformConfigService
from app.services.work_node_service import WorkNodeService
from app.schemas.work_node import (
    WorkNodeLaunchRequest,
    WorkNodeResponse,
    WorkNodeListResponse,
    MachineTypeResponse,
    UserSummary,
    ProjectSummary,
    WorkNodeSettings,
)
from app.schemas.entity_reference import ExperimentReference
from app.services.audit_service import log_action
from app.services.work_node_reports import report_status

router = APIRouter(prefix="/api/v1/work-nodes", tags=["work-nodes"])
settings_router = APIRouter(prefix="/api/v1/settings", tags=["work-node-settings"])

logger = __import__("logging").getLogger("bioaf.work_nodes.api")


def _user_summary(user) -> UserSummary | None:
    if not user:
        return None
    return UserSummary(id=user.id, name=user.name, email=user.email)


def _project_summary(project) -> ProjectSummary | None:
    if not project:
        return None
    return ProjectSummary(id=project.id, name=project.name)


def _experiment_reference(experiment) -> ExperimentReference | None:
    if not experiment:
        return None
    return ExperimentReference(id=experiment.id, name=experiment.name)


def _work_node_response(cs) -> WorkNodeResponse:
    return WorkNodeResponse(
        id=cs.id,
        session_type=cs.session_type,
        user=_user_summary(cs.user) if hasattr(cs, "user") and cs.user else None,
        project_id=cs.project_id,
        project=_project_summary(getattr(cs, "project", None)),
        experiment_id=cs.experiment_id,
        experiment=_experiment_reference(getattr(cs, "experiment", None)),
        environment_version_id=cs.environment_version_id,
        machine_type=cs.machine_type,
        input_file_ids=[v for v in (cs.data_mount_paths or []) if isinstance(v, int)],
        resource_profile=cs.resource_profile,
        cpu_cores=cs.cpu_cores,
        memory_gb=cs.memory_gb,
        requested_disk_gb=cs.requested_disk_gb,
        allocation=(cs.provider_metadata or {}).get("allocation"),
        status=cs.status,
        stop_failure=cs.stop_failure,
        ssh_policy_revision=cs.ssh_policy_revision,
        ssh_policy_status=(cs.provider_metadata or {}).get("ssh_policy_status"),
        failure_reason=cs.failure_reason,
        failure_message=cs.failure_message,
        access_url=cs.access_url,
        gce_instance_name=cs.gce_instance_name,
        gce_zone=cs.gce_zone,
        github_repo_ids=cs.github_repo_ids,
        heartbeat_at=cs.heartbeat_at,
        report_status=report_status(cs, datetime.now(timezone.utc)),
        started_at=cs.started_at,
        stopped_at=cs.stopped_at,
        created_at=cs.created_at,
    )


async def _node_in_org_or_404(session: AsyncSession, session_id: int, current_user: dict):
    """The caller's Organization's work node, or 404 exactly as if it did not exist."""
    compute_session = await WorkNodeService.get_work_node(session, session_id, org_id=int(current_user["org_id"]))
    if not compute_session:
        raise HTTPException(404, "Work node not found")
    return compute_session


async def _can_manage_all_nodes(session: AsyncSession, current_user: dict) -> bool:
    """Whether the caller may list and stop other users' nodes in their Organization.

    ``users:deactivate`` is the established grant (as for notebook sessions); an API key
    must also hold it in its scopes.
    """
    return await has_effective_permission(session, current_user, "users", "deactivate")


async def _get_config_value(session: AsyncSession, key: str) -> str | None:
    return await PlatformConfigService.get(session, key)


# -- Machine types --


@router.get("/machine-types", response_model=list[MachineTypeResponse])
async def list_machine_types(
    current_user: dict = require_permission("work_nodes", "view"),
):
    from app.adapters.registry import get_work_node_adapter
    from app.services.machine_types import availability_on, get_machine_type, offered_machines, work_node_provider

    adapter = get_work_node_adapter()
    try:
        target = await adapter.launch_target({})
    except Exception:
        target = None  # no deployment to read offerings from: the catalog's verdict stands
    rows = []
    for resolved in offered_machines(work_node_provider()):
        mt = get_machine_type(resolved.name) or {}
        available, reason = resolved.available, resolved.unavailable_reason
        if target is not None:
            # The same availability decision a launch makes (catalog, then the deployment's offerings).
            available, reason = await availability_on(adapter, resolved, target)
        rows.append(
            MachineTypeResponse(
                name=resolved.name,
                category=mt["category"],
                # The machine this provider launches for the choice (EC2 sizes are its own, in GiB).
                cpu=resolved.native_cpu,
                memory_gb=resolved.native_memory,
                memory_unit=resolved.memory_unit,
                gpu=mt.get("gpu"),
                description=mt["description"],
                available=available,
                unavailable_reason=reason,
                native_type=resolved.native_type,
            )
        )
    return rows


# -- Sessions --


@router.get("/sessions", response_model=WorkNodeListResponse)
async def list_work_nodes(
    status: str | None = None,
    bucket: str | None = None,
    current_user: dict = require_permission("work_nodes", "view"),
    session: AsyncSession = Depends(get_session),
):
    org_id = int(current_user["org_id"])
    user_id = int(current_user["sub"])
    filter_user_id = None if await _can_manage_all_nodes(session, current_user) else user_id

    sessions_list, total = await WorkNodeService.list_work_nodes(
        session,
        org_id,
        user_id=filter_user_id,
        status=status,
        bucket=bucket,
    )

    return WorkNodeListResponse(
        sessions=[_work_node_response(s) for s in sessions_list],
        total=total,
    )


@router.post("/sessions", response_model=WorkNodeResponse)
async def launch_work_node(
    body: WorkNodeLaunchRequest,
    current_user: dict = require_permission("work_nodes", "launch"),
    session: AsyncSession = Depends(get_session),
):
    from app.adapters.registry import require_capability

    require_capability("work_nodes")
    user_id = int(current_user["sub"])
    org_id = int(current_user["org_id"])

    # Check compute is deployed
    compute_deployed = await _get_config_value(session, "compute_deployed")
    if compute_deployed != "true":
        raise HTTPException(
            400,
            "Compute infrastructure is not deployed. Deploy it from Infrastructure > Components first.",
        )

    compute_session = await WorkNodeService.launch_work_node(
        session,
        user_id=user_id,
        org_id=org_id,
        project_id=body.project_id,
        experiment_id=body.experiment_id,
        environment_version_id=body.environment_version_id,
        machine_type=body.machine_type,
        input_file_ids=body.input_file_ids,
        github_repo_ids=body.github_repo_ids,
    )

    await session.commit()

    compute_session = await _node_in_org_or_404(session, compute_session.id, current_user)
    return _work_node_response(compute_session)


@router.get("/sessions/{session_id}", response_model=WorkNodeResponse)
async def get_work_node_detail(
    session_id: int,
    current_user: dict = require_permission("work_nodes", "view"),
    session: AsyncSession = Depends(get_session),
):
    compute_session = await _node_in_org_or_404(session, session_id, current_user)
    return _work_node_response(compute_session)


@router.post("/sessions/{session_id}/stop", response_model=WorkNodeResponse)
async def stop_work_node(
    session_id: int,
    current_user: dict = require_permission("work_nodes", "stop"),
    session: AsyncSession = Depends(get_session),
):
    user_id = int(current_user["sub"])

    compute_session = await _node_in_org_or_404(session, session_id, current_user)
    if compute_session.user_id != user_id and not await _can_manage_all_nodes(session, current_user):
        raise HTTPException(403, "Can only stop your own work nodes")

    compute_session = await WorkNodeService.stop_work_node(
        session, compute_session.id, user_id, org_id=int(current_user["org_id"])
    )

    await session.commit()
    compute_session = await _node_in_org_or_404(session, compute_session.id, current_user)
    return _work_node_response(compute_session)


@router.post("/sessions/{session_id}/heartbeat")
async def record_heartbeat(
    session_id: int,
    request: Request,
    session: AsyncSession = Depends(get_session),
):
    """Heartbeat endpoint called by the bioaf CLI inside the Pod.

    Authenticated via X-Heartbeat-Token header (not user JWT).
    """
    token = request.headers.get("X-Heartbeat-Token", "")
    if not token:
        raise HTTPException(403, "Missing heartbeat token")

    valid = await WorkNodeService.record_heartbeat(
        session, session_id, token, ssh_policy_status=request.headers.get("X-SSH-Policy")
    )
    if not valid:
        raise HTTPException(403, "Invalid heartbeat token")

    await session.commit()
    return {"status": "ok"}


@router.get("/data-mounts/{project_id}")
async def list_data_mounts(
    project_id: int,
    current_user: dict = require_permission("work_nodes", "view"),
    session: AsyncSession = Depends(get_session),
):
    """List mountable data directories for a project.

    Returns GCS paths for pipeline outputs, uploads, and shared results.
    """
    org_id = int(current_user["org_id"])

    # Verify project exists in org
    from app.models.project import Project
    from sqlalchemy import select

    result = await session.execute(select(Project).where(Project.id == project_id, Project.organization_id == org_id))
    project = result.scalar_one_or_none()
    if not project:
        raise HTTPException(404, "Project not found")

    # Build data mount options from project context
    mounts = [
        {
            "path": f"/pipeline-outputs/{project.id}",
            "label": "Pipeline outputs",
            "description": "Results from completed pipeline runs",
        },
        {
            "path": f"/uploads/{project.id}",
            "label": "Uploaded files",
            "description": "Files uploaded to this project",
        },
        {
            "path": f"/shared-results/{project.id}",
            "label": "Shared results",
            "description": "Published analysis results",
        },
    ]

    return mounts


# -- Settings endpoints --

_SETTINGS_KEYS = {
    "max_nodes_per_user": "work_node_max_per_user",
    "idle_timeout_hours": "work_node_idle_timeout_hours",
    "boot_disk_gb": "work_node_boot_disk_gb",
    "boot_disk_type": "work_node_boot_disk_type",
}

_SETTINGS_DEFAULTS = {
    "max_nodes_per_user": 2,
    "idle_timeout_hours": 24,
    "boot_disk_gb": 100,
    "boot_disk_type": "pd-ssd",
}

_SETTINGS_CASTS = {
    "max_nodes_per_user": int,
    "idle_timeout_hours": int,
    "boot_disk_gb": int,
    "boot_disk_type": str,
}


@settings_router.get("/work-nodes")
async def get_work_node_settings(
    current_user: dict = require_permission("work_nodes", "view"),
    session: AsyncSession = Depends(get_session),
):
    db_keys = list(_SETTINGS_KEYS.values())
    rows = await PlatformConfigService.get_many(session, db_keys)

    return {
        field: _SETTINGS_CASTS[field](rows.get(db_key, _SETTINGS_DEFAULTS[field]))
        for field, db_key in _SETTINGS_KEYS.items()
    }


@settings_router.put("/work-nodes")
async def update_work_node_settings(
    body: WorkNodeSettings,
    current_user: dict = require_permission("work_nodes", "configure"),
    session: AsyncSession = Depends(get_session),
):
    user_id = int(current_user["sub"])
    updates = {
        "work_node_max_per_user": str(body.max_nodes_per_user),
        "work_node_idle_timeout_hours": str(body.idle_timeout_hours),
        "work_node_boot_disk_gb": str(body.boot_disk_gb),
        "work_node_boot_disk_type": body.boot_disk_type,
    }

    for key, value in updates.items():
        await PlatformConfigService.set(session, key, value)

    await log_action(
        session,
        user_id=user_id,
        entity_type="platform_config",
        entity_id=0,
        action="update_work_node_settings",
        details=updates,
    )
    await session.commit()
    return {"status": "ok"}
