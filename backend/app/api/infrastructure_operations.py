"""Infrastructure operation status, outcomes and recovery.

- ``GET  /api/v1/infrastructure/operations/active``: whether an infrastructure operation holds
  exclusion. Every signed-in user gets the busy signal (mockup M4); administrators (infrastructure
  deploy or configure) also get the operation and unseen interrupted outcomes (M3, M9).
- ``GET  /api/v1/infrastructure/operations``: recent operations (administrators).
- ``GET  /api/v1/infrastructure/operations/{id}``: one operation, for the status popup (M2, M5).
- ``POST /api/v1/infrastructure/operations/{id}/seen``: an administrator opened its outcome (M9).
- ``GET  /api/v1/infrastructure/operations/{id}/locks``: its Terraform state locks as stored (configure).
- ``POST /api/v1/infrastructure/operations/{id}/recover``: audited recovery (M10, configure).
- ``POST /api/v1/infrastructure/operations/{id}/cancel``: stop at the next safe point (M16, configure).

Status reads never start, stop or change infrastructure work.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import has_effective_permission, require_any_permission, require_permission, signed_in
from app.database import get_session
from app.exceptions import NotFoundError
from app.models.infrastructure_operation import InfrastructureOperation
from app.services import infrastructure_operations as ops

router = APIRouter(tags=["infrastructure_operations"])

# The actions an operation can record (services/infrastructure_operations.ACTION_LABELS).
OperationAction = Literal[
    "compute_deploy",
    "compute_teardown",
    "storage_deploy",
    "storage_update",
    "storage_destroy",
    "infrastructure_update",
    "cluster_config",
    "image_build",
    "notebook_image_build",
    "cellxgene_image_build",
    "foundation_bootstrap",
    "billing_export_enable",
    "billing_export_teardown",
    "terraform_plan",
    "terraform_apply",
    "config_sync",
    "component_change",
    "host_ssh_filter",
    "host_recovery_setup",
]

ADMIN_PERMISSIONS = [("infrastructure", "deploy"), ("infrastructure", "configure")]

OperationStatus = Literal[
    "accepted", "running", "stopping", "succeeded", "failed", "cancelled", "interrupted", "recovery_required"
]


class OperationStep(BaseModel):
    key: str
    label: str
    state: str
    detail: str | None = None
    completed: int | None = None
    total: int | None = None


class OperationResources(BaseModel):
    planned: list[str] = Field(default_factory=list)
    completed: list[str] = Field(default_factory=list)


class OperationLock(BaseModel):
    """A Terraform state lock the operation took that is not confirmed released."""

    module: str
    outcome: str | None = None
    next_action: str | None = None


class OperationView(BaseModel):
    id: int
    action: str
    label: str
    status: OperationStatus
    phase: str | None = None
    started_by: str | None = None
    accepted_at: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None
    steps: list[OperationStep] = Field(default_factory=list)
    message: str | None = None
    error_category: str | None = None
    partial_effects: dict | None = None
    cancel_requested_at: datetime | None = None
    cancel_requested_by: str | None = None
    cancel_deadline: datetime | None = None
    recovered_at: datetime | None = None
    outcome_seen_at: datetime | None = None
    # The running Terraform step's resources, while one runs.
    resources: OperationResources | None = None
    # Terraform state locks this operation took that are not confirmed released.
    terraform_locks: list[OperationLock] = Field(default_factory=list)


class ActiveOperationResponse(BaseModel):
    # An operation holds installation-wide exclusion: infrastructure actions are unavailable.
    busy: bool
    # "running" while work is accepted, running or stopping; "recovery_required" when paused.
    state: Literal["running", "recovery_required"] | None = None
    # Administrators only: the operation holding exclusion.
    operation: OperationView | None = None
    # Administrators only: interrupted outcomes nobody has opened yet (one-time banner).
    interrupted: list[OperationView] = Field(default_factory=list)


class OperationListResponse(BaseModel):
    operations: list[OperationView]


class ReviewedLockRequest(BaseModel):
    """A lock the administrator inspected (``GET .../locks``) and attests belongs to this operation."""

    module: str = Field(min_length=1, max_length=100)
    # The inspected object's ``observed.version``: a lock that changed since is refused.
    version: str = Field(min_length=1, max_length=300)
    lock_id: str | None = Field(default=None, max_length=64)


class RecoverRequest(BaseModel):
    reason: str = Field(min_length=1, max_length=2000)
    confirm: bool = False
    release_locks: list[ReviewedLockRequest] = Field(default_factory=list, max_length=20)


class ObservedLock(BaseModel):
    state: Literal["absent", "valid", "malformed", "denied", "unavailable"]
    lock_id: str | None = None
    # The ID ``terraform force-unlock`` takes: the generation on GCS, else the lock ID.
    unlock_id: str | None = None
    operation: str | None = None
    created: str | None = None
    version: str | None = None


class LockClaimView(BaseModel):
    status: Literal["preparing", "claiming", "held", "settled"]
    outcome: str | None = None
    lock_id: str


class LockInspection(BaseModel):
    module: str
    # The sanitized lock object reference (provider:bucket/key); None when it cannot be identified.
    backend: str | None = None
    claim: LockClaimView | None = None
    observed: ObservedLock | None = None
    claimed_by_this_operation: bool = False
    # Present and not this operation's claimed lock: release it only through a reviewed recovery.
    reviewable: bool = False
    next_action: str | None = None


class LockInspectionResponse(BaseModel):
    locks: list[LockInspection]


async def _view(session: AsyncSession, op: InfrastructureOperation) -> OperationView:
    data = await ops.describe(session, op)
    data.pop("started_by_user_id", None)
    data.pop("child_run_ids", None)
    return OperationView(**data)


async def _is_admin(session: AsyncSession, user: dict) -> bool:
    for resource, action in ADMIN_PERMISSIONS:
        if await has_effective_permission(session, user, resource, action):
            return True
    return False


@router.get("/api/v1/infrastructure/operations/active", response_model=ActiveOperationResponse)
async def active_operation_endpoint(
    current_user: dict = signed_in(),
    session: AsyncSession = Depends(get_session),
) -> ActiveOperationResponse:
    active = await ops.active_operation(session)
    state = None
    if active is not None:
        state = "recovery_required" if active.status == "recovery_required" else "running"
    response = ActiveOperationResponse(busy=active is not None, state=state)
    if not await _is_admin(session, current_user):
        return response
    if active is not None:
        response.operation = await _view(session, active)
    unseen = (
        await session.execute(
            select(InfrastructureOperation)
            .where(
                InfrastructureOperation.status == "interrupted",
                InfrastructureOperation.outcome_seen_at.is_(None),
                InfrastructureOperation.error_category.in_(("interrupted", "not_started")),
            )
            .order_by(InfrastructureOperation.id.desc())
            .limit(5)
        )
    ).scalars()
    response.interrupted = [await _view(session, op) for op in unseen]
    return response


@router.get("/api/v1/infrastructure/operations", response_model=OperationListResponse)
async def list_operations_endpoint(
    limit: int = 20,
    action: OperationAction | None = None,
    current_user: dict = require_any_permission(ADMIN_PERMISSIONS),
    session: AsyncSession = Depends(get_session),
) -> OperationListResponse:
    """Recent operations, newest first; ``action`` narrows them (in the query, before the limit)."""
    limit = max(1, min(limit, 100))
    query = select(InfrastructureOperation)
    if action is not None:
        query = query.where(InfrastructureOperation.action == action)
    rows = (await session.execute(query.order_by(InfrastructureOperation.id.desc()).limit(limit))).scalars()
    return OperationListResponse(operations=[await _view(session, op) for op in rows])


async def _get(session: AsyncSession, operation_id: int) -> InfrastructureOperation:
    op = await ops.get_operation(session, operation_id)
    if op is None:
        raise NotFoundError("Operation not found")
    return op


@router.get("/api/v1/infrastructure/operations/{operation_id}", response_model=OperationView)
async def get_operation_endpoint(
    operation_id: int,
    current_user: dict = require_any_permission(ADMIN_PERMISSIONS),
    session: AsyncSession = Depends(get_session),
) -> OperationView:
    return await _view(session, await _get(session, operation_id))


@router.post("/api/v1/infrastructure/operations/{operation_id}/seen", response_model=OperationView)
async def mark_operation_seen_endpoint(
    operation_id: int,
    current_user: dict = require_any_permission(ADMIN_PERMISSIONS),
    session: AsyncSession = Depends(get_session),
) -> OperationView:
    await _get(session, operation_id)
    await ops.mark_seen(session, operation_id)
    await session.commit()
    return await _view(session, await _get(session, operation_id))


@router.post("/api/v1/infrastructure/operations/{operation_id}/recover", response_model=OperationView)
async def recover_operation_endpoint(
    operation_id: int,
    body: RecoverRequest,
    current_user: dict = require_permission("infrastructure", "configure"),
    session: AsyncSession = Depends(get_session),
) -> OperationView:
    if not body.confirm:
        raise HTTPException(status_code=400, detail="Confirm that this Terraform process is no longer running.")
    reviewed = [ops.ReviewedLock(module=r.module, version=r.version, lock_id=r.lock_id) for r in body.release_locks]
    op = await ops.recover(session, operation_id, int(current_user["sub"]), reason=body.reason, release_locks=reviewed)
    await session.commit()
    return await _view(session, op)


@router.get("/api/v1/infrastructure/operations/{operation_id}/locks", response_model=LockInspectionResponse)
async def operation_locks_endpoint(
    operation_id: int,
    current_user: dict = require_permission("infrastructure", "configure"),
    session: AsyncSession = Depends(get_session),
) -> LockInspectionResponse:
    """Read each Terraform state lock the operation's modules use, as stored now. Changes nothing."""
    op = await _get(session, operation_id)
    return LockInspectionResponse(locks=[LockInspection(**lock) for lock in await ops.inspect_locks(session, op)])


@router.post("/api/v1/infrastructure/operations/{operation_id}/cancel", response_model=OperationView)
async def cancel_operation_endpoint(
    operation_id: int,
    current_user: dict = require_permission("infrastructure", "configure"),
    session: AsyncSession = Depends(get_session),
) -> OperationView:
    """Request that the operation stop at its next safe point (M16). Finished work is never undone.

    Repeating the request changes nothing; stopping and settlement are reported by the status reads.
    """
    await ops.request_cancel(session, operation_id, int(current_user["sub"]))
    session.expire_all()
    return await _view(session, await _get(session, operation_id))


# ---------------------------------------------------------------------------
# Infrastructure changes after a bioAF update (mockup M17)
# ---------------------------------------------------------------------------


class DefinitionNotice(BaseModel):
    id: int
    version: str
    # No reconciled definitions are recorded (an installation from before fingerprints).
    unknown_baseline: bool
    modules: list[str]


class DefinitionNoticeResponse(BaseModel):
    # Definitions of this release differ from what was last applied, or nothing is recorded.
    pending: bool
    notice: DefinitionNotice | None = None
    # Whether the caller already chose Later for this notice.
    seen: bool = False
    # Modules whose remaining changes would delete or replace resources (applied on redeploy).
    destructive_only_modules: list[str] = Field(default_factory=list)


@router.get("/api/v1/infrastructure/definition-notice", response_model=DefinitionNoticeResponse)
async def definition_notice_endpoint(
    current_user: dict = require_permission("infrastructure", "view"),
    session: AsyncSession = Depends(get_session),
) -> DefinitionNoticeResponse:
    from app.services import infrastructure_definitions as definitions

    return DefinitionNoticeResponse(**await definitions.notice_for(session, int(current_user["sub"])))


@router.post(
    "/api/v1/infrastructure/definition-notice/{notice_id}/seen",
    response_model=DefinitionNoticeResponse,
)
async def acknowledge_definition_notice_endpoint(
    notice_id: int,
    current_user: dict = require_permission("infrastructure", "deploy"),
    session: AsyncSession = Depends(get_session),
) -> DefinitionNoticeResponse:
    """This admin chose Later. It never marks the infrastructure updated, and no other admin's view changes."""
    from app.models.infrastructure_definition import InfrastructureDefinitionNotice
    from app.services import infrastructure_definitions as definitions

    if await session.get(InfrastructureDefinitionNotice, notice_id) is None:
        raise NotFoundError("Notice not found")
    await definitions.acknowledge(session, notice_id, int(current_user["sub"]))
    await session.commit()
    return DefinitionNoticeResponse(**await definitions.notice_for(session, int(current_user["sub"])))
