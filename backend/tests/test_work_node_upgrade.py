"""Rows written before this release keep working after the upgrade (step 11, stage 7.1).

No data rewrite, credential rotation, forced rebuild or migration of existing nodes: a version 1 launch
journal, a node with no Stop state, a Stop that failed before the upgrade and an interrupted one all
continue under the new owners.
"""

from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from tests.support.work_node_clouds import launch_facts_mock
import pytest_asyncio
from sqlalchemy import select

from app.models.notebook_session import ComputeSession
from app.platform.work_node_inventory import LaunchOutcome
from tests.support.work_node_clouds import adapter_double, seed_working_bucket, stop_double


def _node(user, **over):
    fields = dict(
        user_id=user.id,
        organization_id=user.organization_id,
        session_type="ssh",
        resource_profile="custom",
        machine_type="n2-standard-4",
        cpu_cores=4,
        memory_gb=16,
        status="running",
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
    fields.update(over)
    return ComputeSession(**fields)


@pytest_asyncio.fixture
async def adapter(session):
    await seed_working_bucket(session)
    adapter = adapter_double()
    with (
        patch("app.services.work_node_service.get_work_node_adapter", return_value=adapter),
        stop_double(adapter),
    ):
        yield adapter


async def _fresh(session, node_id):
    session.expire_all()
    return (await session.execute(select(ComputeSession).where(ComputeSession.id == node_id))).scalar_one()


@pytest.mark.asyncio
async def test_a_running_node_from_before_the_upgrade_stops_on_its_usual_prefix(session, comp_bio_user, adapter):
    from app.services.work_node_service import WorkNodeService

    node = _node(
        comp_bio_user,
        provider_metadata={
            "launch_journal": {
                "requests": [{"key": "us-central1-b", "state": "created", "zone": "us-central1-b", "project": "proj"}]
            }
        },
    )
    session.add(node)
    await session.commit()
    await WorkNodeService.stop_work_node(session, node.id, comp_bio_user.id, org_id=comp_bio_user.organization_id)
    (save,) = adapter.saves
    assert save["operations"].usual_allowed is True
    row = await _fresh(session, node.id)
    assert row.status == "stopped"
    # The version 1 journal is left as it was.
    assert row.provider_metadata["launch_journal"]["requests"][0]["state"] == "created"


@pytest.mark.asyncio
@pytest.mark.parametrize("status,attempts", [("stop_failed", 1), ("stopping", 0)])
async def test_a_stop_that_failed_or_was_interrupted_before_the_upgrade_saves_on_a_fresh_prefix(
    session, comp_bio_user, adapter, status, attempts
):
    from app.services.work_node_service import WorkNodeService

    node = _node(
        comp_bio_user,
        status=status,
        stop_failure="save_failed" if status == "stop_failed" else None,
        stop_attempts=attempts,
        stop_claimed_at=datetime.now(timezone.utc) - timedelta(hours=1) if status == "stopping" else None,
    )
    session.add(node)
    await session.commit()
    await WorkNodeService.check_heartbeat_timeouts(session)
    await WorkNodeService.drain_background_stops()
    (save,) = adapter.saves
    assert save["operations"].usual_allowed is False
    assert (await _fresh(session, node.id)).status == "stopped"


@pytest.mark.asyncio
async def test_a_node_from_before_durable_trust_is_still_kept_rather_than_stopped_without_a_save(
    session, comp_bio_user, adapter
):
    from app.services.work_node_service import WorkNodeService

    node = _node(comp_bio_user, sync_private_key=None, host_public_key=None, node_trust_version=None)
    session.add(node)
    await session.commit()
    await WorkNodeService.stop_work_node(session, node.id, comp_bio_user.id, org_id=comp_bio_user.organization_id)
    row = await _fresh(session, node.id)
    assert (row.status, row.stop_failure) == ("stop_failed", "save_failed")
    assert not adapter.delete_instance.await_count


@pytest.mark.asyncio
async def test_an_in_flight_launch_with_a_version_one_journal_is_settled_by_the_new_lifecycle(session, comp_bio_user):
    from app.database import async_session_factory
    from app.services import work_node_lifecycle

    node = _node(
        comp_bio_user,
        status="starting",
        gce_instance_name=None,
        gce_zone=None,
        provider_instance_id=None,
        provider_metadata={
            "launch_journal": {
                "runner": {"process": "gone", "container_id": "other", "pid": 1},
                "requests": [
                    {"key": "us-central1-b", "state": "requested", "zone": "us-central1-b", "project": "proj"}
                ],
            }
        },
    )
    session.add(node)
    await session.commit()
    node.created_at = datetime.now(timezone.utc) - timedelta(minutes=10)
    await session.commit()
    adapter = adapter_double()
    adapter.launch_facts = launch_facts_mock(LaunchOutcome("none"))
    with patch("app.services.work_node_lifecycle.runner_may_still_run", return_value=False):
        await work_node_lifecycle.advance_launches(adapter, async_session_factory)
    row = await _fresh(session, node.id)
    assert row.status == "failed"
    requests = adapter.launch_facts.await_args.args[0]
    assert [(r.key, r.state, r.zone, r.location) for r in requests] == [
        ("us-central1-b", "requested", "us-central1-b", "proj")
    ]
