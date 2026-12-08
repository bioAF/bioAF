"""Maintenance enrollment hand-off in bioAF (dec-sec step 00).

An Installation administrator starts enrollment from Settings > Host Maintenance. bioAF asks the host for
the maintenance agent's key and hands the administrator to the provider's one-time approval: the AWS
CloudFormation quick-create page for the release-pinned template, or bioAF's GCP enrollment service.
When the approval returns, bioAF publishes the portal address to the host (public values only) and asks the
agent to enroll; the agent fetches and pins the portal's keys itself. Enrollment is unavailable, plainly,
where this release has no published maintenance artifacts.
"""

import json
import os
import urllib.parse

import pytest
import pytest_asyncio
from httpx import AsyncClient

from app.api.host_maintenance import _installation_id as REAL_INSTALLATION_ID
from app.config import settings
from app.services import host_maintenance_enrollment as enrollment
from app.services.ssh_recovery import HostIdentity

pytestmark = pytest.mark.asyncio

AWS = HostIdentity(
    provider="aws",
    account="123456789012",
    region="us-east-1",
    zone="us-east-1a",
    instance_id="i-0abc12345def67890",
    instance_name="bioaf",
    public=True,
)
GCP = HostIdentity(
    provider="gcp",
    account="app-p",
    region="us-central1",
    zone="us-central1-a",
    instance_id="123456789",
    instance_name="bioaf",
    public=True,
)


@pytest.fixture(autouse=True)
def installation(monkeypatch):
    from app.api import host_maintenance as api

    async def installation_id(session):
        return "6f1c2d3e-1111-4222-8333-444455556666"

    monkeypatch.setattr(api, "_installation_id", installation_id)


@pytest.fixture
def host_dirs(tmp_path, monkeypatch):
    status_dir, requests_dir = tmp_path / "update-status", tmp_path / "update-requests"
    status_dir.mkdir()
    requests_dir.mkdir()
    monkeypatch.setattr(settings, "update_status_dir", str(status_dir))
    monkeypatch.setattr(settings, "update_requests_dir", str(requests_dir))
    return status_dir, requests_dir


@pytest.fixture
def artifacts(monkeypatch):
    monkeypatch.setattr(
        enrollment,
        "AWS_TEMPLATE_URL",
        "https://bioaf-artifacts.s3.amazonaws.com/bioaf-maintenance/v2026.12.20/maintenance-enrollment.yaml",
    )
    monkeypatch.setattr(enrollment, "AWS_ARTIFACT_BUCKET", "bioaf-artifacts")
    monkeypatch.setattr(enrollment, "AWS_PORTAL_KEY", "bioaf-maintenance/v2026.12.20/portal.zip")
    monkeypatch.setattr(enrollment, "GCP_ENROLLMENT_URL", "https://enroll.bioaf.example/enroll")


@pytest_asyncio.fixture
async def headers(admin_token):
    return {"Authorization": f"Bearer {admin_token}"}


def _identity(monkeypatch, identity):
    async def current(session):
        return identity

    monkeypatch.setattr(enrollment, "current_host_identity", current)


def _requests(requests_dir):
    return [json.loads((requests_dir / n).read_text()) for n in sorted(os.listdir(requests_dir))]


async def test_aws_enrollment_starts_with_the_quick_create_page_for_this_installation(
    client: AsyncClient, host_dirs, artifacts, headers, monkeypatch, admin_user
):
    _identity(monkeypatch, AWS)
    response = await client.post("/api/host-maintenance/enrollment/start", headers=headers)
    assert response.status_code == 200
    body = response.json()
    assert body["provider"] == "aws"
    url = urllib.parse.urlsplit(body["action_url"])
    assert url.netloc == "us-east-1.console.aws.amazon.com"
    params = dict(urllib.parse.parse_qsl(url.fragment.split("?", 1)[1]))
    assert params["templateURL"].endswith("/maintenance-enrollment.yaml")
    assert params["param_InstanceId"] == "i-0abc12345def67890"
    assert params["param_AppRoleName"] == "bioaf-app"
    assert params["param_RecoveryAdminEmail"] == admin_user.email
    assert "secret" not in body["action_url"].lower()
    _, requests_dir = host_dirs
    assert {"operation": "host-maintenance-keygen"} in _requests(requests_dir)


async def test_gcp_enrollment_starts_at_bioafs_enrollment_service_with_a_return_address(
    client: AsyncClient, host_dirs, artifacts, headers, monkeypatch
):
    _identity(monkeypatch, GCP)
    response = await client.post("/api/host-maintenance/enrollment/start", headers=headers)
    body = response.json()
    assert body["provider"] == "gcp"
    url = urllib.parse.urlsplit(body["action_url"])
    assert f"{url.scheme}://{url.netloc}{url.path}" == "https://enroll.bioaf.example/enroll"
    params = dict(urllib.parse.parse_qsl(url.query))
    assert (
        params["app_project"] == "app-p" and params["instance_id"] == "123456789" and params["zone"] == "us-central1-a"
    )
    assert params["return_url"].startswith("https://")


async def test_enrollment_is_unavailable_without_published_artifacts(
    client: AsyncClient, host_dirs, headers, monkeypatch
):
    _identity(monkeypatch, AWS)
    monkeypatch.setattr(enrollment, "AWS_TEMPLATE_URL", "")
    response = await client.post("/api/host-maintenance/enrollment/start", headers=headers)
    assert response.status_code == 503
    assert "not available" in response.json()["detail"]


async def test_completion_publishes_only_public_portal_addresses_and_asks_the_agent_to_enroll(
    client: AsyncClient, host_dirs, artifacts, headers, monkeypatch
):
    _identity(monkeypatch, AWS)
    status_dir, requests_dir = host_dirs
    response = await client.post(
        "/api/host-maintenance/enrollment/complete",
        headers=headers,
        json={
            "provider": "aws",
            "portal_url": "https://abc123.execute-api.us-east-1.amazonaws.com",
            "admin_portal_url": "https://abc123.execute-api.us-east-1.amazonaws.com/",
        },
    )
    assert response.status_code == 202
    offer = json.loads((status_dir / "host-maintenance-enrollment-offer.json").read_text())
    assert offer["portal_url"] == "https://abc123.execute-api.us-east-1.amazonaws.com"
    assert offer["provider"] == "aws"
    assert set(offer) == {"schema", "portal_url", "installation_id", "provider"}
    assert {"operation": "host-maintenance-enroll"} in _requests(requests_dir)
    view = (await client.get("/api/host-maintenance/enrollment", headers=headers)).json()
    assert view["admin_portal_url"] == "https://abc123.execute-api.us-east-1.amazonaws.com/"


@pytest.mark.parametrize(
    "portal",
    [
        "http://abc.execute-api.us-east-1.amazonaws.com",
        "https://evil.example.com",
        "https://abc.execute-api.us-east-1.amazonaws.com.evil.com",
        "https://user@abc.execute-api.us-east-1.amazonaws.com",
    ],
)
async def test_completion_accepts_only_the_providers_portal_hosts(
    client: AsyncClient, host_dirs, headers, monkeypatch, portal
):
    _identity(monkeypatch, AWS)
    status_dir, _ = host_dirs
    response = await client.post(
        "/api/host-maintenance/enrollment/complete",
        headers=headers,
        json={"provider": "aws", "portal_url": portal, "admin_portal_url": portal},
    )
    assert response.status_code == 422
    assert not (status_dir / "host-maintenance-enrollment-offer.json").exists()


async def test_gcp_portals_are_cloud_run_services(client: AsyncClient, host_dirs, headers, monkeypatch):
    _identity(monkeypatch, GCP)
    response = await client.post(
        "/api/host-maintenance/enrollment/complete",
        headers=headers,
        json={
            "provider": "gcp",
            "portal_url": "https://bioaf-maintenance-agent-abc-uc.a.run.app",
            "admin_portal_url": "https://bioaf-maintenance-admin-abc-uc.a.run.app",
        },
    )
    assert response.status_code == 202


async def test_enrollment_needs_infrastructure_configure_and_a_person(
    client: AsyncClient, host_dirs, session, admin_user
):
    from tests.test_host_maintenance_api import _headers

    viewer = await _headers(session, admin_user, "enroll_viewer", ["view"])
    assert (await client.post("/api/host-maintenance/enrollment/start", headers=viewer)).status_code == 403


async def test_the_installation_id_does_not_depend_on_sharing_installation_metrics(session):
    """Maintenance needs a stable Installation identity even where the administrator declined metrics."""
    import uuid

    from app.services.install_metrics.state import InstallMetricsService

    assert (await InstallMetricsService.read(session)).installation_id is None
    first = await enrollment.installation_id(session)
    await session.commit()
    assert uuid.UUID(first) and first == first.lower()
    assert await enrollment.installation_id(session) == first
    assert (await InstallMetricsService.read(session)).installation_id is None


async def test_the_enrollment_route_gets_its_installation_id_without_metrics(session):
    assert await REAL_INSTALLATION_ID(session) == await enrollment.installation_id(session)
