"""Maintenance enrollment hand-off (dec-sec step 00).

bioAF never provisions maintenance resources itself and never holds cloud-administrator authority. It
asks the host for the maintenance agent's key, sends the administrator to the provider's one-time
approval (AWS CloudFormation quick-create with the release-pinned template; bioAF's GCP enrollment
service), and, when the approval returns, publishes the portal address to the host for the agent, which
fetches and pins the portal's keys itself. Only public values pass through here.

The artifact locations are release inputs. Where this release publishes none, enrollment says plainly
that it is not available rather than pointing at something that does not exist.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import urllib.parse
from datetime import datetime, timezone

from app.services.host_maintenance import request_operation
from app.services.ssh_recovery import current_host_identity  # noqa: F401  (tests replace it)

# Release inputs (set by the release build for releases that publish maintenance artifacts).
AWS_TEMPLATE_URL = os.environ.get("BIOAF_MAINTENANCE_AWS_TEMPLATE_URL", "")
AWS_ARTIFACT_BUCKET = os.environ.get("BIOAF_MAINTENANCE_AWS_ARTIFACT_BUCKET", "")
AWS_PORTAL_KEY = os.environ.get("BIOAF_MAINTENANCE_AWS_PORTAL_KEY", "")
GCP_ENROLLMENT_URL = os.environ.get("BIOAF_MAINTENANCE_GCP_ENROLLMENT_URL", "")

OFFER_FILE = "host-maintenance-enrollment-offer.json"
STATE_KEY = "host_maintenance_enrollment"
UNAVAILABLE = "Browser maintenance setup is not available in this bioAF release yet."
_PORTAL_HOSTS = {
    "aws": re.compile(r"[a-z0-9]{6,20}\.execute-api\.[a-z]{2}(-[a-z]+)+-[0-9]\.amazonaws\.com"),
    "gcp": re.compile(r"bioaf-maintenance-(agent|admin)-[a-z0-9-]{1,60}\.a\.run\.app"),
}


class Unavailable(Exception):
    pass


class InvalidPortal(ValueError):
    pass


def action_url(identity, *, installation_id: str, admin_email: str, return_url: str) -> str:
    if identity.provider == "aws":
        if not (AWS_TEMPLATE_URL and AWS_ARTIFACT_BUCKET and AWS_PORTAL_KEY):
            raise Unavailable(UNAVAILABLE)
        params = urllib.parse.urlencode(
            {
                "templateURL": AWS_TEMPLATE_URL,
                "stackName": f"bioaf-host-maintenance-{installation_id}"[:128],
                "param_InstallationId": installation_id,
                "param_InstanceId": identity.instance_id,
                "param_AppRoleName": "bioaf-app",
                "param_PortalArtifactBucket": AWS_ARTIFACT_BUCKET,
                "param_PortalArtifactKey": AWS_PORTAL_KEY,
                "param_RecoveryAdminEmail": admin_email,
            }
        )
        region = identity.region
        return (
            f"https://{region}.console.aws.amazon.com/cloudformation/home?region={region}#/stacks/quickcreate?{params}"
        )
    if identity.provider == "gcp":
        if not GCP_ENROLLMENT_URL:
            raise Unavailable(UNAVAILABLE)
        params = urllib.parse.urlencode(
            {
                "installation_id": installation_id,
                "app_project": identity.account,
                "zone": identity.zone,
                "instance_name": identity.instance_name,
                "instance_id": identity.instance_id,
                "recovery_admin": admin_email,
                "return_url": return_url,
            }
        )
        return f"{GCP_ENROLLMENT_URL}?{params}"
    raise Unavailable("Browser maintenance is available for GCP and AWS servers only.")


def portal_url(provider: str, url: str) -> str:
    parts = urllib.parse.urlsplit(url or "")
    pattern = _PORTAL_HOSTS.get(provider)
    if (
        pattern is None
        or parts.scheme != "https"
        or parts.username
        or parts.password
        or parts.query
        or parts.fragment
        or not parts.hostname
        or not pattern.fullmatch(parts.hostname)
    ):
        raise InvalidPortal(url)
    return url


def publish_offer(*, provider: str, portal: str, installation_id: str) -> None:
    from app.config import settings

    offer = {"schema": 1, "portal_url": portal.rstrip("/"), "installation_id": installation_id, "provider": provider}
    directory = settings.update_status_dir
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".offer.")
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(offer, handle, sort_keys=True)
    os.chmod(tmp, 0o644)
    os.replace(tmp, os.path.join(directory, OFFER_FILE))
    request_operation("host-maintenance-enroll")


def record(provider: str, admin_portal: str | None, by: str) -> str:
    return json.dumps(
        {
            "provider": provider,
            "admin_portal_url": admin_portal,
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "by": by,
        }
    )


INSTALLATION_KEY = "host_maintenance_installation_id"


async def installation_id(session) -> str:
    """This Installation's identity for host maintenance: a UUID created once and then kept.

    It is its own record, not the installation-metrics identifier, so maintenance works whether or not an
    administrator chose to share installation metrics. Concurrent first calls agree (insert if absent).
    The caller commits.
    """
    import uuid

    from app.platform.platform_config_service import PlatformConfigService

    stored = await PlatformConfigService.insert_if_absent(session, INSTALLATION_KEY, str(uuid.uuid4()))
    return str(uuid.UUID(stored))
