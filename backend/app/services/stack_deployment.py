"""Phase 19 - Stack deployment service.

Orchestrates full stack deployment (storage + compute) and teardown.
Provides cluster status via GKE API.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import time
from collections.abc import Awaitable, Callable
from contextlib import aclosing
from dataclasses import dataclass, field
from functools import partial
from typing import AsyncGenerator

import anyio
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.kubernetes.cluster_location import is_gke_location
from app.exceptions import ConflictError, StateError, ValidationError
from app.services.activity_feed_service import ActivityFeedService
from app.services.audit_service import log_action
from app.services.component_queue import process_queued_components
from app.services.deployment_outputs import (
    COMPUTE_AWS_OUTPUTS,
    COMPUTE_GCP_OUTPUTS,
    COMPUTE_OUTPUTS,
    COMPUTE_TEARDOWN_CLEARED_KEYS,
    IMAGE_BUILD_OUTPUTS,
    STORAGE_BUCKETS_TO_EMPTY,
    STORAGE_DEPLOY_OUTPUTS,
    STORAGE_DESTROY_CLEARED_KEYS,
    STORAGE_SYNC_OUTPUTS,
    BlankOutputs,
    persist_outputs,
)
from app.services.orphaned_resource_service import OrphanedResourceService
from app.services.stack_progress import StackProgress, reduce_progress
from app.services.storage_generation import ensure_storage_generation, retire_storage_generation
from app.services.terraform_cloud import aws_role_not_yet_passable
from app.services.terraform_executor import RUN_INTERRUPTED_MESSAGE, TerraformExecutor, TerraformProgressEvent
from app.services.terraform_stream import INTERRUPTED_EVENT, OperationOutcome, record_whole
from app.adapters.work_nodes.gce_capacity import AllZonesExhaustedError

logger = logging.getLogger("bioaf.stack_deployment")


# -----------------------------------------------------------------------
# Pydantic models for cluster status
# -----------------------------------------------------------------------


class NodePoolStatus(BaseModel):
    name: str
    machine_type: str
    min_nodes: int
    max_nodes: int
    # Observed nodes; None when unknown.
    current_nodes: int | None
    # The provider's target size where it reports one (EKS); None otherwise.
    desired_nodes: int | None = None
    spot: bool
    status: str


class ClusterInfo(BaseModel):
    cluster_name: str
    status: str
    node_count: int | None
    pipeline_pool: NodePoolStatus
    interactive_pool: NodePoolStatus


class StackStatus(BaseModel):
    compute_stack: str | None
    compute_deployed: bool
    storage_deployed: bool
    pubsub_configured: bool = False
    cluster: ClusterInfo | None = None
    has_orphaned_clusters: bool = False
    # Compute is deployed but its live detail could not be read: "cluster_location_unknown",
    # "provider_denied" (bioAF's cloud access), or "provider_unavailable" (try again later).
    cluster_unavailable: str | None = None


async def _get_gke_credentials(session: AsyncSession):
    """Read SA credentials from platform_config for GKE API calls.

    Returns a credentials object (from the Credentials seam) or None to fall back
    to ADC. Only the legacy service_account_key path resolves explicit creds;
    vm_default returns None so the GKE client uses the VM's attached identity.
    Same pattern as GcsStorageService.get_credentials().
    """
    from app.adapters.credentials import get_google_credentials_provider
    from app.platform.platform_config_service import PlatformConfigService

    config = await PlatformConfigService.get_many(
        session,
        ["gcp_credential_source", "gcp_service_account_key"],
    )

    if config.get("gcp_credential_source") != "service_account_key":
        return None

    key_json = config.get("gcp_service_account_key")
    if not key_json or key_json == "null":
        return None

    try:
        return get_google_credentials_provider().load_credentials(config)
    except Exception as e:
        logger.warning("Failed to load GKE credentials from platform_config: %s", e)
        return None


async def _select_default_pool_zone(session: AsyncSession, compute_region: str | None) -> str:
    """Run the pre-flight capacity probe and return the winning zone.

    Tests patch this helper to skip the real GCE round-trip. Production
    deploys hit the probe which iterates the regional zones and returns
    the first one with e2-medium capacity. Raises AllZonesExhaustedError
    if every candidate zone is stocked out.
    """
    from app.adapters.registry import get_work_node_adapter
    from app.gcp_zones import zones_for_region

    probe_region = compute_region or (await _read_config(session, "gcp_region")) or "us-central1"
    candidate_zones = zones_for_region(probe_region)
    # The work-node adapter owns GCE access and resolves project + credentials
    # itself (Phase 6); capacity probing is no longer a service-level concern.
    return await get_work_node_adapter().probe_zone_capacity(candidate_zones)


# The pool names both compute modules (GKE node pools, EKS node groups) give the two workload pools.
PIPELINE_POOL_NAME = "bioaf-pipelines"
INTERACTIVE_POOL_NAME = "bioaf-interactive"


async def get_cluster_status(session: AsyncSession) -> StackStatus:
    """Get the current stack and cluster status.

    If compute is deployed, queries the GKE API for live cluster info.
    """
    compute_deployed = await _read_config(session, "compute_deployed")
    compute_stack_val = await _read_config(session, "compute_stack")
    storage_deployed = await _read_config(session, "storage_deployed")
    pubsub_topic = await _read_config(session, "pubsub_topic_name")

    is_deployed = compute_deployed == "true"
    stack = compute_stack_val if compute_stack_val != "null" else None
    storage = storage_deployed == "true"
    pubsub = pubsub_topic not in ("null", "")

    # Check for unresolved orphaned GKE clusters
    orphan_result = await session.execute(
        text(
            "SELECT COUNT(*) FROM orphaned_resources "
            "WHERE resource_type = 'gke_cluster' AND status IN ('detected', 'failed')"
        )
    )
    has_orphans = (orphan_result.scalar() or 0) > 0

    if not is_deployed:
        return StackStatus(
            compute_stack=stack,
            compute_deployed=False,
            storage_deployed=storage,
            pubsub_configured=pubsub,
            cluster=None,
            has_orphaned_clusters=has_orphans,
        )

    # Query the cluster control plane for live detail (cloud-selected adapter
    # owns the GKE/EKS read and resolves its own identity).
    try:
        from app.adapters.registry import get_compute_adapter

        detail = await get_compute_adapter().get_cluster_detail()

        pipeline_pool = None
        interactive_pool = None

        for pool in detail.node_pools:
            pool_info = NodePoolStatus(
                name=pool.name,
                machine_type=pool.machine_type,
                min_nodes=pool.min_nodes,
                max_nodes=pool.max_nodes,
                current_nodes=pool.current_nodes,
                desired_nodes=pool.desired_nodes,
                spot=pool.spot,
                status=pool.status,
            )
            # Exact names (both compute modules use them): bioaf-pipeline-head also contains "pipeline".
            if pool.name == PIPELINE_POOL_NAME:
                pipeline_pool = pool_info
            elif pool.name == INTERACTIVE_POOL_NAME:
                interactive_pool = pool_info

        # Fallback if pools not found
        if not pipeline_pool:
            pipeline_pool = NodePoolStatus(
                name="bioaf-pipelines",
                machine_type="unknown",
                min_nodes=0,
                max_nodes=0,
                current_nodes=0,
                spot=False,
                status="UNKNOWN",
            )
        if not interactive_pool:
            interactive_pool = NodePoolStatus(
                name="bioaf-interactive",
                machine_type="unknown",
                min_nodes=0,
                max_nodes=0,
                current_nodes=0,
                spot=False,
                status="UNKNOWN",
            )

        cluster_info = ClusterInfo(
            cluster_name=detail.name,
            status=detail.status,
            node_count=detail.node_count,
            pipeline_pool=pipeline_pool,
            interactive_pool=interactive_pool,
        )

        return StackStatus(
            compute_stack=stack,
            compute_deployed=True,
            storage_deployed=storage,
            pubsub_configured=pubsub,
            cluster=cluster_info,
            has_orphaned_clusters=has_orphans,
        )

    except Exception as exc:
        from app.adapters.kubernetes.cluster_location import ClusterLocationUnknown, classify_provider_failure

        if isinstance(exc, ClusterLocationUnknown):
            reason = "cluster_location_unknown"
        else:
            reason = "provider_denied" if classify_provider_failure(exc) == "denied" else "provider_unavailable"
        logger.error("Failed to query GKE cluster status (%s, error_type=%s)", reason, type(exc).__name__)
        return StackStatus(
            compute_stack=stack,
            compute_deployed=True,
            storage_deployed=storage,
            pubsub_configured=pubsub,
            cluster=None,
            has_orphaned_clusters=has_orphans,
            cluster_unavailable=reason,
        )


async def _deployed_cluster_location(session: AsyncSession) -> str | None:
    """Where the deployed GKE cluster is, for recording it as an orphan.

    The recorded location, else discovered through the compute adapter, else None (unknown).
    Never the installation default: probing a guessed region reports NOT_FOUND, which recovery
    would read as "already gone" while the cluster keeps running elsewhere.
    """
    recorded = await _read_config(session, "gke_cluster_location")
    if is_gke_location(recorded):
        return recorded
    from app.adapters.registry import get_compute_adapter

    try:
        return await get_compute_adapter().deployed_cluster_location()
    except Exception as exc:
        logger.warning(
            "Deployed GKE cluster location unknown (error_type=%s); recording the orphan without one",
            type(exc).__name__,
        )
    return None


async def _read_config(session: AsyncSession, key: str) -> str:
    """Read a single platform_config value, defaulting to 'null'."""
    from app.platform.platform_config_service import PlatformConfigService

    val = await PlatformConfigService.get(session, key)
    return val if val is not None else "null"


async def _set_config(session: AsyncSession, key: str, value: str) -> None:
    """Upsert a platform_config key."""
    from app.platform.platform_config_service import PlatformConfigService

    await PlatformConfigService.set(session, key, value)


async def _run_module(
    session: AsyncSession,
    user_id: int,
    module_name: str,
    retryable: Callable[[str], bool] | None = None,
) -> AsyncGenerator[TerraformProgressEvent, None]:
    """Run plan + apply for a Terraform module, yielding progress events.

    Commits the finished plan so pollers can see it; the apply only flushes. An
    interrupted plan is flushed too, and the session owner commits it, so this
    never commits work the caller left pending.

    This is the real implementation. Tests mock this function.
    """
    try:
        run = await TerraformExecutor.run_plan(session, user_id, module_name=module_name)
    except asyncio.CancelledError:
        # Connection dropped during plan -- mark any active run as failed
        logger.warning("Plan cancelled for module %s (client disconnected)", module_name)
        await _mark_plan_interrupted(session, module_name)
        yield TerraformProgressEvent(event_type=INTERRUPTED_EVENT)
        return
    await session.commit()

    if run.status != "awaiting_confirmation":
        yield TerraformProgressEvent(
            event_type="apply_error",
            message=run.error_message or f"Plan failed for {module_name}",
        )
        return

    async with aclosing(TerraformExecutor.run_apply(session, run.id, user_id, retryable=retryable)) as events:
        async for event in events:
            yield event


async def _mark_plan_interrupted(session: AsyncSession, module_name: str) -> None:
    """Fail the module's active run, if the interrupted transaction allows it."""
    with anyio.CancelScope(shield=True):
        try:
            await session.execute(
                text("""
                UPDATE terraform_runs
                SET status = 'failed',
                    error_message = :message,
                    completed_at = now()
                WHERE status IN ('planning', 'applying')
                  AND module_name = :mod
                """).bindparams(mod=module_name, message=RUN_INTERRUPTED_MESSAGE)
            )
            await session.flush()
        except Exception:
            logger.warning("Could not record the interrupted plan for %s", module_name, exc_info=True)


async def _run_destroy(
    session: AsyncSession, user_id: int, module_name: str
) -> AsyncGenerator[TerraformProgressEvent, None]:
    """Run destroy for a Terraform module. Tests mock this function."""
    async with aclosing(TerraformExecutor.run_destroy(session, user_id, module_name)) as events:
        async for event in events:
            yield event


# The image_build apply is retried while IAM propagates the CodeBuild role it creates
# (terraform_cloud.aws_role_not_yet_passable). The role already in state is not recreated.
IMAGE_BUILD_APPLY_ATTEMPTS = 4
IMAGE_BUILD_RETRY_SECONDS = 30.0


def _sleep(seconds: float) -> Awaitable[None]:
    """A pause tests replace."""
    return asyncio.sleep(seconds)


@dataclass
class _PhaseRun:
    """Where one deploy phase started, and what it ended with."""

    progress: StackProgress
    outcome: OperationOutcome = field(default_factory=OperationOutcome)


async def _deploy_phase(
    session: AsyncSession,
    user_id: int,
    module_name: str,
    phase: _PhaseRun,
    *,
    tag_deploy_phase: bool,
    complete_message: str,
    after_apply: Callable[[dict], Awaitable[None]],
    retryable: Callable[[str], bool] | None = None,
) -> AsyncGenerator[TerraformProgressEvent, None]:
    """Run one module, reporting stack totals and filling in ``phase``.

    ``apply_complete`` runs the module's post-hook and becomes ``phase_complete``,
    so the frontend does not treat a module finishing as the end of the stack. An
    interruption is left for deploy_stack to report once restoration has run.
    """
    phase_tagged = not tag_deploy_phase
    async with aclosing(_run_module(session, user_id, module_name, retryable=retryable)) as events:
        async for event in events:
            phase.outcome.observe(event)
            if event.event_type == INTERRUPTED_EVENT:
                continue
            if not phase_tagged:
                await _tag_deploy_phase(session, module_name)
                phase_tagged = True

            phase.progress, shown = reduce_progress(phase.progress, module_name, event)
            if event.event_type == "apply_complete":
                # The apply succeeded: record it whole. If that is cancelled the
                # outcome stays uncertain, which a status check or config sync resolves.
                await record_whole(session, partial(after_apply, event.extra.get("outputs", {})))
                yield TerraformProgressEvent(
                    event_type="phase_complete",
                    message=complete_message,
                    resources_completed=phase.progress.completed,
                    resources_total=phase.progress.planned,
                )
            else:
                yield shown


async def _tag_deploy_phase(session: AsyncSession, module_name: str) -> None:
    await session.execute(
        text("""
        UPDATE terraform_runs SET deploy_phase = :phase
        WHERE module_name = :phase
          AND status IN ('planning', 'applying', 'awaiting_confirmation')
        """).bindparams(phase=module_name)
    )
    await session.flush()


async def _storage_resources(session: AsyncSession) -> str:
    """What the storage module manages on this installation's cloud, for activity summaries."""
    from app.platform.cloud_provider import get_cloud_provider

    return "S3 buckets" if await get_cloud_provider(session) == "aws" else "GCS buckets, Pub/Sub"


async def _after_storage_apply(session: AsyncSession, user_id: int, org_id: int | None, outputs: dict) -> None:
    await persist_outputs(session, outputs, STORAGE_DEPLOY_OUTPUTS, BlankOutputs.SKIP)
    await _set_config(session, "storage_deployed", "true")
    # Storage is now usable; drain queued components that only
    # need the working bucket (notebook + cellxgene image builds
    # can start now while the cluster is still being built).
    await process_queued_components(session)
    await log_action(
        session,
        user_id=user_id,
        entity_type="infrastructure",
        entity_id=0,
        action="deploy_storage",
        details={"module": "storage", "status": "completed"},
    )
    if org_id is not None:
        await ActivityFeedService.add_event(
            session,
            org_id=org_id,
            user_id=user_id,
            event_type="infrastructure.storage_deployed",
            summary=f"Storage infrastructure deployed ({await _storage_resources(session)})",
            entity_type="infrastructure",
            entity_id=0,
            metadata={"module": "storage"},
        )
    await session.flush()


async def _after_image_build_apply(session: AsyncSession, user_id: int, outputs: dict) -> None:
    await persist_outputs(session, outputs, IMAGE_BUILD_OUTPUTS, BlankOutputs.WRITE_NULL)
    await _set_config(session, "aws_image_build_deployed", "true")
    await log_action(
        session,
        user_id=user_id,
        entity_type="infrastructure",
        entity_id=0,
        action="deploy_image_build",
        details={"module": "image_build", "status": "completed"},
    )
    await session.flush()


async def _after_compute_apply(
    session: AsyncSession,
    user_id: int,
    org_id: int | None,
    cloud_provider: str,
    outputs: dict,
) -> None:
    await _set_config(session, "compute_stack", "kubernetes")
    await _set_config(session, "compute_deployed", "true")
    await persist_outputs(session, outputs, COMPUTE_OUTPUTS, BlankOutputs.WRITE_NULL)
    if cloud_provider == "aws":
        await persist_outputs(session, outputs, COMPUTE_AWS_OUTPUTS, BlankOutputs.WRITE_NULL)
    else:
        await persist_outputs(session, outputs, COMPUTE_GCP_OUTPUTS, BlankOutputs.WRITE_NULL)

    # Update kubernetes_cluster component state
    await session.execute(
        text("""
        UPDATE component_states
        SET enabled = true, status = 'running'
        WHERE component_key = 'kubernetes_cluster'
        """)
    )

    # Compute is now usable; flip any cluster-only queued components
    # (nextflow, snakemake, qc_dashboard, meilisearch) to enabled, and
    # flip image-bound components whose images are already built.
    await process_queued_components(session)
    await log_action(
        session,
        user_id=user_id,
        entity_type="infrastructure",
        entity_id=0,
        action="deploy_compute",
        details={"module": "compute", "stack_type": "kubernetes", "status": "completed"},
    )
    if org_id is not None:
        await ActivityFeedService.add_event(
            session,
            org_id=org_id,
            user_id=user_id,
            event_type="infrastructure.compute_deployed",
            summary="Kubernetes cluster and node pools deployed",
            entity_type="infrastructure",
            entity_id=0,
            metadata={"module": "compute", "stack_type": "kubernetes"},
        )
    await session.flush()


async def _record_failed_compute_orphans(session: AsyncSession, attempted_location: str) -> None:
    """Log the expected cluster and its service accounts as orphaned, where the attempt built it."""
    project_id = await _read_config(session, "gcp_project_id")
    region = attempted_location if is_gke_location(attempted_location) else "us-central1"
    org_slug = await _read_config(session, "org_slug")
    suffix = await _read_config(session, "deploy_suffix")
    if suffix and suffix != "null" and org_slug and org_slug != "null":
        cluster_name = f"bioaf-{org_slug}-{suffix}"
        pid = project_id if project_id != "null" else ""
        await OrphanedResourceService.log_resource(
            session,
            resource_type="gke_cluster",
            resource_name=cluster_name,
            gcp_project_id=pid,
            gcp_zone=region,
            stack_uid=suffix,
        )
        # The compute module also creates a service account
        await OrphanedResourceService.log_resource(
            session,
            resource_type="service_account",
            resource_name="bioaf-notebook-runner",
            gcp_project_id=pid,
            stack_uid=suffix,
        )
        await session.flush()


async def deploy_stack(
    session: AsyncSession,
    stack_type: str,
    user_id: int,
    org_id: int | None = None,
    compute_region: str | None = None,
    compute_zone: str | None = None,
) -> AsyncGenerator[TerraformProgressEvent, None]:
    """Deploy a full compute stack (storage + compute).

    Validates pre-conditions, runs storage (if needed), then compute.
    Yields progress events throughout.

    When *compute_region* or *compute_zone* are provided, the compute
    module uses those values instead of the defaults from platform_config.
    Storage always uses the default region.
    """
    # Validate pre-conditions (cloud-aware: GCP credentials flag vs AWS account
    # identity, resolved through the TerraformCloud seam).
    from app.platform.cloud_provider import get_cloud_provider
    from app.platform.platform_config_service import PlatformConfigService
    from app.services.terraform_cloud import get_terraform_cloud

    cloud_provider = await get_cloud_provider(session)
    cloud = get_terraform_cloud(cloud_provider)
    cloud_config = await PlatformConfigService.get_many(session, cloud.config_keys())
    if not cloud.is_configured(cloud_config):
        raise ValidationError(cloud.not_configured_message())

    tf_initialized = await _read_config(session, "terraform_initialized")
    if tf_initialized != "true":
        raise ValidationError("Terraform has not been initialized")

    compute_deployed = await _read_config(session, "compute_deployed")
    if compute_deployed == "true":
        raise ConflictError("Compute stack is already deployed. Teardown first.")

    if stack_type != "kubernetes":
        raise ValidationError(f"Unsupported stack type: {stack_type}")

    storage_deployed = await _read_config(session, "storage_deployed")
    progress = StackProgress()
    # The definitions this deploy applies, captured before anything runs (M17 baselines).
    from app.services import infrastructure_definitions as definitions
    from app.services.infrastructure_operations import current_operation_id

    captured = await definitions.capture(session)

    # Storage is named by its storage generation, persisted before Terraform so
    # a retry resumes the same resources and a deploy after a confirmed destroy
    # gets new names. Compute still takes a fresh deploy suffix per module.
    if storage_deployed != "true":
        await ensure_storage_generation(session)
        await session.commit()

    # Step 1: Deploy storage if needed
    if storage_deployed != "true":
        await _set_config(session, "deploy_suffix", secrets.token_hex(3))
        await session.flush()
        yield TerraformProgressEvent(
            event_type="progress",
            message="Deploying storage infrastructure...",
        )
        storage = _PhaseRun(progress)
        async with aclosing(
            _deploy_phase(
                session,
                user_id,
                "storage",
                storage,
                tag_deploy_phase=True,
                complete_message="Storage deployment complete",
                after_apply=partial(_after_storage_apply, session, user_id, org_id),
            )
        ) as events:
            async for event in events:
                yield event
        progress = storage.progress

        if storage.outcome.failed:
            yield TerraformProgressEvent(
                event_type="stack_error",
                message="Stack deployment failed during storage module",
            )
            return
        if not storage.outcome.succeeded:
            yield TerraformProgressEvent(event_type=INTERRUPTED_EVENT)
            return
        await definitions.record_reconciled(session, captured, "storage", operation_id=current_operation_id())

    # Step 1b (AWS only): deploy the image-build infrastructure (CodeBuild project
    # + its IAM service role). Cloud Build is serverless on GCP, so GCP has no
    # analog and this step never runs there (it is byte-identical on GCP). It needs
    # only storage (deployed above), and unblocks the notebook + cellxgene image
    # builds. Idempotent: skipped once aws_codebuild_project is recorded (cleared on
    # teardown), so a compute redeploy does not re-run it.
    if cloud_provider == "aws":
        already = await _read_config(session, "aws_codebuild_project")
        if not already or already == "null":
            yield TerraformProgressEvent(
                event_type="progress",
                message="Deploying image build infrastructure...",
            )
            for attempt in range(1, IMAGE_BUILD_APPLY_ATTEMPTS + 1):
                image_build = _PhaseRun(progress)
                retry = False
                async with aclosing(
                    _deploy_phase(
                        session,
                        user_id,
                        "image_build",
                        image_build,
                        tag_deploy_phase=False,
                        complete_message="Image build infrastructure deployed",
                        after_apply=partial(_after_image_build_apply, session, user_id),
                        # The last attempt names nothing retryable, so its failure alerts as usual.
                        retryable=aws_role_not_yet_passable if attempt < IMAGE_BUILD_APPLY_ATTEMPTS else None,
                    )
                ) as events:
                    async for event in events:
                        # The executor withheld its failure alert for exactly this event.
                        if event.event_type == "apply_error" and event.extra.get("will_retry"):
                            retry = True
                            continue
                        yield event
                if not retry:
                    break
                logger.warning("Image build apply refused iam:PassRole on its new role (attempt=%d); retrying", attempt)
                yield TerraformProgressEvent(
                    event_type="progress",
                    message="AWS is still setting up the image build role. Trying again shortly...",
                )
                await _sleep(IMAGE_BUILD_RETRY_SECONDS)
            progress = image_build.progress

            if image_build.outcome.failed:
                yield TerraformProgressEvent(
                    event_type="stack_error",
                    message="Stack deployment failed during image build module",
                )
                return
            if not image_build.outcome.succeeded:
                yield TerraformProgressEvent(event_type=INTERRUPTED_EVENT)
                return
            await definitions.record_reconciled(session, captured, "image_build", operation_id=current_operation_id())

    # Step 2: Deploy compute
    # If the user chose a different region/zone for compute, temporarily
    # override the config so _write_tfvars picks up the override values.
    # Restore defaults after deploy completes (success or failure).
    original_region = None
    original_zone = None
    # The region this attempt deploys the cluster in (the module's region variable), kept so a
    # failed attempt's orphan is recorded where it was built, not at the restored default.
    attempted_location = ""
    compute = _PhaseRun(progress)
    interrupted = False
    try:
        # The region/zone override writes gcp_region/gcp_zone and is GCP-specific (the
        # GKE module reads them). On AWS the compute module uses the install's
        # aws_region; a per-deploy region override is not wired yet, so skip this.
        if cloud_provider == "gcp":
            if compute_region:
                original_region = await _read_config(session, "gcp_region")
                await _set_config(session, "gcp_region", compute_region)
                if not compute_zone:
                    from app.gcp_zones import default_zone

                    compute_zone = default_zone(compute_region)
            if compute_zone:
                original_zone = await _read_config(session, "gcp_zone")
                await _set_config(session, "gcp_zone", compute_zone)
            attempted_location = await _read_config(session, "gcp_region")

        new_suffix = secrets.token_hex(3)
        await _set_config(session, "deploy_suffix", new_suffix)
        # On AWS, pin a stable compute_stack_uid so a retry after a failed deploy
        # RESUMES the same-named resources instead of destroying + recreating them
        # under a fresh suffix (which is what bit a failed EKS deploy: the retry's new
        # suffix made terraform plan a full destroy of the half-built cluster). The
        # storage path already pins storage_stack_uid for the same reason. This is an
        # AWS-only divergence on purpose: GCP intentionally regenerates the suffix each
        # deploy to dodge soft-deleted-resource name collisions on redeploy (GCS/IAM
        # soft-delete for ~30d), whereas AWS names are immediately reusable, so pinning
        # is both safe and correct there. GCP is untouched (it never sets
        # compute_stack_uid, so it keeps falling back to the regenerated deploy_suffix).
        if cloud_provider == "aws":
            existing_compute_uid = await _read_config(session, "compute_stack_uid")
            if not existing_compute_uid or existing_compute_uid == "null":
                await _set_config(session, "compute_stack_uid", new_suffix)
        await session.flush()

        # Pre-flight: probe regional zones for e2-medium capacity. The GKE
        # default node pool that gets created (and immediately removed) at
        # cluster bootstrap has no autoscaling and no location_policy, so a
        # per-zone stockout hangs CREATE_CLUSTER for ~70 minutes. By picking
        # one healthy zone here and pinning the cluster's node_locations to
        # it, we contain the failure surface to a single zone we have just
        # observed to have capacity. The real node pools override
        # node_locations per-pool, so the cluster stays regional.
        #
        # This is GCP-specific (GCE capacity + the GKE default-pool failure mode).
        # The EKS module places node groups across two AZs with no throwaway default
        # pool, so AWS skips the probe entirely.
        if cloud_provider == "gcp":
            yield TerraformProgressEvent(
                event_type="progress",
                message="Checking GCE zone capacity for cluster bootstrap...",
            )
            try:
                selected_zone = await _select_default_pool_zone(session, compute_region)
            except AllZonesExhaustedError as exc:
                logger.warning("Zone capacity probe found no available zone: %s", exc)
                yield TerraformProgressEvent(
                    event_type="stack_error",
                    message=(
                        "GCE capacity probe found no zone in the region with capacity for "
                        "cluster bootstrap. Wait a few minutes for capacity to free up and "
                        f"redeploy. Details: {exc}"
                    ),
                )
                return

            await _set_config(session, "gke_default_pool_zone", selected_zone)
            await session.flush()
            yield TerraformProgressEvent(
                event_type="progress",
                message=f"Selected zone {selected_zone} for cluster bootstrap (has capacity).",
            )

        yield TerraformProgressEvent(
            event_type="progress",
            message="Deploying compute infrastructure...",
        )
        async with aclosing(
            _deploy_phase(
                session,
                user_id,
                "compute",
                compute,
                tag_deploy_phase=True,
                complete_message="Compute deployment complete",
                after_apply=partial(_after_compute_apply, session, user_id, org_id, cloud_provider),
            )
        ) as events:
            async for event in events:
                yield event
    except asyncio.CancelledError:
        logger.warning("Compute deploy interrupted")
        interrupted = True
    finally:
        # Restore on every exit, including cancellation and closure. This is a
        # flush: an owner that rolls back an unexpected error discards it, and an
        # override an earlier commit persisted then stays (deferred D2 work).
        await _restore_compute_location(session, original_region, original_zone)

    progress = compute.progress

    if interrupted or not (compute.outcome.succeeded or compute.outcome.failed):
        yield TerraformProgressEvent(event_type=INTERRUPTED_EVENT)
        return

    if compute.outcome.failed:
        await _record_failed_compute_orphans(session, attempted_location)
        yield TerraformProgressEvent(
            event_type="stack_error",
            message="Stack deployment failed during compute module. Storage buckets preserved.",
        )
        return

    # AWS post-compute: install the in-cluster Cluster Autoscaler. EKS managed
    # node groups do NOT pod-autoscale natively (GKE's control plane does), so
    # without this a launched pipeline/notebook pod that targets a scaled-to-zero
    # pool sits Pending forever and nothing scales a node up. Best-effort: the
    # cluster IS deployed at this point, so a CA hiccup must not roll it back --
    # surface a clear warning and leave it retryable (the install is idempotent).
    # GCP autoscales node pools natively, so this is skipped there entirely.
    if cloud_provider == "aws":
        yield TerraformProgressEvent(
            event_type="progress",
            message="Installing cluster autoscaler...",
        )
        try:
            ca_status = await _ensure_aws_cluster_autoscaler(session)
            await session.flush()
            yield TerraformProgressEvent(
                event_type="progress",
                message=f"Cluster autoscaler {ca_status}.",
            )
        except Exception as exc:
            logger.exception("Cluster autoscaler install failed")
            yield TerraformProgressEvent(
                event_type="progress",
                message=(
                    f"Warning: cluster autoscaler install failed ({exc}). The cluster is "
                    "deployed, but pipelines and notebooks cannot scale nodes until it is "
                    "installed; re-running the compute deploy will retry it (idempotent)."
                ),
            )

    await definitions.record_reconciled(session, captured, "compute", operation_id=current_operation_id())
    await definitions.refresh_notice(session)
    yield TerraformProgressEvent(
        event_type="stack_complete",
        message="Stack deployment complete",
        resources_completed=progress.completed,
        resources_total=progress.planned,
    )


async def _restore_compute_location(
    session: AsyncSession,
    original_region: str | None,
    original_zone: str | None,
) -> None:
    """Put back the default region/zone after a compute override."""
    with anyio.CancelScope(shield=True):
        try:
            if original_region is not None:
                await _set_config(session, "gcp_region", original_region)
            if original_zone is not None:
                await _set_config(session, "gcp_zone", original_zone)
        except Exception:
            logger.exception("Could not restore the default compute location")


async def _ensure_aws_cluster_autoscaler(session: AsyncSession) -> str:
    """Install/refresh the EKS in-cluster Cluster Autoscaler from platform_config.

    Reads the CA's IRSA role ARN (terraform output, captured at compute apply),
    the cluster name, and the region, then delegates the actual kube-system apply
    to the compute adapter (which owns the cluster connection + the k8s SDK).
    Returns a short status word for the progress message. Raises on a real apply
    failure so the caller can surface it; returns ``skipped`` when the role ARN is
    absent (e.g. a cluster deployed before this feature -- nothing to install).
    """
    from app.adapters.registry import get_compute_adapter
    from app.platform.platform_config_service import PlatformConfigService

    cfg = await PlatformConfigService.get_many(
        session,
        ["cluster_autoscaler_role_arn", "gke_cluster_name", "aws_region", "cluster_autoscaler_image"],
    )
    role_arn = cfg.get("cluster_autoscaler_role_arn")
    if not role_arn or role_arn == "null":
        logger.warning("No cluster_autoscaler_role_arn in platform_config; skipping CA install")
        return "skipped (no role ARN output)"

    region = cfg.get("aws_region")
    image = cfg.get("cluster_autoscaler_image")
    await get_compute_adapter().ensure_cluster_autoscaler(
        role_arn=role_arn,
        cluster_name=(cfg.get("gke_cluster_name") or ""),
        region=(region if region and region != "null" else ""),
        image=(image if image and image != "null" else None),
    )
    return "installed"


async def teardown_stack(
    session: AsyncSession,
    user_id: int,
    org_id: int | None = None,
) -> AsyncGenerator[TerraformProgressEvent, None]:
    """Teardown the compute stack (preserves storage).

    Destroys the compute module and clears GKE config from platform_config.
    """
    compute_deployed = await _read_config(session, "compute_deployed")
    if compute_deployed != "true":
        raise StateError("Compute stack is not deployed")

    yield TerraformProgressEvent(
        event_type="progress",
        message="Tearing down compute infrastructure...",
    )

    outcome = OperationOutcome()
    terraform_started = True
    async with aclosing(_run_destroy(session, user_id, "compute")) as events:
        async for event in events:
            outcome.observe(event)
            if event.event_type == "apply_error" and (event.extra or {}).get("terraform_started") is False:
                terraform_started = False
            if event.event_type != INTERRUPTED_EVENT:
                yield event

    if outcome.failed and not terraform_started:
        # Stopped before Terraform started (EKS viewer load balancers not confirmed removed): nothing was
        # destroyed, so the cluster is not orphaned. The teardown can be retried.
        yield TerraformProgressEvent(event_type="stack_error", message="Teardown failed")
        return

    if outcome.failed:
        # Log the cluster and its service accounts as orphaned
        project_id = await _read_config(session, "gcp_project_id")
        region = await _deployed_cluster_location(session)
        cluster_name = await _read_config(session, "gke_cluster_name")
        if cluster_name and cluster_name != "null":
            pid = project_id if project_id != "null" else ""
            uid = cluster_name.rsplit("-", 1)[-1]
            await OrphanedResourceService.log_resource(
                session,
                resource_type="gke_cluster",
                resource_name=cluster_name,
                gcp_project_id=pid,
                gcp_zone=region,
                stack_uid=uid,
            )
            await OrphanedResourceService.log_resource(
                session,
                resource_type="service_account",
                resource_name="bioaf-notebook-runner",
                gcp_project_id=pid,
                stack_uid=uid,
            )
            await session.flush()

        yield TerraformProgressEvent(
            event_type="stack_error",
            message="Teardown failed",
        )
        return

    if not outcome.succeeded:
        # The cluster may or may not still exist, so keep what identifies it.
        yield TerraformProgressEvent(event_type=INTERRUPTED_EVENT)
        return

    # Clear GKE config
    await _set_config(session, "compute_deployed", "false")
    for key in COMPUTE_TEARDOWN_CLEARED_KEYS:
        await _set_config(session, key, "null")

    # Update kubernetes_cluster component state
    await session.execute(
        text("""
        UPDATE component_states
        SET enabled = false, status = 'disabled'
        WHERE component_key = 'kubernetes_cluster'
        """)
    )

    await log_action(
        session,
        user_id=user_id,
        entity_type="infrastructure",
        entity_id=0,
        action="teardown_compute",
        details={"module": "compute", "status": "completed"},
    )
    if org_id is not None:
        await ActivityFeedService.add_event(
            session,
            org_id=org_id,
            user_id=user_id,
            event_type="infrastructure.compute_teardown",
            summary="Kubernetes cluster and node pools destroyed",
            entity_type="infrastructure",
            entity_id=0,
            metadata={"module": "compute"},
        )
    from app.services import infrastructure_definitions as definitions

    await definitions.forget(session, "compute")
    await definitions.refresh_notice(session)
    await session.flush()

    yield TerraformProgressEvent(
        event_type="stack_complete",
        message="Teardown complete",
    )


class PartialEmptyError(Exception):
    """Emptying a bucket stopped after ``deleted`` stored entries were confirmed deleted."""

    def __init__(self, deleted: int, cause: BaseException):
        super().__init__(f"emptying stopped after {deleted} objects")
        self.deleted = deleted
        self.cause = cause


class VersionsRefused(Exception):
    """The provider declined to delete ``count`` stored entries (retention, object lock, permission)."""

    def __init__(self, count: int):
        super().__init__(f"{count} stored versions refused")
        self.count = count


class StillNotEmpty(Exception):
    """Every pass still listed entries whose deletion could not be confirmed."""

    def __init__(self, remaining: int):
        super().__init__(f"{remaining} stored versions remained after the last pass")
        self.remaining = remaining


class OwnershipLost(Exception):
    """The bucket's identity was not established when bioAF was about to delete from it."""

    def __init__(self, health):
        super().__init__(f"bucket identity is {getattr(health, 'value', health)}")
        self.health = health


class EmptyingTimedOut(Exception):
    """One emptying attempt reached its time limit; confirmed progress is kept for the next run."""


# Full listing passes per emptying attempt. A pass lists the bucket from its start and deletes every
# entry listed; the bucket counts as empty only when a whole pass lists nothing. Normally that is
# the second pass; the others re-list entries whose deletion was unconfirmed or that appeared since.
_EMPTY_PASSES = 4
# Entries per tracked deletion unit (intent record, provider call, outcome record).
_DELETE_CHUNK = 100
# One emptying attempt stops here, keeping its confirmed progress; running Destroy Storage again
# continues. Checked before each deletion unit.
_EMPTY_DEADLINE_SECONDS = 30 * 60


# One readability check (a provider read) gives up after this long; the check stays pending.
_READABILITY_TIMEOUT_SECONDS = 30


def _clock() -> float:
    return time.monotonic()


async def _store_of(session: AsyncSession, bucket_name: str) -> str | None:
    for config_key in STORAGE_BUCKETS_TO_EMPTY:
        if await _read_config(session, config_key) == bucket_name:
            return config_key.removesuffix("_bucket_name")
    return None


async def _require_owned(session: AsyncSession, store: str | None, bucket_name: str) -> None:
    """The existing storage-identity check, repeated at each destructive boundary.

    A bucket deleted and recreated under the same name, or one whose evidence cannot be read now,
    is never deleted from, whatever the check before emptying began found.
    """
    from app.services import storage_identity
    from app.services.storage_identity import StoreHealth

    if store is None:
        raise OwnershipLost(StoreHealth.NOT_CONFIRMED)
    report = await storage_identity.inspect_bucket(session, store, bucket_name)
    if report.health is not StoreHealth.AVAILABLE:
        raise OwnershipLost(report.health)


_QUEUE_FILE_CHECKS = text(
    "INSERT INTO storage_file_reconciliations (bucket_name, storage_uri, state) "
    "SELECT DISTINCT :bucket, storage_uri, 'pending' FROM files WHERE storage_uri = ANY(:uris) "
    "ON CONFLICT (bucket_name, storage_uri) DO UPDATE SET state = 'pending', updated_at = now()"
)


async def _queue_file_checks(record: AsyncSession, bucket_name: str, uris) -> None:
    """Files stored at keys a confirmed deletion changed: their readability must be checked again.

    Any deletion can change what is readable at a key (removing the current version can expose an
    older one on S3; removing a delete marker exposes the version under it), so each is queued, in
    the caller's transaction, separately from the physical deletion it follows.
    """
    if uris:
        await record.execute(_QUEUE_FILE_CHECKS.bindparams(bucket=bucket_name, uris=sorted(set(uris))))


async def _reconcile_files(adapter, bucket_name: str, deadline: float, uris: list[str] | None = None) -> None:
    """Bring each queued File's ``storage_deleted`` in line with what is readable at its key now.

    Nothing readable: the Files still recorded as stored are marked deleted, and remembered as marked
    by this teardown. Readable again (a later deletion exposed a retained version): exactly the Files
    this teardown marked are unmarked. A check that cannot be answered stays pending and is retried
    by a later pass or run; it is never recorded as loss. Works a bounded chunk at a time within the
    attempt's deadline. With ``uris``, only those keys' checks are worked (one deletion unit's own).
    """
    from sqlalchemy import select, update

    from app import database
    from app.adapters.models import StorageObjectNotFound
    from app.models.file import File
    from app.models.storage_version_deletion import StorageFileReconciliation as Check

    last_id = 0
    while True:
        async with database.async_session_factory() as record:
            checks = (
                (
                    await record.execute(
                        select(Check)
                        .where(
                            Check.bucket_name == bucket_name,
                            Check.state == "pending",
                            Check.id > last_id,
                            *([Check.storage_uri.in_(uris)] if uris is not None else []),
                        )
                        .order_by(Check.id)
                        .limit(_DELETE_CHUNK)
                    )
                )
                .scalars()
                .all()
            )
            if not checks:
                return
            last_id = checks[-1].id
            for check in checks:
                # The budget is checked before every provider read, and each read is bounded by what
                # is left of it: checks not reached stay pending, and what was done is kept.
                remaining = deadline - _clock()
                if remaining <= 0:
                    await record.commit()
                    raise EmptyingTimedOut()
                try:
                    await asyncio.wait_for(
                        adapter.object_identity(check.storage_uri),
                        timeout=min(_READABILITY_TIMEOUT_SECONDS, remaining),
                    )
                    readable = True
                except StorageObjectNotFound:
                    readable = False
                except Exception as exc:  # noqa: BLE001 - unknown (or timed out) is never recorded as loss
                    logger.info(
                        "Could not check whether a stored file is still readable (error_type=%s)", type(exc).__name__
                    )
                    continue
                marked = [int(i) for i in (check.marked_file_ids or [])]
                if readable:
                    if marked:
                        await record.execute(update(File).where(File.id.in_(marked)).values(storage_deleted=False))
                    check.marked_file_ids = []
                else:
                    newly = (
                        (
                            await record.execute(
                                update(File)
                                .where(File.storage_uri == check.storage_uri, File.storage_deleted.is_(False))
                                .values(storage_deleted=True)
                                .returning(File.id)
                            )
                        )
                        .scalars()
                        .all()
                    )
                    check.marked_file_ids = sorted(set(marked) | set(newly))
                check.state = "done"
            await record.commit()


async def _record_intent(bucket_name: str, entries, pass_token: str, operation_id: int | None) -> None:
    """Record each entry as pending before the provider is asked to delete it (committed)."""
    from sqlalchemy import func
    from sqlalchemy.dialects.postgresql import insert

    from app import database
    from app.models.storage_version_deletion import StorageVersionDeletion

    stmt = insert(StorageVersionDeletion).values(
        [
            {
                "operation_id": operation_id,
                "bucket_name": bucket_name,
                "storage_uri": e.uri,
                "version": e.version,
                "kind": e.kind.value,
                "size_bytes": e.size_bytes,
                "outcome": "pending",
                "pass_token": pass_token,
            }
            for e in entries
        ]
    )
    stmt = stmt.on_conflict_do_update(
        constraint="uq_storage_version_deletions_entry",
        set_={
            "operation_id": stmt.excluded.operation_id,
            "kind": stmt.excluded.kind,
            "size_bytes": stmt.excluded.size_bytes,
            "outcome": "pending",
            "reason": None,
            "pass_token": stmt.excluded.pass_token,
            "updated_at": func.now(),
        },
    )
    async with database.async_session_factory() as record:
        await record.execute(stmt)
        await record.commit()


async def _record_listed(bucket_name: str, entries, pass_token: str) -> None:
    """Entries a pass listed but did not ask to delete (deferred) were observed present: an earlier
    unconfirmed deletion of one of them must not be confirmed by this pass's absence check."""
    from app import database

    if not entries:
        return
    async with database.async_session_factory() as record:
        await record.execute(
            text(
                "UPDATE storage_version_deletions SET pass_token = :token, updated_at = now() "
                "WHERE bucket_name = :bucket AND outcome IN ('pending', 'unknown') "
                "AND (storage_uri, version) IN (SELECT * FROM unnest(CAST(:uris AS text[]), CAST(:versions AS text[])))"
            ).bindparams(
                token=pass_token,
                bucket=bucket_name,
                uris=[e.uri for e in entries],
                versions=[e.version for e in entries],
            )
        )
        await record.commit()


async def _record_outcomes(bucket_name: str, results) -> None:
    """Record each entry's outcome, and queue a readability check for every key a deletion changed."""
    from app import database
    from app.adapters.models import VersionDeleteOutcome

    async with database.async_session_factory() as record:
        await record.execute(
            text(
                "UPDATE storage_version_deletions SET outcome = :outcome, reason = :reason, updated_at = now() "
                "WHERE bucket_name = :bucket AND storage_uri = :uri AND version = :version"
            ),
            [
                {
                    "outcome": r.outcome.value,
                    "reason": (r.reason or None) and r.reason[:64],
                    "bucket": bucket_name,
                    "uri": r.version.uri,
                    "version": r.version.version,
                }
                for r in results
            ],
        )
        await _queue_file_checks(
            record, bucket_name, [r.version.uri for r in results if r.outcome is VersionDeleteOutcome.DELETED]
        )
        await record.commit()


async def _reconcile_absent(bucket_name: str, pass_token: str, deadline: float) -> int:
    """Pending or unknown entries a complete pass did not list are gone: confirm them once.

    A version, once absent, never returns, and a complete listing lists every entry present
    throughout it, so an entry recorded before this pass and not listed by it was deleted (by a
    call whose reply was lost, or before a restart). Works a bounded chunk at a time within the
    attempt's deadline; each chunk's confirmation and readability queueing commit together. Returns
    how many were confirmed.
    """
    from app import database

    confirmed, last_id = 0, 0
    while True:
        async with database.async_session_factory() as record:
            rows = (
                await record.execute(
                    text(
                        "SELECT id, storage_uri FROM storage_version_deletions WHERE bucket_name = :bucket "
                        "AND outcome IN ('pending', 'unknown') AND pass_token IS DISTINCT FROM :token "
                        "AND id > :last ORDER BY id LIMIT :limit"
                    ).bindparams(bucket=bucket_name, token=pass_token, last=last_id, limit=_DELETE_CHUNK)
                )
            ).all()
            if not rows:
                break
            if _clock() > deadline:  # checked only when there is work: a no-op uses no time budget
                raise EmptyingTimedOut()
            last_id = rows[-1][0]
            await record.execute(
                text(
                    "UPDATE storage_version_deletions SET outcome = 'deleted', updated_at = now() "
                    "WHERE id = ANY(:ids) AND outcome IN ('pending', 'unknown')"
                ).bindparams(ids=[row_id for row_id, _uri in rows])
            )
            await _queue_file_checks(record, bucket_name, [uri for _id, uri in rows])
            await record.commit()
        confirmed += len(rows)
    if confirmed:
        logger.info(
            "Confirmed %d earlier unconfirmed deletions in bucket %s by listing it again", confirmed, bucket_name
        )
    return confirmed


async def _confirmed_deletions(session: AsyncSession, bucket_name: str) -> int:
    """Stored versions confirmed deleted from this bucket so far, across every run."""
    return (
        await session.execute(
            text(
                "SELECT count(*) FROM storage_version_deletions WHERE bucket_name = :bucket AND outcome = 'deleted'"
            ).bindparams(bucket=bucket_name)
        )
    ).scalar_one()


async def _empty_storage_bucket(session: AsyncSession, bucket_name: str) -> int:
    """Delete every stored entry from a bucket: current objects, historical versions and S3 delete markers.

    Returns the number of entries confirmed deleted by this call. Routes through the storage
    adapter's versioned listing and targeted deletion, a page at a time and a bounded chunk per
    deletion unit, so memory stays bounded. Each listing pass restarts from the beginning;
    emptiness is declared only when a full pass lists nothing.

    Each deletion unit runs tracked (it finishes even if the destroy is cancelled): it rechecks the
    bucket's ownership, records every entry as pending, asks the provider, then records each
    outcome and queues a readability check for each key a deletion changed. The checks then set a
    File's ``storage_deleted`` from what is readable at its key, in either direction, and are retried
    until answered. An unknown outcome (or a restart before recording) stays pending until a later
    complete pass shows the entry gone, and is then counted once.

    Raises ``PartialEmptyError`` carrying the confirmed count, with ``VersionsRefused`` when the
    provider declined entries, ``StillNotEmpty`` after the last pass, ``OwnershipLost`` when the
    bucket's identity is no longer established, ``EmptyingTimedOut`` at the attempt's time limit,
    or the listing's own error (a denied listing is never an empty bucket).
    """
    import uuid

    from app.adapters.models import VersionDeleteOutcome
    from app.adapters.registry import get_storage_adapter
    from app.adapters.storage import workers
    from app.services.infrastructure_operations import current_operation_id

    adapter = get_storage_adapter()
    uri_prefix = adapter.build_uri(bucket_name, "")
    store = await _store_of(session, bucket_name)
    operation_id = current_operation_id()
    deadline = _clock() + _EMPTY_DEADLINE_SECONDS

    async def delete_and_record(entries, pass_token: str):
        # One unit: intent, the deletions, and their durable record finish together even if the
        # destroy is cancelled while the provider call runs, and the operation cannot settle in between.
        await _record_intent(bucket_name, entries, pass_token, operation_id)
        results = await adapter.delete_object_versions(entries)
        await _record_outcomes(bucket_name, results)
        # The unit's own byte loss is recorded before it ends, so a cancelled destroy never settles
        # between a confirmed deletion and its File record. Unanswered checks stay pending.
        deleted = sorted({r.version.uri for r in results if r.outcome is VersionDeleteOutcome.DELETED})
        if deleted:
            await _reconcile_files(adapter, bucket_name, deadline, deleted)
        return results

    deleted = 0
    try:
        # Readability checks an earlier run could not answer are retried first.
        await _reconcile_files(adapter, bucket_name, deadline)
        listed = refused = 0
        # Entries whose version could name an entry of a recreated bucket with this name (S3's null
        # version) are deleted only once a pass finds nothing else, one per unit, each right after
        # its own ownership check (the adapter also reads each back first). Turning to them does not
        # use up a pass.
        unbound_phase = False
        listed_any = False
        attempt = 0
        while attempt < _EMPTY_PASSES:
            pass_token = f"{operation_id or 0}:{uuid.uuid4().hex[:16]}"
            listed, refused, unknown, deferred, token = 0, 0, 0, 0, None
            while True:
                if listed_any and _clock() > deadline:
                    # Checked between pages too: a page with only deferred entries starts no unit.
                    raise EmptyingTimedOut()
                page = await adapter.list_object_versions(uri_prefix, page_token=token)
                listed_any = True
                listed += len(page.versions)
                bound = [e for e in page.versions if e.incarnation_bound]
                unbound = [e for e in page.versions if not e.incarnation_bound]
                units = [bound[at : at + _DELETE_CHUNK] for at in range(0, len(bound), _DELETE_CHUNK)]
                if unbound_phase:
                    units += [[e] for e in unbound]
                else:
                    deferred += len(unbound)
                    await _record_listed(bucket_name, unbound, pass_token)
                for chunk in units:
                    if _clock() > deadline:
                        raise EmptyingTimedOut()
                    await _require_owned(session, store, bucket_name)
                    for result in await workers.track("delete and record", delete_and_record(chunk, pass_token)):
                        if result.outcome is VersionDeleteOutcome.DELETED:
                            deleted += 1
                        elif result.outcome is VersionDeleteOutcome.REFUSED:
                            refused += 1
                        else:
                            unknown += 1
                if page.next_page_token is not None and page.next_page_token == token:
                    # A listing that does not advance would loop forever: an error, never "empty".
                    raise RuntimeError("the provider's version listing did not advance")
                token = page.next_page_token
                if token is None:
                    break
            # A complete pass: earlier unconfirmed deletions it did not list are confirmed now.
            deleted += await _reconcile_absent(bucket_name, pass_token, deadline)
            await _reconcile_files(adapter, bucket_name, deadline)
            if listed == 0:
                await session.flush()
                return deleted
            attempted = listed - deferred
            if attempted == 0:
                # Only entries that wait for the end remain: delete them in the next pass.
                unbound_phase = True
                continue
            if refused == attempted:
                # Everything bioAF could delete was refused: another pass would meet only those entries.
                # A refusal can also mean the name now belongs to someone else (S3 refuses a call
                # naming the wrong account): that is reported as lost ownership, not retention.
                await _require_owned(session, store, bucket_name)
                raise VersionsRefused(refused)
            if unknown and attempt < _EMPTY_PASSES - 1:
                # A throttled or failing provider: pause before listing again (1, 2, 4 s).
                await asyncio.sleep(min(2**attempt, 10))
            attempt += 1
        await _require_owned(session, store, bucket_name)
        if refused:
            raise VersionsRefused(refused)
        raise StillNotEmpty(listed)
    except Exception as exc:
        await session.flush()
        raise PartialEmptyError(deleted, exc) from exc


async def _soft_delete_retention(bucket_name: str) -> int | None:
    """The provider's recovery window for data deleted from this bucket; None when it cannot be read."""
    from app.adapters.registry import get_storage_adapter

    adapter = get_storage_adapter()
    try:
        return await adapter.soft_delete_retention_seconds(adapter.build_uri(bucket_name, ""))
    except Exception as exc:  # noqa: BLE001 - unknown is disclosed as unknown, never as none
        logger.info(
            "Could not read the soft-delete policy of bucket %s (error_type=%s)", bucket_name, type(exc).__name__
        )
        return None


def _step(key: str, label: str, state: str, detail: str | None = None) -> TerraformProgressEvent:
    return TerraformProgressEvent(
        event_type="step", message=label, extra={"key": key, "label": label, "state": state, "detail": detail}
    )


def _stopped(message: str, *, category: str, step_detail: str | None = None, **effects) -> TerraformProgressEvent:
    extra: dict = {"category": category, "effects": effects}
    if step_detail is not None:
        extra["step_detail"] = step_detail
    return TerraformProgressEvent(event_type="stack_error", message=message, extra=extra)


_RESUME = "It continues from where it stopped. Uploads remain paused until you run it again or choose Allow uploads."
_EMPTY_ATTEMPTS = 3


async def _provider_name(session: AsyncSession) -> str:
    from app.platform.cloud_provider import get_cloud_provider

    return "AWS" if await get_cloud_provider(session) == "aws" else "Google Cloud"


async def _mark_bucket_deleted(session: AsyncSession, bucket_name: str) -> int:
    """Record byte loss for the files stored in one emptied or absent bucket. Metadata stays."""
    from app.adapters.registry import get_storage_adapter

    prefix = get_storage_adapter().build_uri(bucket_name, "")
    result = await session.execute(
        text(
            "UPDATE files SET storage_deleted = true WHERE storage_deleted = false AND storage_uri LIKE :prefix"
        ).bindparams(prefix=prefix.replace("%", r"\%").replace("_", r"\_") + "%")
    )
    await session.flush()
    return result.rowcount or 0


_ACTIVITIES = {
    "thumbnail": "Saving a plot thumbnail",
    "QC metrics cache": "Saving QC results",
    "data export": "Creating a data export",
    "environment build context": "Preparing an environment build",
    "environment definition": "Preparing an environment build",
    "reference import": "Importing reference data",
}


def _activities(writers) -> list[dict]:
    """bioAF's own background work still writing, by activity (W6)."""
    return [
        {"activity": _ACTIVITIES.get(w.filename, "Saving files"), "started_at": w.started_at.isoformat()}
        for w in sorted(writers, key=lambda w: w.started_at)
    ]


def _retry_after(writers) -> str | None:
    """When every blocking upload is expected to have settled, if bioAF can say.

    Only when each one has a known settlement time: an upload still sending finishes when it
    finishes, and one bioAF lost track of needs an administrator.
    """
    times = [w.settles_after for w in writers]
    if not times or any(t is None for t in times):
        return None
    return max(times).isoformat()


async def _unconfirmed_writers(session: AsyncSession, writers) -> list[dict]:
    """Uploads bioAF could not settle with the provider: an administrator may release them."""
    from sqlalchemy import select

    from app.models.user import User

    unconfirmed = [w for w in writers if w.needs_release]
    user_ids = {w.user_id for w in unconfirmed if w.user_id is not None}
    names = (
        dict((await session.execute(select(User.id, User.name).where(User.id.in_(user_ids)))).all()) if user_ids else {}
    )
    return [
        {
            "upload_id": w.upload_id,
            "reference": w.reference,
            "filename": w.filename,
            "user_id": w.user_id,
            "name": names.get(w.user_id),
            "started_at": w.started_at.isoformat(),
        }
        for w in unconfirmed
    ]


async def _writers_summary(session: AsyncSession, writers) -> list[dict]:
    """M11's list: who is uploading, how many files, into which experiment, since when."""
    from sqlalchemy import select

    from app.models.experiment import Experiment
    from app.models.user import User

    groups: dict[tuple, dict] = {}
    for w in writers:
        key = (w.user_id, w.experiment_id)
        group = groups.setdefault(
            key,
            {
                "user_id": w.user_id,
                "experiment_id": w.experiment_id,
                "files": 0,
                "started_at": w.started_at,
            },
        )
        group["files"] += 1
        group["started_at"] = min(group["started_at"], w.started_at)
    user_ids = {g["user_id"] for g in groups.values() if g["user_id"] is not None}
    exp_ids = {g["experiment_id"] for g in groups.values() if g["experiment_id"] is not None}
    names = (
        dict((await session.execute(select(User.id, User.name).where(User.id.in_(user_ids)))).all()) if user_ids else {}
    )
    experiments = (
        dict((await session.execute(select(Experiment.id, Experiment.name).where(Experiment.id.in_(exp_ids)))).all())
        if exp_ids
        else {}
    )
    return [
        {
            **g,
            "name": names.get(g["user_id"]),
            "experiment": experiments.get(g["experiment_id"]),
            "started_at": g["started_at"].isoformat(),
        }
        for g in groups.values()
    ]


async def destroy_storage(
    session: AsyncSession,
    user_id: int,
    org_id: int | None = None,
) -> AsyncGenerator[TerraformProgressEvent, None]:
    """Destroy the storage module (buckets + Pub/Sub) safely and retryably (D3, D5; mockups M7, M8, M11).

    Before deleting anything: every configured bucket must be this installation's (or confirmed
    absent), new uploads are paused, and running uploads get 30 seconds to finish; any that remain
    or cannot be confirmed stop the destroy with nothing deleted. A bucket the provider confirms does
    not exist counts as already removed. A refused or failing bucket stops the destroy with what was
    done recorded; running it again continues from there. Only a confirmed destroy clears the storage
    configuration, retires the storage generation and reopens uploads.
    """
    from app import database
    from app.services import storage_identity
    from app.services.infrastructure_operations import current_operation_id
    from app.services.storage_identity import StoreHealth
    from app.services.storage_write_admission import drain, pause_writes

    compute_deployed = await _read_config(session, "compute_deployed")
    if compute_deployed == "true":
        raise StateError("Cannot destroy storage while compute stack is deployed. Teardown compute first.")

    storage_deployed = await _read_config(session, "storage_deployed")
    if storage_deployed != "true":
        raise StateError("Storage is not deployed.")

    provider = await _provider_name(session)
    buckets: list[tuple[str, str]] = []
    for config_key in STORAGE_BUCKETS_TO_EMPTY:
        name = await _read_config(session, config_key)
        if name and name != "null":
            buckets.append((config_key.removesuffix("_bucket_name"), name))

    # Step 1: identity. Destruction acts only on buckets established as this installation's.
    reports = {name: await storage_identity.inspect_bucket(session, store, name) for store, name in buckets}
    await session.commit()
    foreign = [n for n, r in reports.items() if r.health is StoreHealth.WRONG_OWNER]
    unconfirmed = [n for n, r in reports.items() if r.health is StoreHealth.NOT_CONFIRMED]
    if foreign:
        yield _stopped(
            f"{foreign[0]} does not match bioAF's records. bioAF will not change or delete it. Nothing was changed.",
            category="wrong_owner",
        )
        return
    if unconfirmed:
        yield _stopped(
            "Storage destroy is unavailable until an administrator confirms the storage buckets. Nothing was changed.",
            category="not_confirmed",
        )
        return

    # Step 2: pause new uploads, then give running ones 30 seconds to finish.
    yield _step("pause_uploads", "Pausing uploads", "running")
    await pause_writes(session, current_operation_id())
    await session.commit()
    yield _step("pause_uploads", "Pausing uploads", "done")
    yield _step("drain_uploads", "Waiting for uploads to finish", "running")
    remaining = await drain(database.async_session_factory)
    if remaining:
        # Uploads are counted; any whose outcome is still being settled is uncertain. bioAF's own
        # background work is named by activity (W6).
        # A Reference Dataset URL import is bioAF's own work (started for a user), named by activity.
        own_kinds = ("background", "reference_import")
        uploads = [w for w in remaining if w.kind not in own_kinds]
        own_work = [w for w in remaining if w.kind in own_kinds]
        uncertain = any(w.kind == "signed" or w.state != "sending" for w in uploads)
        if own_work and not uploads:
            detail = (
                "bioAF is still saving files. Nothing was deleted. "
                "Try Destroy Storage again when this work has finished."
            )
        elif own_work:
            detail = "Files are still being uploaded or saved. Nothing was deleted."
        elif uncertain:
            detail = "bioAF could not confirm that every upload had finished, so nothing was deleted."
        else:
            detail = (
                f"{len(uploads)} upload{'s were' if len(uploads) != 1 else ' was'} still in progress "
                "after 30 seconds, so nothing was deleted."
            )
        yield _stopped(
            f"{detail} New uploads stay paused until you allow them or run Destroy Storage again.",
            category="uploads_in_progress",
            step_detail=detail,
            uploads=await _writers_summary(session, uploads),
            activities=_activities(own_work),
            retry_after=_retry_after(remaining),
            unconfirmed=await _unconfirmed_writers(session, remaining),
        )
        return
    yield _step("drain_uploads", "Waiting for uploads to finish", "done")

    # Step 3: empty each bucket (buckets have force_destroy=false), recording byte loss as it is confirmed.
    emptied = 0
    removed_outside = 0
    deleted_objects = 0
    # How long the provider keeps the emptied buckets' deleted data recoverable; None: unknown.
    retentions: list[int | None] = []
    for store, bucket_name in buckets:
        key, label = f"empty:{bucket_name}", f"Emptying {bucket_name}"
        report = reports[bucket_name]
        if report.health is StoreHealth.NOT_FOUND:
            yield _step(key, bucket_name, "already_removed", f"{provider} reports this bucket does not exist.")
            await _mark_bucket_deleted(session, bucket_name)
            await session.commit()
            removed_outside += 1
            # Deletions bioAF confirmed in this bucket before it disappeared (for example by a run
            # whose process died after Terraform removed it) still count.
            deleted_objects += await _confirmed_deletions(session, bucket_name)
            continue
        yield _step(key, label, "running")
        # The recovery window in force for this run's deletions: an object keeps the retention that
        # applied when it was soft-deleted, so the policy is read before deleting.
        retentions.append(await _soft_delete_retention(bucket_name))
        # Objects are deleted only while the bucket's identity is established (AVAILABLE). An
        # unresponsive provider is checked again after a pause; any other answer stops here.
        count, failure, health = 0, None, report.health
        for attempt in range(1, _EMPTY_ATTEMPTS + 1):
            if health is StoreHealth.AVAILABLE:
                try:
                    count += await _empty_storage_bucket(session, bucket_name)
                    failure = None
                    break
                except Exception as exc:
                    count += exc.deleted if isinstance(exc, PartialEmptyError) else 0
                    cause = exc.cause if isinstance(exc, PartialEmptyError) else exc
                    # The provider's error text can carry signed or internal URLs: log its type only.
                    logger.warning(
                        "Emptying bucket %s failed (attempt=%d, error_type=%s)",
                        bucket_name,
                        attempt,
                        type(cause).__name__,
                    )
                    await session.commit()
                    if isinstance(cause, (VersionsRefused, StillNotEmpty, EmptyingTimedOut)):
                        # The provider answered, or the attempt's time is up: retrying now would
                        # meet the same entries.
                        failure = cause
                        break
                    if isinstance(cause, OwnershipLost):
                        health = cause.health
                    else:
                        health = (await storage_identity.inspect_bucket(session, store, bucket_name)).health
            failure = health
            if health is not StoreHealth.NOT_RESPONDING or attempt == _EMPTY_ATTEMPTS:
                break
            await asyncio.sleep(min(2**attempt, 10))
            health = (await storage_identity.inspect_bucket(session, store, bucket_name)).health
        if failure is StoreHealth.NOT_FOUND:
            yield _step(key, bucket_name, "already_removed", f"{provider} reports this bucket does not exist.")
            await _mark_bucket_deleted(session, bucket_name)
            await session.commit()
            removed_outside += 1
            # Deletions bioAF confirmed in this bucket before it disappeared (for example by a run
            # whose process died after Terraform removed it) still count.
            deleted_objects += await _confirmed_deletions(session, bucket_name)
            continue
        if (
            isinstance(failure, (VersionsRefused, StillNotEmpty, EmptyingTimedOut))
            or failure is StoreHealth.WRONG_OWNER
        ):
            # Confirmed progress across every run, from the durable deletion record.
            count = await _confirmed_deletions(session, bucket_name)
        if failure is StoreHealth.WRONG_OWNER:
            await session.commit()
            yield _stopped(
                f"{bucket_name} no longer matches bioAF's records, so bioAF stopped deleting from it and will not "
                "change or delete it. Nothing else was changed. Uploads remain paused until you choose Allow uploads.",
                category="wrong_owner",
                step_detail=(
                    f"This bucket no longer matches bioAF's records. {count} stored version"
                    f"{'s were' if count != 1 else ' was'} deleted before bioAF noticed."
                ),
                emptied=emptied,
                bucket=bucket_name,
                deleted_versions=count,
            )
            return
        if isinstance(failure, EmptyingTimedOut):
            await session.commit()
            minutes = _EMPTY_DEADLINE_SECONDS // 60
            yield _stopped(
                f"Nothing else was changed. Run Destroy Storage again to continue emptying it. {_RESUME}",
                category="time_limit",
                step_detail=(
                    f"Emptying this bucket reached its {minutes}-minute limit for one run. {count} stored version"
                    f"{'s were' if count != 1 else ' was'} deleted."
                ),
                emptied=emptied,
                bucket=bucket_name,
                deleted_versions=count,
            )
            return
        if isinstance(failure, VersionsRefused):
            done = f"{count} stored version{'s were' if count != 1 else ' was'} deleted before that."
            await session.commit()
            yield _stopped(
                f"Nothing else was changed. Remove the retention policy, Object Lock or hold on those objects "
                f"in {provider}, or give bioAF permission to delete them, then run Destroy Storage again. {_RESUME}",
                category="versions_refused",
                step_detail=(
                    f"{provider} refused to delete {failure.count} stored version"
                    f"{'s' if failure.count != 1 else ''} in this bucket (retention, Object Lock, or permissions). {done}"
                ),
                emptied=emptied,
                bucket=bucket_name,
                deleted_versions=count,
                refused_versions=failure.count,
            )
            return
        if isinstance(failure, StillNotEmpty):
            await session.commit()
            yield _stopped(
                f"Nothing else was changed. Run Destroy Storage again in a few minutes. {_RESUME}",
                category="not_empty",
                step_detail=(
                    f"{provider} still listed stored versions after several passes, so bioAF could not confirm "
                    f"the bucket is empty. {count} stored version{'s were' if count != 1 else ' was'} deleted."
                ),
                emptied=emptied,
                bucket=bucket_name,
                deleted_versions=count,
            )
            return
        if failure is not None:
            nothing = "Nothing was deleted from it." if count == 0 else "Nothing more was deleted from it."
            if failure is StoreHealth.NO_ACCESS:
                cause = f"bioAF is not allowed to read this bucket. {nothing}"
                fix = f"Give the bioAF service account access to {bucket_name} in {provider}, then run Destroy Storage again."
                category = "no_access"
            elif failure is StoreHealth.NOT_RESPONDING or failure is StoreHealth.AVAILABLE:
                cause = f"{provider} did not respond after several tries. Nothing more was deleted from it."
                fix = "Run Destroy Storage again when it responds."
                category = "provider_unavailable"
            else:
                cause = f"bioAF could not confirm this bucket belongs to this installation. {nothing}"
                fix = "Confirm the bucket under Infrastructure > Components, then run Destroy Storage again."
                category = "not_confirmed"
            # Byte loss for the objects confirmed deleted was recorded as each one went.
            await session.commit()
            yield _stopped(
                f"Nothing else was changed. {fix} {_RESUME}",
                category=category,
                step_detail=cause,
                emptied=emptied,
                bucket=bucket_name,
            )
            return
        # Every run's confirmed deletions for this bucket, from the durable record (a mocked or
        # unrecorded emptying reports its own count).
        count = max(count, await _confirmed_deletions(session, bucket_name))
        deleted_objects += count
        logger.info("Emptied bucket %s (%d objects deleted)", bucket_name, count)
        await _mark_bucket_deleted(session, bucket_name)
        await session.commit()
        emptied += 1
        yield _step(key, label, "done", f"{count} object{'s' if count != 1 else ''} deleted")

    # Step 3b (AWS only): destroy the image-build infrastructure (CodeBuild project
    # + IAM role) before storage. It is install-level like storage, so a compute
    # teardown intentionally leaves it intact (the operator's teardown/redeploy
    # cycle is compute-only); it is removed only on this full storage teardown. GCP
    # has no such module, so this is skipped there.
    from app.platform.cloud_provider import get_cloud_provider

    cloud_provider = await get_cloud_provider(session)
    if cloud_provider == "aws" and await _read_config(session, "aws_image_build_deployed") == "true":
        yield TerraformProgressEvent(
            event_type="progress",
            message="Destroying image build infrastructure...",
        )
        image_build_outcome = OperationOutcome()
        async with aclosing(_run_destroy(session, user_id, "image_build")) as events:
            async for event in events:
                image_build_outcome.observe(event)
                if event.event_type != INTERRUPTED_EVENT:
                    yield event
        if image_build_outcome.failed:
            yield TerraformProgressEvent(
                event_type="stack_error",
                message="Image build destroy failed",
            )
            return
        if not image_build_outcome.succeeded:
            yield TerraformProgressEvent(event_type=INTERRUPTED_EVENT)
            return
        await _set_config(session, "aws_codebuild_project", "null")
        await _set_config(session, "aws_image_build_deployed", "false")
        await session.flush()

    # Step 4: Run terraform destroy on the now-empty buckets
    yield TerraformProgressEvent(
        event_type="progress",
        message="Destroying storage infrastructure...",
    )

    outcome = OperationOutcome()
    async with aclosing(_run_destroy(session, user_id, "storage")) as events:
        async for event in events:
            outcome.observe(event)
            if event.event_type != INTERRUPTED_EVENT:
                yield event

    if outcome.failed:
        yield TerraformProgressEvent(
            event_type="stack_error",
            message="Storage destroy failed",
        )
        return

    if not outcome.succeeded:
        yield TerraformProgressEvent(event_type=INTERRUPTED_EVENT)
        return

    # Clear all storage-related resource names from platform_config, retire
    # the storage generation (the next deploy allocates a new one), and reopen
    # uploads: the pause belonged to this destroy.
    from app.services.storage_write_admission import allow_writes

    for key in STORAGE_DESTROY_CLEARED_KEYS:
        await _set_config(session, key, "null")
    await retire_storage_generation(session)
    await allow_writes(session)
    from app.services import infrastructure_definitions as definitions

    await definitions.forget(session, "storage")
    await definitions.forget(session, "image_build")
    await definitions.refresh_notice(session)

    await log_action(
        session,
        user_id=user_id,
        entity_type="infrastructure",
        entity_id=0,
        action="destroy_storage",
        details={"module": "storage", "status": "completed"},
    )
    if org_id is not None:
        await ActivityFeedService.add_event(
            session,
            org_id=org_id,
            user_id=user_id,
            event_type="infrastructure.storage_destroyed",
            summary=f"Storage infrastructure destroyed ({await _storage_resources(session)})",
            entity_type="infrastructure",
            entity_id=0,
            metadata={"module": "storage"},
        )
    await session.flush()

    # The operation now holds the evidence (each bucket's step detail, and this result's effects):
    # the per-version and per-File records of these buckets have served their purpose.
    names = [name for _store, name in buckets]
    await session.execute(
        text("DELETE FROM storage_version_deletions WHERE bucket_name = ANY(:names)").bindparams(names=names)
    )
    await session.execute(
        text("DELETE FROM storage_file_reconciliations WHERE bucket_name = ANY(:names)").bindparams(names=names)
    )
    await session.flush()

    total = emptied + removed_outside
    summary = f"Storage destroyed. {total} bucket{'s' if total != 1 else ''} emptied and removed."
    if removed_outside:
        summary += f" {removed_outside} {'was' if removed_outside == 1 else 'were'} already removed."
    summary += " A new deployment will create new buckets with new names."
    known = [r for r in retentions if r is not None]
    retention: int | None = None if len(known) < len(retentions) else max(known, default=0)
    if retention is None:
        summary += (
            f" bioAF could not read the buckets' soft-delete policy, so {provider} may still keep deleted data "
            "recoverable for a while."
        )
    elif retention > 0:
        days = -(-retention // 86400)
        summary += (
            f" {provider} keeps the data this run deleted recoverable for {days} day{'s' if days != 1 else ''} "
            "under the buckets' soft-delete policy; data deleted earlier can stay recoverable longer."
        )
    yield TerraformProgressEvent(
        event_type="stack_complete",
        message=summary,
        extra={
            "effects": {
                "emptied": emptied,
                "removed_outside": removed_outside,
                "deleted_objects": deleted_objects,
                "soft_delete_retention_seconds": retention,
            }
        },
    )


async def sync_storage_config(session: AsyncSession, outputs: dict | None = None) -> dict[str, str]:
    """Re-read the storage Terraform outputs and write bucket names to platform_config.

    Used to recover deployments where storage was applied before the output-
    persistence fix was in place.  Returns a dict of {config_key: bucket_name}
    for all keys that were successfully populated.
    """
    from app.platform.platform_config_service import PlatformConfigService
    from app.services.deployment_outputs import identifier_value
    from app.services.storage_identity import inspect_bucket

    if outputs is None:  # else the outputs the caller already read
        outputs = await TerraformExecutor.read_module_outputs(session, "storage")
    populated: dict[str, str] = {}
    for output_name, config_key in STORAGE_SYNC_OUTPUTS.items():
        value = identifier_value(str(outputs.get(output_name, {}).get("value") or ""))
        if not value:
            continue
        recorded = identifier_value(await PlatformConfigService.get(session, config_key))
        if recorded == value:
            continue
        if recorded:
            # A Terraform output never replaces a recorded bucket: that would move
            # where data is written on the strength of state alone.
            logger.warning("Storage sync left %s unchanged: Terraform output names a different bucket", config_key)
            continue
        report = await inspect_bucket(session, config_key.removesuffix("_bucket_name"), value)
        if not report.trusted:
            logger.warning("Storage sync did not record %s: bucket health is %s", config_key, report.health.value)
            continue
        await PlatformConfigService.set(session, config_key, value)
        populated[config_key] = value
    await session.flush()
    return populated


async def sync_compute_config(session: AsyncSession, outputs: dict | None = None) -> dict[str, str]:
    """Re-read the compute Terraform outputs and write cluster config to platform_config.

    Used to recover deployments where the terraform output capture failed
    silently, leaving gke_cluster_endpoint as 'null'. Returns a dict of
    {config_key: value} for all keys that were successfully populated.
    """
    from app.platform.cloud_provider import get_cloud_provider

    if outputs is None:  # else the outputs the caller already read
        outputs = await TerraformExecutor.read_module_outputs(session, "compute")
    populated = await persist_outputs(session, outputs, COMPUTE_OUTPUTS, BlankOutputs.SKIP)
    if await get_cloud_provider(session) == "aws":
        populated |= await persist_outputs(session, outputs, COMPUTE_AWS_OUTPUTS, BlankOutputs.SKIP)
    else:
        populated |= await persist_outputs(session, outputs, COMPUTE_GCP_OUTPUTS, BlankOutputs.SKIP)
    await session.flush()
    return populated
