"""Admission and the three safety checks after a failed Work Node launch (step 11, stage 4).

Admission follows the committed status: ``failed`` frees the slot at once, even with an unresolved
request; ``stop_failed`` keeps it. Each read-only check keeps its own purpose over the same evidence:
key replacement waits for unresolved launches, the first-update gate protects only legacy in-memory
keys, and maintenance blocks on active rows and on listed VMs outside them. None changes a row.
"""

from unittest.mock import AsyncMock, patch

import pytest

from tests.support.work_node_clouds import launch_facts_mock
import pytest_asyncio
from sqlalchemy import select, text

from app.adapters.models import ServiceState, VmInfo
from app.models.notebook_session import ComputeSession
from app.platform.work_node_inventory import LaunchOutcome, ManagedInstance
from tests import test_work_nodes as _work_node_suite
from app.services.work_node_service import launch_runner
from tests.support.work_node_clouds import adapter_double

seed_environment = _work_node_suite.seed_environment
seed_platform_config = _work_node_suite.seed_platform_config
seed_project = _work_node_suite.seed_project
seed_session_credentials = _work_node_suite.seed_session_credentials

UNRESOLVED = {
    "launch_journal": {
        "version": 2,
        "requests": [{"key": "us-central1-b", "state": "requested", "zone": "us-central1-b", "location": "proj"}],
    }
}


def _bearer(token):
    return {"Authorization": f"Bearer {token}"}


@pytest_asyncio.fixture
async def failed_unresolved(session, comp_bio_user):
    from tests.support.work_node_clouds import reserve

    node = ComputeSession(
        user_id=comp_bio_user.id,
        organization_id=comp_bio_user.organization_id,
        session_type="ssh",
        resource_profile="custom",
        machine_type="n2-standard-4",
        cpu_cores=4,
        memory_gb=16,
        status="failed",
        failure_reason="unknown",
        launch_attempt_id="attempt-1",
        sync_private_key="sync-private",
        host_public_key="ssh-ed25519 AAAAhost",
        node_trust_version=1,
        # The process that ran the launch is this one, and it has finished (so its outcome can settle).
        provider_metadata={"launch_journal": {**UNRESOLVED["launch_journal"], "runner": launch_runner()}},
    )
    reserve(node)
    session.add(node)
    await session.execute(
        text(
            "INSERT INTO platform_config (key, value) VALUES ('work_node_max_per_user', '1') "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"
        )
    )
    await session.commit()
    return node


async def _launch(client, token, seed_project, seed_environment, adapter):
    with patch("app.services.work_node_service.get_work_node_adapter", return_value=adapter):
        return await client.post(
            "/api/v1/work-nodes/sessions",
            json={
                "project_id": seed_project.id,
                "environment_version_id": seed_environment["ready_version"].id,
                "machine_type": "n2-standard-4",
            },
            headers=_bearer(token),
        )


@pytest.mark.asyncio
async def test_a_failed_unresolved_launch_frees_admission_but_keeps_its_evidence_and_keys(
    client,
    session,
    comp_bio_token,
    comp_bio_user,
    seed_environment,
    seed_project,
    seed_session_credentials,
    seed_platform_config,
    failed_unresolved,
):
    node_id = failed_unresolved.id
    adapter = adapter_double()
    adapter.launch_vm = AsyncMock(return_value=VmInfo(instance_name="vm-2", zone="z", status=ServiceState.STARTING))
    response = await _launch(client, comp_bio_token, seed_project, seed_environment, adapter)
    assert response.status_code == 200
    session.expire_all()
    kept = await session.get(ComputeSession, node_id)
    assert kept.sync_private_key and kept.provider_metadata["launch_journal"]["requests"]


@pytest.mark.asyncio
async def test_a_kept_stop_failed_node_still_holds_admission(
    client,
    session,
    comp_bio_token,
    comp_bio_user,
    seed_environment,
    seed_project,
    seed_session_credentials,
    seed_platform_config,
    failed_unresolved,
):
    failed_unresolved.status = "stop_failed"
    failed_unresolved.stop_failure = "state_unknown"
    await session.commit()
    adapter = adapter_double()
    response = await _launch(client, comp_bio_token, seed_project, seed_environment, adapter)
    assert response.status_code == 409
    adapter.send_request.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome,code", [("unknown", 409), ("created", 409), ("none", 200)])
async def test_key_replacement_waits_for_an_unresolved_failed_launch_until_it_settles(
    client, session, comp_bio_token, comp_bio_user, seed_session_credentials, failed_unresolved, outcome, code
):
    from app.services.session_credential_service import SessionCredentialService

    node_id = failed_unresolved.id
    async with __import__("app.database", fromlist=["x"]).async_session_factory() as db:
        cred = await SessionCredentialService.lock_for_user(db, comp_bio_user.id)
        await SessionCredentialService.ensure_login_key(db, cred, comp_bio_user.email)
        await db.commit()
    adapter = adapter_double()
    adapter.inventory_instances = AsyncMock(return_value=[])
    instance = ManagedInstance(name="vm", session_id=str(failed_unresolved.id), launch_attempt_id="attempt-1")
    adapter.launch_facts = launch_facts_mock(LaunchOutcome(outcome, instance if outcome == "created" else None))
    with (
        patch("app.services.session_credential_service.get_work_node_adapter", return_value=adapter),
        patch("app.services.work_node_service.get_work_node_adapter", return_value=adapter),
    ):
        response = await client.post("/api/auth/me/ssh-key/generate", headers=_bearer(comp_bio_token))
    assert response.status_code == code
    session.expire_all()
    row = (await session.execute(select(ComputeSession).where(ComputeSession.id == node_id))).scalar_one()
    assert row.status == "failed" and row.sync_private_key  # the read-only check changed nothing


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "listed,expected",
    [([], "clear"), ([ManagedInstance(name="vm-late", session_id="FAILED")], "blocking"), (None, "unknown")],
)
async def test_maintenance_blocks_on_a_vm_listed_for_a_failed_row_never_on_the_journal_alone(
    session, failed_unresolved, listed, expected
):
    from app.platform.work_node_inventory import InventoryUnavailable
    from app.services.host_maintenance_readiness import _work_nodes

    await session.execute(
        text(
            "INSERT INTO platform_config (key, value) VALUES ('compute_deployed', 'true') "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"
        )
    )
    await session.commit()
    if listed:
        listed = [ManagedInstance(name="vm-late", session_id=str(failed_unresolved.id))]

    async def inventory():
        if listed is None:
            raise InventoryUnavailable("denied")
        return listed

    category = await _work_nodes(session, inventory)
    assert category.state == expected


@pytest.mark.asyncio
async def test_the_first_update_gate_ignores_a_durable_failed_journal(session, failed_unresolved):
    from app.services.work_node_readiness import assess_update_readiness

    readiness = await assess_update_readiness(session, AsyncMock(return_value=[]))
    assert readiness.ready
