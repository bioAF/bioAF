"""Phase 17 Terraform Executor Service.

Provides real-world Terraform plan, apply, and bootstrap operations with:
- Per-cloud deploy mechanics behind the TerraformCloud seam (modules dir, tfvars,
  remote-state backend config, provider credentials) - GCP or AWS
- Real-time progress streaming via async generators
- Concurrency lock with stale run recovery
- Foundation bootstrap that creates the remote-state bucket

The run lifecycle (run records, plan/apply, progress, recovery) is identical on
every cloud; the cloud-divergent bits are resolved once per operation via
``_resolve_cloud_and_config`` and delegated to ``app.services.terraform_cloud``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
import subprocess
import tempfile
from contextlib import aclosing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, AsyncGenerator, cast

import anyio
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.exceptions import ConflictError, NotFoundError, StateError, ValidationError
from app.models.component import TerraformRun
from app.services.activity_feed_service import ActivityFeedService
from app.services.audit_service import log_action
from app.services.deployment_outputs import identifier_value
from app.services.event_bus import event_bus
from app.services.event_types import TERRAFORM_APPLY_FAILURE
from app.services import terraform_plan_review
from app.services.plan_parser import TerraformPlanParser
from app.services.terraform_stream import (
    INTERRUPTED_EVENT,
    StreamProgress,
    TerraformProgressEvent,
    diagnostics_message,
    read_exit,
    record_whole,
    stop_process,
    stream_terraform_output,
)
from app.runtime import spawn_event
from app import runtime

if TYPE_CHECKING:
    from app.services.terraform_cloud import TerraformCloud

logger = logging.getLogger("bioaf.terraform_executor")

# Safety ceiling: if a process runs longer than this, mark failed regardless.
# This is a last-resort safeguard, not the primary recovery mechanism.
SAFETY_TIMEOUT_HOURS = 4

# Global asyncio lock - one Terraform operation at a time
_tf_lock = asyncio.Lock()

# In-memory registry of active Terraform processes.
# Maps run_id -> asyncio.subprocess.Process.
# Resets on container restart, which is the desired behavior: any
# "applying" run left in the DB after restart has a dead process.
# An entry outlives its run when Terraform's exit could not be confirmed.
_active_processes: dict[int, asyncio.subprocess.Process] = {}

# Short Terraform commands (init, plan, show, output) that are running, keyed by the infrastructure
# operation that owns them (None outside an operation). A child whose exit could not be confirmed
# stays here, so recovery never acknowledges away a process that may still hold the state lock.
_captured_children: dict[int | None, set[asyncio.subprocess.Process]] = {}

# The plan_json key recording the remote state identity and Terraform binary a plan was made against.
REMOTE_STATE_KEY = "remote_state"

# Recorded on a run, so polling consumers keep their existing "failed" status.
RUN_INTERRUPTED_MESSAGE = "Operation cancelled (client disconnected)"


def live_child_pids(operation_id: int | None, run_ids: list[int]) -> list[int]:
    """PIDs of Terraform processes this container still tracks for an operation or its runs."""
    pids = [p.pid for p in _captured_children.get(operation_id, set()) if p.returncode is None]
    for run_id in run_ids:
        process = _active_processes.get(run_id)
        if process is not None and process.returncode is None:
            pids.append(process.pid)
    return pids


class TerraformExecutor:
    """Execute Terraform operations against real cloud infrastructure (GCP or AWS).

    The per-cloud differences are delegated to the TerraformCloud seam; the executor
    itself is cloud-blind.
    """

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    @staticmethod
    async def run_plan(
        session: AsyncSession,
        user_id: int,
        module_name: str,
        targets: list[str] | None = None,
    ) -> TerraformRun:
        """Run `terraform plan` for the given module and return the run record.

        Steps:
        1. Recover stale runs then check concurrency lock
        2. Create a TerraformRun record
        3. Resolve the cloud + read its deploy config from platform_config
        4. Copy module to a temp working directory
        5. Run `terraform init` and `terraform plan -out=tfplan -json`
        6. Run `terraform show -json tfplan` to get structured plan output
        7. Parse output and update the run record
        """
        runtime.require_admission("deployment")
        await TerraformExecutor._admit(session)
        await TerraformExecutor._require_storage_identity(session, module_name)
        await TerraformExecutor._recover_stale_runs(session)
        await TerraformExecutor._check_no_active_run(session)

        run = TerraformRun(
            triggered_by_user_id=user_id,
            action="plan",
            module_name=module_name,
            status="planning",
        )
        session.add(run)
        await session.flush()
        await TerraformExecutor._join_operation(session, run)

        cloud, config = await TerraformExecutor._resolve_cloud_and_config(session)
        claim_id: int | None = None

        try:
            work_dir = await asyncio.to_thread(TerraformExecutor._prepare_work_dir, module_name, cloud.modules_dir())
            tfvars = cloud.write_tfvars(work_dir, module_name, config)
            run.tfvars_json = tfvars

            claim_id = await TerraformExecutor._claim_lock(cloud, config, module_name, run, "plan")
            env, cleanup = await cloud.build_provider_env(config)
            try:
                receipt = await TerraformExecutor._protect_state(session, cloud, config, module_name)
                await TerraformExecutor._run_init(work_dir, env, config, cloud, module_name=module_name)
                await TerraformExecutor._take_lock(claim_id)
                config = await cloud.prepare_run(
                    session,
                    module_name,
                    config,
                    phase="plan",
                    run_id=run.id,
                    pull_state=TerraformExecutor._state_puller(work_dir, env),
                )
                run.tfvars_json = cloud.write_tfvars(work_dir, module_name, config)
                plan_json = await TerraformExecutor._run_plan_capture(work_dir, env, targets, lock_held=True)
                receipt = await TerraformExecutor._state_used(session, cloud, config, module_name, receipt)
                recorded = cloud.review_plan(module_name, config, plan_json)
                parsed = {
                    **TerraformPlanParser.parse(plan_json),
                    **recorded,
                    terraform_plan_review.REVIEWED_CHANGES_KEY: terraform_plan_review.change_digests(plan_json),
                    REMOTE_STATE_KEY: {"version": receipt.state_version, "binary": receipt.binary_token},
                }
                if module_name == "foundation" and config.get("terraform_initialized") == "true":
                    TerraformExecutor._refuse_foundation_recreation(parsed)

                run.plan_json = parsed
                run.resources_planned = parsed["total"]
                run.status = "awaiting_confirmation"
            finally:
                await cleanup()

        except Exception as exc:
            logger.error("Terraform plan failed: %s", exc)
            run.status = "failed"
            run.error_message = str(exc)
            run.completed_at = datetime.now(timezone.utc)
        finally:
            with anyio.CancelScope(shield=True):
                await TerraformExecutor._release_lock(claim_id, run, exited=TerraformExecutor._children_settled())

        await session.flush()
        await log_action(
            session,
            user_id=user_id,
            entity_type="terraform",
            entity_id=run.id,
            action="plan",
            details={"module_name": module_name, "status": run.status},
        )
        return run

    @staticmethod
    def _saved_plan_apply_args() -> list[str]:
        """Apply exactly the plan file just written and checked (its targets are already in it).

        bioAF holds the state lock for the whole command (``terraform_lock``), so Terraform does not take it.
        """
        return ["terraform", "apply", "-json", "-no-color", "-input=false", "-lock=false", "tfplan"]

    @staticmethod
    async def run_apply(
        session: AsyncSession,
        run_id: int,
        user_id: int,
        targets: list[str] | None = None,
        retryable: Callable[[str], bool] | None = None,
    ) -> AsyncGenerator[TerraformProgressEvent, None]:
        """Apply an approved plan, yielding progress events.

        Yields TerraformProgressEvent objects as Terraform processes each resource.
        Updates resources_completed in the DB as resources complete.

        A failure is recorded and reported either way, and this executor is the only place that alerts
        admins to it. ``retryable`` names failures the caller will run again: one that matches alerts
        nobody, and its ``apply_error`` carries ``extra["will_retry"] = True`` so the caller retries
        exactly those. The caller's last attempt passes no predicate, so a final failure still alerts.

        When `targets` is given, only those resource addresses (and their
        dependencies) are applied (`terraform apply -target=...`). The
        infrastructure-update flow uses this to apply additive resources only,
        never the resources a plan marks for replace/delete.
        """
        await TerraformExecutor._admit(session)
        result = await session.execute(select(TerraformRun).where(TerraformRun.id == run_id))
        run = result.scalar_one_or_none()
        if not run:
            raise NotFoundError(f"Run {run_id} not found")
        if run.status not in ("awaiting_confirmation", "applying"):
            raise StateError(f"Run {run_id} is not awaiting confirmation (status: {run.status})")
        await TerraformExecutor._require_storage_identity(session, run.module_name)
        if (run.module_name or "foundation") == "foundation" and await TerraformExecutor._initialized(session):
            TerraformExecutor._refuse_foundation_recreation(run.plan_json or {})

        # The plan is claimed for this apply in a committed transaction of its own, so no caller's later
        # rollback can make it usable again once Terraform may have acted (every caller, not only the
        # apply route). Released below if Terraform never launched.
        durable_claim = await TerraformExecutor._claim_for_apply(session, run)
        launched = False

        module_name = run.module_name or "foundation"
        progress = StreamProgress(resources_total=run.resources_planned or 0)
        # Set on a real apply failure (non-zero exit or exception), NOT on a
        # client-disconnect cancellation, so the failure notification fires only
        # for genuine deploy failures.
        apply_failed = False
        will_retry = False
        interrupted = False
        failure_message: str | None = None
        process = None
        cleanup = None
        cloud_hooks_ready = False
        claim_id: int | None = None

        async def classify(entry: dict, line: str) -> TerraformProgressEvent | None:
            entry_type = entry.get("type", "")

            if entry_type == "apply_complete" and "hook" in entry:
                addr = entry["hook"].get("resource", {}).get("addr", "")

                # Data source reads emit apply_complete but are not
                # counted in the plan total.  Show them as progress
                # events instead of inflating resources_completed.
                if addr.startswith("data."):
                    return TerraformProgressEvent(
                        event_type="progress",
                        message=f"Read: {addr}",
                        resources_completed=progress.resources_completed,
                        resources_total=progress.resources_total,
                        log_line=line,
                    )

                await TerraformExecutor._record_resource(session, run, progress, addr)
                return TerraformProgressEvent(
                    event_type="resource_complete",
                    resource_address=addr,
                    message=f"Applied: {addr}",
                    resources_completed=progress.resources_completed,
                    resources_total=progress.resources_total,
                    log_line=line,
                )

            if entry_type == "apply_start" and "hook" in entry:
                addr = entry["hook"].get("resource", {}).get("addr", "")
                if addr.startswith("data."):
                    return None
                return TerraformProgressEvent(
                    event_type="progress",
                    resource_address=addr,
                    message=entry.get("@message", f"Creating: {addr}"),
                    resources_completed=progress.resources_completed,
                    resources_total=progress.resources_total,
                    log_line=line,
                )

            if "@message" in entry:
                return TerraformProgressEvent(
                    event_type="progress",
                    message=entry["@message"],
                    resources_completed=progress.resources_completed,
                    resources_total=progress.resources_total,
                    log_line=line,
                )
            return None

        try:
            cloud, config = await TerraformExecutor._resolve_cloud_and_config(session)
            env, cleanup = await cloud.build_provider_env(config)

            # Emit the full resource list from the plan so the frontend can
            # show all resources upfront with "Queued" status.
            if run.plan_json and run.plan_json.get("resources"):
                planned_addrs = [
                    r["address"] for r in run.plan_json["resources"] if not r["address"].startswith("data.")
                ]
                yield TerraformProgressEvent(
                    event_type="planned_resources",
                    message="Resources planned",
                    resources_completed=0,
                    resources_total=progress.resources_total,
                    extra={"addresses": planned_addrs},
                )

            work_dir = await asyncio.to_thread(TerraformExecutor._prepare_work_dir, module_name, cloud.modules_dir())
            planned_tfvars = run.tfvars_json
            tfvars = cloud.write_tfvars(work_dir, module_name, config)
            if not run.tfvars_json:
                run.tfvars_json = tfvars
            claim_id = await TerraformExecutor._claim_lock(cloud, config, module_name, run, "apply")
            receipt = await TerraformExecutor._protect_state(session, cloud, config, module_name)
            TerraformExecutor._require_planned_state(run.plan_json, receipt)
            await TerraformExecutor._run_init(work_dir, env, config, cloud, module_name=module_name)
            await TerraformExecutor._take_lock(claim_id)
            config = await cloud.prepare_run(
                session,
                module_name,
                config,
                phase="apply",
                run_id=run.id,
                pull_state=TerraformExecutor._state_puller(work_dir, env),
            )
            apply_plan_file = await cloud.review_apply(
                module_name,
                config,
                planned_tfvars=planned_tfvars,
                applying_tfvars=cloud.write_tfvars(work_dir, module_name, config),
                reviewed_plan=run.plan_json,
                plan_now=lambda: TerraformExecutor._run_plan_capture(work_dir, env, targets, lock_held=True),
            )
            cloud_hooks_ready = True
            if not apply_plan_file:
                # The cloud made no plan file of its own: plan from the current state into one, and apply
                # it only if every change in it is one the review showed.
                fresh = await TerraformExecutor._run_plan_capture(work_dir, env, targets, lock_held=True)
                terraform_plan_review.require_within_review(run.plan_json, fresh, module_name)
            # The plan file was made from the state now in the bucket; prove that is the reviewed state.
            # Terraform itself then refuses the saved plan if the state changes before it takes its lock.
            receipt = await TerraformExecutor._state_used(session, cloud, config, module_name, receipt)
            TerraformExecutor._require_planned_state(run.plan_json, receipt)
            apply_args = TerraformExecutor._saved_plan_apply_args()

            # From here Terraform can act: the operation must never treat this approval as unused again.
            from app.services.infrastructure_operations import mark_apply_launched

            mark_apply_launched()
            launched = True
            process = await asyncio.create_subprocess_exec(
                *apply_args,
                cwd=str(work_dir),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env={**TerraformExecutor._base_env(), **env},
            )
            _active_processes[run_id] = process

            async with aclosing(
                stream_terraform_output(
                    process,
                    heartbeat_message="Terraform operation in progress...",
                    progress=progress,
                    classify=classify,
                )
            ) as events:
                async for event in events:
                    yield event

            exit_result = await read_exit(process)
            run.apply_log = "\n".join(progress.log_lines)
            await TerraformExecutor._finish_cloud_apply(
                cloud, session, module_name, config, run.id, exit_result.return_code == 0
            )
            cloud_hooks_ready = False

            if exit_result.return_code == 0:
                run.status = "completed"
                run.completed_at = datetime.now(timezone.utc)
                tf_outputs: dict = {}
                try:
                    output_result = await TerraformExecutor._run_captured(
                        ["terraform", "output", "-json"],
                        cwd=str(work_dir),
                        capture_output=True,
                        text=True,
                        timeout=60,
                        env={**TerraformExecutor._base_env(), **env},
                    )
                    if output_result.returncode == 0:
                        tf_outputs = json.loads(output_result.stdout)
                except Exception as out_exc:
                    logger.warning("Failed to read terraform outputs for %s: %s", module_name, out_exc)
                yield TerraformProgressEvent(
                    event_type="apply_complete",
                    message="Apply complete",
                    resources_completed=progress.resources_completed,
                    resources_total=progress.resources_total,
                    extra={"outputs": tf_outputs},
                )
            else:
                run.status = "failed"
                run.completed_at = datetime.now(timezone.utc)
                run.error_message = (
                    diagnostics_message(progress.log_lines) or exit_result.stderr or "Terraform apply failed"
                )
                apply_failed = True
                will_retry = bool(retryable and retryable(run.error_message))
                logger.error(
                    "Terraform apply failed for run %s%s: %s",
                    run_id,
                    " (the caller will retry)" if will_retry else "",
                    run.error_message,
                )
                yield TerraformProgressEvent(
                    event_type="apply_error",
                    message=run.error_message,
                    extra={"will_retry": True} if will_retry else {},
                    resources_completed=progress.resources_completed,
                    resources_total=progress.resources_total,
                )

        except (asyncio.CancelledError, GeneratorExit) as exc:
            logger.warning("Terraform apply interrupted for run %s", run_id)
            interrupted = True
            if isinstance(exc, GeneratorExit):
                raise
        except Exception as exc:
            if cleanup is None:
                # Provider setup failed: nothing ran, and the caller handles it.
                raise
            logger.error("Terraform apply failed: %s", exc)
            run.status = "failed"
            run.error_message = str(exc)
            run.completed_at = datetime.now(timezone.utc)
            apply_failed = True
            failure_message = str(exc)
            will_retry = bool(retryable and retryable(failure_message))
            if cloud_hooks_ready:
                await TerraformExecutor._finish_cloud_apply(cloud, session, module_name, config, run.id, False)
        finally:
            with anyio.CancelScope(shield=True):
                if durable_claim and not launched and interrupted:
                    # Interrupted before Terraform ran: the run is marked failed as it always was, and
                    # durably, so no caller's rollback leaves it "applying".
                    await TerraformExecutor._record_unlaunched_failure(run, RUN_INTERRUPTED_MESSAGE)
                elif durable_claim and not launched and apply_failed:
                    # A failure this apply recorded before Terraform ran: durable likewise.
                    await TerraformExecutor._record_unlaunched_failure(run, run.error_message)
                elif durable_claim and not launched:
                    # Setup the caller handles failed before anything ran: the plan is the reviewed one
                    # still, whatever the caller commits.
                    await TerraformExecutor._release_claim(run)
                exit_confirmed = await TerraformExecutor._settle_run(run, process, progress, interrupted)
                if cleanup is not None:
                    await cleanup()
                await TerraformExecutor._release_and_flush(
                    session, run, claim_id, exit_confirmed, guarded=interrupted or failure_message is not None
                )
            if apply_failed and not will_retry:
                # Notify admins of a real deploy failure. Terraform runs are
                # global (single org); fire-and-forget so the stream is not
                # blocked on notification delivery.
                spawn_event(
                    event_bus.emit(
                        TERRAFORM_APPLY_FAILURE,
                        {
                            "event_type": TERRAFORM_APPLY_FAILURE,
                            "org_id": 1,
                            "user_id": user_id,
                            "entity_type": "terraform_run",
                            "entity_id": run.id,
                            "title": f"Terraform apply failed for {module_name}",
                            "message": run.error_message or "Unknown error",
                            "severity": "critical",
                            "summary": f"Terraform apply failed for {module_name}",
                        },
                    ),
                    event_type=TERRAFORM_APPLY_FAILURE,
                )

        if interrupted:
            yield TerraformExecutor._interrupted_event(progress)
            return
        if failure_message is not None:
            yield TerraformProgressEvent(
                event_type="apply_error",
                message=failure_message,
                resources_completed=progress.resources_completed,
                resources_total=progress.resources_total,
                extra={"will_retry": True} if will_retry else {},
            )

        await log_action(
            session,
            user_id=user_id,
            entity_type="terraform",
            entity_id=run.id,
            action="apply",
            details={"status": run.status, "module_name": module_name},
        )

    @staticmethod
    async def bootstrap_foundation(
        session: AsyncSession,
        user_id: int,
        org_id: int | None = None,
    ) -> AsyncGenerator[TerraformProgressEvent, None]:
        """Bootstrap the remote-state bucket via the foundation module.

        Steps:
        1. Validate the cloud is configured (seam) and not already initialized
        2. Plan + apply the foundation module with local backend
        3. Run `terraform output -json` to get the state bucket name
        4. Update platform_config: terraform_state_bucket, terraform_initialized
        """
        await TerraformExecutor._admit(session)
        cloud, config = await TerraformExecutor._resolve_cloud_and_config(session)

        if not cloud.is_configured(config):
            raise ValidationError(cloud.not_configured_message())

        if config.get("terraform_initialized", "false") == "true":
            raise ConflictError("Infrastructure is already initialized. terraform_initialized = true.")

        yield TerraformProgressEvent(
            event_type="progress",
            message="Starting foundation bootstrap...",
        )

        progress = StreamProgress()
        run: TerraformRun | None = None
        process = None
        cleanup = None
        work_dir = None
        interrupted = False
        failure_message: str | None = None

        async def classify(entry: dict, _line: str) -> TerraformProgressEvent | None:
            # Unlike apply and destroy, bootstrap counts every apply_complete hook
            # (data sources included) and reports nothing else from the stream.
            if entry.get("type") != "apply_complete" or "hook" not in entry:
                return None
            addr = entry["hook"].get("resource", {}).get("addr", "")
            progress.resources_completed += 1
            run.resources_completed = progress.resources_completed
            return TerraformProgressEvent(
                event_type="resource_complete",
                resource_address=addr,
                message=f"Applied: {addr}",
                resources_completed=progress.resources_completed,
                resources_total=progress.resources_total,
            )

        try:
            env, cleanup = await cloud.build_provider_env(config)
            work_dir = await asyncio.to_thread(TerraformExecutor._prepare_work_dir, "foundation", cloud.modules_dir())
            cloud.write_tfvars(work_dir, "foundation", config)

            yield TerraformProgressEvent(event_type="progress", message="Running terraform init...")
            await TerraformExecutor._run_init(work_dir, env, config, cloud, local_backend=True)

            yield TerraformProgressEvent(event_type="progress", message="Running terraform plan...")
            plan_json = await TerraformExecutor._run_plan_capture(work_dir, env)
            parsed = TerraformPlanParser.parse(plan_json)
            progress.resources_total = parsed["total"]

            # Create a run record for audit trail
            run = TerraformRun(
                triggered_by_user_id=user_id,
                action="bootstrap",
                module_name="foundation",
                status="applying",
                plan_json=parsed,
                resources_planned=progress.resources_total,
            )
            session.add(run)
            await session.flush()

            yield TerraformProgressEvent(
                event_type="progress",
                message=f"Applying {progress.resources_total} resource(s)...",
                resources_total=progress.resources_total,
            )

            process = await asyncio.create_subprocess_exec(
                "terraform",
                "apply",
                "-auto-approve",
                "-json",
                "-no-color",
                "tfplan",
                cwd=str(work_dir),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env={**TerraformExecutor._base_env(), **env},
            )
            _active_processes[run.id] = process

            async with aclosing(
                stream_terraform_output(
                    process,
                    heartbeat_message="Bootstrap in progress...",
                    progress=progress,
                    classify=classify,
                )
            ) as events:
                async for event in events:
                    yield event

            exit_result = await read_exit(process)

            if exit_result.return_code != 0:
                run.status = "failed"
                run.completed_at = datetime.now(timezone.utc)
                run.error_message = diagnostics_message(progress.log_lines) or exit_result.stderr or "Apply failed"
                logger.error("Foundation bootstrap failed for run %s: %s", run.id, run.error_message)
                await session.flush()
                yield TerraformProgressEvent(
                    event_type="apply_error",
                    message=run.error_message,
                )
                return

            # Get bucket name from terraform output
            output_result = await TerraformExecutor._run_captured(
                ["terraform", "output", "-json"],
                cwd=str(work_dir),
                capture_output=True,
                text=True,
                timeout=60,
                env={**TerraformExecutor._base_env(), **env},
            )

            bucket_name = ""
            backups_bucket = ""
            if output_result.returncode == 0:
                try:
                    outputs = json.loads(output_result.stdout)
                    bucket_name = outputs.get("state_bucket_name", {}).get("value", "")
                    backups_bucket = outputs.get("backups_bucket_name", {}).get("value", "")
                except (json.JSONDecodeError, AttributeError):
                    pass

            # Record the bootstrap as one unit: an initialized flag without its
            # state bucket would block a retry with nothing to resume from.
            async def record_bootstrap() -> None:
                from app.platform.platform_config_service import PlatformConfigService

                for key, value in [
                    ("terraform_initialized", "true"),
                    ("terraform_state_bucket", bucket_name),
                    ("backups_bucket_name", backups_bucket),
                ]:
                    await PlatformConfigService.set(session, key, value)

                await log_action(
                    session,
                    user_id=user_id,
                    entity_type="terraform",
                    entity_id=run.id,
                    action="bootstrap",
                    details={"status": "completed", "module_name": "foundation", "state_bucket": bucket_name},
                )

                if org_id is not None:
                    await ActivityFeedService.add_event(
                        session,
                        org_id=org_id,
                        user_id=user_id,
                        event_type="infrastructure.bootstrap_completed",
                        summary=f"Terraform state bucket created: {bucket_name}",
                        entity_type="terraform",
                        entity_id=run.id,
                        metadata={"state_bucket": bucket_name},
                    )
                await session.flush()

            await record_whole(session, record_bootstrap)

            # Outside the savepoint, so a rollback there cannot expire the run.
            from app.adapters.registry import get_storage_adapter

            run.status = "completed"
            # Bucket-root state URL with no trailing slash; build_uri mints the
            # backend scheme, rstrip drops the slash it adds for an empty key.
            run.terraform_state_url = (
                get_storage_adapter().build_uri(bucket_name, "").rstrip("/") if bucket_name else ""
            )
            run.completed_at = datetime.now(timezone.utc)
            await session.flush()

            yield TerraformProgressEvent(
                event_type="apply_complete",
                message=f"Bootstrap complete. State bucket: {bucket_name}",
                resources_completed=progress.resources_completed,
                resources_total=progress.resources_total,
            )

        except (asyncio.CancelledError, GeneratorExit) as exc:
            logger.warning("Foundation bootstrap interrupted")
            interrupted = True
            if isinstance(exc, GeneratorExit):
                raise
        except Exception as exc:
            if cleanup is None:
                raise
            logger.error("Bootstrap failed: %s", exc)
            failure_message = str(exc)
        finally:
            with anyio.CancelScope(shield=True):
                exit_confirmed = await TerraformExecutor._settle_run(run, process, progress, interrupted)
                if cleanup is not None:
                    await cleanup()
                if run is not None and interrupted:
                    await TerraformExecutor._flush_interruption(session)
            if exit_confirmed and work_dir and work_dir.exists():
                try:
                    shutil.rmtree(str(work_dir))
                except Exception:
                    pass

        if interrupted:
            yield TerraformExecutor._interrupted_event(progress)
        elif failure_message is not None:
            yield TerraformProgressEvent(event_type="apply_error", message=failure_message)

    @staticmethod
    async def run_destroy(
        session: AsyncSession,
        user_id: int,
        module_name: str,
    ) -> AsyncGenerator[TerraformProgressEvent, None]:
        """Destroy all resources for a module via `terraform destroy`.

        Creates a TerraformRun record, plans the destroy into a plan file (``plan -destroy``), proves
        the state it planned from is the state that was backed up, then applies exactly that plan
        file and yields progress events as resources are destroyed. Terraform refuses the plan file
        as stale if another writer changes the state after that check.
        """
        runtime.require_admission("deployment")
        await TerraformExecutor._admit(session)
        await TerraformExecutor._require_storage_identity(session, module_name)
        await TerraformExecutor._recover_stale_runs(session)

        run = await TerraformExecutor._create_destroy_run(session, user_id, module_name)

        progress = StreamProgress()
        interrupted = False
        failure_message: str | None = None
        process = None
        cleanup = None
        claim_id: int | None = None

        async def classify(entry: dict, line: str) -> TerraformProgressEvent | None:
            entry_type = entry.get("type", "")

            if entry_type == "planned_change":
                # Applying a saved plan file still reports each planned change first (seen with 1.17.2).
                progress.resources_total += 1

            if entry_type == "apply_complete" and "hook" in entry:
                addr = entry["hook"].get("resource", {}).get("addr", "")
                if addr.startswith("data."):
                    return None

                await TerraformExecutor._record_resource(session, run, progress, addr)
                return TerraformProgressEvent(
                    event_type="resource_complete",
                    resource_address=addr,
                    message=f"Destroyed: {addr}",
                    resources_completed=progress.resources_completed,
                    resources_total=progress.resources_total,
                    log_line=line,
                )

            if "@message" in entry:
                return TerraformProgressEvent(
                    event_type="progress",
                    message=entry["@message"],
                    resources_completed=progress.resources_completed,
                    resources_total=progress.resources_total,
                    log_line=line,
                )
            return None

        try:
            cloud, config = await TerraformExecutor._resolve_cloud_and_config(session)
            env, cleanup = await cloud.build_provider_env(config)

            work_dir = await asyncio.to_thread(TerraformExecutor._prepare_work_dir, module_name, cloud.modules_dir())
            tfvars = cloud.write_tfvars(work_dir, module_name, config)
            run.tfvars_json = tfvars
            claim_id = await TerraformExecutor._claim_lock(cloud, config, module_name, run, "destroy")
            receipt = await TerraformExecutor._protect_state(session, cloud, config, module_name)
            await TerraformExecutor._run_init(work_dir, env, config, cloud, module_name=module_name)
            await TerraformExecutor._take_lock(claim_id)
            await TerraformExecutor._run_plan_capture(work_dir, env, destroy=True, lock_held=True)
            await TerraformExecutor._state_used(session, cloud, config, module_name, receipt)

            # From here Terraform can act: an outcome this operation fails to record requires recovery.
            from app.services.infrastructure_operations import mark_apply_launched

            mark_apply_launched()
            process = await asyncio.create_subprocess_exec(
                *TerraformExecutor._saved_plan_apply_args(),
                cwd=str(work_dir),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env={**TerraformExecutor._base_env(), **env},
            )
            _active_processes[run.id] = process

            async with aclosing(
                stream_terraform_output(
                    process,
                    heartbeat_message="Destroy operation in progress...",
                    progress=progress,
                    classify=classify,
                )
            ) as events:
                async for event in events:
                    yield event

            exit_result = await read_exit(process)
            run.apply_log = "\n".join(progress.log_lines)

            if exit_result.return_code == 0:
                run.status = "completed"
                run.completed_at = datetime.now(timezone.utc)
                await cloud.finish_destroy(session, module_name)
                yield TerraformProgressEvent(
                    event_type="apply_complete",
                    message="Destroy complete",
                    resources_completed=progress.resources_completed,
                    resources_total=progress.resources_total,
                )
            else:
                run.status = "failed"
                run.error_message = exit_result.stderr or "Terraform destroy failed"
                run.completed_at = datetime.now(timezone.utc)
                yield TerraformProgressEvent(
                    event_type="apply_error",
                    message=run.error_message,
                    resources_completed=progress.resources_completed,
                    resources_total=progress.resources_total,
                )

        except (asyncio.CancelledError, GeneratorExit) as exc:
            logger.warning("Terraform destroy interrupted for run %s", run.id)
            interrupted = True
            if isinstance(exc, GeneratorExit):
                raise
        except Exception as exc:
            if cleanup is None:
                raise
            logger.error("Terraform destroy failed: %s", exc)
            run.status = "failed"
            run.error_message = str(exc)
            run.completed_at = datetime.now(timezone.utc)
            failure_message = str(exc)
        finally:
            with anyio.CancelScope(shield=True):
                exit_confirmed = await TerraformExecutor._settle_run(run, process, progress, interrupted)
                if cleanup is not None:
                    await cleanup()
                await TerraformExecutor._release_and_flush(
                    session, run, claim_id, exit_confirmed, guarded=interrupted or failure_message is not None
                )

        if interrupted:
            yield TerraformExecutor._interrupted_event(progress)
            return
        if failure_message is not None:
            yield TerraformProgressEvent(
                event_type="apply_error",
                message=failure_message,
                resources_completed=progress.resources_completed,
                resources_total=progress.resources_total,
            )

        await log_action(
            session,
            user_id=user_id,
            entity_type="terraform",
            entity_id=run.id,
            action="destroy",
            details={"status": run.status, "module_name": module_name},
        )

    @staticmethod
    async def read_module_outputs(
        session: AsyncSession,
        module_name: str,
    ) -> dict:
        """Read `terraform output -json` for an already-deployed module.

        Initialises a fresh work dir against the existing remote state and
        returns the parsed output dict (keyed by output name, each value is
        the standard Terraform output object with a "value" key).

        Raises RuntimeError if the init or output command fails.
        """
        cloud, config = await TerraformExecutor._resolve_cloud_and_config(session)
        env, cleanup = await cloud.build_provider_env(config)
        work_dir = None
        try:
            work_dir = await asyncio.to_thread(TerraformExecutor._prepare_work_dir, module_name, cloud.modules_dir())
            cloud.write_tfvars(work_dir, module_name, config)
            await TerraformExecutor._protect_state(session, cloud, config, module_name)
            await TerraformExecutor._run_init(work_dir, env, config, cloud, module_name=module_name)

            output_result = await TerraformExecutor._run_captured(
                ["terraform", "output", "-json"],
                cwd=str(work_dir),
                capture_output=True,
                text=True,
                timeout=60,
                env={**TerraformExecutor._base_env(), **env},
            )
            if output_result.returncode != 0:
                raise RuntimeError(f"terraform output failed: {output_result.stderr}")
            return json.loads(output_result.stdout)
        finally:
            await cleanup()
            if work_dir and work_dir.exists():
                try:
                    shutil.rmtree(str(work_dir))
                except Exception:
                    pass

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    @staticmethod
    async def _record_resource(session: AsyncSession, run: TerraformRun, progress: StreamProgress, addr: str) -> None:
        """Count a finished resource on the run, flushed so pollers can read it."""
        progress.resources_completed += 1
        run.resources_completed = progress.resources_completed
        run.completed_resources = [*(run.completed_resources or []), addr]
        await session.flush()

    @staticmethod
    def _interrupted_event(progress: StreamProgress) -> TerraformProgressEvent:
        return TerraformProgressEvent(
            event_type=INTERRUPTED_EVENT,
            resources_completed=progress.resources_completed,
            resources_total=progress.resources_total,
        )

    @staticmethod
    async def _settle_run(
        run: TerraformRun | None,
        process: asyncio.subprocess.Process | None,
        progress: StreamProgress,
        interrupted: bool,
    ) -> bool:
        """Stop Terraform and record how the run ended. Returns whether it exited.

        Every exit path of every operation comes through here, so nothing can
        release a lock or delete a work directory under a live process. An
        interrupted or unstoppable run is marked failed, which polling consumers
        rely on; a run that already finished keeps its outcome.
        ``run`` is None when bootstrap stops before creating one.
        """
        exit_confirmed = process is None or await stop_process(process)
        if run is None:
            return exit_confirmed

        if (interrupted or not exit_confirmed) and run.status == "applying":
            run.status = "failed"
            run.error_message = RUN_INTERRUPTED_MESSAGE
            run.completed_at = datetime.now(timezone.utc)
            run.apply_log = "\n".join(progress.log_lines) if progress.log_lines else None

        if exit_confirmed:
            _active_processes.pop(run.id, None)
        else:
            logger.error("Terraform did not exit for run %s; keeping its lock and work directory", run.id)
        return exit_confirmed

    @staticmethod
    async def _release_and_flush(
        session: AsyncSession,
        run: TerraformRun,
        claim_id: int | None,
        exit_confirmed: bool,
        *,
        guarded: bool,
    ) -> None:
        """Release the run's state lock once every Terraform child is gone, and flush the outcome.

        When the operation was already interrupted or failing (``guarded``), a
        flush error is logged instead of raised: it must not replace the outcome
        the caller is about to receive.
        """
        await TerraformExecutor._release_lock(
            claim_id, run, exited=exit_confirmed and TerraformExecutor._children_settled()
        )
        try:
            await session.flush()
        except Exception:
            if not guarded:
                raise
            logger.warning("Could not record the outcome of run %s", run.id, exc_info=True)

    @staticmethod
    async def _claim_lock(cloud: TerraformCloud, config: dict, module_name: str, run: TerraformRun, command: str):
        """Commit the intent to lock the module's remote state for one command; return its claim ID.

        Recorded before ``terraform init``: init comes before bioAF's lock, because Terraform's GCS and S3
        backends create a missing state under their own lock (1.17.2 ``StateMgr``), which ``-lock=false``
        does not skip. If the process dies during init, the claim still names the module and backend whose
        init lock may remain. None before bootstrap, when no state bucket exists yet (the state guard's
        same rule): there is no remote state, so no remote lock.
        """
        from app.services import terraform_lock
        from app.services.infrastructure_operations import current_operation_id

        if not cloud.state_bucket(config) and config.get("terraform_initialized") != "true":
            return None
        return await terraform_lock.claim(
            cloud.lock_target(config, module_name), command=command, operation_id=current_operation_id(), run_id=run.id
        )

    @staticmethod
    async def _take_lock(claim_id: int | None) -> None:
        """Write bioAF's lock for a claim, after ``terraform init``. Raises when it cannot be taken; nothing ran."""
        if claim_id is None:
            return
        from app.services import terraform_lock, terraform_state_guard

        binary = await terraform_state_guard.terraform_binary()
        await terraform_lock.take(claim_id, terraform_version=binary.version)

    @staticmethod
    async def _release_lock(claim_id: int | None, run: TerraformRun, *, exited: bool) -> None:
        """Release a lock this run holds, only when every Terraform child under it is proven to have exited.

        An unreleased lock keeps its claim unsettled: the owning operation then needs recovery, and the
        original outcome of the run is kept. Never raises.
        """
        if claim_id is None:
            return
        if not exited:
            logger.error("Terraform did not exit for run %s; keeping its state lock", run.id)
            return
        from app.services import terraform_lock

        try:
            outcome = await terraform_lock.settle(claim_id, exit_proof="exited")
        except Exception:
            logger.exception("Releasing the state lock of run %s failed", run.id)
            return
        if not outcome.completed:
            logger.error("The state lock of run %s was not released (%s)", run.id, outcome.value)

    @staticmethod
    def _children_settled() -> bool:
        """No short Terraform command of the current operation is still unconfirmed."""
        from app.services.infrastructure_operations import current_operation_id

        return not any(p.returncode is None for p in _captured_children.get(current_operation_id(), set()))

    @staticmethod
    async def _flush_interruption(session: AsyncSession) -> None:
        try:
            await session.flush()
        except Exception:
            logger.warning("Could not record an interrupted bootstrap", exc_info=True)

    @staticmethod
    def _base_env() -> dict:
        """Return a minimal safe environment for subprocesses."""
        import os

        base = {
            k: v
            for k, v in os.environ.items()
            if k
            in (
                "PATH",
                "HOME",
                "USER",
                "TMPDIR",
                "TEMP",
                "TMP",
                "SSL_CERT_FILE",
                "CURL_CA_BUNDLE",
            )
        }
        base["TF_IN_AUTOMATION"] = "1"
        return base

    @staticmethod
    def _prepare_work_dir(module_name: str, modules_dir: Path) -> Path:
        """Copy a module's files from ``modules_dir`` to a fresh temp dir.

        ``modules_dir`` is the cloud's modules root (the seam's ``modules_dir()``):
        GCP modules at /app/terraform/modules, AWS at /app/terraform/aws/modules.

        Fails closed when the module does not exist for this cloud. A missing
        module dir used to yield an EMPTY work dir, so ``terraform apply`` ran
        against no config, reported "no changes", and the deploy flow then marked
        the stack deployed without creating anything (e.g. a compute deploy on a
        cloud with no compute module silently no-opped, and no provisioning banner
        appeared). Raising instead surfaces a clear, visible failure. Every GCP
        module exists, so the GCP path never hits this; it only guards a cloud
        whose module set is incomplete.
        """
        src = modules_dir / module_name
        if not src.exists():
            raise FileNotFoundError(
                f"Terraform module '{module_name}' is not available for this cloud "
                f"(expected at {src}). This deploy step is not supported on the "
                f"install's cloud provider yet."
            )
        tmp = Path(tempfile.mkdtemp(prefix=f"bioaf_tf_{module_name}_"))
        shutil.copytree(str(src), str(tmp), dirs_exist_ok=True)
        return tmp

    @staticmethod
    def _resolve_runtime_sa_email(config: dict) -> str:
        """Resolve the service account the backend queries BigQuery as.

        This is the identity that must hold dataset read on the billing export
        dataset (ADR-028). On a vm_default install it is the VM's attached SA
        (bioaf-app), persisted to platform_config as bioaf_app_sa_email on
        startup. On a service_account_key install it is the key's client_email.
        Falls back to an explicit backend_service_account_email override, then
        "" (which makes the Terraform module fall back to the default compute
        SA, the pre-fix behaviour).
        """
        explicit = config.get("bioaf_app_sa_email") or config.get("backend_service_account_email")
        if explicit:
            return explicit
        if config.get("gcp_credential_source") == "service_account_key":
            key_json = config.get("gcp_service_account_key")
            if key_json:
                try:
                    return json.loads(key_json).get("client_email", "") or ""
                except (json.JSONDecodeError, TypeError):
                    return ""
        return ""

    @staticmethod
    def _write_tfvars(work_dir: Path, module_name: str, config: dict) -> dict:
        """Write terraform.tfvars.json into work_dir from platform_config values.

        Returns the tfvars dict so callers can persist it on the run record.
        """
        project_id = config.get("gcp_project_id") or ""
        region = config.get("gcp_region") or "us-central1"
        from app.gcp_zones import default_zone

        zone = config.get("gcp_zone") or default_zone(region)
        org_slug = identifier_value(config.get("org_slug")) or "bioaf"
        # The deploy suffix is stored in platform_config for the
        # duration of a deployment. On destroy, the variable is omitted
        # and Terraform uses the default from variables.tf. Terraform
        # destroy works from state, not from the variable value.
        deploy_suffix = identifier_value(config.get("deploy_suffix"))
        # Storage and compute can carry different stack uids: each module is
        # deployed independently and gets its own secrets.token_hex(3) suffix at
        # deploy time, so a single shared deploy_suffix cannot reproduce both
        # sets of resource names. Prefer the module-specific key, falling back to
        # deploy_suffix for installs where they are the same (the common case).
        # A cleared ("null") identifier is unset, never a suffix.
        storage_suffix = identifier_value(config.get("storage_stack_uid")) or deploy_suffix
        compute_suffix = identifier_value(config.get("compute_stack_uid")) or deploy_suffix
        state_bucket = config.get("terraform_state_bucket") or f"bioaf-tfstate-{project_id}"

        # Common variables shared by all modules
        tfvars: dict = {
            "project_id": project_id,
            "region": region,
        }

        if module_name == "foundation":
            tfvars["state_bucket_name"] = state_bucket
        elif module_name == "storage":
            tfvars["org_slug"] = org_slug
            if storage_suffix:
                tfvars["stack_uid"] = storage_suffix
            tfvars["backend_service_account_email"] = config.get("backend_service_account_email") or ""
            # SA hardening: pass the bioaf-app SA email through so the module
            # creates per-subscription roles/pubsub.subscriber bindings.
            tfvars["bioaf_app_sa_email"] = config.get("bioaf_app_sa_email") or ""
            from app.services.storage_generation import markers_for_tfvars

            markers = markers_for_tfvars(config, identifier_value(config.get("storage_stack_uid")))
            if markers:
                tfvars["bucket_markers"] = markers
        elif module_name == "billing_export":
            # The dataset read grant must land on the SA the backend actually
            # queries BQ as, not the project's default compute SA (the module's
            # fallback). See ADR-028.
            tfvars["backend_service_account_email"] = TerraformExecutor._resolve_runtime_sa_email(config)
        elif module_name == "compute":
            tfvars["zone"] = zone
            tfvars["org_slug"] = org_slug
            if compute_suffix:
                tfvars["stack_uid"] = compute_suffix
            # Multi-zone node placement: derive all zones in the region so
            # the autoscaler can fall back when a machine type is unavailable
            # in the primary zone (e.g. GCE capacity exhaustion).
            from app.gcp_zones import zones_for_region

            tfvars["k8s_node_zones"] = zones_for_region(region)
            # SA hardening: pass the bootstrap SA email so the module
            # attaches the bioaf-managed Resource Manager tag to the GKE
            # cluster (required for bioaf-app's tag-conditioned binding).
            tfvars["bioaf_bootstrap_sa_email"] = config.get("gcp_bootstrap_sa_email") or ""
            # Pin the throwaway default node pool to a single probed-healthy
            # zone when the pre-flight capacity probe picked one. Without
            # this, GKE provisions the default pool in every regional zone
            # and any per-zone e2-medium stockout hangs CREATE_CLUSTER for
            # ~70 minutes. Empty / missing key means "no constraint" and
            # falls back to today's behaviour via the variable's "" default.
            gke_default_pool_zone = config.get("gke_default_pool_zone")
            if gke_default_pool_zone:
                tfvars["gke_default_pool_zone"] = gke_default_pool_zone
            # Cluster configuration from platform_config
            if config.get("k8s_pipeline_machine_type"):
                tfvars["k8s_pipeline_machine_type"] = config["k8s_pipeline_machine_type"]
            if config.get("k8s_pipeline_max_nodes"):
                tfvars["k8s_pipeline_max_nodes"] = int(config["k8s_pipeline_max_nodes"])
            if config.get("k8s_pipeline_use_spot"):
                tfvars["k8s_pipeline_use_spot"] = config["k8s_pipeline_use_spot"] == "true"
            # The node's ephemeral storage. A task that outgrows what is left is EVICTED by kubelet
            # rather than failed by the tool, so this bounds how large a single step's intermediates
            # can get -- which is what stopped run 43, on the one pool setting that had no plumbing.
            if config.get("k8s_pipeline_disk_size_gb"):
                tfvars["k8s_pipeline_disk_size_gb"] = int(config["k8s_pipeline_disk_size_gb"])
            if config.get("k8s_pipeline_disk_type"):
                tfvars["k8s_pipeline_disk_type"] = config["k8s_pipeline_disk_type"]
            if config.get("k8s_interactive_machine_type"):
                tfvars["k8s_interactive_machine_type"] = config["k8s_interactive_machine_type"]
            if config.get("k8s_interactive_max_nodes"):
                tfvars["k8s_interactive_max_nodes"] = int(config["k8s_interactive_max_nodes"])

        tfvars_path = work_dir / "terraform.tfvars.json"
        tfvars_path.write_text(json.dumps(tfvars, indent=2))
        return tfvars

    @staticmethod
    async def _protect_state(session: AsyncSession, cloud: TerraformCloud, config: dict, module_name: str):
        """Back up the module's raw remote state for this Terraform binary, or raise to block the run.

        Every caller runs this before ``terraform init`` against remote state; foundation bootstrap
        (temporary local state) does not. See app.services.terraform_state_guard.
        """
        from app.services import terraform_state_guard

        return await terraform_state_guard.protect_state(session, cloud, config, module_name)

    @staticmethod
    async def _state_used(session: AsyncSession, cloud: TerraformCloud, config: dict, module_name: str, receipt):
        """The receipt for the state Terraform just read, once it is proven to be the state that was checked.

        Called after ``terraform plan`` wrote its plan file. The state object must still be the one
        ``receipt`` checked before init. The one accepted difference: a module with no state before init
        may now have the empty state ``terraform init`` creates on Cloud Storage. That object is backed up
        like any other and its receipt returned. Anything else means another writer changed the state.
        """
        from app.services import terraform_state_guard

        now = await terraform_state_guard.state_version(cloud, config, module_name)
        if now == receipt.state_version:
            return receipt
        if receipt.state_version is None:
            created = await terraform_state_guard.protect_state(session, cloud, config, module_name)
            if created.resource_count == 0:
                return created
        raise StateError(
            f"The {module_name} Terraform state changed while bioAF was using it, so another writer may be "
            "changing the infrastructure. Nothing was applied: make sure no other Terraform run is using this "
            "installation's state, then plan again."
        )

    @staticmethod
    def _require_planned_state(plan_json: dict | None, receipt) -> None:
        """Refuse an apply whose reviewed plan was made against other state or another Terraform binary.

        A plan reviewed before this check existed carries no record of either, so it is refused too: it
        must be made again (and reviewed) by the running release.
        """
        recorded = (plan_json or {}).get(REMOTE_STATE_KEY)
        if not isinstance(recorded, dict):
            raise StateError(
                f"This {receipt.module} plan was made before bioAF recorded which Terraform state and binary a plan "
                "used, so it cannot be checked against them. Nothing was applied: plan again and review the new plan."
            )
        if recorded.get("binary") != receipt.binary_token:
            raise StateError(
                f"This {receipt.module} plan was made by a different Terraform binary ({recorded.get('binary')}, now "
                f"{receipt.binary_token}). Plans are not carried across Terraform versions: plan again."
            )
        if recorded.get("version") != receipt.state_version:
            raise StateError(
                f"The {receipt.module} Terraform state changed since this plan was made, so another writer may have "
                "changed the infrastructure. Nothing was applied: plan again and review the new plan."
            )

    @staticmethod
    async def _run_init(
        work_dir: Path,
        env: dict,
        config: dict,
        cloud: TerraformCloud,
        local_backend: bool = False,
        module_name: str | None = None,
    ) -> None:
        """Run `terraform init` in work_dir with the cloud's backend-config flags.

        The remote-state backend differs per cloud (GCS bucket + prefix vs S3
        bucket + key + region + native locking), so the backend-config flags come
        from the seam; GCP returns the same bucket/prefix flags as before. Against
        remote state, init runs before bioAF takes its lock and takes none itself, except the
        backend's own lock while it creates a missing state (see ``_claim_lock``).
        """
        cmd = ["terraform", "init", "-no-color", "-input=false"]
        if not local_backend:
            cmd.append("-lock=false")
        cmd += cloud.backend_init_args(config, module_name, local_backend)

        result = await TerraformExecutor._run_captured(
            cmd,
            cwd=str(work_dir),
            capture_output=True,
            text=True,
            timeout=300,
            env={**TerraformExecutor._base_env(), **env},
        )
        if result.returncode != 0:
            raise RuntimeError(f"terraform init failed: {result.stderr}")

    @staticmethod
    async def _run_plan_capture(
        work_dir: Path,
        env: dict,
        targets: list[str] | None = None,
        *,
        destroy: bool = False,
        lock_held: bool = False,
    ) -> dict:
        """Run `terraform plan -out=tfplan` and `terraform show -json`, return parsed dict.

        ``targets`` restricts the plan to those addresses and what they depend on, which is
        exactly what a targeted apply would change. ``destroy`` plans destroying everything.
        ``lock_held``: bioAF holds the remote state lock (``terraform_lock``), so Terraform must not take it.
        """
        plan_result = await TerraformExecutor._run_captured(
            [
                "terraform",
                "plan",
                *(["-destroy"] if destroy else []),
                "-out=tfplan",
                "-no-color",
                "-input=false",
                *(["-lock=false"] if lock_held else []),
                *(f"-target={t}" for t in targets or []),
            ],
            cwd=str(work_dir),
            capture_output=True,
            text=True,
            timeout=600,
            env={**TerraformExecutor._base_env(), **env},
        )
        if plan_result.returncode != 0:
            raise RuntimeError(f"terraform plan failed: {plan_result.stderr}")

        show_result = await TerraformExecutor._run_captured(
            ["terraform", "show", "-json", "tfplan"],
            cwd=str(work_dir),
            capture_output=True,
            text=True,
            timeout=60,
            env={**TerraformExecutor._base_env(), **env},
        )
        if show_result.returncode != 0:
            raise RuntimeError(f"terraform show failed: {show_result.stderr}")

        # The plan is reviewed and compared from this output, so output bioAF cannot read is never taken
        # to mean "no changes". `terraform show -json` always prints one JSON object, even for a no-op plan.
        try:
            plan = json.loads(show_result.stdout)
        except (json.JSONDecodeError, TypeError):
            plan = None
        if not isinstance(plan, dict):
            raise RuntimeError(
                "The plan Terraform wrote could not be read (`terraform show -json` did not print a plan), so its "
                "changes could not be checked. Nothing was applied; plan again, and if this repeats check the "
                "backend logs for the Terraform output."
            )
        return plan

    @staticmethod
    async def _run_captured(
        cmd: list[str],
        *,
        cwd: str,
        env: dict,
        timeout: float,
        capture_output: bool = True,
        text: bool = True,
    ) -> subprocess.CompletedProcess:
        """Run a short Terraform command as a registered child and return its captured result.

        The single seam for init, plan, show and output. The child is registered under the owning
        operation while it runs. Cancellation or a timeout stops it through the shared graceful
        stop; a child whose exit cannot be confirmed stays registered and raises ProcessNotSettled.
        """
        from app.services.infrastructure_operations import ProcessNotSettled, current_operation_id

        owner = current_operation_id()
        process = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=cwd,
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        children = _captured_children.setdefault(owner, set())
        children.add(process)
        settled = True
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=timeout)
        except (asyncio.CancelledError, asyncio.TimeoutError) as exc:
            with anyio.CancelScope(shield=True):
                settled = await stop_process(process)
            if not settled:
                raise ProcessNotSettled(f"{cmd[0]} {cmd[1] if len(cmd) > 1 else ''} did not exit") from exc
            if isinstance(exc, asyncio.TimeoutError):
                raise RuntimeError(f"{' '.join(cmd[:2])} timed out after {int(timeout)} seconds") from None
            raise
        finally:
            if settled:
                children.discard(process)
                if not children:
                    _captured_children.pop(owner, None)
        return subprocess.CompletedProcess(
            cmd,
            process.returncode if process.returncode is not None else -1,
            stdout.decode(errors="replace") if text else stdout,
            stderr.decode(errors="replace") if text else stderr,
        )

    @staticmethod
    async def _resolve_cloud_and_config(session: AsyncSession) -> tuple[TerraformCloud, dict]:
        """Resolve the install's TerraformCloud seam and read its deploy config.

        Reads cloud_provider (default gcp for legacy installs), selects the matching
        TerraformCloud, reads that cloud's platform_config keys, and applies the
        cloud's normalization. On a GCP install this returns the exact same key set
        and the vm_default bootstrap-SA fill the executor did inline before, so GCP
        behavior is unchanged; an AWS install gets the AWS key set instead.
        """
        from app.platform.cloud_provider import get_cloud_provider
        from app.platform.platform_config_service import PlatformConfigService
        from app.services.terraform_cloud import get_terraform_cloud

        provider = await get_cloud_provider(session)
        cloud = get_terraform_cloud(provider)
        config = await PlatformConfigService.get_many(session, cloud.config_keys())
        if provider == "aws" and not config.get("aws_app_vpc_id"):
            # Private backend sync (plan 03B): record the application network so the compute module
            # can peer with it. Best effort; without it Work Nodes keep the existing public route.
            try:
                from app.services.ssh_recovery import record_aws_app_network

                await record_aws_app_network(session)
                config = await PlatformConfigService.get_many(session, cloud.config_keys())
            except Exception:
                logger.warning("The application network could not be recorded; private backend sync stays off")
        return cloud, cloud.postprocess_config(config)

    @staticmethod
    async def _recover_stale_runs(session: AsyncSession) -> None:
        """Settle the status of runs whose Terraform process is no longer tracked here.

        A run with no live process in this container's registry (after a restart, or one that exited
        without settling) is marked failed so it no longer blocks new runs. That absence proves nothing
        about its Terraform process or its state lock, so no lock is touched: a lock bioAF took stays
        with its claim until an exit is proven (``terraform_lock``). A process still running past the
        safety ceiling is stopped first; only a confirmed stop is proof that releases its run's lock.
        """
        safety_cutoff = datetime.now(timezone.utc) - timedelta(hours=SAFETY_TIMEOUT_HOURS)

        from app.services.infrastructure_operations import current_operation_id

        # A run owned by another operation that still holds exclusion is that operation's to
        # settle: an empty registry here (a reload, another request) proves nothing about it.
        result = await session.execute(
            text("""
            SELECT r.id, r.started_at FROM terraform_runs r
            LEFT JOIN infrastructure_operations o ON o.id = r.operation_id
            WHERE r.status IN ('planning', 'applying', 'awaiting_confirmation')
              AND (r.operation_id IS NULL
                   OR o.exclusive_slot IS NULL
                   OR r.operation_id = :current)
            """).bindparams(current=current_operation_id() or -1)
        )
        active_rows = result.fetchall()

        runs_to_fail: list[int] = []
        stopped: list[int] = []
        for run_id, started_at in cast("Sequence[tuple[int, datetime]]", active_rows):
            process = _active_processes.get(run_id)

            if process is not None and process.returncode is None:
                if started_at >= safety_cutoff:
                    continue
                logger.warning("Run %d has been running for >%d hours, stopping it", run_id, SAFETY_TIMEOUT_HOURS)
                if await stop_process(process):
                    _active_processes.pop(run_id, None)
                    stopped.append(run_id)
                else:
                    logger.error("Run %d did not exit; keeping its lock", run_id)
                runs_to_fail.append(run_id)
            else:
                _active_processes.pop(run_id, None)
                runs_to_fail.append(run_id)

        for run_id in runs_to_fail:
            await session.execute(
                text("""
                UPDATE terraform_runs
                SET status = 'failed',
                    error_message = 'Process no longer running (recovered)',
                    completed_at = now()
                WHERE id = :run_id
                  AND status IN ('planning', 'applying', 'awaiting_confirmation')
                """).bindparams(run_id=run_id)
            )
        await session.flush()
        for run_id in stopped:
            await TerraformExecutor._settle_run_locks(session, run_id, exit_proof="stopped")

    @staticmethod
    async def _settle_run_locks(session: AsyncSession, run_id: int, *, exit_proof: str | None) -> list:
        """Settle every unsettled lock claim of one run; return the outcomes."""
        from app.services import terraform_lock

        outcomes = []
        for claim in await terraform_lock.unsettled_claims(session, run_id=run_id):
            outcomes.append(await terraform_lock.settle(claim.id, exit_proof=exit_proof))
        return outcomes

    @staticmethod
    async def abandon_run(
        session: AsyncSession,
        run_id: int,
        user_id: int,
    ) -> TerraformRun:
        """Abandon a stuck Terraform run that no running operation owns.

        Stops the run's Terraform process if this container still tracks it, then marks the run
        cancelled. Its state lock is released only when that stop is confirmed and the lock is
        provably the run's own (``terraform_lock``); otherwise the lock is kept and the run says so.
        Only runs in planning/applying/awaiting_confirmation can be abandoned.
        """
        result = await session.execute(select(TerraformRun).where(TerraformRun.id == run_id))
        run = result.scalar_one_or_none()
        if not run:
            raise NotFoundError(f"Run {run_id} not found")

        abandonable = {"planning", "applying", "awaiting_confirmation"}
        if run.status not in abandonable:
            raise StateError(f"Run {run_id} in status '{run.status}' cannot be abandoned")
        if run.operation_id is not None:
            from app.models.infrastructure_operation import InfrastructureOperation

            owner = await session.get(InfrastructureOperation, run.operation_id)
            if owner is not None and owner.exclusive_slot == 1:
                # The operation owns its runs: cancel it, or record its recovery, instead.
                raise StateError(
                    f"Run {run_id} belongs to Operation #{owner.id}, which is still in progress. "
                    "Cancel or recover that operation instead."
                )

        # Stop the process first if it's still running in this container: the
        # lock protects state for as long as Terraform can still write it.
        process = _active_processes.get(run_id)
        exit_confirmed = process is None or await stop_process(process)

        if not exit_confirmed:
            logger.error("Run %d did not exit when abandoned; keeping its lock", run_id)
            run.status = "failed"
            run.error_message = "Abandoned by user, but Terraform did not exit. The state lock was kept."
        else:
            _active_processes.pop(run_id, None)
            # Only a stop confirmed here proves the run's Terraform exited; no tracked process proves nothing.
            proof = "stopped" if process is not None else None
            outcomes = await TerraformExecutor._settle_run_locks(session, run_id, exit_proof=proof)
            if all(outcome.completed for outcome in outcomes):
                run.status = "cancelled"
                run.error_message = "Abandoned by user"
            else:
                run.status = "failed"
                run.error_message = (
                    "Abandoned by user. bioAF could not prove this run's Terraform stopped, so its state lock was "
                    "kept (docs/operations/terraform-lock-recovery.md)."
                )
        run.completed_at = datetime.now(timezone.utc)
        await session.flush()

        await log_action(
            session,
            user_id=user_id,
            entity_type="terraform",
            entity_id=run.id,
            action="abandon",
            details={"module_name": run.module_name or "foundation", "status": run.status},
        )

        return run

    @staticmethod
    def _state_puller(work_dir: Path, env: dict):
        """A no-refresh reader of the module's remote state (``terraform state pull``).

        Returns the parsed state, an empty state when none exists yet, or None when it cannot be read.
        """

        async def pull() -> dict | None:
            try:
                result = await TerraformExecutor._run_captured(
                    ["terraform", "state", "pull"],
                    cwd=str(work_dir),
                    capture_output=True,
                    text=True,
                    timeout=60,
                    env={**TerraformExecutor._base_env(), **env},
                )
            except Exception as exc:
                logger.warning("terraform state pull failed: %s", exc)
                return None
            if result.returncode != 0:
                logger.warning("terraform state pull failed: %s", result.stderr)
                return None
            if not (result.stdout or "").strip():
                return {"resources": []}
            try:
                return json.loads(result.stdout)
            except json.JSONDecodeError:
                return None

        return pull

    @staticmethod
    async def _finish_cloud_apply(cloud, session, module_name, config, run_id, succeeded) -> None:
        """Run the cloud's post-apply hook without letting it mask the apply's own outcome."""
        try:
            await cloud.finish_apply(session, module_name, config, run_id=run_id, succeeded=succeeded)
        except Exception:
            logger.exception("Post-apply check for %s did not finish; the next plan reconciles it", module_name)

    # Foundation resources whose re-creation would collide with an existing state or backup bucket.
    _FOUNDATION_BUCKETS = frozenset(
        {"google_storage_bucket.terraform_state", "google_storage_bucket.backups", "aws_s3_bucket.this"}
    )

    @staticmethod
    def foundation_recreations(plan: dict) -> list[str]:
        """Foundation bucket addresses a parsed plan would create or replace."""
        return [
            r["address"]
            for r in plan.get("resources") or []
            if r.get("address") in TerraformExecutor._FOUNDATION_BUCKETS and r.get("action") in ("create", "replace")
        ]

    @staticmethod
    def _refuse_foundation_recreation(plan: dict) -> None:
        """Bootstrap keeps no durable foundation state, so after initialization a foundation plan
        sees empty state and proposes creating the existing buckets. Refuse it rather than let it
        collide with (or replace) the state and backup buckets."""
        recreated = TerraformExecutor.foundation_recreations(plan)
        if recreated:
            raise StateError(
                "This foundation plan would create or replace existing buckets "
                f"({', '.join(recreated)}). The installation is already initialized and the foundation "
                "module has no remote state, so bioAF does not plan its buckets; their public-access guard is "
                "applied by the backend in the background: see docs/operations/foundation-bucket-guards.md."
            )

    @staticmethod
    async def _initialized(session: AsyncSession) -> bool:
        from app.platform.platform_config_service import PlatformConfigService

        return (await PlatformConfigService.get(session, "terraform_initialized")) == "true"

    @staticmethod
    async def _require_storage_identity(session: AsyncSession, module_name: str | None) -> None:
        """A storage plan, apply or destroy never acts on a bucket that replaced a confirmed one."""
        if module_name == "storage":
            from app.services.storage_identity import require_confirmed_buckets_unchanged

            await require_confirmed_buckets_unchanged(session)

    @staticmethod
    async def _admit(session: AsyncSession) -> None:
        """Refuse to start Terraform outside an operation while another operation holds exclusion."""
        from app.services.infrastructure_operations import ensure_admitted

        await ensure_admitted(session)

    # How long the apply's own claim waits for the run row; a caller holding it falls back to its own
    # transaction (the plan was created in that transaction and is not committed elsewhere).
    _CLAIM_LOCK_TIMEOUT = "2s"

    @staticmethod
    async def _claim_for_apply(session: AsyncSession, run: TerraformRun) -> bool:
        """Mark ``run`` applying (for the current operation) in a committed transaction of its own.

        Returns True when that claim is durable. A plan another operation holds raises StateError. Only
        a run that is not committed (the caller created the plan in its own transaction) is claimed in
        the caller's transaction: a rollback there removes the plan as well. A committed plan is never
        applied without the durable claim: a row lock held elsewhere is waited for, a bounded number of
        times, and then the apply is refused. A committed plan the caller itself holds is refused too
        (its rollback would restore the approval).
        """
        from sqlalchemy import and_, false, or_, update
        from sqlalchemy.exc import DBAPIError
        from sqlalchemy.orm.attributes import set_committed_value

        from app import database
        from app.services.infrastructure_operations import current_operation_id

        operation_id = current_operation_id()
        ours = (
            and_(TerraformRun.status == "applying", TerraformRun.operation_id == operation_id)
            if operation_id is not None
            else false()
        )
        values: dict = {"status": "applying", "action": "apply"}
        if operation_id is not None:
            values["operation_id"] = operation_id

        async with database.async_session_factory() as own:
            committed = (
                await own.execute(select(TerraformRun.status).where(TerraformRun.id == run.id))
            ).scalar_one_or_none()
            await own.commit()
        if committed is None:
            # Not committed: the caller created it in this transaction, which owns it entirely.
            await TerraformExecutor._join_operation(session, run)
            run.action = "apply"
            run.status = "applying"
            await session.flush()
            return False
        if await TerraformExecutor._caller_holds(session, run.id):
            raise StateError(
                f"Run {run.id} has uncommitted changes in this request; commit the plan before applying it"
            )

        claimed = visible = None
        for _attempt in range(TerraformExecutor._CLAIM_ATTEMPTS):
            try:
                async with database.async_session_factory() as own:
                    await own.execute(text(f"SET LOCAL lock_timeout = '{TerraformExecutor._CLAIM_LOCK_TIMEOUT}'"))
                    claimed = (
                        await own.execute(
                            update(TerraformRun)
                            .where(TerraformRun.id == run.id, or_(TerraformRun.status == "awaiting_confirmation", ours))
                            .values(**values)
                            .returning(TerraformRun.id)
                            .execution_options(synchronize_session=False)
                        )
                    ).scalar_one_or_none()
                    if claimed is None:
                        visible = (
                            await own.execute(select(TerraformRun.status).where(TerraformRun.id == run.id))
                        ).scalar_one_or_none()
                    elif operation_id is not None:
                        # Listed on its operation in the same commit as the claim: neither exists without
                        # the other, so recovery and the operation's settlement always see the run.
                        await TerraformExecutor._attach_in(own, operation_id, run.id)
                    await own.commit()
                break
            except DBAPIError as exc:
                if getattr(getattr(exc, "orig", None), "sqlstate", None) != "55P03" and "lock timeout" not in str(exc):
                    raise
                logger.info("Run %s: its row is locked elsewhere; waiting to claim it", run.id)
        else:
            raise StateError(f"Run {run.id} is locked by another request; it was not applied. Try again.")
        if claimed is None:
            raise StateError(f"Run {run.id} is not awaiting confirmation (status: {visible})")
        set_committed_value(run, "status", "applying")
        set_committed_value(run, "action", "apply")
        if operation_id is not None:
            set_committed_value(run, "operation_id", operation_id)
        return True

    @staticmethod
    async def _attach_in(own: AsyncSession, operation_id: int, run_id: int) -> None:
        """Add ``run_id`` to the operation's children inside ``own``'s transaction."""
        from app.models.infrastructure_operation import InfrastructureOperation

        op = await own.get(InfrastructureOperation, operation_id, with_for_update={"key_share": True})
        if op is not None and run_id not in (op.child_run_ids or []):
            op.child_run_ids = [*(op.child_run_ids or []), run_id]

    @staticmethod
    async def _create_destroy_run(session: AsyncSession, user_id: int, module_name: str) -> TerraformRun:
        """The destroy's run, created (linked to and listed on its operation) in a committed transaction
        of its own before Terraform can act, so no caller's rollback can erase the record that recovery
        and the operation's settlement rely on. When the triggering user is not visible outside the
        caller's transaction, or the insert cannot proceed, it is created in the caller's as before."""
        from app import database
        from app.models.user import User
        from app.services.infrastructure_operations import current_operation_id

        operation_id = current_operation_id()
        try:
            async with database.async_session_factory() as own:
                if (await own.execute(select(User.id).where(User.id == user_id))).scalar_one_or_none() is not None:
                    await own.execute(text(f"SET LOCAL lock_timeout = '{TerraformExecutor._CLAIM_LOCK_TIMEOUT}'"))
                    created = TerraformRun(
                        triggered_by_user_id=user_id,
                        action="destroy",
                        module_name=module_name,
                        status="applying",
                        operation_id=operation_id,
                    )
                    own.add(created)
                    await own.flush()
                    run_id = created.id
                    if operation_id is not None:
                        await TerraformExecutor._attach_in(own, operation_id, run_id)
                    await own.commit()
                    found = await session.get(TerraformRun, run_id)
                    if found is not None:
                        return found
                else:
                    await own.commit()
        except Exception:
            logger.info("The destroy of %s is recorded in the caller's transaction", module_name, exc_info=True)
        run = TerraformRun(
            triggered_by_user_id=user_id,
            action="destroy",
            module_name=module_name,
            status="applying",
        )
        session.add(run)
        await session.flush()
        await TerraformExecutor._join_operation(session, run)
        return run

    # Attempts at the durable claim when the row is locked elsewhere (each waits up to the lock timeout).
    _CLAIM_ATTEMPTS = 5

    @staticmethod
    async def _caller_holds(session: AsyncSession, run_id: int) -> bool:
        """Whether the caller's own transaction has written or locked the run row."""
        held = (
            await session.execute(
                text(
                    "SELECT (xmin = pg_current_xact_id_if_assigned()::xid "
                    "OR xmax = pg_current_xact_id_if_assigned()::xid) IS TRUE "
                    "FROM terraform_runs WHERE id = :id"
                ).bindparams(id=run_id)
            )
        ).scalar_one_or_none()
        return bool(held)

    @staticmethod
    async def _record_unlaunched_failure(run: TerraformRun, message: str | None) -> None:
        """Make a failure recorded before Terraform launched durable, whatever the caller then commits."""
        from sqlalchemy import update

        from app import database
        from app.services.infrastructure_operations import current_operation_id

        operation_id = current_operation_id()
        try:
            async with database.async_session_factory() as own:
                await own.execute(text(f"SET LOCAL lock_timeout = '{TerraformExecutor._CLAIM_LOCK_TIMEOUT}'"))
                condition = TerraformRun.operation_id == operation_id if operation_id is not None else True
                await own.execute(
                    update(TerraformRun)
                    .where(TerraformRun.id == run.id, TerraformRun.status == "applying", condition)
                    .values(
                        status="failed",
                        error_message=message,
                        completed_at=run.completed_at or datetime.now(timezone.utc),
                    )
                    .execution_options(synchronize_session=False)
                )
                await own.commit()
        except Exception:
            logger.warning("Run %s: its failure before launch was not recorded on its own", run.id, exc_info=True)

    @staticmethod
    async def _release_claim(run: TerraformRun) -> None:
        """Return this operation's durable claim to "awaiting_confirmation" (Terraform never ran)."""
        from sqlalchemy import update
        from sqlalchemy.orm.attributes import set_committed_value

        from app import database
        from app.services.infrastructure_operations import current_operation_id

        operation_id = current_operation_id()
        try:
            async with database.async_session_factory() as own:
                await own.execute(text(f"SET LOCAL lock_timeout = '{TerraformExecutor._CLAIM_LOCK_TIMEOUT}'"))
                condition = TerraformRun.operation_id == operation_id if operation_id is not None else True
                released = (
                    await own.execute(
                        update(TerraformRun)
                        .where(TerraformRun.id == run.id, TerraformRun.status == "applying", condition)
                        .values(status="awaiting_confirmation", operation_id=None)
                        .returning(TerraformRun.id)
                        .execution_options(synchronize_session=False)
                    )
                ).scalar_one_or_none()
                await own.commit()
        except Exception:
            logger.warning("Run %s: its unused claim was not released; it is settled as failed", run.id, exc_info=True)
            return
        if released is not None:
            # The caller's copy now matches: nothing it flushes or rolls back changes the released plan.
            set_committed_value(run, "status", "awaiting_confirmation")
            set_committed_value(run, "operation_id", None)
            set_committed_value(run, "error_message", None)
            set_committed_value(run, "completed_at", None)

    @staticmethod
    async def _join_operation(session: AsyncSession, run: TerraformRun) -> None:
        """Record ``run`` as a child of the operation running it, if any."""
        from app.services.infrastructure_operations import OperationHandle, current_operation_id

        operation_id = current_operation_id()
        if operation_id is None:
            return
        if run.operation_id != operation_id:
            run.operation_id = operation_id
            await session.flush()
        # Listed on the operation even when the caller linked the run already (the apply route's
        # claim): recovery, process checks and progress read the operation's children.
        await OperationHandle(operation_id).attach_run(run.id)

    @staticmethod
    async def _check_no_active_run(session: AsyncSession) -> None:
        """Raise ConflictError if any run is currently in progress."""
        result = await session.execute(select(TerraformRun).where(TerraformRun.status.in_(["planning", "applying"])))
        active = result.scalar_one_or_none()
        if active:
            raise ConflictError(f"Another Terraform operation is in progress (run {active.id})")
