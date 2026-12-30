"""Tests for work node API endpoints (ADR-034).

TDD: write failing tests first, then implement.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from tests.support.work_node_clouds import adapter_double
import pytest_asyncio
from sqlalchemy import func, select, text, update

from app.adapters.models import ServiceState, VmInfo
from app.models.api_key import ApiKey
from app.models.audit_log import AuditLog
from app.models.notebook_session import ComputeSession
from app.models.organization import Organization
from app.models.user import User
from app.services import api_key_service, role_service, service_account_service
from app.services.auth_service import AuthService
from app.services.bootstrap_roles import seed_builtin_roles
from app.services.event_bus import event_bus
from app.services.event_types import WORK_NODE_STOPPED


@pytest_asyncio.fixture
async def bench_token(bench_user) -> str:
    return AuthService.create_token(
        bench_user.id,
        bench_user.email,
        bench_user.role_id,
        bench_user.organization_id,
        role_name="bench",
    )


@pytest_asyncio.fixture
async def seed_environment(session, admin_user):
    """Create a ready environment version for testing."""
    from app.models.environment import Environment
    from app.models.environment_version import EnvironmentVersion

    env = Environment(
        name="Test Env",
        description="Test environment",
        organization_id=admin_user.organization_id,
        created_by_user_id=admin_user.id,
        environment_type="work_node",
    )
    session.add(env)
    await session.flush()

    version = EnvironmentVersion(
        environment_id=env.id,
        version_number=1,
        status="ready",
        definition_format="conda",
        definition_content="name: test\nchannels:\n  - conda-forge\ndependencies:\n  - python=3.11\n",
        image_uri="projects/test-project/global/images/bioaf-worknode-test-v1-1",
        created_by_user_id=admin_user.id,
    )
    session.add(version)
    await session.flush()

    draft_version = EnvironmentVersion(
        environment_id=env.id,
        version_number=2,
        status="draft",
        definition_format="conda",
        definition_content="name: test\nchannels:\n  - conda-forge\ndependencies:\n  - python=3.11\n  - numpy\n",
        created_by_user_id=admin_user.id,
    )
    session.add(draft_version)
    await session.flush()
    await session.commit()

    return {"environment": env, "ready_version": version, "draft_version": draft_version}


@pytest_asyncio.fixture
async def seed_project(session, admin_user):
    """Create a project for testing."""
    from app.models.project import Project

    project = Project(
        name="Test Project",
        organization_id=admin_user.organization_id,
        created_by_user_id=admin_user.id,
    )
    session.add(project)
    await session.flush()
    await session.commit()
    return project


@pytest_asyncio.fixture
async def seed_session_credentials(session, comp_bio_user):
    """Set up session credentials for the comp_bio user."""
    from app.services.session_credential_service import SessionCredentialService

    await SessionCredentialService.create_or_update(
        session,
        user_id=comp_bio_user.id,
        org_id=comp_bio_user.organization_id,
        email=comp_bio_user.email,
        password="testpass",
    )
    await session.commit()


@pytest_asyncio.fixture
async def seed_platform_config(session):
    """Seed platform_config with compute-deployed flag."""
    await session.execute(
        text(
            "INSERT INTO platform_config (key, value) VALUES (:k, :v) "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"
        ),
        {"k": "compute_deployed", "v": "true"},
    )
    await session.commit()


# -- Machine types endpoint --


@pytest.mark.asyncio
async def test_list_machine_types(client, comp_bio_token, comp_bio_user):
    """GET /api/v1/work-nodes/machine-types returns curated list."""
    response = await client.get(
        "/api/v1/work-nodes/machine-types",
        headers={"Authorization": f"Bearer {comp_bio_token}"},
    )
    assert response.status_code == 200
    data = response.json()
    assert isinstance(data, list)
    assert len(data) > 0

    # Verify structure
    first = data[0]
    assert "name" in first
    assert "category" in first
    assert "cpu" in first
    assert "memory_gb" in first

    # Verify known types exist
    names = [mt["name"] for mt in data]
    assert "n2-standard-4" in names
    assert "n2-highmem-16" in names


# -- Launch work node --


@pytest.mark.asyncio
async def test_launch_work_node_success(
    client,
    session,
    comp_bio_token,
    comp_bio_user,
    seed_environment,
    seed_project,
    seed_session_credentials,
    seed_platform_config,
):
    """POST /api/v1/work-nodes/sessions creates a work node session."""
    response = await client.post(
        "/api/v1/work-nodes/sessions",
        json={
            "project_id": seed_project.id,
            "environment_version_id": seed_environment["ready_version"].id,
            "machine_type": "n2-standard-4",
            "data_mount_paths": ["/pipeline-outputs/run-001"],
        },
        headers={"Authorization": f"Bearer {comp_bio_token}"},
    )
    assert response.status_code == 200
    data = response.json()
    assert data["session_type"] == "ssh"
    assert data["status"] in ("pending", "starting", "running")
    assert data["machine_type"] == "n2-standard-4"
    assert data["environment_version_id"] == seed_environment["ready_version"].id

    # Verify DB record
    result = await session.execute(
        text("SELECT session_type, machine_type, heartbeat_token FROM compute_sessions WHERE id = :id"),
        {"id": data["id"]},
    )
    row = result.first()
    assert row is not None
    assert row[0] == "ssh"
    assert row[1] == "n2-standard-4"
    assert row[2] is not None  # heartbeat token generated


@pytest.mark.asyncio
async def test_launch_work_node_experiment_scope_without_project(
    client,
    session,
    comp_bio_token,
    comp_bio_user,
    seed_environment,
    seed_session_credentials,
    seed_platform_config,
):
    """A work node can be launched scoped to a standalone experiment with no
    project, matching notebooks. project_id is optional; experiment_id ties the
    node (and its outputs) to the experiment."""
    from app.models.experiment import Experiment

    exp = Experiment(name="Standalone", organization_id=comp_bio_user.organization_id)
    session.add(exp)
    await session.flush()
    await session.commit()

    response = await client.post(
        "/api/v1/work-nodes/sessions",
        json={
            "experiment_id": exp.id,
            "environment_version_id": seed_environment["ready_version"].id,
            "machine_type": "n2-standard-4",
        },
        headers={"Authorization": f"Bearer {comp_bio_token}"},
    )
    assert response.status_code == 200
    data = response.json()
    assert data["session_type"] == "ssh"

    result = await session.execute(
        text("SELECT project_id, experiment_id FROM compute_sessions WHERE id = :id"),
        {"id": data["id"]},
    )
    row = result.first()
    assert row is not None
    assert row[0] is None  # launched without a project
    assert row[1] == exp.id  # scoped to the standalone experiment


@pytest.mark.asyncio
async def test_launch_passes_configured_boot_disk_to_vm_spec(
    client,
    session,
    comp_bio_token,
    comp_bio_user,
    seed_environment,
    seed_project,
    seed_session_credentials,
    seed_platform_config,
):
    """Configured boot disk settings flow into the vm_spec handed to the adapter."""
    await session.execute(
        text(
            "INSERT INTO platform_config (key, value) VALUES "
            "('work_node_boot_disk_gb', '150'), ('work_node_boot_disk_type', 'pd-standard') "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"
        )
    )
    await session.commit()

    mock_adapter = adapter_double()
    mock_adapter.launch_vm = AsyncMock(
        return_value=VmInfo(
            instance_name="bioaf-worknode-1",
            zone="us-central1-c",
            status=ServiceState.STARTING,
            access_url=None,
            provider_details={"gcp_project_id": "proj"},
        )
    )

    with patch(
        "app.services.work_node_service.get_work_node_adapter",
        return_value=mock_adapter,
    ):
        response = await client.post(
            "/api/v1/work-nodes/sessions",
            json={
                "project_id": seed_project.id,
                "environment_version_id": seed_environment["ready_version"].id,
                "machine_type": "n2-standard-4",
            },
            headers={"Authorization": f"Bearer {comp_bio_token}"},
        )
    assert response.status_code == 200

    vm_spec = mock_adapter.launch_vm.call_args.args[0]
    assert vm_spec["boot_disk_gb"] == 150
    assert vm_spec["boot_disk_type"] == "pd-standard"


@pytest.mark.asyncio
async def test_launch_does_not_clobber_running_status_set_during_launch(
    client,
    session,
    comp_bio_token,
    comp_bio_user,
    seed_environment,
    seed_project,
    seed_session_credentials,
    seed_platform_config,
):
    """The background readiness poll can mark a session running mid-launch.

    The launch request must commit 'starting' before launching (so the poll's
    UPDATE finds the row) and must not write status/access_url back afterward,
    or it clobbers the poll's 'running' transition and the node is stuck in
    'starting' even though the VM is up.
    """
    from app.database import async_session_factory

    async def fake_launch(vm_spec):
        # Simulate _poll_vm_ready committing 'running' on its own DB session
        # while the launch request is still in flight.
        sid = vm_spec["session_id"]
        async with async_session_factory() as poll_db:
            await poll_db.execute(
                text("UPDATE compute_sessions SET status = 'running', access_url = 'ssh://node:22' WHERE id = :id"),
                {"id": sid},
            )
            await poll_db.commit()
        return VmInfo(
            instance_name=f"bioaf-worknode-{sid}",
            zone="us-central1-b",
            status=ServiceState.STARTING,
            access_url=None,
            provider_details={"gcp_project_id": "proj"},
        )

    mock_adapter = adapter_double()
    mock_adapter.launch_vm = AsyncMock(side_effect=fake_launch)

    with patch(
        "app.services.work_node_service.get_work_node_adapter",
        return_value=mock_adapter,
    ):
        response = await client.post(
            "/api/v1/work-nodes/sessions",
            json={
                "project_id": seed_project.id,
                "environment_version_id": seed_environment["ready_version"].id,
                "machine_type": "n2-standard-4",
            },
            headers={"Authorization": f"Bearer {comp_bio_token}"},
        )
    assert response.status_code == 200
    sid = response.json()["id"]

    async with async_session_factory() as read_db:
        row = (
            await read_db.execute(
                text("SELECT status, access_url FROM compute_sessions WHERE id = :id"),
                {"id": sid},
            )
        ).first()
    assert row is not None
    assert row[0] == "running"
    assert row[1] == "ssh://node:22"


@pytest.mark.asyncio
async def test_launch_rejects_draft_environment(
    client,
    comp_bio_token,
    comp_bio_user,
    seed_environment,
    seed_project,
    seed_session_credentials,
    seed_platform_config,
):
    """Launch fails when environment version is not ready."""
    response = await client.post(
        "/api/v1/work-nodes/sessions",
        json={
            "project_id": seed_project.id,
            "environment_version_id": seed_environment["draft_version"].id,
            "machine_type": "n2-standard-4",
        },
        headers={"Authorization": f"Bearer {comp_bio_token}"},
    )
    assert response.status_code == 400
    assert "ready" in response.json()["detail"].lower()


@pytest.mark.asyncio
async def test_launch_rejects_invalid_machine_type(
    client,
    comp_bio_token,
    comp_bio_user,
    seed_environment,
    seed_project,
    seed_session_credentials,
    seed_platform_config,
):
    """Launch fails with an invalid machine type."""
    response = await client.post(
        "/api/v1/work-nodes/sessions",
        json={
            "project_id": seed_project.id,
            "environment_version_id": seed_environment["ready_version"].id,
            "machine_type": "invalid-type-999",
        },
        headers={"Authorization": f"Bearer {comp_bio_token}"},
    )
    assert response.status_code == 400
    assert "machine type" in response.json()["detail"].lower()


@pytest.mark.asyncio
async def test_launch_requires_session_credentials(
    client,
    comp_bio_token,
    comp_bio_user,
    seed_environment,
    seed_project,
    seed_platform_config,
):
    """Launch fails when user has no session credentials."""
    response = await client.post(
        "/api/v1/work-nodes/sessions",
        json={
            "project_id": seed_project.id,
            "environment_version_id": seed_environment["ready_version"].id,
            "machine_type": "n2-standard-4",
        },
        headers={"Authorization": f"Bearer {comp_bio_token}"},
    )
    assert response.status_code == 400
    assert "credentials" in response.json()["detail"].lower()


@pytest.mark.asyncio
async def test_launch_enforces_quota(
    client,
    session,
    comp_bio_token,
    comp_bio_user,
    seed_environment,
    seed_project,
    seed_session_credentials,
    seed_platform_config,
):
    """Launch fails when user exceeds concurrent work node limit."""
    # Set max to 1
    await session.execute(
        text(
            "INSERT INTO platform_config (key, value) VALUES (:k, :v) "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"
        ),
        {"k": "work_node_max_per_user", "v": "1"},
    )
    await session.commit()

    # Launch first -- should succeed
    response = await client.post(
        "/api/v1/work-nodes/sessions",
        json={
            "project_id": seed_project.id,
            "environment_version_id": seed_environment["ready_version"].id,
            "machine_type": "n2-standard-4",
        },
        headers={"Authorization": f"Bearer {comp_bio_token}"},
    )
    assert response.status_code == 200

    # Launch second -- should fail
    response = await client.post(
        "/api/v1/work-nodes/sessions",
        json={
            "project_id": seed_project.id,
            "environment_version_id": seed_environment["ready_version"].id,
            "machine_type": "n2-standard-4",
        },
        headers={"Authorization": f"Bearer {comp_bio_token}"},
    )
    assert response.status_code == 409
    assert "limit" in response.json()["detail"].lower()


@pytest.mark.asyncio
async def test_launch_denied_for_bench_user(
    client,
    bench_token,
    bench_user,
    seed_environment,
    seed_project,
    seed_platform_config,
):
    """Bench users cannot launch work nodes (no work_nodes.launch permission)."""
    response = await client.post(
        "/api/v1/work-nodes/sessions",
        json={
            "project_id": seed_project.id,
            "environment_version_id": seed_environment["ready_version"].id,
            "machine_type": "n2-standard-4",
        },
        headers={"Authorization": f"Bearer {bench_token}"},
    )
    assert response.status_code == 403


# -- List work nodes --


@pytest.mark.asyncio
async def test_list_work_nodes_empty(client, comp_bio_token, comp_bio_user):
    """GET /api/v1/work-nodes/sessions returns empty list when no work nodes exist."""
    response = await client.get(
        "/api/v1/work-nodes/sessions",
        headers={"Authorization": f"Bearer {comp_bio_token}"},
    )
    assert response.status_code == 200
    data = response.json()
    assert data["sessions"] == []
    assert data["total"] == 0


@pytest.mark.asyncio
async def test_list_work_nodes_filters_ssh_only(
    client,
    session,
    comp_bio_token,
    comp_bio_user,
    seed_environment,
    seed_project,
    seed_session_credentials,
    seed_platform_config,
):
    """List only returns SSH session type work nodes."""
    # Create a notebook session (jupyter) directly in DB
    from app.models.notebook_session import ComputeSession

    jupyter = ComputeSession(
        user_id=comp_bio_user.id,
        organization_id=comp_bio_user.organization_id,
        session_type="jupyter",
        resource_profile="small",
        cpu_cores=2,
        memory_gb=4,
        status="running",
    )
    session.add(jupyter)
    await session.flush()
    await session.commit()

    # Launch a work node via API
    await client.post(
        "/api/v1/work-nodes/sessions",
        json={
            "project_id": seed_project.id,
            "environment_version_id": seed_environment["ready_version"].id,
            "machine_type": "n2-standard-4",
        },
        headers={"Authorization": f"Bearer {comp_bio_token}"},
    )

    response = await client.get(
        "/api/v1/work-nodes/sessions",
        headers={"Authorization": f"Bearer {comp_bio_token}"},
    )
    assert response.status_code == 200
    data = response.json()
    assert data["total"] == 1
    assert data["sessions"][0]["session_type"] == "ssh"


# -- Get work node detail --


@pytest.mark.asyncio
async def test_get_work_node_detail(
    client,
    session,
    comp_bio_token,
    comp_bio_user,
    seed_environment,
    seed_project,
    seed_session_credentials,
    seed_platform_config,
):
    """GET /api/v1/work-nodes/sessions/{id} returns session detail with SSH info."""
    launch_resp = await client.post(
        "/api/v1/work-nodes/sessions",
        json={
            "project_id": seed_project.id,
            "environment_version_id": seed_environment["ready_version"].id,
            "machine_type": "n2-standard-4",
        },
        headers={"Authorization": f"Bearer {comp_bio_token}"},
    )
    assert launch_resp.status_code == 200
    node_id = launch_resp.json()["id"]

    response = await client.get(
        f"/api/v1/work-nodes/sessions/{node_id}",
        headers={"Authorization": f"Bearer {comp_bio_token}"},
    )
    assert response.status_code == 200
    data = response.json()
    assert data["id"] == node_id
    assert data["session_type"] == "ssh"
    assert data["machine_type"] == "n2-standard-4"


# -- Stop work node --


@pytest.mark.asyncio
async def test_stop_work_node(
    client,
    session,
    comp_bio_token,
    comp_bio_user,
    seed_environment,
    seed_project,
    seed_session_credentials,
    seed_platform_config,
):
    """POST /api/v1/work-nodes/sessions/{id}/stop terminates the work node."""
    launch_resp = await client.post(
        "/api/v1/work-nodes/sessions",
        json={
            "project_id": seed_project.id,
            "environment_version_id": seed_environment["ready_version"].id,
            "machine_type": "n2-standard-4",
        },
        headers={"Authorization": f"Bearer {comp_bio_token}"},
    )
    node_id = launch_resp.json()["id"]

    response = await client.post(
        f"/api/v1/work-nodes/sessions/{node_id}/stop",
        headers={"Authorization": f"Bearer {comp_bio_token}"},
    )
    assert response.status_code == 200
    assert response.json()["status"] == "stopped"


# -- Heartbeat endpoint --


@pytest.mark.asyncio
async def test_heartbeat_with_valid_token(
    client,
    session,
    comp_bio_token,
    comp_bio_user,
    seed_environment,
    seed_project,
    seed_session_credentials,
    seed_platform_config,
):
    """POST /api/v1/work-nodes/sessions/{id}/heartbeat updates heartbeat_at."""
    launch_resp = await client.post(
        "/api/v1/work-nodes/sessions",
        json={
            "project_id": seed_project.id,
            "environment_version_id": seed_environment["ready_version"].id,
            "machine_type": "n2-standard-4",
        },
        headers={"Authorization": f"Bearer {comp_bio_token}"},
    )
    node_id = launch_resp.json()["id"]

    # Read heartbeat token via ORM so the EncryptedString TypeDecorator
    # returns plaintext. Raw SQL would yield ciphertext.
    from app.models.notebook_session import ComputeSession

    cs = (await session.execute(select(ComputeSession).where(ComputeSession.id == node_id))).scalar_one()
    token = cs.heartbeat_token
    assert token is not None

    response = await client.post(
        f"/api/v1/work-nodes/sessions/{node_id}/heartbeat",
        headers={"X-Heartbeat-Token": token},
    )
    assert response.status_code == 200

    # Verify heartbeat_at was updated
    result = await session.execute(
        text("SELECT heartbeat_at FROM compute_sessions WHERE id = :id"),
        {"id": node_id},
    )
    heartbeat_at = result.scalar()
    assert heartbeat_at is not None


@pytest.mark.asyncio
async def test_heartbeat_rejects_invalid_token(
    client,
    session,
    comp_bio_token,
    comp_bio_user,
    seed_environment,
    seed_project,
    seed_session_credentials,
    seed_platform_config,
):
    """Heartbeat endpoint rejects requests with wrong token."""
    launch_resp = await client.post(
        "/api/v1/work-nodes/sessions",
        json={
            "project_id": seed_project.id,
            "environment_version_id": seed_environment["ready_version"].id,
            "machine_type": "n2-standard-4",
        },
        headers={"Authorization": f"Bearer {comp_bio_token}"},
    )
    node_id = launch_resp.json()["id"]

    response = await client.post(
        f"/api/v1/work-nodes/sessions/{node_id}/heartbeat",
        headers={"X-Heartbeat-Token": "invalid-token-123"},
    )
    assert response.status_code == 403


# -- Heartbeat timeout detection --


@pytest.mark.asyncio
async def test_heartbeat_timeout_detection(session, admin_user, seed_environment, seed_project):
    """Owner-approved change (2026-11-25): a node without heartbeats is never auto-stopped."""
    from datetime import datetime, timezone, timedelta
    from app.models.notebook_session import ComputeSession
    from app.services.work_node_service import WorkNodeService

    stale_session = ComputeSession(
        user_id=admin_user.id,
        organization_id=admin_user.organization_id,
        session_type="ssh",
        resource_profile="custom",
        cpu_cores=4,
        memory_gb=16,
        status="running",
        heartbeat_at=datetime.now(timezone.utc) - timedelta(hours=25),
        heartbeat_token="test-token",
        environment_version_id=seed_environment["ready_version"].id,
        machine_type="n2-standard-4",
    )
    session.add(stale_session)
    await session.flush()
    await session.commit()

    await WorkNodeService.check_heartbeat_timeouts(session, idle_timeout_hours=24)
    await WorkNodeService.drain_background_stops()

    result = await session.execute(
        text("SELECT status FROM compute_sessions WHERE id = :id"),
        {"id": stale_session.id},
    )
    status = result.scalar()
    assert status == "running"


# -- Viewer can list but not launch --


@pytest.mark.asyncio
async def test_viewer_can_list_work_nodes(client, viewer_token, viewer_user):
    """Viewers can list work nodes."""
    response = await client.get(
        "/api/v1/work-nodes/sessions",
        headers={"Authorization": f"Bearer {viewer_token}"},
    )
    # Viewers don't have work_nodes.view in the bench/viewer roles
    # from bootstrap_roles.py, only admin and comp_bio have work_nodes permissions
    # viewer role has no work_nodes permissions
    assert response.status_code == 403


# -- Settings endpoints --


@pytest.mark.asyncio
async def test_get_work_node_settings_defaults(client, admin_token, admin_user):
    """GET /api/v1/settings/work-nodes returns defaults when no config exists."""
    response = await client.get(
        "/api/v1/settings/work-nodes",
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert response.status_code == 200
    data = response.json()
    assert data["max_nodes_per_user"] == 2
    assert data["idle_timeout_hours"] == 24
    assert data["boot_disk_gb"] == 100
    assert data["boot_disk_type"] == "pd-ssd"


@pytest.mark.asyncio
async def test_update_work_node_settings(client, session, admin_token, admin_user):
    """PUT /api/v1/settings/work-nodes persists new values."""
    response = await client.put(
        "/api/v1/settings/work-nodes",
        json={
            "max_nodes_per_user": 5,
            "idle_timeout_hours": 48,
            "boot_disk_gb": 150,
            "boot_disk_type": "pd-standard",
        },
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert response.status_code == 200

    # Verify values persisted
    get_resp = await client.get(
        "/api/v1/settings/work-nodes",
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    data = get_resp.json()
    assert data["max_nodes_per_user"] == 5
    assert data["idle_timeout_hours"] == 48
    assert data["boot_disk_gb"] == 150
    assert data["boot_disk_type"] == "pd-standard"


@pytest.mark.asyncio
async def test_update_work_node_settings_validates_range(client, admin_token, admin_user):
    """PUT /api/v1/settings/work-nodes rejects out-of-range values."""
    response = await client.put(
        "/api/v1/settings/work-nodes",
        json={"max_nodes_per_user": 0, "idle_timeout_hours": 48},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_update_work_node_settings_validates_disk(client, admin_token, admin_user):
    """PUT rejects an out-of-range disk size and an unknown disk type."""
    too_small = await client.put(
        "/api/v1/settings/work-nodes",
        json={"max_nodes_per_user": 2, "idle_timeout_hours": 24, "boot_disk_gb": 5},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert too_small.status_code == 422

    bad_type = await client.put(
        "/api/v1/settings/work-nodes",
        json={
            "max_nodes_per_user": 2,
            "idle_timeout_hours": 24,
            "boot_disk_type": "pd-magnetic",
        },
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert bad_type.status_code == 422


@pytest.mark.asyncio
async def test_work_node_settings_denied_for_comp_bio(client, comp_bio_token, comp_bio_user):
    """comp_bio users cannot update work node settings."""
    response = await client.put(
        "/api/v1/settings/work-nodes",
        json={"max_nodes_per_user": 10, "idle_timeout_hours": 48},
        headers={"Authorization": f"Bearer {comp_bio_token}"},
    )
    assert response.status_code == 403


@pytest.mark.asyncio
async def test_work_node_settings_readable_by_comp_bio(client, comp_bio_token, comp_bio_user):
    """comp_bio users can read work node settings (visible to all with work_nodes.view)."""
    response = await client.get(
        "/api/v1/settings/work-nodes",
        headers={"Authorization": f"Bearer {comp_bio_token}"},
    )
    # Settings are always visible to those who can view work nodes
    assert response.status_code == 200


@pytest.mark.asyncio
async def test_heartbeat_timeout_uses_configured_value(session, admin_user, seed_environment, seed_project):
    """Owner-approved change (2026-11-25): the configured idle timeout no longer stops a silent node."""
    from datetime import datetime, timezone, timedelta
    from app.models.notebook_session import ComputeSession
    from app.services.work_node_service import WorkNodeService

    # Set timeout to 2 hours
    await session.execute(
        text(
            "INSERT INTO platform_config (key, value) VALUES (:k, :v) "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"
        ),
        {"k": "work_node_idle_timeout_hours", "v": "2"},
    )
    await session.commit()

    # Create a session with heartbeat 3 hours ago (should be timed out with 2h config)
    stale_session = ComputeSession(
        user_id=admin_user.id,
        organization_id=admin_user.organization_id,
        session_type="ssh",
        resource_profile="custom",
        cpu_cores=4,
        memory_gb=16,
        status="running",
        heartbeat_at=datetime.now(timezone.utc) - timedelta(hours=3),
        heartbeat_token="test-token",
        environment_version_id=seed_environment["ready_version"].id,
        machine_type="n2-standard-4",
    )
    session.add(stale_session)
    await session.flush()
    await session.commit()

    await WorkNodeService.check_heartbeat_timeouts(session)
    await WorkNodeService.drain_background_stops()

    result = await session.execute(
        text("SELECT status FROM compute_sessions WHERE id = :id"),
        {"id": stale_session.id},
    )
    assert result.scalar() == "running"


# -- Who may read and stop a work node --------------------------------------------------------
#
# Every lookup stays inside the caller's Organization: a node in another Organization answers
# 404 exactly like a missing one, before any record change, provider call, or audit entry.
# Within the Organization, any caller with work_nodes:view may read a node's detail (the same
# rule as notebook session detail). Seeing everyone's nodes in the list, or stopping another
# user's node, follows the users:deactivate grant, narrowed by an API key's scopes like every
# other grant.

FOREIGN_SECRETS = ("10.9.9.9", "foreign-instance", "out@other.test", "europe-west9-z")


def _bearer(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def _node(user: User, tag: str, **extra) -> ComputeSession:
    fields = dict(
        user_id=user.id,
        organization_id=user.organization_id,
        session_type="ssh",
        resource_profile="n2-standard-4",
        machine_type="n2-standard-4",
        cpu_cores=4,
        memory_gb=16,
        status="running",
        access_url=f"ssh://10.0.0.{user.id}:22",
        gce_instance_name=f"{tag}-instance",
        provider_instance_id=f"{tag}-id",
        gce_zone="us-central1-a",
        gce_project_id="test-project",
        # Durable trust: a Stop saves with these (a node without them cannot be saved, step 11).
        sync_private_key="sync-private",
        host_public_key="ssh-ed25519 AAAAhost",
        node_trust_version=1,
    )
    fields.update(extra)
    return ComputeSession(**fields)


@pytest_asyncio.fixture
async def nodes(session, admin_user, comp_bio_user):
    """Running nodes for an admin and a comp_bio user here, one in another Organization,
    and a notebook session here that the work node routes must not treat as a node."""
    other_org = Organization(name="Other Org", setup_complete=True)
    session.add(other_org)
    await session.flush()
    other_roles = await seed_builtin_roles(session, other_org.id)
    outsider = User(
        email="out@other.test",
        password_hash=AuthService.hash_password("outsiderpass1"),
        role_id=other_roles["admin"],
        organization_id=other_org.id,
        status="active",
    )
    session.add(outsider)
    await session.flush()
    admins = _node(admin_user, "admin")
    mine = _node(comp_bio_user, "comp-bio")
    foreign = _node(outsider, "foreign", access_url="ssh://10.9.9.9:22", gce_zone="europe-west9-z")
    notebook = ComputeSession(
        user_id=comp_bio_user.id,
        organization_id=comp_bio_user.organization_id,
        session_type="jupyter",
        resource_profile="small",
        cpu_cores=2,
        memory_gb=4,
        status="running",
    )
    session.add_all([admins, mine, foreign, notebook])
    await session.commit()
    return SimpleNamespace(admin=admins.id, comp_bio=mine.id, foreign=foreign.id, notebook=notebook.id)


@pytest_asyncio.fixture
async def provider(session):
    """The work node adapter and the event bus, so a test can prove whether termination was
    reached and whether a stopped event went out."""
    from tests.support.work_node_clouds import seed_working_bucket, stop_double

    await seed_working_bucket(session)
    adapter = adapter_double()
    with (
        patch("app.services.work_node_service.get_work_node_adapter", return_value=adapter),
        patch.object(event_bus, "emit", AsyncMock()) as emit,
        stop_double(adapter),
    ):
        adapter.emit = emit
        yield adapter


def _stopped_events(provider, node_id: int) -> list:
    return [
        c for c in provider.emit.call_args_list if c.args[0] == WORK_NODE_STOPPED and c.args[1]["entity_id"] == node_id
    ]


async def _state(session, node_id: int) -> tuple[str, object]:
    session.expire_all()
    row = (
        await session.execute(
            select(ComputeSession.status, ComputeSession.stopped_at).where(ComputeSession.id == node_id)
        )
    ).one()
    return row.status, row.stopped_at


async def _stop_audits(session, node_id: int) -> int:
    return (
        await session.execute(
            select(func.count())
            .select_from(AuditLog)
            .where(AuditLog.entity_type == "work_node", AuditLog.entity_id == node_id, AuditLog.action == "stop")
        )
    ).scalar_one()


async def _assert_untouched(session, provider, node_id: int) -> None:
    assert await _state(session, node_id) == ("running", None)
    assert not provider.saves and not provider.delete_instance.await_count
    assert await _stop_audits(session, node_id) == 0
    assert _stopped_events(provider, node_id) == []


async def _custom_role_user(session, org_id: int, email: str, grants: list[tuple[str, str]]) -> dict:
    role = await role_service.create_role(session, org_id, f"custom-{email}", permissions=grants)
    user = User(
        email=email,
        password_hash=AuthService.hash_password("customrolepass1"),
        role_id=role.id,
        organization_id=org_id,
        status="active",
    )
    session.add(user)
    await session.commit()
    role_service.invalidate_cache()
    return _bearer(AuthService.create_token(user.id, user.email, role.id, org_id, role_name=role.name))


async def _admin_key(session, admin_user, scopes: list[str]) -> dict:
    """A key on an admin-role service account whose stored scopes are exactly these.

    The mint API only issues the public scope alphabet, which has no work node scopes, so the
    scopes are written directly: this proves the routes narrow by whatever a key holds.
    """
    account = await service_account_service.create(
        session,
        org_id=admin_user.organization_id,
        display_name=f"Key {','.join(scopes)}",
        role_id=admin_user.role_id,
        created_by_user_id=admin_user.id,
    )
    key, secret = await api_key_service.mint(
        session,
        org_id=admin_user.organization_id,
        sa_user_id=account.id,
        name="key",
        scopes=["projects:view"],
        created_by_user_id=admin_user.id,
    )
    await session.execute(update(ApiKey).where(ApiKey.id == key.id).values(scopes=scopes))
    await session.commit()
    return _bearer(secret)


@pytest.mark.parametrize("target", ["foreign", "missing", "notebook"])
@pytest.mark.asyncio
async def test_detail_of_a_foreign_missing_or_notebook_id_is_404_and_reveals_nothing(
    client, admin_token, nodes, target
):
    node_id = {"foreign": nodes.foreign, "missing": 999999, "notebook": nodes.notebook}[target]
    response = await client.get(f"/api/v1/work-nodes/sessions/{node_id}", headers=_bearer(admin_token))
    assert response.status_code == 404
    assert response.json() == {"detail": "Work node not found"}
    assert not any(secret in response.text for secret in FOREIGN_SECRETS)


@pytest.mark.parametrize("target", ["foreign", "missing", "notebook"])
@pytest.mark.asyncio
async def test_an_admin_stopping_a_foreign_missing_or_notebook_id_gets_404_and_changes_nothing(
    client, session, admin_token, nodes, provider, target
):
    node_id = {"foreign": nodes.foreign, "missing": 999999, "notebook": nodes.notebook}[target]
    response = await client.post(f"/api/v1/work-nodes/sessions/{node_id}/stop", headers=_bearer(admin_token))
    assert response.status_code == 404
    assert response.json() == {"detail": "Work node not found"}
    assert not any(secret in response.text for secret in FOREIGN_SECRETS)
    if target != "missing":
        await _assert_untouched(session, provider, node_id)


@pytest.mark.asyncio
async def test_a_coworkers_node_detail_is_readable_within_the_organization(client, comp_bio_token, nodes):
    response = await client.get(f"/api/v1/work-nodes/sessions/{nodes.admin}", headers=_bearer(comp_bio_token))
    assert response.status_code == 200
    assert response.json()["id"] == nodes.admin


@pytest.mark.asyncio
async def test_a_user_reads_and_stops_their_own_node(client, session, comp_bio_token, nodes, provider):
    detail = await client.get(f"/api/v1/work-nodes/sessions/{nodes.comp_bio}", headers=_bearer(comp_bio_token))
    assert detail.status_code == 200
    assert detail.json()["gce_instance_name"] == "comp-bio-instance"

    stopped = await client.post(f"/api/v1/work-nodes/sessions/{nodes.comp_bio}/stop", headers=_bearer(comp_bio_token))
    assert stopped.status_code == 200
    assert stopped.json()["status"] == "stopped"
    assert provider.delete_instance.await_args.args[0]["instance_name"] == "comp-bio-instance"
    assert await _stop_audits(session, nodes.comp_bio) == 1
    assert len(_stopped_events(provider, nodes.comp_bio)) == 1


@pytest.mark.asyncio
async def test_stopping_a_coworkers_node_needs_the_management_grant(client, session, admin_user, nodes, provider):
    org_id = admin_user.organization_id
    plain = await _custom_role_user(session, org_id, "plain@t.test", [("work_nodes", "view"), ("work_nodes", "stop")])
    manager = await _custom_role_user(
        session,
        org_id,
        "manager@t.test",
        [("work_nodes", "view"), ("work_nodes", "stop"), ("users", "deactivate")],
    )
    denied = await client.post(f"/api/v1/work-nodes/sessions/{nodes.admin}/stop", headers=plain)
    assert denied.status_code == 403
    assert denied.json() == {"detail": "Can only stop your own work nodes"}
    await _assert_untouched(session, provider, nodes.admin)

    allowed = await client.post(f"/api/v1/work-nodes/sessions/{nodes.admin}/stop", headers=manager)
    assert allowed.status_code == 200
    assert allowed.json()["status"] == "stopped"
    assert len(provider.saves) == 1


@pytest.mark.asyncio
async def test_the_management_grant_does_not_stand_in_for_the_stop_grant(client, session, admin_user, nodes, provider):
    viewer_manager = await _custom_role_user(
        session, admin_user.organization_id, "vm@t.test", [("work_nodes", "view"), ("users", "deactivate")]
    )
    response = await client.post(f"/api/v1/work-nodes/sessions/{nodes.admin}/stop", headers=viewer_manager)
    assert response.status_code == 403
    await _assert_untouched(session, provider, nodes.admin)


@pytest.mark.asyncio
async def test_the_list_shows_everyone_only_with_the_management_grant_and_never_another_org(
    client, comp_bio_token, admin_token, nodes
):
    own = (await client.get("/api/v1/work-nodes/sessions", headers=_bearer(comp_bio_token))).json()
    assert {s["id"] for s in own["sessions"]} == {nodes.comp_bio}
    assert own["total"] == 1
    everyone = (await client.get("/api/v1/work-nodes/sessions", headers=_bearer(admin_token))).json()
    assert {s["id"] for s in everyone["sessions"]} == {nodes.admin, nodes.comp_bio}
    assert everyone["total"] == 2


@pytest.mark.asyncio
async def test_a_key_without_the_management_scope_manages_only_its_own_nodes(
    client, session, admin_user, nodes, provider
):
    narrow = await _admin_key(session, admin_user, ["work_nodes:view", "work_nodes:stop"])
    listed = await client.get("/api/v1/work-nodes/sessions", headers=narrow)
    assert listed.status_code == 200, listed.text
    assert listed.json()["sessions"] == []
    assert listed.json()["total"] == 0

    denied = await client.post(f"/api/v1/work-nodes/sessions/{nodes.admin}/stop", headers=narrow)
    assert denied.status_code == 403
    await _assert_untouched(session, provider, nodes.admin)


@pytest.mark.asyncio
async def test_a_key_with_the_management_scope_manages_its_organization_only(
    client, session, admin_user, nodes, provider
):
    wide = await _admin_key(session, admin_user, ["work_nodes:view", "work_nodes:stop", "users:deactivate"])
    listed = (await client.get("/api/v1/work-nodes/sessions", headers=wide)).json()
    assert {s["id"] for s in listed["sessions"]} == {nodes.admin, nodes.comp_bio}

    foreign = await client.post(f"/api/v1/work-nodes/sessions/{nodes.foreign}/stop", headers=wide)
    assert foreign.status_code == 404
    await _assert_untouched(session, provider, nodes.foreign)

    allowed = await client.post(f"/api/v1/work-nodes/sessions/{nodes.admin}/stop", headers=wide)
    assert allowed.status_code == 200
    assert allowed.json()["status"] == "stopped"


@pytest.mark.asyncio
async def test_a_key_missing_the_action_scope_is_refused(client, session, admin_user, nodes, provider):
    view_only = await _admin_key(session, admin_user, ["work_nodes:view", "users:deactivate"])
    response = await client.post(f"/api/v1/work-nodes/sessions/{nodes.admin}/stop", headers=view_only)
    assert response.status_code == 403
    assert response.json() == {"detail": "key_scope_missing"}
    await _assert_untouched(session, provider, nodes.admin)
