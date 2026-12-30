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
from app.services.notebook_lifecycle import launch_identity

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
        from app.services.notebook_lifecycle import unique_inputs

        input_file_ids = unique_inputs(input_file_ids) or None  # a repeated ID is one input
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

            if reserved:
                # Recorded and committed before anything is created: the home destination (the Pod is given
                # exactly this) and the validated input links. A launch whose reply is lost and that is
                # adopted later still saves its home there and keeps its provenance.
                from app.adapters.registry import get_storage_adapter
                from app.adapters.session_files import notebook_home_prefix

                home = notebook_home_prefix(get_storage_adapter(), spec.get("working_bucket"), user_id)
                spec["home_prefix"] = home
                notebook_session.gcs_home_prefix = home
                if input_file_ids:
                    # Intended inputs, with the reservation: linked once the launch or an adoption confirms
                    # the workload (``notebook_lifecycle.link_inputs``), never for a launch that created nothing.
                    lifecycle = dict((notebook_session.provider_metadata or {}).get("lifecycle") or {})
                    lifecycle["input_file_ids"] = [int(fid) for fid in input_file_ids]
                    notebook_session.provider_metadata = {
                        **(notebook_session.provider_metadata or {}),
                        "lifecycle": lifecycle,
                    }
                await session.commit()

            result = await notebook_adapter.launch_session(spec)

            notebook_session.slurm_job_id = str(result.session_id or "")
            # Legacy column, stored as the backend reported it (local simulation's URL); no decision reads it.
            notebook_session.proxy_url = result.provider_details.get("url")
            notebook_session.k8s_pod_name = result.pod_name
            notebook_session.k8s_namespace = result.namespace
            # Backend-neutral handle + provider detail (BAL Phase 4); dual-written.
            if reserved:
                # The recorded destination stands (a reply never replaces or clears it); inputs are linked.
                notebook_session.gcs_home_prefix = notebook_session.gcs_home_prefix or result.home_prefix
                await _complete_reserved_launch(session, notebook_session, result)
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
                    identity = launch_identity(e.info)
                await _fail_reserved_launch(session, notebook_session, reason, message, identity=identity)
                if isinstance(e, LaunchIncomplete) and isinstance(e.__cause__, DomainError):
                    # A refusal after something was created: its identity is recorded, and it is reported as before.
                    await session.commit()
                    raise e.__cause__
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

        from app.services.notebook_lifecycle import request_stop

        old_status = notebook_session.status
        # The Stop's intent is decided from the current row and committed before any remote work; then the
        # obligation it recorded is settled. A workload that changed meanwhile gets no remote work at all.
        # A session left blocked before the Stop is retried: its intent reopens that block (never one recorded
        # later, and never by recovery).
        if await request_stop(session, notebook_session) != "conflict":
            await NotebookService.terminate_and_save_outputs(session, notebook_session)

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
        adapter=None,
        session_id_arg: str | None = None,
    ) -> TerminationResult:
        """Settle a stopped or failed session's recorded obligation: save first when one is owed, register its
        outputs, release its resources.

        The one interactive path after Stop and both idle stops (whose intent ``request_stop`` recorded) and for
        every periodic cleanup: ``settle_session`` (the shared identity checks, then
        ``notebook_lifecycle.settle``). Whether a save runs is the record's, decided at acquisition; outputs
        are registered from the recorded inventory by its one owner.
        """
        # Look up working bucket for output sync
        working_bucket = ""
        working_bucket_value = await PlatformConfigService.get(session, "working_bucket_name")
        if working_bucket_value is not None:
            val = (working_bucket_value or "").strip()
            if val and val != "null":
                working_bucket = val

        settled = await settle_session(
            session,
            notebook_session,
            adapter or get_notebook_adapter(),
            working_bucket=working_bucket,
            session_id_arg=session_id_arg,
        )
        if settled.output_prefix:
            notebook_session.gcs_output_prefix = settled.output_prefix
        # The recorded inventory, through its one owner (never files this worker holds).
        if settled.save_confirmed:
            await NotebookService.finish_outputs(session, notebook_session)
        if settled.result is None:
            return TerminationResult()
        # ``saved`` as this attempt settled it: confirmed under its claim, with no later save owed.
        return settled.result.model_copy(update={"saved": settled.save_confirmed and not settled.save_owed})

    @staticmethod
    async def finish_outputs(session: AsyncSession, notebook_session: NotebookSession, *_legacy, **_legacy_kw) -> bool:
        """Register the session's recorded output inventory (ADR-040) and move it to the results store: the one
        registration owner (Stop, recovery, headless endings and their recovery).

        Only what is recorded is processed (``lifecycle.outputs_pending``, written with every confirmed save by
        ``notebook_lifecycle.record_confirmed_save``), never files a caller holds: a displaced worker finishes
        the winner's inventory, not its own. Eligibility is decided here, from the current run status read
        under the row lock (``registers_outputs``), never by a caller: a headless run that failed keeps its save
        on record (``outputs_unregistered``) and registers nothing. The lock is held until the caller commits,
        so a competing worker cannot fail the run between this decision and the caller's own transition.
        Nothing is registered while a later save is owed (that save replaces the inventory). Registration is by
        exact path, so a retry never duplicates; a partial move keeps the inventory for a retry. The inventory
        is cleared only if it is still the one processed (its ``id``). Returns True once nothing is left to do.
        """
        from sqlalchemy import text

        from app.services.session_output_service import SessionOutputService

        await session.flush()
        await session.execute(
            select(NotebookSession.id)
            .where(
                NotebookSession.id == notebook_session.id,
                NotebookSession.organization_id == notebook_session.organization_id,
            )
            .with_for_update()
        )
        await session.refresh(notebook_session, ["provider_metadata", "status"])
        lifecycle = dict((notebook_session.provider_metadata or {}).get("lifecycle") or {})
        pending = lifecycle.get("outputs_pending")
        if not isinstance(pending, dict):
            return True
        if (lifecycle.get("cleanup") or {}).get("save_outputs") is True:
            return False  # a later save is owed: it replaces this inventory, which is then registered
        if not registers_outputs(notebook_session):
            # Saved, never registered: the inventory stays on record (where the save is), no longer outstanding.
            await session.execute(
                text(
                    "UPDATE compute_sessions SET provider_metadata = jsonb_set(jsonb_set(provider_metadata, "
                    "'{lifecycle,outputs_unregistered}', provider_metadata #> '{lifecycle,outputs_pending}'), "
                    "'{lifecycle,outputs_pending}', 'null'::jsonb) WHERE id = :id AND organization_id = :org "
                    "AND provider_metadata #>> '{lifecycle,outputs_pending,id}' IS NOT DISTINCT FROM "
                    "CAST(:inventory AS text)"
                ),
                {"id": notebook_session.id, "org": notebook_session.organization_id, "inventory": pending.get("id")},
            )
            await session.refresh(notebook_session, ["provider_metadata"])
            logger.info(
                "Session %d is %s: its saved files are kept on record and not registered",
                notebook_session.id,
                notebook_session.status,
            )
            return True
        output_files = list(pending.get("files") or [])
        working_bucket = pending.get("working_bucket") or ""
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
        # Cleared only while it is still the inventory processed here (a newer save's inventory stands).
        await session.execute(
            text(
                "UPDATE compute_sessions SET provider_metadata = jsonb_set(provider_metadata, "
                "'{lifecycle,outputs_pending}', 'null'::jsonb) WHERE id = :id AND organization_id = :org "
                "AND provider_metadata #>> '{lifecycle,outputs_pending,id}' IS NOT DISTINCT FROM CAST(:inventory AS text) "
                "AND provider_metadata #>> '{lifecycle,outputs_pending,at}' IS NOT DISTINCT FROM CAST(:at AS text)"
            ),
            {
                "id": notebook_session.id,
                "org": notebook_session.organization_id,
                "inventory": pending.get("id"),
                "at": pending.get("at"),
            },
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
        """A notebook session with its relationships loaded; with ``org_id``, only one in that Organization.

        Never a Work Node's row: its Stop, outputs and release belong to the Work Node lifecycle only."""
        from app.adapters.notebooks.readiness import WORK_NODE_SESSION_TYPE

        query = (
            select(NotebookSession)
            .options(
                selectinload(NotebookSession.user),
                selectinload(NotebookSession.experiment),
                selectinload(NotebookSession.project),
                selectinload(NotebookSession.accessed_files),
            )
            .where(NotebookSession.id == session_id, NotebookSession.session_type != WORK_NODE_SESSION_TYPE)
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
                        from app.services.notebook_lifecycle import request_stop

                        # The same intent (from the current row), save, registration and release as Stop;
                        # announced only when this check stopped it.
                        # Only while its selection still holds (still idle, not failed or blocked meanwhile).
                        outcome = await request_stop(session, ns, idle_from=("idle",))
                        if outcome == "stopped":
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
                        if outcome == "stopped":
                            await NotebookService.terminate_and_save_outputs(session, ns)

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

    from app.services.notebook_lifecycle import apply_launch_result

    target = {
        "organization_id": ns.organization_id,
        "session_id": ns.id,
        "expected_job_ref": ns.compute_job_ref,
    }
    # The one launch-result decision first, for every result (one that reports nothing created included):
    # ``apply_launch_result`` locks the row until the caller commits, fills only what is missing on a compatible
    # record (UIDs an adoption recorded first stand), links the inputs for a result naming the created Pod, and
    # reloads ``ns``; a conflicting result is kept for an operator and moves nothing. The transitions below expect
    # the reference the launch was made under (``target``), never one read later.
    decided = await apply_launch_result(
        session, ns, identity, references=(target["expected_job_ref"],), owes_pod_work=False
    )
    if decided == "conflict":
        return  # ``ns`` is the stored session (the decision reloaded it); nothing moves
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
            from app.services.notebook_lifecycle import Ownership

            late = {**closed, "cleanup": {"state": "pending", "updated_at": datetime.now(timezone.utc).isoformat()}}
            # Reopens a settled cleanup (what was created now needs releasing), never a block left for an operator.
            params: dict = {}
            guard = Ownership.of(ns).sql(params)
            await transition_in(
                session, expected_statuses=("stopped", "failed"), lifecycle=late, ownership=(guard, params), **target
            )
    await session.refresh(ns)


async def _complete_reserved_launch(session: AsyncSession, ns: NotebookSession, result) -> None:
    status = {"error": "failed", "running": "running"}.get(result.status, "starting")
    change: dict = {"status": status, "access_url": result.access_url}
    # The outcome is recorded: the late-launch window closes, and the created objects' UIDs are the identity.
    lifecycle: dict = {"late_launch_until": None}
    # Filled only where nothing is recorded (the statement decides): an instance the reservation could not
    # read is taken from the create, and UIDs an adoption recorded first are never replaced.
    identity = launch_identity(result)
    if status == "failed":
        lifecycle["cleanup"] = {"state": "pending", "updated_at": datetime.now(timezone.utc).isoformat()}
        change.update(failure_reason="unknown", failure_message="The session failed to start.")
    change["lifecycle"] = lifecycle
    # A reply naming the created Pod links the session's inputs, as the launch-result decision allows.
    await _settle_reserved_launch(session, ns, identity=identity, **change)


async def _fail_reserved_launch(
    session: AsyncSession, ns: NotebookSession, reason: str, message: str, *, identity: dict | None = None
) -> None:
    # Resources may exist even though the call failed (accepted, then the response was lost); ``identity`` is
    # what an incomplete launch reported it created (its inputs are linked as the launch-result decision allows).
    await _settle_reserved_launch(
        session,
        ns,
        identity=identity,
        status="failed",
        failure_reason=reason,
        failure_message=message,
        lifecycle={"cleanup": {"state": "pending", "updated_at": datetime.now(timezone.utc).isoformat()}},
    )


async def terminate_verified(
    session: AsyncSession,
    ns: NotebookSession,
    adapter,
    *,
    working_bucket: str | None = None,
    session_id_arg: str | None = None,
) -> TerminationResult:
    """``settle_session``, reporting the backend's result (an empty one when nothing was acted on)."""
    settled = await settle_session(
        session, ns, adapter, working_bucket=working_bucket or "", session_id_arg=session_id_arg
    )
    return settled.result or TerminationResult()


# Interactive sessions are settled once stopped (their intent recorded) or failed.
SETTLED_STATUSES = ("stopped", "failed")

# The run statuses whose saved files are registered (ADR-040). Interactive: every settled session's work is the
# user's. Headless: a run that succeeded (still ``running`` only on its own success path, which completes it in
# the same transaction) or was stopped; a failed run's files are kept on record but never registered.
_REGISTERING_STATUSES = {"headless": ("running", "completed", "stopped")}


def registers_outputs(ns) -> bool:
    """Whether ``ns``'s saved files are registered, from its status as read (``finish_outputs`` reads it under
    the row lock)."""
    return ns.status in _REGISTERING_STATUSES.get(ns.session_type, SETTLED_STATUSES)


async def settle_session(
    session: AsyncSession,
    ns: NotebookSession,
    adapter,
    *,
    working_bucket: str = "",
    session_id_arg: str | None = None,
):
    """The interactive entry to the one save-and-release orchestration (``notebook_lifecycle.settle``).

    The shared identity and cluster checks come first (``verify_workload``): a conflict or a changed cluster
    blocks, an unconfirmable cluster defers, and nothing is exec'd into or deleted (an owed save stays owed:
    the shared cleanup write keeps it). Those outcomes are written under the one rule (``Ownership.unclaimed``:
    the same reference and a settled status, not blocked, work remaining), so a delayed verification never
    reopens a completed cleanup or replaces a block. Inside an open launch window the launch's objects are
    adopted first.
    Then ``settle`` acquires, against the current row (a stopped or failed status, not blocked, the verified
    identity), and saves, records, authorizes each delete and interprets the outcome.
    """
    from app.services.notebook_lifecycle import (
        Ownership,
        Settlement,
        adopt_in_window,
        record_cleanup,
        settle,
        verify_workload,
    )

    unclaimed = Ownership.unclaimed(ns, statuses=SETTLED_STATUSES)
    verdict = await verify_workload(adapter, ns)
    if verdict.kind == "unmanaged" and not (ns.slurm_job_id or ns.compute_job_ref):
        return Settlement()  # as before: nothing recorded to terminate
    if verdict.kind in ("blocked", "deferred"):
        cleanup = dict(verdict.cleanup or {})
        await record_cleanup(session, ns, cleanup, ownership=unclaimed)
        logger.warning("Session %s was not terminated now: %s", ns.id, cleanup.get("detail") or "deferred")
        return Settlement()
    if verdict.kind == "ok" and verdict.workload is not None:
        adopted = await adopt_in_window(session, adapter, ns, verdict.workload)
        if adopted is None:
            # Not verifiable now: nothing is done; a retry decides again (an owed save stays owed).
            await record_cleanup(session, ns, {"state": "pending"}, ownership=unclaimed)
            return Settlement()
        verdict.workload = adopted
    workload = verdict.workload
    terminate_kwargs: dict = {
        "pod_name": workload.pod_name if workload else (ns.compute_job_ref or ""),
        "namespace": workload.namespace if workload else (ns.provider_namespace or "bioaf-notebooks"),
        "gcs_home_prefix": ns.gcs_home_prefix or "",
        "working_bucket": working_bucket,
        "session_type": ns.session_type,
        "user_id": ns.user_id,
    }
    if workload is not None:
        target_id = str(workload.session_id)
    else:
        target_id = ns.slurm_job_id or "" if session_id_arg is None else session_id_arg
    return await settle(
        session,
        ns,
        adapter,
        workload,
        target_id=target_id,
        terminate_kwargs=terminate_kwargs,
        statuses=SETTLED_STATUSES,
        default_owed=False,
        working_bucket=working_bucket,
        managed=verdict.kind == "ok",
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
