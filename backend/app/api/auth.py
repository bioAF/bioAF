from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_session
from app.models.component import VerificationCode
from app.schemas.auth import (
    ChangePasswordRequest,
    LoginRequest,
    LoginResponse,
    PasswordResetConfirm,
    PasswordResetRequest,
    UpdateProfileRequest,
    UserProfile,
    VerifyEmailRequest,
)
from app.schemas.session_credential import SessionCredentialRequest, SessionCredentialResponse
from app.services.access_log_service import AccessLogService
from app.services.audit_service import log_action
from app.services import notebook_access_grant, role_service
from app.services.auth_service import OLD_INVITE_PLACEHOLDER, AuthService
from app.services.email_service import EmailService
from app.services.session_credential_service import SessionCredentialService
from app.services.user_service import UserService

router = APIRouter(prefix="/api/auth", tags=["auth"])


@router.post("/login", response_model=LoginResponse)
async def login(body: LoginRequest, session: AsyncSession = Depends(get_session)):
    user = await UserService.get_by_email(session, body.email)
    if user is not None and user.is_service_account:
        # Service accounts cannot acquire a JWT through password login.
        await log_action(
            session,
            user_id=user.id,
            entity_type="auth",
            entity_id=user.id,
            action="login_failed",
            details={"email": body.email, "reason": "service_account_login_blocked"},
        )
        await session.commit()
        raise HTTPException(status_code=401, detail="Invalid email or password")
    if (
        not user
        or body.password == OLD_INVITE_PLACEHOLDER
        or not AuthService.verify_password(body.password, user.password_hash)
    ):
        await log_action(
            session,
            user_id=user.id if user else None,
            entity_type="auth",
            entity_id=user.id if user else 0,
            action="login_failed",
            details={"email": body.email, "reason": "invalid_credentials"},
        )
        await session.commit()
        raise HTTPException(status_code=401, detail="Invalid email or password")

    if user.status == "deactivated":
        await log_action(
            session,
            user_id=user.id,
            entity_type="auth",
            entity_id=user.id,
            action="login_failed",
            details={"email": body.email, "reason": "account_deactivated"},
        )
        await session.commit()
        raise HTTPException(status_code=403, detail="Account deactivated")

    if user.status == "invited":
        raise HTTPException(
            status_code=403,
            detail="This account is not active yet. Accept your invitation, or ask an administrator to activate it.",
        )

    user.last_login = datetime.now(timezone.utc)
    role = await role_service.get_role_by_id(session, user.role_id)
    role_name = role.name if role else ""
    token = AuthService.create_token(
        user.id, user.email, user.role_id, user.organization_id, role_name=role_name, name=user.name
    )

    await log_action(session, user_id=user.id, entity_type="auth", entity_id=user.id, action="login")
    await AccessLogService.log_access(
        session,
        user.organization_id,
        user.id,
        "auth",
        str(user.id),
        "login",
        {"email": user.email},
    )
    await session.commit()

    return LoginResponse(access_token=token)


@router.post("/logout")
async def logout(request: Request, session: AsyncSession = Depends(get_session)):
    current_user = request.state.current_user
    user_id = int(current_user["sub"])
    await log_action(
        session,
        user_id=user_id,
        entity_type="auth",
        entity_id=user_id,
        action="logout",
    )
    # Signing out also ends access to notebook sessions opened through the protected gateway.
    await notebook_access_grant.revoke_user_access(session, user_id)
    await session.commit()
    return {"message": "Logged out"}


@router.post("/refresh", response_model=LoginResponse)
async def refresh_token(request: Request, session: AsyncSession = Depends(get_session)):
    current_user = request.state.current_user
    user_id = int(current_user["sub"])
    user = await UserService.get_by_id(session, user_id)
    if not user or user.status != "active":
        raise HTTPException(status_code=401, detail="User not found or inactive")

    role = await role_service.get_role_by_id(session, user.role_id)
    role_name = role.name if role else ""
    token = AuthService.create_token(
        user.id, user.email, user.role_id, user.organization_id, role_name=role_name, name=user.name
    )
    return LoginResponse(access_token=token)


@router.post("/verify-email")
async def verify_email(body: VerifyEmailRequest, session: AsyncSession = Depends(get_session)):
    user = await UserService.get_by_email(session, body.email)
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    from sqlalchemy import select

    result = await session.execute(
        select(VerificationCode)
        .where(VerificationCode.user_id == user.id)
        .where(VerificationCode.purpose == "email_verification")
        .where(VerificationCode.used == False)  # noqa: E712
        .where(VerificationCode.expires_at > datetime.now(timezone.utc))
        .order_by(VerificationCode.created_at.desc())
        .limit(1)
    )
    code_record = result.scalar_one_or_none()

    if not code_record or not AuthService.verify_code(body.code, code_record.code_hash):
        raise HTTPException(status_code=400, detail="Invalid or expired verification code")

    code_record.used = True
    await session.flush()

    await log_action(session, user_id=user.id, entity_type="auth", entity_id=user.id, action="verify_email")
    await session.commit()

    return {"message": "Email verified successfully"}


@router.post("/request-reset")
async def request_reset(body: PasswordResetRequest, request: Request, session: AsyncSession = Depends(get_session)):
    user = await UserService.get_by_email(session, body.email)
    if not user:
        # Don't reveal whether email exists
        return {"message": "If the email exists, a reset link has been sent"}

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

    from app.url_utils import public_base_url

    reset_link = f"{public_base_url(request)}/reset-password?token={token}"
    # Self-service path returns the same generic message whether or not the email
    # sent, to avoid revealing which addresses have accounts.
    EmailService.send_password_reset(user.email, code, reset_link)

    await log_action(session, user_id=user.id, entity_type="auth", entity_id=user.id, action="request_reset")
    await session.commit()

    return {"message": "If the email exists, a reset link has been sent"}


async def _active_reset_code(session: AsyncSession, token: str) -> VerificationCode | None:
    """Return the unused, unexpired password-reset code for a token, or None."""
    if not token:
        return None
    from sqlalchemy import select

    result = await session.execute(
        select(VerificationCode)
        .where(VerificationCode.token == token)
        .where(VerificationCode.purpose == "password_reset")
        .where(VerificationCode.used == False)  # noqa: E712
        .where(VerificationCode.expires_at > datetime.now(timezone.utc))
        .limit(1)
    )
    return result.scalar_one_or_none()


@router.get("/reset-password/validate")
async def validate_reset_token(token: str = "", session: AsyncSession = Depends(get_session)):
    """Report whether a reset link is still usable, without leaking who it belongs to."""
    code_record = await _active_reset_code(session, token)
    return {"valid": code_record is not None}


@router.post("/reset-password")
async def reset_password(body: PasswordResetConfirm, session: AsyncSession = Depends(get_session)):
    code_record = await _active_reset_code(session, body.token)
    if not code_record or not AuthService.verify_code(body.code, code_record.code_hash):
        raise HTTPException(status_code=400, detail="Invalid or expired reset code")

    user = await UserService.get_by_id(session, code_record.user_id)
    if not user:
        raise HTTPException(status_code=400, detail="Invalid or expired reset code")

    code_record.used = True
    user.password_hash = AuthService.hash_password(body.new_password)
    await session.flush()

    await log_action(session, user_id=user.id, entity_type="auth", entity_id=user.id, action="reset_password")
    await session.commit()

    return {"message": "Password reset successfully"}


@router.get("/me", response_model=UserProfile)
async def get_current_user(request: Request, session: AsyncSession = Depends(get_session)):
    current_user = request.state.current_user
    user_id = int(current_user["sub"])
    user = await UserService.get_by_id(session, user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    profile = UserProfile.model_validate(user)
    role = await role_service.get_role_by_id(session, user.role_id)
    profile.role_name = role.name if role else ""
    from app.schemas.auth import PermissionEntry

    perms = await role_service.get_role_permissions(session, user.role_id)
    profile.permissions = [PermissionEntry(**p) for p in perms]
    return profile


@router.patch("/me")
async def update_own_profile(
    body: UpdateProfileRequest,
    request: Request,
    session: AsyncSession = Depends(get_session),
):
    current_user = request.state.current_user
    user_id = int(current_user["sub"])
    user = await UserService.get_by_id(session, user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    name = body.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Name cannot be empty")

    old_name = user.name
    user.name = name
    await session.flush()

    await log_action(
        session,
        user_id=user.id,
        entity_type="user",
        entity_id=user.id,
        action="update_profile",
        details={"field": "name", "new_value": name},
        previous_value={"name": old_name},
    )
    await session.commit()

    return {"message": "Profile updated"}


@router.post("/me/change-password")
async def change_password(
    body: ChangePasswordRequest,
    request: Request,
    session: AsyncSession = Depends(get_session),
):
    current_user = request.state.current_user
    user_id = int(current_user["sub"])
    user = await UserService.get_by_id(session, user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    if not AuthService.verify_password(body.current_password, user.password_hash):
        raise HTTPException(status_code=400, detail="Current password is incorrect")

    user.password_hash = AuthService.hash_password(body.new_password)
    await session.flush()

    await log_action(
        session,
        user_id=user.id,
        entity_type="user",
        entity_id=user.id,
        action="change_password",
        details={"description": f"{user.email} changed their own password"},
    )
    await session.commit()

    return {"message": "Password changed successfully"}


@router.get("/me/session-credentials", response_model=SessionCredentialResponse)
async def get_session_credentials(request: Request, session: AsyncSession = Depends(get_session)):
    current_user = request.state.current_user
    user_id = int(current_user["sub"])
    cred = await SessionCredentialService.get_by_user_id(session, user_id)
    if not cred:
        return SessionCredentialResponse(configured=False)
    return SessionCredentialResponse(
        configured=True,
        username=cred.username,
        created_at=cred.created_at,
        updated_at=cred.updated_at,
    )


@router.put("/me/session-credentials", response_model=SessionCredentialResponse)
async def upsert_session_credentials(
    body: SessionCredentialRequest,
    request: Request,
    session: AsyncSession = Depends(get_session),
):
    current_user = request.state.current_user
    user_id = int(current_user["sub"])
    org_id = int(current_user["org_id"])
    email = str(current_user["email"])

    cred = await SessionCredentialService.create_or_update(
        session,
        user_id=user_id,
        org_id=org_id,
        email=email,
        password=body.password,
        username=body.username,
    )
    await session.commit()
    await session.refresh(cred)
    return SessionCredentialResponse(
        configured=True,
        username=cred.username,
        created_at=cred.created_at,
        updated_at=cred.updated_at,
    )


@router.get("/me/ssh-key")
async def get_ssh_key(request: Request, session: AsyncSession = Depends(get_session)):
    """Return the user's SSH public key, or indicate none exists."""
    current_user = request.state.current_user
    user_id = int(current_user["sub"])
    cred = await SessionCredentialService.get_by_user_id(session, user_id)
    if not cred or not cred.ssh_public_key:
        return {"configured": False, "public_key": None}
    return {"configured": True, "public_key": cred.ssh_public_key}


@router.post("/me/ssh-key/generate")
async def generate_ssh_key(request: Request, session: AsyncSession = Depends(get_session)):
    """Generate the user's SSH key (Git and Work Node login). Stores the private key, returns the public key.

    A replacement waits until none of the user's Work Nodes may still need the current key
    (plan 03B, D03-10); the current key stays unchanged and downloadable meanwhile.
    """
    current_user = request.state.current_user
    user_id = int(current_user["sub"])
    email = str(current_user["email"])

    org_id = int(current_user["org_id"])
    existing = await SessionCredentialService.get_by_user_id(session, user_id)
    if not existing:
        raise HTTPException(400, "Set up session credentials first before generating an SSH key")
    decided_on = None
    if existing.ssh_private_key or existing.ssh_public_key:
        # The database state is captured first, then the provider is read with no lock held; under the lock the
        # database must still be exactly that state (a launch committed during the provider read refuses).
        decided_on = await SessionCredentialService.key_state(session, user_id, org_id)
        await session.commit()
        await SessionCredentialService.assert_key_replaceable(session, user_id, org_id)
        await session.commit()

    cred = await SessionCredentialService.lock_for_user(session, user_id)
    if not cred:
        raise HTTPException(400, "Set up session credentials first before generating an SSH key")
    if cred.ssh_private_key or cred.ssh_public_key:
        if decided_on is None or await SessionCredentialService.key_state(session, user_id, org_id) != decided_on:
            # A launch, Stop or first key appeared while the provider was being read: decide again.
            from app.exceptions import ConflictError
            from app.services.session_credential_service import KEY_REPLACEMENT_REFUSAL

            raise ConflictError(KEY_REPLACEMENT_REFUSAL)

    private_pem, public_openssh = SessionCredentialService.generate_ssh_keypair(email)
    cred.ssh_public_key = public_openssh
    cred.ssh_private_key = private_pem
    await session.flush()

    await log_action(
        session,
        user_id=user_id,
        entity_type="session_credential",
        entity_id=cred.id,
        action="generate_ssh_key",
        details={"fingerprint": SessionCredentialService.key_fingerprint(public_openssh)},
    )
    await session.commit()

    return {
        "public_key": public_openssh,
        "message": "SSH key generated. Add the public key to your GitHub account under Settings > SSH and GPG keys, "
        "then download the key again for work node login.",
    }


@router.get("/me/ssh-key/private")
async def download_ssh_key(request: Request, session: AsyncSession = Depends(get_session)):
    """The caller's own current private key as a file (plan 03B, D03-6). No other user's key, ever.

    Uncached; the audit records actor, fingerprint and time, never key material.
    """
    from fastapi.responses import Response

    current_user = request.state.current_user
    user_id = int(current_user["sub"])
    cred = await SessionCredentialService.get_by_user_id(session, user_id)
    if not cred or not cred.ssh_private_key:
        raise HTTPException(404, "You have no SSH key yet. Generate one first.")
    await log_action(
        session,
        user_id=user_id,
        entity_type="session_credential",
        entity_id=cred.id,
        action="download_ssh_key",
        details={"fingerprint": SessionCredentialService.key_fingerprint(cred.ssh_public_key)},
    )
    await session.commit()
    body = cred.ssh_private_key if cred.ssh_private_key.endswith("\n") else cred.ssh_private_key + "\n"
    # Binary, not text/plain: browsers would save a text body as bioaf_id_rsa.txt, which the
    # Profile's instructions (mv ~/Downloads/bioaf_id_rsa ...) would not find.
    return Response(
        body,
        media_type="application/octet-stream",
        headers={
            "Cache-Control": "no-store",
            "Pragma": "no-cache",
            "Content-Disposition": 'attachment; filename="bioaf_id_rsa"',
            "X-Content-Type-Options": "nosniff",
        },
    )
