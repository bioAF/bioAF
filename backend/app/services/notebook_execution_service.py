"""G1: headless notebook execution primitive (lit_validation Level-3, C2).

Runs a curated (platform-owned) template notebook to completion, headless: parameters are
injected into the template's `parameters`-tagged cell, pipeline-output File rows are mounted
as inputs, and the run is tracked on a ComputeSession(session_type="headless"). The pod
executes the notebook and exits; poll_execution advances pending/running -> completed/failed
and registers outputs on success, reusing the interactive notebook output pipeline (ADR-040).

Deliberately general (not lit_validation-internal): any analysis type is a new curated
template. Trust boundary: only builtin templates run headless, since the pod executes as the
notebook_runner service account.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.models import ServiceState
from app.adapters.registry import get_notebook_adapter
from app.exceptions import ConflictError, NotFoundError, ValidationError
from app.models.notebook_session import ComputeSession
from app.platform.platform_config_service import PlatformConfigService
from app.services.audit_service import log_action
from app.services.notebook_service import (
    NotebookService,
    _build_relative_path,
    _resolve_input_file_context,
)
from app.services.quota_service import QuotaService
from app.services.template_notebook_service import TemplateNotebookService

logger = logging.getLogger("bioaf.notebook_execution")

HEADLESS_SESSION_TYPE = "headless"

# A launch whose outcome was never recorded (a crash or a lost reply) is failed after this long.
HEADLESS_START_DEADLINE = timedelta(minutes=30)
# Saves of a run's Pod that may fail before the run is left for an operator (``cleanup.state: blocked``).
MAX_SAVE_ATTEMPTS = 5
# An execution still unknown, starting or running this long after it started is failed (its work is
# saved first). Curated templates finish within hours; each cell is bounded by its own timeout.
HEADLESS_RUN_DEADLINE = timedelta(hours=24)


def _now() -> datetime:
    return datetime.now(timezone.utc)


class NotebookExecutionService:
    """Launch and finalize a headless run of a curated template notebook."""

    @staticmethod
    async def execute_template(
        session: AsyncSession,
        *,
        org_id: int,
        user_id: int,
        template_id: int,
        parameters: dict | None = None,
        input_file_ids: list[int] | None = None,
        resource_profile: str = "medium",
        experiment_id: int | None = None,
        project_id: int | None = None,
        on_reserved=None,
    ) -> ComputeSession:
        """Launch a curated template headless.

        The session (with its intended workload: the adapter names the Pod after the numeric session
        ID) and the caller's link (``on_reserved``, awaited with the session before the commit) are
        committed before the provider is called, so a restart or a lost reply never starts a duplicate.
        """
        template = await TemplateNotebookService.get_template(session, org_id, template_id)
        if not template:
            raise NotFoundError(f"Template {template_id} not found")
        # Trust boundary (C2 grill): only curated, platform-owned templates run headless,
        # because the pod executes as the notebook_runner service account.
        if not template.is_builtin:
            raise ValidationError("Headless execution is restricted to curated platform templates")

        allowed, message = await QuotaService.check_quota(session, user_id, estimated_hours=1.0, isolate_denial=True)
        if not allowed:
            raise ConflictError(f"Quota exceeded: {message}")

        cpu_cores, memory_gb = NotebookService.get_resource_profile(resource_profile)

        cs = ComputeSession(
            user_id=user_id,
            organization_id=org_id,
            session_type=HEADLESS_SESSION_TYPE,
            experiment_id=experiment_id,
            project_id=project_id,
            resource_profile=resource_profile,
            cpu_cores=cpu_cores,
            memory_gb=memory_gb,
            requested_disk_gb=100,
            status="pending",
            started_at=_now(),
        )
        session.add(cs)
        await session.flush()

        # Inject parameters into the template's `parameters`-tagged cell (reuse the
        # interactive clone path's injection so both surfaces behave identically).
        content = await TemplateNotebookService.get_template_content(org_id, template)
        notebook_json = json.loads(content)
        params = dict(template.parameters_json or {})
        params.update(parameters or {})
        notebook_json = TemplateNotebookService._inject_parameters(notebook_json, params)

        spec: dict = {
            "session_type": HEADLESS_SESSION_TYPE,
            "resource_profile": resource_profile,
            "cpu_cores": cpu_cores,
            "memory_gb": memory_gb,
            "experiment_id": experiment_id,
            "project_id": project_id,
            "user_id": user_id,
            "session_id": cs.id,
            # The session's organization, so the readiness poller can scope its update to it.
            "organization_id": cs.organization_id,
            "notebook_json": notebook_json,
            "notebook_name": template.notebook_path.split("/")[-1],
            "parameters": params,
        }

        config_map = await PlatformConfigService.get_many(session, ["working_bucket_name", "notebook_runner_sa_email"])
        bucket_name = (config_map.get("working_bucket_name") or "").strip()
        if bucket_name and bucket_name != "null":
            spec["working_bucket"] = bucket_name
        sa_email = (config_map.get("notebook_runner_sa_email") or "").strip()
        if sa_email and sa_email != "null":
            spec["notebook_runner_sa_email"] = sa_email
        # Run on the built notebook image (the same default the interactive launch resolves). Without
        # it the adapter falls back to a bare "bioaf-scrna:latest" that the cluster cannot pull.
        from app.services.notebook_image_service import scientific_image

        image = await scientific_image(session)
        if image:
            spec["image"] = image

        if input_file_ids:
            from app.models.file import File

            file_results = await session.execute(select(File).where(File.id.in_(input_file_ids)))
            found_files = {f.id: f for f in file_results.scalars().all()}
            name_cache = await _resolve_input_file_context(session, found_files)
            input_files_spec: list[dict] = []
            for fid in input_file_ids:
                f = found_files.get(fid)
                if not f or f.organization_id != org_id:
                    raise ValidationError(f"File {fid} not found or not accessible")
                input_files_spec.append(
                    {
                        "file_id": f.id,
                        "gcs_uri": f.storage_uri,
                        "relative_path": _build_relative_path(f, name_cache),
                    }
                )
            spec["input_files"] = input_files_spec

        adapter = get_notebook_adapter()
        from app.services.notebook_lifecycle import LATE_LAUNCH_WINDOW

        lifecycle: dict = {
            "reserved_at": _now().isoformat(),
            "launch": "pending",
            "instance_lookup": True,
            "late_launch_until": (_now() + LATE_LAUNCH_WINDOW).isoformat(),
        }
        if input_file_ids:
            # Remembered with the reservation, so an adopted run (whose launch reply was lost) still links
            # its inputs when its Pod is found.
            lifecycle["input_file_ids"] = [int(fid) for fid in input_file_ids]
        instance = await _cluster_instance(adapter)
        if instance:
            # The run is bound to this cluster instance: cleanup never acts through a replacement.
            lifecycle["cluster_instance"] = instance
            spec["cluster_instance"] = instance
        cs.provider_metadata = {"lifecycle": lifecycle}
        if on_reserved is not None:
            await on_reserved(cs)
        await session.commit()

        try:
            result = await adapter.launch_session(spec)
            await _record_launch_reply(session, cs, result)
            await _link_inputs(session, cs)
        except (ConflictError, NotFoundError, ValidationError) as e:
            # The reservation is committed, so the refusal is recorded on it before it propagates; only while
            # the run is still the pending reservation (another worker may have adopted, finished or stopped it).
            await _transition(session, cs, "failed", expect=("pending",), failure_message=str(e))
            await session.commit()
            raise
        except Exception as e:
            from app.adapters.failure_classification import classify_gce_vm_failure

            reason, msg = classify_gce_vm_failure(str(e))
            logger.error("Headless notebook launch failed for session %s: %s", cs.id, e)
            # Failed at once with the classified launch reason, as before. The reply may have been lost
            # after the Pod was created (or the create may still land): nothing is deleted here. The run
            # keeps a late-launch watch for the start window; the periodic pass looks for its own Pod and,
            # if one appears, saves it (never registered: the run failed) and releases it.
            # One guarded transition, only while the run is still the pending reservation: a worker that
            # adopted its Pod (recording its UID), finished or stopped it meanwhile stands. The launch window
            # stays open (from the reservation): its own Pod may still appear and is adopted then.
            await _transition(
                session,
                cs,
                "failed",
                expect=("pending",),
                failure_reason=reason,
                failure_message=msg,
                lifecycle={
                    "launch": "unknown",
                    "launch_error": {"reason": reason, "message": msg},
                    "cleanup": {"state": "pending", "save_outputs": True, "updated_at": _now().isoformat()},
                },
            )

        await session.flush()
        await log_action(
            session,
            user_id=user_id,
            entity_type="notebook_session",
            entity_id=cs.id,
            action="execute_template",
            details={"template_id": template_id, "status": cs.status},
        )
        return cs

    @staticmethod
    async def poll_execution(session: AsyncSession, cs: ComputeSession) -> ComputeSession:
        """Advance a headless run by reading adapter pod state.

        RUNNING/STARTING/UNKNOWN stay running until ``HEADLESS_RUN_DEADLINE``; a launch whose outcome
        was never recorded fails after ``HEADLESS_START_DEADLINE``. ERROR -> failed. Terminal success
        (the notebook container exited 0, surfaced as STOPPED) -> save, register outputs, completed.
        Every terminal path saves what it can and releases the run's Pod, sidecar included.
        """
        if cs.status in ("completed", "failed", "stopped"):
            return cs
        # One observer at a time (the driver's poll and the periodic worker): another holding the run
        # is already advancing it; this call leaves it to that one. Held until the caller commits.
        held = await session.scalar(
            select(ComputeSession.id).where(ComputeSession.id == cs.id).with_for_update(skip_locked=True)
        )
        if held is None:
            return cs
        # Decided from the locked row, never from a copy read before the lock (a stale worker would
        # otherwise fail or terminate a run another worker already completed).
        await session.refresh(cs)
        if cs.status in ("completed", "failed", "stopped"):
            return cs

        pending_outputs = _lifecycle(cs).get("outputs_pending")
        if isinstance(pending_outputs, dict):
            # The results were saved and the Pod may be gone: finish registration and the move from the
            # record, never from the Pod (whose absence would otherwise read as lost work).
            files = list(pending_outputs.get("files") or [])
            if await NotebookExecutionService._finish_outputs(
                session, cs, files, pending_outputs.get("working_bucket") or ""
            ):
                await _transition(session, cs, "completed")
            if (_lifecycle(cs).get("cleanup") or {}).get("state") != "complete":
                # The save was confirmed, but the release may never have run (a crash between recording
                # the files and deleting the Pod): release now, without saving again.
                await NotebookExecutionService._terminate(session, cs, ran=False)
            return cs

        now = _now()
        started = cs.started_at or now
        adapter = get_notebook_adapter()
        if cs.status == "pending" and not cs.compute_job_ref:
            if now - started < HEADLESS_START_DEADLINE:
                return cs
            # The launch outcome was never recorded (a crash after the Pod was created, or before).
            status = await NotebookExecutionService._resolve_unrecorded_launch(session, cs, adapter, final=True)
            if status is None:
                return cs
        else:
            status = await _status(adapter, cs)
        state = status.status
        if state in (ServiceState.RUNNING, ServiceState.STARTING, ServiceState.UNKNOWN):
            if now - started >= HEADLESS_RUN_DEADLINE:
                await NotebookExecutionService._fail(
                    session, cs, "the notebook execution did not finish within its time limit", ran=True
                )
                return cs
            await _transition(session, cs, "running")
            return cs
        if state == ServiceState.ERROR:
            message = status.failure_message or "notebook execution failed"
            await NotebookExecutionService._fail(session, cs, message, ran=True)
            return cs

        await NotebookExecutionService._finalize_success(session, cs)
        return cs

    @staticmethod
    async def _resolve_unrecorded_launch(session: AsyncSession, cs: ComputeSession, adapter, *, final: bool):
        """A launch whose outcome is unknown: look for the run's own Pod before concluding anything.

        An existing Pod that is provably this run's is adopted (``launch: adopted``, running) and its status
        returned for the caller to act on; its results are then saved like any other ending. Only a confirmed
        absence fails the run, and nothing is deleted then (nothing exists). An unreadable or foreign answer
        deletes nothing and returns None: the run stays pending, and fails at the run deadline (``final``)
        through the verified save-and-release path.
        """
        status = await _status(adapter, cs)
        pod_state, adopted, adopted_uid = status.pod_state, status.pod_name, status.pod_uid
        if pod_state == "absent":
            from app.services.notebook_lifecycle import late_launch_open

            failure = _lifecycle(cs).get("launch_error") or {}
            message = failure.get("message") or (
                "the notebook execution did not start (its launch outcome was never recorded)"
            )
            if not await _transition(
                session,
                cs,
                "failed",
                expect=("pending",),
                failure_reason=failure.get("reason") or cs.failure_reason,
                failure_message=message,
            ):
                return None
            if late_launch_open(_lifecycle(cs)):
                # Its launch window is still open: the late-launch watch keeps looking for its Pod.
                await _cleanup(session, cs, "pending", save_outputs=True)
            else:
                await _cleanup(session, cs, "complete", save_outputs=False)
            return None
        # Only a verified read of the run's own Pod (``owned``, with its name and UID) supplies identity.
        if pod_state != "owned" or status.status == ServiceState.UNKNOWN or not adopted or not adopted_uid:
            started = cs.started_at or _now()
            if final and _now() - started >= HEADLESS_RUN_DEADLINE:
                await NotebookExecutionService._fail(
                    session, cs, "the notebook execution's Pod could not be confirmed", ran=True
                )
            return None
        # The shared adoption (name, UID and input links, once), committed before anything acts on it.
        bound = await _adopt_and_hold(session, cs, adapter, launch="adopted")
        if bound is None or not bound.pod_uid or not cs.compute_job_ref:
            return None
        if not await _transition(session, cs, "running", expect=("pending",)):
            return None
        return await _status(adapter, cs)  # read again through the recorded identity

    @staticmethod
    async def _watch_late_launch(session: AsyncSession, cs: ComputeSession, adapter) -> None:
        """A failed launch whose reply was lost: watch for its own Pod until its cleanup completes.

        Each pass reads the run's Pod through the shared identity rule (its recorded instance; adopted by
        its labels only while the launch window is open). Absent: nothing until the window passes, then the
        watch closes. Present but its notebook not yet started: left alone until it starts or the run
        deadline. Then it is saved (never registered: the run failed) and released; it is never released
        unsaved, a save already confirmed (committed) is never repeated, and failing saves are bounded.
        Anything unverifiable deletes nothing and is left ``blocked`` at the run deadline.
        """
        lifecycle = _lifecycle(cs)
        until = _parse(lifecycle.get("late_launch_until"))
        past_deadline = _now() - (cs.started_at or _now()) >= HEADLESS_RUN_DEADLINE
        status = await _status(adapter, cs)
        pod_state, name, uid = status.pod_state, status.pod_name, status.pod_uid
        if pod_state == "absent":
            if until is None or _now() >= until:
                await _cleanup(session, cs, "complete", save_outputs=False)
            return
        verifiable = pod_state == "owned" and bool(name) and bool(uid or lifecycle.get("pod_uid"))
        if not verifiable or status.status == ServiceState.UNKNOWN:
            if past_deadline:
                await _block(session, cs, "a late Pod could not be verified as this run's; review it")
            return
        if not cs.compute_job_ref or not lifecycle.get("pod_uid"):
            # The shared adoption (its launch stays ``unknown``: it still failed to launch), committed first.
            bound = await _adopt_and_hold(session, cs, adapter)
            if bound is None or not bound.pod_uid:
                return
        if status.status == ServiceState.STARTING and not past_deadline:
            return  # its notebook has not started: nothing to save yet, and nothing is deleted
        # Never released unsaved: a save is attempted unless one was already confirmed (the committed
        # record, ``cleanup.save_outputs: false``, which survives a crash or a lost release reply). A Pod
        # that never started fails its save; those attempts are bounded, then it is left for an operator.
        owed = (_lifecycle(cs).get("cleanup") or {}).get("save_outputs") is not False
        await NotebookExecutionService._terminate(session, cs, ran=owed, register=False)

    @staticmethod
    def failed_to_launch(cs: ComputeSession) -> bool:
        """Whether a failed run failed before it ran (its launch was refused, lost or never recorded)."""
        lifecycle = (getattr(cs, "provider_metadata", None) or {}).get("lifecycle") or {}
        return (
            getattr(cs, "status", None) == "failed"
            and lifecycle.get("launch") in ("pending", "unknown")
            and (not getattr(cs, "compute_job_ref", None) or bool(lifecycle.get("late_launch_until")))
        )

    @staticmethod
    async def stop_idle(session: AsyncSession, cs: ComputeSession) -> bool:
        """Stop a headless run that hit the idle timeout: save, register and release under its identity.

        The run's own path (organization, cluster instance and Pod UID; the saved-files inventory before
        the release), never the interactive stop. Registration that cannot finish now is finished later
        from the record by ``reconcile_pending``.
        """
        # The run's own row lock, as the poll takes it, and the decision from the locked row: a run another
        # worker already finished is left as it is.
        held = await session.scalar(
            select(ComputeSession.id).where(ComputeSession.id == cs.id).with_for_update(skip_locked=True)
        )
        if held is None:
            return False
        await session.refresh(cs)
        if not await _transition(session, cs, "stopped"):
            return False
        result = await NotebookExecutionService._terminate(session, cs, ran=True)
        if not NotebookExecutionService._results_saved(result):
            return True
        files = [
            {"filename": o.filename, "gcs_uri": o.storage_uri, "size_bytes": o.size_bytes} for o in result.output_files
        ]
        if result.output_prefix:
            cs.gcs_output_prefix = result.output_prefix
        if files:
            from app.services.notebook_service import NotebookService

            await NotebookService.finish_outputs(
                session, cs, files, working_bucket=await NotebookExecutionService._working_bucket(session)
            )
        return True

    @staticmethod
    async def _fail(session: AsyncSession, cs: ComputeSession, message: str, *, ran: bool) -> None:
        """Mark the run failed, save what it produced (never registered) and release its Pod. Only a run still
        pending or running: one another worker finished or stopped is left as it is."""
        if not await _transition(session, cs, "failed", failure_message=message):
            return
        # A failed run's files are saved but never registered: no inventory is recorded for them.
        await NotebookExecutionService._terminate(session, cs, ran=ran, register=False)

    @staticmethod
    async def _working_bucket(session: AsyncSession) -> str:
        value = await PlatformConfigService.get(session, "working_bucket_name")
        text_value = (value or "").strip() if value is not None else ""
        return "" if text_value in ("", "null") else text_value

    @staticmethod
    async def _terminate(session: AsyncSession, cs: ComputeSession, *, ran: bool, register: bool = True):
        """Save (when it ran) and release this run's Pod, addressed by its numeric session ID.

        The adapter verifies the Pod is this run's (its labels, organization included) before any exec or
        delete. A headless run never writes the interactive home (no home prefix is passed). Only a
        positive ``saved`` counts as saved; release is tracked on its own. Anything unconfirmed stays
        pending for ``reconcile_pending``. Returns the result, or None when the call failed.
        """
        adapter = get_notebook_adapter()
        cleanup_state = (_lifecycle(cs).get("cleanup") or {}).get("state")
        if cleanup_state == "blocked":
            # Left for an operator: nothing acts on it automatically again.
            return None
        state, bound, why = await _bind(adapter, cs)
        if state != "ok":
            await _block(session, cs, why, owes_save=ran)
            return None
        if adapter.manages_workloads is True and not bound.strict:
            # Inside an open launch window: revalidated through the shared adoption before any command.
            bound = await _adopt_and_hold(session, cs, adapter)
            if bound is None or not bound.pod_uid:
                # Pending; an owed save stays owed (the shared cleanup write keeps it).
                await _cleanup(session, cs, "pending", save_outputs=True if ran else None)
                return None
        claim = None
        if adapter.manages_workloads is True:
            from app.services.notebook_lifecycle import claim_release, claim_save

            # The shared claim, committed before any command or delete: one save or release at a time, and
            # an owed save recorded (a crash mid-save leaves it to every worker). Held by another: nothing now.
            claim = await claim_save(session, cs) if ran else await claim_release(session, cs)
            if claim is None:
                return None
        try:
            return await NotebookExecutionService._terminate_bound(
                session, cs, adapter, bound, ran=ran, register=register, claim=claim
            )
        finally:
            if claim is not None:
                from app.services.notebook_lifecycle import release_save_claim

                await release_save_claim(session, cs, claim)

    @staticmethod
    async def _terminate_bound(
        session: AsyncSession, cs: ComputeSession, adapter, bound, *, ran: bool, register: bool, claim: str | None
    ):
        """``_terminate`` once the run's identity is bound and claimed: the same claimed save and release as
        interactive Stop (``notebook_lifecycle``): the confirmed save through ``record_confirmed_save``, deletes
        only while the claim holds, every outcome recorded only under the claim."""
        from app.services.notebook_lifecycle import ANY_POD, confirm_release_for, record_confirmed_save

        working_bucket = await NotebookExecutionService._working_bucket(session)
        attempts = int(((_lifecycle(cs).get("cleanup") or {}).get("save_attempts")) or 0)
        pod_uid = bound.pod_uid if adapter.manages_workloads is True else ANY_POD
        confirmed: list[bool] = []

        def owes_none() -> bool:
            # A release that owes no save, or one after this worker's confirmed save: a save owed again stops it.
            return claim is not None and (not ran or bool(confirmed))

        async def record_saved(files: list[dict]) -> None:
            # The shared confirmed-save record (results that are registered keep their inventory).
            await record_confirmed_save(
                session, cs, files, claim=claim, working_bucket=working_bucket, register=register, pod_uid=pod_uid
            )
            confirmed.append(True)

        checks: dict = {}
        if claim is not None:
            checks["confirm_release"] = confirm_release_for(
                session, cs, claim=claim, owes_none=owes_none, pod_uid=pod_uid
            )
        try:
            result = await adapter.terminate_session(
                str(cs.id),
                pod_name=cs.compute_job_ref or "",
                namespace=cs.provider_namespace or "bioaf-notebooks",
                gcs_home_prefix="",
                working_bucket=working_bucket,
                session_type=HEADLESS_SESSION_TYPE,
                user_id=cs.user_id,
                organization_id=cs.organization_id,
                cluster_instance=_lifecycle(cs).get("cluster_instance"),
                pod_uid=_lifecycle(cs).get("pod_uid"),
                ran=ran,
                # The bound identity (recorded instance and UIDs; strict outside a late-launch window).
                **({"workload": bound} if adapter.manages_workloads is True else {}),
                **{"before_release": record_saved if ran else None, **checks},
            )
        except Exception as exc:
            logger.warning("Headless session %s was not released now (error_type=%s)", cs.id, type(exc).__name__)
            guard = {"claim": claim, "owes_none": owes_none()}
            # A save whose files were recorded is confirmed: the retry only releases (never a second save
            # whose newer bytes would sit beside the recorded ones).
            if ran and not confirmed:
                await _save_not_confirmed(session, cs, attempts, **guard)
            else:
                await _cleanup(session, cs, "pending", save_outputs=False, **guard)
            return None
        guard = {"claim": claim, "owes_none": owes_none()}
        if ran and not result.saved and not result.pod_gone_before_save:
            # Still owed (bounded: after MAX_SAVE_ATTEMPTS the run is left for an operator).
            await _save_not_confirmed(session, cs, attempts, **guard)
            return result
        # The shared release record: complete only once everything is gone and no launch window is open,
        # blocked when something under its names is not its own, a confirmed save cleared, lost work kept.
        from app.services.notebook_service import record_release

        if result.release is None:
            applied = await _cleanup(session, cs, "pending", save_outputs=False if result.saved else None, **guard)
        else:
            applied = await record_release(
                session, cs, result, pod_uid=None if pod_uid is ANY_POD else pod_uid, **guard
            )
        if not applied:
            # Displaced after acting: the current claimant decides; nothing here counts as saved.
            return result.model_copy(update={"saved": False})
        if result.pod_gone_before_save:
            # The Pod, the only copy of its unsaved results, is gone: nothing more can be saved.
            await _cleanup(
                session,
                cs,
                None,
                save_outputs=False,
                work_lost="the pod was gone before its results were saved",
                **guard,
            )
        return result

    @staticmethod
    async def _finish_outputs(
        session: AsyncSession, cs: ComputeSession, files: list[dict], working_bucket: str
    ) -> bool:
        """Register and move the run's saved results through the same owner as interactive Stop."""
        from app.services.notebook_service import NotebookService

        done = await NotebookService.finish_outputs(session, cs, files, working_bucket=working_bucket)
        if not done:
            await _transition(session, cs, "running")
        return done

    @staticmethod
    def _results_saved(result) -> bool:
        return result is not None and result.saved and not result.pod_gone_before_save

    @staticmethod
    async def reconcile_pending(session_factory, *, limit: int = 20) -> int:
        """Settle finished headless runs whose save or release is still owed (the periodic pass).

        The driver stops polling a run once it degrades or completes, so this pass, not the caller,
        finishes the cleanup. Returns how many runs it settled.
        """
        from sqlalchemy import and_, func, or_

        from sqlalchemy import text

        state = func.jsonb_extract_path_text(ComputeSession.provider_metadata, "lifecycle", "cleanup", "state")
        observed = func.jsonb_extract_path_text(ComputeSession.provider_metadata, "lifecycle", "observed_at")
        async with session_factory() as db:
            ids = (
                (
                    await db.execute(
                        select(ComputeSession.id)
                        .where(
                            ComputeSession.session_type == HEADLESS_SESSION_TYPE,
                            # Every unfinished run is observed here, whether or not its caller still
                            # polls (or ever recorded an obligation); finished ones only while cleanup
                            # is owed.
                            or_(
                                ComputeSession.status.in_(("pending", "running")),
                                and_(
                                    ComputeSession.status.in_(("failed", "completed", "stopped")),
                                    or_(
                                        state == "pending",
                                        func.jsonb_typeof(
                                            ComputeSession.provider_metadata["lifecycle"]["outputs_pending"]
                                        )
                                        == "object",
                                    ),
                                ),
                            ),
                        )
                        # Least recently observed first, so long-running runs never crowd out later ones.
                        .order_by(observed.asc().nulls_first(), ComputeSession.id)
                        .limit(limit)
                    )
                )
                .scalars()
                .all()
            )
            if ids:
                # Recorded before observing, so a run that errors still moves to the back of the queue. A
                # run another worker holds is skipped here (never waited on); it is being observed.
                await db.execute(
                    text(
                        "UPDATE compute_sessions SET provider_metadata = COALESCE(provider_metadata, '{}'::jsonb) "
                        "|| jsonb_build_object('lifecycle', COALESCE(provider_metadata -> 'lifecycle', '{}'::jsonb) "
                        "|| jsonb_build_object('observed_at', CAST(:now AS text))) WHERE id IN ("
                        "SELECT id FROM compute_sessions WHERE id = ANY(:ids) FOR UPDATE SKIP LOCKED)"
                    ),
                    {"now": _now().isoformat(), "ids": list(ids)},
                )
                await db.commit()
        settled = 0
        for session_id in ids:
            try:
                async with session_factory() as db:
                    cs = await db.get(ComputeSession, session_id)
                    if cs is None:
                        continue
                    if cs.status in ("pending", "running"):
                        # Same path as the caller's poll: observe, then finalize or fail.
                        await NotebookExecutionService.poll_execution(db, cs)
                    else:
                        held = await db.scalar(
                            select(ComputeSession.id)
                            .where(ComputeSession.id == cs.id)
                            .with_for_update(skip_locked=True)
                        )
                        if held is None:
                            continue  # another worker is settling it
                        # Decided from the locked row: a copy read before the lock may predate another
                        # worker's settlement (its confirmed inventory, its release).
                        await db.refresh(cs)
                        if cs.status not in ("failed", "completed", "stopped"):
                            continue
                        if _lifecycle(cs).get("late_launch_until") and (_lifecycle(cs).get("cleanup") or {}).get(
                            "state"
                        ) not in ("complete", "blocked"):
                            await NotebookExecutionService._watch_late_launch(db, cs, get_notebook_adapter())
                            await db.commit()
                            continue
                        pending_outputs = _lifecycle(cs).get("outputs_pending")
                        if isinstance(pending_outputs, dict) and cs.status != "failed":
                            # A finished run's confirmed results not yet registered or moved (an idle stop):
                            # finished from the record; the run's status stands. A failed run's files are
                            # never registered.
                            from app.services.notebook_service import NotebookService

                            await NotebookService.finish_outputs(
                                db,
                                cs,
                                list(pending_outputs.get("files") or []),
                                working_bucket=pending_outputs.get("working_bucket") or "",
                            )
                        cleanup = _lifecycle(cs).get("cleanup") or {}
                        if cleanup.get("state") != "complete":
                            # Owed, or never recorded (a crash before any record): release, saving first
                            # only when a save is still owed.
                            await NotebookExecutionService._terminate(
                                db, cs, ran=cleanup.get("save_outputs") is True, register=cs.status != "failed"
                            )
                    await db.commit()
                    if cs.status in ("completed", "failed") and (_lifecycle(cs).get("cleanup") or {}).get("state") in (
                        "complete",
                        None,
                    ):
                        settled += 1
            except Exception:
                logger.exception("Settling headless session %s failed", session_id)
        return settled

    @staticmethod
    async def _finalize_success(session: AsyncSession, cs: ComputeSession) -> None:

        working_bucket = await NotebookExecutionService._working_bucket(session)
        terminate_result = await NotebookExecutionService._terminate(session, cs, ran=True)
        if terminate_result is not None and terminate_result.pod_gone_before_save:
            # Finished, but its results went with the Pod: a failure, so the caller's fallback applies.
            await _transition(
                session,
                cs,
                "failed",
                failure_message="the notebook finished but its results were lost before they were saved",
            )
            return
        if not NotebookExecutionService._results_saved(terminate_result):
            if (_lifecycle(cs).get("cleanup") or {}).get("state") == "blocked":
                # Its saves kept failing (or its identity is unproven): left for an operator with its Pod, and
                # the run fails so its caller's fallback applies; nothing retries it automatically.
                await _transition(
                    session, cs, "failed", failure_message="the notebook finished but its results could not be saved"
                )
                return
            # The results are not confirmed saved: the Pod is kept and the run stays running for a retry.
            await _transition(session, cs, "running")
            return

        output_files = [
            {"filename": o.filename, "gcs_uri": o.storage_uri, "size_bytes": o.size_bytes}
            for o in terminate_result.output_files
        ]
        if terminate_result.output_prefix:
            cs.gcs_output_prefix = terminate_result.output_prefix
        if output_files and not await NotebookExecutionService._finish_outputs(
            session, cs, output_files, working_bucket
        ):
            return  # registered and moved later from the record (still running until then)

        await _transition(session, cs, "completed")


_TERMINAL = frozenset({"completed", "failed", "stopped"})


async def _transition(
    session: AsyncSession,
    cs: ComputeSession,
    status: str,
    *,
    expect: tuple[str, ...] = ("pending", "running"),
    failure_reason: str | None = None,
    failure_message: str | None = None,
    lifecycle: dict | None = None,
) -> bool:
    """Every status change of a headless run: one conditional statement (``transition_in``) that applies only
    while the stored run is still in ``expect`` under the same workload reference. Its work commits (claims,
    adoptions, confirmed saves), which releases the run's row lock, so a decision taken earlier is checked
    against the stored row here: a run another worker completed, failed or stopped stands, and a stale
    worker changes nothing. The row is reloaded after. True if it applied."""
    from app.adapters.session_status import transition_in

    fields: dict = {}
    if failure_message is not None:
        fields = {"failure_reason": failure_reason or cs.failure_reason, "failure_message": failure_message}
    await session.flush()
    applied = await transition_in(
        session,
        organization_id=cs.organization_id,
        session_id=cs.id,
        expected_statuses=expect,
        expected_job_ref=cs.compute_job_ref,
        status=status,
        stopped_at=_now() if status in _TERMINAL else None,
        lifecycle=lifecycle,
        **fields,
    )
    await session.refresh(cs)
    if not applied:
        logger.info("Headless session %s is %s now; not moved to %s", cs.id, cs.status, status)
    return applied


async def _bind(adapter, cs: ComputeSession):
    """The shared cluster identity rule (``notebook_lifecycle.bind_identity``) for this run."""
    from app.services.notebook_lifecycle import bind_identity

    return await bind_identity(adapter, _lifecycle(cs), _workload(cs))


async def _block(session: AsyncSession, cs: ComputeSession, detail: str, *, owes_save: bool = False) -> None:
    """Left for an operator (or the upgrade identity step); an owed save stays owed for whatever unblocks it."""
    await _cleanup(session, cs, "blocked", save_outputs=True if owes_save else None, detail=detail)


async def _save_not_confirmed(
    session: AsyncSession, cs: ComputeSession, attempts: int, *, claim: str | None = None, owes_none: bool = False
) -> bool:
    """The save is still owed; after ``MAX_SAVE_ATTEMPTS`` the run is left for an operator."""
    attempts += 1
    extra = {"save_attempts": attempts}
    if attempts >= MAX_SAVE_ATTEMPTS:
        extra["detail"] = f"its results could not be saved after {attempts} attempts; review the Pod"
    state = "blocked" if attempts >= MAX_SAVE_ATTEMPTS else "pending"
    return await _cleanup(session, cs, state, save_outputs=True, claim=claim, owes_none=owes_none, **extra)


async def _cleanup(
    session: AsyncSession,
    cs: ComputeSession,
    state: str | None,
    *,
    save_outputs,
    claim: str | None = None,
    owes_none: bool = False,
    **extra,
) -> bool:
    """The run's cleanup record through the shared write (``notebook_lifecycle.record_cleanup``): conditional on
    its workload reference (and, under a claim, on that claim), and an owed save is kept unless
    ``save_outputs`` is False (a confirmed save). ``state`` None keeps the stored state (with the other
    recorded fields) and adds ``extra``. True if it applied."""
    from app.services.notebook_lifecycle import record_cleanup

    record = dict((_lifecycle(cs).get("cleanup") or {})) if state is None else {"state": state}
    if save_outputs is not None:
        record["save_outputs"] = save_outputs
    record.update(extra)
    return await record_cleanup(session, cs, record, claim=claim, owes_none=owes_none)


def _parse(value):
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None


async def _record_launch_reply(session: AsyncSession, cs: ComputeSession, result) -> None:
    """The launch reply, in one conditional statement on the current row (another worker may have adopted the
    run's Pod, or stopped it, while the create was in flight).

    It applies only under the same or no workload reference. It fills what is missing (name, namespace, home,
    the instance and Pod UID: an adopted UID is never replaced), closes the launch window (the outcome is
    known) and moves the run out of ``pending`` only if it is still pending: a Stop meanwhile stands, with its
    owed save. A reply for another workload than the one recorded changes nothing.
    """
    import json

    from sqlalchemy import text

    status = "failed" if result.status == ServiceState.ERROR else "running"
    names = {k: v for k, v in {"pod_name": result.pod_name, "namespace": result.namespace}.items() if v is not None}
    fill = {k: v for k, v in {"cluster_instance": result.cluster_instance, "pod_uid": result.pod_uid}.items() if v}
    lifecycle = "COALESCE(provider_metadata -> 'lifecycle', '{}'::jsonb)"
    params: dict = {
        "id": cs.id,
        "org": cs.organization_id,
        "name": result.pod_name,
        "ns": result.namespace,
        "home": result.home_prefix,
        "status": status,
        "names": json.dumps(names),
    }
    for key in sorted(fill):
        lifecycle = (
            f"({lifecycle}) || (CASE WHEN provider_metadata #>> '{{lifecycle,{key}}}' IS NULL "
            f"THEN jsonb_build_object('{key}', CAST(:fill_{key} AS text)) ELSE '{{}}'::jsonb END)"
        )
        params[f"fill_{key}"] = fill[key]
    await session.flush()
    applied = await session.execute(
        text(
            "UPDATE compute_sessions SET "
            "compute_job_ref = COALESCE(compute_job_ref, CAST(:name AS text)), "
            "k8s_pod_name = COALESCE(k8s_pod_name, CAST(:name AS text)), "
            "k8s_namespace = COALESCE(k8s_namespace, CAST(:ns AS text)), "
            "gcs_home_prefix = COALESCE(gcs_home_prefix, CAST(:home AS text)), "
            "status = CASE WHEN status = 'pending' THEN CAST(:status AS text) ELSE status END, "
            "provider_metadata = CAST(:names AS jsonb) || COALESCE(provider_metadata, '{}'::jsonb) "
            f"|| jsonb_build_object('lifecycle', ({lifecycle}) || jsonb_build_object('late_launch_until', NULL) "
            "|| CASE WHEN status = 'pending' THEN '{\"launch\": \"accepted\"}'::jsonb ELSE '{}'::jsonb END) "
            "WHERE id = :id AND organization_id = :org "
            "AND (compute_job_ref IS NULL OR compute_job_ref = CAST(:name AS text))"
        ),
        params,
    )
    if not applied.rowcount:
        logger.warning("Headless session %s: its launch reply names another workload than the one recorded", cs.id)
    await session.refresh(cs)


async def _adopt_and_hold(session: AsyncSession, cs: ComputeSession, adapter, *, launch: str | None = None):
    """The run's identity through the shared adoption (``notebook_lifecycle.adopt_in_window``), then the run's
    row lock taken again (the adoption commits). The strict workload, or None: not verifiable now, changed
    meanwhile, or held by another worker. Outside a launch window the bound workload is returned as is."""
    from app.services.notebook_lifecycle import adopt_in_window

    state, bound, _why = await _bind(adapter, cs)
    if state != "ok":
        return None
    if adapter.manages_workloads is not True or bound.strict:
        return bound
    status_before = cs.status
    adopted = await adopt_in_window(
        session, adapter, cs, bound, launch=launch, on_adopted=lambda: _link_inputs(session, cs)
    )
    if adopted is None:
        return None
    held = await session.scalar(
        select(ComputeSession.id).where(ComputeSession.id == cs.id).with_for_update(skip_locked=True)
    )
    if held is None:
        return None
    await session.refresh(cs)
    if cs.status != status_before:
        # The adoption's commit released the run's lock and another worker moved the run on: it stands.
        logger.info(
            "Headless session %s changed (%s -> %s) during adoption; left to it", cs.id, status_before, cs.status
        )
        return None
    return adopted


async def _link_inputs(session: AsyncSession, cs: ComputeSession) -> None:
    """The run's input provenance links (once), from the inputs remembered with its reservation."""
    from app.models.notebook_session_file import NotebookSessionFile

    wanted = [int(f) for f in (_lifecycle(cs).get("input_file_ids") or [])]
    if not wanted:
        return
    have = set(
        (
            await session.execute(
                select(NotebookSessionFile.file_id).where(
                    NotebookSessionFile.session_id == cs.id, NotebookSessionFile.access_type == "input"
                )
            )
        )
        .scalars()
        .all()
    )
    for fid in wanted:
        if fid not in have:
            session.add(NotebookSessionFile(session_id=cs.id, file_id=fid, access_type="input"))
    await session.flush()


async def _status(adapter, cs: ComputeSession):
    """The run's status, read only from its own Pod (its type, labels, organization, UID and cluster).

    A run with no recorded cluster instance is read only once bound by the shared rule; otherwise the
    answer decides nothing (``pod_state``: ``unbound``)."""
    from app.adapters.models import SessionStatus

    state, bound, _why = await _bind(adapter, cs)
    if state != "ok":
        return SessionStatus(session_id=str(cs.id), status=ServiceState.UNKNOWN, pod_state="unbound")
    return await adapter.get_session_status(
        str(cs.id),
        pod_name=cs.compute_job_ref or "",
        namespace=cs.provider_namespace or "bioaf-notebooks",
        session_type=HEADLESS_SESSION_TYPE,
        workload=bound,
    )


def _workload(cs: ComputeSession):
    """The run's identity for the adapter's ownership checks (its labels, organization and recorded Pod UID)."""
    from app.adapters.models import NotebookWorkload

    pod_uid = _lifecycle(cs).get("pod_uid")
    return NotebookWorkload(
        session_id=cs.id,
        user_id=cs.user_id,
        session_type=HEADLESS_SESSION_TYPE,
        namespace=cs.provider_namespace or "bioaf-notebooks",
        pod_name=cs.compute_job_ref or "",
        service_name="",
        organization_id=cs.organization_id,
        pod_uid=pod_uid if isinstance(pod_uid, str) else None,
        cluster_instance=_lifecycle(cs).get("cluster_instance"),
    )


def _lifecycle(cs: ComputeSession) -> dict:
    return dict((cs.provider_metadata or {}).get("lifecycle") or {})


async def _cluster_instance(adapter) -> str | None:
    """The cluster instance the adapter's client targets (``NotebookProvider.workload_cluster_instance``)."""
    try:
        value = await adapter.workload_cluster_instance()
    except Exception:
        return None
    return value if isinstance(value, str) else None
