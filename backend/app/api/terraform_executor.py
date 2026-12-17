"""Phase 17 Terraform executor API endpoints.

Registers under /api/v1/infrastructure/terraform/ and provides:
- POST /bootstrap         - SSE stream for foundation bootstrap
- POST /plan              - synchronous plan, returns JSON result
- POST /apply/{run_id}    - SSE stream for apply
- GET  /status            - current terraform state
- GET  /runs/{run_id}     - run detail
- GET  /runs              - recent run history (last 10)
"""

from __future__ import annotations

import json
import logging
from datetime import datetime

from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel
import asyncio

import anyio
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import require_permission
from app.api.streaming_responses import ClosingStreamingResponse
from app.api.terraform_streaming import INTERRUPTED_MESSAGE, client_event
from app.database import get_session
from app.models.component import TerraformRun
from app.platform.cloud_provider import get_cloud_provider
from app.platform.platform_config_service import PlatformConfigService
from app.services.terraform_cloud import get_terraform_cloud
from app.services.terraform_executor import TerraformExecutor, TerraformProgressEvent
from app.services import infrastructure_operations as ops
from app.services.terraform_stream import INTERRUPTED_EVENT, owned_event_stream

logger = logging.getLogger("bioaf.terraform_api")

router = APIRouter(prefix="/api/v1/infrastructure/terraform", tags=["terraform_executor"])

IdempotencyKey = Annotated[str | None, Header(alias="Idempotency-Key")]


async def _accept(current_user: dict, action: str, key: str | None = None, inputs: dict | None = None) -> int:
    op_id, _ = await ops.accept(
        action=action, principal=ops.Principal.from_user(current_user), idempotency_key=key, inputs=inputs
    )
    return op_id


# ---------------------------------------------------------------------------
# Pydantic schemas
# ---------------------------------------------------------------------------


class TerraformPlanRequest(BaseModel):
    module_name: str = "foundation"


class TerraformRunDetail(BaseModel):
    id: int
    action: str
    module_name: str | None = None
    status: str
    resources_planned: int | None = None
    resources_completed: int = 0
    plan_json: dict | None = None
    triggered_by_user_id: int
    started_at: datetime
    completed_at: datetime | None = None
    error_message: str | None = None
    terraform_state_url: str | None = None

    model_config = {"from_attributes": True}


class TerraformRunListResponse(BaseModel):
    runs: list[TerraformRunDetail]
    total: int


class TerraformStatusResponse(BaseModel):
    terraform_initialized: bool
    terraform_state_bucket: str
    gcp_credentials_configured: bool
    # Whether the active cloud's deploy identity is configured: the same check the bootstrap endpoint
    # makes (GCP: the credentials flag; AWS: the account identity, its instance profile is ambient).
    credentials_configured: bool = False
    active_run_id: int | None = None
    active_run_status: str | None = None
    last_completed_module: str | None = None


# ---------------------------------------------------------------------------
# SSE helpers
# ---------------------------------------------------------------------------


def _sse_event(event: TerraformProgressEvent) -> str:
    """Format a TerraformProgressEvent as an SSE data line."""
    payload = {
        "event_type": event.event_type,
        "message": event.message,
        "resource_address": event.resource_address,
        "resources_completed": event.resources_completed,
        "resources_total": event.resources_total,
        "log_line": event.log_line,
    }
    return f"data: {json.dumps(payload)}\n\n"


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@router.post("/bootstrap")
async def bootstrap_foundation(
    current_user: dict = require_permission("infrastructure", "create"),
    session: AsyncSession = Depends(get_session),
) -> ClosingStreamingResponse:
    """Bootstrap the GCS Terraform state bucket. Streams SSE progress events."""
    user_id = int(current_user["sub"])
    org_id = int(current_user["org_id"])

    # Eagerly check preconditions before opening the stream so we can return 409.
    # Resolve the cloud so the "configured" gate is the right one per cloud (GCP
    # checks gcp_credentials_configured; AWS checks the account identity).
    cloud = get_terraform_cloud(await get_cloud_provider(session))
    config = await PlatformConfigService.get_many(session, [*cloud.config_keys(), "terraform_initialized"])

    if not cloud.is_configured(config):
        raise HTTPException(status_code=409, detail=cloud.not_configured_message())
    if config.get("terraform_initialized", "false") == "true":
        raise HTTPException(status_code=409, detail="Infrastructure is already initialized")

    op_id = await _accept(current_user, "foundation_bootstrap")
    gen = ops.operation_stream(
        op_id,
        TerraformExecutor.bootstrap_foundation(session=session, user_id=user_id, org_id=org_id),
        terminal="terraform",
    )

    async def event_generator():
        async with owned_event_stream(session, gen) as events:
            try:
                async for event in events:
                    yield _sse_event(client_event(event))
            except Exception as exc:
                logger.error("Bootstrap foundation stream error: %s", exc, exc_info=True)
                # Unexpected: discard partial work, unlike a reported outcome.
                await session.rollback()
                error_event = TerraformProgressEvent(
                    event_type="apply_error",
                    message="Apply failed unexpectedly",
                )
                yield _sse_event(error_event)

    return ClosingStreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post("/init")
async def terraform_init(
    current_user: dict = require_permission("infrastructure", "deploy"),
    session: AsyncSession = Depends(get_session),
):
    """Run the foundation bootstrap (state bucket + terraform init).

    Non-streaming wrapper around bootstrap_foundation for use by the setup
    wizard. Consumes the SSE generator and returns a simple JSON response.
    """
    user_id = int(current_user["sub"])
    org_id = int(current_user["org_id"])

    # Pre-flight checks (cloud-aware: AWS authenticates via the ambient instance
    # profile, so its "configured" gate is the account identity, not the GCP flag)
    cloud = get_terraform_cloud(await get_cloud_provider(session))
    config = await PlatformConfigService.get_many(session, [*cloud.config_keys(), "terraform_initialized"])

    if not cloud.is_configured(config):
        raise HTTPException(status_code=400, detail=cloud.not_configured_message())
    if config.get("terraform_initialized", "false") == "true":
        return {"message": "Terraform already initialized"}

    # Consume the SSE generator to completion, as one accepted operation.
    op_id = await _accept(current_user, "foundation_bootstrap")
    last_error = None
    try:
        async with owned_event_stream(
            session,
            ops.operation_stream(
                op_id,
                TerraformExecutor.bootstrap_foundation(session=session, user_id=user_id, org_id=org_id),
                terminal="terraform",
            ),
        ) as events:
            async for event in events:
                if event.event_type == "apply_error":
                    last_error = event.message
                elif event.event_type == INTERRUPTED_EVENT:
                    last_error = INTERRUPTED_MESSAGE
    except Exception as exc:
        logger.error("Terraform init failed: %s", exc, exc_info=True)
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    if last_error:
        raise HTTPException(status_code=500, detail=last_error)

    return {"message": "Terraform initialized", "operation_id": op_id}


@router.post("/plan", response_model=TerraformRunDetail)
async def run_plan(
    body: TerraformPlanRequest,
    current_user: dict = require_permission("infrastructure", "create"),
    session: AsyncSession = Depends(get_session),
) -> TerraformRunDetail:
    """Run terraform plan and return the plan summary."""
    user_id = int(current_user["sub"])

    # A diagnostic plan is its own short operation: exclusion is released once it is read.
    op_id = await _accept(current_user, "terraform_plan", inputs={"module_name": body.module_name})
    async with ops.owned(op_id):
        run = await TerraformExecutor.run_plan(
            session=session,
            user_id=user_id,
            module_name=body.module_name,
        )
        await session.commit()
    await ops.finish(
        op_id,
        ops.succeeded("Plan ready.") if run.status != "failed" else ops.failed("Planning failed.", "plan_failed"),
    )

    return TerraformRunDetail.model_validate(run)


@router.post("/apply/{run_id}")
async def apply_plan(
    run_id: int,
    current_user: dict = require_permission("infrastructure", "create"),
    session: AsyncSession = Depends(get_session),
) -> ClosingStreamingResponse:
    """Apply an approved plan. Streams SSE progress events."""
    user_id = int(current_user["sub"])

    # Validate run exists and is awaiting confirmation
    result = await session.execute(select(TerraformRun).where(TerraformRun.id == run_id))
    run = result.scalar_one_or_none()
    if not run:
        raise HTTPException(status_code=404, detail="Run not found")
    if run.status != "awaiting_confirmation":
        raise HTTPException(
            status_code=409,
            detail=f"Run {run_id} is not awaiting confirmation (status: {run.status})",
        )
    if await ops.terraform_launched(session, run_id):
        # Terraform already ran for this plan (its result may have been lost): never again.
        raise HTTPException(status_code=409, detail=f"Run {run_id} was already applied; plan again to make changes")

    op_id = await _accept(current_user, "terraform_apply", inputs={"run_id": run_id})
    # Claim the reviewed plan for this operation and commit it before Terraform can act. Another
    # request for the same plan then sees it taken; a later rollback (a failed audit or commit after
    # Terraform finished) can no longer make the approval usable again. Anything that stops this
    # request before its stream starts settles the operation and restores the approval.
    try:
        claimed = (
            await session.execute(
                update(TerraformRun)
                .where(TerraformRun.id == run_id, TerraformRun.status == "awaiting_confirmation")
                .values(status="applying", operation_id=op_id)
                .returning(TerraformRun.id)
                .execution_options(synchronize_session=False)
            )
        ).scalar_one_or_none()
        if claimed is None:
            current = (
                await session.execute(select(TerraformRun.status).where(TerraformRun.id == run_id))
            ).scalar_one_or_none()
            await session.rollback()
            await ops.finish(op_id, ops.failed("This plan was already applied or is no longer waiting.", "conflict"))
            raise HTTPException(
                status_code=409,
                detail=f"Run {run_id} is not awaiting confirmation (status: {current})",
            )
        # The run is this operation's child from the claim on, so recovery and process checks see it.
        await ops.OperationHandle(op_id).attach_run(run_id)
        await session.commit()
        await session.refresh(run)
    except HTTPException:
        raise
    except BaseException:
        with anyio.CancelScope(shield=True):
            await _release_unstarted(session, run_id, op_id)
        raise

    async def settle(kind: str) -> None:
        # This request's outcome becomes durable before the operation releases exclusion. Until the
        # executor launched Terraform's apply nothing can have changed, so an error or interruption
        # before then returns the plan to "awaiting_confirmation"; after it, the claim stands.
        launched = ops.apply_launched(op_id)
        if kind == "outcome":
            await session.commit()
        elif not launched:
            await session.rollback()
            if not await _restore_claim(run_id, op_id):
                ops.mark_claim_unreleased(op_id)
        elif kind == "interrupted":
            # Raises when the interruption cannot be recorded: the operation then requires recovery.
            try:
                await session.commit()
            except BaseException:
                await session.rollback()
                raise
        else:
            await session.rollback()

    gen = ops.operation_stream(
        op_id,
        TerraformExecutor.run_apply(session=session, run_id=run_id, user_id=user_id),
        terminal="terraform",
        settle=settle,
    )

    async def event_generator():
        async with owned_event_stream(session, gen) as events:
            try:
                async for event in events:
                    yield _sse_event(client_event(event))
            except ops.OutcomeNotSaved as exc:
                logger.error("Terraform apply for run %d finished but its outcome was not saved", run_id)
                await session.rollback()
                yield _sse_event(TerraformProgressEvent(event_type="apply_error", message=str(exc)))
            except Exception as exc:
                logger.error("Terraform apply stream error for run %d: %s", run_id, exc, exc_info=True)
                # Unexpected: discard partial work, unlike a reported outcome.
                await session.rollback()
                error_event = TerraformProgressEvent(
                    event_type="apply_error",
                    message="Apply failed unexpectedly",
                )
                yield _sse_event(error_event)

    async def never_started() -> None:
        await _release_unstarted(session, run_id, op_id)

    return ClosingStreamingResponse(
        _StartGuard(event_generator(), never_started),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


async def _release_unstarted(session: AsyncSession, run_id: int, op_id: int) -> None:
    """Settle an apply whose executor never started: restore the approval and release exclusion.

    Terraform was never invoked, so the plan is still the reviewed one. Only this operation's claim is
    undone; a run another operation holds is left alone. Uses a session of its own: the request's may
    already be closed or cancelled when the response was abandoned.
    """
    try:
        try:
            await session.rollback()
        except BaseException:
            logger.debug("Apply of run %d: the request session could not roll back", run_id, exc_info=True)
        if not await _restore_claim(run_id, op_id):
            ops.mark_claim_unreleased(op_id)
    finally:
        await ops.finish(
            op_id,
            ops.OperationResult("interrupted", "The request ended before the apply started.", "interrupted"),
        )


async def _restore_claim(run_id: int, op_id: int) -> bool:
    """Return this operation's claim on a plan to "awaiting_confirmation" (Terraform never ran).

    Retried a few times (a lock held elsewhere or a rejected commit is usually brief). Returns whether
    the claim is gone; if not, the operation's settlement sees the unreleased claim and requires recovery.
    """
    from app import database

    for attempt in range(_RESTORE_ATTEMPTS):
        try:
            async with database.async_session_factory() as own:
                # Bounded: a row held elsewhere fails this attempt instead of waiting on it indefinitely.
                await own.execute(text(f"SET LOCAL lock_timeout = '{_RESTORE_LOCK_TIMEOUT}'"))
                await own.execute(
                    update(TerraformRun)
                    .where(
                        TerraformRun.id == run_id,
                        TerraformRun.status == "applying",
                        TerraformRun.operation_id == op_id,
                        TerraformRun.action.in_(("plan", "apply")),
                    )
                    .values(status="awaiting_confirmation", operation_id=None)
                    .execution_options(synchronize_session=False)
                )
                await own.commit()
            return True
        except Exception as exc:
            logger.warning(
                "Apply of run %d: the unused claim was not released (attempt %d, error_type=%s)",
                run_id,
                attempt + 1,
                type(exc).__name__,
            )
            await asyncio.sleep(_RESTORE_BACKOFF_SECONDS * (attempt + 1))
    return False


_RESTORE_ATTEMPTS = 3
_RESTORE_BACKOFF_SECONDS = 0.5
_RESTORE_LOCK_TIMEOUT = "2s"


class _StartGuard:
    """A response body that runs ``on_unstarted`` when it is closed before its first item.

    Closing an async generator that never started runs none of its code, so a disconnect while the
    response headers are sent would otherwise leave the operation holding exclusion.
    """

    def __init__(self, body, on_unstarted) -> None:
        self._body = body
        self._on_unstarted = on_unstarted
        self._started = False
        self._closed = False

    def __aiter__(self):
        return self

    async def __anext__(self):
        self._started = True
        return await self._body.__anext__()

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        if not self._started:
            with anyio.CancelScope(shield=True):
                await self._on_unstarted()
        await self._body.aclose()


@router.post("/abandon/{run_id}", response_model=TerraformRunDetail)
async def abandon_run(
    run_id: int,
    current_user: dict = require_permission("infrastructure", "create"),
    session: AsyncSession = Depends(get_session),
) -> TerraformRunDetail:
    """Abandon a stuck Terraform run. Its state lock is released only when its exit is proven and the
    lock is provably the run's own (see docs/operations/terraform-lock-recovery.md)."""
    user_id = int(current_user["sub"])

    # Lock cleanup follows operation authority: never while another operation holds exclusion.
    await ops.ensure_admitted(session, "terraform_apply")
    run = await TerraformExecutor.abandon_run(
        session=session,
        run_id=run_id,
        user_id=user_id,
    )
    await session.commit()

    return TerraformRunDetail.model_validate(run)


@router.get("/status", response_model=TerraformStatusResponse)
async def get_terraform_status(
    current_user: dict = require_permission("infrastructure", "change_status"),
    session: AsyncSession = Depends(get_session),
) -> TerraformStatusResponse:
    """Return current terraform initialization state and active run (if any)."""
    keys = [
        "terraform_initialized",
        "terraform_state_bucket",
        "gcp_credentials_configured",
        # Only the keys the per-cloud gate reads (never a stored credential).
        "aws_account_id",
    ]
    config = await PlatformConfigService.get_many(session, keys)
    cloud = get_terraform_cloud(await get_cloud_provider(session))

    # Check for an active run (a plan awaiting confirmation still blocks new runs)
    active_result = await session.execute(
        select(TerraformRun)
        .where(TerraformRun.status.in_(["planning", "applying", "awaiting_confirmation"]))
        # The newest when more than one is active (a teardown starting while a plan awaits approval):
        # polling reports, it never fails.
        .order_by(TerraformRun.id.desc())
        .limit(1)
    )
    active_run = active_result.scalar_one_or_none()

    # Find the most recently completed run so the banner can show
    # a phase-specific toast ("storage deployed" vs "compute deployed").
    last_completed_result = await session.execute(
        select(TerraformRun)
        .where(TerraformRun.status == "completed")
        .order_by(TerraformRun.completed_at.desc())
        .limit(1)
    )
    last_completed = last_completed_result.scalar_one_or_none()

    return TerraformStatusResponse(
        terraform_initialized=config.get("terraform_initialized", "false") == "true",
        terraform_state_bucket=config.get("terraform_state_bucket", ""),
        gcp_credentials_configured=config.get("gcp_credentials_configured", "false") == "true",
        credentials_configured=cloud.is_configured(config),
        active_run_id=active_run.id if active_run else None,
        active_run_status=active_run.status if active_run else None,
        last_completed_module=last_completed.module_name if last_completed else None,
    )


@router.get("/runs", response_model=TerraformRunListResponse)
async def list_runs(
    current_user: dict = require_permission("infrastructure", "view"),
    session: AsyncSession = Depends(get_session),
) -> TerraformRunListResponse:
    """Return the last 10 Terraform runs."""
    result = await session.execute(select(TerraformRun).order_by(TerraformRun.started_at.desc()).limit(10))
    runs = list(result.scalars().all())
    return TerraformRunListResponse(
        runs=[TerraformRunDetail.model_validate(r) for r in runs],
        total=len(runs),
    )


@router.get("/runs/{run_id}", response_model=TerraformRunDetail)
async def get_run(
    run_id: int,
    current_user: dict = require_permission("infrastructure", "view"),
    session: AsyncSession = Depends(get_session),
) -> TerraformRunDetail:
    """Return a single Terraform run by ID."""
    result = await session.execute(select(TerraformRun).where(TerraformRun.id == run_id))
    run = result.scalar_one_or_none()
    if not run:
        raise HTTPException(status_code=404, detail="Run not found")
    return TerraformRunDetail.model_validate(run)
