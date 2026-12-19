from __future__ import annotations

import logging
import secrets
from datetime import datetime, timezone
from typing import TYPE_CHECKING

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from app import runtime

if TYPE_CHECKING:
    from app.models.file import File

from app.exceptions import ConflictError, DomainError, NotFoundError, ValidationError
from app.models.notebook_session import NotebookSession
from app.platform.platform_config_service import PlatformConfigService
from app.services.audit_service import log_action
from app.services.post_commit_events import defer_event
from app.services.event_types import SESSION_IDLE
from app.services.quota_service import QuotaService
from app.services.session_bucket import _bucket_filter
from app.adapters.models import TerminationResult
from app.adapters.registry import get_notebook_adapter
from app.services.launch_scope import resolve_launch_scope

logger = logging.getLogger("bioaf.notebooks")

# platform_config key that holds the interactive GKE pool's machine type. This
# is the Terraform-wired cluster setting edited in Infrastructure > Components
# (POST /api/v1/infrastructure/cluster/config), NOT the vestigial
# k8s_interactive_pool component config field. Default matches the tfvar default.
INTERACTIVE_POOL_MACHINE_TYPE_KEY = "k8s_interactive_machine_type"
DEFAULT_INTERACTIVE_POOL_MACHINE_TYPE = "e2-standard-8"

# (cpu_cores, memory_gb) per profile. Memory-weighted toward the high end
# because single-cell work (Seurat/scanpy objects, multi-sample integration)
# is memory-bound. The K8s adapter sets requests == limits, so a profile only
# schedules on a node with at least this much allocatable memory; keep the
# ceiling aligned with the largest machine type in the notebook node pool.
RESOURCE_PROFILES = {
    "small": (2, 8),
    "medium": (4, 16),
    "large": (8, 32),
    "xlarge": (16, 64),
    "2xlarge": (16, 128),
}


class NotebookService:
    @staticmethod
    def get_resource_profile(profile_name: str) -> tuple[int, int]:
        if profile_name not in RESOURCE_PROFILES:
            raise ValidationError(f"Invalid resource profile: {profile_name}")
        return RESOURCE_PROFILES[profile_name]

    @staticmethod
    async def get_resource_profile_availability(session: AsyncSession) -> dict:
        """Return every resource profile plus whether it fits the interactive pool.

        Notebook pods run with requests == limits and a nodeSelector onto the
        interactive GKE pool, so a tier only schedules when it is strictly
        smaller than a single pool node (GKE reserves CPU/memory per node). The
        pool machine type is the `k8s_interactive_machine_type` cluster setting
        (Infrastructure > Components); the full ladder is always returned so the
        UI can show larger tiers as unavailable rather than hiding them.
        """
        from app.services import cluster_settings

        active = await cluster_settings.active(session)
        pool_machine_type = active.settings.interactive_machine_type
        shape = active.interactive_shape()
        if shape is None and active.provider == "gcp":
            # GCP's long-standing rule: a name it cannot read is sized as the default pool.
            shape = active.catalog.shape(DEFAULT_INTERACTIVE_POOL_MACHINE_TYPE)
        # On AWS an unresolvable machine gets no capacity at all, never another machine's.
        node_cpu, node_mem = (shape.cpu, shape.memory_gb) if shape is not None else (0, 0)
        profiles = [
            {
                "name": name,
                "cpu": cpu,
                "memory_gb": mem,
                "available": cpu < node_cpu and mem < node_mem,
            }
            for name, (cpu, mem) in RESOURCE_PROFILES.items()
        ]
        return {"pool_machine_type": pool_machine_type, "profiles": profiles}

    @staticmethod
    async def launch_session(
        session: AsyncSession,
        user_id: int,
        org_id: int,
        session_type: str,
        resource_profile: str,
        experiment_id: int | None = None,
        project_id: int | None = None,
        image: str | None = None,
        input_file_ids: list[int] | None = None,
        environment_version_id: int | None = None,
    ) -> NotebookSession:
        # Check quota
        runtime.require_admission("notebook launch")
        allowed, message = await QuotaService.check_quota(session, user_id, estimated_hours=1.0, isolate_denial=True)
        if not allowed:
            raise ConflictError(f"Quota exceeded: {message}")

        cpu_cores, memory_gb = NotebookService.get_resource_profile(resource_profile)
        scope = await resolve_launch_scope(session, org_id, project_id=project_id, experiment_id=experiment_id)
        project_id, experiment_id = scope.project_id, scope.experiment_id

        notebook_session = NotebookSession(
            user_id=user_id,
            organization_id=org_id,
            session_type=session_type,
            experiment_id=experiment_id,
            project_id=project_id,
            environment_version_id=environment_version_id,
            resource_profile=resource_profile,
            cpu_cores=cpu_cores,
            memory_gb=memory_gb,
            # Notebook pods land on the bioaf-interactive GKE node pool, whose
            # boot disk defaults to 100 GB (see backend/terraform/modules/compute).
            # Surfaced in the detail modal so the user sees the available
            # workspace size without leaving the page.
            requested_disk_gb=100,
            status="pending",
            started_at=datetime.now(timezone.utc),
            # Jupyter's own token (plan 03.5A): encrypted here, given to the Pod through its Secret,
            # added upstream by the notebook gateway only. Committed with the reservation.
            notebook_access_secret=secrets.token_urlsafe(32) if session_type == "jupyter" else None,
        )
        session.add(notebook_session)
        await session.flush()

        # Name the workload and commit it before any provider call, so a crash between creating
        # resources and saving the result still leaves a record of what may exist.
        notebook_adapter = get_notebook_adapter()
        reserved = await _reserve_workload(session, notebook_adapter, notebook_session)

        # Launch via the notebook adapter (BAL)
        try:
            spec: dict = {
                "session_type": session_type,
                "resource_profile": resource_profile,
                "cpu_cores": cpu_cores,
                "memory_gb": memory_gb,
                "experiment_id": experiment_id,
                "project_id": project_id,
                "user_id": user_id,
                "session_id": notebook_session.id,
                # The session's organization, so the readiness poller can scope its update to it.
                "organization_id": notebook_session.organization_id,
            }
            if notebook_session.notebook_access_secret:
                spec["ide_secret"] = notebook_session.notebook_access_secret
            reserved_instance = ((notebook_session.provider_metadata or {}).get("lifecycle") or {}).get(
                "cluster_instance"
            )
            if reserved_instance:
                spec["cluster_instance"] = reserved_instance
            if image:
                spec["image"] = image

            # Pass working bucket name so the adapter uses the correct GCS path
            # The runner identity is not carried here: the adapter reads it with the cluster configuration
            # it loads for the launch.
            config_map = await PlatformConfigService.get_many(session, ["working_bucket_name"])

            bucket_name = (config_map.get("working_bucket_name") or "").strip()
            if bucket_name and bucket_name != "null":
                spec["working_bucket"] = bucket_name

            # RStudio requires session credentials for PAM auth
            if session_type == "rstudio":
                from app.services.session_credential_service import SessionCredentialService

                cred = await SessionCredentialService.get_by_user_id(session, user_id)
                if not cred:
                    raise ValidationError(
                        "Session credentials are required for RStudio sessions. "
                        "Please set up your session credentials in your profile settings."
                    )
                spec["session_credentials"] = {
                    "username": cred.username,
                    "password_hash": cred.password_hash,
                }

                # Include SSH key if the user has one configured
                if cred.ssh_private_key:
                    spec["ssh_private_key"] = cred.ssh_private_key
                    # Git server trust (plan 03C): shipped GitHub keys plus operator-approved hosts.
                    from app.platform.git_trust import trust_for_repositories

                    spec["git_known_hosts"] = (await trust_for_repositories(session, [])).known_hosts

            # Validate and build input file list with hierarchical paths
            input_files_spec: list[dict] = []
            if input_file_ids:
                from app.models.file import File

                file_results = await session.execute(select(File).where(File.id.in_(input_file_ids)))
                found_files = {f.id: f for f in file_results.scalars().all()}

                # Resolve names for hierarchy: project, experiment, sample, pipeline
                name_cache = await _resolve_input_file_context(session, found_files)

                for fid in input_file_ids:
                    f = found_files.get(fid)
                    if not f or f.organization_id != org_id:
                        raise ValidationError(f"File {fid} not found or not accessible")
                    rel_path = _build_relative_path(f, name_cache)
                    input_files_spec.append(
                        {
                            "file_id": f.id,
                            "gcs_uri": f.storage_uri,
                            "relative_path": rel_path,
                        }
                    )

                spec["input_files"] = input_files_spec

            result = await notebook_adapter.launch_session(spec)

            notebook_session.slurm_job_id = str(result.session_id or "")
            # Legacy column, stored as the backend reported it (local simulation's URL); no decision reads it.
            notebook_session.proxy_url = result.provider_details.get("url")
            notebook_session.k8s_pod_name = result.pod_name
            notebook_session.k8s_namespace = result.namespace
            # Backend-neutral handle + provider detail (BAL Phase 4); dual-written.
            if reserved:
                notebook_session.gcs_home_prefix = result.home_prefix
                await _complete_reserved_launch(session, notebook_session, result)
                _add_input_files(session, notebook_session, input_file_ids)
                return await _finish_launch_record(
                    session, notebook_session, user_id, session_type, resource_profile, experiment_id, project_id
                )

            notebook_session.compute_job_ref = result.pod_name
            notebook_session.provider_metadata = {
                **(notebook_session.provider_metadata or {}),
                **{
                    k: v
                    for k, v in {"pod_name": result.pod_name, "namespace": result.namespace}.items()
                    if v is not None
                },
            }
            notebook_session.access_url = result.access_url
            notebook_session.gcs_home_prefix = result.home_prefix
            adapter_status = result.status
            if adapter_status == "error":
                notebook_session.status = "failed"
            elif adapter_status == "running":
                notebook_session.status = "running"
            else:
                notebook_session.status = "starting"

            # Create NotebookSessionFile input rows
            _add_input_files(session, notebook_session, input_file_ids)

        except DomainError as e:
            from app.adapters.failure_classification import classify_gce_vm_failure

            reason, message = classify_gce_vm_failure(str(e))
            if reserved:
                # Recorded (and committed) before the error propagates: the reservation is already visible.
                await _fail_reserved_launch(session, notebook_session, reason, message)
                await session.commit()
                raise
            notebook_session.status = "failed"
            notebook_session.failure_reason = reason
            notebook_session.failure_message = message
            raise
        except Exception as e:
            from app.adapters.failure_classification import classify_gce_vm_failure

            if reserved:
                from app.adapters.models import LaunchIncomplete

                reason, message = classify_gce_vm_failure(str(e))
                logger.error("Failed to launch notebook session %d: %s", notebook_session.id, e)
                # An incomplete launch reports what it created: recorded (filled only where nothing is), so the
                # shared, claimed cleanup acts on exactly that Pod, after any save owed meanwhile.
                identity = None
                if isinstance(e, LaunchIncomplete):
                    identity = {"pod_uid": e.info.pod_uid, "cluster_instance": e.info.cluster_instance}
                await _fail_reserved_launch(session, notebook_session, reason, message, identity=identity)
                if "not found or not accessible" in str(e):
                    await session.commit()
                    raise
                return await _finish_launch_record(
                    session, notebook_session, user_id, session_type, resource_profile, experiment_id, project_id
                )
            notebook_session.status = "failed"
            reason, message = classify_gce_vm_failure(str(e))
            notebook_session.failure_reason = reason
            notebook_session.failure_message = message
            logger.error("Failed to launch notebook session %d: %s", notebook_session.id, e)
            if "not found or not accessible" in str(e):
                raise

        return await _finish_launch_record(
            session, notebook_session, user_id, session_type, resource_profile, experiment_id, project_id
        )

    @staticmethod
    async def stop_session(session: AsyncSession, session_id: int, user_id: int) -> NotebookSession:
        notebook_session = await NotebookService.get_session(session, session_id)
        if not notebook_session:
            raise NotFoundError("Session not found")

        old_status = notebook_session.status
        await NotebookService.terminate_and_save_outputs(
            session, notebook_session, ran=old_status in ("running", "idle")
        )

        notebook_session.status = "stopped"
        notebook_session.stopped_at = datetime.now(timezone.utc)
        await session.flush()

        await log_action(
            session,
            user_id=user_id,
            entity_type="notebook_session",
            entity_id=notebook_session.id,
            action="stop",
            details={"session_type": notebook_session.session_type},
            previous_value={"status": old_status},
        )
        return notebook_session

    @staticmethod
    async def terminate_and_save_outputs(
        session: AsyncSession,
        notebook_session: NotebookSession,
        *,
        ran: bool,
        adapter=None,
        session_id_arg: str | None = None,
    ) -> TerminationResult:
        """Save the session's work (when it ran), register its outputs, and release its resources.

        Shared by stop and by the periodic pass for a session that failed while running, so
        output saving is never bypassed by cleanup. Records cleanup progress; the caller sets the
        session's status.
        """
        # Look up working bucket for output sync
        working_bucket = ""
        working_bucket_value = await PlatformConfigService.get(session, "working_bucket_name")
        if working_bucket_value is not None:
            val = (working_bucket_value or "").strip()
            if val and val != "null":
                working_bucket = val

        # Terminate via the notebook adapter, after the shared identity and cluster checks. A confirmed save
        # is recorded (with its inventory and the release still owed) before the Pod is deleted.
        terminate_result = await terminate_verified(
            session,
            notebook_session,
            adapter or get_notebook_adapter(),
            ran=ran,
            working_bucket=working_bucket,
            ran_flag=True,
            session_id_arg=session_id_arg,
            record_outputs=True,
        )

        gcs_output_prefix = terminate_result.output_prefix
        if gcs_output_prefix:
            notebook_session.gcs_output_prefix = gcs_output_prefix

        output_files = [
            {"filename": o.filename, "gcs_uri": o.storage_uri, "size_bytes": o.size_bytes}
            for o in terminate_result.output_files
        ]
        # Only a confirmed save is registered: the bytes of an attempt that failed are not the results.
        if output_files and terminate_result.saved:
            await NotebookService.finish_outputs(session, notebook_session, output_files, working_bucket=working_bucket)

        return terminate_result

    @staticmethod
    async def record_outputs_pending(
        session: AsyncSession, notebook_session: NotebookSession, output_files: list[dict], *, working_bucket: str
    ) -> None:
        """Record a confirmed save's files (``lifecycle.outputs_pending``) in the caller's transaction."""
        from app.adapters.session_status import transition_in

        await session.flush()

        pending = {
            "files": output_files,
            "working_bucket": working_bucket,
            "at": datetime.now(timezone.utc).isoformat(),
        }
        await transition_in(
            session,
            organization_id=notebook_session.organization_id,
            session_id=notebook_session.id,
            expected_statuses=None,
            expected_job_ref=notebook_session.compute_job_ref,
            lifecycle={"outputs_pending": pending},
        )
        await session.refresh(notebook_session, ["provider_metadata"])

    @staticmethod
    async def finish_outputs(
        session: AsyncSession, notebook_session: NotebookSession, output_files: list[dict], *, working_bucket: str
    ) -> bool:
        """Register a saved session's outputs (ADR-040) and move them to the results store.

        The saved files are recorded first (``lifecycle.outputs_pending``, in the caller's transaction,
        with the release that may already have removed the Pod), so a failure, or a crash, leaves any
        worker able to finish without the Pod (``notebook_lifecycle`` retries it). Registration is by
        exact path, so a retry never duplicates; a partial move keeps the working prefix and the pending
        record until every File has moved. Returns True once nothing is left to do.
        """
        from app.adapters.session_status import transition_in
        from app.services.session_output_service import SessionOutputService

        await NotebookService.record_outputs_pending(
            session, notebook_session, output_files, working_bucket=working_bucket
        )
        try:
            async with session.begin_nested():
                await SessionOutputService.register_outputs(
                    session,
                    session_id=notebook_session.id,
                    organization_id=notebook_session.organization_id,
                    project_id=notebook_session.project_id,
                    experiment_id=notebook_session.experiment_id,
                    user_id=notebook_session.user_id,
                    gcs_files=output_files,
                )
        except Exception as e:
            logger.warning("Output registration failed for session %d (retried): %s", notebook_session.id, e)
            return False

        if working_bucket:
            results_bucket_value = await PlatformConfigService.get(session, "results_bucket_name")
            results_bucket = (results_bucket_value or "").strip() if results_bucket_value is not None else ""
            if results_bucket and results_bucket != "null":
                try:
                    final_prefix = await SessionOutputService.move_outputs_to_results_bucket(
                        session,
                        session_id=notebook_session.id,
                        working_bucket=working_bucket,
                        results_bucket=results_bucket,
                        organization_id=notebook_session.organization_id,
                    )
                except Exception as e:
                    logger.warning(
                        "Not every output of session %d moved to the results store yet (retried): %s",
                        notebook_session.id,
                        e,
                    )
                    return False
                notebook_session.gcs_output_prefix = final_prefix
        await session.flush()
        await transition_in(
            session,
            organization_id=notebook_session.organization_id,
            session_id=notebook_session.id,
            expected_statuses=None,
            expected_job_ref=notebook_session.compute_job_ref,
            lifecycle={"outputs_pending": None},
        )
        await session.refresh(notebook_session, ["provider_metadata"])
        return True

    @staticmethod
    async def list_sessions(
        session: AsyncSession,
        org_id: int,
        user_id: int | None = None,
        session_type: str | None = None,
        status: str | None = None,
        bucket: str | None = None,
    ) -> tuple[list[NotebookSession], int]:
        query = (
            select(NotebookSession)
            .options(
                selectinload(NotebookSession.user),
                selectinload(NotebookSession.experiment),
                selectinload(NotebookSession.project),
                selectinload(NotebookSession.accessed_files),
            )
            .where(
                NotebookSession.organization_id == org_id,
                NotebookSession.session_type != "ssh",
            )
        )
        count_query = select(func.count(NotebookSession.id)).where(
            NotebookSession.organization_id == org_id,
            NotebookSession.session_type != "ssh",
        )

        if user_id:
            query = query.where(NotebookSession.user_id == user_id)
            count_query = count_query.where(NotebookSession.user_id == user_id)
        if session_type:
            query = query.where(NotebookSession.session_type == session_type)
            count_query = count_query.where(NotebookSession.session_type == session_type)
        if status:
            query = query.where(NotebookSession.status == status)
            count_query = count_query.where(NotebookSession.status == status)

        bucket_filter = _bucket_filter(NotebookSession, bucket)
        if bucket_filter is not None:
            query = query.where(bucket_filter)
            count_query = count_query.where(bucket_filter)

        query = query.order_by(NotebookSession.created_at.desc())

        result = await session.execute(query)
        sessions = list(result.scalars().all())

        count_result = await session.execute(count_query)
        total = count_result.scalar() or 0

        return sessions, total

    @staticmethod
    async def get_session(
        session: AsyncSession, session_id: int, *, org_id: int | None = None
    ) -> NotebookSession | None:
        """A session with its relationships loaded; with ``org_id``, only one in that Organization."""
        query = (
            select(NotebookSession)
            .options(
                selectinload(NotebookSession.user),
                selectinload(NotebookSession.experiment),
                selectinload(NotebookSession.project),
                selectinload(NotebookSession.accessed_files),
            )
            .where(NotebookSession.id == session_id)
        )
        if org_id is not None:
            query = query.where(NotebookSession.organization_id == org_id)
        result = await session.execute(query)
        return result.scalar_one_or_none()

    @staticmethod
    async def check_idle_sessions(session: AsyncSession, idle_timeout_hours: int = 4) -> None:
        """Background task: check for idle sessions and auto-stop them."""
        try:
            result = await session.execute(
                select(NotebookSession).where(NotebookSession.status.in_(["running", "idle"]))
            )
            active_sessions = list(result.scalars().all())

            now = datetime.now(timezone.utc)

            for ns in active_sessions:
                if ns.status == "idle" and ns.idle_since:
                    idle_duration = (now - ns.idle_since).total_seconds() / 3600
                    if idle_duration >= idle_timeout_hours:
                        logger.info("Auto-stopping idle session %d (idle %.1fh)", ns.id, idle_duration)
                        defer_event(
                            session,
                            SESSION_IDLE,
                            {
                                "event_type": SESSION_IDLE,
                                "org_id": ns.organization_id,
                                "user_id": ns.user_id,
                                "target_user_id": ns.user_id,
                                "entity_type": "notebook_session",
                                "entity_id": ns.id,
                                "title": f"Idle session auto-stopped after {idle_duration:.1f}h",
                                "message": f"Your {ns.session_type} session was stopped due to inactivity",
                                "summary": f"Notebook session {ns.id} auto-stopped (idle {idle_duration:.1f}h)",
                            },
                        )
                        ns.status = "stopped"
                        ns.stopped_at = now
                        # The same save, registration and release as Stop (never a bare terminate).
                        await NotebookService.terminate_and_save_outputs(session, ns, ran=True)

            await session.flush()
            await session.commit()
            logger.info("Idle session check completed, checked %d sessions", len(active_sessions))

        except Exception as e:
            logger.error("Idle session check failed: %s", e)


def _lifecycle(ns: NotebookSession) -> dict:
    return dict((ns.provider_metadata or {}).get("lifecycle") or {})


def _add_input_files(session: AsyncSession, ns: NotebookSession, input_file_ids: list[int] | None) -> None:
    if not input_file_ids:
        return
    from app.models.notebook_session_file import NotebookSessionFile

    for fid in input_file_ids:
        session.add(NotebookSessionFile(session_id=ns.id, file_id=fid, access_type="input"))


async def _finish_launch_record(
    session: AsyncSession, ns: NotebookSession, user_id, session_type, resource_profile, experiment_id, project_id
) -> NotebookSession:
    await session.flush()
    await log_action(
        session,
        user_id=user_id,
        entity_type="notebook_session",
        entity_id=ns.id,
        action="launch",
        details={
            "session_type": session_type,
            "resource_profile": resource_profile,
            "experiment_id": experiment_id,
            "project_id": project_id,
            "status": ns.status,
        },
    )
    return ns


async def _settle_reserved_launch(
    session: AsyncSession, ns: NotebookSession, *, identity: dict | None = None, **change
) -> None:
    """Apply a reserved launch's outcome only while it is still pending under its workload.

    If a stop (or anything else) finished the session meanwhile, its state stands; whatever the
    launch may have created after that is queued for cleanup rather than left behind a finished
    record. The in-memory row is reloaded so the caller reports what is stored.
    """
    from app.adapters.session_status import transition_in

    target = {
        "organization_id": ns.organization_id,
        "session_id": ns.id,
        "expected_job_ref": ns.compute_job_ref,
        # The created objects' identity fills only what is missing: UIDs an adoption recorded first stand.
        "identity_fill": identity,
    }
    await session.flush()
    if not await transition_in(session, expected_statuses=("pending",), **change, **target):
        # The launch's identity (instance, UIDs, its window closing) is recorded whatever moved the session
        # meanwhile: readiness that got there first keeps its status, a Stop's cleanup then releases exactly
        # what was created.
        launched = change.get("lifecycle") or {}
        closed = {"late_launch_until": launched["late_launch_until"]} if "late_launch_until" in launched else {}
        if await transition_in(session, expected_statuses=("starting", "running"), lifecycle=closed, **target):
            logger.info("Notebook session %s was observed before its launch reply; its identity is recorded", ns.id)
        else:
            logger.warning("Notebook session %s finished while launching; queueing its resources for cleanup", ns.id)
            late = {**closed, "cleanup": {"state": "pending", "updated_at": datetime.now(timezone.utc).isoformat()}}
            await transition_in(session, expected_statuses=("stopped", "failed"), lifecycle=late, **target)
    await session.refresh(ns)


async def _complete_reserved_launch(session: AsyncSession, ns: NotebookSession, result) -> None:
    status = {"error": "failed", "running": "running"}.get(result.status, "starting")
    change: dict = {"status": status, "access_url": result.access_url}
    # The outcome is recorded: the late-launch window closes, and the created objects' UIDs are the identity.
    lifecycle: dict = {"late_launch_until": None}
    # Filled only where nothing is recorded (the statement decides): an instance the reservation could not
    # read is taken from the create, and UIDs an adoption recorded first are never replaced.
    identity = {
        "pod_uid": result.pod_uid,
        "service_uid": result.service_uid,
        "cluster_instance": result.cluster_instance,
    }
    if status == "failed":
        lifecycle["cleanup"] = {"state": "pending", "updated_at": datetime.now(timezone.utc).isoformat()}
        change.update(failure_reason="unknown", failure_message="The session failed to start.")
    change["lifecycle"] = lifecycle
    await _settle_reserved_launch(session, ns, identity=identity, **change)


async def _fail_reserved_launch(
    session: AsyncSession, ns: NotebookSession, reason: str, message: str, *, identity: dict | None = None
) -> None:
    # Resources may exist even though the call failed (accepted, then the response was lost); ``identity`` is
    # what an incomplete launch reported it created.
    await _settle_reserved_launch(
        session,
        ns,
        identity=identity,
        status="failed",
        failure_reason=reason,
        failure_message=message,
        lifecycle={"cleanup": {"state": "pending", "updated_at": datetime.now(timezone.utc).isoformat()}},
    )


async def mark_cleanup_pending(
    session: AsyncSession,
    ns: NotebookSession,
    *,
    save_outputs: bool = False,
    save_confirmed: bool = False,
    claim: str | None = None,
    owes_none: bool = False,
) -> None:
    """Queue cleanup. ``save_outputs`` owes a save; ``save_confirmed`` clears one (only a confirmed save may).
    Under a claim, recorded only while the claim holds (``notebook_lifecycle.record_cleanup``)."""
    from app.services.notebook_lifecycle import record_cleanup

    owed = {"save_outputs": False} if save_confirmed else ({"save_outputs": True} if save_outputs else {})
    await record_cleanup(session, ns, {"state": "pending", **owed}, claim=claim, owes_none=owes_none)


async def terminate_verified(
    session: AsyncSession,
    ns: NotebookSession,
    adapter,
    *,
    ran: bool,
    working_bucket: str | None = None,
    ran_flag: bool = False,
    session_id_arg: str | None = None,
    record_outputs: bool = False,
) -> TerminationResult:
    """The one way any stop terminates a session: verify, then exec/save/delete, then record.

    Checks the shared recorded identity and the recorded cluster first (``verify_workload``); a
    conflict or a changed cluster blocks it, an unconfirmable cluster defers it, and in either
    case nothing is exec'd into or deleted. On a verified workload one exclusive claim is taken first
    (``claim_save`` when it ran, ``claim_release`` when it owes no save), committed before any command or
    delete, and every later write is guarded by it. Cleanup progress is recorded through the one cleanup
    write (``record_cleanup``), which keeps an owed save until a save is confirmed.
    """
    from app.services.notebook_lifecycle import record_cleanup, verify_workload

    # A persisted obligation to save wins over any caller's inference from the session's status:
    # once a save is owed, every retry (Stop, idle stop, the periodic pass) saves before deleting.
    if (_lifecycle(ns).get("cleanup") or {}).get("save_outputs"):
        ran = True
    verdict = await verify_workload(adapter, ns)
    if verdict.kind == "unmanaged" and not (ns.slurm_job_id or ns.compute_job_ref):
        return TerminationResult()  # as before: nothing recorded to terminate
    if verdict.kind in ("blocked", "deferred"):
        cleanup = dict(verdict.cleanup or {})
        if ran:
            # Nothing was saved: whatever later unblocks it (the upgrade identity step, an operator, the
            # cluster becoming readable) must save before anything is deleted.
            cleanup["save_outputs"] = True
        await record_cleanup(session, ns, cleanup)
        logger.warning("Session %s was not terminated now: %s", ns.id, cleanup.get("detail") or "deferred")
        return TerminationResult()

    if verdict.kind == "ok" and verdict.workload is not None:
        from app.services.notebook_lifecycle import adopt_in_window

        # Inside an open launch window the launch's own objects are adopted (their UIDs recorded) first.
        adopted = await adopt_in_window(session, adapter, ns, verdict.workload)
        if adopted is None:
            # Not verifiable now: nothing is done; the retry saves first when it ran.
            await mark_cleanup_pending(session, ns, save_outputs=ran)
            return TerminationResult()
        verdict.workload = adopted
    claim = None
    if verdict.kind == "ok":
        from app.services.notebook_lifecycle import claim_release, claim_save

        # Durable before any exec or delete: one save or release at a time, and the obligation to save.
        claim = await claim_save(session, ns) if ran else await claim_release(session, ns)
        if claim is None:
            return TerminationResult()
    try:
        return await _terminate_claimed(
            session,
            ns,
            adapter,
            verdict,
            ran=ran,
            working_bucket=working_bucket,
            ran_flag=ran_flag,
            session_id_arg=session_id_arg,
            record_outputs=record_outputs,
            claim=claim,
        )
    finally:
        if claim is not None:
            from app.services.notebook_lifecycle import release_save_claim

            await release_save_claim(session, ns, claim)


async def _terminate_claimed(
    session: AsyncSession,
    ns: NotebookSession,
    adapter,
    verdict,
    *,
    ran: bool,
    working_bucket: str | None,
    ran_flag: bool,
    session_id_arg: str | None,
    record_outputs: bool = False,
    claim: str | None = None,
) -> TerminationResult:
    """terminate_verified once the workload is verified (and claimed).

    Under the claim: a confirmed save is recorded through the shared record (``record_confirmed_save``: the
    owed save cleared, its inventory and the release still owed, in one guarded statement); a delete starts
    only while the claim holds with margin (``confirm_release_for``); every outcome is recorded only while
    it is still this worker's claim. A worker displaced at any point records nothing."""
    from app.services.notebook_lifecycle import ANY_POD, confirm_release_for, record_confirmed_save

    pod_uid = verdict.workload.pod_uid if verdict.workload is not None else ANY_POD
    kwargs: dict = {
        "pod_name": verdict.workload.pod_name if verdict.workload else (ns.compute_job_ref or ""),
        "namespace": verdict.workload.namespace if verdict.workload else (ns.provider_namespace or "bioaf-notebooks"),
        "gcs_home_prefix": ns.gcs_home_prefix or "",
    }
    if working_bucket is not None:
        kwargs["working_bucket"] = working_bucket
    kwargs["session_type"] = ns.session_type
    kwargs["user_id"] = ns.user_id
    if ran_flag or verdict.workload is not None:
        kwargs["ran"] = ran
    if verdict.workload is not None:
        kwargs["workload"] = verdict.workload  # the verified identity, used as is by the adapter
    confirmed: list[bool] = []

    def owes_none() -> bool:
        # A release that owes no save, or one after this worker's confirmed save: a save owed again stops it.
        return claim is not None and (not ran or bool(confirmed))

    if claim is not None:
        kwargs["confirm_release"] = confirm_release_for(session, ns, claim=claim, owes_none=owes_none, pod_uid=pod_uid)
    if record_outputs:

        async def record_saved(files):
            # Reached only after every save step succeeded; once recorded the save is confirmed, whatever
            # happens to the release that follows.
            await record_confirmed_save(
                session, ns, files, claim=claim, working_bucket=working_bucket or "", register=True, pod_uid=pod_uid
            )
            confirmed.append(True)

        kwargs["before_release"] = record_saved
    try:
        if verdict.workload is not None:
            target_id = str(verdict.workload.session_id)
        else:
            target_id = ns.slurm_job_id or "" if session_id_arg is None else session_id_arg
        result = await adapter.terminate_session(target_id, **kwargs)
    except Exception as e:
        logger.warning("Failed to terminate session %s: %s", ns.id, e)
        guard = {"claim": claim, "owes_none": owes_none()}
        if _lifecycle(ns) or verdict.kind == "ok":
            if confirmed:
                # The save was confirmed and recorded (with the release still owed) before the release whose
                # reply was lost: the retry only releases.
                await mark_cleanup_pending(session, ns, save_confirmed=True, **guard)
            else:
                # Saving may not have happened; a retry saves again before deleting.
                await mark_cleanup_pending(session, ns, save_outputs=ran, **guard)
        return TerminationResult()
    guard = {"claim": claim, "owes_none": owes_none()}
    if not await record_release(session, ns, result, pod_uid=pod_uid, **guard):
        # Displaced after acting: the current claimant decides; nothing here counts as saved or released.
        return result.model_copy(update={"saved": False})
    if result.save_failed:
        # The work was not saved and the pod was kept: the retry saves before it deletes.
        await mark_cleanup_pending(session, ns, save_outputs=True, **guard)
    return result


async def record_release(
    session: AsyncSession,
    ns: NotebookSession,
    result: TerminationResult,
    *,
    claim: str | None = None,
    owes_none: bool = False,
    pod_uid=None,
) -> bool:
    """Record what a terminate call released, when the adapter reports it; True unless a claim no longer held.

    A confirmed save (the adapter's ``saved``) is the only thing that clears an owed save. Under a claim the
    record applies only while the claim is still this worker's (``owes_none``: and no save became owed).
    """
    from app.services.notebook_lifecycle import ANY_POD, record_cleanup, release_outcome

    if result.release is None:
        return True
    # The shared interpretation: pending inside an open launch window, unseen objects adopted later.
    cleanup = release_outcome(result.release, _lifecycle(ns))
    if result.saved:
        cleanup["save_outputs"] = False
    if result.pod_gone_before_save and _lifecycle(ns).get("cleanup", {}).get("save_outputs"):
        # The only copy of the owed work went with its Pod; nothing can save it now. Kept visible.
        logger.warning("Notebook session %s: its pod was gone before its work was saved", ns.id)
        cleanup["work_lost"] = "the pod was gone before its work was saved"
    if result.home_recovery_prefix:
        # The home was saved beside the user's home (its restore was never confirmed): an operator
        # reconciles it with the last verified home (docs/operations/notebook-sessions.md).
        cleanup["home_recovery_prefix"] = result.home_recovery_prefix
    return await record_cleanup(
        session, ns, cleanup, claim=claim, owes_none=owes_none, pod_uid=ANY_POD if pod_uid is None else pod_uid
    )


async def _reserve_workload(session: AsyncSession, adapter, ns: NotebookSession) -> bool:
    """Record and commit the workload this launch will create; False when the backend names none."""
    workload = adapter.reserve_workload(ns.id, ns.user_id, ns.session_type, organization_id=ns.organization_id)
    if workload is None:
        return False
    cluster = await adapter.workload_cluster()
    if not cluster:
        # Cleanup must never act on a cluster other than the one a session runs on; without a
        # complete identity nothing is created.
        raise ConflictError(
            "bioAF could not confirm which cluster this session would run on, so it was not started. "
            "Ask an administrator to check the compute stack."
        )
    # The instance behind the name (endpoint and CA): a same-name replacement keeps ``cluster``.
    instance = await adapter.workload_cluster_instance()
    # ``instance_lookup``: this reservation tried to record its cluster instance (absence without one is
    # then never conclusive; see notebook_lifecycle.bind_identity).
    from app.services.notebook_lifecycle import LATE_LAUNCH_WINDOW

    reserved_at = datetime.now(timezone.utc)
    lifecycle = {
        "reserved_at": reserved_at.isoformat(),
        "cluster": cluster,
        "instance_lookup": True,
        "late_launch_until": (reserved_at + LATE_LAUNCH_WINDOW).isoformat(),
    }
    if instance:
        lifecycle["cluster_instance"] = instance
    ns.compute_job_ref = workload.pod_name
    ns.k8s_pod_name = workload.pod_name
    ns.k8s_namespace = workload.namespace
    ns.provider_metadata = {
        **(ns.provider_metadata or {}),
        "pod_name": workload.pod_name,
        "namespace": workload.namespace,
        "service_name": workload.service_name,
        "lifecycle": lifecycle,
    }
    await session.commit()
    return True


def _slugify(name: str) -> str:
    """Convert a display name to a filesystem-safe slug."""
    import re

    slug = re.sub(r"[^\w\s-]", "", name.lower())
    return re.sub(r"[\s_]+", "-", slug).strip("-") or "unknown"


async def _resolve_input_file_context(
    session: "AsyncSession",
    files: dict[int, "File"],
) -> dict:
    """Resolve project, experiment, sample, and pipeline names for input files."""
    from sqlalchemy import text as sa_text

    project_ids = {f.project_id for f in files.values() if f.project_id}
    experiment_ids = {f.experiment_id for f in files.values() if f.experiment_id}
    pipeline_run_ids = {f.source_pipeline_run_id for f in files.values() if f.source_pipeline_run_id}
    file_ids = list(files.keys())

    cache: dict = {"projects": {}, "experiments": {}, "pipelines": {}, "file_samples": {}}

    if project_ids:
        rows = await session.execute(
            sa_text("SELECT id, name FROM projects WHERE id = ANY(:ids)"),
            {"ids": list(project_ids)},
        )
        cache["projects"] = {r[0]: r[1] for r in rows.fetchall()}

    if experiment_ids:
        rows = await session.execute(
            sa_text("SELECT id, name FROM experiments WHERE id = ANY(:ids)"),
            {"ids": list(experiment_ids)},
        )
        cache["experiments"] = {r[0]: r[1] for r in rows.fetchall()}

    if pipeline_run_ids:
        rows = await session.execute(
            sa_text("SELECT id, pipeline_name FROM pipeline_runs WHERE id = ANY(:ids)"),
            {"ids": list(pipeline_run_ids)},
        )
        cache["pipelines"] = {r[0]: r[1] for r in rows.fetchall()}

    # Resolve sample identifiers for files via sample_files junction
    if file_ids:
        rows = await session.execute(
            sa_text(
                "SELECT sf.file_id, COALESCE(s.external_id, CAST(s.id AS TEXT)) "
                "FROM sample_files sf "
                "JOIN samples s ON s.id = sf.sample_id "
                "WHERE sf.file_id = ANY(:ids)"
            ),
            {"ids": file_ids},
        )
        for r in rows.fetchall():
            cache["file_samples"][r[0]] = r[1]

    return cache


def _build_relative_path(f: "File", cache: dict) -> str:
    """Build a hierarchical relative path for a file based on its associations.

    Structure: {project}/{experiment}/{sample}/{tool}/filename
    Falls back gracefully when associations are missing.
    """
    parts: list[str] = []

    project_name = cache["projects"].get(f.project_id) if f.project_id else None
    if project_name:
        parts.append(_slugify(project_name))

    experiment_name = cache["experiments"].get(f.experiment_id) if f.experiment_id else None
    if experiment_name:
        parts.append(_slugify(experiment_name))

    sample_name = cache["file_samples"].get(f.id)
    if sample_name:
        parts.append(_slugify(sample_name))

    pipeline_name = cache["pipelines"].get(f.source_pipeline_run_id) if f.source_pipeline_run_id else None
    if pipeline_name:
        parts.append(_slugify(pipeline_name))
    elif f.source_type == "upload":
        parts.append("uploads")

    parts.append(f.filename)
    return "/".join(parts)
