"""Admin creation helper; the command-line entrypoint that took a password in its arguments is retired.

``python -m app.cli.create_admin`` (and its ``python -m app.cli`` alias) put the admin password in process
arguments, readable by other accounts on the host. Both now refuse with exit 64 and point to ``./bioaf setup``,
the setup wizard that creates the first admin in the web UI. They parse no argument, read no stdin and import
neither settings nor the database (nov_sec plan 08C). No replacement noninteractive interface exists.

:func:`create_admin_user` stays for internal callers; its database imports are local so the retired entrypoint
stays light.
"""

import re
import sys
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

EX_USAGE = 64
RETIRED = (
    "This command is retired: it took the admin password in its process arguments. Create the first admin with "
    "./bioaf setup, which issues a setup code for the web UI. Remove any automation that calls this command."
)


def main() -> int:
    print(RETIRED, file=sys.stderr)
    return EX_USAGE


def _validate_email(email: str) -> None:
    pattern = r"^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$"
    if not re.match(pattern, email):
        raise ValueError(f"Invalid email: {email}")


def _validate_slug(slug: str) -> None:
    pattern = r"^[a-z0-9]+(?:-[a-z0-9]+)*$"
    if not re.match(pattern, slug):
        raise ValueError(
            f"Invalid org slug: {slug}. Must be lowercase alphanumeric with hyphens, no spaces or special characters."
        )


async def create_admin_user(
    session: "AsyncSession",
    email: str,
    password: str,
    org_name: str,
    org_slug: str,
) -> None:
    """Create an admin user and organization for bioAF.

    Idempotent: if a user with the given email already exists, this is a no-op.
    """
    from sqlalchemy import select

    from app.models.organization import Organization
    from app.models.user import User
    from app.platform.platform_config_service import PlatformConfigService
    from app.services.auth_service import AuthService

    _validate_email(email)
    _validate_slug(org_slug)

    # Check if user already exists (idempotent)
    result = await session.execute(select(User).where(User.email == email))
    existing_user = result.scalar_one_or_none()
    if existing_user is not None:
        return

    # Create organization
    org = Organization(name=org_name, setup_complete=True, smtp_configured=False)
    session.add(org)
    await session.flush()

    # Seed built-in roles
    from app.services.bootstrap_roles import seed_builtin_roles

    role_map = await seed_builtin_roles(session, org.id)

    # Seed default Literature Sources for the new org.
    from app.services.bootstrap_literature import seed_literature_sources

    await seed_literature_sources(session, org.id)

    # Create admin user with bcrypt-hashed password
    password_hash = AuthService.hash_password(password)
    user = User(
        email=email,
        password_hash=password_hash,
        role_id=role_map["admin"],
        organization_id=org.id,
        status="active",
    )
    session.add(user)
    await session.flush()

    # Seed default Lab Knowledge vocabularies (ADR-060).
    from app.services.bootstrap_lab_knowledge import (
        seed_default_lab_document_tags,
        seed_default_sdr_categories,
    )

    await seed_default_lab_document_tags(session, org.id, user.id)
    await seed_default_sdr_categories(session, org.id, user.id)

    # Set org_slug in platform_config
    await PlatformConfigService.set(session, "org_slug", org_slug)

    await session.commit()


if __name__ == "__main__":
    raise SystemExit(main())
