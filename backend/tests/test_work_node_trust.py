"""Plan 03A service behavior: durable node credentials at launch and truthful Stop.

The adapter is mocked; the real SSH verification is proven in test_work_node_ssh_trust.py and the
provider deletion paths in the adapter suites.
"""

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

from dataclasses import replace

import pytest

from tests.support.work_node_clouds import launch_facts_mock

from tests.support.work_node_clouds import adapter_double, reserve, seed_working_bucket, stop_double

from app.platform.work_node_journal import coerce_requests
import pytest_asyncio
from sqlalchemy import select, text

from app.adapters.models import ServiceState, StoredObject, TerminationResult, VmInfo
from app.models.notebook_session import ComputeSession
from app.services.event_bus import event_bus
from app.services.event_types import WORK_NODE_STOPPED
from tests import test_work_nodes as _work_node_suite

# Shared fixtures from the Work Node API suite, registered here by name.
seed_environment = _work_node_suite.seed_environment
seed_platform_config = _work_node_suite.seed_platform_config
seed_project = _work_node_suite.seed_project
seed_session_credentials = _work_node_suite.seed_session_credentials


def _bearer(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


async def _launch(client, token, seed_project, seed_environment):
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
async def test_launch_commits_encrypted_sync_key_and_host_identity_before_the_provider_call(
    client,
    session,
    comp_bio_token,
    comp_bio_user,
    seed_environment,
    seed_project,
    seed_session_credentials,
    seed_platform_config,
):
    from app.database import async_session_factory

    seen: dict = {}

    async def fake_launch(vm_spec):
        # Read the row on a different connection: the credentials must already be committed.
        async with async_session_factory() as other:
            row = (
                await other.execute(select(ComputeSession).where(ComputeSession.id == vm_spec["session_id"]))
            ).scalar_one()
            raw = (
                await other.execute(
                    text("SELECT sync_private_key FROM compute_sessions WHERE id = :id"),
                    {"id": vm_spec["session_id"]},
                )
            ).scalar_one()
        seen.update(row=row, raw=raw, spec=dict(vm_spec))
        return VmInfo(
            instance_name="bioaf-worknode-x",
            zone="us-central1-b",
            status=ServiceState.STARTING,
            provider_details={"gcp_project_id": "proj", "provider_instance_id": "1234567890123"},
        )

    adapter = adapter_double()
    adapter.launch_vm = AsyncMock(side_effect=fake_launch)
    with patch("app.services.work_node_service.get_work_node_adapter", return_value=adapter):
        response = await _launch(client, comp_bio_token, seed_project, seed_environment)
    assert response.status_code == 200

    row, spec = seen["row"], seen["spec"]
    assert row.sync_private_key and "PRIVATE KEY" in row.sync_private_key
    assert seen["raw"].startswith("gAAAA")
    assert row.host_public_key and row.host_public_key.startswith("ssh-ed25519 ")
    assert row.launch_attempt_id
    assert row.node_trust_version == 1

    # The node receives the public sync key and its host key; never the sync private key.
    assert spec["sync_public_key"].startswith("ssh-ed25519 ")
    assert spec["host_public_key"] == row.host_public_key
    assert "PRIVATE KEY" in spec["host_private_key"]
    assert spec["launch_attempt_id"] == row.launch_attempt_id
    assert row.sync_private_key not in str(spec)

    # The immutable provider id is bound once the provider answers.
    session.expire_all()
    final = (
        await session.execute(select(ComputeSession).where(ComputeSession.id == response.json()["id"]))
    ).scalar_one()
    assert final.provider_instance_id == "1234567890123"

    body = response.text
    assert "PRIVATE KEY" not in body
    assert "sync_private_key" not in body


@pytest.mark.asyncio
async def test_each_provider_request_is_journalled_and_committed_before_the_launch_fails(
    client,
    session,
    comp_bio_token,
    comp_bio_user,
    seed_environment,
    seed_project,
    seed_session_credentials,
    seed_platform_config,
):
    """Review 3 item 4: what the provider was asked is on the row (committed, on another connection)
    before the call returns, with the process that ran it, so a later Stop can settle the attempt."""
    from app.database import async_session_factory
    from app.services.work_node_service import _LAUNCHING, launch_runner

    seen: dict = {}

    async def fake_launch(vm_spec):
        seen["in_flight"] = vm_spec["session_id"] in _LAUNCHING
        # The service journalled this request before sending it (step 11: the one placement loop).
        async with async_session_factory() as other:
            seen["metadata"] = (
                await other.execute(
                    select(ComputeSession.provider_metadata).where(ComputeSession.id == vm_spec["session_id"])
                )
            ).scalar_one()
        raise RuntimeError("connection reset")

    adapter = adapter_double()
    adapter.launch_vm = AsyncMock(side_effect=fake_launch)
    with patch("app.services.work_node_service.get_work_node_adapter", return_value=adapter):
        await _launch(client, comp_bio_token, seed_project, seed_environment)

    journal = seen["metadata"]["launch_journal"]
    (request,) = journal["requests"]
    assert (request["key"], request["zone"], request["state"]) == ("us-central1-b", "us-central1-b", "requested")
    assert request["idempotency"] and request["sent_at"]
    assert journal["runner"]["process"] == launch_runner()["process"]
    assert seen["in_flight"] is True
    assert not _LAUNCHING


# -- Truthful Stop -------------------------------------------------------------------------


@pytest_asyncio.fixture
async def durable_node(session, comp_bio_user):
    node = ComputeSession(
        user_id=comp_bio_user.id,
        organization_id=comp_bio_user.organization_id,
        session_type="ssh",
        resource_profile="custom",
        machine_type="n2-standard-4",
        cpu_cores=4,
        memory_gb=16,
        status="running",
        access_url="ssh://34.1.2.3:22",
        gce_instance_name="bioaf-worknode-1",
        gce_zone="us-central1-b",
        gce_project_id="proj",
        provider_instance_id="555",
        launch_attempt_id="attempt-1",
        sync_private_key="sync-private",
        host_public_key="ssh-ed25519 AAAAhost",
        node_trust_version=1,
        heartbeat_token="hb",
        heartbeat_at=datetime.now(timezone.utc),
    )
    session.add(node)
    await session.commit()
    return node


@pytest_asyncio.fixture
async def adapter(session):
    await seed_working_bucket(session)
    adapter = adapter_double()
    with (
        patch("app.services.work_node_service.get_work_node_adapter", return_value=adapter),
        patch.object(event_bus, "emit", AsyncMock()) as emit,
        stop_double(adapter),
    ):
        adapter.emit = emit
        yield adapter


def _stopped_events(adapter, node_id):
    return [
        c for c in adapter.emit.call_args_list if c.args[0] == WORK_NODE_STOPPED and c.args[1]["entity_id"] == node_id
    ]


async def _row(session, node_id) -> ComputeSession:
    session.expire_all()
    return (await session.execute(select(ComputeSession).where(ComputeSession.id == node_id))).scalar_one()


@pytest.mark.asyncio
async def test_stop_hands_the_durable_credentials_to_the_provider(
    client, session, comp_bio_token, durable_node, adapter
):
    response = await client.post(f"/api/v1/work-nodes/sessions/{durable_node.id}/stop", headers=_bearer(comp_bio_token))
    assert response.status_code == 200
    # Step 11: the save runs with the durable credentials; the delete names the recorded binding.
    (save,) = adapter.saves
    assert save["sync_private_key"] == "sync-private"
    assert save["host_public_key"] == "ssh-ed25519 AAAAhost"
    binding = adapter.delete_instance.await_args.args[0]
    assert binding["provider_instance_id"] == "555"
    assert binding["launch_attempt_id"] == "attempt-1"
    row = await _row(session, durable_node.id)
    assert row.status == "stopped"
    assert row.stopped_at is not None
    # The secret is cleared only once saving and deletion are confirmed.
    assert row.sync_private_key is None
    assert len(_stopped_events(adapter, durable_node.id)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["save_failed", "delete_unconfirmed", "state_unknown"])
async def test_a_kept_node_is_reported_stop_failed_and_keeps_its_obligations(
    client, session, comp_bio_token, durable_node, adapter, reason
):
    adapter.stop_result = TerminationResult(status=ServiceState.RUNNING, stop_failure=reason)
    response = await client.post(f"/api/v1/work-nodes/sessions/{durable_node.id}/stop", headers=_bearer(comp_bio_token))
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "stop_failed"
    assert body["stop_failure"] == reason
    row = await _row(session, durable_node.id)
    assert row.status == "stop_failed"
    assert row.stop_failure == reason
    assert row.stopped_at is None
    assert row.sync_private_key == "sync-private"
    assert row.stop_attempts == 1
    assert _stopped_events(adapter, durable_node.id) == []


@pytest.mark.asyncio
async def test_a_provider_exception_is_an_unknown_state_not_a_stop(
    client, session, comp_bio_token, durable_node, adapter
):
    adapter.stop_result = RuntimeError("boom")
    response = await client.post(f"/api/v1/work-nodes/sessions/{durable_node.id}/stop", headers=_bearer(comp_bio_token))
    assert response.status_code == 200
    row = await _row(session, durable_node.id)
    assert (row.status, row.stop_failure, row.stopped_at) == ("stop_failed", "state_unknown", None)
    assert "boom" not in response.text


@pytest.mark.asyncio
async def test_retry_stop_after_a_failure_completes_and_registers_outputs_once(
    client, session, comp_bio_token, durable_node, adapter
):
    adapter.stop_result = TerminationResult(status=ServiceState.RUNNING, stop_failure="save_failed")
    await client.post(f"/api/v1/work-nodes/sessions/{durable_node.id}/stop", headers=_bearer(comp_bio_token))
    adapter.stop_result = TerminationResult(
        output_files=[StoredObject(filename="r.csv", storage_uri="gs://w/sessions/1/outputs/r.csv", size_bytes=3)],
        output_prefix="gs://w/sessions/1/outputs/",
    )
    response = await client.post(f"/api/v1/work-nodes/sessions/{durable_node.id}/stop", headers=_bearer(comp_bio_token))
    assert response.json()["status"] == "stopped"
    row = await _row(session, durable_node.id)
    assert row.stop_failure is None
    assert row.sync_private_key is None


@pytest.mark.asyncio
async def test_a_concurrent_stop_does_not_run_twice(client, session, comp_bio_token, durable_node, adapter):
    durable_node.status = "stopping"
    durable_node.stop_claimed_at = datetime.now(timezone.utc)
    await session.commit()
    response = await client.post(f"/api/v1/work-nodes/sessions/{durable_node.id}/stop", headers=_bearer(comp_bio_token))
    assert response.status_code == 409
    assert not adapter.saves and not adapter.delete_instance.await_count


@pytest.mark.asyncio
async def test_an_abandoned_stop_claim_can_be_retried(client, session, comp_bio_token, durable_node, adapter):
    durable_node.status = "stopping"
    durable_node.stop_claimed_at = datetime.now(timezone.utc) - timedelta(hours=1)
    await session.commit()
    response = await client.post(f"/api/v1/work-nodes/sessions/{durable_node.id}/stop", headers=_bearer(comp_bio_token))
    assert response.status_code == 200
    assert len(adapter.saves) == 1


@pytest.mark.asyncio
async def test_a_silent_node_is_never_stopped_automatically(session, durable_node, adapter):
    """Owner decision (2026-11-25): missing heartbeats are not evidence of idleness. A network
    fault or a node that never reports must not stop work in progress."""
    from app.services.work_node_service import WorkNodeService

    durable_node.heartbeat_at = datetime.now(timezone.utc) - timedelta(hours=300)
    durable_node.started_at = datetime.now(timezone.utc) - timedelta(hours=300)
    await session.commit()

    await WorkNodeService.check_heartbeat_timeouts(session, idle_timeout_hours=24)
    await WorkNodeService.drain_background_stops()

    row = await _row(session, durable_node.id)
    assert row.status == "running"
    assert not adapter.saves and not adapter.delete_instance.await_count
    assert _stopped_events(adapter, durable_node.id) == []


@pytest.mark.asyncio
async def test_background_cleanup_retries_a_requested_stop_a_bounded_number_of_times(session, durable_node, adapter):
    """Owner-approved change (2026-11-25): a node whose requested Stop failed is retried in the
    background a bounded number of times; silence alone no longer starts a stop."""
    from app.services.work_node_service import WorkNodeService

    durable_node.status = "stop_failed"
    durable_node.stop_failure = "save_failed"
    durable_node.stop_attempts = 1
    await session.commit()
    adapter.stop_result = TerminationResult(status=ServiceState.RUNNING, stop_failure="save_failed")

    for _ in range(5):
        await WorkNodeService.check_heartbeat_timeouts(session, idle_timeout_hours=24)
        await WorkNodeService.drain_background_stops()

    row = await _row(session, durable_node.id)
    assert row.status == "stop_failed"
    assert row.stopped_at is None
    assert row.sync_private_key == "sync-private"
    assert len(adapter.saves) == 2
    assert _stopped_events(adapter, durable_node.id) == []


@pytest.mark.asyncio
async def test_a_kept_node_still_counts_against_the_limit_and_accepts_heartbeats(
    client,
    session,
    comp_bio_token,
    comp_bio_user,
    durable_node,
    seed_environment,
    seed_project,
    seed_session_credentials,
    seed_platform_config,
):
    from app.services.work_node_service import WorkNodeService

    durable_node.status = "stop_failed"
    durable_node.stop_failure = "save_failed"
    second = ComputeSession(
        user_id=comp_bio_user.id,
        organization_id=comp_bio_user.organization_id,
        session_type="ssh",
        resource_profile="custom",
        cpu_cores=4,
        memory_gb=16,
        status="stop_failed",
    )
    session.add(second)
    await session.commit()

    assert await WorkNodeService.record_heartbeat(session, durable_node.id, "hb") is True
    response = await _launch(client, comp_bio_token, seed_project, seed_environment)
    assert response.status_code == 409


@pytest.mark.asyncio
async def test_the_notebook_idle_monitor_never_stops_a_work_node(session, durable_node):
    """Work Nodes have their own heartbeat cleanup; the notebook monitor must not mark one stopped."""
    from app.services.session_monitor import SessionMonitorService

    durable_node.started_at = datetime.now(timezone.utc) - timedelta(hours=10)
    await session.commit()
    notebook_adapter = MagicMock()
    with patch("app.adapters.registry.get_notebook_adapter", return_value=notebook_adapter):
        await SessionMonitorService.poll_notebook_sessions(session, idle_timeout_hours=4)
    row = await _row(session, durable_node.id)
    assert (row.status, row.stopped_at) == ("running", None)


# -- Stop of a launch whose provider binding was never recorded (review finding) ------------


def _journal(requests):
    """The launch journal of an attempt run by this (finished) process, with its recorded requests."""
    from app.services.work_node_service import launch_runner

    return {"launch_journal": {"runner": launch_runner(), "requests": requests}}


REQUESTED = [{"key": "us-central1-b", "zone": "us-central1-b", "project": "proj", "state": "requested"}]


async def _unbound(session, node):
    """A launch committed 'starting' whose backend restarted before the provider result was saved."""
    node.status = "starting"
    node.gce_instance_name = None
    node.gce_zone = None
    node.provider_instance_id = None
    await session.commit()


@pytest.mark.asyncio
async def test_stop_of_an_unbound_launch_keeps_the_node_when_the_provider_cannot_answer(
    client, session, comp_bio_token, durable_node, adapter
):
    await _unbound(session, durable_node)
    durable_node.provider_metadata = _journal(REQUESTED)
    await session.commit()
    adapter.launch_facts = launch_facts_mock(side_effect=TimeoutError("timeout"))
    response = await client.post(f"/api/v1/work-nodes/sessions/{durable_node.id}/stop", headers=_bearer(comp_bio_token))
    assert response.status_code == 200
    row = await _row(session, durable_node.id)
    assert (row.status, row.stop_failure, row.stopped_at) == ("stop_failed", "state_unknown", None)
    assert row.sync_private_key == "sync-private"
    assert not adapter.saves and not adapter.delete_instance.await_count
    assert _stopped_events(adapter, durable_node.id) == []


@pytest.mark.asyncio
async def test_stop_of_an_unbound_launch_binds_the_found_instance_and_saves_it(
    client, session, comp_bio_token, durable_node, adapter
):
    # Review round 2: bound only from the settlement of this launch's recorded requests, never a listing.
    from app.platform.work_node_inventory import LaunchOutcome
    from app.services.work_node_readiness import ManagedInstance

    await _unbound(session, durable_node)
    durable_node.provider_metadata = _journal(REQUESTED)
    await session.commit()
    adapter.launch_facts = launch_facts_mock(
        LaunchOutcome(
            "created",
            instance=ManagedInstance(
                name="bioaf-worknode-1",
                session_id=str(durable_node.id),
                zone="us-central1-b",  # where the request was sent
                provider_instance_id="777",
                launch_attempt_id="attempt-1",
            ),
        )
    )
    response = await client.post(f"/api/v1/work-nodes/sessions/{durable_node.id}/stop", headers=_bearer(comp_bio_token))
    assert response.json()["status"] == "stopped"
    binding = adapter.delete_instance.await_args.args[0]
    assert (binding["instance_name"], binding["zone"]) == ("bioaf-worknode-1", "us-central1-b")
    assert binding["provider_instance_id"] == "777"
    assert adapter.saves[-1]["sync_private_key"] == "sync-private"
    row = await _row(session, durable_node.id)
    assert (row.gce_instance_name, row.gce_zone, row.provider_instance_id) == (
        "bioaf-worknode-1",
        "us-central1-b",
        "777",
    )


@pytest.mark.asyncio
async def test_stop_of_an_unbound_launch_keeps_the_node_when_the_found_instance_is_another_attempt(
    client, session, comp_bio_token, durable_node, adapter
):
    from app.platform.work_node_inventory import LaunchOutcome
    from app.services.work_node_readiness import ManagedInstance

    await _unbound(session, durable_node)
    durable_node.provider_metadata = _journal(REQUESTED)
    await session.commit()
    adapter.launch_facts = launch_facts_mock(
        LaunchOutcome(
            "created",
            instance=ManagedInstance(
                name="bioaf-worknode-1", session_id=str(durable_node.id), zone="us-central1-c", launch_attempt_id="x"
            ),
        )
    )
    await client.post(f"/api/v1/work-nodes/sessions/{durable_node.id}/stop", headers=_bearer(comp_bio_token))
    row = await _row(session, durable_node.id)
    assert (row.status, row.stop_failure) == ("stop_failed", "state_unknown")
    assert not adapter.saves and not adapter.delete_instance.await_count


@pytest.mark.asyncio
async def test_stop_of_an_unbound_launch_completes_only_when_the_provider_confirms_no_instance(
    client, session, comp_bio_token, durable_node, adapter
):
    # Owner-approved (2026-11-24, review 3 item 4): the recorded requests' settled outcome, not elapsed time.
    from app.platform.work_node_inventory import LaunchOutcome

    await _unbound(session, durable_node)
    durable_node.provider_metadata = _journal(REQUESTED)
    await session.commit()
    adapter.inventory_instances = AsyncMock(return_value=[])
    adapter.launch_facts = launch_facts_mock(LaunchOutcome("none"))
    response = await client.post(f"/api/v1/work-nodes/sessions/{durable_node.id}/stop", headers=_bearer(comp_bio_token))
    assert response.json()["status"] == "stopped"
    # Exactly the recorded requests; one recorded without a send time carries the session's creation (plan 4.6).
    passed = adapter.launch_facts.await_args.args[0]
    assert [replace(r, sent_at=None) for r in passed] == [replace(r, sent_at=None) for r in coerce_requests(REQUESTED)]
    assert all(r.sent_at for r in passed)
    assert adapter.launch_facts.await_args.kwargs["session_id"] == durable_node.id
    assert not adapter.saves and not adapter.delete_instance.await_count
    row = await _row(session, durable_node.id)
    assert row.sync_private_key is None


# -- A Stop interrupted by a restart (review finding) ----------------------------------------


@pytest.mark.asyncio
async def test_background_cleanup_resumes_an_abandoned_stop(session, durable_node, adapter):
    """A restart after the Stop claim leaves 'stopping'; cleanup resumes it once the claim expires,
    whatever the heartbeat, so the node ends stopped or stop_failed (with Retry stop)."""
    from app.services.work_node_service import WorkNodeService

    durable_node.status = "stopping"
    durable_node.stop_claimed_at = datetime.now(timezone.utc) - timedelta(hours=1)
    durable_node.heartbeat_at = datetime.now(timezone.utc)
    await session.commit()
    adapter.stop_result = TerminationResult(status=ServiceState.RUNNING, stop_failure="save_failed")

    await WorkNodeService.check_heartbeat_timeouts(session, idle_timeout_hours=24)
    await WorkNodeService.drain_background_stops()

    row = await _row(session, durable_node.id)
    assert (row.status, row.stop_failure) == ("stop_failed", "save_failed")
    assert len(adapter.saves) == 1


@pytest.mark.asyncio
async def test_background_cleanup_leaves_a_fresh_stop_claim_alone(session, durable_node, adapter):
    from app.services.work_node_service import WorkNodeService

    durable_node.status = "stopping"
    durable_node.stop_claimed_at = datetime.now(timezone.utc)
    await session.commit()
    await WorkNodeService.check_heartbeat_timeouts(session, idle_timeout_hours=24)
    await WorkNodeService.drain_background_stops()
    assert not adapter.saves and not adapter.delete_instance.await_count
    assert (await _row(session, durable_node.id)).status == "stopping"


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["unknown", "in_flight", "no_journal"])
async def test_an_unbound_launch_without_a_settled_outcome_keeps_its_key(
    client, session, comp_bio_token, durable_node, adapter, case
):
    """Owner-approved (2026-11-24, review 3 item 4): an empty list is not proof; neither is time. The
    key stays while the provider's record of the requests is unsettled, while the launch is still
    running in this process, or when no journal exists."""
    from app.platform.work_node_inventory import LaunchOutcome
    from app.services import work_node_service

    await _unbound(session, durable_node)
    durable_node.created_at = datetime.now(timezone.utc) - timedelta(days=30)
    if case != "no_journal":
        durable_node.provider_metadata = _journal(REQUESTED)
    await session.commit()
    adapter.inventory_instances = AsyncMock(return_value=[])
    adapter.launch_facts = launch_facts_mock(LaunchOutcome("unknown" if case == "unknown" else "none"))
    if case == "in_flight":
        work_node_service._LAUNCHING.add(durable_node.id)
    try:
        await client.post(f"/api/v1/work-nodes/sessions/{durable_node.id}/stop", headers=_bearer(comp_bio_token))
    finally:
        work_node_service._LAUNCHING.discard(durable_node.id)
    row = await _row(session, durable_node.id)
    assert (row.status, row.stop_failure) == ("stop_failed", "state_unknown")
    assert row.sync_private_key == "sync-private"
    if case != "unknown":
        adapter.launch_facts.assert_not_called()


@pytest.mark.asyncio
async def test_an_unbound_launch_whose_requests_settled_to_a_vm_binds_and_saves_it(
    client, session, comp_bio_token, durable_node, adapter
):
    """Owner-approved (2026-11-24, review 3 item 4): the provider's record finds the VM the list did not."""
    from app.platform.work_node_inventory import LaunchOutcome, ManagedInstance

    await _unbound(session, durable_node)
    durable_node.provider_metadata = _journal(REQUESTED)
    await session.commit()
    adapter.inventory_instances = AsyncMock(return_value=[])
    adapter.launch_facts = launch_facts_mock(
        LaunchOutcome(
            "created",
            ManagedInstance(
                name="bioaf-worknode-1",
                session_id=str(durable_node.id),
                zone="us-central1-b",
                provider_instance_id="999",
                launch_attempt_id="attempt-1",
            ),
        )
    )
    response = await client.post(f"/api/v1/work-nodes/sessions/{durable_node.id}/stop", headers=_bearer(comp_bio_token))
    assert response.json()["status"] == "stopped"
    binding = adapter.delete_instance.await_args.args[0]
    assert (binding["instance_name"], binding["zone"]) == ("bioaf-worknode-1", "us-central1-b")
    assert binding["provider_instance_id"] == "999"


# -- One Stop attempt, its deadlines and takeover (step 11, stage 6) --------------------------------


@pytest.mark.asyncio
async def test_a_taken_over_stop_resumes_the_same_attempt_with_its_original_deadline(session, durable_node, adapter):
    from app.services import work_node_stop
    from app.services.work_node_service import WorkNodeService

    started = datetime.now(timezone.utc) - timedelta(minutes=20)
    durable_node.status = "stopping"
    durable_node.stop_claimed_at = datetime.now(timezone.utc) - timedelta(minutes=16)  # abandoned
    durable_node.provider_metadata = {"stop": {"attempt": {"id": "A1", "started_at": started.isoformat()}}}
    await session.commit()
    await WorkNodeService.check_heartbeat_timeouts(session)
    await WorkNodeService.drain_background_stops()
    (save,) = adapter.saves
    assert save["progress"].save_deadline == started + work_node_stop.SAVE_BUDGET
    row = await _row(session, durable_node.id)
    assert row.status == "stopped" and row.stop_attempts == 0
    assert (row.provider_metadata or {})["stop"]["attempt"]["id"] == "A1"


@pytest.mark.asyncio
async def test_an_expired_attempt_is_not_resumed_and_a_new_attempt_gets_fresh_time(session, durable_node, adapter):
    from app.services import work_node_stop
    from app.services.work_node_service import WorkNodeService

    durable_node.status = "stopping"
    durable_node.stop_claimed_at = datetime.now(timezone.utc) - timedelta(hours=2)
    old = datetime.now(timezone.utc) - timedelta(hours=2)
    durable_node.provider_metadata = {"stop": {"attempt": {"id": "OLD", "started_at": old.isoformat()}}}
    await session.commit()
    before = datetime.now(timezone.utc)
    await WorkNodeService.check_heartbeat_timeouts(session)
    await WorkNodeService.drain_background_stops()
    (save,) = adapter.saves
    assert save["progress"].save_deadline >= before + work_node_stop.SAVE_BUDGET - timedelta(seconds=5)
    row = await _row(session, durable_node.id)
    assert (row.provider_metadata or {})["stop"]["attempt"]["id"] != "OLD"


@pytest.mark.asyncio
async def test_a_failed_attempt_is_counted_once_and_finished(client, session, comp_bio_token, durable_node, adapter):
    adapter.stop_result = TerminationResult(status=ServiceState.RUNNING, stop_failure="save_failed")
    await client.post(f"/api/v1/work-nodes/sessions/{durable_node.id}/stop", headers=_bearer(comp_bio_token))
    row = await _row(session, durable_node.id)
    assert row.stop_attempts == 1
    assert (row.provider_metadata or {})["stop"]["attempt"]["finished"] is True


@pytest.mark.asyncio
async def test_stop_of_an_unbound_launch_never_overwrites_a_binding_recorded_meanwhile(
    client, session, comp_bio_token, durable_node, adapter
):
    from app.database import async_session_factory
    from app.platform.work_node_inventory import LaunchOutcome
    from app.services.work_node_readiness import ManagedInstance

    await _unbound(session, durable_node)
    durable_node.provider_metadata = _journal(REQUESTED)
    await session.commit()

    async def settle_while_the_launch_records_its_vm(*_a, **_kw):
        async with async_session_factory() as db:
            await db.execute(
                text("UPDATE compute_sessions SET gce_instance_name = 'recorded', gce_zone = 'z-1' WHERE id = :id"),
                {"id": durable_node.id},
            )
            await db.commit()
        return LaunchOutcome(
            "created",
            instance=ManagedInstance(
                name="bioaf-worknode-1",
                session_id=str(durable_node.id),
                zone="us-central1-b",  # where the request was sent
                provider_instance_id="777",
                launch_attempt_id="attempt-1",
            ),
        )

    adapter.launch_facts = launch_facts_mock(side_effect=settle_while_the_launch_records_its_vm)
    await client.post(f"/api/v1/work-nodes/sessions/{durable_node.id}/stop", headers=_bearer(comp_bio_token))
    row = await _row(session, durable_node.id)
    assert (row.gce_instance_name, row.gce_zone) == ("recorded", "z-1")


# -- The launch's recorded target governs later operations (step 11) ------------------------------------


async def _record_target(session, node, *, bucket: str, generation: str):
    from app.platform.work_node_journal import new_journal

    journal = new_journal(
        runner={},
        reserved_at=datetime.now(timezone.utc),
        target={
            "provider": "gce",
            "location": "proj",
            "region": "us-central1",
            "placements": [],
            "image": {"id": "9"},
            "storage": {"generation": generation, "working_bucket": bucket},
        },
    ).to_dict()
    node.provider_metadata = {"launch_journal": journal}
    reserve(node)  # as the reservation that recorded this target records its contract
    await session.commit()


async def _config(session, **kv):
    for k, v in kv.items():
        await session.execute(
            text(
                "INSERT INTO platform_config (key, value) VALUES (:k, :v) "
                "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"
            ),
            {"k": k, "v": v},
        )
    await session.commit()


@pytest.mark.asyncio
async def test_stop_saves_to_the_store_the_launch_recorded_even_after_the_default_changes(
    client, session, comp_bio_token, durable_node, adapter
):
    await _config(session, working_bucket_name="bioaf-working-new", storage_stack_uid="gen-1")
    await _record_target(session, durable_node, bucket="bioaf-working", generation="gen-1")
    await client.post(f"/api/v1/work-nodes/sessions/{durable_node.id}/stop", headers=_bearer(comp_bio_token))
    (save,) = adapter.saves
    assert save["operations"].usual_prefix == f"gs://bioaf-working/sessions/{durable_node.id}/outputs/"


@pytest.mark.asyncio
async def test_stop_never_saves_into_a_store_from_another_storage_generation(
    client, session, comp_bio_token, durable_node, adapter
):
    await _config(session, working_bucket_name="bioaf-working", storage_stack_uid="gen-2")
    await _record_target(session, durable_node, bucket="bioaf-working", generation="gen-1")
    await client.post(f"/api/v1/work-nodes/sessions/{durable_node.id}/stop", headers=_bearer(comp_bio_token))
    row = await _row(session, durable_node.id)
    assert (row.status, row.stop_failure) == ("stop_failed", "save_failed")
    assert not adapter.saves and not adapter.delete_instance.await_count
