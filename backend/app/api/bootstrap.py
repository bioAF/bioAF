import logging
from datetime import datetime, timedelta, timezone

import jwt
from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import require_permission
from app.config import settings
from app.database import get_session
from app.platform.cloud_provider import get_cloud_provider
from app.models.organization import Organization
from app.models.user import User
from app.schemas.bootstrap import (
    ConfigureOrgRequest,
    ConfigureSmtpRequest,
    CreateAdminRequest,
    GenerateSetupCodeResponse,
    OrgSettingsResponse,
    SmtpSettingsResponse,
    TestSmtpRequest,
    TestSmtpResponse,
    VerifySetupCodeRequest,
    VerifySetupCodeResponse,
)
from app.services.audit_service import log_action
from app.services.auth_service import AuthService
from app.services.component_service import ComponentService
from app.services.email_service import EmailService
from app.services.setup_code_service import SetupCodeService
from app.services.user_service import UserService

logger = logging.getLogger("bioaf.bootstrap.api")

router = APIRouter(prefix="/api/bootstrap", tags=["bootstrap"])


async def _get_org(session: AsyncSession) -> Organization | None:
    """The installation's organization, for unauthenticated discovery and first-run bootstrap only.
    Authenticated reads and writes use ``_caller_org``."""
    result = await session.execute(select(Organization).limit(1))
    return result.scalar_one_or_none()


async def _caller_org(session: AsyncSession, current_user: dict) -> Organization | None:
    """The authenticated caller's own organization (from their trusted principal), never another's."""
    return await session.get(Organization, int(current_user["org_id"]))


async def _has_admin(session: AsyncSession) -> bool:
    """Check whether any admin user exists."""
    from app.models.role import Role

    result = await session.execute(
        select(User.id).join(Role, User.role_id == Role.id).where(Role.name == "admin").limit(1)
    )
    return result.scalar_one_or_none() is not None


async def _get_admin_user(session: AsyncSession) -> User | None:
    """Return the first admin user, or None."""
    from app.models.role import Role

    result = await session.execute(
        select(User).join(Role, User.role_id == Role.id).where(Role.name == "admin").limit(1)
    )
    return result.scalar_one_or_none()


def _validate_setup_token(request: Request) -> dict:
    """Extract and validate a setup JWT from the Authorization header."""
    auth_header = request.headers.get("Authorization")
    if not auth_header or not auth_header.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Setup token required")
    token = auth_header.split(" ", 1)[1]
    try:
        payload = jwt.decode(token, settings.jwt_secret_key, algorithms=[settings.jwt_algorithm])
        if payload.get("purpose") != "setup":
            raise HTTPException(status_code=401, detail="Not a setup token")
        return payload
    except jwt.PyJWTError:
        raise HTTPException(status_code=401, detail="Invalid or expired setup token")


@router.get("/status")
async def get_bootstrap_status(request: Request, session: AsyncSession = Depends(get_session)):
    org = await _get_org(session)
    has_admin_user = await _has_admin(session) if org else False
    has_code = bool(org and org.setup_code_hash is not None) if org else False

    in_flight_row = (
        await session.execute(
            text(
                "SELECT 1 FROM component_states "
                "WHERE enabled = true AND status IN ('queued_for_infra', 'provisioning') "
                "LIMIT 1"
            )
        )
    ).first()

    result: dict = {
        "setup_complete": org.setup_complete if org else False,
        "has_setup_code": has_code,
        "has_admin": has_admin_user,
        "has_in_flight_components": in_flight_row is not None,
        # The install's cloud identity (gcp | aws). Surfaced unauthenticated so
        # the first-run setup wizard can render the right credentials step before
        # an admin (and thus an authenticated, permissioned session) exists. Not
        # sensitive: it is just which cloud this deployment targets.
        "cloud_provider": await get_cloud_provider(session),
    }

    # Only include smtp_configured for authenticated callers to avoid
    # leaking deployment state to unauthenticated users (pentest #3).
    if getattr(request.state, "current_user", None) is not None:
        result["smtp_configured"] = org.smtp_configured if org else False
        # The active backend's BAL capabilities, so the frontend useCapabilities()
        # hook can gate UI on what this stack supports (Phase 4b). Same
        # authenticated-only gating as smtp_configured (deployment detail). Fail
        # safe to the minimal set if the registry is not yet initialized.
        from app.adapters.capabilities import ProviderCapabilities
        from app.adapters.registry import get_active_capabilities

        try:
            caps = get_active_capabilities()
        except RuntimeError:
            caps = ProviderCapabilities()
        result["capabilities"] = caps.model_dump()

    return result


@router.post("/generate-setup-code", response_model=GenerateSetupCodeResponse)
async def generate_setup_code(request: Request, session: AsyncSession = Depends(get_session)):
    """Generate a setup code for terminal-based setup. No auth required."""
    # Defense in depth: log if not from localhost/docker
    client_host = request.client.host if request.client else "unknown"
    if client_host not in ("127.0.0.1", "::1", "localhost"):
        logger.warning("generate-setup-code called from non-local address: %s", client_host)

    # If admin already exists, return already_setup
    if await _has_admin(session):
        return GenerateSetupCodeResponse(already_setup=True)

    # Get or create org
    org = await _get_org(session)
    if not org:
        org = Organization(name="My Organization", setup_complete=False, smtp_configured=False)
        session.add(org)
        await session.flush()

    code = await SetupCodeService.generate_code(session, org)
    await session.commit()

    return GenerateSetupCodeResponse(
        code=code,
        expires_at=org.setup_code_expires_at.isoformat() if org.setup_code_expires_at else None,
        already_setup=False,
    )


@router.post("/verify-setup-code", response_model=VerifySetupCodeResponse)
async def verify_setup_code(body: VerifySetupCodeRequest, session: AsyncSession = Depends(get_session)):
    """Verify a setup code and return a setup session JWT."""
    org = await _get_org(session)
    if not org:
        raise HTTPException(status_code=401, detail="Invalid setup code")

    valid = await SetupCodeService.verify_code(session, org, body.code)
    if not valid:
        raise HTTPException(status_code=401, detail="Invalid or expired setup code")

    await session.commit()

    # Issue a short-lived setup JWT
    payload = {
        "purpose": "setup",
        "org_id": org.id,
        "iat": datetime.now(timezone.utc),
        "exp": datetime.now(timezone.utc) + timedelta(minutes=15),
    }
    setup_token = jwt.encode(payload, settings.jwt_secret_key, algorithm=settings.jwt_algorithm)

    return VerifySetupCodeResponse(setup_token=setup_token, message="Setup code verified")


@router.post("/create-admin")
async def create_admin(body: CreateAdminRequest, request: Request, session: AsyncSession = Depends(get_session)):
    # Require setup token
    _validate_setup_token(request)

    # If an admin already exists, treat the call as an update. This supports
    # the wizard's Back/Forward navigation: a user who walks back to the
    # Create Admin step and clicks Continue again is not blocked, and an
    # edit to email/name/password lands as expected.
    existing_admin = await _get_admin_user(session)
    if existing_admin:
        org = await _get_org(session)
        org_id = org.id if org else existing_admin.organization_id
        existing_admin.email = body.email
        if body.name is not None:
            existing_admin.name = body.name
        existing_admin.password_hash = AuthService.hash_password(body.password)
        await session.flush()
        await session.commit()
        token = AuthService.create_token(
            existing_admin.id,
            existing_admin.email,
            existing_admin.role_id,
            org_id,
            role_name="admin",
        )
        return {
            "message": "Admin account updated",
            "access_token": token,
            "token_type": "bearer",
        }

    # Get or create organization
    org = await _get_org(session)
    if not org:
        org = Organization(name="My Organization", setup_complete=False, smtp_configured=False)
        session.add(org)
        await session.flush()

    # Seed built-in roles for this organization
    from app.services.bootstrap_roles import seed_builtin_roles

    role_map = await seed_builtin_roles(session, org.id)

    # Seed default Literature Sources (PubMed, bioRxiv, Europe PMC,
    # Semantic Scholar) so the lab can search immediately.
    from app.services.bootstrap_literature import seed_literature_sources

    await seed_literature_sources(session, org.id)

    # Create admin user
    user = await UserService.create_user(
        session,
        email=body.email,
        password=body.password,
        role_id=role_map["admin"],
        organization_id=org.id,
        name=body.name,
        status="active",
    )

    # Seed default Lab Knowledge vocabularies (document tags) now that an admin
    # user exists to own them (ADR-060).
    from app.services.bootstrap_lab_knowledge import (
        seed_default_lab_document_tags,
        seed_default_sdr_categories,
    )

    await seed_default_lab_document_tags(session, org.id, user.id)
    await seed_default_sdr_categories(session, org.id, user.id)

    # Initialize component states
    await ComponentService.initialize_states(session)

    # Seed default environments now that org + admin exist.  These are
    # idempotent and run on each backend startup as well, but invoking
    # them here means the user lands on a fully populated picker on
    # first install without waiting for a restart.
    from app.services.bootstrap_bamtofastq import ensure_bamtofastq_pipeline
    from app.services.environment_service import (
        ensure_default_notebook_environment,
        ensure_default_pipeline_environment,
        ensure_default_work_node_environment,
    )

    try:
        await ensure_default_work_node_environment(session)
        await ensure_default_pipeline_environment(session)
        await ensure_default_notebook_environment(session)
        await ensure_bamtofastq_pipeline(session)
    except Exception as e:
        logger.warning("Default environment seed during bootstrap failed: %s", e)

    await session.commit()

    # Issue JWT token
    token = AuthService.create_token(user.id, user.email, user.role_id, org.id, role_name="admin")

    return {
        "message": "Admin account created",
        "access_token": token,
        "token_type": "bearer",
    }


@router.post("/configure-org")
async def configure_org(
    body: ConfigureOrgRequest,
    current_user: dict = require_permission("infrastructure", "configure"),
    session: AsyncSession = Depends(get_session),
):

    org = await _caller_org(session, current_user)
    if not org:
        raise HTTPException(status_code=404, detail="Organization not found")

    old_name = org.name
    org.name = body.org_name
    await session.flush()

    await log_action(
        session,
        user_id=int(current_user["sub"]),
        entity_type="organization",
        entity_id=org.id,
        action="configure",
        details={"name": body.org_name},
        previous_value={"name": old_name},
    )
    await session.commit()

    return {"message": "Organization configured"}


@router.get("/org-settings", response_model=OrgSettingsResponse)
async def get_org_settings(
    current_user: dict = require_permission("infrastructure", "configure"),
    session: AsyncSession = Depends(get_session),
):
    """The caller's saved organization name, so a returning administrator can review it. Kept out
    of the public status, which anyone can read."""
    org = await _caller_org(session, current_user)
    if org is None:
        raise HTTPException(status_code=404, detail="Organization not found")
    return OrgSettingsResponse(org_name=org.name)


@router.get("/smtp-settings", response_model=SmtpSettingsResponse)
async def get_smtp_settings(
    current_user: dict = require_permission("infrastructure", "configure"),
    session: AsyncSession = Depends(get_session),
):

    org = await _caller_org(session, current_user)
    if not org:
        return SmtpSettingsResponse(
            host="",
            port=587,
            username="",
            password="",
            from_address="",
            encryption="starttls",
            configured=False,
        )

    # Mask the password for display
    masked_password = ""
    if org.smtp_password:
        masked_password = (
            org.smtp_password[:2] + "***" + org.smtp_password[-2:] if len(org.smtp_password) > 4 else "***"
        )

    return SmtpSettingsResponse(
        host=org.smtp_host,
        port=org.smtp_port,
        username=org.smtp_username,
        password=masked_password,
        from_address=org.smtp_from_address,
        encryption=org.smtp_encryption,
        configured=org.smtp_configured,
    )


@router.post("/configure-smtp")
async def configure_smtp(
    body: ConfigureSmtpRequest,
    current_user: dict = require_permission("infrastructure", "configure"),
    session: AsyncSession = Depends(get_session),
):

    org = await _caller_org(session, current_user)
    if not org:
        raise HTTPException(status_code=404, detail="Organization not found")

    # An absent or empty password means "keep the stored one". The settings form
    # cannot round-trip the real password (GET returns it masked), so a save that
    # only changed the host would otherwise clear the credential and silently break
    # invites, password resets, and every notification email.
    effective_password = body.password if body.password else org.smtp_password

    # Persist to database
    org.smtp_host = body.host
    org.smtp_port = body.port
    org.smtp_username = body.username
    org.smtp_password = effective_password
    org.smtp_from_address = body.from_address
    org.smtp_encryption = body.encryption
    org.smtp_configured = True
    await session.flush()

    # Also update in-memory settings for immediate use
    from app.services.email_service import apply_smtp_to_settings

    apply_smtp_to_settings(
        host=body.host,
        port=body.port,
        username=body.username,
        password=effective_password,
        from_address=body.from_address,
        encryption=body.encryption,
    )

    await log_action(
        session,
        user_id=int(current_user["sub"]),
        entity_type="organization",
        entity_id=org.id,
        action="configure_smtp",
        details={
            "host": body.host,
            "port": body.port,
            "from_address": body.from_address,
            "encryption": body.encryption,
        },
    )
    await session.commit()

    return {"message": "SMTP configured"}


@router.post("/test-smtp", response_model=TestSmtpResponse)
async def test_smtp(
    body: TestSmtpRequest,
    current_user: dict = require_permission("infrastructure", "configure"),
    session: AsyncSession = Depends(get_session),
):

    if not EmailService.is_configured():
        return TestSmtpResponse(status="failed", to=body.to, detail="SMTP not configured")

    import smtplib
    import ssl
    from email.mime.multipart import MIMEMultipart
    from email.mime.text import MIMEText

    from app.config import settings as smtp_settings
    from app.services import smtp_transport

    subject = "bioAF - Test Email"
    body_html = """
    <div style="font-family: sans-serif; max-width: 600px;">
        <h2>bioAF Test Email</h2>
        <p>This is a test email from your bioAF platform.</p>
        <p>If you received this, your SMTP settings are working correctly.</p>
    </div>
    """

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = smtp_settings.smtp_from_address
    msg["To"] = body.to
    msg.attach(MIMEText(body_html, "html"))

    try:
        smtp_transport.send_with_settings(msg, smtp_settings)
        return TestSmtpResponse(status="sent", to=body.to, detail=f"Test email sent to {body.to}")
    except smtplib.SMTPAuthenticationError as e:
        raw = e.smtp_error.decode() if isinstance(e.smtp_error, bytes) else str(e.smtp_error)
        return TestSmtpResponse(
            status="failed",
            to=body.to,
            detail=f"Login rejected by the email provider. Check your username and password. (Server said: {raw})",
        )
    except smtplib.SMTPRecipientsRefused as e:
        details = "; ".join(f"{addr}: {err[1].decode()}" for addr, err in e.recipients.items())
        return TestSmtpResponse(
            status="failed",
            to=body.to,
            detail=f"The email provider refused the recipient address. ({details})",
        )
    except smtplib.SMTPSenderRefused as e:
        raw = e.smtp_error.decode() if isinstance(e.smtp_error, bytes) else str(e.smtp_error)
        return TestSmtpResponse(
            status="failed",
            to=body.to,
            detail=f"The email provider rejected the From address '{e.sender}'. "
            f"You may need to verify this address with your provider. (Server said: {raw})",
        )
    except smtplib.SMTPResponseException as e:
        raw = e.smtp_error.decode() if isinstance(e.smtp_error, bytes) else str(e.smtp_error)
        return TestSmtpResponse(
            status="failed",
            to=body.to,
            detail=f"The email provider returned an error. (Code {e.smtp_code}: {raw})",
        )
    except ssl.SSLCertVerificationError:
        return TestSmtpResponse(
            status="failed",
            to=body.to,
            detail=f"The certificate presented by {smtp_settings.smtp_host} could not be verified, so bioAF did not "
            "send your username or password. Check the host name, or ask your administrator to trust the server's "
            "certificate authority.",
        )
    except smtplib.SMTPNotSupportedError:
        return TestSmtpResponse(
            status="failed",
            to=body.to,
            detail=f"The email server at {smtp_settings.smtp_host}:{smtp_settings.smtp_port} does not offer STARTTLS, "
            "so bioAF did not send your username or password. Check the port and encryption settings.",
        )
    except smtplib.SMTPConnectError:
        return TestSmtpResponse(
            status="failed",
            to=body.to,
            detail=f"Could not connect to {smtp_settings.smtp_host}:{smtp_settings.smtp_port}. "
            "Check the host, port, and encryption settings.",
        )
    except (TimeoutError, OSError) as e:
        return TestSmtpResponse(
            status="failed",
            to=body.to,
            detail=f"Could not reach the email server at {smtp_settings.smtp_host}:{smtp_settings.smtp_port}. "
            f"Check your host and port settings. ({e})",
        )
    except Exception as e:
        logger.error("SMTP test unexpected error: %s", e, exc_info=True)
        return TestSmtpResponse(
            status="failed",
            to=body.to,
            detail="Unexpected error while testing email delivery",
        )


@router.post("/complete")
async def complete_setup(
    current_user: dict = require_permission("infrastructure", "configure"),
    session: AsyncSession = Depends(get_session),
):

    org = await _caller_org(session, current_user)
    if not org:
        raise HTTPException(status_code=404, detail="Organization not found")

    org.setup_complete = True
    await session.flush()

    await log_action(
        session,
        user_id=int(current_user["sub"]),
        entity_type="organization",
        entity_id=org.id,
        action="complete_setup",
        details={"setup_complete": True},
    )
    await session.commit()
    await _record_setup_completion(session)

    return {"message": "Setup complete"}


async def _record_setup_completion(session: AsyncSession) -> None:
    """Mark setup complete for installation metrics, reserving the baseline if the admin opted in.

    Runs after setup is committed and never changes its outcome (ADR-075)."""
    from app.services.install_metrics.state import InstallMetricsService

    try:
        await InstallMetricsService.setup_completed(session)
        await session.commit()
    except Exception:
        await session.rollback()
        logger.error("install_metrics setup_completion=failed code=record_failed")
