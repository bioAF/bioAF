"""Settings > Host Maintenance API (dec-sec step 00): host OS status and update ownership.

The host agent publishes a fixed-schema report to ``update-status/host-os.json``. The API serves it with
its age; a missing, unreadable, wrong-schema or old report is shown as unknown or stale, never as healthy.
Changing who manages automatic updates is an installation-wide choice by a person with
``infrastructure:configure``: it is audited and requested from the host agent as a fixed,
argument-free operation. Nothing here runs a host command directly.
"""

import json
import os
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import select

from app.config import settings
from app.models.audit_log import AuditLog
from app.models.role import Role, RolePermission
from app.models.user import User
from app.services.auth_service import AuthService

pytestmark = pytest.mark.asyncio


def _report(checked_at: datetime | None = None, **overrides) -> dict:
    report = {
        "schema": 1,
        "checked_at": (checked_at or datetime.now(timezone.utc)).replace(microsecond=0).isoformat(),
        "os": {
            "id": "ubuntu",
            "version": "22.04",
            "codename": "jammy",
            "kernel": "6.8.0-1015-gcp",
            "architecture": "amd64",
            "support_end": "2027-05-31",
            "support_state": "ending_soon",
        },
        "eligibility": {"state": "upgrade_available", "next_target": "24.04"},
        "updates": {
            "owner": "bioaf",
            "policy_state": "applied",
            "security_pending": 2,
            "other_pending": 5,
            "deferred_pending": ["docker-ce"],
            "reboot_required": True,
            "reboot_packages": ["linux-image-6.8.0-1016-gcp"],
            "restart_services": ["ssh.service"],
            "last_automatic_run": "Fri 2026-12-04 06:12:01 UTC",
            "last_automatic_result": "success",
        },
        "runtime": {
            "engine": "29.1.2",
            "api": "1.52",
            "compose": "2.40.3",
            "storage_driver": "overlayfs",
            "image_store": "containerd",
            "data_root": "/var/lib/docker",
        },
        "maintenance": {"enrollment": "not_enrolled", "operation": None},
        "errors": [],
    }
    report.update(overrides)
    return report


@pytest.fixture
def host_dirs(tmp_path, monkeypatch):
    status_dir = tmp_path / "update-status"
    requests_dir = tmp_path / "update-requests"
    status_dir.mkdir()
    requests_dir.mkdir()
    monkeypatch.setattr(settings, "update_status_dir", str(status_dir))
    monkeypatch.setattr(settings, "update_requests_dir", str(requests_dir))
    return status_dir, requests_dir


def _publish(status_dir, report) -> None:
    (status_dir / "host-os.json").write_text(json.dumps(report) if not isinstance(report, str) else report)


async def _headers(session, admin_user, name: str, actions: list[str]) -> dict:
    role = Role(name=name, description=name, organization_id=admin_user.organization_id, is_system=False)
    session.add(role)
    await session.flush()
    session.add_all([RolePermission(role_id=role.id, resource="infrastructure", action=a) for a in actions])
    user = User(
        email=f"{name}@test.com",
        password_hash=AuthService.hash_password("testpass123"),
        role_id=role.id,
        organization_id=admin_user.organization_id,
        status="active",
    )
    session.add(user)
    await session.flush()
    await session.commit()
    token = AuthService.create_token(user.id, user.email, role.id, user.organization_id, role_name=name)
    return {"Authorization": f"Bearer {token}"}


@pytest_asyncio.fixture
async def view_headers(session, admin_user):
    return await _headers(session, admin_user, "host_viewer", ["view"])


@pytest_asyncio.fixture
async def admin_headers(admin_token):
    return {"Authorization": f"Bearer {admin_token}"}


def _requests(requests_dir) -> list[dict]:
    found = []
    for name in sorted(os.listdir(requests_dir)):
        with open(requests_dir / name) as handle:
            found.append({"name": name, "body": json.load(handle)})
    return found


# -- Status -----------------------------------------------------------------------------------


async def test_status_serves_the_published_report_with_its_age(client: AsyncClient, host_dirs, view_headers):
    status_dir, _ = host_dirs
    _publish(status_dir, _report(datetime.now(timezone.utc) - timedelta(minutes=30)))
    response = await client.get("/api/host-maintenance/status", headers=view_headers)
    assert response.status_code == 200
    body = response.json()
    assert body["state"] == "current"
    assert body["report"]["os"]["version"] == "22.04"
    assert body["report"]["eligibility"]["next_target"] == "24.04"
    assert 1700 <= body["age_seconds"] <= 1900


async def test_status_older_than_twelve_hours_is_stale(client: AsyncClient, host_dirs, view_headers):
    status_dir, _ = host_dirs
    _publish(status_dir, _report(datetime.now(timezone.utc) - timedelta(hours=13)))
    body = (await client.get("/api/host-maintenance/status", headers=view_headers)).json()
    assert body["state"] == "stale"
    assert body["report"]["os"]["version"] == "22.04"


@pytest.mark.parametrize(
    "content",
    [None, "not json", json.dumps({"schema": 2}), json.dumps(["x"]), json.dumps({"schema": 1, "os": "bad"})],
)
async def test_missing_or_malformed_status_is_unknown(client: AsyncClient, host_dirs, view_headers, content):
    status_dir, _ = host_dirs
    if content is not None:
        _publish(status_dir, content)
    body = (await client.get("/api/host-maintenance/status", headers=view_headers)).json()
    assert body["state"] == "unknown"
    assert body["report"] is None


async def test_status_drops_fields_outside_the_schema(client: AsyncClient, host_dirs, view_headers):
    status_dir, _ = host_dirs
    report = _report()
    report["secret"] = "hunter2"
    report["os"]["raw"] = "hunter2"
    _publish(status_dir, report)
    response = await client.get("/api/host-maintenance/status", headers=view_headers)
    assert "hunter2" not in response.text


async def test_status_needs_infrastructure_view(client: AsyncClient, host_dirs, session, admin_user):
    headers = await _headers(session, admin_user, "no_infra", [])
    response = await client.get("/api/host-maintenance/status", headers=headers)
    assert response.status_code == 403


async def test_refresh_requests_a_fixed_status_operation(client: AsyncClient, host_dirs, view_headers):
    _, requests_dir = host_dirs
    response = await client.post("/api/host-maintenance/status/refresh", headers=view_headers)
    assert response.status_code == 202
    requests = _requests(requests_dir)
    assert [r["body"] for r in requests] == [{"operation": "host-os-status"}]
    assert requests[0]["name"].startswith("host-os-status-") and requests[0]["name"].endswith(".json")


# -- Update ownership ---------------------------------------------------------------------------


@pytest.mark.parametrize("owner", ["bioaf", "organization"])
async def test_owner_choice_is_audited_and_requested_from_the_host(
    client: AsyncClient, host_dirs, admin_headers, session, owner
):
    _, requests_dir = host_dirs
    response = await client.put("/api/host-maintenance/updates-owner", json={"owner": owner}, headers=admin_headers)
    assert response.status_code == 202
    assert [r["body"] for r in _requests(requests_dir)] == [{"operation": f"host-updates-by-{owner}"}]
    entries = (
        (await session.execute(select(AuditLog).where(AuditLog.entity_type == "host_updates_owner"))).scalars().all()
    )
    assert len(entries) == 1
    assert entries[0].details_json == {"owner": owner}


@pytest.mark.parametrize("body", [{"owner": "root"}, {"owner": ""}, {}, {"owner": "bioaf", "extra": 1}])
async def test_owner_choice_accepts_only_bioaf_or_organization(client: AsyncClient, host_dirs, admin_headers, body):
    _, requests_dir = host_dirs
    response = await client.put("/api/host-maintenance/updates-owner", json=body, headers=admin_headers)
    assert response.status_code == 422
    assert _requests(requests_dir) == []


async def test_owner_choice_needs_infrastructure_configure(client: AsyncClient, host_dirs, view_headers):
    _, requests_dir = host_dirs
    response = await client.put(
        "/api/host-maintenance/updates-owner", json={"owner": "organization"}, headers=view_headers
    )
    assert response.status_code == 403
    assert _requests(requests_dir) == []


async def test_owner_choice_by_api_key_is_refused(client: AsyncClient, host_dirs, admin_user, session):
    from tests.test_permissions_and_ownership import _api_key_headers

    _, requests_dir = host_dirs
    headers = await _api_key_headers(session, admin_user, admin_user._test_role_map["admin"], ["files:view"])
    response = await client.put("/api/host-maintenance/updates-owner", json={"owner": "organization"}, headers=headers)
    assert response.status_code == 403
    assert _requests(requests_dir) == []


async def test_owner_choice_when_the_host_cannot_be_asked_reports_it(
    client: AsyncClient, host_dirs, admin_headers, monkeypatch, session
):
    monkeypatch.setattr(settings, "update_requests_dir", "/nonexistent/requests")
    response = await client.put(
        "/api/host-maintenance/updates-owner", json={"owner": "organization"}, headers=admin_headers
    )
    assert response.status_code == 503
    entries = (
        (await session.execute(select(AuditLog).where(AuditLog.entity_type == "host_updates_owner"))).scalars().all()
    )
    assert entries == []


# -- Readiness and notice -----------------------------------------------------------------------


async def test_readiness_lists_every_category_for_an_admin(client: AsyncClient, admin_headers, monkeypatch):
    from app.services import host_maintenance_readiness

    async def none():
        return []

    monkeypatch.setattr(host_maintenance_readiness, "default_inventory", none)
    response = await client.get("/api/host-maintenance/readiness", headers=admin_headers)
    assert response.status_code == 200
    body = response.json()
    assert body["ready"] is True
    assert {c["name"] for c in body["categories"]} >= {"work_nodes", "notebooks", "pipeline_runs"}


async def test_readiness_needs_infrastructure_configure(client: AsyncClient, view_headers):
    response = await client.get("/api/host-maintenance/readiness", headers=view_headers)
    assert response.status_code == 403


async def test_every_signed_in_user_sees_the_maintenance_notice_only_while_admission_is_closed(
    client: AsyncClient, session, admin_user
):
    from app.services import host_maintenance_admission as admission

    headers = await _headers(session, admin_user, "plain_user", [])
    body = (await client.get("/api/host-maintenance/notice", headers=headers)).json()
    assert body == {"active": False, "message": None}
    await admission.close(session, "op-3")
    await session.commit()
    await admission.refresh(session)
    try:
        body = (await client.get("/api/host-maintenance/notice", headers=headers)).json()
        assert body["active"] is True
        assert "maintenance" in body["message"].lower()
        assert "op-3" not in body["message"]
    finally:
        await admission.reopen(session, "op-3")
        await session.commit()
        await admission.refresh(session)


async def test_the_notice_needs_a_signed_in_user(client: AsyncClient):
    response = await client.get("/api/host-maintenance/notice")
    assert response.status_code == 401


@pytest.mark.parametrize("operation", ["../escape", "host-updates-by-nobody", "host-os-status/../../x", ""])
def test_only_bioafs_fixed_host_operations_are_written(host_dirs, operation):
    from app.services import host_maintenance

    _, requests_dir = host_dirs
    with pytest.raises(ValueError):
        host_maintenance.request_operation(operation)
    assert os.listdir(requests_dir) == []
