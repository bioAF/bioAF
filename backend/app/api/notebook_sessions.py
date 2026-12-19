"""Phase 22 notebook session API endpoints.

Provides launch, stop, list, detail, sync, and settings endpoints
under /api/v1/notebooks/sessions and /api/v1/settings/.
"""

from typing import Literal

import logging

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_session
from app.api.dependencies import require_permission
from app.api.notebook_access import can_manage_all_sessions, owned_session_or_404, stop_owned_session
from app.platform.platform_config_service import PlatformConfigService
from app.schemas.notebook_session import (
    SessionResponse,
    SessionListResponse,
    UserSummary,
    ExperimentSummary,
    ProjectSummary,
)
from app.services.notebook_service import NotebookService
from app.adapters.registry import get_notebook_adapter

logger = logging.getLogger("bioaf.api.notebook_sessions")

router = APIRouter(prefix="/api/v1/notebooks", tags=["notebook-sessions"])
settings_router = APIRouter(prefix="/api/v1/settings", tags=["notebook-settings"])

logger = __import__("logging").getLogger("bioaf.notebooks.api")


class NotebookLaunchRequest(BaseModel):
    session_type: str
    resource_profile: Literal["small", "medium", "large", "xlarge", "2xlarge"] = "small"
    experiment_id: int | None = None
    # The project the session works in; an experiment launched without one records the experiment's own project.
    project_id: int | None = None
    input_file_ids: list[int] = []
    environment_version_id: int | None = None


class NotebookSettings(BaseModel):
    idle_timeout_hours: int = 4
    idle_warning_minutes: int = 15
    max_sessions_per_user: int = 2


class ContainerRegistryConfig(BaseModel):
    bioaf_scrna_image: str


def _user_summary(user) -> UserSummary | None:
    if not user:
        return None
    return UserSummary(id=user.id, name=user.name, email=user.email)


def _experiment_summary(experiment) -> ExperimentSummary | None:
    if not experiment:
        return None
    return ExperimentSummary(id=experiment.id, name=experiment.name)


def _project_summary(project) -> ProjectSummary | None:
    if not project:
        return None
    return ProjectSummary(id=project.id, name=project.name)


def _session_response(ns) -> SessionResponse:
    # accessed_files is the NotebookSessionFile join. Filter for input rows so
    # the frontend's Recreate flow can re-select the same files. Released schemas
    # allow a link with no file; it names nothing to re-select, so it is skipped
    # rather than costing the session its other inputs.
    input_file_ids = None
    accessed = getattr(ns, "accessed_files", None)
    if accessed is not None:
        try:
            input_file_ids = sorted(
                {
                    nsf.file_id
                    for nsf in accessed
                    if nsf.file_id is not None and getattr(nsf, "access_type", "input") == "input"
                }
            )
        except Exception:
            input_file_ids = None
    return SessionResponse(
        id=ns.id,
        session_type=ns.session_type,
        user=_user_summary(ns.user),
        experiment=_experiment_summary(ns.experiment),
        project=_project_summary(getattr(ns, "project", None)),
        resource_profile=ns.resource_profile,
        cpu_cores=ns.cpu_cores,
        memory_gb=ns.memory_gb,
        requested_disk_gb=ns.requested_disk_gb,
        status=ns.status,
        failure_reason=ns.failure_reason,
        failure_message=ns.failure_message,
        idle_since=ns.idle_since,
        proxy_url=ns.access_url or ns.proxy_url,
        started_at=ns.started_at,
        stopped_at=ns.stopped_at,
        created_at=ns.created_at,
        git_branch_name=ns.git_branch_name,
        git_commit_hash=ns.git_commit_hash,
        environment_version_id=ns.environment_version_id,
        input_file_ids=input_file_ids,
        provider_metadata=ns.provider_metadata,
    )


async def _get_config_value(session: AsyncSession, key: str) -> str | None:
    return await PlatformConfigService.get(session, key)


async def _sync_session_from_k8s(ns, session: AsyncSession) -> None:
    """Reconcile a session's status and access_url from the notebook adapter.

    The decision and the conditional write are the shared lifecycle's (``notebook_lifecycle``), so
    a page load never revives a session that was stopped after it was read.
    """
    from app.services.notebook_lifecycle import observe_session

    await observe_session(session, ns)


# -- Session endpoints --


@router.get("/resource-profiles")
async def list_resource_profiles(
    current_user: dict = require_permission("notebooks", "view"),
    session: AsyncSession = Depends(get_session),
):
    """Resource profile ladder with availability for the configured interactive pool."""
    return await NotebookService.get_resource_profile_availability(session)


@router.get("/sessions", response_model=SessionListResponse)
async def list_sessions(
    session_type: str | None = None,
    status: str | None = None,
    bucket: Literal["active", "recent", "all"] | None = None,
    current_user: dict = require_permission("notebooks", "view"),
    session: AsyncSession = Depends(get_session),
):
    org_id = int(current_user["org_id"])
    user_id = int(current_user["sub"])
    can_view_all = await can_manage_all_sessions(session, current_user)
    filter_user_id = None if can_view_all else user_id

    sessions_list, total = await NotebookService.list_sessions(
        session,
        org_id,
        user_id=filter_user_id,
        session_type=session_type,
        status=status,
        bucket=bucket,
    )

    # Sync active sessions that are missing access_url or still starting
    for s in sessions_list:
        if s.status in ("starting", "running") and (not s.access_url or s.status == "starting"):
            await _sync_session_from_k8s(s, session)

    await session.commit()

    return SessionListResponse(
        sessions=[_session_response(s) for s in sessions_list],
        total=total,
    )


@router.post("/sessions", response_model=SessionResponse)
async def launch_session(
    body: NotebookLaunchRequest,
    current_user: dict = require_permission("notebooks", "launch"),
    session: AsyncSession = Depends(get_session),
):
    user_id = int(current_user["sub"])
    org_id = int(current_user["org_id"])

    # Check preconditions
    compute_deployed = await _get_config_value(session, "compute_deployed")
    if compute_deployed != "true":
        raise HTTPException(
            400,
            "Compute infrastructure is not deployed. Deploy it from Infrastructure > Components first.",
        )

    # Resolve image: prefer environment_version_id, fall back to global scrna_image
    image: str | None = None
    environment_version_id = body.environment_version_id

    if environment_version_id:
        from app.exceptions import NotFoundError
        from app.services.launch_scope import owned_environment_version

        try:
            env_version = await owned_environment_version(session, org_id, environment_version_id)
        except NotFoundError:
            raise HTTPException(400, "Environment version not found") from None
        if env_version.status != "ready":
            raise HTTPException(
                400,
                f"Environment version must be in ready status (current: {env_version.status}). "
                "Build the environment first.",
            )
        # A tool this environment's build proved it does not have is refused now, not after a
        # launch that could only fail (plan 03.5C). Unverified environments are not refused.
        proven = (env_version.notebook_capability or {}).get(body.session_type)
        if proven in ("unsupported", "failed"):
            tool = "RStudio" if body.session_type == "rstudio" else "Jupyter"
            raise HTTPException(
                400,
                f"This environment does not include {tool}. Choose an environment built for {tool}, "
                "or add it to this environment and build a new version.",
            )
        from app.services.notebook_runtime import launch_image

        # By digest when the build recorded one, so the version runs exactly what was verified.
        image = launch_image(env_version.image_uri, env_version.notebook_capability)
    else:
        from app.services.notebook_image_service import scientific_image

        scrna_image = await scientific_image(session)
        if not scrna_image:
            build_status = await _get_config_value(session, "notebook_image_build_status")
            if build_status in ("QUEUED", "WORKING"):
                raise HTTPException(
                    400,
                    "The notebook image is currently building. "
                    "This one-time setup can take up to an hour. Check progress in Infrastructure > Components.",
                )
            raise HTTPException(
                400,
                "The notebook image has not been built yet. "
                "Enable RStudio or JupyterHub in Infrastructure > Components to start the build.",
            )
        image = scrna_image

    notebook_session = await NotebookService.launch_session(
        session,
        user_id=user_id,
        org_id=org_id,
        session_type=body.session_type,
        resource_profile=body.resource_profile,
        experiment_id=body.experiment_id,
        project_id=body.project_id,
        image=image,
        input_file_ids=body.input_file_ids or None,
        environment_version_id=environment_version_id,
    )

    await session.commit()

    notebook_session = await NotebookService.get_session(session, notebook_session.id)
    return _session_response(notebook_session)


@router.get("/sessions/{session_id}", response_model=SessionResponse)
async def get_session_detail(
    session_id: int,
    current_user: dict = require_permission("notebooks", "view"),
    session: AsyncSession = Depends(get_session),
):
    notebook_session = await owned_session_or_404(session, session_id, current_user)

    from app.services.audit_service import log_action

    user_id = int(current_user["sub"])
    await log_action(
        session,
        user_id=user_id,
        entity_type="notebook",
        entity_id=notebook_session.id,
        action="session_access",
        details={
            "session_type": notebook_session.session_type,
            "status": notebook_session.status,
        },
    )
    await session.commit()

    return _session_response(notebook_session)


@router.post("/sessions/{session_id}/stop", response_model=SessionResponse)
async def stop_session(
    session_id: int,
    current_user: dict = require_permission("notebooks", "stop"),
    session: AsyncSession = Depends(get_session),
):
    notebook_session = await stop_owned_session(session, session_id, current_user)
    return _session_response(notebook_session)


class SessionAccessResponse(BaseModel):
    # Where the browser posts the ticket (the notebook gateway's own origin) and the single-use ticket.
    entry_url: str
    ticket: str
    expires_in: int


def _gateway_entry_url(request: Request) -> str:
    """The gateway entry on this installation's own host, on the notebook port (a separate origin)."""
    from app.config import settings

    host = (request.headers.get("host") or request.url.hostname or "").strip()
    if host.startswith("["):
        hostname = host.split("]")[0] + "]"
    else:
        hostname = host.rsplit(":", 1)[0] if host.count(":") == 1 else host
    return f"https://{hostname}:{settings.notebook_gateway_port}/_bioaf/enter"


@router.post("/sessions/{session_id}/access", response_model=SessionAccessResponse)
async def open_session_access(
    session_id: int,
    request: Request,
    current_user: dict = require_permission("notebooks", "view"),
    session: AsyncSession = Depends(get_session),
):
    """A single-use ticket that opens the caller's own running session in the notebook gateway."""
    from app.services import notebook_access_grant
    from app.services.audit_service import log_action

    issued = await notebook_access_grant.issue_ticket(
        session, session_id=session_id, user_id=int(current_user["sub"]), org_id=int(current_user["org_id"])
    )
    await log_action(
        session,
        user_id=int(current_user["sub"]),
        entity_type="notebook_session",
        entity_id=session_id,
        action="open_access",
        details={"expires_in": issued.expires_in},
    )
    await session.commit()
    return SessionAccessResponse(
        entry_url=_gateway_entry_url(request), ticket=issued.ticket, expires_in=issued.expires_in
    )


async def _manual_sync(session: AsyncSession, notebook_session) -> None:
    """Save the home through the notebook adapter after the shared checks; record what happened.

    A sync that ran records its outcome under its own claim and the Pod UID it acted on, before the claim is
    released (``notebook_lifecycle.record_under_claim``): a sync whose claim expired or was taken over records
    nothing. Outcomes of a sync that never ran (not attempted) are recorded as before."""
    from datetime import datetime, timezone

    from app.adapters.session_status import transition_in
    from app.services.notebook_lifecycle import (
        ANY_POD,
        acquire,
        adopt_in_window,
        record_under_claim,
        release_save_claim,
        verify_workload,
    )

    adapter = get_notebook_adapter()
    outcome: dict = {"at": datetime.now(timezone.utc).isoformat()}
    claim = None
    workload = None
    try:
        verdict = await verify_workload(adapter, notebook_session)
        if verdict.kind in ("blocked", "deferred"):
            outcome.update(state="not_attempted", detail=(verdict.cleanup or {}).get("detail") or verdict.kind)
        else:
            workload = verdict.workload
            if verdict.kind == "ok" and workload is not None:
                # The identity Stop and recovery act on: inside a launch window the launch's own Pod is adopted
                # (its UID recorded and committed) first; no command runs without a recorded Pod UID.
                workload = await adopt_in_window(session, adapter, notebook_session, workload)
                if workload is not None and not workload.pod_uid:
                    workload = None
            # The one acquisition (as Stop and cleanup take it), against the current row: still running or idle,
            # not blocked, on the identity verified. A manual sync never records an owed save of its own.
            acquired = None
            if verdict.kind == "ok" and workload is None:
                outcome.update(state="not_attempted", detail="the session's workload could not be confirmed yet")
            elif (
                acquired := await acquire(
                    session,
                    notebook_session,
                    workload=workload if verdict.kind == "ok" else None,
                    statuses=("running", "idle"),
                    sync=True,
                )
            ) is None:
                outcome.update(state="not_attempted", detail="another save is in progress or the session changed")
            else:
                claim = acquired.token
                try:
                    await adapter.sync_session_storage(
                        session_id=notebook_session.id,
                        pod_name=notebook_session.compute_job_ref,
                        namespace=notebook_session.provider_namespace or "bioaf-notebooks",
                        gcs_prefix=notebook_session.gcs_home_prefix,
                        workload=workload,
                    )
                    outcome["state"] = "saved"
                except Exception as exc:
                    logger.warning(
                        "Manual sync of notebook session %s failed: %s", notebook_session.id, type(exc).__name__
                    )
                    outcome.update(state="failed", detail=type(exc).__name__)
                try:
                    pod_uid = workload.pod_uid if workload is not None else ANY_POD
                    instance = workload.cluster_instance if workload is not None else ANY_POD
                    if not await record_under_claim(
                        session,
                        notebook_session,
                        {"manual_sync": outcome},
                        claim=claim,
                        pod_uid=pod_uid,
                        cluster_instance=instance,
                    ):
                        logger.warning(
                            "Manual sync of notebook session %s lost its claim; its outcome is not recorded",
                            notebook_session.id,
                        )
                finally:
                    await release_save_claim(session, notebook_session, claim)
                    await session.commit()
                return
    except Exception as exc:
        logger.warning("Manual sync of notebook session %s failed: %s", notebook_session.id, type(exc).__name__)
        outcome.update(state="failed", detail=type(exc).__name__)
        if claim is not None:
            return  # a sync that ran records only under its claim
    try:
        await transition_in(
            session,
            organization_id=notebook_session.organization_id,
            session_id=notebook_session.id,
            expected_statuses=None,
            expected_job_ref=notebook_session.compute_job_ref,
            lifecycle={"manual_sync": outcome},
        )
        await session.commit()
    except Exception:
        logger.exception("Could not record the manual sync outcome for notebook session %s", notebook_session.id)


@router.post("/sessions/{session_id}/sync")
async def sync_session(
    session_id: int,
    current_user: dict = require_permission("notebooks", "edit"),
    session: AsyncSession = Depends(get_session),
):
    notebook_session = await owned_session_or_404(session, session_id, current_user)

    if notebook_session.status != "running":
        raise HTTPException(400, "Session is not running")

    # Best effort, with the same acknowledgement as before; the outcome is recorded on the session for
    # operators and never stands in for a confirmed save (Stop saves again before releasing anything).
    if notebook_session.compute_job_ref and notebook_session.gcs_home_prefix:
        await _manual_sync(session, notebook_session)

    return {"status": "ok", "message": "Sync triggered"}


@router.get("/sessions/{session_id}/provenance")
async def get_session_provenance(
    session_id: int,
    current_user: dict = require_permission("notebooks", "view"),
    session: AsyncSession = Depends(get_session),
):
    """Return full provenance for a session: inputs, outputs, environment, user."""
    notebook_session = await owned_session_or_404(session, session_id, current_user)

    from app.models.notebook_session_file import NotebookSessionFile
    from app.models.file import File
    from sqlalchemy import select as sa_select

    # Gather input and output files
    nsf_result = await session.execute(
        sa_select(NotebookSessionFile, File)
        .join(File, File.id == NotebookSessionFile.file_id)
        .where(NotebookSessionFile.session_id == session_id)
    )
    input_files = []
    output_files = []
    for nsf, f in nsf_result.all():
        file_info = {
            "id": f.id,
            "filename": f.filename,
            # gcs_uri is the retained legacy wire key; storage_uri is the neutral one.
            "gcs_uri": f.storage_uri,
            "storage_uri": f.storage_uri,
            "file_type": f.file_type,
            "size_bytes": f.size_bytes,
        }
        if nsf.access_type == "input":
            input_files.append(file_info)
        elif nsf.access_type is None:
            # Released schemas allow a link with no recorded direction; claiming it as an
            # output would be wrong lineage, so it is in neither list (as in the lineage gatherers).
            logger.info("Session %s file %s link has no recorded direction; omitted from provenance", session_id, f.id)
        else:
            output_files.append(file_info)

    # Gather environment version info
    environment = None
    if notebook_session.environment_version_id:
        from app.models.environment_version import EnvironmentVersion
        from app.models.environment import Environment

        ev_result = await session.execute(
            sa_select(EnvironmentVersion, Environment)
            .join(Environment, Environment.id == EnvironmentVersion.environment_id)
            .where(EnvironmentVersion.id == notebook_session.environment_version_id)
        )
        row = ev_result.first()
        if row:
            ev, env = row
            environment = {
                "environment_id": env.id,
                "environment_name": env.name,
                "version_id": ev.id,
                "version_number": ev.version_number,
                "build_number": ev.build_number,
                "image_uri": ev.image_uri,
                "definition_format": ev.definition_format,
            }

    return {
        "session_id": notebook_session.id,
        "session_type": notebook_session.session_type,
        "status": notebook_session.status,
        "user": {
            "id": notebook_session.user.id,
            "name": notebook_session.user.name,
            "email": notebook_session.user.email,
        }
        if notebook_session.user
        else None,
        "project_id": notebook_session.project_id,
        "experiment_id": notebook_session.experiment_id,
        "environment": environment,
        "input_files": input_files,
        "output_files": output_files,
        "gcs_output_prefix": notebook_session.gcs_output_prefix,
        "started_at": notebook_session.started_at.isoformat() if notebook_session.started_at else None,
        "stopped_at": notebook_session.stopped_at.isoformat() if notebook_session.stopped_at else None,
    }


class OutputRegistrationRequest(BaseModel):
    outputs: list[dict]


@router.post("/sessions/{session_id}/register-outputs")
async def register_outputs(
    session_id: int,
    body: OutputRegistrationRequest,
    current_user: dict = require_permission("notebooks", "edit"),
    session: AsyncSession = Depends(get_session),
):
    """Register a session's output files.

    Only the caller's own organization's session, and only objects inside that session's storage
    namespace (``sessions/<id>/`` in the working or results store): a client-supplied URI must never
    make bioAF read or announce an arbitrary object. Each output may carry its own ``external_id``.
    """
    from app.adapters.models import StorageStore
    from app.adapters.registry import get_storage_adapter
    from app.exceptions import ValidationError as DomainValidationError
    from app.services.session_output_service import (
        MANUAL_ROUTE_EXCLUDED_PREFIXES,
        SessionOutputService,
        output_eligible,
    )

    notebook_session = await NotebookService.get_session(session, session_id)
    if not notebook_session or notebook_session.organization_id != int(current_user["org_id"]):
        raise HTTPException(404, "Session not found")

    adapter = get_storage_adapter()
    namespaces: list[str] = []
    for store in (StorageStore.WORKING, StorageStore.RESULTS):
        try:
            namespaces.append(await adapter.resolve_uri(store, f"sessions/{session_id}/"))
        except DomainValidationError:
            continue

    accepted: list[dict] = []
    refused = 0
    for output in body.outputs:
        filename = output.get("filename", "")
        # The shared output rule, with this endpoint's own exclusion of /data/ inputs.
        if not output_eligible(filename, extra_prefixes=MANUAL_ROUTE_EXCLUDED_PREFIXES):
            continue
        uri = str(output.get("gcs_uri") or "")
        inside = any(uri.startswith(prefix) for prefix in namespaces) and "/../" not in uri and not uri.endswith("/..")
        if not inside:
            refused += 1
            continue
        accepted.append(
            {
                "filename": filename,
                "gcs_uri": uri,
                "size_bytes": output.get("size_bytes"),
                "external_id": output.get("external_id"),
            }
        )
    if refused:
        logger.warning(
            "Session %s: %d output(s) outside the session's storage were not registered", session_id, refused
        )

    registered = await SessionOutputService.register_outputs(
        session,
        session_id,
        notebook_session.organization_id,
        notebook_session.project_id,
        notebook_session.experiment_id,
        notebook_session.user_id,
        accepted,
        source_type="notebook_output",
    )
    await session.commit()
    return {"status": "ok", "registered_count": registered}


# -- Settings endpoints --


@settings_router.get("/notebooks")
async def get_notebook_settings(
    current_user: dict = require_permission("infrastructure", "configure"),
    session: AsyncSession = Depends(get_session),
):
    defaults = {
        "idle_timeout_hours": "4",
        "idle_warning_minutes": "15",
        "max_sessions_per_user": "2",
        "bioaf_scrna_image": "",
    }
    db_keys = [
        "notebook_idle_timeout_hours",
        "notebook_idle_warning_minutes",
        "notebook_max_sessions_per_user",
        "bioaf_scrna_image",
    ]
    rows = await PlatformConfigService.get_many(session, db_keys)

    return {
        "idle_timeout_hours": int(rows.get("notebook_idle_timeout_hours", defaults["idle_timeout_hours"])),
        "idle_warning_minutes": int(rows.get("notebook_idle_warning_minutes", defaults["idle_warning_minutes"])),
        "max_sessions_per_user": int(rows.get("notebook_max_sessions_per_user", defaults["max_sessions_per_user"])),
        "bioaf_scrna_image": rows.get("bioaf_scrna_image", "") if rows.get("bioaf_scrna_image") != "null" else "",
    }


@settings_router.put("/notebooks")
async def update_notebook_settings(
    body: NotebookSettings,
    current_user: dict = require_permission("infrastructure", "configure"),
    session: AsyncSession = Depends(get_session),
):
    for key, value in [
        ("notebook_idle_timeout_hours", str(body.idle_timeout_hours)),
        ("notebook_idle_warning_minutes", str(body.idle_warning_minutes)),
        ("notebook_max_sessions_per_user", str(body.max_sessions_per_user)),
    ]:
        await PlatformConfigService.set(session, key, value)
    await session.commit()
    return {"status": "ok"}


@settings_router.put("/container-registry")
async def update_container_registry(
    body: ContainerRegistryConfig,
    current_user: dict = require_permission("notebooks", "edit"),
    session: AsyncSession = Depends(get_session),
):
    from app.services.notebook_image_service import SCIENTIFIC_IMAGE_DIGEST_KEY

    await PlatformConfigService.set(session, "bioaf_scrna_image", body.bioaf_scrna_image)
    # An administrator's own image is used as given: the built image's digest no longer applies.
    await PlatformConfigService.set(session, SCIENTIFIC_IMAGE_DIGEST_KEY, "null")
    await session.commit()
    return {"status": "ok"}
