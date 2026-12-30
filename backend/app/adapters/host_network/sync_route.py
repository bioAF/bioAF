"""The GCP firewall rule for the backend's private Work Node sync route (plan 03B).

Provider side of app.services.backend_sync_route: tcp:22 only from the application VM's primary
internal IPv4 /32 to the backend-sync tag.
"""

from __future__ import annotations

import ipaddress


def gcp_firewalls_client(gcp_config: dict):
    from google.cloud import compute_v1

    from app.adapters.credentials.credential_injector import load_gcp_credentials

    return compute_v1.FirewallsClient(credentials=load_gcp_credentials(gcp_config))


def gcp_sync_rule(identity, *, name: str, tag: str, priority: int):
    from google.cloud import compute_v1

    address = ipaddress.ip_address(identity.internal_ip)
    if address.version != 4:
        raise ValueError("the application VM has no internal IPv4 address")
    return compute_v1.Firewall(
        name=name,
        network=f"projects/{identity.account}/global/networks/{identity.network or 'default'}",
        direction="INGRESS",
        priority=priority,
        source_ranges=[f"{address}/32"],
        target_tags=[tag],
        allowed=[compute_v1.Allowed(I_p_protocol="tcp", ports=["22"])],
        description="Managed by bioAF (plan 03B): backend output sync to Work Nodes over the private network.",
    )


def reconcile_gcp_sync_rule(client, project: str, wanted) -> None:
    """Create the rule, or patch it back when it drifted. Blocking (up to two minutes per
    operation): call it from a worker thread."""
    from google.api_core.exceptions import NotFound

    try:
        current = client.get(project=project, firewall=wanted.name)
    except NotFound:
        current = None
    if current is None:
        client.insert(project=project, firewall_resource=wanted).result(timeout=120)
    elif (
        list(current.source_ranges) != list(wanted.source_ranges)
        or current.priority != wanted.priority
        or list(current.target_tags) != list(wanted.target_tags)
    ):
        client.patch(project=project, firewall=wanted.name, firewall_resource=wanted).result(timeout=120)


# -- Preparing the private route (provider mechanics; app.services.backend_sync_route owns the policy) --------

from dataclasses import dataclass  # noqa: E402


@dataclass(frozen=True)
class SyncRouteNames:
    """The names the shared policy gives the route: the Work Node tag, the rule, its priority, and the route
    labels a launch records."""

    tag: str
    rule: str
    priority: int
    private: str
    public: str


class RouteUnavailable(Exception):
    """The private route could not be prepared; the launch stops (it never falls back to the public route)."""


async def gcp_firewalls(session):
    """A firewalls client for the installation's project, with its configured credentials."""
    from app.platform.platform_config_service import PlatformConfigService

    cfg = await PlatformConfigService.get_many(
        session,
        [
            "gcp_project_id",
            "gcp_credential_source",
            "gcp_service_account_key",
            "gcp_service_account_email",
            "gcp_bootstrap_sa_email",
        ],
    )
    return gcp_firewalls_client(cfg)


async def _ec2_route(session, identity, names: SyncRouteNames) -> dict:
    """AWS: the private route is the Terraform-made backend sync security group, when it exists."""
    from app.platform.platform_config_service import PlatformConfigService

    group = (await PlatformConfigService.get(session, "aws_backend_sync_security_group_id") or "").strip()
    if group and group != "null":
        return {"route": names.private, "security_group": group}
    return {"route": names.public}


async def _gce_route(session, identity, names: SyncRouteNames) -> dict:
    """GCP: the private route is a firewall rule bioAF reconciles for the backend host."""
    import asyncio
    import logging

    try:
        client = await gcp_firewalls(session)
        rule = gcp_sync_rule(identity, name=names.rule, tag=names.tag, priority=names.priority)
        # Runs in a worker thread: a firewall operation can wait up to two minutes.
        await asyncio.to_thread(reconcile_gcp_sync_rule, client, identity.account, rule)
    except Exception as exc:
        logging.getLogger("bioaf.backend_sync_route").warning(
            "Private backend sync route could not be prepared: %s", type(exc).__name__
        )
        raise RouteUnavailable() from None
    return {"route": names.private, "network": identity.network or "default", "tag": names.tag}


async def prepare_private_route(session, identity, names: SyncRouteNames) -> dict:
    """The private route for the backend host ``identity``, prepared by the host's own Work Node backend (from
    the one policy, ``cloud_provider.POLICY``). Raises RouteUnavailable when it cannot be prepared."""
    from app.platform.cloud_provider import seam_backend

    prepare = _ec2_route if seam_backend(identity.provider, "work_node") == _EC2 else _gce_route
    return await prepare(session, identity, names)


_EC2 = "ec2"
