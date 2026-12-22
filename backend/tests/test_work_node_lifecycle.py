"""Work Node launch and Stop lifecycle through the service and a real adapter (step 11).

Real PostgreSQL transactions on separate sessions, the real EC2 adapter against the EC2 double,
and controlled barriers for races. Stage 1 recorded the reproductions marked xfail(strict=True);
each later stage removes the marker when its fix lands.
"""

import asyncio
import threading
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import select, text

from app.adapters.work_nodes.ec2 import Ec2WorkNodeProvider
from app.models.notebook_session import ComputeSession
from app.settings_contract import ComputeMode
from tests import test_work_nodes as _work_node_suite
from tests.support.mode_adapters import build_mode_adapter
from tests.support.work_node_clouds import adapter_double, FakeEc2

seed_environment = _work_node_suite.seed_environment
seed_platform_config = _work_node_suite.seed_platform_config
seed_project = _work_node_suite.seed_project
seed_session_credentials = _work_node_suite.seed_session_credentials


IMAGE_NAME = "projects/test-project/global/images/bioaf-worknode-test-v1-1"


def _ec2_adapter() -> Ec2WorkNodeProvider:
    from app.database import async_session_factory

    p = build_mode_adapter(Ec2WorkNodeProvider, session_factory=async_session_factory, mode=ComputeMode.KUBERNETES)
    p._aws_config = {
        "aws_region": "us-west-1",
        "aws_account_id": "111122223333",
        "working_bucket_name": "bioaf-working",
        "aws_work_node_subnet_id": "subnet-a",
        "aws_work_node_security_group_id": "sg-1",
        "aws_work_node_instance_profile": "bioaf-work-node",
    }
    p._delete_poll_interval = 0
    return p


async def _set_limit(session, value: int) -> None:
    await session.execute(
        text(
            "INSERT INTO platform_config (key, value) VALUES ('work_node_max_per_user', :v) "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"
        ),
        {"v": str(value)},
    )
    await session.commit()


async def _launch(user, env_version_id: int, project_id: int, machine_type: str = "n2-standard-4"):
    """Launch on its own session, committed, the way a request does."""
    from app.database import async_session_factory
    from app.services.work_node_service import WorkNodeService

    async with async_session_factory() as db:
        node = await WorkNodeService.launch_work_node(
            db,
            user_id=user.id,
            org_id=user.organization_id,
            project_id=project_id,
            environment_version_id=env_version_id,
            machine_type=machine_type,
        )
        await db.commit()
        return node.id


async def _stop(user, node_id: int):
    from app.database import async_session_factory
    from app.services.work_node_service import WorkNodeService

    async with async_session_factory() as db:
        node = await WorkNodeService.stop_work_node(db, node_id, user.id, org_id=user.organization_id)
        await db.commit()
        return node.status


async def _fresh(node_id: int) -> ComputeSession:
    from app.database import async_session_factory

    async with async_session_factory() as db:
        return (await db.execute(select(ComputeSession).where(ComputeSession.id == node_id))).scalar_one()


async def _readiness_tasks() -> list[asyncio.Task]:
    return [t for t in asyncio.all_tasks() if t.get_name() == "bioaf:work-node-readiness"]


async def _wait_until(predicate, timeout: float = 5.0) -> None:
    async def poll():
        while not predicate():
            await asyncio.sleep(0.01)

    await asyncio.wait_for(poll(), timeout)


# -- Controls --------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_two_launches_at_a_limit_of_one_admit_exactly_one(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config
):
    """The credential lock serializes admission: the second launch sees the first one's row."""
    from app.adapters.models import ServiceState, VmInfo
    from app.exceptions import ConflictError

    await _set_limit(session, 1)
    entered = asyncio.Event()
    release = asyncio.Event()

    async def slow_launch(vm_spec):
        entered.set()
        await release.wait()
        return VmInfo(instance_name=f"vm-{vm_spec['session_id']}", zone="z", status=ServiceState.STARTING)

    adapter = adapter_double()
    adapter.launch_vm = AsyncMock(side_effect=slow_launch)
    version = seed_environment["ready_version"].id
    with patch("app.services.work_node_service.get_work_node_adapter", return_value=adapter):
        first = asyncio.create_task(_launch(comp_bio_user, version, seed_project.id))
        await asyncio.wait_for(entered.wait(), 5)
        second = asyncio.create_task(_launch(comp_bio_user, version, seed_project.id))
        done, _ = await asyncio.wait({second}, timeout=5)
        assert done, "the second launch must not wait on a provider call that is already admitted"
        with pytest.raises(ConflictError):
            second.result()
        release.set()
        await asyncio.wait_for(first, 5)
    assert adapter.launch_vm.await_count == 1


@pytest.mark.asyncio
async def test_a_key_replacement_during_a_launch_is_refused_once_the_launch_is_admitted(
    client,
    session,
    comp_bio_token,
    comp_bio_user,
    seed_environment,
    seed_project,
    seed_session_credentials,
    seed_platform_config,
):
    from app.adapters.models import ServiceState, VmInfo
    from app.services.session_credential_service import SessionCredentialService

    async with __import__("app.database", fromlist=["async_session_factory"]).async_session_factory() as db:
        cred = await SessionCredentialService.lock_for_user(db, comp_bio_user.id)
        await SessionCredentialService.ensure_login_key(db, cred, comp_bio_user.email)
        await db.commit()

    entered = asyncio.Event()
    release = asyncio.Event()

    async def slow_launch(vm_spec):
        entered.set()
        await release.wait()
        return VmInfo(instance_name="vm-1", zone="z", status=ServiceState.STARTING)

    adapter = adapter_double()
    adapter.launch_vm = AsyncMock(side_effect=slow_launch)
    adapter.inventory_instances = AsyncMock(return_value=[])
    with (
        patch("app.services.work_node_service.get_work_node_adapter", return_value=adapter),
        patch("app.services.session_credential_service.get_work_node_adapter", return_value=adapter),
    ):
        launch = asyncio.create_task(_launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id))
        await asyncio.wait_for(entered.wait(), 5)
        response = await client.post(
            "/api/auth/me/ssh-key/generate", headers={"Authorization": f"Bearer {comp_bio_token}"}
        )
        release.set()
        await asyncio.wait_for(launch, 5)
    assert response.status_code == 409


# -- Reproductions ---------------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.xfail(strict=True, reason="stage 4: a late readiness poll revives a node whose Stop already won")
async def test_a_late_readiness_result_never_revives_a_node_stopped_during_its_launch(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config
):
    ec2 = FakeEc2(images=[{"ImageId": "ami-1", "Name": IMAGE_NAME, "State": "available"}])
    entered, proceed = threading.Event(), threading.Event()
    original_run = ec2.run_instances

    def blocking_run(**kwargs):
        entered.set()
        proceed.wait(5)
        reply = original_run(**kwargs)
        ec2.boot(reply["Instances"][0]["InstanceId"])
        return reply

    ec2.run_instances = blocking_run  # type: ignore[method-assign]
    adapter = _ec2_adapter()
    with (
        patch.object(adapter, "_client", return_value=ec2),
        patch("app.services.work_node_service.get_work_node_adapter", return_value=adapter),
    ):
        launch = asyncio.create_task(_launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id))
        await _wait_until(entered.is_set)
        node_id = (
            (
                await session.execute(
                    select(ComputeSession.id)
                    .where(ComputeSession.user_id == comp_bio_user.id)
                    .order_by(ComputeSession.id.desc())
                )
            )
            .scalars()
            .first()
        )
        await _stop(comp_bio_user, node_id)
        proceed.set()
        await asyncio.wait_for(launch, 5)
        for task in await _readiness_tasks():
            await asyncio.wait_for(task, 5)
    row = await _fresh(node_id)
    assert row.status != "running"
    assert row.access_url is None


@pytest.mark.asyncio
@pytest.mark.xfail(strict=True, reason="stage 6: an unreadable output listing after termination ends as stopped")
async def test_a_failed_output_listing_never_stands_for_an_empty_save(
    session, comp_bio_user, seed_environment, seed_project
):
    ec2 = FakeEc2()
    reply = ec2.run_instances(
        NetworkInterfaces=[{"SubnetId": "subnet-a"}],
        TagSpecifications=[
            {
                "ResourceType": "instance",
                "Tags": [{"Key": "bioaf-session", "Value": "0"}, {"Key": "bioaf-launch", "Value": "attempt-1"}],
            }
        ],
    )
    instance_id = reply["Instances"][0]["InstanceId"]
    ec2.boot(instance_id)
    node = ComputeSession(
        user_id=comp_bio_user.id,
        organization_id=comp_bio_user.organization_id,
        session_type="ssh",
        resource_profile="custom",
        machine_type="n2-standard-4",
        cpu_cores=4,
        memory_gb=16,
        status="running",
        gce_instance_name=instance_id,
        gce_zone="us-west-1a",
        provider_instance_id=instance_id,
        launch_attempt_id="attempt-1",
        sync_private_key="sync-private",
        host_public_key="ssh-ed25519 AAAAhost",
        node_trust_version=1,
    )
    session.add(node)
    await session.execute(
        text(
            "INSERT INTO platform_config (key, value) VALUES ('working_bucket_name', 'bioaf-working') "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"
        )
    )
    await session.commit()
    for tag in ec2.instances[instance_id]["Tags"]:
        if tag["Key"] == "bioaf-session":
            tag["Value"] = str(node.id)

    s3 = MagicMock()
    s3.get_paginator.return_value.paginate.side_effect = RuntimeError("AccessDenied on page 2")
    adapter = _ec2_adapter()
    with (
        patch.object(adapter, "_client", side_effect=lambda service: ec2 if service == "ec2" else s3),
        patch("app.adapters.work_nodes.ec2.run_sync_command", new=AsyncMock(return_value=0)),
        patch("app.services.work_node_service.get_work_node_adapter", return_value=adapter),
    ):
        status = await _stop(comp_bio_user, node.id)
    row = await _fresh(node.id)
    assert (status, row.stop_failure) == ("stop_failed", "save_failed")
    assert not [c for c in ec2.calls if c[0] == "terminate_instances"]


@pytest.mark.asyncio
async def test_journal_writes_merge_with_the_current_row_and_never_replace_a_newer_document(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config
):
    """A report or heartbeat that lands mid-launch keeps its field; every request entry survives."""
    from app.adapters.models import ServiceState, VmInfo
    from app.database import async_session_factory
    from app.services.work_node_service import WorkNodeService

    async def launch(vm_spec):
        await vm_spec["record_launch_request"]({"key": "z1", "zone": "z1", "project": "p", "state": "requested"})
        async with async_session_factory() as other:
            node = await other.get(ComputeSession, vm_spec["session_id"])
            assert await WorkNodeService.record_heartbeat(
                other, node.id, node.heartbeat_token, ssh_policy_status="applied"
            )
            await other.commit()
        await vm_spec["record_launch_request"]({"key": "z1", "zone": "z1", "project": "p", "state": "created"})
        return VmInfo(instance_name="vm-1", zone="z1", status=ServiceState.STARTING)

    adapter = adapter_double()
    adapter.launch_vm = AsyncMock(side_effect=launch)
    with patch("app.services.work_node_service.get_work_node_adapter", return_value=adapter):
        node_id = await _launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
    row = await _fresh(node_id)
    assert row.provider_metadata["ssh_policy_status"] == "applied"
    assert [(r["key"], r["state"]) for r in row.provider_metadata["launch_journal"]["requests"]] == [("z1", "created")]
