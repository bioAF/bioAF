from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import require_permission
from app.api.scoped_loaders import owned_role_or_404, owned_user_or_404
from app.database import get_session
from app.models.audit_log import AuditLog
from app.models.role import Role
from app.models.session_credential import SessionCredential
from app.models.user import User
from app.schemas.auth import AdminResetPasswordRequest
from app.schemas.user import (
    AcceptInviteRequest,
    BulkInvite,
    BulkInviteResponse,
    BulkInviteResult,
    InvitationEmail,
    UserInvite,
    UserInviteResponse,
    UserListResponse,
    UserResponse,
    UserUpdate,
)
from app.services.audit_service import log_action
from app.services.auth_service import AuthService
from app.services.email_service import EmailService
from app.services import role_service
from app.services.user_service import UserService
from app.url_utils import public_base_url

router = APIRouter(prefix="/api/users", tags=["users"])


def _accept_invite_link(request: Request, invite_token: str) -> str:
    return f"{public_base_url(request)}/accept-invite?token={invite_token}"


_NO_SMTP_NEXT_STEP = (
    "Use Set Password Manually, give them the password yourself, then Activate the account so they can sign in."
)


def _send_invitation(request: Request, email: str, invite_token: str, org_name: str) -> InvitationEmail:
    """Send the invitation email and say what happened. Never raises.

    The send itself declines when SMTP is not set up; that is reported as not configured rather than
    as a failed delivery.
    """
    if EmailService.send_invitation(email, _accept_invite_link(request, invite_token), org_name):
        return "sent"
    return "failed" if EmailService.is_configured() else "not_configured"


async def _get_role_name(session: AsyncSession, role_id: int) -> str:
    role = await role_service.get_role_by_id(session, role_id)
    return role.name if role else ""


async def _is_admin_role(session: AsyncSession, role_id: int) -> bool:
    role = await role_service.get_role_by_id(session, role_id)
    return role is not None and role.name == "admin" and role.is_system


async def _count_active_admins(session: AsyncSession, org_id: int) -> int:
    from sqlalchemy import func

    result = await session.execute(
        select(func.count())
        .select_from(User)
        .join(Role, User.role_id == Role.id)
        .where(
            User.organization_id == org_id,
            Role.name == "admin",
            Role.is_system == True,  # noqa: E712
            User.status == "active",
        )
    )
    return result.scalar_one()


async def _user_response_with_role_name(session: AsyncSession, user: User) -> UserResponse:
    resp = UserResponse.model_validate(user)
    resp.role_name = await _get_role_name(session, user.role_id)
    return resp


@router.get("", response_model=UserListResponse)
async def list_users(
    current_user: dict = require_permission("users", "view"),
    session: AsyncSession = Depends(get_session),
):
    org_id = int(current_user["org_id"])
    users = await UserService.list_users(session, org_id)

    cred_result = await session.execute(
        select(SessionCredential.user_id).where(SessionCredential.organization_id == org_id)
    )
    configured_user_ids = {row[0] for row in cred_result.all()}

    # Build role name lookup for the org
    roles_result = await session.execute(select(Role).where(Role.organization_id == org_id))
    role_name_map = {r.id: r.name for r in roles_result.scalars().all()}

    user_responses = []
    for u in users:
        resp = UserResponse.model_validate(u)
        resp.role_name = role_name_map.get(u.role_id, "")
        resp.session_credentials_configured = u.id in configured_user_ids
        user_responses.append(resp)

    return UserListResponse(users=user_responses, total=len(user_responses))


@router.post("", response_model=UserInviteResponse)
async def invite_user(
    body: UserInvite,
    request: Request,
    current_user: dict = require_permission("users", "edit_role"),
    session: AsyncSession = Depends(get_session),
):
    org_id = int(current_user["org_id"])
    actor_id = int(current_user["sub"])
    await owned_role_or_404(session, body.role_id, org_id)

    existing = await UserService.get_by_email(session, body.email)
    if existing:
        raise HTTPException(status_code=409, detail="User with this email already exists")

    user, invite_token = await UserService.invite_user(
        session,
        email=body.email,
        role_id=body.role_id,
        organization_id=org_id,
        actor_user_id=actor_id,
        name=body.name,
    )

    from app.models.organization import Organization

    result = await session.execute(select(Organization).where(Organization.id == org_id))
    org = result.scalar_one()
    # The account is committed whatever the email outcome: delivery is reported, not required.
    await session.commit()
    invitation_email = _send_invitation(request, body.email, invite_token, org.name)
    response = await _user_response_with_role_name(session, user)
    return UserInviteResponse(**response.model_dump(), invitation_email=invitation_email)


@router.post("/bulk-invite", response_model=BulkInviteResponse)
async def bulk_invite(
    body: BulkInvite,
    request: Request,
    current_user: dict = require_permission("users", "edit_role"),
    session: AsyncSession = Depends(get_session),
):
    org_id = int(current_user["org_id"])
    actor_id = int(current_user["sub"])
    # Checked up front so one bad role invites nobody rather than half the list.
    for role_id in {invite.role_id for invite in body.invites}:
        await owned_role_or_404(session, role_id, org_id)

    from app.models.organization import Organization

    org = (await session.execute(select(Organization).where(Organization.id == org_id))).scalar_one()

    results: list[BulkInviteResult] = []
    tokens: dict[str, str] = {}
    for invite in body.invites:
        existing = await UserService.get_by_email(session, invite.email)
        if existing:
            results.append(BulkInviteResult(email=invite.email, status="already_exists"))
            continue

        user, invite_token = await UserService.invite_user(
            session,
            email=invite.email,
            role_id=invite.role_id,
            organization_id=org_id,
            actor_user_id=actor_id,
            name=invite.name,
        )
        tokens[invite.email] = invite_token
        results.append(BulkInviteResult(email=invite.email, status="invited", user_id=user.id))

    await session.commit()
    for r in results:
        if r.status == "invited":
            r.invitation_email = _send_invitation(request, r.email, tokens[r.email], org.name)
    return BulkInviteResponse(results=results, total_invited=sum(1 for r in results if r.status == "invited"))


@router.get("/{user_id}", response_model=UserResponse)
async def get_user(
    user_id: int,
    current_user: dict = require_permission("users", "view"),
    session: AsyncSession = Depends(get_session),
):
    user = await owned_user_or_404(session, user_id, int(current_user["org_id"]))
    return await _user_response_with_role_name(session, user)


@router.patch("/{user_id}", response_model=UserResponse)
async def update_user(
    user_id: int,
    body: UserUpdate,
    current_user: dict = require_permission("users", "edit_role"),
    session: AsyncSession = Depends(get_session),
):
    org_id = int(current_user["org_id"])
    actor_id = int(current_user["sub"])

    user = await owned_user_or_404(session, user_id, org_id)

    if body.role_id and body.role_id != user.role_id:
        await owned_role_or_404(session, body.role_id, org_id)
        if await _is_admin_role(session, user.role_id) and not await _is_admin_role(session, body.role_id):
            admin_count = await _count_active_admins(session, user.organization_id)
            if admin_count <= 1:
                raise HTTPException(
                    status_code=400,
                    detail="Cannot change role of the last active admin",
                )
        user = await UserService.update_role(session, user, body.role_id, actor_id)
    if body.name is not None and body.name != (user.name or ""):
        old_name = user.name
        user.name = body.name
        await session.flush()
        await log_action(
            session,
            user_id=actor_id,
            entity_type="user",
            entity_id=user.id,
            action="update",
            details={"field": "name", "new_value": body.name, "target_email": user.email},
            previous_value={"field": "name", "old_value": old_name},
        )

    await session.commit()
    await session.refresh(user)
    return await _user_response_with_role_name(session, user)


@router.post("/{user_id}/deactivate", response_model=UserResponse)
async def deactivate_user(
    user_id: int,
    current_user: dict = require_permission("users", "deactivate"),
    session: AsyncSession = Depends(get_session),
):
    actor_id = int(current_user["sub"])

    user = await owned_user_or_404(session, user_id, int(current_user["org_id"]))

    if user.id == actor_id:
        raise HTTPException(status_code=400, detail="Cannot deactivate yourself")

    if await _is_admin_role(session, user.role_id):
        admin_count = await _count_active_admins(session, user.organization_id)
        if admin_count <= 1:
            raise HTTPException(status_code=400, detail="Cannot deactivate the last active admin")

    user = await UserService.deactivate(session, user, actor_id)
    await session.commit()
    await session.refresh(user)
    return await _user_response_with_role_name(session, user)


@router.post("/{user_id}/lock")
async def lock_user(
    user_id: int,
    current_user: dict = require_permission("users", "deactivate"),
    session: AsyncSession = Depends(get_session),
):
    actor_id = int(current_user["sub"])

    user = await owned_user_or_404(session, user_id, int(current_user["org_id"]))

    if user.id == actor_id:
        raise HTTPException(status_code=400, detail="Cannot lock yourself")

    if await _is_admin_role(session, user.role_id):
        admin_count = await _count_active_admins(session, user.organization_id)
        if admin_count <= 1:
            raise HTTPException(status_code=400, detail="Cannot lock the last active admin")

    old_status = user.status
    user.status = "locked"
    await session.flush()
    await log_action(
        session,
        user_id=actor_id,
        entity_type="user",
        entity_id=user.id,
        action="lock",
        details={
            "target_email": user.email,
            "description": f"Locked {user.email}",
        },
        previous_value={"status": old_status},
    )
    await session.commit()
    await session.refresh(user)
    return await _user_response_with_role_name(session, user)


@router.post("/{user_id}/activate", response_model=UserResponse)
async def activate_user(
    user_id: int,
    current_user: dict = require_permission("users", "deactivate"),
    session: AsyncSession = Depends(get_session),
):
    actor_id = int(current_user["sub"])

    user = await owned_user_or_404(session, user_id, int(current_user["org_id"]))

    if user.status != "invited":
        raise HTTPException(status_code=400, detail="Only invited users can be activated")

    user = await UserService.activate(session, user, actor_id)
    await session.commit()
    await session.refresh(user)
    return await _user_response_with_role_name(session, user)


@router.post("/{user_id}/reactivate", response_model=UserResponse)
async def reactivate_user(
    user_id: int,
    current_user: dict = require_permission("users", "deactivate"),
    session: AsyncSession = Depends(get_session),
):
    actor_id = int(current_user["sub"])

    user = await owned_user_or_404(session, user_id, int(current_user["org_id"]))

    if user.status != "deactivated":
        raise HTTPException(status_code=400, detail="Only deactivated users can be reactivated")

    user = await UserService.reactivate(session, user, actor_id)
    await session.commit()
    await session.refresh(user)
    return await _user_response_with_role_name(session, user)


@router.delete("/{user_id}")
async def delete_user(
    user_id: int,
    current_user: dict = require_permission("users", "delete"),
    session: AsyncSession = Depends(get_session),
):
    actor_id = int(current_user["sub"])

    user = await owned_user_or_404(session, user_id, int(current_user["org_id"]))

    if user.status != "deactivated":
        raise HTTPException(status_code=400, detail="Only deactivated users can be deleted")

    # Check if user has ever been an actor in the audit log (performed actions)
    from sqlalchemy import func

    audit_count_result = await session.execute(
        select(func.count()).select_from(AuditLog).where(AuditLog.user_id == user_id)
    )
    audit_count = audit_count_result.scalar_one()
    if audit_count > 0:
        raise HTTPException(
            status_code=400,
            detail="Cannot delete user with audit log activity. They have performed actions in the system.",
        )

    await UserService.delete_user(session, user, actor_id)
    await session.commit()
    return {"message": "User deleted"}


@router.post("/{user_id}/resend-invite")
async def resend_invite(
    user_id: int,
    request: Request,
    current_user: dict = require_permission("users", "invite"),
    session: AsyncSession = Depends(get_session),
):
    org_id = int(current_user["org_id"])
    actor_id = int(current_user["sub"])

    user = await owned_user_or_404(session, user_id, int(current_user["org_id"]))

    if user.status != "invited":
        raise HTTPException(status_code=400, detail="Can only resend invites to users with invited status")

    invite_token = AuthService.generate_invite_token(user.id, user.email)

    from app.models.organization import Organization

    result = await session.execute(select(Organization).where(Organization.id == org_id))
    org = result.scalar_one()
    delivery = _send_invitation(request, user.email, invite_token, org.name)
    if delivery == "not_configured":
        raise HTTPException(
            status_code=409,
            detail=f"Email (SMTP) is not set up, so no invitation was sent. {_NO_SMTP_NEXT_STEP}",
        )
    if delivery == "failed":
        raise HTTPException(
            status_code=502,
            detail="Could not send the invitation email. Check the email (SMTP) settings and try again.",
        )

    await log_action(
        session,
        user_id=actor_id,
        entity_type="user",
        entity_id=user.id,
        action="resend_invite",
        details={"target_email": user.email, "description": f"Resent invitation email to {user.email}"},
    )
    await session.commit()

    return {"message": "Invitation resent"}


@router.post("/{user_id}/admin-reset-password")
async def admin_reset_password(
    user_id: int,
    body: AdminResetPasswordRequest,
    request: Request,
    current_user: dict = require_permission("users", "edit_role"),
    session: AsyncSession = Depends(get_session),
):
    actor_id = int(current_user["sub"])

    user = await owned_user_or_404(session, user_id, int(current_user["org_id"]))

    if body.mode == "email":
        from datetime import datetime, timedelta, timezone

        from app.models.component import VerificationCode

        code, code_hash = AuthService.generate_verification_code()
        token = AuthService.generate_reset_token()
        verification = VerificationCode(
            user_id=user.id,
            code_hash=code_hash,
            token=token,
            purpose="password_reset",
            # The reset link and code share one 60-minute window.
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=60),
        )
        session.add(verification)
        await session.flush()

        reset_link = f"{public_base_url(request)}/reset-password?token={token}"
        sent = EmailService.send_password_reset(user.email, code, reset_link)
        if not sent:
            # Do not claim success and do not persist the unusable code: the admin
            # needs to know the email did not go out (e.g. bad SMTP credentials).
            raise HTTPException(
                status_code=502,
                detail="Could not send the password reset email. Check the email (SMTP) settings and try again.",
            )

        await log_action(
            session,
            user_id=actor_id,
            entity_type="user",
            entity_id=user.id,
            action="admin_reset_password",
            details={
                "mode": "email",
                "target_email": user.email,
                "description": f"Sent password reset email to {user.email}",
            },
        )
        await session.commit()
        return {"message": "Password reset email sent"}

    elif body.mode == "temporary":
        if not body.temporary_password:
            raise HTTPException(status_code=400, detail="Temporary password is required")

        user.password_hash = AuthService.hash_password(body.temporary_password)
        await session.flush()

        await log_action(
            session,
            user_id=actor_id,
            entity_type="user",
            entity_id=user.id,
            action="admin_reset_password",
            details={
                "mode": "temporary",
                "target_email": user.email,
                "description": f"Set temporary password for {user.email}",
            },
        )
        await session.commit()
        return {"message": "Temporary password set"}

    else:
        raise HTTPException(status_code=400, detail="Mode must be 'email' or 'temporary'")


@router.post("/accept-invite")
async def accept_invite(body: AcceptInviteRequest, session: AsyncSession = Depends(get_session)):
    try:
        payload = AuthService.validate_invite_token(body.token)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid or expired invitation")

    user = await UserService.get_by_id(session, int(payload["sub"]))
    if not user or user.status != "invited":
        raise HTTPException(status_code=400, detail="Invalid invitation")

    user.password_hash = AuthService.hash_password(body.password)
    user.status = "active"
    if body.name:
        user.name = body.name
    await session.flush()

    from app.services.audit_service import log_action

    await log_action(
        session,
        user_id=user.id,
        entity_type="user",
        entity_id=user.id,
        action="accept_invite",
        details={"email": user.email},
    )
    await session.commit()

    role = await role_service.get_role_by_id(session, user.role_id)
    role_name = role.name if role else ""
    token = AuthService.create_token(user.id, user.email, user.role_id, user.organization_id, role_name=role_name)
    return {"access_token": token, "token_type": "bearer"}
