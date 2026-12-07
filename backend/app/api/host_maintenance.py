"""Settings > Host Maintenance (dec-sec step 00): the application host's OS status and update ownership.

Reading the status needs ``infrastructure:view``. Choosing who manages automatic updates is an
installation-wide choice by a person with ``infrastructure:configure``; API keys are refused. Each change
is a fixed host-agent request; the host applies it and publishes a fresh status.
"""

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import require_permission, signed_in
from app.database import get_session
from app.schemas.host_maintenance import HostRequestAccepted, HostStatusResponse, UpdatesOwnerRequest
from app.services import host_maintenance
from app.services.audit_service import log_action

router = APIRouter(prefix="/api/host-maintenance", tags=["host-maintenance"])

HOST_UNAVAILABLE = "bioAF could not reach its host service, so nothing was changed. Try again in a few minutes."


def _human(current_user: dict) -> dict:
    if current_user.get("api_key_id") is not None:
        raise HTTPException(403, "human_session_required")
    return current_user


@router.get("/status", response_model=HostStatusResponse)
async def get_host_status(current_user: dict = require_permission("infrastructure", "view")):
    status = host_maintenance.read_status()
    return HostStatusResponse(state=status.state, report=status.report, age_seconds=status.age_seconds)


@router.post("/status/refresh", response_model=HostRequestAccepted, status_code=202)
async def refresh_host_status(current_user: dict = require_permission("infrastructure", "view")):
    try:
        host_maintenance.request_status_refresh()
    except host_maintenance.HostUnavailable:
        raise HTTPException(503, HOST_UNAVAILABLE) from None
    return HostRequestAccepted(requested="host-os-status")


@router.put("/updates-owner", response_model=HostRequestAccepted, status_code=202)
async def put_updates_owner(
    body: UpdatesOwnerRequest,
    current_user: dict = require_permission("infrastructure", "configure"),
    session: AsyncSession = Depends(get_session),
):
    _human(current_user)
    try:
        host_maintenance.request_owner(body.owner)
    except host_maintenance.HostUnavailable:
        raise HTTPException(503, HOST_UNAVAILABLE) from None
    await log_action(
        session,
        user_id=int(current_user["sub"]),
        entity_type="host_updates_owner",
        entity_id=0,
        action="choose",
        details={"owner": body.owner},
    )
    await session.commit()
    return HostRequestAccepted(requested=f"host-updates-by-{body.owner}")


@router.get("/readiness")
async def get_readiness(
    current_user: dict = require_permission("infrastructure", "configure"),
    session: AsyncSession = Depends(get_session),
):
    """What would block host maintenance now: each category clear, blocking (with items) or unknown."""
    from app import runtime
    from app.services import host_maintenance_readiness as readiness

    result = await readiness.assess(session, owner=runtime.current_owner(), inventory=readiness.default_inventory)
    return readiness.as_dict(result)


@router.get("/notice")
async def get_notice(current_user: dict = signed_in()):
    """The maintenance notice every signed-in user sees while host maintenance holds admission."""
    from app.services import host_maintenance_admission as admission

    if admission.closed_operation() is None:
        return {"active": False, "message": None}
    return {"active": True, "message": admission.NOTICE}
