"""Work Node launch and Stop lifecycle through the service and a real adapter (step 11).

Real PostgreSQL transactions on separate sessions, the real EC2 adapter against the EC2 double,
and controlled barriers for races. Stage 1 recorded the reproductions marked xfail(strict=True);
each later stage removes the marker when its fix lands.
"""

import asyncio
from typing import Any
import contextlib
import threading
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from tests.support.work_node_clouds import launch_facts_mock
from sqlalchemy import select, text

from app.adapters.work_nodes.ec2 import Ec2WorkNodeProvider
from app.models.notebook_session import ComputeSession
from app.settings_contract import ComputeMode
from tests import test_work_nodes as _work_node_suite
from tests.support.mode_adapters import build_mode_adapter
from tests.support.work_node_clouds import adapter_double, FakeEc2, reserve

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
async def test_a_late_readiness_result_never_revives_a_node_stopped_during_its_launch(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config
):
    ec2 = FakeEc2()
    entered, proceed = threading.Event(), threading.Event()
    original_run = ec2.run_instances

    def blocking_run(**kwargs):
        entered.set()
        proceed.wait(5)
        reply = original_run(**kwargs)
        ec2.boot(reply["Instances"][0]["InstanceId"])
        return reply

    ec2.run_instances = blocking_run  # type: ignore[method-assign]
    async with _cloud(session, "aws", ec2):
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


@contextlib.contextmanager
def _local_node(tmp_path, storage_fs_root):
    """A Work Node whose bioaf-sync commands run in a local shell against ``tmp_path/outputs``, saving into
    the real local-mode object store (the provider's sync CLI is replaced by a copy of regular files)."""
    import sys

    from app.adapters.storage.gcs import GcsStorageProvider
    from app.adapters.storage.local_fs import LocalObjectFilesystem
    from app.services import work_node_stop
    from tests.test_work_node_save import _sync_command

    root = tmp_path / "outputs"
    root.mkdir()
    store = GcsStorageProvider(mode=ComputeMode.LOCAL)
    fs = LocalObjectFilesystem(str(storage_fs_root), store._parse_uri, store.build_uri)

    from tests.support.work_node_clouds import local_node_command

    run_node_command = local_node_command()

    node = type("Node", (), {"root": root, "store": store, "fs": fs})
    with (
        patch.object(store, "_local_fs", lambda: fs),
        patch.object(work_node_stop, "run_node_command", side_effect=run_node_command),
        patch.object(work_node_stop, "OUTPUTS", str(root)),
        patch.object(work_node_stop, "NODE_PYTHON", sys.executable),
        patch.object(work_node_stop, "DELETE_POLL_INTERVAL", 0),
        patch("app.adapters.registry.get_storage_adapter", return_value=store),
        patch("app.services.work_node_copy.RECORD_DIR", str(tmp_path / "ops")),
    ):
        node.sync = lambda prefix: _sync_command(node).replace(
            fs.path("gs://bioaf-working/sessions/7/outputs/x").rsplit("/", 1)[0],
            fs.path(prefix + "x").rsplit("/", 1)[0],
        )
        yield node


async def _running_ec2_node(session, user, ec2):
    reply = ec2.run_instances(
        NetworkInterfaces=[{"SubnetId": "subnet-a"}],
        TagSpecifications=[
            {
                "ResourceType": "instance",
                "Tags": [
                    {"Key": "bioaf-session", "Value": "0"},
                    {"Key": "bioaf-launch", "Value": "attempt-1"},
                    {"Key": "bioaf-user", "Value": str(user.id)},
                    {"Key": "bioaf-managed", "Value": "true"},
                ],
            }
        ],
    )
    instance_id = reply["Instances"][0]["InstanceId"]
    ec2.boot(instance_id)
    node = ComputeSession(
        user_id=user.id,
        organization_id=user.organization_id,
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
    await _seed(session, working_bucket_name="bioaf-working")
    await session.commit()
    for tag in ec2.instances[instance_id]["Tags"]:
        if tag["Key"] == "bioaf-session":
            tag["Value"] = str(node.id)
    return node


@pytest.mark.asyncio
async def test_a_failed_output_listing_never_stands_for_an_empty_save(session, comp_bio_user, tmp_path):
    ec2 = FakeEc2()
    node = await _running_ec2_node(session, comp_bio_user, ec2)
    adapter = _ec2_adapter()
    with _local_node(tmp_path, tmp_path / "objects") as local:
        (local.root / "results.csv").write_bytes(b"a,b\n")
        with (
            patch.object(adapter, "_client", return_value=ec2),
            patch.object(adapter, "output_sync_command", side_effect=local.sync),
            patch.object(local.store, "list_objects", side_effect=RuntimeError("AccessDenied on page 2")),
            patch("app.services.work_node_service.get_work_node_adapter", return_value=adapter),
        ):
            status = await _stop(comp_bio_user, node.id)
    row = await _fresh(node.id)
    assert (status, row.stop_failure) == ("stop_failed", "save_failed")
    assert not [c for c in ec2.calls if c[0] == "terminate_instances"]


@pytest.mark.asyncio
async def test_a_proven_save_is_committed_before_deletion_and_registered_from_its_inventory(
    session, comp_bio_user, tmp_path
):
    from app.models.file import File

    ec2 = FakeEc2()
    node = await _running_ec2_node(session, comp_bio_user, ec2)
    adapter = _ec2_adapter()
    seen: dict = {}
    with _local_node(tmp_path, tmp_path / "objects") as local:
        (local.root / "a").mkdir()
        (local.root / "a" / "counts.csv").write_bytes(b"x,y\n1,2\n")
        (local.root / "b").mkdir()
        (local.root / "b" / "counts.csv").write_bytes(b"other")
        (local.root / "empty.txt").write_bytes(b"")
        original_terminate = ec2.terminate_instances

        def terminate(InstanceIds):
            import asyncio as _a  # noqa: F401

            from sqlalchemy import create_engine  # noqa: F401

            seen["terminated"] = True
            return original_terminate(InstanceIds=InstanceIds)

        ec2.terminate_instances = terminate  # type: ignore[method-assign]
        with (
            patch.object(adapter, "_client", return_value=ec2),
            patch.object(adapter, "output_sync_command", side_effect=local.sync),
            patch("app.services.work_node_service.get_work_node_adapter", return_value=adapter),
        ):
            status = await _stop(comp_bio_user, node.id)
    row = await _fresh(node.id)
    assert status == "stopped" and seen.get("terminated")
    save = (row.provider_metadata or {})["stop"]["save"]
    assert sorted(f["path"] for f in save["files"]) == ["a/counts.csv", "b/counts.csv", "empty.txt"]
    assert save["count"] == 3 and save["bytes"] == 8 + 5
    # Registered and moved; late shutdown captures are still reconciled for LATE_CAPTURE_WINDOW (round 3).
    assert (row.provider_metadata or {})["file_work"]["state"] == "late"
    from app.database import async_session_factory

    async with async_session_factory() as db:
        files = (
            await db.execute(select(File.filename, File.storage_uri).where(File.source_notebook_session_id == node.id))
        ).all()
    assert sorted(uri.split("/outputs/", 1)[-1] for _, uri in files) == ["a/counts.csv", "b/counts.csv", "empty.txt"]


@pytest.mark.asyncio
async def test_journal_writes_merge_with_the_current_row_and_never_replace_a_newer_document(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config
):
    """A report or heartbeat that lands mid-launch keeps its field; every request entry survives."""
    from app.adapters.models import ServiceState, VmInfo
    from app.database import async_session_factory
    from app.services.work_node_service import WorkNodeService

    async def launch(vm_spec):
        # The service journalled this request before sending it; a report lands while it is in flight.
        async with async_session_factory() as other:
            node = await other.get(ComputeSession, vm_spec["session_id"])
            assert await WorkNodeService.record_heartbeat(
                other, node.id, node.heartbeat_token, ssh_policy_status="applied"
            )
            await other.commit()
        return VmInfo(instance_name="vm-1", zone="z1", status=ServiceState.STARTING)

    adapter = adapter_double()
    adapter.launch_vm = AsyncMock(side_effect=launch)
    with patch("app.services.work_node_service.get_work_node_adapter", return_value=adapter):
        node_id = await _launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
    row = await _fresh(node_id)
    assert (row.provider_metadata or {})["ssh_policy_status"] == "applied"
    assert [(r["key"], r["state"]) for r in (row.provider_metadata or {})["launch_journal"]["requests"]] == [
        ("us-central1-b", "created")
    ]


# -- One placement loop and readiness through the real adapters (stage 4) --------------------------

import json  # noqa: E402

from tests.support.work_node_clouds import FakeGce, client_error, patch_gce  # noqa: E402


async def _seed(session, **kv):
    for k, v in kv.items():
        await session.execute(
            text(
                "INSERT INTO platform_config (key, value) VALUES (:k, :v) "
                "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"
            ),
            {"k": k, "v": v},
        )
    await session.commit()


def _backend(cloud: str):
    from app.platform import cloud_provider

    real = cloud_provider.backend_for
    return patch(
        "app.platform.cloud_provider.backend_for",
        side_effect=lambda cap: ("ec2" if cloud == "aws" else "gce") if cap == "work_node" else real(cap),
    )


@contextlib.asynccontextmanager
async def _cloud(session, cloud: str, fake):
    """The real adapter for ``cloud`` against ``fake``, its configuration seeded, readiness made fast."""
    from app.database import async_session_factory
    from app.services import work_node_lifecycle

    if cloud == "aws":
        await _seed(
            session,
            aws_region="us-west-1",
            aws_account_id="111122223333",
            aws_work_node_subnet_id="subnet-a",
            aws_work_node_subnets=json.dumps(
                {
                    "version": 1,
                    "vpc_id": "vpc-1",
                    "subnets": [
                        {"id": "subnet-a", "availability_zone": "us-west-1a"},
                        {"id": "subnet-b", "availability_zone": "us-west-1c"},
                    ],
                }
            ),
            aws_work_node_security_group_id="sg-1",
            aws_work_node_instance_profile="bioaf-work-node",
        )
        fake.images.append(
            {"ImageId": "ami-1", "Name": IMAGE_NAME, "State": "available", "OwnerId": "111122223333", "Public": False}
        )
        adapter = build_mode_adapter(
            Ec2WorkNodeProvider, session_factory=async_session_factory, mode=ComputeMode.KUBERNETES
        )
        patches = [patch.object(adapter, "_client", return_value=fake)]
    else:
        from google.cloud import compute_v1

        from app.adapters.work_nodes.gce import GCEWorkNodeProvider

        await _seed(
            session,
            gcp_project_id="test-project",
            gcp_zone="us-central1-b",
            notebook_runner_sa_email="runner@test-project.iam.gserviceaccount.com",
        )
        fake.project = "test-project"
        adapter = build_mode_adapter(
            GCEWorkNodeProvider, session_factory=async_session_factory, mode=ComputeMode.KUBERNETES
        )
        image = compute_v1.Image()
        image.id, image.name, image.status = 9, "bioaf-worknode-test-v1-1", "READY"
        images = MagicMock()
        images.get_iam_policy.return_value = compute_v1.Policy()  # not shared
        images.get.return_value = image
        patches = [*patch_gce(fake, adapter), patch("google.cloud.compute_v1.ImagesClient", return_value=images)]
    adapter._delete_poll_interval = 0
    with contextlib.ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        stack.enter_context(_backend(cloud))
        stack.enter_context(patch("app.services.work_node_service.get_work_node_adapter", return_value=adapter))
        stack.enter_context(patch.object(work_node_lifecycle, "READINESS_INTERVAL", 0.01))
        yield adapter


async def _journal(node_id):
    row = await _fresh(node_id)
    return [
        (r["key"], r["state"], r.get("reason")) for r in (row.provider_metadata or {})["launch_journal"]["requests"]
    ]


@pytest.mark.asyncio
async def test_ec2_a_capacity_refusal_fails_over_to_the_next_deployed_zone_with_the_same_request(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config
):
    ec2 = FakeEc2(run_behaviors=[client_error("InsufficientInstanceCapacity", 500)])
    async with _cloud(session, "aws", ec2):
        node_id = await _launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
    first, second = ec2.requests()
    assert [r["NetworkInterfaces"][0]["SubnetId"] for r in (first, second)] == ["subnet-a", "subnet-b"]
    for field in ("ImageId", "InstanceType", "UserData", "BlockDeviceMappings", "TagSpecifications"):
        assert first[field] == second[field]
    assert first["ClientToken"] != second["ClientToken"]
    assert len(ec2.instances) == 1
    row = await _fresh(node_id)
    assert row.gce_zone == "us-west-1c" and row.provider_instance_id == next(iter(ec2.instances))
    assert [state for _, state, _ in await _journal(node_id)] == ["refused", "created"]


@pytest.mark.asyncio
async def test_gce_stockout_text_on_an_unanswered_insert_keeps_the_request_and_opens_no_other_zone(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config
):
    from google.api_core.exceptions import DeadlineExceeded

    gce = FakeGce(zone_behaviors={"us-central1-b": ("made", DeadlineExceeded("ZONE_RESOURCE_POOL_EXHAUSTED"))})
    async with _cloud(session, "gcp", gce):
        node_id = await _launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
    assert [c["zone"] for c in gce.inserts()] == ["us-central1-b"]
    row = await _fresh(node_id)
    assert row.status == "starting" and row.gce_instance_name is None
    assert row.sync_private_key  # credentials kept while the request is unresolved
    assert [state for _, state, _ in await _journal(node_id)] == ["requested"]


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
async def test_a_quota_refusal_stops_placement_with_its_reason(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud
):
    if cloud == "aws":
        fake = FakeEc2(run_behaviors=[client_error("VcpuLimitExceeded", 400)])
    else:
        fake = FakeGce()
        fake.zone_behaviors = {"us-central1-b": "quota"}
    async with _cloud(session, cloud, fake):
        node_id = await _launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
    sent = fake.requests() if cloud == "aws" else fake.inserts()
    assert len(sent) == 1
    row = await _fresh(node_id)
    assert (row.status, row.failure_reason) == ("failed", "quota_exceeded")


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
async def test_capacity_exhausted_in_every_zone_is_the_existing_capacity_failure(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud
):
    if cloud == "aws":
        fake = FakeEc2(run_behaviors=[client_error("InsufficientInstanceCapacity", 500)] * 2)
    else:
        fake = FakeGce(zone_behaviors={f"us-central1-{z}": "stockout" for z in "bcfa"})
    async with _cloud(session, cloud, fake):
        node_id = await _launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
    sent = fake.requests() if cloud == "aws" else fake.inserts()
    assert len(sent) == (2 if cloud == "aws" else 4)
    row = await _fresh(node_id)
    assert (row.status, row.failure_reason) == ("failed", "resource_exhausted")
    assert "capacity" in row.failure_message.lower()


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
async def test_the_binding_is_committed_before_readiness_and_readiness_publishes_running_once(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud
):
    fake: Any = FakeEc2() if cloud == "aws" else FakeGce()
    async with _cloud(session, cloud, fake):
        node_id = await _launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        bound = await _fresh(node_id)
        assert bound.gce_instance_name and bound.status == "starting" and bound.access_url is None
        if cloud == "aws":
            fake.boot(bound.gce_instance_name, "34.0.0.9")
        else:
            fake.boot(bound.gce_zone, bound.gce_instance_name, "34.0.0.9")
        for task in await _readiness_tasks():
            await asyncio.wait_for(task, 5)
    row = await _fresh(node_id)
    assert row.status == "running"
    assert row.access_url.endswith("@34.0.0.9:22")


@pytest.mark.asyncio
async def test_ec2_a_zone_that_does_not_offer_the_machine_is_never_sent_a_request(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config
):
    ec2 = FakeEc2(offerings={"m5.xlarge": {"us-west-1c"}})
    async with _cloud(session, "aws", ec2):
        await _launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
    assert [r["NetworkInterfaces"][0]["SubnetId"] for r in ec2.requests()] == ["subnet-b"]


# -- Unresolved launches: readiness window, bounded discovery, restart (stage 4) -------------------


def _clock(start):
    """A controllable clock for the lifecycle (``now`` is a list so tests can move it)."""
    from app.services import work_node_lifecycle

    now = [start]
    return now, patch.object(work_node_lifecycle, "_now", side_effect=lambda: now[0])


async def _tick():
    from app.database import async_session_factory
    from app.services.work_node_service import WorkNodeService

    async with async_session_factory() as db:
        await WorkNodeService.check_heartbeat_timeouts(db)
        await WorkNodeService.drain_background_stops()


@pytest.mark.asyncio
async def test_an_unanswered_launch_fails_after_its_window_keeps_its_keys_and_a_late_vm_is_recorded_not_revived(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config
):
    from datetime import datetime, timedelta, timezone

    from botocore.exceptions import ReadTimeoutError

    ec2 = FakeEc2(run_behaviors=[("lost", ReadTimeoutError(endpoint_url="https://ec2"))])
    start = datetime.now(timezone.utc)
    now, clock = _clock(start)
    async with _cloud(session, "aws", ec2):
        with clock, patch("app.services.work_node_lifecycle.runner_may_still_run", return_value=False):
            node_id = await _launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
            (iid,) = ec2.instances
            ec2.hidden.add(iid)  # the lost reply's instance is not listed yet
            assert (await _fresh(node_id)).status == "starting"
            now[0] = start + timedelta(minutes=6)
            await _tick()
            failed = await _fresh(node_id)
            assert (failed.status, failed.failure_reason) == ("failed", "unknown")
            assert failed.failure_message and "charges" in failed.failure_message
            assert failed.sync_private_key and failed.gce_instance_name is None
            ec2.hidden.clear()
            ec2.boot(iid)
            now[0] = start + timedelta(minutes=8)
            await _tick()
    row = await _fresh(node_id)
    assert (row.status, row.access_url, row.gce_instance_name) == ("failed", None, iid)
    assert len(ec2.requests()) == 1


@pytest.mark.asyncio
async def test_a_launch_resolved_inside_its_window_continues_to_readiness(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config
):
    from datetime import datetime, timedelta, timezone

    from botocore.exceptions import ReadTimeoutError

    ec2 = FakeEc2(run_behaviors=[("lost", ReadTimeoutError(endpoint_url="https://ec2"))])
    start = datetime.now(timezone.utc)
    now, clock = _clock(start)
    async with _cloud(session, "aws", ec2):
        with clock, patch("app.services.work_node_lifecycle.runner_may_still_run", return_value=False):
            node_id = await _launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
            (iid,) = ec2.instances
            ec2.boot(iid, "34.0.0.7")
            now[0] = start + timedelta(minutes=1)
            await _tick()
            for task in await _readiness_tasks():
                await asyncio.wait_for(task, 5)
    row = await _fresh(node_id)
    assert (row.status, row.gce_instance_name) == ("running", iid)
    assert row.access_url.endswith("@34.0.0.7:22")


@pytest.mark.asyncio
async def test_discovery_is_bounded_one_round_a_minute_and_ends_at_the_cutoff(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config
):
    from datetime import datetime, timedelta, timezone

    from botocore.exceptions import ReadTimeoutError

    ec2 = FakeEc2(run_behaviors=[("lost", ReadTimeoutError(endpoint_url="https://ec2"))])
    start = datetime.now(timezone.utc)
    now, clock = _clock(start)
    async with _cloud(session, "aws", ec2):
        with clock, patch("app.services.work_node_lifecycle.runner_may_still_run", return_value=False):
            node_id = await _launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
            ec2.hidden.update(ec2.instances)
            reads = lambda: len([c for c in ec2.calls if c[0] == "describe_instances"])  # noqa: E731
            now[0] = start + timedelta(seconds=61)
            await _tick()
            first = reads()
            await _tick()  # same minute: no second round
            assert reads() == first
            for minute in range(2, 70):
                now[0] = start + timedelta(minutes=minute, seconds=1)
                await _tick()
            total = reads()
            now[0] = start + timedelta(hours=2)
            await _tick()
            assert reads() == total
    journal = ((await _fresh(node_id)).provider_metadata or {})["launch_journal"]
    assert journal["discovery"]["ended"]
    assert 1 <= journal["discovery"]["rounds"] <= 60


@pytest.mark.asyncio
async def test_a_restart_during_readiness_resumes_it_with_the_original_deadline(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config
):
    from datetime import datetime, timedelta, timezone

    ec2 = FakeEc2()
    start = datetime.now(timezone.utc)
    now, clock = _clock(start)
    async with _cloud(session, "aws", ec2):
        with clock:
            node_id = await _launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
            for task in await _readiness_tasks():
                task.cancel()  # the process observing it died
                with contextlib.suppress(asyncio.CancelledError):
                    await task  # and is gone (its read's shielded cleanup included) before anything resumes
            (iid,) = ec2.instances
            ec2.boot(iid, "34.0.0.8")
            now[0] = start + timedelta(minutes=2)
            with patch("app.services.work_node_lifecycle.runner_may_still_run", return_value=False):
                await _tick()
            for task in await _readiness_tasks():
                await asyncio.wait_for(task, 5)
            assert (await _fresh(node_id)).status == "running"


@pytest.mark.asyncio
async def test_a_refusal_found_before_sending_fails_the_launch_with_its_own_message(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config
):
    from app.exceptions import ValidationError

    ec2 = FakeEc2()
    async with _cloud(session, "aws", ec2) as adapter:
        with patch.object(adapter, "_run_kwargs", side_effect=ValidationError("Choose fewer input files.")):
            node_id = await _launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
    row = await _fresh(node_id)
    assert (row.status, row.failure_message) == ("failed", "Choose fewer input files.")
    assert not ec2.requests()


@pytest.mark.asyncio
async def test_a_new_node_awaits_its_first_report_instead_of_reading_as_current(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config
):
    from datetime import datetime, timezone

    from app.adapters.models import ServiceState, VmInfo
    from app.services.work_node_reports import report_status

    adapter = adapter_double()
    adapter.launch_vm = AsyncMock(
        return_value=VmInfo(instance_name="vm-1", zone="z", status=ServiceState.RUNNING, access_url="ssh://x:22")
    )
    with patch("app.services.work_node_service.get_work_node_adapter", return_value=adapter):
        node_id = await _launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
    row = await _fresh(node_id)
    assert row.status == "running"
    assert row.heartbeat_at is None  # only an authenticated reply sets it
    assert report_status(row, datetime.now(timezone.utc)) == "awaiting"


@pytest.mark.asyncio
async def test_a_save_recovered_on_fresh_prefixes_is_published_never_registered_as_staging_and_cleaned_up(
    session, comp_bio_user, tmp_path
):
    from app.models.file import File
    from app.services import work_node_copy

    ec2 = FakeEc2()
    node = await _running_ec2_node(session, comp_bio_user, ec2)
    await _seed(session, results_bucket_name="bioaf-results")
    adapter = _ec2_adapter()
    with _local_node(tmp_path, tmp_path / "objects") as local:
        (local.root / "a.txt").write_bytes(b"alpha")
        (local.root / "d").mkdir()
        (local.root / "d" / "b.txt").write_bytes(b"beta")

        def cli_upload_stdin(uri, size_bytes):
            import sys

            from app.platform.shell_args import shell_join

            dest = local.fs.path(uri)
            program = (
                "import os, shutil, sys\nos.makedirs(os.path.dirname(sys.argv[1]), exist_ok=True)\n"
                "with open(sys.argv[1], 'wb') as f: shutil.copyfileobj(sys.stdin.buffer, f)\n"
            )
            return shell_join([sys.executable, "-c", program, dest])

        with (
            patch.object(adapter, "_client", return_value=ec2),
            patch.object(adapter, "output_sync_command", return_value="sleep 30"),  # the directory sync hangs
            patch.object(local.store, "cli_upload_stdin", side_effect=cli_upload_stdin),
            patch.object(work_node_copy, "COPY_TIMEOUT", 1),
            patch.object(work_node_copy, "TERMINATE_GRACE", 0.2),
            patch("app.services.work_node_service.get_work_node_adapter", return_value=adapter),
        ):
            status = await _stop(comp_bio_user, node.id)
        row = await _fresh(node.id)
        assert status == "stopped", row.provider_metadata.get("stop")
        # Registered and moved; late shutdown captures are still reconciled for LATE_CAPTURE_WINDOW (round 3).
        assert (row.provider_metadata or {})["file_work"]["state"] == "late"
        from app.database import async_session_factory

        async with async_session_factory() as db:
            uris = sorted(
                uri or ""
                for uri in (
                    await db.execute(select(File.storage_uri).where(File.source_notebook_session_id == node.id))
                )
                .scalars()
                .all()
            )
        assert uris == [
            f"gs://bioaf-results/sessions/{node.id}/outputs/a.txt",
            f"gs://bioaf-results/sessions/{node.id}/outputs/d/b.txt",
        ]
        assert await local.store.read_bytes(uris[0]) == b"alpha"
        # Nothing of this save remains under its recovery prefixes.
        assert not await local.store.list_objects(f"gs://bioaf-working/work-node-saves/{node.id}/")


@pytest.mark.asyncio
async def test_a_vm_booted_from_another_image_is_never_made_available(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config
):
    ec2 = FakeEc2()
    async with _cloud(session, "aws", ec2):
        node_id = await _launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        bound = await _fresh(node_id)
        assert bound.gce_instance_name
        ec2.instances[bound.gce_instance_name]["ImageId"] = "ami-0substituted"
        ec2.boot(bound.gce_instance_name, "34.0.0.9")
        for task in await _readiness_tasks():
            await asyncio.wait_for(task, 5)
    row = await _fresh(node_id)
    assert (row.status, row.access_url) == ("failed", None)
    assert row.failure_message and "does not match" in row.failure_message


def test_the_ec2_client_bounds_its_calls_and_retries():
    from app.adapters.work_nodes.ec2 import Ec2WorkNodeProvider

    provider = build_mode_adapter(Ec2WorkNodeProvider, mode=ComputeMode.KUBERNETES)
    provider._aws_config = {"aws_region": "us-west-1"}
    with patch("boto3.client") as client:
        provider._client("ec2")
    config = client.call_args.kwargs["config"]
    assert (config.connect_timeout, config.read_timeout) == (10, 60)
    assert config.retries == {"mode": "standard", "total_max_attempts": 3}


@pytest.mark.asyncio
async def test_an_output_written_during_verification_keeps_the_vm(session, comp_bio_user, tmp_path):
    """Review issue 1: the source is inventoried again immediately before deletion."""
    ec2 = FakeEc2()
    node = await _running_ec2_node(session, comp_bio_user, ec2)
    adapter = _ec2_adapter()
    with _local_node(tmp_path, tmp_path / "objects") as local:
        (local.root / "a.txt").write_bytes(b"alpha")
        real_identity = local.store.object_identity
        written = {"done": False}

        async def identity_then_write(uri):
            if not written["done"]:
                written["done"] = True
                (local.root / "late.txt").write_bytes(b"written while the save was being checked")
            return await real_identity(uri)

        with (
            patch.object(adapter, "_client", return_value=ec2),
            patch.object(adapter, "output_sync_command", side_effect=local.sync),
            patch.object(local.store, "object_identity", side_effect=identity_then_write),
            patch("app.services.work_node_service.get_work_node_adapter", return_value=adapter),
        ):
            status = await _stop(comp_bio_user, node.id)
    row = await _fresh(node.id)
    assert (status, row.stop_failure) == ("stop_failed", "save_failed")
    assert not [c for c in ec2.calls if c[0] == "terminate_instances"]


@pytest.mark.asyncio
async def test_readiness_never_accepts_a_vm_on_facts_the_provider_has_not_reported(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config
):
    from datetime import timedelta

    from app.services import work_node_lifecycle

    gce = FakeGce(default_image_id=None)  # the boot disk does not say which image it came from
    async with _cloud(session, "gcp", gce):
        with patch.object(work_node_lifecycle, "READINESS_BUDGET", timedelta(seconds=1)):
            node_id = await _launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
            for zone, name in list(gce.instances):
                gce.boot(zone, name)
            for _ in range(300):
                if (await _fresh(node_id)).status != "starting":
                    break
                await asyncio.sleep(0.02)
    row = await _fresh(node_id)
    assert row.status == "failed"


@pytest.mark.asyncio
async def test_a_vm_first_seen_ready_after_its_deadline_is_not_made_available(session, comp_bio_user):
    from datetime import datetime, timedelta, timezone

    from app.platform.work_node_inventory import InstanceObservation, binding_of
    from app.services import work_node_lifecycle

    ec2 = FakeEc2()
    node = await _running_ec2_node(session, comp_bio_user, ec2)
    node.status = "starting"
    await session.commit()
    adapter = AsyncMock()
    adapter.observe_instance = AsyncMock(
        return_value=InstanceObservation(
            state="running", identity_matches=True, external_address="34.0.0.9", native_type="m5.xlarge"
        )
    )
    adapter.readiness_failure = AsyncMock(return_value=("unknown", "did not become ready"))
    from app.database import async_session_factory

    outcome = await work_node_lifecycle.observe_readiness(
        adapter,
        async_session_factory,
        node_id=node.id,
        org_id=node.organization_id,
        attempt_id="attempt-1",
        binding=binding_of(node),
        deadline=datetime.now(timezone.utc) - timedelta(seconds=1),
        ssh_username="u",
        allocation={"native_type": "m5.xlarge"},
        observer=None,  # this row records no observer
    )
    assert outcome != "running"
    assert (await _fresh(node.id)).status == "failed"


# -- Review round 2: one settlement, one binding, every readiness path verifies the image -----------


@pytest.mark.asyncio
async def test_a_stop_never_binds_a_listed_vm_without_its_launch_settled(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config
):
    from botocore.exceptions import ReadTimeoutError

    from app.platform.work_node_inventory import LaunchOutcome

    ec2 = FakeEc2(run_behaviors=[("lost", ReadTimeoutError(endpoint_url="https://ec2"))])
    async with _cloud(session, "aws", ec2) as adapter:
        with patch("app.services.work_node_lifecycle.runner_may_still_run", return_value=False):
            node_id = await _launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
            (iid,) = ec2.instances
            ec2.boot(iid, "34.0.0.7")  # listed and tagged for this session and attempt
            settle = AsyncMock(return_value=LaunchOutcome("unknown"))
            with patch.object(adapter, "launch_facts", launch_facts_mock(side_effect=settle)):
                status = await _stop(comp_bio_user, node_id)
    assert status == "stop_failed"
    assert settle.await_count == 1
    assert not [c for c in ec2.calls if c[0] == "terminate_instances"]
    assert (await _fresh(node_id)).gce_instance_name is None


@pytest.mark.asyncio
async def test_a_resumed_readiness_still_refuses_a_vm_booted_from_another_image(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config
):
    ec2 = FakeEc2()
    async with _cloud(session, "aws", ec2):
        node_id = await _launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        for task in await _readiness_tasks():
            task.cancel()  # the process observing it died
            with contextlib.suppress(asyncio.CancelledError):
                await task  # and is gone (its read's shielded cleanup included) before anything resumes
        (iid,) = ec2.instances
        ec2.instances[iid]["ImageId"] = "ami-0substituted"
        ec2.boot(iid, "34.0.0.8")
        with patch("app.services.work_node_lifecycle.runner_may_still_run", return_value=False):
            await _tick()
        for task in await _readiness_tasks():
            await asyncio.wait_for(task, 5)
    row = await _fresh(node_id)
    assert (row.status, row.access_url) == ("failed", None)


async def _starting_row(session, user, journal: dict, *, attempt: str = "attempt-1") -> int:
    node = ComputeSession(
        user_id=user.id,
        organization_id=user.organization_id,
        session_type="ssh",
        resource_profile="custom",
        machine_type="n2-standard-4",
        cpu_cores=4,
        memory_gb=16,
        status="starting",
        launch_attempt_id=attempt,
        provider_metadata={"launch_journal": journal},
    )
    session.add(reserve(node))
    await session.commit()
    return node.id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "requests",
    [
        [],
        [
            {
                "key": "r1",
                "state": "refused",
                "zone": "us-west-1a",
                "reason": "capacity",
                "answered_at": "2026-12-24T00:00:00+00:00",
            }
        ],
    ],
    ids=["reserved_never_sent", "finally_refused"],
)
async def test_an_interrupted_launch_with_nothing_outstanding_is_settled_not_left_starting(
    session, comp_bio_user, requests
):
    from datetime import datetime, timedelta, timezone

    from app.database import async_session_factory
    from app.services import work_node_lifecycle

    reserved = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    node_id = await _starting_row(
        session,
        comp_bio_user,
        {"version": 2, "requests": requests, "runner": {"process": "gone"}, "reserved_at": reserved},
    )
    adapter = MagicMock()
    adapter.launch_facts = launch_facts_mock()
    with patch.object(work_node_lifecycle, "runner_may_still_run", return_value=False):
        await work_node_lifecycle.advance_launches(adapter, async_session_factory)
    row = await _fresh(node_id)
    assert row.status == "failed"
    assert adapter.launch_facts.await_count == 0  # nothing was sent that could have made a VM


@pytest.mark.asyncio
async def test_two_workers_never_claim_the_same_discovery_round(session, comp_bio_user):
    from datetime import datetime, timezone

    from app.database import async_session_factory
    from app.platform.work_node_inventory import LaunchOutcome
    from app.platform.work_node_journal import read_journal
    from app.services import work_node_lifecycle

    node_id = await _starting_row(
        session,
        comp_bio_user,
        {
            "version": 2,
            "requests": [
                {
                    "key": "r1",
                    "state": "requested",
                    "zone": "us-west-1a",
                    "sent_at": datetime.now(timezone.utc).isoformat(),
                }
            ],
            "runner": {"process": "gone"},
            "reserved_at": datetime.now(timezone.utc).isoformat(),
        },
    )
    node = await _fresh(node_id)
    journal = read_journal(node.provider_metadata)
    gate = asyncio.Event()

    async def slow_settle(*a, **kw):
        await gate.wait()
        return LaunchOutcome("unknown")

    adapter = MagicMock()
    adapter.launch_facts = launch_facts_mock(side_effect=slow_settle)
    now = datetime.now(timezone.utc)
    with patch.object(work_node_lifecycle, "runner_may_still_run", return_value=False):
        rounds = [
            asyncio.create_task(
                work_node_lifecycle._discovery_round(adapter, async_session_factory, node, journal, now)
            )
            for _ in range(2)
        ]
        await asyncio.sleep(0.5)
        gate.set()
        await asyncio.gather(*rounds)
    assert adapter.launch_facts.await_count == 1
    stored = read_journal((await _fresh(node_id)).provider_metadata)
    assert stored.discovery.rounds == 1


@pytest.mark.asyncio
async def test_a_binding_never_replaces_a_recorded_immutable_id(session, comp_bio_user):
    from app.database import async_session_factory
    from app.services import work_node_records as records

    node_id = await _starting_row(session, comp_bio_user, {"version": 2, "requests": []})
    await session.execute(
        text("UPDATE compute_sessions SET provider_instance_id = 'i-1' WHERE id = :id"), {"id": node_id}
    )
    await session.commit()
    bound = await records.bind_instance(
        async_session_factory,
        node_id=node_id,
        org_id=comp_bio_user.organization_id,
        attempt_id="attempt-1",
        instance_name="i-2",
        zone="us-west-1a",
        location="us-west-1",
        provider_instance_id="i-2",
    )
    row = await _fresh(node_id)
    assert not bound
    assert (row.provider_instance_id, row.gce_instance_name) == ("i-1", None)


@pytest.mark.asyncio
async def test_a_bound_launch_with_no_recorded_observer_is_resumed_and_claimed_once(session, comp_bio_user):
    """Review round 3: a restart between the binding and the readiness handoff never strands the launch."""
    from datetime import datetime, timedelta, timezone

    from app.database import async_session_factory
    from app.services import work_node_lifecycle

    reserved = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    node_id = await _starting_row(
        session, comp_bio_user, {"version": 2, "requests": [], "runner": {"process": "gone"}, "reserved_at": reserved}
    )
    await session.execute(
        text("UPDATE compute_sessions SET gce_instance_name = 'i-1', provider_instance_id = 'i-1' WHERE id = :id"),
        {"id": node_id},
    )
    await session.commit()
    started = []

    def start(*a, **kw):
        work_node_lifecycle._OBSERVING.add(kw["node_id"])  # what the real start does before its task runs
        started.append(kw)

    with patch.object(work_node_lifecycle, "start_readiness", side_effect=start):
        await asyncio.gather(
            work_node_lifecycle.advance_launches(MagicMock(), async_session_factory),
            work_node_lifecycle.advance_launches(MagicMock(), async_session_factory),
        )
    assert len(started) == 1


@pytest.mark.asyncio
async def test_a_binding_recorded_without_its_immutable_id_is_completed_from_settlement(session, comp_bio_user):
    """Review round 3: a GCE insert whose VM could not be read afterwards is bound by name only; the ID is
    filled from correlated settlement before readiness observes anything."""
    from datetime import datetime, timezone

    from app.database import async_session_factory
    from app.platform.work_node_inventory import LaunchOutcome, ManagedInstance
    from app.services import work_node_lifecycle

    now = datetime.now(timezone.utc).isoformat()
    node_id = await _starting_row(
        session,
        comp_bio_user,
        {
            "version": 2,
            "requests": [{"key": "us-central1-b", "state": "created", "zone": "us-central1-b", "sent_at": now}],
            "runner": {"process": "gone"},
            "reserved_at": now,
        },
    )
    await session.execute(
        text(
            "UPDATE compute_sessions SET gce_instance_name = 'bioaf-worknode-x', gce_zone = 'us-central1-b' WHERE id = :id"
        ),
        {"id": node_id},
    )
    await session.commit()
    adapter = MagicMock()
    # The settled VM, observed through the one identity judgment (this launch's, verified).
    adapter.observe_instance = AsyncMock(
        return_value=__import__("app.platform.work_node_inventory", fromlist=["x"]).InstanceObservation(
            state="running", identity_matches=True
        )
    )
    adapter.launch_facts = launch_facts_mock(
        LaunchOutcome(
            "created",
            ManagedInstance(
                name="bioaf-worknode-x",
                session_id=str(node_id),
                zone="us-central1-b",
                provider_instance_id="77",
                launch_attempt_id="attempt-1",
            ),
        )
    )
    started = []
    with (
        patch.object(work_node_lifecycle, "runner_may_still_run", return_value=False),
        patch.object(work_node_lifecycle, "start_readiness", side_effect=lambda *a, **kw: started.append(kw)),
    ):
        await work_node_lifecycle.advance_launches(adapter, async_session_factory)
    assert (await _fresh(node_id)).provider_instance_id == "77"
    assert len(started) == 1 and started[0]["binding"]["provider_instance_id"] == "77"


@pytest.mark.asyncio
async def test_a_partial_binding_that_cannot_be_completed_fails_at_its_readiness_window(session, comp_bio_user):
    """Review round 4: never `starting` forever; the same window and outcome as an unresolved launch."""
    from datetime import datetime, timedelta, timezone

    from app.database import async_session_factory
    from app.platform.work_node_inventory import LaunchOutcome
    from app.services import work_node_lifecycle

    old = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    node_id = await _starting_row(
        session,
        comp_bio_user,
        {
            "version": 2,
            "requests": [{"key": "us-central1-b", "state": "created", "zone": "us-central1-b", "sent_at": old}],
            "runner": {"process": "gone"},
            "reserved_at": old,
        },
    )
    await session.execute(
        text(
            "UPDATE compute_sessions SET gce_instance_name = 'bioaf-worknode-x', gce_zone = 'us-central1-b' WHERE id = :id"
        ),
        {"id": node_id},
    )
    await session.commit()
    adapter = MagicMock()
    adapter.launch_facts = launch_facts_mock(LaunchOutcome("unknown"))
    with patch.object(work_node_lifecycle, "runner_may_still_run", return_value=False):
        await work_node_lifecycle.advance_launches(adapter, async_session_factory)
    row = await _fresh(node_id)
    assert (row.status, row.failure_reason) == ("failed", "unknown")


@pytest.mark.asyncio
async def test_a_failed_partial_launch_still_has_its_binding_completed_within_bounded_discovery(session, comp_bio_user):
    """Review round 5: late matching evidence after the readiness window is still requested and recorded."""
    from datetime import datetime, timedelta, timezone

    from app.database import async_session_factory
    from app.platform.work_node_inventory import LaunchOutcome, ManagedInstance
    from app.services import work_node_lifecycle

    now = datetime.now(timezone.utc)
    node_id = await _starting_row(
        session,
        comp_bio_user,
        {
            "version": 2,
            "requests": [
                {"key": "us-central1-b", "state": "created", "zone": "us-central1-b", "sent_at": now.isoformat()}
            ],
            "runner": {"process": "gone"},
            "reserved_at": (now - timedelta(minutes=10)).isoformat(),
        },
    )
    await session.execute(
        text(
            "UPDATE compute_sessions SET status = 'failed', gce_instance_name = 'bioaf-worknode-x', "
            "gce_zone = 'us-central1-b' WHERE id = :id"
        ),
        {"id": node_id},
    )
    await session.commit()
    adapter = MagicMock()
    # The settled VM, observed through the one identity judgment (this launch's, verified).
    adapter.observe_instance = AsyncMock(
        return_value=__import__("app.platform.work_node_inventory", fromlist=["x"]).InstanceObservation(
            state="running", identity_matches=True
        )
    )
    adapter.launch_facts = launch_facts_mock(
        LaunchOutcome(
            "created",
            ManagedInstance(
                name="bioaf-worknode-x",
                session_id=str(node_id),
                zone="us-central1-b",
                provider_instance_id="77",
                launch_attempt_id="attempt-1",
            ),
        )
    )
    with patch.object(work_node_lifecycle, "runner_may_still_run", return_value=False):
        await work_node_lifecycle.advance_launches(adapter, async_session_factory)
        await work_node_lifecycle.advance_launches(adapter, async_session_factory)  # same minute: no second read
    row = await _fresh(node_id)
    assert (row.status, row.provider_instance_id) == ("failed", "77")
    assert adapter.launch_facts.await_count == 1


@pytest.mark.asyncio
async def test_a_created_answer_without_an_immutable_id_records_none_and_is_recovered(session, comp_bio_user):
    """Review round 6: the VM name never stands in for a missing ID, so the correct VM is still recognized."""
    from app.database import async_session_factory
    from app.platform.work_node_inventory import ManagedInstance, RequestOutcome
    from app.platform.work_node_journal import LaunchRequest, read_journal
    from app.services import work_node_lifecycle, work_node_records

    node_id = await _starting_row(session, comp_bio_user, {"version": 2, "requests": []})
    entry = LaunchRequest(key="us-central1-b", state="requested", zone="us-central1-b")
    await work_node_records.open_request(
        async_session_factory,
        node_id=node_id,
        org_id=comp_bio_user.organization_id,
        attempt_id="attempt-1",
        entry=entry,
    )
    vm = ManagedInstance(name="bioaf-worknode-x", session_id=str(node_id), zone="us-central1-b")  # ID unread
    await work_node_lifecycle._record_answer(
        async_session_factory,
        node_id,
        comp_bio_user.organization_id,
        "attempt-1",
        entry,
        RequestOutcome("created", instance=vm),
    )
    (request,) = read_journal((await _fresh(node_id)).provider_metadata).requests
    assert (request.state, request.instance_id) == ("created", None)


@pytest.mark.asyncio
@pytest.mark.parametrize("own", [False, True], ids=["listed_by_name", "its_own_operation"])
async def test_a_gce_launch_settles_no_vm_only_from_its_own_failed_insert(session, comp_bio_user, own):
    """Through advance_launches: an unanswered request is settled "no VM" (and the launch failed) only from
    its own recorded insert operation. A failed insert of the same name found by listing, dated after the
    send, may be another request's: the launch stays unresolved and nothing is concluded."""
    from datetime import datetime, timedelta, timezone

    from app.adapters.work_nodes.gce import GCEWorkNodeProvider
    from app.database import async_session_factory
    from app.services import work_node_lifecycle

    gce = FakeGce()
    sent = datetime.now(timezone.utc) - timedelta(minutes=1)  # inside its readiness window
    zone = "us-central1-b"
    request = {"key": zone, "zone": zone, "location": "proj", "state": "requested", "sent_at": sent.isoformat()}
    node_id = await _starting_row(
        session,
        comp_bio_user,
        {
            "version": 2,
            "requests": [request],
            "runner": {"process": "gone"},
            "reserved_at": sent.isoformat(),
            "target": {"provider": "gce", "location": "proj", "region": "us-central1", "placements": [{"zone": zone}]},
        },
    )
    name = f"bioaf-worknode-{node_id}"
    gce.operations.append(
        {
            "zone": zone,
            "name": name,
            "status": "DONE",
            "error": "ZONE_RESOURCE_POOL_EXHAUSTED",
            "insert_time": (sent + timedelta(seconds=5)).isoformat(),
        }
    )
    if own:
        async with async_session_factory() as db:
            await db.execute(
                text(
                    "UPDATE compute_sessions SET provider_metadata = jsonb_set(provider_metadata, "
                    "'{launch_journal,requests,0,operation}', to_jsonb(CAST(:op AS text))) WHERE id = :id"
                ),
                {"op": f"operation-{zone}-{name}", "id": node_id},
            )
            await db.commit()
    provider = build_mode_adapter(GCEWorkNodeProvider, mode=ComputeMode.KUBERNETES)
    provider._gcp_config = {"gcp_project_id": "proj"}
    with contextlib.ExitStack() as stack:
        for p in patch_gce(gce, provider):
            stack.enter_context(p)
        stack.enter_context(patch.object(work_node_lifecycle, "runner_may_still_run", return_value=False))
        await work_node_lifecycle.advance_launches(provider, async_session_factory)
    row = await _fresh(node_id)
    if own:
        assert row.status == "failed"
    else:
        assert row.status == "starting", (row.failure_reason, row.provider_metadata)  # unresolved


async def _unbound_launch(session, user):
    from datetime import datetime, timezone

    from app.platform.work_node_journal import read_journal

    node_id = await _starting_row(
        session,
        user,
        {
            "version": 2,
            "requests": [
                {
                    "key": "r1",
                    "state": "requested",
                    "zone": "us-west-1a",
                    "sent_at": datetime.now(timezone.utc).isoformat(),
                }
            ],
            "runner": {"process": "gone"},
            "reserved_at": datetime.now(timezone.utc).isoformat(),
        },
    )
    node = await _fresh(node_id)
    return node_id, node, read_journal(node.provider_metadata)


@pytest.mark.asyncio
async def test_a_later_round_never_starts_while_an_earlier_rounds_read_is_in_flight(session, comp_bio_user):
    """Review round 7: rounds are a minute apart, but a slow read outlasts that. The next round (another
    worker, a minute later) is never claimed while the earlier one's read is still in flight."""
    from datetime import timedelta

    from app.database import async_session_factory
    from app.platform.work_node_inventory import LaunchOutcome
    from app.platform.work_node_journal import read_journal
    from app.services import work_node_lifecycle

    node_id, node, journal = await _unbound_launch(session, comp_bio_user)
    gate = asyncio.Event()

    async def slow_settle(*a, **kw):
        await gate.wait()
        return LaunchOutcome("unknown")

    adapter = MagicMock()
    adapter.launch_facts = launch_facts_mock(side_effect=slow_settle)
    now = work_node_lifecycle._now()
    with patch.object(work_node_lifecycle, "runner_may_still_run", return_value=False):
        first = asyncio.create_task(
            work_node_lifecycle._discovery_round(adapter, async_session_factory, node, journal, now)
        )
        await asyncio.sleep(0.3)
        later = now + work_node_lifecycle.DISCOVERY_INTERVAL + timedelta(seconds=5)
        current = read_journal((await _fresh(node_id)).provider_metadata)
        await work_node_lifecycle._discovery_round(
            adapter, async_session_factory, await _fresh(node_id), current, later
        )
        assert adapter.launch_facts.await_count == 1  # never a second read while the first is in flight
        gate.set()
        await first
    stored = read_journal((await _fresh(node_id)).provider_metadata)
    assert stored.discovery.rounds == 1
    assert "settlement_read" not in ((await _fresh(node_id)).provider_metadata or {})  # cleared when it finished


@pytest.mark.asyncio
async def test_a_discovery_read_is_bounded_and_its_round_released(session, comp_bio_user):
    from app.database import async_session_factory
    from app.services import work_node_lifecycle

    node_id, node, journal = await _unbound_launch(session, comp_bio_user)

    async def never(*a, **kw):
        await asyncio.sleep(30)

    adapter = MagicMock()
    adapter.launch_facts = launch_facts_mock(side_effect=never)
    with (
        patch.object(work_node_lifecycle, "runner_may_still_run", return_value=False),
        patch.object(work_node_lifecycle, "SETTLE_READ_TIMEOUT", 0.2),
    ):
        await asyncio.wait_for(
            work_node_lifecycle._discovery_round(
                adapter, async_session_factory, node, journal, work_node_lifecycle._now()
            ),
            timeout=5,
        )
    row = await _fresh(node_id)
    assert "settlement_read" not in (row.provider_metadata or {}) and row.status == "starting"


@pytest.mark.asyncio
async def test_the_heartbeat_reports_without_waiting_for_launch_discovery(session):
    """Review round 7: launch advancement runs as owned background work; a slow provider read never holds up
    the heartbeat pass, and a pass still running is never started twice."""
    from app.services import work_node_lifecycle
    from app.services.work_node_service import WorkNodeService

    gate = asyncio.Event()
    calls = []

    async def slow(*a, **kw):
        calls.append(1)
        await gate.wait()

    with (
        patch.object(work_node_lifecycle, "advance_launches", side_effect=slow),
        patch("app.services.work_node_service.get_work_node_adapter", return_value=MagicMock()),
    ):
        await asyncio.wait_for(WorkNodeService.check_heartbeat_timeouts(session), timeout=5)
        await asyncio.wait_for(WorkNodeService.check_heartbeat_timeouts(session), timeout=5)
        await asyncio.sleep(0.1)
        assert calls == [1]  # the second pass found the first still running
        gate.set()
        await WorkNodeService.drain_background_stops()


@pytest.mark.asyncio
@pytest.mark.parametrize("ready", [True, False], ids=["running", "failed"])
async def test_a_readiness_result_never_applies_to_a_binding_recorded_after_it_started(session, comp_bio_user, ready):
    """Review round 7: readiness observed one binding; the row was rebound meanwhile (another VM, the same
    attempt). Its result, ready or failed, is never recorded over the new binding, and no access published."""
    from datetime import timedelta

    from app.database import async_session_factory
    from app.platform.work_node_inventory import InstanceObservation
    from app.services import work_node_lifecycle

    node_id = await _starting_row(session, comp_bio_user, {"version": 2, "requests": []})
    await session.execute(
        text(
            "UPDATE compute_sessions SET gce_instance_name = 'vm-old', gce_zone = 'z', provider_instance_id = 'i-old' "
            "WHERE id = :id"
        ),
        {"id": node_id},
    )
    await session.commit()
    binding = {"instance_name": "vm-old", "zone": "z", "provider_instance_id": "i-old"}

    async def observe(_binding, **_kw):
        async with async_session_factory() as db:  # rebound while this read was answered
            await db.execute(
                text(
                    "UPDATE compute_sessions SET gce_instance_name = 'vm-new', provider_instance_id = 'i-new' WHERE id = :id"
                ),
                {"id": node_id},
            )
            await db.commit()
        if ready:
            return InstanceObservation(state="running", identity_matches=True, external_address="34.0.0.1")
        return InstanceObservation(state="terminated", identity_matches=True)

    adapter = MagicMock()
    adapter.observe_instance = AsyncMock(side_effect=observe)
    adapter.readiness_failure = AsyncMock(return_value=("unknown", "stopped"))
    result = await work_node_lifecycle.observe_readiness(
        adapter,
        async_session_factory,
        node_id=node_id,
        org_id=comp_bio_user.organization_id,
        attempt_id="attempt-1",
        binding=binding,
        deadline=work_node_lifecycle._now() + timedelta(minutes=5),
        ssh_username="u",
        allocation=None,
        observer=None,  # this row records no observer
    )
    row = await _fresh(node_id)
    assert result == "superseded"
    assert (row.status, row.access_url) == ("starting", None)


@pytest.mark.asyncio
@pytest.mark.parametrize("owner", ["111122223333", "999999999999"], ids=["this_account", "another_account"])
async def test_a_settled_ec2_instance_is_bound_only_when_the_identity_owner_accepts_it(session, comp_bio_user, owner):
    """Round 8 item 5: settlement found the instance by this launch's client token; it is bound only when the
    same identity judgment every caller uses accepts it (here: the reservation's account)."""
    from datetime import datetime, timezone

    from app.database import async_session_factory
    from app.services import work_node_lifecycle

    ec2 = FakeEc2(owner_id=owner, account=owner)  # the reservation owner DescribeInstances reports
    now = datetime.now(timezone.utc).isoformat()
    node_id = await _starting_row(
        session,
        comp_bio_user,
        {
            "version": 2,
            "runner": {"process": "gone"},
            "reserved_at": now,
            "target": {
                "provider": "ec2",
                "location": "111122223333",
                "region": "us-west-1",
                "placements": [{"zone": "us-west-1a", "subnet_id": "subnet-a"}],
            },
            "requests": [
                {
                    "key": "subnet-a",
                    "state": "requested",
                    "zone": "us-west-1a",
                    "subnet": "subnet-a",
                    "idempotency": "attempt-1-0",
                    "region": "us-west-1",
                    "sent_at": now,
                }
            ],
        },
    )
    inst = ec2._make(
        {
            "TagSpecifications": [
                {
                    "ResourceType": "instance",
                    "Tags": [
                        {"Key": "bioaf-session", "Value": str(node_id)},
                        {"Key": "bioaf-launch", "Value": "attempt-1"},
                        {"Key": "bioaf-user", "Value": str(comp_bio_user.id)},
                        {"Key": "bioaf-managed", "Value": "true"},
                        {"Key": "bioaf:installation", "Value": "111122223333-us-west-1"},
                    ],
                }
            ],
            "InstanceType": "m5.xlarge",
        },
        "attempt-1-0",
        "subnet-a",
    )
    ec2.boot(inst["InstanceId"])
    provider = build_mode_adapter(Ec2WorkNodeProvider, mode=ComputeMode.KUBERNETES)
    provider._aws_config = {"aws_region": "us-west-1", "aws_account_id": "111122223333"}
    with (
        patch.object(provider, "_client", return_value=ec2),
        patch.object(work_node_lifecycle, "runner_may_still_run", return_value=False),
        patch.object(work_node_lifecycle, "start_readiness"),
    ):
        await work_node_lifecycle.advance_launches(provider, async_session_factory)
    row = await _fresh(node_id)
    if owner == "111122223333":
        assert row.provider_instance_id == inst["InstanceId"]  # the positive control
    else:
        assert row.provider_instance_id is None and row.gce_instance_name is None


@pytest.mark.asyncio
async def test_a_readiness_result_never_applies_after_the_recorded_project_changed(session, comp_bio_user):
    """Round 8 item 12: the write guards the whole expected target, not only name, zone and ID."""
    from datetime import timedelta

    from app.database import async_session_factory
    from app.platform.work_node_inventory import InstanceObservation, binding_of
    from app.services import work_node_lifecycle

    node_id = await _starting_row(
        session,
        comp_bio_user,
        {
            "version": 2,
            "requests": [{"key": "z", "state": "created", "zone": "z", "instance_id": "i-1"}],
            "target": {"provider": "gce", "location": "p1"},
        },
    )
    await session.execute(
        text(
            "UPDATE compute_sessions SET gce_instance_name = 'vm', gce_zone = 'z', provider_instance_id = 'i-1', "
            "gce_project_id = 'p1' WHERE id = :id"
        ),
        {"id": node_id},
    )
    await session.commit()
    binding = binding_of(await _fresh(node_id))

    async def observe(_b, **_kw):
        async with async_session_factory() as db:
            await db.execute(text("UPDATE compute_sessions SET gce_project_id = 'p2' WHERE id = :id"), {"id": node_id})
            await db.commit()
        return InstanceObservation(state="running", identity_matches=True, external_address="34.0.0.1")

    adapter = MagicMock()
    adapter.observe_instance = AsyncMock(side_effect=observe)
    result = await work_node_lifecycle.observe_readiness(
        adapter,
        async_session_factory,
        node_id=node_id,
        org_id=comp_bio_user.organization_id,
        attempt_id="attempt-1",
        binding=binding,
        deadline=work_node_lifecycle._now() + timedelta(minutes=5),
        ssh_username="u",
        allocation=None,
        observer=None,  # this row records no observer
    )
    row = await _fresh(node_id)
    assert result == "superseded" and (row.status, row.access_url) == ("starting", None)


@pytest.mark.asyncio
async def test_two_workers_resuming_a_partial_binding_read_the_provider_once(session, comp_bio_user):
    """Round 8 item 11: a `starting` row bound by name only is completed in the launch's discovery rounds;
    two workers never settle it with two simultaneous reads."""
    from datetime import datetime, timezone

    from app.database import async_session_factory
    from app.platform.work_node_inventory import LaunchOutcome
    from app.services import work_node_lifecycle

    now = datetime.now(timezone.utc).isoformat()
    node_id = await _starting_row(
        session,
        comp_bio_user,
        {
            "version": 2,
            "runner": {"process": "gone"},
            "reserved_at": now,
            "requests": [{"key": "us-central1-b", "state": "created", "zone": "us-central1-b", "sent_at": now}],
        },
    )
    await session.execute(
        text(
            "UPDATE compute_sessions SET gce_instance_name = 'bioaf-worknode-x', gce_zone = 'us-central1-b' WHERE id = :id"
        ),
        {"id": node_id},
    )
    await session.commit()
    gate = asyncio.Event()

    async def slow(*a, **kw):
        await gate.wait()
        return LaunchOutcome("unknown")

    adapter = MagicMock()
    adapter.launch_facts = launch_facts_mock(side_effect=slow)
    with patch.object(work_node_lifecycle, "runner_may_still_run", return_value=False):
        passes = [
            asyncio.create_task(work_node_lifecycle.advance_launches(adapter, async_session_factory)) for _ in range(2)
        ]
        await asyncio.sleep(0.5)
        gate.set()
        await asyncio.gather(*passes)
    assert adapter.launch_facts.await_count == 1


# -- Round 9: production configurations end to end (launch, readiness, Stop with a real save) -------------


@pytest.mark.asyncio
@pytest.mark.parametrize("config", ["gcp", "aws", "aws-private-sync", "aws-legacy-subnet"])
async def test_a_work_node_launches_becomes_ready_and_stops_in_each_production_configuration(
    session,
    comp_bio_user,
    seed_environment,
    seed_project,
    seed_session_credentials,
    seed_platform_config,
    tmp_path,
    config,
):
    """Round 9 items 1-3: the real service, lifecycle and adapter, against doubles that accept only what the
    real SDKs accept: a launch becomes `running` with its SSH address, and Stop saves, deletes and records
    the release, in every deployment shape bioAF installs."""
    cloud = "gcp" if config == "gcp" else "aws"
    gce, ec2 = FakeGce(), FakeEc2()
    fake: Any = gce if cloud == "gcp" else ec2
    route = {"route": "public"}
    if config == "aws-private-sync":
        route = {"route": "private-v1", "security_group": "sg-sync"}
    async with _cloud(session, cloud, fake) as adapter:
        if config == "aws-legacy-subnet":
            await _seed(session, aws_work_node_subnets="null")  # one subnet, from before candidate lists
        with patch("app.services.backend_sync_route.ensure_backend_sync_route", AsyncMock(return_value=route)):
            node_id = await _launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        if cloud == "aws":
            (iid,) = ec2.instances
            ec2.boot(iid, "34.0.0.7")
        else:
            ((zone, name),) = gce.instances
            gce.boot(zone, name, "34.0.0.7")
        # Round 14 item 5: the launch itself binds its VM and starts readiness, in every configuration (the
        # legacy single-subnet deployment records no zone on its request); no recovery pass runs first.
        bound = await _fresh(node_id)
        assert bound.gce_instance_name and bound.provider_instance_id, config
        for task in await _readiness_tasks():
            await asyncio.wait_for(task, 10)
        row = await _fresh(node_id)
        assert row.status == "running", (row.status, row.failure_reason, row.failure_message)
        assert row.access_url and row.access_url.endswith("@34.0.0.7:22")
        with _local_node(tmp_path, tmp_path / "objects") as local:
            (local.root / "results.csv").write_bytes(b"a,b\n")
            await _seed(session, working_bucket_name="bioaf-working")
            with patch.object(adapter, "output_sync_command", side_effect=local.sync):
                status = await _stop(comp_bio_user, node_id)
    row = await _fresh(node_id)
    assert (status, row.stop_failure) == ("stopped", None)
    assert (row.provider_metadata or {})["stop"]["gone"]["instance_id"] == row.provider_instance_id
    deletes = [c for c in fake.calls if c[0] in ("terminate_instances", "delete")]
    assert len(deletes) == 1


@pytest.mark.asyncio
async def test_a_readiness_result_never_applies_after_the_recorded_requests_changed(session, comp_bio_user):
    """Round 9 item 8: the readiness write is guarded by the complete binding, request evidence included."""
    from datetime import timedelta

    from app.database import async_session_factory
    from app.platform.work_node_inventory import InstanceObservation, binding_of
    from app.services import work_node_lifecycle

    journal = {"version": 2, "requests": [{"key": "z", "state": "created", "zone": "z", "instance_id": "i-1"}]}
    node_id = await _starting_row(session, comp_bio_user, journal)
    await session.execute(
        text(
            "UPDATE compute_sessions SET gce_instance_name = 'vm', gce_zone = 'z', provider_instance_id = 'i-1' WHERE id = :id"
        ),
        {"id": node_id},
    )
    await session.commit()
    binding = binding_of(await _fresh(node_id))

    async def observe(_b, **_kw):
        async with async_session_factory() as db:
            await db.execute(
                text(
                    "UPDATE compute_sessions SET provider_metadata = jsonb_set(provider_metadata, "
                    "'{launch_journal,requests,0,instance_id}', '\"i-2\"') WHERE id = :id"
                ),
                {"id": node_id},
            )
            await db.commit()
        return InstanceObservation(state="running", identity_matches=True, external_address="34.0.0.1")

    adapter = MagicMock()
    adapter.observe_instance = AsyncMock(side_effect=observe)
    result = await work_node_lifecycle.observe_readiness(
        adapter,
        async_session_factory,
        node_id=node_id,
        org_id=comp_bio_user.organization_id,
        attempt_id="attempt-1",
        binding=binding,
        deadline=work_node_lifecycle._now() + timedelta(minutes=5),
        ssh_username="u",
        allocation=None,
        observer=None,  # this row records no observer
    )
    row = await _fresh(node_id)
    assert result == "superseded" and (row.status, row.access_url) == ("starting", None)


# -- Round 10: one launch never sends two requests that could each make a VM ----------------------------


async def _captured_placement(session, cloud, fake, user, seed_environment, seed_project):
    """Launch once (through the real service and adapter) and capture the placement it ran."""
    from app.services import work_node_lifecycle

    captured: dict = {}
    real = work_node_lifecycle.place

    async def capture(adapter, session_factory, **kw):
        captured.update(adapter=adapter, session_factory=session_factory, **kw)
        return await real(adapter, session_factory, **kw)

    with patch.object(work_node_lifecycle, "place", side_effect=capture):
        node_id = await _launch(user, seed_environment["ready_version"].id, seed_project.id)
    return node_id, captured


def _sends(cloud, fake):
    return [c for c in fake.calls if c[0] == ("run_instances" if cloud == "aws" else "insert")]


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
async def test_placement_reentered_after_a_lost_reply_never_sends_another_request(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud
):
    """Round 10 item 1: the first request made a VM but its reply was lost (the journal keeps `requested`).
    Placement entered again for the same launch, even with other zones still offered, sends nothing."""
    from botocore.exceptions import ReadTimeoutError
    from google.api_core.exceptions import DeadlineExceeded

    from app.services import work_node_lifecycle

    if cloud == "aws":
        fake: Any = FakeEc2(run_behaviors=[("lost", ReadTimeoutError(endpoint_url="https://ec2"))])
    else:
        fake = FakeGce(zone_behaviors={"us-central1-b": ("made", DeadlineExceeded("no answer"))})
    async with _cloud(session, cloud, fake):
        node_id, placement = await _captured_placement(
            session, cloud, fake, comp_bio_user, seed_environment, seed_project
        )
        assert len(_sends(cloud, fake)) == 1
        again = await work_node_lifecycle.place(**placement)
        both = await asyncio.gather(work_node_lifecycle.place(**placement), work_node_lifecycle.place(**placement))
    assert len(_sends(cloud, fake)) == 1
    assert again.sent == 0 and all(p.sent == 0 for p in both)
    assert len(fake.instances) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
async def test_two_concurrent_placements_of_one_launch_send_one_request(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud
):
    """Round 10 item 1: the send decision is made against the locked journal, so concurrent placements of
    the same launch (each with the same candidates) send one request between them."""
    from botocore.exceptions import ReadTimeoutError
    from google.api_core.exceptions import DeadlineExceeded

    from app.database import async_session_factory
    from app.services import work_node_lifecycle

    if cloud == "aws":
        fake: Any = FakeEc2(run_behaviors=[("lost", ReadTimeoutError(endpoint_url="https://ec2"))] * 3)
    else:
        fake = FakeGce(zone_behaviors={"us-central1-b": ("made", DeadlineExceeded("no answer"))})
    async with _cloud(session, cloud, fake):
        node_id, placement = await _captured_placement(
            session, cloud, fake, comp_bio_user, seed_environment, seed_project
        )
        # As if this launch had sent nothing yet: its requests and their count cleared, the cloud emptied.
        async with async_session_factory() as db:
            await db.execute(
                text(
                    "UPDATE compute_sessions SET provider_metadata = jsonb_set(jsonb_set(provider_metadata, "
                    "'{launch_journal,requests}', '[]'::jsonb), '{launch_journal,sent}', '0') WHERE id = :id"
                ),
                {"id": node_id},
            )
            await db.commit()
        fake.instances.clear()
        fake.calls.clear()
        await asyncio.gather(work_node_lifecycle.place(**placement), work_node_lifecycle.place(**placement))
    assert len(_sends(cloud, fake)) == 1


@pytest.mark.asyncio
async def test_one_malformed_journal_never_stops_the_heartbeat_from_advancing_other_launches(session, comp_bio_user):
    """Round 10 item 3: a malformed row is isolated; the launches after it are still advanced."""
    from datetime import datetime, timezone

    from app.database import async_session_factory
    from app.services import work_node_lifecycle

    now = datetime.now(timezone.utc).isoformat()
    await _starting_row(session, comp_bio_user, {"version": 2, "requests": [], "discovery": {"rounds": "many"}})
    good = await _starting_row(
        session,
        comp_bio_user,
        {
            "version": 2,
            "runner": {"process": "gone"},
            "reserved_at": now,
            "requests": [{"key": "z", "state": "requested", "zone": "z", "sent_at": now}],
        },
    )
    adapter = MagicMock()
    adapter.launch_facts = launch_facts_mock(
        __import__("app.platform.work_node_inventory", fromlist=["x"]).LaunchOutcome("unknown")
    )
    with patch.object(work_node_lifecycle, "runner_may_still_run", return_value=False):
        await work_node_lifecycle.advance_launches(adapter, async_session_factory)
    assert adapter.launch_facts.await_count == 1  # the good launch's discovery round ran
    assert (await _fresh(good)).status == "starting"


@pytest.mark.asyncio
async def test_a_settled_vm_is_never_bound_once_the_journal_recorded_another_immutable_id(session, comp_bio_user):
    """Round 10 item 2: settlement decided on the journal as read; a journal that records another immutable ID
    meanwhile is a different binding: nothing is bound, discovery does not end, readiness does not start."""
    from datetime import datetime, timezone

    from app.database import async_session_factory
    from app.platform.work_node_inventory import InstanceObservation, LaunchOutcome, ManagedInstance
    from app.platform.work_node_journal import read_journal
    from app.services import work_node_lifecycle

    now = datetime.now(timezone.utc).isoformat()
    node_id = await _starting_row(
        session,
        comp_bio_user,
        {
            "version": 2,
            "runner": {"process": "gone"},
            "reserved_at": now,
            "requests": [{"key": "us-central1-b", "state": "requested", "zone": "us-central1-b", "sent_at": now}],
        },
    )

    async def settle_while_rejournaled(*a, **kw):
        async with async_session_factory() as db:
            await db.execute(
                text(
                    "UPDATE compute_sessions SET provider_metadata = jsonb_set(provider_metadata, "
                    "'{launch_journal,requests,0,instance_id}', to_jsonb(CAST('999' AS text))) WHERE id = :id"
                ),
                {"id": node_id},
            )
            await db.commit()
        return LaunchOutcome(
            "created",
            ManagedInstance(
                name="bioaf-worknode-x",
                session_id=str(node_id),
                zone="us-central1-b",
                provider_instance_id="77",
                launch_attempt_id="attempt-1",
            ),
        )

    adapter = MagicMock()
    adapter.launch_facts = launch_facts_mock(side_effect=settle_while_rejournaled)
    adapter.observe_instance = AsyncMock(return_value=InstanceObservation(state="running", identity_matches=True))
    node = await _fresh(node_id)
    with (
        patch.object(work_node_lifecycle, "runner_may_still_run", return_value=False),
        patch.object(work_node_lifecycle, "start_readiness") as readiness,
    ):
        await work_node_lifecycle._discovery_round(
            adapter, async_session_factory, node, read_journal(node.provider_metadata), work_node_lifecycle._now()
        )
    row = await _fresh(node_id)
    assert row.gce_instance_name is None and row.provider_instance_id is None
    assert not read_journal(row.provider_metadata).discovery.ended
    readiness.assert_not_called()


@pytest.mark.asyncio
async def test_a_gce_launch_is_settled_in_its_recorded_project_after_the_configured_project_changed(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config
):
    """Round 10 item 4: discovery and its verification read the VM where the launch recorded it was sent, not
    the installation's current default project."""
    from google.api_core.exceptions import DeadlineExceeded

    from app.database import async_session_factory
    from app.services import work_node_lifecycle

    gce = FakeGce(zone_behaviors={"us-central1-b": ("made", DeadlineExceeded("no answer"))})
    async with _cloud(session, "gcp", gce) as adapter:
        node_id = await _launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        assert (await _fresh(node_id)).gce_instance_name is None  # the reply was lost
        await _seed(session, gcp_project_id="another-project")
        adapter._gcp_config = None  # the next read picks up the changed configuration
        with (
            patch.object(work_node_lifecycle, "runner_may_still_run", return_value=False),
            patch.object(work_node_lifecycle, "start_readiness"),
        ):
            await work_node_lifecycle.advance_launches(adapter, async_session_factory)
    row = await _fresh(node_id)
    ((_zone, name),) = gce.instances
    assert row.gce_instance_name == name and row.gce_project_id == "test-project"


@pytest.mark.asyncio
async def test_a_capacity_refusal_before_failover_never_shortens_the_alternates_readiness_window(
    session, comp_bio_user
):
    """Round 10 item 5: the first candidate was refused for capacity 310 seconds ago; the alternate was sent
    270 seconds ago and is found now. Its window runs from its own send: readiness starts, nothing fails."""
    from datetime import datetime, timedelta, timezone

    from app.database import async_session_factory
    from app.platform.work_node_inventory import InstanceObservation, LaunchOutcome, ManagedInstance
    from app.services import work_node_lifecycle

    now = datetime.now(timezone.utc)
    node_id = await _starting_row(
        session,
        comp_bio_user,
        {
            "version": 2,
            "runner": {"process": "gone"},
            "reserved_at": (now - timedelta(seconds=320)).isoformat(),
            "requests": [
                {
                    "key": "a",
                    "state": "refused",
                    "reason": "capacity",
                    "zone": "us-central1-a",
                    "sent_at": (now - timedelta(seconds=310)).isoformat(),
                    "answered_at": (now - timedelta(seconds=300)).isoformat(),
                },
                {
                    "key": "us-central1-b",
                    "state": "requested",
                    "zone": "us-central1-b",
                    "sent_at": (now - timedelta(seconds=270)).isoformat(),
                },
            ],
        },
    )
    adapter = MagicMock()
    adapter.launch_facts = launch_facts_mock(
        LaunchOutcome(
            "created",
            ManagedInstance(
                name="bioaf-worknode-x",
                session_id=str(node_id),
                zone="us-central1-b",
                provider_instance_id="77",
                launch_attempt_id="attempt-1",
            ),
        )
    )
    adapter.observe_instance = AsyncMock(return_value=InstanceObservation(state="running", identity_matches=True))
    started = []
    with (
        patch.object(work_node_lifecycle, "runner_may_still_run", return_value=False),
        patch.object(work_node_lifecycle, "start_readiness", side_effect=lambda *a, **kw: started.append(kw)),
    ):
        await work_node_lifecycle.advance_launches(adapter, async_session_factory)
    row = await _fresh(node_id)
    assert row.status == "starting" and row.provider_instance_id == "77"
    assert len(started) == 1
    assert started[0]["deadline"] > now  # about 30 seconds remain


# -- Round 10 item 6: Work Node inputs are staged only as their recorded version ---------------------------


async def _registered_input(session, user, store_uri: str, version: str, size: int = 5):
    """A ready File with a recorded version, as registration leaves it."""
    from app.models.file import File
    from app.models.file_verification import FileVerification

    f = File(
        organization_id=user.organization_id,
        filename="reads.fastq",
        storage_uri=store_uri,
        size_bytes=size,
        file_type="fastq",
        uploader_user_id=user.id,
        source_type="upload",
    )
    session.add(f)
    await session.flush()
    session.add(
        FileVerification(
            organization_id=user.organization_id,
            file_id=f.id,
            status="not_required",
            discovery_context={"resolved_identity": {"uri": store_uri, "version": version, "size_bytes": size}},
        )
    )
    await session.commit()
    return f


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
async def test_an_input_replaced_since_it_was_registered_refuses_the_launch(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud
):
    """Round 10 item 6: a File whose stored copy is not its recorded version is never staged into /data (the
    same decision download makes): the launch is refused and nothing is sent."""
    from app.adapters.models import ObjectIdentity
    from app.database import async_session_factory
    from app.exceptions import ValidationError
    from app.services.work_node_service import WorkNodeService

    fake: Any = FakeEc2() if cloud == "aws" else FakeGce()
    uri = "s3://bioaf-raw/reads.fastq" if cloud == "aws" else "gs://bioaf-raw/reads.fastq"
    recorded = "versionid:v1" if cloud == "aws" else "generation:1"
    f = await _registered_input(session, comp_bio_user, uri, recorded)
    storage = MagicMock(object_identity=AsyncMock(return_value=ObjectIdentity(uri=uri, size_bytes=5, version="x:2")))
    storage.is_current_version = AsyncMock(return_value=False)
    storage.pinned_identity = AsyncMock(side_effect=lambda identity: identity)
    storage.require_kept_versions = AsyncMock(return_value=None)
    async with _cloud(session, cloud, fake):
        with patch("app.adapters.registry.get_storage_adapter", return_value=storage):
            async with async_session_factory() as db:
                with pytest.raises(ValidationError):
                    await WorkNodeService.launch_work_node(
                        db,
                        user_id=comp_bio_user.id,
                        org_id=comp_bio_user.organization_id,
                        project_id=seed_project.id,
                        environment_version_id=seed_environment["ready_version"].id,
                        machine_type="n2-standard-4",
                        input_file_ids=[f.id],
                    )
    assert not [c for c in fake.calls if c[0] in ("run_instances", "insert")]


@pytest.mark.parametrize("cloud", ["aws", "gcp"])
def test_a_recorded_input_is_staged_by_an_exact_version_copy(cloud):
    """Round 10 item 6: the staging command copies exactly the recorded version through the storage BAL (it
    fails, never falls back, when that version is gone); a legacy input keeps the ordinary copy."""
    from app.adapters.storage.gcs import GcsStorageProvider
    from app.adapters.storage.s3 import S3StorageProvider
    from app.adapters.work_nodes.ec2 import EC2_STARTUP_TOOLING
    from app.adapters.work_nodes.gce import GCE_STARTUP_TOOLING
    from app.adapters.work_nodes.startup import render_startup_script

    tooling = EC2_STARTUP_TOOLING if cloud == "aws" else GCE_STARTUP_TOOLING
    store = (S3StorageProvider if cloud == "aws" else GcsStorageProvider)(mode=ComputeMode.KUBERNETES)
    uri = "s3://bioaf-raw/reads.fastq" if cloud == "aws" else "gs://bioaf-raw/reads.fastq"
    version = "versionid:v1" if cloud == "aws" else "generation:7"
    spec = {
        "session_id": 1,
        "session_credentials": {"username": "u", "password_hash": "x"},
        "input_files": [
            {"file_id": 1, "gcs_uri": uri, "relative_path": "reads.fastq", "version": version},
            {"file_id": 2, "gcs_uri": uri + ".legacy", "relative_path": "old.fastq"},
        ],
    }
    script = render_startup_script(spec, tooling)
    assert store.cli_copy_in_version_call(uri, "/data/reads.fastq", version) in script
    setup = store.cli_copy_in_version_setup()
    assert not setup or script.count(setup) == 1
    assert tooling.copy_in(uri + ".legacy", "/data/old.fastq") in script


def _staging_section(script: str) -> str:
    start = script.index("# 4. Copy input files from")
    end = script.index("# 5. Create output and scratch directories")
    return script[start:end]


@pytest.mark.parametrize("cloud", ["aws", "gcp"])
def test_rendered_staging_copies_the_recorded_version_and_leaves_it_to_the_scientist(cloud, tmp_path):
    """Round 11 item 3: the rendered staging commands, executed (the storage CLIs stubbed at the network
    boundary), copy the recorded version and leave each input owned by the scientist."""
    import getpass
    import os
    import stat
    import subprocess

    from app.adapters.work_nodes.ec2 import EC2_STARTUP_TOOLING
    from app.adapters.work_nodes.gce import GCE_STARTUP_TOOLING
    from app.adapters.work_nodes.startup import render_startup_script

    me = getpass.getuser()
    tooling = EC2_STARTUP_TOOLING if cloud == "aws" else GCE_STARTUP_TOOLING
    uri = "s3://bioaf-raw/runs/reads.fastq" if cloud == "aws" else "gs://bioaf-raw/runs/reads.fastq"
    version = "versionid:v1" if cloud == "aws" else "generation:7"
    spec = {
        "session_id": 1,
        "session_credentials": {"username": me, "password_hash": "x"},
        "input_files": [{"file_id": 1, "gcs_uri": uri, "relative_path": "runs/reads.fastq", "version": version}],
    }
    data = tmp_path / "data"
    section = _staging_section(render_startup_script(spec, tooling)).replace("/data", str(data))
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    payload = b"@r1\\nACGT\\n"
    (tmp_path / "payload").write_bytes(payload)
    stubs = {
        # aws s3api get-object --bucket B --key K --version-id v1 DEST
        "aws": f"""#!/bin/sh
for a; do last=$a; done
case "$*" in *"--version-id v1"*) cp {tmp_path}/payload "$last"; umask 077; chmod 600 "$last" ;; *) exit 1 ;; esac
""",
        "gcloud": """#!/bin/sh
case "$1 $2" in
  "config get-value") exit 0 ;;
  "auth print-access-token") echo tok ;;
  "storage hash") echo C ;;
esac
""",
        "curl": f"""#!/bin/sh
out=""; url=""
while [ $# -gt 0 ]; do case "$1" in -o) out=$2; shift ;; -K) shift ;; -*) ;; *) url=$1 ;; esac; shift; done
case "$url" in *generation=7*) ;; *) exit 22 ;; esac
case "$url" in *fields=crc32c*) echo '{{"crc32c": "C"}}' ;; *) cp {tmp_path}/payload "$out"; chmod 600 "$out" ;; esac
""",
    }
    for name, body in stubs.items():
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"}
    # Round 12 item 7: the staging never hands /data to the scientist (the script runs as root at every boot);
    # it grants read access to root-owned inputs. Run twice, as a second boot would.
    assert "chown" not in section
    for _boot in (1, 2):
        run = subprocess.run(["bash", "-c", section], env=env, capture_output=True, text=True)
        assert run.returncode == 0, run.stderr
    staged = data / "runs" / "reads.fastq"
    assert staged.read_bytes() == payload
    assert staged.stat().st_mode & stat.S_IROTH  # readable to the scientist (any account)
    for directory in (data, data / "runs"):
        mode = directory.stat().st_mode
        assert mode & stat.S_IXOTH and not mode & (stat.S_IWOTH | stat.S_IWGRP)  # traversable, not writable


def test_a_gce_startup_script_staging_many_inputs_stays_inside_the_metadata_limit():
    """Round 11 item 3: the version-fetch helper is rendered once, so 200 inputs fit GCE's 256 KB limit."""
    from app.adapters.work_nodes.gce import GCE_STARTUP_TOOLING
    from app.adapters.work_nodes.startup import render_startup_script

    spec = {
        "session_id": 1,
        "session_credentials": {"username": "u", "password_hash": "x"},
        "input_files": [
            {
                "file_id": i,
                "gcs_uri": f"gs://bioaf-raw/r/{i}.fq",
                "relative_path": f"r/{i}.fq",
                "version": f"generation:{i + 1}",
            }
            for i in range(200)
        ],
    }
    script = render_startup_script(spec, GCE_STARTUP_TOOLING)
    assert len(script.encode()) < 256 * 1024
    assert script.count("bioaf_fetch_version() {") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
async def test_input_storage_is_read_with_no_credential_row_lock_held(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud
):
    """Round 11 item 4: an input's storage evidence is read before the credential row is locked, so key
    replacement and other launches are never held behind a storage read."""
    from app.adapters.models import ObjectIdentity
    from app.database import async_session_factory

    fake: Any = FakeEc2() if cloud == "aws" else FakeGce()
    uri = "s3://bioaf-raw/reads.fastq" if cloud == "aws" else "gs://bioaf-raw/reads.fastq"
    recorded = "versionid:v1" if cloud == "aws" else "generation:1"
    f = await _registered_input(session, comp_bio_user, uri, recorded)
    seen: list[bool] = []

    async def probe(identity):
        async with async_session_factory() as other:
            try:
                await other.execute(
                    text("SELECT id FROM session_credentials WHERE user_id = :u FOR UPDATE NOWAIT"),
                    {"u": comp_bio_user.id},
                )
                seen.append(True)
            except Exception:
                seen.append(False)
            await other.rollback()
        return True

    storage = MagicMock(is_local=False)
    storage.object_identity = AsyncMock(return_value=ObjectIdentity(uri=uri, size_bytes=5, version=recorded))
    storage.current_identity = storage.object_identity
    storage.is_current_version = AsyncMock(side_effect=probe)
    storage.pinned_identity = AsyncMock(side_effect=lambda identity: identity)
    storage.require_kept_versions = AsyncMock(return_value=None)
    async with _cloud(session, cloud, fake):
        with patch("app.adapters.registry.get_storage_adapter", return_value=storage):
            await _launch_with_inputs(comp_bio_user, seed_environment, seed_project, [f.id])
    assert seen and all(seen)


async def _launch_with_inputs(user, seed_environment, seed_project, file_ids):
    from app.database import async_session_factory
    from app.services.work_node_service import WorkNodeService

    async with async_session_factory() as db:
        node = await WorkNodeService.launch_work_node(
            db,
            user_id=user.id,
            org_id=user.organization_id,
            project_id=seed_project.id,
            environment_version_id=seed_environment["ready_version"].id,
            machine_type="n2-standard-4",
            input_file_ids=file_ids,
        )
        await db.commit()
        return node


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["missing", "timeout"])
async def test_an_unreadable_input_refuses_the_launch_with_an_application_error(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, failure
):
    """Round 11 item 4: a missing input object or a storage timeout is an established application error,
    never a raw storage exception; nothing is sent."""
    from app.adapters.models import StorageObjectNotFound
    from app.exceptions import DomainError

    fake = FakeGce()
    f = await _registered_input(session, comp_bio_user, "gs://bioaf-raw/reads.fastq", "generation:1")
    storage = MagicMock(is_local=False)
    error = StorageObjectNotFound("gs://bioaf-raw/reads.fastq") if failure == "missing" else TimeoutError()
    storage.is_current_version = AsyncMock(side_effect=error)
    storage.pinned_identity = AsyncMock(side_effect=lambda identity: identity)
    storage.require_kept_versions = AsyncMock(return_value=None)
    storage.object_identity = AsyncMock(side_effect=error)
    storage.current_identity = storage.object_identity
    async with _cloud(session, "gcp", fake):
        with patch("app.adapters.registry.get_storage_adapter", return_value=storage):
            with pytest.raises(DomainError):
                await _launch_with_inputs(comp_bio_user, seed_environment, seed_project, [f.id])
    assert not [c for c in fake.calls if c[0] == "insert"]


async def _rewrite_target_region(node_id, region: str) -> None:
    from app.database import async_session_factory

    async with async_session_factory() as db:
        await db.execute(
            text(
                "UPDATE compute_sessions SET provider_metadata = jsonb_set(provider_metadata, "
                "'{launch_journal,target,region}', to_jsonb(CAST(:r AS text))) WHERE id = :id"
            ),
            {"r": region, "id": node_id},
        )
        await db.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
async def test_a_send_is_refused_once_the_recorded_deployment_changed(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud
):
    """Round 11 item 1: every send requires the deployment it was decided on: the recorded target changed
    before sending, so nothing is sent."""
    from botocore.exceptions import ReadTimeoutError
    from google.api_core.exceptions import DeadlineExceeded

    from app.database import async_session_factory
    from app.services import work_node_lifecycle

    if cloud == "aws":
        fake: Any = FakeEc2(run_behaviors=[("lost", ReadTimeoutError(endpoint_url="https://ec2"))] * 2)
    else:
        fake = FakeGce(zone_behaviors={"us-central1-b": ("made", DeadlineExceeded("no answer"))})
    async with _cloud(session, cloud, fake):
        node_id, placement = await _captured_placement(
            session, cloud, fake, comp_bio_user, seed_environment, seed_project
        )
        async with async_session_factory() as db:
            await db.execute(
                text(
                    "UPDATE compute_sessions SET provider_metadata = jsonb_set(provider_metadata, "
                    "'{launch_journal,requests}', '[]'::jsonb) WHERE id = :id"
                ),
                {"id": node_id},
            )
            await db.commit()
        await _rewrite_target_region(node_id, "somewhere-else")
        fake.calls.clear()
        placed = await work_node_lifecycle.place(**placement)
    assert placed.sent == 0 and not _sends(cloud, fake)


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
async def test_a_created_vm_is_never_bound_once_the_recorded_deployment_changed(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud
):
    """Round 11 item 1: the deployment changed between the provider creating the VM and its binding: it is not
    bound and readiness never starts (discovery and Stop work from the recorded evidence)."""
    from app.services import work_node_lifecycle

    fake: Any = FakeEc2() if cloud == "aws" else FakeGce()
    async with _cloud(session, cloud, fake) as adapter:
        real_send = adapter.send_request
        holder: dict = {}

        async def send_then_change(vm_spec, placement, **kw):
            outcome = await real_send(vm_spec, placement, **kw)
            await _rewrite_target_region(holder["node_id"], "somewhere-else")
            return outcome

        real_place = work_node_lifecycle.place

        async def place(adapter_, session_factory, **kw):
            holder["node_id"] = kw["node_id"]
            return await real_place(adapter_, session_factory, **kw)

        with (
            patch.object(adapter, "send_request", side_effect=send_then_change),
            patch.object(work_node_lifecycle, "place", side_effect=place),
            patch.object(work_node_lifecycle, "start_readiness") as readiness,
        ):
            node_id = await _launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
    row = await _fresh(node_id)
    assert row.gce_instance_name is None and row.provider_instance_id is None
    readiness.assert_not_called()


@pytest.mark.asyncio
async def test_a_late_refusal_never_undoes_a_created_answer_or_reopens_sending(session, comp_bio_user):
    """Round 11 item 1: a capacity refusal arriving after the request was answered `created` changes nothing:
    the created answer and its immutable ID stand, the request is not outstanding-free, nothing more is sent."""
    from app.database import async_session_factory
    from app.platform.work_node_inventory import ManagedInstance, RequestOutcome
    from app.platform.work_node_journal import LaunchRequest, read_journal
    from app.services import work_node_lifecycle, work_node_records

    node_id = await _starting_row(session, comp_bio_user, {"version": 2, "requests": []})
    entry = LaunchRequest(key="us-central1-b", state="requested", zone="us-central1-b")
    org = comp_bio_user.organization_id
    assert await work_node_records.open_request(
        async_session_factory, node_id=node_id, org_id=org, attempt_id="attempt-1", entry=entry
    )
    vm = ManagedInstance(
        name="bioaf-worknode-x", session_id=str(node_id), zone="us-central1-b", provider_instance_id="77"
    )
    await work_node_lifecycle._record_answer(
        async_session_factory, node_id, org, "attempt-1", entry, RequestOutcome("created", instance=vm)
    )
    await work_node_lifecycle._record_answer(
        async_session_factory, node_id, org, "attempt-1", entry, RequestOutcome("refused", reason="capacity")
    )
    (request,) = read_journal((await _fresh(node_id)).provider_metadata).requests
    assert (request.state, request.instance_id) == ("created", "77")
    other = LaunchRequest(key="us-central1-c", state="requested", zone="us-central1-c")
    assert not await work_node_records.open_request(
        async_session_factory, node_id=node_id, org_id=org, attempt_id="attempt-1", entry=other
    )


@pytest.mark.asyncio
async def test_a_version_1_gce_launch_is_settled_in_its_recorded_project_after_the_configured_project_changed(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config
):
    """Round 11 item 5: a version 1 journal records the project on its request; discovery and verification
    both use it (one owner, ``recorded_location``), never the current default project."""
    from google.api_core.exceptions import DeadlineExceeded

    from app.database import async_session_factory
    from app.services import work_node_lifecycle

    gce = FakeGce(zone_behaviors={"us-central1-b": ("made", DeadlineExceeded("no answer"))})
    async with _cloud(session, "gcp", gce) as adapter:
        node_id = await _launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        ((zone, name),) = gce.instances
        legacy = {
            "requests": [{"key": zone, "zone": zone, "project": "test-project", "state": "requested"}],
            "runner": {"process": "gone"},
        }
        async with async_session_factory() as db:
            await db.execute(
                text(
                    # As the earlier release recorded it: its journal, and no machine allocation (only this
                    # release's reservation records one).
                    "UPDATE compute_sessions SET provider_metadata = jsonb_set(provider_metadata #- '{allocation}', "
                    "'{launch_journal}', CAST(:j AS jsonb)) WHERE id = :id"
                ),
                {"j": __import__("json").dumps(legacy), "id": node_id},
            )
            await db.commit()
        await _seed(session, gcp_project_id="another-project")
        adapter._gcp_config = None
        with (
            patch.object(work_node_lifecycle, "runner_may_still_run", return_value=False),
            patch.object(work_node_lifecycle, "start_readiness"),
        ):
            await work_node_lifecycle.advance_launches(adapter, async_session_factory)
    row = await _fresh(node_id)
    assert row.gce_instance_name == name and row.gce_project_id == "test-project"


_LAUNCH_EVIDENCE_CHANGES = {
    "image": "UPDATE compute_sessions SET provider_metadata = jsonb_set(provider_metadata, "
    "'{launch_journal,target,image}', '{\"id\": \"another-image\"}') WHERE id = :id",
    "storage": "UPDATE compute_sessions SET provider_metadata = jsonb_set(provider_metadata, "
    "'{launch_journal,target,storage}', '{\"generation\": \"another\"}') WHERE id = :id",
    "route": "UPDATE compute_sessions SET sync_route = CASE WHEN sync_route = 'public' THEN 'private-v1' "
    "ELSE 'public' END WHERE id = :id",
}


async def _change_launch_evidence(node_id, which: str) -> None:
    from app.database import async_session_factory

    async with async_session_factory() as db:
        await db.execute(text(_LAUNCH_EVIDENCE_CHANGES[which]), {"id": node_id})
        await db.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("which", sorted(_LAUNCH_EVIDENCE_CHANGES))
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
async def test_a_send_is_refused_once_any_recorded_launch_evidence_changed(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud, which
):
    """Round 12 item 2: one complete launch contract: the recorded image, storage or route changed after the
    placement was decided, and nothing is sent."""
    from app.services import work_node_lifecycle

    fake: Any = FakeEc2() if cloud == "aws" else FakeGce()
    async with _cloud(session, cloud, fake) as adapter:
        real_send = adapter.send_request
        real_place = work_node_lifecycle.place

        async def place(adapter_, session_factory, **kw):
            await _change_launch_evidence(kw["node_id"], which)  # after the decision, before any send
            return await real_place(adapter_, session_factory, **kw)

        with patch.object(work_node_lifecycle, "place", side_effect=place):
            node_id = await _launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        assert real_send is not None
    assert not _sends(cloud, fake)
    assert (await _fresh(node_id)).gce_instance_name is None


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
async def test_a_created_vm_is_never_bound_once_the_recorded_image_changed(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud
):
    from app.services import work_node_lifecycle

    fake: Any = FakeEc2() if cloud == "aws" else FakeGce()
    async with _cloud(session, cloud, fake) as adapter:
        real_send = adapter.send_request
        holder: dict = {}

        async def send_then_change(vm_spec, placement, **kw):
            outcome = await real_send(vm_spec, placement, **kw)
            await _change_launch_evidence(holder["node_id"], "image")
            return outcome

        real_place = work_node_lifecycle.place

        async def place(adapter_, session_factory, **kw):
            holder["node_id"] = kw["node_id"]
            return await real_place(adapter_, session_factory, **kw)

        with (
            patch.object(adapter, "send_request", side_effect=send_then_change),
            patch.object(work_node_lifecycle, "place", side_effect=place),
            patch.object(work_node_lifecycle, "start_readiness") as readiness,
        ):
            node_id = await _launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
    row = await _fresh(node_id)
    assert row.gce_instance_name is None and row.provider_instance_id is None
    readiness.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
async def test_a_vm_contradicting_the_immutable_id_its_request_recorded_is_never_bound(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud
):
    """Round 12 item 2: the request was recorded `created` with one immutable ID; a bind of another ID is a
    contradiction and is refused."""
    from app.database import async_session_factory
    from app.services import work_node_lifecycle

    fake: Any = FakeEc2() if cloud == "aws" else FakeGce()
    async with _cloud(session, cloud, fake) as adapter:
        real_send = adapter.send_request
        holder: dict = {}

        async def send_then_contradict(vm_spec, placement, **kw):
            outcome = await real_send(vm_spec, placement, **kw)
            async with async_session_factory() as db:
                await db.execute(
                    text(
                        "UPDATE compute_sessions SET provider_metadata = jsonb_set(jsonb_set(provider_metadata, "
                        "'{launch_journal,requests,0,state}', '\"created\"'), "
                        "'{launch_journal,requests,0,instance_id}', '\"i-someone-else\"') WHERE id = :id"
                    ),
                    {"id": holder["node_id"]},
                )
                await db.commit()
            return outcome

        real_place = work_node_lifecycle.place

        async def place(adapter_, session_factory, **kw):
            holder["node_id"] = kw["node_id"]
            return await real_place(adapter_, session_factory, **kw)

        with (
            patch.object(adapter, "send_request", side_effect=send_then_contradict),
            patch.object(work_node_lifecycle, "place", side_effect=place),
            patch.object(work_node_lifecycle, "start_readiness") as readiness,
        ):
            node_id = await _launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
    row = await _fresh(node_id)
    assert row.provider_instance_id is None and row.gce_instance_name is None
    readiness.assert_not_called()


@contextlib.asynccontextmanager
async def _after_reservation(change):
    """Run ``change(node_id)`` once, right after the launch commits its reservation (``starting`` with its
    journal), before anything else of the launch runs."""
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.models.notebook_session import ComputeSession

    real_commit = AsyncSession.commit
    done: dict = {}

    async def commit(self):
        await real_commit(self)
        if done:
            return
        for obj in list(self.sync_session.identity_map.values()):
            if (
                isinstance(obj, ComputeSession)
                and obj.status == "starting"
                and (obj.provider_metadata or {}).get("launch_journal")
            ):
                done["id"] = obj.id
                await change(obj.id)
                return

    with patch.object(AsyncSession, "commit", commit):
        yield done


@pytest.mark.asyncio
@pytest.mark.parametrize("which", sorted(_LAUNCH_EVIDENCE_CHANGES))
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
async def test_the_launch_contract_is_the_one_its_reservation_committed(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud, which
):
    """Round 13 item 2: the contract every send and bind requires is what this launch reserved, never a
    re-read after it: evidence changed right after the reservation commit is a contradiction, nothing is sent."""
    fake: Any = FakeEc2() if cloud == "aws" else FakeGce()
    async with (
        _cloud(session, cloud, fake),
        _after_reservation(lambda node_id: _change_launch_evidence(node_id, which)) as done,
    ):
        node_id = await _launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
    assert done.get("id") == node_id
    assert not _sends(cloud, fake)
    assert (await _fresh(node_id)).gce_instance_name is None


_REQUEST_CHANGES = {
    "zone": "'{launch_journal,requests,0,zone}', '\"elsewhere-a\"'",
    "token": "'{launch_journal,requests,0,idempotency}', '\"another-token\"'",
    "refused": "'{launch_journal,requests,0,state}', '\"refused\"'",
}


@pytest.mark.asyncio
@pytest.mark.parametrize("which", sorted(_REQUEST_CHANGES))
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
async def test_a_reply_binds_only_while_its_correlated_request_is_unchanged(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud, which
):
    """Round 13 item 2: the reply is decided against the request it answers: once that request's zone, token
    or state was changed after the send, the answer is not recorded over it and the VM is never bound."""
    from app.database import async_session_factory
    from app.platform.work_node_journal import read_journal
    from app.services import work_node_lifecycle

    fake: Any = FakeEc2() if cloud == "aws" else FakeGce()
    async with _cloud(session, cloud, fake) as adapter:
        real_send = adapter.send_request
        holder: dict = {}

        async def send_then_change(vm_spec, placement, **kw):
            outcome = await real_send(vm_spec, placement, **kw)
            async with async_session_factory() as db:
                await db.execute(
                    text(
                        "UPDATE compute_sessions SET provider_metadata = jsonb_set(provider_metadata, "
                        f"{_REQUEST_CHANGES[which]}) WHERE id = :id"
                    ),
                    {"id": holder["node_id"]},
                )
                await db.commit()
            return outcome

        real_place = work_node_lifecycle.place

        async def place(adapter_, session_factory, **kw):
            holder["node_id"] = kw["node_id"]
            return await real_place(adapter_, session_factory, **kw)

        with (
            patch.object(adapter, "send_request", side_effect=send_then_change),
            patch.object(work_node_lifecycle, "place", side_effect=place),
            patch.object(work_node_lifecycle, "start_readiness") as readiness,
        ):
            node_id = await _launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
    row = await _fresh(node_id)
    assert row.gce_instance_name is None and row.provider_instance_id is None
    readiness.assert_not_called()
    (request,) = read_journal(row.provider_metadata).requests
    assert request.state != "created" or which == "refused"
    # GCE records the ID its insert operation named while it waited (evidence, kept), never a binding.
    assert request.instance_id is None or (cloud == "gcp" and request.state != "created")


async def _launch_input_case(session, user, seed_environment, seed_project, cloud, file, storage, between=None):
    """Launch with one input; ``between`` runs after the inputs were resolved and before the lock is taken."""
    from app.services.work_node_service import WorkNodeService

    fake: Any = FakeEc2() if cloud == "aws" else FakeGce()
    real = WorkNodeService._resolve_inputs

    async def resolve_then(*a, **kw):
        result = await real(*a, **kw)
        if between is not None:
            await between()
        return result

    async with _cloud(session, cloud, fake):
        with (
            patch("app.adapters.registry.get_storage_adapter", return_value=storage),
            patch.object(WorkNodeService, "_resolve_inputs", side_effect=resolve_then),
        ):
            return await _launch_with_inputs(user, seed_environment, seed_project, [file.id])


@pytest.mark.asyncio
async def test_an_unchanged_digest_proven_input_is_accepted_through_revalidation(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config
):
    """Round 12 item 5: one shared decision: an input whose evidence a move left unproven but whose digest
    proves its bytes is servable, and unchanged evidence passes revalidation under the lock."""
    from app.adapters.models import ObjectIdentity
    from app.database import async_session_factory
    from app.models.file_verification import FileVerification

    uri = "gs://bioaf-raw/reads.fastq"
    f = await _registered_input(session, comp_bio_user, uri, "generation:1")
    record = (await session.execute(select(FileVerification).where(FileVerification.file_id == f.id))).scalar_one()
    record.discovery_context = {
        "resolved_identity": {"uri": uri, "version": "unproven-copy", "size_bytes": 5, "md5": "a" * 32}
    }
    await session.commit()
    live = ObjectIdentity(uri=uri, size_bytes=5, version="generation:2", native_md5="a" * 32)
    storage = MagicMock(is_local=False)
    storage.object_identity = AsyncMock(return_value=live)
    storage.current_identity = storage.object_identity
    storage.is_current_version = AsyncMock(return_value=True)
    storage.pinned_identity = AsyncMock(side_effect=lambda identity: identity)
    storage.require_kept_versions = AsyncMock(return_value=None)
    node = await _launch_input_case(session, comp_bio_user, seed_environment, seed_project, "gcp", f, storage)
    assert node.status in ("starting", "running")
    assert async_session_factory is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["relocated", "storage_deleted"])
async def test_an_input_whose_evidence_changed_before_the_lock_refuses_the_launch(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, change
):
    """Round 12 item 5: a legacy File relocated, or its storage deleted, between resolution and the lock is
    refused: the complete evidence (URI and eligibility) is compared, not only a recorded version."""
    from app.adapters.models import ObjectIdentity
    from app.database import async_session_factory
    from app.exceptions import DomainError
    from app.models.file import File

    uri = "gs://bioaf-raw/legacy.fastq"
    f = File(
        organization_id=comp_bio_user.organization_id,
        filename="legacy.fastq",
        storage_uri=uri,
        size_bytes=5,
        file_type="fastq",
        uploader_user_id=comp_bio_user.id,
        source_type="upload",
    )
    session.add(f)
    await session.commit()
    storage = MagicMock(is_local=False)
    storage.object_identity = AsyncMock(return_value=ObjectIdentity(uri=uri, size_bytes=5, version="generation:1"))
    storage.current_identity = storage.object_identity
    storage.is_current_version = AsyncMock(return_value=True)
    storage.pinned_identity = AsyncMock(side_effect=lambda identity: identity)
    storage.require_kept_versions = AsyncMock(return_value=None)
    sql = {
        "relocated": "UPDATE files SET storage_uri = 'gs://bioaf-raw/elsewhere.fastq' WHERE id = :id",
        "storage_deleted": "UPDATE files SET storage_deleted = true WHERE id = :id",
    }[change]

    async def change_it():
        async with async_session_factory() as db:
            await db.execute(text(sql), {"id": f.id})
            await db.commit()

    with pytest.raises(DomainError):
        await _launch_input_case(
            session, comp_bio_user, seed_environment, seed_project, "gcp", f, storage, between=change_it
        )


@pytest.mark.asyncio
async def test_a_storage_deleted_input_is_refused(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config
):
    from app.adapters.models import ObjectIdentity
    from app.exceptions import DomainError
    from app.models.file import File

    uri = "gs://bioaf-raw/gone.fastq"
    f = File(
        organization_id=comp_bio_user.organization_id,
        filename="gone.fastq",
        storage_uri=uri,
        size_bytes=5,
        file_type="fastq",
        uploader_user_id=comp_bio_user.id,
        source_type="upload",
        storage_deleted=True,
    )
    session.add(f)
    await session.commit()
    storage = MagicMock(is_local=False)
    storage.object_identity = AsyncMock(return_value=ObjectIdentity(uri=uri, size_bytes=5, version="generation:1"))
    storage.current_identity = storage.object_identity
    storage.is_current_version = AsyncMock(return_value=True)
    storage.pinned_identity = AsyncMock(side_effect=lambda identity: identity)
    storage.require_kept_versions = AsyncMock(return_value=None)
    with pytest.raises(DomainError):
        await _launch_input_case(session, comp_bio_user, seed_environment, seed_project, "gcp", f, storage)


@pytest.mark.asyncio
async def test_an_input_in_an_unversioned_s3_bucket_refuses_the_launch(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config
):
    """Round 12 item 9: the documented support decision holds for staging: an ETag-only input whose bucket
    does not version is refused, never staged by If-Match on a mutable name."""
    from app.adapters.models import ObjectIdentity, UnpinnableVersion
    from app.exceptions import DomainError

    uri = "s3://bioaf-raw/reads.fastq"
    f = await _registered_input(session, comp_bio_user, uri, "etag:abc")
    storage = MagicMock(is_local=False)
    storage.object_identity = AsyncMock(return_value=ObjectIdentity(uri=uri, size_bytes=5, version="etag:abc"))
    storage.current_identity = storage.object_identity
    storage.is_current_version = AsyncMock(return_value=True)
    # As the real S3 adapter answers for a bucket that does not keep versions: the one eligibility decision.
    storage.require_kept_versions = AsyncMock(side_effect=UnpinnableVersion("not versioned"))
    storage.pinned_identity = AsyncMock(side_effect=UnpinnableVersion("not versioned"))
    with pytest.raises(DomainError):
        await _launch_input_case(session, comp_bio_user, seed_environment, seed_project, "aws", f, storage)


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
async def test_a_launch_that_fails_after_its_reservation_never_leaves_its_in_flight_marker(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud
):
    """Round 13 item 5: the in-flight marker is held only inside the cleanup that removes it: a database
    timeout (or anything else) after the reservation never leaves it set, so the node is never treated as
    still being sent forever."""
    from app.services import work_node_lifecycle, work_node_service

    fake: Any = FakeEc2() if cloud == "aws" else FakeGce()
    seen: dict = {}

    async def failing_place(adapter_, session_factory, **kw):
        seen["held"] = kw["node_id"] in work_node_service._LAUNCHING
        raise TimeoutError("database timeout")

    async with _cloud(session, cloud, fake):
        with patch.object(work_node_lifecycle, "place", side_effect=failing_place):
            node_id = await _launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
    assert seen == {"held": True}
    assert node_id not in work_node_service._LAUNCHING
    assert (await _fresh(node_id)).status == "failed"


@pytest.mark.asyncio
async def test_a_stop_releases_only_the_exact_binding_its_own_settlement_verified(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config
):
    """Round 13 item 1: the Stop settles a lost launch reply and binds the launch's VM; another writer then
    replaces the binding before the release. The Stop keeps only the binding its own settlement returned: the
    replacement is never saved to or deleted, and the Stop ends stop_failed/state_unknown."""
    from google.api_core.exceptions import DeadlineExceeded
    from google.cloud import compute_v1

    from app.database import async_session_factory
    from app.services import work_node_lifecycle, work_node_records

    gce = FakeGce(zone_behaviors={"us-central1-b": ("made", DeadlineExceeded("no answer"))})
    async with _cloud(session, "gcp", gce):
        node_id = await _launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        ((zone, name),) = gce.instances
        original = gce.instances[(zone, name)]
        # The same launch's every fact (labels, image, type, network), under another name and ID.
        replacement = compute_v1.Instance.deserialize(compute_v1.Instance.serialize(original))
        replacement.name = "bioaf-worknode-replacement"
        gce._make(zone, replacement)
        gce.boot(zone, "bioaf-worknode-replacement", "34.0.0.9")
        gce.boot(zone, name, "34.0.0.7")
        replacement_id = str(gce.instances[(zone, "bioaf-worknode-replacement")].id)
        real_bind = work_node_records.bind_instance
        bound: list = []

        async def bind_then_replace(*args, **kwargs):
            doc = await real_bind(*args, **kwargs)
            if doc:
                bound.append(doc)
                async with async_session_factory() as db:
                    # A replacement consistent with every recorded fact (its request names it too): only the
                    # binding this Stop's settlement returned can tell it apart.
                    await db.execute(
                        text(
                            "UPDATE compute_sessions SET gce_instance_name = 'bioaf-worknode-replacement', "
                            "provider_instance_id = CAST(:iid AS text), provider_metadata = jsonb_set(provider_metadata, "
                            "'{launch_journal,requests}', (SELECT jsonb_agg(CASE WHEN r ? 'instance_id' "
                            "THEN jsonb_set(r, '{instance_id}', to_jsonb(CAST(:iid AS text))) ELSE r END) "
                            "FROM jsonb_array_elements(provider_metadata #> '{launch_journal,requests}') AS r)) "
                            "WHERE id = :id"
                        ),
                        {"iid": replacement_id, "id": node_id},
                    )
                    await db.commit()
            return doc

        await _seed(session, working_bucket_name="bioaf-working")
        with (
            patch.object(work_node_lifecycle, "runner_may_still_run", return_value=False),
            patch.object(work_node_records, "bind_instance", side_effect=bind_then_replace),
        ):
            status = await _stop(comp_bio_user, node_id)
    row = await _fresh(node_id)
    assert bound, "the Stop's own settlement bound the launch's VM"
    assert (status, row.stop_failure) == ("stop_failed", "state_unknown")
    assert not [c for c in gce.calls if c[0] == "delete"]
    assert row.sync_private_key


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize("evidence", ["never_sent", "missing", "null"])
async def test_an_unbound_launch_without_its_request_list_keeps_its_key_through_a_stop(
    session,
    comp_bio_user,
    seed_environment,
    seed_project,
    seed_session_credentials,
    seed_platform_config,
    cloud,
    evidence,
):
    """Round 14 item 3: every journal writer records the request list (empty before the first send). A real
    reservation that never sent ends `stopped` on Stop; the same reservation with its list missing or null is
    missing evidence: the Stop never ends `stopped` or discards the sync key as though nothing was sent."""
    from app.database import async_session_factory
    from app.services import work_node_lifecycle
    from app.services.work_node_lifecycle import Placed

    fake: Any = FakeEc2() if cloud == "aws" else FakeGce()
    async with _cloud(session, cloud, fake):
        with patch.object(work_node_lifecycle, "place", AsyncMock(return_value=Placed("uncertain"))):
            node_id = await _launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        change = {
            "never_sent": "provider_metadata",
            "missing": "provider_metadata #- '{launch_journal,requests}'",
            "null": "jsonb_set(provider_metadata, '{launch_journal,requests}', 'null')",
        }[evidence]
        async with async_session_factory() as db:
            await db.execute(
                # The sender is gone (``runner_may_still_run`` below); its recorded runner is never rewritten.
                text(f"UPDATE compute_sessions SET provider_metadata = {change} WHERE id = :id"),
                {"id": node_id},
            )
            await db.commit()
        with patch.object(work_node_lifecycle, "runner_may_still_run", return_value=False):
            status = await _stop(comp_bio_user, node_id)
    row = await _fresh(node_id)
    assert not _sends(cloud, fake)
    if evidence == "never_sent":
        assert (status, row.sync_private_key) == ("stopped", None)
    else:
        assert status != "stopped" and row.status != "stopped"
        assert row.sync_private_key


@pytest.mark.asyncio
@pytest.mark.parametrize("which", ["route", "storage"])
@pytest.mark.parametrize("when", ["during_reply", "after_bind"])
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
async def test_launch_evidence_changed_around_the_bind_never_publishes_ssh_access(
    session,
    comp_bio_user,
    seed_environment,
    seed_project,
    seed_session_credentials,
    seed_platform_config,
    cloud,
    when,
    which,
):
    """Round 14 item 2: the route or storage generation changes while the provider answers, or right after the
    VM was bound. No phase (the placement bind, discovery, readiness) adopts the changed evidence: the node
    never becomes `running` and no SSH address is published."""
    from app.database import async_session_factory
    from app.services import work_node_lifecycle, work_node_records

    fake: Any = FakeEc2() if cloud == "aws" else FakeGce()
    async with _cloud(session, cloud, fake) as adapter:
        real_send = adapter.send_request
        real_bind = work_node_records.bind_instance

        async def send_then_change(vm_spec, placement, **kw):
            outcome = await real_send(vm_spec, placement, **kw)
            if when == "during_reply":
                await _change_launch_evidence(int(vm_spec["session_id"]), which)
            return outcome

        async def bind_then_change(*args, **kwargs):
            doc = await real_bind(*args, **kwargs)
            if doc and when == "after_bind":
                await _change_launch_evidence(kwargs["node_id"], which)
            return doc

        with (
            patch.object(adapter, "send_request", side_effect=send_then_change),
            patch.object(work_node_records, "bind_instance", side_effect=bind_then_change),
        ):
            node_id = await _launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
            if cloud == "aws":
                (iid,) = fake.instances
                fake.boot(iid, "34.0.0.7")
            else:
                ((zone, name),) = fake.instances
                fake.boot(zone, name, "34.0.0.7")
            with patch.object(work_node_lifecycle, "runner_may_still_run", return_value=False):
                for _ in range(2):
                    await work_node_lifecycle.advance_launches(adapter, async_session_factory)
                    for task in await _readiness_tasks():
                        await asyncio.wait_for(task, 10)
    row = await _fresh(node_id)
    assert row.status != "running", (row.status, row.access_url)
    assert row.access_url is None


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
async def test_a_reply_never_overwrites_an_immutable_id_recorded_on_its_request_meanwhile(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud
):
    """Round 14 item 2: while the provider answered, the request was recorded with another immutable ID (still
    `requested`). The reply is not recorded over it and the VM is never bound."""
    from app.database import async_session_factory
    from app.platform.work_node_journal import read_journal

    fake: Any = FakeEc2() if cloud == "aws" else FakeGce()
    async with _cloud(session, cloud, fake) as adapter:
        real_send = adapter.send_request

        async def send_then_record_another_id(vm_spec, placement, **kw):
            outcome = await real_send(vm_spec, placement, **kw)
            async with async_session_factory() as db:
                await db.execute(
                    text(
                        "UPDATE compute_sessions SET provider_metadata = jsonb_set(provider_metadata, "
                        "'{launch_journal,requests,0,instance_id}', '\"i-someone-else\"') WHERE id = :id"
                    ),
                    {"id": int(vm_spec["session_id"])},
                )
                await db.commit()
            return outcome

        with (
            patch.object(adapter, "send_request", side_effect=send_then_record_another_id),
            patch("app.services.work_node_lifecycle.start_readiness") as readiness,
        ):
            node_id = await _launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
    row = await _fresh(node_id)
    (request,) = read_journal(row.provider_metadata).requests
    assert request.instance_id == "i-someone-else"
    assert row.gce_instance_name is None and row.provider_instance_id is None
    readiness.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
async def test_a_launch_records_its_reservation_and_a_row_that_no_longer_matches_it_is_a_conflict(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud
):
    """Round 14 item 2: the reservation records the launch's complete contract with its target; the one binding
    owner (``binding_of``) reads a row whose contract changed, or whose reservation is missing, as a conflict
    nothing reads or acts on (observation, release, reports, key replacement)."""
    from app.database import async_session_factory
    from app.platform.work_node_inventory import binding_of
    from app.platform.work_node_journal import launch_doc

    fake: Any = FakeEc2() if cloud == "aws" else FakeGce()
    async with _cloud(session, cloud, fake):
        node_id = await _launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
    row = await _fresh(node_id)
    assert (row.provider_metadata or {})["launch_journal"]["reservation"] == launch_doc(row)
    assert binding_of(row)["conflict"] is None
    for change in (
        "UPDATE compute_sessions SET sync_route = 'private-v1' WHERE id = :id",
        "UPDATE compute_sessions SET provider_metadata = provider_metadata #- '{launch_journal,reservation}' WHERE id = :id",
    ):
        async with async_session_factory() as db:
            await db.execute(text(change), {"id": node_id})
            await db.commit()
        assert binding_of(await _fresh(node_id))["conflict"] == "reservation"


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [{"Status": "Suspended"}, {}], ids=["suspended", "never_versioned"])
async def test_a_legacy_input_in_an_unversioned_s3_bucket_refuses_the_launch(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, status
):
    """Round 14 item 7: the documented support decision holds for a legacy File with no recorded version too:
    through the real S3 storage adapter, a bucket that does not keep versions refuses the input."""
    from app.adapters.storage.s3 import S3StorageProvider
    from app.exceptions import DomainError
    from app.models.file import File
    from app.settings_contract import ComputeMode

    f = File(
        organization_id=comp_bio_user.organization_id,
        filename="reads.fastq",
        storage_uri="s3://bioaf-raw/reads.fastq",
        size_bytes=5,
        file_type="fastq",
        uploader_user_id=comp_bio_user.id,
        source_type="upload",
    )
    session.add(f)
    await session.commit()
    s3 = S3StorageProvider(mode=ComputeMode.KUBERNETES)
    client = MagicMock()
    client.get_bucket_versioning.return_value = status
    with (
        patch.object(s3, "_get_credentials", AsyncMock(return_value=None)),
        patch.object(s3, "_get_s3_client", return_value=client),
        pytest.raises(DomainError),
    ):
        await _launch_input_case(session, comp_bio_user, seed_environment, seed_project, "aws", f, s3)
    client.get_bucket_versioning.assert_called()


# -- Round 15: one mandatory launch contract, enforced by every lifecycle operation ---------------------

# Changes to a launch's recorded contract that no phase may adopt: its reservation, its sender's record, and a
# modern record made to look like a legacy one (its target, or its journal version, removed).
_CONTRACT_CHANGES = {
    "reservation": "UPDATE compute_sessions SET provider_metadata = jsonb_set(provider_metadata, "
    "'{launch_journal,reservation,route}', '\"elsewhere\"') WHERE id = :id",
    "runner": "UPDATE compute_sessions SET provider_metadata = jsonb_set(provider_metadata, "
    "'{launch_journal,runner}', '{\"process\": \"another\"}') WHERE id = :id",
    "no_target": "UPDATE compute_sessions SET provider_metadata = provider_metadata #- '{launch_journal,target}' "
    "WHERE id = :id",
    "no_version": "UPDATE compute_sessions SET provider_metadata = provider_metadata #- '{launch_journal,version}' "
    "WHERE id = :id",
    # Round 17: the whole journal removed (its allocation, which only this release records, remains), the
    # allocation removed or changed, the launch attempt removed, and a recorded time that is not a time.
    "no_journal": "UPDATE compute_sessions SET provider_metadata = provider_metadata #- '{launch_journal}' WHERE id = :id",
    "allocation_removed": "UPDATE compute_sessions SET provider_metadata = provider_metadata #- '{allocation}' "
    "WHERE id = :id",
    "allocation_changed": "UPDATE compute_sessions SET provider_metadata = jsonb_set(provider_metadata, "
    "'{allocation,native_type}', '\"another-type\"') WHERE id = :id",
    "no_attempt": "UPDATE compute_sessions SET launch_attempt_id = NULL WHERE id = :id",
    "bad_time": "UPDATE compute_sessions SET provider_metadata = jsonb_set(provider_metadata, "
    "'{launch_journal,reserved_at}', '\"not a time\"') WHERE id = :id",
}


async def _change_contract(node_id, which: str) -> None:
    from app.database import async_session_factory

    async with async_session_factory() as db:
        await db.execute(text(_CONTRACT_CHANGES[which]), {"id": node_id})
        await db.commit()


def _vm_deletes(cloud, fake):
    return [c for c in fake.calls if c[0] in ("terminate_instances", "delete")]


async def _launched_vm(session, cloud, fake, user, env_version_id, project_id) -> int:
    """A real launch whose VM was made and booted (readiness not started), inside an open ``_cloud``."""
    with patch("app.services.work_node_lifecycle.start_readiness"):
        node_id = await _launch(user, env_version_id, project_id)
    if cloud == "aws":
        (iid,) = fake.instances
        fake.boot(iid, "34.0.0.7")
    else:
        ((zone, name),) = fake.instances
        fake.boot(zone, name, "34.0.0.7")
    await _seed(session, working_bucket_name="bioaf-working")
    return node_id


def _saved_then(change=None):
    """The node's save, patched to succeed (after ``change`` runs, when given): the release then deletes."""
    from app.services import work_node_stop

    async def save(**kwargs):
        if change is not None:
            await change()
        return work_node_stop.SaveResult(True)

    return [
        patch.object(work_node_stop, "save_with_recovery", AsyncMock(side_effect=save)),
        patch.object(work_node_stop, "revalidate_save", AsyncMock(return_value=None)),
        patch.object(work_node_stop, "DELETE_POLL_INTERVAL", 0),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("which", ["unchanged", *sorted(_CONTRACT_CHANGES)])
@pytest.mark.parametrize("when", ["before_stop", "during_save"])
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
async def test_a_stop_never_releases_a_vm_whose_launch_contract_changed(
    session,
    comp_bio_user,
    seed_environment,
    seed_project,
    seed_session_credentials,
    seed_platform_config,
    cloud,
    when,
    which,
):
    """Round 15 items 2 and 3: the reservation, the sender's record, the recorded target or the journal version
    changes before the Stop, or while it saves. The Stop never terminates the VM, never records `stopped` and
    keeps the sync key (the unchanged launch is released, so the path is real)."""
    from app.services import work_node_lifecycle

    fake: Any = FakeEc2() if cloud == "aws" else FakeGce()
    async with _cloud(session, cloud, fake):
        node_id = await _launched_vm(
            session, cloud, fake, comp_bio_user, seed_environment["ready_version"].id, seed_project.id
        )
        change = None if which == "unchanged" else (lambda: _change_contract(node_id, which))
        if change is not None and when == "before_stop":
            await change()
            change = None
        with contextlib.ExitStack() as stack:
            for p in [
                *_saved_then(change),
                patch.object(work_node_lifecycle, "runner_may_still_run", return_value=False),
            ]:
                stack.enter_context(p)
            status = await _stop(comp_bio_user, node_id)
    row = await _fresh(node_id)
    if which == "unchanged":
        assert (status, row.sync_private_key) == ("stopped", None)
        assert _vm_deletes(cloud, fake)
        return
    assert not _vm_deletes(cloud, fake)
    assert status != "stopped" and row.status != "stopped"
    assert row.sync_private_key


@pytest.mark.asyncio
@pytest.mark.parametrize("which", sorted(_CONTRACT_CHANGES))
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
async def test_readiness_never_publishes_ssh_access_once_the_launch_contract_changed(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud, which
):
    """Round 15 items 2 and 3: the contract changes right after the VM was bound. Readiness (and the discovery
    and binding around it) never makes the node `running` or publishes an SSH address."""
    from app.database import async_session_factory
    from app.services import work_node_lifecycle, work_node_records

    fake: Any = FakeEc2() if cloud == "aws" else FakeGce()
    async with _cloud(session, cloud, fake) as adapter:
        real_bind = work_node_records.bind_instance

        async def bind_then_change(*args, **kwargs):
            doc = await real_bind(*args, **kwargs)
            if doc:
                await _change_contract(kwargs["node_id"], which)
            return doc

        with patch.object(work_node_records, "bind_instance", side_effect=bind_then_change):
            node_id = await _launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
            if cloud == "aws":
                (iid,) = fake.instances
                fake.boot(iid, "34.0.0.7")
            else:
                ((zone, name),) = fake.instances
                fake.boot(zone, name, "34.0.0.7")
            with patch.object(work_node_lifecycle, "runner_may_still_run", return_value=False):
                for _ in range(2):
                    await work_node_lifecycle.advance_launches(adapter, async_session_factory)
                    for task in await _readiness_tasks():
                        await asyncio.wait_for(task, 10)
    row = await _fresh(node_id)
    assert row.status != "running", (row.status, row.access_url)
    assert row.access_url is None


@pytest.mark.asyncio
@pytest.mark.parametrize("which", ["unchanged", *sorted(_CONTRACT_CHANGES)])
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
async def test_an_unbound_launch_with_a_conflicting_contract_never_settles_to_no_vm(
    session,
    comp_bio_user,
    seed_environment,
    seed_project,
    seed_session_credentials,
    seed_platform_config,
    cloud,
    which,
):
    """Round 15 item 4: a launch that never sent (nothing outstanding) settles to "no VM" only while its recorded
    contract holds. With a conflicting reservation the Stop never records `stopped` or discards the sync key
    (the unchanged launch does, so the path is real)."""
    from app.services import work_node_lifecycle
    from app.services.work_node_lifecycle import Placed

    fake: Any = FakeEc2() if cloud == "aws" else FakeGce()
    async with _cloud(session, cloud, fake):
        with patch.object(work_node_lifecycle, "place", AsyncMock(return_value=Placed("uncertain"))):
            node_id = await _launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        if which != "unchanged":
            await _change_contract(node_id, which)
        with patch.object(work_node_lifecycle, "runner_may_still_run", return_value=False):
            status = await _stop(comp_bio_user, node_id)
    row = await _fresh(node_id)
    if which == "unchanged":
        assert (status, row.sync_private_key) == ("stopped", None)
    else:
        assert status != "stopped" and row.status != "stopped"
        assert row.sync_private_key


async def _replace_bound_vm(cloud, fake, node_id) -> str:
    """Make a replacement VM carrying every fact of the bound one (labels, image, type, network, placement) and
    record it on the row, its created request naming it too: consistent evidence, another VM."""
    import copy

    from app.database import async_session_factory

    if cloud == "aws":
        (original,) = fake.instances.values()
        replacement = copy.deepcopy(original)
        replacement["InstanceId"] = "i-0000000000000replace"
        fake.instances[replacement["InstanceId"]] = replacement
        iid = name = replacement["InstanceId"]
    else:
        from google.cloud import compute_v1

        ((zone, original_name),) = fake.instances
        original = fake.instances[(zone, original_name)]
        replacement = compute_v1.Instance.deserialize(compute_v1.Instance.serialize(original))
        replacement.name = name = "bioaf-worknode-replacement"
        fake._make(zone, replacement)
        fake.boot(zone, name, "34.0.0.9")
        iid = str(fake.instances[(zone, name)].id)
    async with async_session_factory() as db:
        await db.execute(
            text(
                "UPDATE compute_sessions SET gce_instance_name = :name, provider_instance_id = CAST(:iid AS text), "
                "provider_metadata = jsonb_set(provider_metadata, '{launch_journal,requests}', "
                "(SELECT jsonb_agg(CASE WHEN r ? 'instance_id' THEN jsonb_set(r, '{instance_id}', "
                "to_jsonb(CAST(:iid AS text))) ELSE r END) "
                "FROM jsonb_array_elements(provider_metadata #> '{launch_journal,requests}') AS r)) WHERE id = :id"
            ),
            {"name": name, "iid": iid, "id": node_id},
        )
        await db.commit()
    return iid


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
async def test_a_stop_claims_only_the_binding_it_selected(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud
):
    """Round 15 item 1: between the Stop's selection of the node and its claim write, the VM is replaced (its
    request evidence with it). The claim requires the binding the Stop selected: it is not won, nothing is
    saved to or terminated, and the key is kept."""
    from app.exceptions import ConflictError
    from app.services import work_node_lifecycle, work_node_stop
    from app.services.work_node_service import WorkNodeService

    fake: Any = FakeEc2() if cloud == "aws" else FakeGce()
    async with _cloud(session, cloud, fake):
        node_id = await _launched_vm(
            session, cloud, fake, comp_bio_user, seed_environment["ready_version"].id, seed_project.id
        )
        real_claim = WorkNodeService._claim_stop
        replaced: list = []

        async def replace_then_claim(db, node):
            replaced.append(await _replace_bound_vm(cloud, fake, node_id))
            return await real_claim(db, node)

        saver = AsyncMock(return_value=work_node_stop.SaveResult(True))
        with (
            patch.object(WorkNodeService, "_claim_stop", AsyncMock(side_effect=replace_then_claim)),
            patch.object(work_node_stop, "save_with_recovery", saver),
            patch.object(work_node_stop, "revalidate_save", AsyncMock(return_value=None)),
            patch.object(work_node_lifecycle, "runner_may_still_run", return_value=False),
        ):
            with pytest.raises(ConflictError):
                await _stop(comp_bio_user, node_id)
    row = await _fresh(node_id)
    assert replaced and row.provider_instance_id == replaced[0]
    assert not _vm_deletes(cloud, fake) and not saver.await_args_list
    assert row.sync_private_key and row.status != "stopped"


@pytest.mark.asyncio
async def test_background_retry_exhaustion_never_clears_a_successors_claim(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config
):
    """Round 15 item 5: a background Stop takes over an expired attempt, which is counted (the third), and
    exhausts the retry bound; ownership passes to another worker before the exhaustion is recorded. The
    displaced worker records nothing: the successor's claim stands."""
    from datetime import datetime, timedelta, timezone

    from app.database import async_session_factory
    from app.services.work_node_service import STOP_CLAIM_TTL, WorkNodeService

    fake = FakeEc2()
    async with _cloud(session, "aws", fake):
        node_id = await _launched_vm(
            session, "aws", fake, comp_bio_user, seed_environment["ready_version"].id, seed_project.id
        )
    long_ago = datetime.now(timezone.utc) - timedelta(days=1)
    async with async_session_factory() as db:
        await db.execute(
            text(
                "UPDATE compute_sessions SET status = 'stopping', stop_claimed_at = :old, stop_attempts = 2, "
                "provider_metadata = jsonb_set(provider_metadata, '{stop}', CAST(:stop AS jsonb), true) WHERE id = :id"
            ),
            {
                "old": long_ago - STOP_CLAIM_TTL,
                "stop": json.dumps({"attempt": {"id": "interrupted", "started_at": long_ago.isoformat()}}),
                "id": node_id,
            },
        )
        await db.commit()
    real_claim = WorkNodeService._claim_stop
    successor = datetime.now(timezone.utc) + timedelta(seconds=5)

    async def counted_then_taken_over(db, node, **kwargs):
        prior = await real_claim(db, node, **kwargs)  # the claim counts the expired attempt in its own write
        async with async_session_factory() as other:
            await other.execute(
                text("UPDATE compute_sessions SET stop_claimed_at = :t WHERE id = :id"), {"t": successor, "id": node_id}
            )
            await other.commit()
        return prior

    with patch.object(WorkNodeService, "_claim_stop", AsyncMock(side_effect=counted_then_taken_over)):
        await WorkNodeService._background_stop(node_id, comp_bio_user.organization_id, "stopping")
    row = await _fresh(node_id)
    assert row.stop_attempts == 3  # the interrupted attempt was counted
    assert row.status == "stopping" and row.stop_claimed_at == successor  # the successor's claim stands
    assert row.sync_private_key


@pytest.mark.asyncio
@pytest.mark.parametrize("kept", ["id_only", "id_and_attempt"])
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
async def test_a_row_keeping_only_its_vms_immutable_id_is_never_stopped_without_its_vm(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud, kept
):
    """Round 16 item 1: the row keeps its VM's immutable ID but lost the name it was bound with (and, in one
    case, its launch attempt). That is unresolved evidence for every consumer: the Stop never records
    `stopped`, discards the sync key or skips the VM it cannot act on."""
    from app.database import async_session_factory
    from app.services import work_node_lifecycle

    fake: Any = FakeEc2() if cloud == "aws" else FakeGce()
    async with _cloud(session, cloud, fake):
        node_id = await _launched_vm(
            session, cloud, fake, comp_bio_user, seed_environment["ready_version"].id, seed_project.id
        )
        clear = "gce_instance_name = NULL" + (", launch_attempt_id = NULL" if kept == "id_only" else "")
        async with async_session_factory() as db:
            await db.execute(text(f"UPDATE compute_sessions SET {clear} WHERE id = :id"), {"id": node_id})
            await db.commit()
        with contextlib.ExitStack() as stack:
            for p in [*_saved_then(), patch.object(work_node_lifecycle, "runner_may_still_run", return_value=False)]:
                stack.enter_context(p)
            status = await _stop(comp_bio_user, node_id)
    row = await _fresh(node_id)
    if kept == "id_and_attempt":
        # The launch attempt correlates the VM again (its settlement rebinds it): released only after its own
        # save and deletion, never without them.
        assert status == "stopped" and row.gce_instance_name and _vm_deletes(cloud, fake)
        return
    assert row.provider_instance_id
    assert status != "stopped" and row.status != "stopped"
    assert row.sync_private_key
    assert not _vm_deletes(cloud, fake)


_REQUEST_CHANGES = {
    "empty": "UPDATE compute_sessions SET provider_metadata = jsonb_set(provider_metadata, "
    "'{launch_journal,requests}', '[]') WHERE id = :id",
    "second_outstanding": "UPDATE compute_sessions SET provider_metadata = jsonb_set(provider_metadata, "
    "'{launch_journal,requests}', (provider_metadata #> '{launch_journal,requests}') || jsonb_build_array("
    "jsonb_build_object('key', 'another', 'state', 'requested', 'zone', gce_zone))) WHERE id = :id",
}


async def _change_requests(node_id, which: str) -> None:
    from app.database import async_session_factory

    async with async_session_factory() as db:
        await db.execute(text(_REQUEST_CHANGES[which]), {"id": node_id})
        await db.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("which", sorted(_REQUEST_CHANGES))
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
async def test_a_bound_vm_without_one_settled_created_request_gets_no_access_and_no_deletion(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud, which
):
    """Round 16 item 2: after the bind, the request list is emptied, or a second request is recorded still
    outstanding. A modern bound VM is authorized only by exactly one created request with every other refused:
    readiness never publishes access, and a Stop never deletes it or discards the key."""
    from app.database import async_session_factory
    from app.services import work_node_lifecycle, work_node_records

    fake: Any = FakeEc2() if cloud == "aws" else FakeGce()
    async with _cloud(session, cloud, fake) as adapter:
        real_bind = work_node_records.bind_instance

        async def bind_then_change(*args, **kwargs):
            doc = await real_bind(*args, **kwargs)
            if doc:
                await _change_requests(kwargs["node_id"], which)
            return doc

        with patch.object(work_node_records, "bind_instance", side_effect=bind_then_change):
            node_id = await _launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
            if cloud == "aws":
                (iid,) = fake.instances
                fake.boot(iid, "34.0.0.7")
            else:
                ((zone, name),) = fake.instances
                fake.boot(zone, name, "34.0.0.7")
            with patch.object(work_node_lifecycle, "runner_may_still_run", return_value=False):
                for _ in range(2):
                    await work_node_lifecycle.advance_launches(adapter, async_session_factory)
                    for task in await _readiness_tasks():
                        await asyncio.wait_for(task, 10)
        row = await _fresh(node_id)
        assert row.gce_instance_name, "the launch bound its VM"
        assert row.status != "running" and row.access_url is None
        await _seed(session, working_bucket_name="bioaf-working")
        with contextlib.ExitStack() as stack:
            for p in [*_saved_then(), patch.object(work_node_lifecycle, "runner_may_still_run", return_value=False)]:
                stack.enter_context(p)
            status = await _stop(comp_bio_user, node_id)
    row = await _fresh(node_id)
    assert not _vm_deletes(cloud, fake)
    assert status != "stopped" and row.sync_private_key


@pytest.mark.asyncio
async def test_a_gce_reply_is_never_bound_once_its_recorded_operation_changed(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config
):
    """Round 16 item 2: the GCE answer records its insert operation with the request; the operation recorded
    there changes before the bind. The bind compares the whole answered request: nothing is bound or published."""
    from app.database import async_session_factory
    from app.platform.work_node_journal import read_journal
    from app.services import work_node_records

    fake = FakeGce()
    async with _cloud(session, "gcp", fake):
        real_bind = work_node_records.bind_instance
        seen: list = []

        async def change_then_bind(*args, **kwargs):
            if kwargs.get("request") is not None:
                seen.append(kwargs["request"])
                async with async_session_factory() as db:
                    await db.execute(
                        text(
                            "UPDATE compute_sessions SET provider_metadata = jsonb_set(provider_metadata, "
                            "'{launch_journal,requests,0,operation}', '\"operation-someone-else\"') WHERE id = :id"
                        ),
                        {"id": kwargs["node_id"]},
                    )
                    await db.commit()
            return await real_bind(*args, **kwargs)

        with (
            patch.object(work_node_records, "bind_instance", side_effect=change_then_bind),
            patch("app.services.work_node_lifecycle.start_readiness") as readiness,
        ):
            node_id = await _launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
    row = await _fresh(node_id)
    assert seen and seen[0].get("operation"), "the answer recorded its operation"
    (request,) = read_journal(row.provider_metadata).requests
    assert request.operation == "operation-someone-else"
    assert row.gce_instance_name is None and row.provider_instance_id is None
    readiness.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("which", ["control", "removed", "changed"])
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
async def test_readiness_resumed_after_a_restart_verifies_the_machine_the_launch_requested(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud, which
):
    """Round 16 item 3: the launch's VM is oversized, and its recorded allocation is removed or changed to match
    it before readiness resumes after a restart. The requested allocation is part of the launch's contract:
    readiness never publishes access (the unchanged, correctly sized launch does, so the path is real)."""
    from app.database import async_session_factory
    from app.services import work_node_lifecycle

    fake: Any = FakeEc2() if cloud == "aws" else FakeGce()
    async with _cloud(session, cloud, fake) as adapter:
        with patch("app.services.work_node_lifecycle.start_readiness"):
            node_id = await _launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        oversized = "m5.24xlarge" if cloud == "aws" else "n2-standard-80"
        if cloud == "aws":
            (iid,) = fake.instances
            if which != "control":
                fake.instances[iid]["InstanceType"] = oversized
            fake.boot(iid, "34.0.0.7")
        else:
            ((zone, name),) = fake.instances
            if which != "control":
                fake.instances[(zone, name)].machine_type = f"zones/{zone}/machineTypes/{oversized}"
            fake.boot(zone, name, "34.0.0.7")
        if which != "control":
            change = (
                "provider_metadata #- '{allocation}'"
                if which == "removed"
                else f"jsonb_set(provider_metadata, '{{allocation,native_type}}', '\"{oversized}\"')"
            )
            async with async_session_factory() as db:
                await db.execute(
                    text(f"UPDATE compute_sessions SET provider_metadata = {change} WHERE id = :id"), {"id": node_id}
                )
                await db.commit()
        with patch.object(work_node_lifecycle, "runner_may_still_run", return_value=False):
            for _ in range(2):
                await work_node_lifecycle.advance_launches(adapter, async_session_factory)
                for task in await _readiness_tasks():
                    await asyncio.wait_for(task, 10)
    row = await _fresh(node_id)
    if which == "control":
        assert row.status == "running" and row.access_url
    else:
        assert row.status != "running" and row.access_url is None


@pytest.mark.asyncio
@pytest.mark.parametrize("which", ["no_target", "no_version", "no_journal", "no_attempt", "bad_time"])
@pytest.mark.parametrize("bound", [False, True], ids=["unbound", "bound"])
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
async def test_a_launch_whose_journal_cannot_be_read_fails_unresolved_at_its_window(
    session,
    comp_bio_user,
    seed_environment,
    seed_project,
    seed_session_credentials,
    seed_platform_config,
    cloud,
    bound,
    which,
):
    """Round 16 item 4: a modern journal loses its target or version, and its launch's readiness window passes.
    The heartbeat applies the same unresolved-launch deadline: the node fails (it no longer holds admission),
    keeps its credentials and keeps its recorded evidence exactly as it was; nothing is sent or deleted."""
    from datetime import datetime, timedelta, timezone

    from app.database import async_session_factory
    from app.services import work_node_lifecycle
    from app.services.work_node_lifecycle import Placed

    fake: Any = FakeEc2() if cloud == "aws" else FakeGce()
    async with _cloud(session, cloud, fake) as adapter:
        placed = (
            None if bound else patch.object(work_node_lifecycle, "place", AsyncMock(return_value=Placed("uncertain")))
        )
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch("app.services.work_node_lifecycle.start_readiness"))
            if placed is not None:
                stack.enter_context(placed)
            node_id = await _launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        await _change_contract(node_id, which)
        long_ago = datetime.now(timezone.utc) - timedelta(hours=3)
        async with async_session_factory() as db:
            await db.execute(
                text("UPDATE compute_sessions SET created_at = :t WHERE id = :id"), {"t": long_ago, "id": node_id}
            )
            await db.commit()
        before = ((await _fresh(node_id)).provider_metadata or {}).get("launch_journal")
        sent = len(_sends(cloud, fake))
        with patch.object(work_node_lifecycle, "runner_may_still_run", return_value=False):
            await work_node_lifecycle.advance_launches(adapter, async_session_factory)
    row = await _fresh(node_id)
    assert row.status == "failed", row.status
    assert row.sync_private_key and row.access_url is None
    assert (row.provider_metadata or {}).get("launch_journal") == before
    assert len(_sends(cloud, fake)) == sent and not _vm_deletes(cloud, fake)


async def _competing_attempt(node_id, *, started_ago, attempts: int = 0) -> None:
    """Another worker's Stop of the node: its claim gone stale, its attempt started ``started_ago``."""
    from datetime import datetime, timezone

    from app.database import async_session_factory
    from app.services.work_node_service import STOP_CLAIM_TTL

    now = datetime.now(timezone.utc)
    async with async_session_factory() as db:
        await db.execute(
            text(
                "UPDATE compute_sessions SET status = 'stopping', stop_claimed_at = :stale, stop_attempts = :n, "
                "provider_metadata = jsonb_set(provider_metadata, '{stop}', CAST(:stop AS jsonb), true) WHERE id = :id"
            ),
            {
                "stale": now - STOP_CLAIM_TTL * 2,
                "n": attempts,
                "stop": json.dumps({"attempt": {"id": "earlier", "started_at": (now - started_ago).isoformat()}}),
                "id": node_id,
            },
        )
        await db.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("attempt", ["in_time", "expired"])
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
async def test_a_stop_decides_its_takeover_from_the_row_its_claim_replaced(
    session,
    comp_bio_user,
    seed_environment,
    seed_project,
    seed_session_credentials,
    seed_platform_config,
    cloud,
    attempt,
):
    """Round 16 item 5: the Stop reads a running node; before its claim, another worker's Stop began (its claim
    then went stale). The claim write itself says what it replaced: an attempt still in its time is resumed
    (never given fresh time), and one past its time is counted as a failed attempt first."""
    from datetime import timedelta

    from app.services import work_node_lifecycle
    from app.services.work_node_service import WorkNodeService
    from app.services.work_node_stop import ATTEMPT_BUDGET

    fake: Any = FakeEc2() if cloud == "aws" else FakeGce()
    async with _cloud(session, cloud, fake):
        node_id = await _launched_vm(
            session, cloud, fake, comp_bio_user, seed_environment["ready_version"].id, seed_project.id
        )
        real_claim = WorkNodeService._claim_stop
        ago = timedelta(minutes=1) if attempt == "in_time" else ATTEMPT_BUDGET * 2

        async def compete_then_claim(db, node):
            await _competing_attempt(node_id, started_ago=ago)
            return await real_claim(db, node)

        stored: list = []
        from app.services import work_node_stop

        real_store = work_node_stop.StopClaim.store

        async def store(self, state, **kw):
            stored.append(dict(state.get("attempt") or {}))
            return await real_store(self, state, **kw)

        with contextlib.ExitStack() as stack:
            for p in [
                *_saved_then(),
                patch.object(work_node_lifecycle, "runner_may_still_run", return_value=False),
                patch.object(WorkNodeService, "_claim_stop", AsyncMock(side_effect=compete_then_claim)),
                patch.object(work_node_stop.StopClaim, "store", store),
            ]:
                stack.enter_context(p)
            await _stop(comp_bio_user, node_id)
    row = await _fresh(node_id)
    begun = stored[0]
    if attempt == "in_time":
        assert begun.get("id") == "earlier" and begun.get("resumed") == 1, begun
        assert row.stop_attempts in (0, None)
    else:
        assert begun.get("id") != "earlier", begun
        assert row.stop_attempts == 1  # the expired attempt was counted before the new one began


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["launch_identity", "notebook_session"])
async def test_an_expired_attempt_is_counted_only_on_the_row_and_binding_the_stop_claimed(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, change
):
    """Round 16 item 6: after the takeover claim, the row's launch identity changes (or the row becomes a notebook
    session) before the expired attempt is counted. The count is one of the Stop's guarded writes: nothing is
    counted and the attempt is not marked finished."""

    from app.database import async_session_factory
    from app.services import work_node_lifecycle, work_node_service
    from app.services.work_node_stop import ATTEMPT_BUDGET

    fake = FakeEc2()
    async with _cloud(session, "aws", fake):
        node_id = await _launched_vm(
            session, "aws", fake, comp_bio_user, seed_environment["ready_version"].id, seed_project.id
        )
        await _competing_attempt(node_id, started_ago=ATTEMPT_BUDGET * 2)
        sql = {
            "launch_identity": "UPDATE compute_sessions SET launch_attempt_id = 'another-attempt' WHERE id = :id",
            "notebook_session": "UPDATE compute_sessions SET session_type = 'notebook' WHERE id = :id",
        }[change]
        real_claim = work_node_service.WorkNodeService._claim_stop

        async def change_then_claim(db, node, **kw):
            # The count is part of the claim's own guarded write: a row changed after it was selected is never
            # claimed, so nothing is counted.
            async with async_session_factory() as other:
                await other.execute(text(sql), {"id": node_id})
                await other.commit()
            return await real_claim(db, node, **kw)

        with contextlib.ExitStack() as stack:
            for p in [
                *_saved_then(),
                patch.object(work_node_lifecycle, "runner_may_still_run", return_value=False),
                patch.object(work_node_service.WorkNodeService, "_claim_stop", side_effect=change_then_claim),
            ]:
                stack.enter_context(p)
            with contextlib.suppress(Exception):
                await _stop(comp_bio_user, node_id)
    row = await _fresh(node_id)
    earlier = (row.provider_metadata.get("stop") or {}).get("attempt") or {}
    # The interrupted attempt is left exactly as it was: never counted, finished or marked expired.
    assert earlier.get("id") == "earlier" and not earlier.get("finished") and not earlier.get("expired")
    from app.models.audit_log import AuditLog

    expired = (
        await session.execute(select(AuditLog).where(AuditLog.entity_id == node_id, AuditLog.action == "stop_failed"))
    ).scalars()
    assert not [a for a in expired if (a.details_json or {}).get("reason") == "attempt_expired"]
    if change == "notebook_session":
        assert row.stop_attempts == 0  # no Stop write lands on a row that is not a Work Node
    assert not _vm_deletes("aws", fake)


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
async def test_a_reply_whose_request_changed_before_the_bind_is_never_recovered_into_access_or_release(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud
):
    """Round 17 item 4: the answered request's ClientToken (EC2) or insert operation (GCE) is changed before the
    bind, which is refused. Neither the following discovery passes nor a Stop recover the VM through the changed
    request: settlement requires the VM to be correlated with that request's own token or operation, so no
    access is published, nothing is deleted and the key is kept."""
    from app.database import async_session_factory
    from app.services import work_node_lifecycle, work_node_records

    field = "idempotency" if cloud == "aws" else "operation"
    fake: Any = FakeEc2() if cloud == "aws" else FakeGce()
    async with _cloud(session, cloud, fake) as adapter:
        real_bind = work_node_records.bind_instance

        async def change_then_bind(*args, **kwargs):
            if kwargs.get("request") is not None:
                async with async_session_factory() as db:
                    await db.execute(
                        text(
                            "UPDATE compute_sessions SET provider_metadata = jsonb_set(provider_metadata, "
                            f"'{{launch_journal,requests,0,{field}}}', '\"someone-else\"') WHERE id = :id"
                        ),
                        {"id": kwargs["node_id"]},
                    )
                    await db.commit()
            return await real_bind(*args, **kwargs)

        with (
            patch.object(work_node_records, "bind_instance", side_effect=change_then_bind),
            patch("app.services.work_node_lifecycle.start_readiness"),
        ):
            node_id = await _launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        assert (await _fresh(node_id)).gce_instance_name is None, "the changed request's reply was not bound"
        if cloud == "aws":
            (iid,) = fake.instances
            fake.boot(iid, "34.0.0.7")
        else:
            ((zone, name),) = fake.instances
            fake.boot(zone, name, "34.0.0.7")
        with patch.object(work_node_lifecycle, "runner_may_still_run", return_value=False):
            for _ in range(2):
                await work_node_lifecycle.advance_launches(adapter, async_session_factory)
                for task in await _readiness_tasks():
                    await asyncio.wait_for(task, 10)
        row = await _fresh(node_id)
        assert row.status != "running" and row.access_url is None
        await _seed(session, working_bucket_name="bioaf-working")
        with contextlib.ExitStack() as stack:
            for p in [*_saved_then(), patch.object(work_node_lifecycle, "runner_may_still_run", return_value=False)]:
                stack.enter_context(p)
            status = await _stop(comp_bio_user, node_id)
    row = await _fresh(node_id)
    assert not _vm_deletes(cloud, fake)
    assert status != "stopped" and row.sync_private_key


@pytest.mark.asyncio
async def test_a_negative_settlement_applies_only_to_the_evidence_it_read(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config
):
    """Round 17 item 5: while a GCE settlement reads, the request is recorded answered `created` with the VM's
    immutable ID; the settlement then answers "none". Its result is applied only to the evidence it read: the
    launch is not failed as having made nothing, and its discovery is not ended."""
    from google.api_core.exceptions import DeadlineExceeded

    from app.database import async_session_factory
    from app.platform.work_node_inventory import LaunchOutcome
    from app.platform.work_node_journal import read_journal
    from app.services import work_node_lifecycle

    gce = FakeGce(zone_behaviors={"us-central1-b": ("made", DeadlineExceeded("no answer"))})
    async with _cloud(session, "gcp", gce) as adapter:
        with patch("app.services.work_node_lifecycle.start_readiness"):
            node_id = await _launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        ((zone, name),) = gce.instances
        vm_id = str(gce.instances[(zone, name)].id)
        assert (await _fresh(node_id)).gce_instance_name is None

        async def answered_while_settling(*args, **kwargs):
            async with async_session_factory() as db:
                await db.execute(
                    text(
                        "UPDATE compute_sessions SET provider_metadata = jsonb_set(jsonb_set(provider_metadata, "
                        "'{launch_journal,requests,0,state}', '\"created\"'), '{launch_journal,requests,0,instance_id}', "
                        "to_jsonb(CAST(:iid AS text))) WHERE id = :id"
                    ),
                    {"iid": vm_id, "id": node_id},
                )
                await db.commit()
            return LaunchOutcome("none")

        with (
            patch.object(work_node_lifecycle, "runner_may_still_run", return_value=False),
            patch.object(adapter, "launch_facts", launch_facts_mock(side_effect=answered_while_settling)),
        ):
            await work_node_lifecycle.advance_launches(adapter, async_session_factory)
    row = await _fresh(node_id)
    assert adapter is not None
    assert row.status == "starting", (row.status, row.failure_message)
    journal = read_journal(row.provider_metadata)
    assert journal is not None and not (journal.discovery.ended or "").endswith("none")
    assert journal.requests[0].instance_id == vm_id


@pytest.mark.asyncio
async def test_an_expired_claim_never_counts_an_attempt(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config
):
    """Round 17 item 7: the Stop's claim is no longer live (past the takeover window) when the expired attempt
    would be counted. The count uses the same live-claim guard as every Stop write: nothing is counted and the
    attempt is not marked finished."""

    from app.services import work_node_lifecycle, work_node_service
    from app.services.work_node_stop import ATTEMPT_BUDGET

    fake = FakeEc2()
    async with _cloud(session, "aws", fake):
        node_id = await _launched_vm(
            session, "aws", fake, comp_bio_user, seed_environment["ready_version"].id, seed_project.id
        )
        await _competing_attempt(node_id, started_ago=ATTEMPT_BUDGET * 2)
        real_claim = work_node_service.WorkNodeService._claim_stop

        from app.database import async_session_factory

        async def claim_while_live(db, node, **kwargs):
            # The competing Stop's claim is live again when this one would claim: the count is part of the claim's
            # own write (one statement), so nothing lands.
            async with async_session_factory() as other:
                await other.execute(
                    text("UPDATE compute_sessions SET stop_claimed_at = now() WHERE id = :id"), {"id": node_id}
                )
                await other.commit()
            return await real_claim(db, node, **kwargs)

        with contextlib.ExitStack() as stack:
            for p in [
                *_saved_then(),
                patch.object(work_node_lifecycle, "runner_may_still_run", return_value=False),
                patch.object(
                    work_node_service.WorkNodeService,
                    "_claim_stop",
                    AsyncMock(side_effect=claim_while_live),
                ),
            ]:
                stack.enter_context(p)
            with contextlib.suppress(Exception):
                await _stop(comp_bio_user, node_id)
    row = await _fresh(node_id)
    earlier = ((row.provider_metadata or {}).get("stop") or {}).get("attempt") or {}
    assert row.stop_attempts == 0
    assert not (earlier.get("id") == "earlier" and earlier.get("finished"))


async def _until(check, timeout: float = 15.0) -> None:
    async def poll():
        while not await check():
            await asyncio.sleep(0.05)

    await asyncio.wait_for(poll(), timeout)


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
async def test_a_heartbeat_decision_on_a_stale_reservation_never_fails_a_launch_that_bound_since(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud
):
    """Round 18 item 1, with separate PostgreSQL sessions and barriers: another process's heartbeat reads the
    reservation before its first request (nothing outstanding); the launch then sends and binds its VM; the
    heartbeat resumes on its earlier read. Its failure is guarded by the evidence it read: the bound launch is
    never failed as having made nothing."""
    from app.database import async_session_factory
    from app.services import work_node_lifecycle

    fake: Any = FakeEc2() if cloud == "aws" else FakeGce()
    async with _cloud(session, cloud, fake) as adapter:
        gate = asyncio.Event()
        seen: dict = {}
        real_place = work_node_lifecycle.place
        real_settle_without = work_node_lifecycle._settle_without_vm

        async def gated_place(adapter_, session_factory, **kw):
            seen["node_id"] = kw["node_id"]
            await gate.wait()  # held until the heartbeat has read the reservation
            return await real_place(adapter_, session_factory, **kw)

        async def bound(node_id) -> bool:
            return bool((await _fresh(node_id)).gce_instance_name)

        async def stale_settle(session_factory, node, journal):
            assert not journal.requests  # the heartbeat's read: nothing sent yet
            gate.set()
            await _until(lambda: bound(node.id))  # the launch sent and bound meanwhile
            return await real_settle_without(session_factory, node, journal)

        with (
            patch.object(work_node_lifecycle, "place", side_effect=gated_place),
            patch("app.services.work_node_lifecycle.start_readiness"),
        ):
            launch = asyncio.create_task(_launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id))
            await _until(lambda: asyncio.sleep(0, result="node_id" in seen))
            # Another process's heartbeat: it cannot see this one's in-flight launch.
            with (
                patch.object(work_node_lifecycle, "sender_may_still_run", return_value=False),
                patch.object(work_node_lifecycle, "_settle_without_vm", side_effect=stale_settle),
            ):
                await work_node_lifecycle.advance_launches(adapter, async_session_factory)
            await asyncio.wait_for(launch, 30)
    row = await _fresh(seen["node_id"])
    assert row.gce_instance_name and row.status == "starting", (row.status, row.failure_message)
    assert row.sync_private_key


@pytest.mark.asyncio
@pytest.mark.parametrize("bound", [True, False], ids=["bound", "unbound"])
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
async def test_a_launch_left_by_a_replaced_container_is_recovered_within_its_window(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud, bound
):
    """Round 18 item 2: the launch's sender (and its readiness observer) ran in a container that was replaced;
    nothing proves that process ended. That uncertainty never outlasts the launch's own bounds: 75 minutes on,
    the heartbeat releases admission through the existing failure state, keeping the keys, never deleting."""
    from datetime import timedelta

    from google.api_core.exceptions import DeadlineExceeded

    from app.database import async_session_factory
    from app.services import work_node_lifecycle

    if cloud == "aws":
        fake: Any = FakeEc2()
    else:
        fake = FakeGce(zone_behaviors={} if bound else {"us-central1-b": ("made", DeadlineExceeded("no answer"))})
    # The launch ran in the replaced container: it recorded that container as its sender and observer.
    foreign = {"container_id": "replaced", "container_start": "boot:1", "pid": 7}
    async with _cloud(session, cloud, fake) as adapter:
        with (
            patch("app.services.work_node_lifecycle.start_readiness"),
            patch("app.services.work_node_service.launch_runner", return_value=foreign),
        ):
            if cloud == "aws" and not bound:
                real_send = adapter.send_request

                async def lost_reply(vm_spec, placement, **kw):
                    await real_send(vm_spec, placement, **kw)  # made, its answer lost
                    from app.platform.work_node_inventory import RequestOutcome

                    return RequestOutcome("uncertain", detail="ReadTimeoutError")

                with patch.object(adapter, "send_request", side_effect=lost_reply):
                    node_id = await _launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
            else:
                node_id = await _launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        if bound:
            async with async_session_factory() as db:
                await db.execute(
                    text(
                        "UPDATE compute_sessions SET provider_metadata = jsonb_set(provider_metadata, "
                        "'{launch_journal,readiness_runner}', CAST(:r AS jsonb)) WHERE id = :id"
                    ),
                    {"r": json.dumps(foreign), "id": node_id},
                )
                await db.commit()
        row = await _fresh(node_id)
        assert bool(row.gce_instance_name) == bound
        later = work_node_lifecycle._now() + timedelta(minutes=75)
        with patch.object(work_node_lifecycle, "_now", return_value=later):
            for _ in range(2):
                await work_node_lifecycle.advance_launches(adapter, async_session_factory)
                for task in await _readiness_tasks():
                    await asyncio.wait_for(task, 10)  # a taken-over observer, already past the window
    row = await _fresh(node_id)
    assert row.status == "failed", (row.status, row.failure_message)
    assert row.sync_private_key and row.access_url is None
    assert not _vm_deletes(cloud, fake)


@pytest.mark.asyncio
@pytest.mark.parametrize("when", ["removed_before_bind", "replaced_after_bind"])
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
async def test_a_request_whose_correlation_was_removed_or_replaced_never_authorizes_access_or_release(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud, when
):
    """Round 18 item 3: the answered request's ClientToken (EC2) or insert operation (GCE) is removed before the
    bind, or replaced right after it. One correlation decision covers the bind, recovery and every later
    authorization: no access is published, nothing is deleted and the key is kept."""
    from app.database import async_session_factory
    from app.services import work_node_lifecycle, work_node_records

    field = "idempotency" if cloud == "aws" else "operation"
    fake: Any = FakeEc2() if cloud == "aws" else FakeGce()
    change = (
        f"provider_metadata #- '{{launch_journal,requests,0,{field}}}'"
        if when == "removed_before_bind"
        else f"jsonb_set(provider_metadata, '{{launch_journal,requests,0,{field}}}', '\"someone-else\"')"
    )

    async def apply(node_id):
        async with async_session_factory() as db:
            await db.execute(
                text(f"UPDATE compute_sessions SET provider_metadata = {change} WHERE id = :id"), {"id": node_id}
            )
            await db.commit()

    async with _cloud(session, cloud, fake) as adapter:
        real_bind = work_node_records.bind_instance

        async def around_bind(*args, **kwargs):
            if kwargs.get("request") is not None and when == "removed_before_bind":
                await apply(kwargs["node_id"])
            doc = await real_bind(*args, **kwargs)
            if doc and when == "replaced_after_bind":
                await apply(kwargs["node_id"])
            return doc

        with patch.object(work_node_records, "bind_instance", side_effect=around_bind):
            node_id = await _launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
            if cloud == "aws":
                (iid,) = fake.instances
                fake.boot(iid, "34.0.0.7")
            else:
                ((zone, name),) = fake.instances
                fake.boot(zone, name, "34.0.0.7")
            with patch.object(work_node_lifecycle, "runner_may_still_run", return_value=False):
                for _ in range(2):
                    await work_node_lifecycle.advance_launches(adapter, async_session_factory)
                    for task in await _readiness_tasks():
                        await asyncio.wait_for(task, 10)
        row = await _fresh(node_id)
        assert row.status != "running" and row.access_url is None
        await _seed(session, working_bucket_name="bioaf-working")
        with contextlib.ExitStack() as stack:
            for p in [*_saved_then(), patch.object(work_node_lifecycle, "runner_may_still_run", return_value=False)]:
                stack.enter_context(p)
            status = await _stop(comp_bio_user, node_id)
    row = await _fresh(node_id)
    assert not _vm_deletes(cloud, fake)
    assert status != "stopped" and row.sync_private_key


# -- Round 19 -----------------------------------------------------------------------------------------------


def _vm_of(cloud, fake):
    if cloud == "aws":
        (iid,) = fake.instances
        return iid
    ((zone, name),) = fake.instances
    return zone, name


def _boot(cloud, fake):
    if cloud == "aws":
        fake.boot(_vm_of(cloud, fake), "34.0.0.7")
    else:
        zone, name = _vm_of(cloud, fake)
        fake.boot(zone, name, "34.0.0.7")


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["refused_naming_the_vm", "emptied"])
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
async def test_lost_or_contradictory_request_history_never_reads_as_nothing_launched(
    session,
    comp_bio_user,
    seed_environment,
    seed_project,
    seed_session_credentials,
    seed_platform_config,
    cloud,
    change,
):
    """Round 19 item 1: the VM was made; before the bind, its request is recorded `refused` while still naming
    the VM, or the request list is emptied. Discovery, key replacement and a Stop all read that as unresolved:
    nothing reports the launch as never made, the key is not replaced, the Stop never records `stopped` or
    discards the sync key, and the VM is never left behind as released."""
    from app.database import async_session_factory
    from app.exceptions import ConflictError
    from app.services import work_node_lifecycle, work_node_records
    from app.services.session_credential_service import SessionCredentialService

    sql = {
        "refused_naming_the_vm": "jsonb_set(provider_metadata, '{launch_journal,requests,0,state}', '\"refused\"')",
        "emptied": "jsonb_set(provider_metadata, '{launch_journal,requests}', '[]')",
    }[change]
    fake: Any = FakeEc2() if cloud == "aws" else FakeGce()
    async with _cloud(session, cloud, fake) as adapter:
        real_bind = work_node_records.bind_instance

        async def change_then_bind(*args, **kwargs):
            if kwargs.get("request") is not None:
                async with async_session_factory() as db:
                    await db.execute(
                        text(f"UPDATE compute_sessions SET provider_metadata = {sql} WHERE id = :id"),
                        {"id": kwargs["node_id"]},
                    )
                    await db.commit()
            return await real_bind(*args, **kwargs)

        with (
            patch.object(work_node_records, "bind_instance", side_effect=change_then_bind),
            patch("app.services.work_node_lifecycle.start_readiness"),
        ):
            node_id = await _launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        _boot(cloud, fake)
        with patch.object(work_node_lifecycle, "runner_may_still_run", return_value=False):
            await work_node_lifecycle.advance_launches(adapter, async_session_factory)
        row = await _fresh(node_id)
        assert row.failure_message != work_node_lifecycle.NOTHING_CREATED_MESSAGE
        with (
            patch("app.services.work_node_lifecycle.runner_may_still_run", return_value=False),
            patch("app.services.session_credential_service.get_work_node_adapter", return_value=adapter),
        ):
            async with async_session_factory() as db:
                with pytest.raises(ConflictError):
                    await SessionCredentialService.assert_key_replaceable(
                        db, comp_bio_user.id, comp_bio_user.organization_id
                    )
        await _seed(session, working_bucket_name="bioaf-working")
        with contextlib.ExitStack() as stack:
            for p in [*_saved_then(), patch.object(work_node_lifecycle, "runner_may_still_run", return_value=False)]:
                stack.enter_context(p)
            status = await _stop(comp_bio_user, node_id)
    row = await _fresh(node_id)
    assert status != "stopped" and row.status != "stopped"
    assert row.sync_private_key


@pytest.mark.asyncio
@pytest.mark.parametrize("then", ["readiness", "stop"])
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
async def test_a_stale_discovery_round_never_invalidates_the_launch_that_bound_meanwhile(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud, then
):
    """Round 19 item 2, separate sessions and barriers: another process's heartbeat reads the launch while its
    request is outstanding; the launch then completes and binds; the heartbeat resumes its discovery round on its
    earlier read. Its claim is guarded by that evidence: nothing is written, readiness publishes access (or a
    Stop releases normally)."""
    from app.database import async_session_factory
    from app.services import work_node_lifecycle

    fake: Any = FakeEc2() if cloud == "aws" else FakeGce()
    async with _cloud(session, cloud, fake) as adapter:
        gate = asyncio.Event()
        seen: dict = {}
        real_send = adapter.send_request
        real_claim = work_node_lifecycle._claim_discovery_round

        async def gated_send(vm_spec, placement, **kw):
            seen["node_id"] = int(vm_spec["session_id"])
            await gate.wait()  # held until the heartbeat has read the outstanding request
            outcome = await real_send(vm_spec, placement, **kw)
            _boot(cloud, fake)
            return outcome

        async def bound(node_id) -> bool:
            return bool((await _fresh(node_id)).provider_instance_id)

        async def stale_claim(session_factory, node, journal, now):
            assert journal.requests and journal.requests[0].state == "requested"
            gate.set()
            await _until(lambda: bound(node.id))
            seen["claimed"] = await real_claim(session_factory, node, journal, now)
            return seen["claimed"]

        with patch.object(adapter, "send_request", side_effect=gated_send):
            launch = asyncio.create_task(_launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id))
            await _until(lambda: asyncio.sleep(0, result="node_id" in seen))
            with (
                patch.object(work_node_lifecycle, "sender_may_still_run", return_value=False),
                patch.object(work_node_lifecycle, "_claim_discovery_round", side_effect=stale_claim),
            ):
                await work_node_lifecycle.advance_launches(adapter, async_session_factory)
            await asyncio.wait_for(launch, 30)
        node_id = seen["node_id"]
        assert not seen["claimed"]  # the stale round claimed nothing
        if then == "readiness":
            for task in await _readiness_tasks():
                await asyncio.wait_for(task, 10)
            row = await _fresh(node_id)
            assert row.status == "running" and row.access_url
            return
        for task in await _readiness_tasks():
            task.cancel()
        await _seed(session, working_bucket_name="bioaf-working")
        with contextlib.ExitStack() as stack:
            for p in [*_saved_then(), patch.object(work_node_lifecycle, "runner_may_still_run", return_value=False)]:
                stack.enter_context(p)
            status = await _stop(comp_bio_user, node_id)
    row = await _fresh(node_id)
    assert (status, row.stop_failure) == ("stopped", None)
    assert _vm_deletes(cloud, fake)


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
async def test_a_failed_bind_handler_never_fails_a_launch_the_heartbeat_recovered(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud
):
    """Round 19 item 3: the launch's own bind raises; before its handler records the failure, the heartbeat
    recovers the VM and binds it. The handler's failure is guarded: the recovered launch is not failed."""
    from app.database import async_session_factory
    from app.services import work_node_lifecycle, work_node_records

    fake: Any = FakeEc2() if cloud == "aws" else FakeGce()
    async with _cloud(session, cloud, fake) as adapter:
        real_bind = work_node_records.bind_instance
        calls: list = []

        async def raise_after_recovery(*args, **kwargs):
            calls.append(kwargs.get("request") is not None)
            if len(calls) == 1:
                with patch.object(work_node_lifecycle, "sender_may_still_run", return_value=False):
                    await work_node_lifecycle.advance_launches(adapter, async_session_factory)
                raise RuntimeError("connection reset during the bind")
            return await real_bind(*args, **kwargs)

        with (
            patch.object(work_node_records, "bind_instance", side_effect=raise_after_recovery),
            patch("app.services.work_node_lifecycle.start_readiness"),
        ):
            node_id = await _launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
    row = await _fresh(node_id)
    assert len(calls) >= 2, "the heartbeat bound the VM"
    assert row.gce_instance_name and row.status == "starting", (row.status, row.failure_message)


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
async def test_a_simulated_launch_publishes_access_only_on_its_recorded_answer(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud
):
    """Round 19 item 3: a simulated (local mode) launch's recorded answer is removed right after its bind. Its
    immediate publication is guarded like readiness: it never becomes `running`."""
    from app.adapters.work_nodes.gce import GCEWorkNodeProvider
    from app.database import async_session_factory
    from app.services import work_node_records

    cls = Ec2WorkNodeProvider if cloud == "aws" else GCEWorkNodeProvider
    local = build_mode_adapter(cls, session_factory=async_session_factory, mode=ComputeMode.LOCAL)
    fake: Any = FakeEc2() if cloud == "aws" else FakeGce()
    async with _cloud(session, cloud, fake):
        real_bind = work_node_records.bind_instance

        async def bind_then_remove_answer(*args, **kwargs):
            doc = await real_bind(*args, **kwargs)
            if doc:
                async with async_session_factory() as db:
                    await db.execute(
                        text(
                            "UPDATE compute_sessions SET provider_metadata = provider_metadata "
                            "#- '{launch_journal,answer}' WHERE id = :id"
                        ),
                        {"id": kwargs["node_id"]},
                    )
                    await db.commit()
            return doc

        with (
            patch("app.services.work_node_service.get_work_node_adapter", return_value=local),
            patch.object(work_node_records, "bind_instance", side_effect=bind_then_remove_answer),
        ):
            node_id = await _launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
    row = await _fresh(node_id)
    assert row.gce_instance_name, "the simulated launch bound"
    assert row.status != "running" and row.access_url is None


@pytest.mark.asyncio
@pytest.mark.parametrize("bound", [True, False], ids=["bound", "unbound"])
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
async def test_a_replaced_containers_launch_is_taken_over_inside_its_original_window(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud, bound
):
    """Round 19 item 4: the launch's sender and observer ran in a container that was replaced. Inside the
    launch's original window (two or three minutes on, not at its end) the heartbeat takes the stale observer
    over (a bound launch becomes `running` on a healthy VM) or settles the unbound launch (its VM is bound)."""
    from datetime import timedelta

    from google.api_core.exceptions import DeadlineExceeded

    from app.platform.work_node_inventory import RequestOutcome
    from app.database import async_session_factory
    from app.services import work_node_lifecycle

    fake: Any = (
        FakeEc2()
        if cloud == "aws"
        else FakeGce(zone_behaviors={} if bound else {"us-central1-b": ("made", DeadlineExceeded("no answer"))})
    )
    # The replaced container held the backend registration it made at startup; this container's committed registration
    # replaced it (the authoritative handoff, round 34: never elapsed time or another container's PID).
    foreign = {"container_id": "replaced", "container_start": "boot:1", "pid": 7, "generation": "replaced-backend"}
    async with _cloud(session, cloud, fake) as adapter:
        with (
            patch("app.services.work_node_lifecycle.start_readiness"),
            patch("app.services.work_node_service.launch_runner", return_value=foreign),
        ):
            if cloud == "aws" and not bound:
                real_send = adapter.send_request

                async def lost_reply(vm_spec, placement, **kw):
                    await real_send(vm_spec, placement, **kw)
                    return RequestOutcome("uncertain", detail="ReadTimeoutError")

                with patch.object(adapter, "send_request", side_effect=lost_reply):
                    node_id = await _launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
            else:
                node_id = await _launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        _boot(cloud, fake)
        assert bool((await _fresh(node_id)).gce_instance_name) == bound
        later = work_node_lifecycle._now() + timedelta(minutes=2 if bound else 3)
        with (
            patch.object(work_node_lifecycle, "_now", return_value=later),
            patch.object(work_node_lifecycle, "_REGISTERED_BACKEND", {"generation": "this-backend"}),
        ):
            for _ in range(2):
                await work_node_lifecycle.advance_launches(adapter, async_session_factory)
                for task in await _readiness_tasks():
                    await asyncio.wait_for(task, 10)
    row = await _fresh(node_id)
    assert row.gce_instance_name, "the launch's VM is bound"
    if bound:
        assert row.status == "running" and row.access_url, (row.status, row.failure_message)
    else:
        assert row.status in ("starting", "running"), (row.status, row.failure_message)
    assert row.sync_private_key


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", ["empty", "without_correlation"])
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
async def test_an_incomplete_recorded_answer_never_authorizes_access_or_release(
    session,
    comp_bio_user,
    seed_environment,
    seed_project,
    seed_session_credentials,
    seed_platform_config,
    cloud,
    answer,
):
    """Round 19 item 5: right after the bind its recorded answer becomes `{}`, or loses its correlation field.
    The answer must be exactly the created request: no access is published, nothing is deleted, the key is
    kept."""
    from app.database import async_session_factory
    from app.services import work_node_lifecycle, work_node_records

    field = "instance_id" if cloud == "aws" else "operation"
    sql = {
        "empty": "jsonb_set(provider_metadata, '{launch_journal,answer}', '{}')",
        "without_correlation": f"provider_metadata #- '{{launch_journal,answer,{field}}}'",
    }[answer]
    fake: Any = FakeEc2() if cloud == "aws" else FakeGce()
    async with _cloud(session, cloud, fake) as adapter:
        real_bind = work_node_records.bind_instance

        async def bind_then_change(*args, **kwargs):
            doc = await real_bind(*args, **kwargs)
            if doc:
                async with async_session_factory() as db:
                    await db.execute(
                        text(f"UPDATE compute_sessions SET provider_metadata = {sql} WHERE id = :id"),
                        {"id": kwargs["node_id"]},
                    )
                    await db.commit()
            return doc

        with patch.object(work_node_records, "bind_instance", side_effect=bind_then_change):
            node_id = await _launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
            _boot(cloud, fake)
            with patch.object(work_node_lifecycle, "runner_may_still_run", return_value=False):
                for _ in range(2):
                    await work_node_lifecycle.advance_launches(adapter, async_session_factory)
                    for task in await _readiness_tasks():
                        await asyncio.wait_for(task, 10)
        row = await _fresh(node_id)
        assert row.status != "running" and row.access_url is None
        await _seed(session, working_bucket_name="bioaf-working")
        with contextlib.ExitStack() as stack:
            for p in [*_saved_then(), patch.object(work_node_lifecycle, "runner_may_still_run", return_value=False)]:
                stack.enter_context(p)
            status = await _stop(comp_bio_user, node_id)
    row = await _fresh(node_id)
    assert not _vm_deletes(cloud, fake)
    assert status != "stopped" and row.sync_private_key


# -- Round 20 -----------------------------------------------------------------------------------------------


def _contradict_the_reply(cloud, fake):
    """The provider's own evidence names another request or VM: the EC2 instance reports another ClientToken,
    the GCE insert operation names another VM (the VM under the name not readable at once)."""
    if cloud == "aws":
        real_make = fake._make

        def make(kwargs, token, subnet):
            inst = real_make(kwargs, token, subnet)
            inst["ClientToken"] = "someone-elses-token"
            return inst

        return [patch.object(fake, "_make", side_effect=make)]
    real_insert = fake.insert

    def insert(project, zone, instance_resource):
        operation = real_insert(project, zone, instance_resource)
        fake.operations[-1]["target_id"] = 9999  # another VM's immutable ID
        return operation

    fake.get_failures = 1
    return [patch.object(fake, "insert", side_effect=insert)]


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
async def test_the_initial_launch_and_recovery_require_the_same_provider_evidence(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud
):
    """Round 20 item 1: the provider's evidence contradicts the request (another ClientToken; an insert operation
    naming another VM). The initial reply applies the same verification recovery does: nothing is bound, no
    access is published, discovery binds nothing either, a Stop deletes nothing and the key is kept."""
    from app.database import async_session_factory
    from app.services import work_node_lifecycle

    fake: Any = FakeEc2() if cloud == "aws" else FakeGce()
    async with _cloud(session, cloud, fake) as adapter:
        with contextlib.ExitStack() as stack:
            for p in _contradict_the_reply(cloud, fake):
                stack.enter_context(p)
            node_id = await _launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        assert (await _fresh(node_id)).gce_instance_name is None, "the contradicted reply bound nothing"
        _boot(cloud, fake)
        with patch.object(work_node_lifecycle, "runner_may_still_run", return_value=False):
            for _ in range(2):
                await work_node_lifecycle.advance_launches(adapter, async_session_factory)
                for task in await _readiness_tasks():
                    await asyncio.wait_for(task, 10)
        row = await _fresh(node_id)
        assert row.gce_instance_name is None and row.status != "running" and row.access_url is None
        await _seed(session, working_bucket_name="bioaf-working")
        with contextlib.ExitStack() as stack:
            for p in [*_saved_then(), patch.object(work_node_lifecycle, "runner_may_still_run", return_value=False)]:
                stack.enter_context(p)
            status = await _stop(comp_bio_user, node_id)
    row = await _fresh(node_id)
    assert not _vm_deletes(cloud, fake)
    assert status != "stopped" and row.sync_private_key


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
async def test_a_request_marked_refused_without_any_refusal_evidence_never_releases_the_key(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud
):
    """Round 20 item 2: the provider made the VM and its reply was lost; only the request's state is changed to
    `refused` (no reason, no answer time, no ID). A refusal needs affirmative evidence: key replacement is
    refused, a Stop never records `stopped` or discards the key."""
    from app.database import async_session_factory
    from app.exceptions import ConflictError
    from app.platform.work_node_inventory import RequestOutcome
    from app.services import work_node_lifecycle
    from app.services.session_credential_service import SessionCredentialService

    fake: Any = FakeEc2() if cloud == "aws" else FakeGce()
    async with _cloud(session, cloud, fake) as adapter:
        real_send = adapter.send_request

        async def lost_reply(vm_spec, placement, **kw):
            await real_send(vm_spec, placement, **kw)
            return RequestOutcome("uncertain", detail="ReadTimeoutError")

        with (
            patch.object(adapter, "send_request", side_effect=lost_reply),
            patch("app.services.work_node_lifecycle.start_readiness"),
        ):
            node_id = await _launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        async with async_session_factory() as db:
            await db.execute(
                text(
                    "UPDATE compute_sessions SET provider_metadata = jsonb_set(provider_metadata, "
                    "'{launch_journal,requests,0,state}', '\"refused\"') WHERE id = :id"
                ),
                {"id": node_id},
            )
            await db.commit()
        with (
            patch("app.services.work_node_lifecycle.runner_may_still_run", return_value=False),
            patch("app.services.session_credential_service.get_work_node_adapter", return_value=adapter),
        ):
            async with async_session_factory() as db:
                with pytest.raises(ConflictError):
                    await SessionCredentialService.assert_key_replaceable(
                        db, comp_bio_user.id, comp_bio_user.organization_id
                    )
        with patch.object(work_node_lifecycle, "runner_may_still_run", return_value=False):
            status = await _stop(comp_bio_user, node_id)
    row = await _fresh(node_id)
    assert status != "stopped" and row.sync_private_key


@pytest.mark.asyncio
@pytest.mark.parametrize("which", ["sent_kept_list_emptied", "bad_seen_at"])
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
async def test_damaged_bookkeeping_is_unresolved_evidence_everywhere(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud, which
):
    """Round 20 items 2 and 3: a modern journal keeps its send count with its list emptied (and its version
    removed, so only the count marks it modern), or records an observer stamp that is not a time. Both are read
    the same way by every consumer: never legacy, never "nothing sent"; the launch fails unresolved at its
    window (it never stays `starting`) and keeps its key."""
    from datetime import timedelta

    from app.database import async_session_factory
    from app.services import work_node_lifecycle

    sql = {
        "sent_kept_list_emptied": "jsonb_set(provider_metadata #- '{launch_journal,version}' #- '{launch_journal,target}' "
        "#- '{launch_journal,reservation}' #- '{launch_journal,reserved_at}' #- '{launch_journal,answer}' #- '{allocation}', "
        "'{launch_journal,requests}', '[]')",
        "bad_seen_at": "jsonb_set(provider_metadata, '{launch_journal,readiness_runner}', "
        '\'{"process": "other", "seen_at": "not a time"}\')',
    }[which]
    fake: Any = FakeEc2() if cloud == "aws" else FakeGce()
    async with _cloud(session, cloud, fake) as adapter:
        with patch("app.services.work_node_lifecycle.start_readiness"):
            node_id = await _launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        async with async_session_factory() as db:
            await db.execute(
                text(f"UPDATE compute_sessions SET provider_metadata = {sql} WHERE id = :id"), {"id": node_id}
            )
            await db.commit()
        later = work_node_lifecycle._now() + timedelta(minutes=75)
        with patch.object(work_node_lifecycle, "_now", return_value=later):
            await work_node_lifecycle.advance_launches(adapter, async_session_factory)
    row = await _fresh(node_id)
    assert row.status == "failed", (row.status, row.failure_message)
    assert row.sync_private_key


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
async def test_a_displaced_readiness_observer_never_publishes_access(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud
):
    """Round 20 item 3: the original observer is paused; after its stamp went stale another observer takes it
    over; the original resumes. Its result is written only while it is the recorded observer: it publishes
    nothing."""
    from app.database import async_session_factory
    from app.services import work_node_lifecycle, work_node_records
    from app.services.work_node_service import launch_runner

    fake: Any = FakeEc2() if cloud == "aws" else FakeGce()
    async with _cloud(session, cloud, fake) as adapter:
        with patch("app.services.work_node_lifecycle.start_readiness"):
            node_id = await _launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        _boot(cloud, fake)
        binding = await work_node_lifecycle.recorded_binding(
            async_session_factory, node_id, comp_bio_user.organization_id
        )
        real_observe = adapter.observe_instance
        taken: list = []

        async def observe_then_displaced(b, **_kw):
            observation = await real_observe(b)
            if not taken:
                taken.append(True)
                # Another process took the stale observer over meanwhile (its own identity recorded).
                async with async_session_factory() as db:
                    await db.execute(
                        text(
                            "UPDATE compute_sessions SET provider_metadata = jsonb_set(provider_metadata, "
                            "'{launch_journal,readiness_runner}', '{\"process\": \"successor\"}') WHERE id = :id"
                        ),
                        {"id": node_id},
                    )
                    await db.commit()
            return observation

        real_renew = work_node_lifecycle._renew_observer
        renewals: list = []

        async def renew_once(*args, **kwargs):
            renewals.append(True)
            return True if len(renewals) == 1 else await real_renew(*args, **kwargs)

        with (
            patch.object(adapter, "observe_instance", side_effect=observe_then_displaced),
            patch.object(work_node_lifecycle, "_renew_observer", side_effect=renew_once),
        ):
            result = await work_node_lifecycle.observe_readiness(
                adapter,
                async_session_factory,
                node_id=node_id,
                org_id=comp_bio_user.organization_id,
                attempt_id=(await _fresh(node_id)).launch_attempt_id,
                binding=binding,
                deadline=work_node_lifecycle._now() + __import__("datetime").timedelta(minutes=5),
                ssh_username="u",
                allocation=None,
                observer=launch_runner(),  # the observer its launch committed
            )
    row = await _fresh(node_id)
    assert taken and result != "running"
    assert row.status != "running" and row.access_url is None
    assert work_node_records is not None


async def _stop_with_discovery_during(cloud, fake, adapter, user, node_id, during):
    """A Stop whose save runs ``during`` (another worker's discovery write) before it returns."""
    from app.services import work_node_lifecycle

    with contextlib.ExitStack() as stack:
        for p in [*_saved_then(during), patch.object(work_node_lifecycle, "runner_may_still_run", return_value=False)]:
            stack.enter_context(p)
        return await _stop(user, node_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("race", ["exhausted_during_save", "created_during_save"])
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
async def test_discovery_never_writes_to_a_node_a_stop_owns(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud, race
):
    """Round 20 item 4: while a Stop saves, a stale discovery pass ends its discovery (`exhausted`) or records a
    completed round. Every discovery write requires that no Stop owns the node: the Stop's evidence is unchanged
    and it releases normally (deletes the VM, records `stopped`)."""
    from app.database import async_session_factory
    from app.services import work_node_lifecycle

    fake: Any = FakeEc2() if cloud == "aws" else FakeGce()
    async with _cloud(session, cloud, fake) as adapter:
        node_id = await _launched_vm(
            session, cloud, fake, comp_bio_user, seed_environment["ready_version"].id, seed_project.id
        )
        stale = await _fresh(node_id)

        async def discovery_writes():
            why = "exhausted" if race == "exhausted_during_save" else "created"
            await work_node_lifecycle._end_discovery(async_session_factory, stale, why)

        status = await _stop_with_discovery_during(cloud, fake, adapter, comp_bio_user, node_id, discovery_writes)
    row = await _fresh(node_id)
    assert (status, row.stop_failure) == ("stopped", None)
    assert _vm_deletes(cloud, fake)


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
async def test_discovery_never_binds_a_vm_after_a_stop_claimed_the_node(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud
):
    """Round 20 item 4: a stale discovery pass settles an unbound launch's VM after a Stop claimed the node. Its
    bind requires that no Stop owns the node: nothing is bound behind the Stop's back."""
    from app.database import async_session_factory
    from app.platform.work_node_inventory import RequestOutcome
    from app.services import work_node_lifecycle

    fake: Any = FakeEc2() if cloud == "aws" else FakeGce()
    async with _cloud(session, cloud, fake) as adapter:
        real_send = adapter.send_request
        made: list = []

        async def lost_reply(vm_spec, placement, **kw):
            outcome = await real_send(vm_spec, placement, **kw)
            made.append(outcome.instance)
            return RequestOutcome("uncertain", operation=outcome.operation, detail="ReadTimeoutError")

        with (
            patch.object(adapter, "send_request", side_effect=lost_reply),
            patch("app.services.work_node_lifecycle.start_readiness"),
        ):
            node_id = await _launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        from app.platform.work_node_journal import read_journal

        stale = await _fresh(node_id)
        journal = read_journal(stale.provider_metadata)
        now = work_node_lifecycle._now()
        # Another process's discovery round, claimed while the node was still unclaimed...
        with patch.object(work_node_lifecycle, "sender_may_still_run", return_value=False):
            claimed = await work_node_lifecycle._claim_discovery_round(async_session_factory, stale, journal, now)
        assert claimed
        # ...then a Stop claims the node, and the round runs on its earlier read.
        async with async_session_factory() as db:
            await db.execute(
                text("UPDATE compute_sessions SET status = 'stopping', stop_claimed_at = now() WHERE id = :id"),
                {"id": node_id},
            )
            await db.commit()
        with patch.object(work_node_lifecycle, "runner_may_still_run", return_value=False):
            await work_node_lifecycle._run_round(adapter, async_session_factory, stale, journal, now)
    row = await _fresh(node_id)
    assert made and row.gce_instance_name is None  # nothing bound behind the Stop's back


# -- Round 21 -----------------------------------------------------------------------------------------------


def _replace_with_another_vm(cloud, fake) -> str:
    """Recovery's provider now reports another VM (B) for the same request: on EC2 one launched with the
    request's own ClientToken, on GCE one under the attempt's name with its own insert operation."""
    if cloud == "aws":
        (a,) = list(fake.instances.values())
        token = next(c[1]["ClientToken"] for c in fake.calls if c[0] == "run_instances")
        b = fake._make(
            {"TagSpecifications": [{"ResourceType": "instance", "Tags": a["Tags"]}], "InstanceType": a["InstanceType"]},
            token,
            a["SubnetId"],
        )
        b["ClientToken"] = token
        fake.boot(b["InstanceId"], "34.0.0.8")
        return b["InstanceId"]
    from google.cloud import compute_v1

    ((zone, name),) = fake.instances
    original = fake.instances.pop((zone, name))
    replacement = compute_v1.Instance.deserialize(compute_v1.Instance.serialize(original))
    fake._make(zone, replacement)
    vm_b = fake.instances[(zone, name)]
    fake.operations.append(
        {"zone": zone, "name": name, "status": "DONE", "error": None, "target_id": vm_b.id, "op_name": "operation-b"}
    )
    fake.boot(zone, name, "34.0.0.8")
    return str(vm_b.id)


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
async def test_an_immutable_id_a_reply_reported_is_kept_and_another_vm_is_never_authorized(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud
):
    """Round 21 item 1: the first reply reports VM A without complete correlation (it is not bound); recovery then
    reports VM B for the same request. The reply's immutable ID is kept as evidence: B is never bound, published
    or deleted, and the key is kept until the conflict is reconciled."""
    from app.database import async_session_factory
    from app.platform.work_node_journal import read_journal
    from app.services import work_node_lifecycle

    fake: Any = FakeEc2() if cloud == "aws" else FakeGce()
    async with _cloud(session, cloud, fake) as adapter:
        with contextlib.ExitStack() as stack:
            for p in _contradict_the_reply(cloud, fake):
                stack.enter_context(p)
            node_id = await _launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        (request,) = read_journal((await _fresh(node_id)).provider_metadata).requests
        assert request.instance_id, "the reply's reported immutable ID is kept"
        vm_b = _replace_with_another_vm(cloud, fake)
        with patch.object(work_node_lifecycle, "runner_may_still_run", return_value=False):
            for _ in range(2):
                await work_node_lifecycle.advance_launches(adapter, async_session_factory)
                for task in await _readiness_tasks():
                    await asyncio.wait_for(task, 10)
        row = await _fresh(node_id)
        assert row.provider_instance_id != vm_b and row.status != "running" and row.access_url is None
        await _seed(session, working_bucket_name="bioaf-working")
        with contextlib.ExitStack() as stack:
            for p in [*_saved_then(), patch.object(work_node_lifecycle, "runner_may_still_run", return_value=False)]:
                stack.enter_context(p)
            status = await _stop(comp_bio_user, node_id)
    row = await _fresh(node_id)
    assert not _vm_deletes(cloud, fake)
    assert status != "stopped" and row.sync_private_key


@pytest.mark.asyncio
@pytest.mark.parametrize("bound", [True, False], ids=["bound", "unbound"])
async def test_an_earlier_releases_gce_failover_journal_survives_rewrites_and_its_vm_is_released(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, bound
):
    """Round 21 item 2: the earlier release recorded a failed zone, then a successful alternate (no reasons, no
    answer times, no version). Repeated heartbeat rewrites keep it readable as that earlier record; a Stop of the
    bound launch, and of the one whose binding was lost, deletes the VM and records `stopped`."""
    from app.database import async_session_factory
    from app.platform.work_node_journal import read_journal
    from app.services import work_node_lifecycle

    gce = FakeGce(zone_behaviors={"us-central1-b": "stockout"})
    async with _cloud(session, "gcp", gce) as adapter:
        with patch("app.services.work_node_lifecycle.start_readiness"):
            node_id = await _launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        ((zone, name),) = gce.instances
        gce.boot(zone, name, "34.0.0.7")
        legacy = {
            "runner": {"process": "gone"},
            "requests": [
                {"key": "us-central1-b", "zone": "us-central1-b", "project": "test-project", "state": "failed"},
                {"key": zone, "zone": zone, "project": "test-project", "state": "created"},
            ],
        }
        clear = "" if bound else ", gce_instance_name = NULL, provider_instance_id = NULL"
        async with async_session_factory() as db:
            await db.execute(
                text(
                    # As the earlier release recorded it: its journal, and no allocation (only this release's).
                    "UPDATE compute_sessions SET provider_metadata = jsonb_set(provider_metadata #- '{allocation}', "
                    f"'{{launch_journal}}', CAST(:j AS jsonb)){clear} WHERE id = :id"
                ),
                {"j": json.dumps(legacy), "id": node_id},
            )
            await db.commit()
        with patch.object(work_node_lifecycle, "runner_may_still_run", return_value=False):
            for _ in range(3):  # each pass may rewrite the journal
                await work_node_lifecycle.advance_launches(adapter, async_session_factory)
        assert read_journal((await _fresh(node_id)).provider_metadata).version == 1
        await _seed(session, working_bucket_name="bioaf-working")
        with contextlib.ExitStack() as stack:
            for p in [*_saved_then(), patch.object(work_node_lifecycle, "runner_may_still_run", return_value=False)]:
                stack.enter_context(p)
            status = await _stop(comp_bio_user, node_id)
    row = await _fresh(node_id)
    assert (status, row.stop_failure) == ("stopped", None), row.stop_failure
    assert _vm_deletes("gcp", gce)


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
async def test_an_observer_claimed_after_a_restart_writes_only_while_it_is_the_recorded_one(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud
):
    """Round 21 item 3: the launch was interrupted between committing its binding and recording its first
    observer. The heartbeat claims readiness (its identity committed and stamped) and passes that identity to its
    observer; another observer then takes over while the first one observes. The first never publishes."""
    from app.database import async_session_factory
    from app.platform.work_node_journal import read_journal
    from app.services import work_node_lifecycle

    fake: Any = FakeEc2() if cloud == "aws" else FakeGce()
    async with _cloud(session, cloud, fake) as adapter:
        with patch("app.services.work_node_lifecycle.start_readiness"):
            node_id = await _launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        _boot(cloud, fake)
        async with async_session_factory() as db:
            await db.execute(
                text(
                    "UPDATE compute_sessions SET provider_metadata = provider_metadata "
                    "#- '{launch_journal,readiness_runner}' #- '{launch_journal,readiness_deadline}' WHERE id = :id"
                ),
                {"id": node_id},
            )
            await db.commit()
        real_observe = adapter.observe_instance
        taken: list = []

        async def observe_then_taken_over(b, **_kw):
            observation = await real_observe(b)
            if not taken:
                taken.append(read_journal((await _fresh(node_id)).provider_metadata).readiness_runner)
                async with async_session_factory() as db:
                    await db.execute(
                        text(
                            "UPDATE compute_sessions SET provider_metadata = jsonb_set(provider_metadata, "
                            "'{launch_journal,readiness_runner}', '{\"process\": \"successor\"}') WHERE id = :id"
                        ),
                        {"id": node_id},
                    )
                    await db.commit()
            return observation

        with (
            patch.object(adapter, "observe_instance", side_effect=observe_then_taken_over),
            patch.object(work_node_lifecycle, "runner_may_still_run", return_value=False),
        ):
            await work_node_lifecycle.advance_launches(adapter, async_session_factory)
            for task in await _readiness_tasks():
                await asyncio.wait_for(task, 10)
    row = await _fresh(node_id)
    assert taken and (taken[0] or {}).get("seen_at"), "the claim recorded the observer with its stamp"
    assert row.status != "running" and row.access_url is None


@pytest.mark.asyncio
async def test_an_unsettled_inserts_reported_vm_is_kept_and_another_vm_is_never_authorized(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config
):
    """Round 22 item 1: the insert's wait timed out while its operation already named VM 9999. That immutable ID is
    kept as the request's evidence; when recovery then finds VM 4242 under the name, 4242 is never bound,
    published or deleted, and the key is kept."""
    from app.database import async_session_factory
    from app.platform.work_node_journal import read_journal
    from app.services import work_node_lifecycle

    gce = FakeGce(zone_behaviors={"us-central1-b": "running"})
    real_insert = gce.insert

    def insert(project, zone, instance_resource):
        operation = real_insert(project, zone, instance_resource)
        gce.operations[-1]["target_id"] = 9999  # as GCE reports it: the operation names its VM before it is done
        return operation

    async with _cloud(session, "gcp", gce) as adapter:
        with patch.object(gce, "insert", side_effect=insert), patch("app.services.work_node_lifecycle.start_readiness"):
            node_id = await _launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        (request,) = read_journal((await _fresh(node_id)).provider_metadata).requests
        assert request.instance_id == "9999", "the unsettled insert's reported VM is kept"
        ((zone, name),) = gce.pending
        gce.finish(zone, name)
        gce.operations[-1]["target_id"] = gce.instances[(zone, name)].id  # another VM: 4242
        gce.boot(zone, name, "34.0.0.8")
        with patch.object(work_node_lifecycle, "runner_may_still_run", return_value=False):
            for _ in range(2):
                await work_node_lifecycle.advance_launches(adapter, async_session_factory)
                for task in await _readiness_tasks():
                    await asyncio.wait_for(task, 10)
        row = await _fresh(node_id)
        assert row.provider_instance_id != "4242" and row.status != "running" and row.access_url is None
        await _seed(session, working_bucket_name="bioaf-working")
        with contextlib.ExitStack() as stack:
            for p in [*_saved_then(), patch.object(work_node_lifecycle, "runner_may_still_run", return_value=False)]:
                stack.enter_context(p)
            status = await _stop(comp_bio_user, node_id)
    row = await _fresh(node_id)
    assert not _vm_deletes("gcp", gce)
    assert status != "stopped" and row.sync_private_key


def _hide_the_vm(cloud, fake):
    """The provider's VM lookup now says the VM does not exist (it still does), and on GCE the request's own
    operation reads as finished with an error."""
    if cloud == "aws":
        real_describe = fake.describe_instances

        def describe(**kwargs):
            answer = real_describe(**kwargs)
            return {**answer, "Reservations": []}

        return [patch.object(fake, "describe_instances", side_effect=describe)]
    from google.api_core.exceptions import NotFound

    for op in fake.operations:
        op["error"] = "INTERNAL_ERROR"
    real_get = fake.get

    def get(project, zone, instance=None, **kwargs):
        if instance is not None and not kwargs:
            raise NotFound(f"{instance} not found")
        return real_get(project, zone, instance=instance, **kwargs)

    return [patch.object(fake, "get", side_effect=get)]


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
async def test_an_absence_contradicting_a_reported_immutable_id_never_releases_the_key(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud
):
    """Round 22 item 2: the reply reported an immutable ID it could not verify (the request stays outstanding with
    it). Later the request's operation reads as failed and the VM lookup finds nothing, while the VM still exists.
    Absence contradicting a reported ID is never concluded: key replacement is refused, a Stop never records
    `stopped`, and the sync key is kept."""
    from app.database import async_session_factory
    from app.exceptions import ConflictError
    from app.platform.work_node_journal import read_journal
    from app.services import work_node_lifecycle
    from app.services.session_credential_service import SessionCredentialService

    fake: Any = FakeEc2() if cloud == "aws" else FakeGce()
    async with _cloud(session, cloud, fake) as adapter:
        with contextlib.ExitStack() as stack:
            for p in _contradict_the_reply(cloud, fake):
                stack.enter_context(p)
            node_id = await _launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        (request,) = read_journal((await _fresh(node_id)).provider_metadata).requests
        assert request.state == "requested" and request.instance_id
        with contextlib.ExitStack() as stack:
            for p in [
                *_hide_the_vm(cloud, fake),
                patch.object(work_node_lifecycle, "runner_may_still_run", return_value=False),
            ]:
                stack.enter_context(p)
            for _ in range(2):
                await work_node_lifecycle.advance_launches(adapter, async_session_factory)
            row = await _fresh(node_id)
            assert row.failure_message != work_node_lifecycle.NOTHING_CREATED_MESSAGE
            with patch("app.services.session_credential_service.get_work_node_adapter", return_value=adapter):
                async with async_session_factory() as db:
                    with pytest.raises(ConflictError):
                        await SessionCredentialService.assert_key_replaceable(
                            db, comp_bio_user.id, comp_bio_user.organization_id
                        )
            await _seed(session, working_bucket_name="bioaf-working")
            for p in _saved_then():
                stack.enter_context(p)
            status = await _stop(comp_bio_user, node_id)
    row = await _fresh(node_id)
    assert status != "stopped" and row.status != "stopped"
    assert row.sync_private_key


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", ["lost", "partial"])
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
async def test_a_partial_reply_recovers_like_a_lost_one_on_the_same_cloud_evidence(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud, reply
):
    """Round 22 item 3: the reply was lost entirely (control), or reported the VM's immutable ID without the
    request-side evidence (no operation, no token). With the same cloud evidence available, both recover: the VM is
    bound by the provider's own correlation, and a Stop deletes it and records `stopped`."""
    import dataclasses

    from app.database import async_session_factory
    from app.platform.work_node_inventory import RequestOutcome
    from app.services import work_node_lifecycle

    fake: Any = FakeEc2() if cloud == "aws" else FakeGce()
    async with _cloud(session, cloud, fake) as adapter:
        real_send = adapter.send_request

        async def degraded(vm_spec, placement, **kw):
            answer = await real_send(vm_spec, placement, **kw)
            if reply == "lost" or answer.instance is None:
                return RequestOutcome("uncertain", detail="ReadTimeoutError")
            return RequestOutcome(
                "uncertain", instance=dataclasses.replace(answer.instance, answered_by=None), detail="partial"
            )

        with (
            patch.object(adapter, "send_request", side_effect=degraded),
            patch("app.services.work_node_lifecycle.start_readiness"),
        ):
            node_id = await _launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        assert not (await _fresh(node_id)).gce_instance_name
        _boot(cloud, fake)
        with patch.object(work_node_lifecycle, "runner_may_still_run", return_value=False):
            for _ in range(2):
                await work_node_lifecycle.advance_launches(adapter, async_session_factory)
                for task in await _readiness_tasks():
                    await asyncio.wait_for(task, 10)
        row = await _fresh(node_id)
        assert row.gce_instance_name and row.provider_instance_id, (row.status, row.failure_message)
        await _seed(session, working_bucket_name="bioaf-working")
        with contextlib.ExitStack() as stack:
            for p in [*_saved_then(), patch.object(work_node_lifecycle, "runner_may_still_run", return_value=False)]:
                stack.enter_context(p)
            status = await _stop(comp_bio_user, node_id)
    row = await _fresh(node_id)
    assert (status, row.stop_failure) == ("stopped", None), row.stop_failure
    assert _vm_deletes(cloud, fake)


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
async def test_a_delayed_launcher_never_displaces_the_observer_that_claimed_readiness(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud
):
    """Round 22 item 4: the launcher bound its VM and paused; another worker claimed readiness meanwhile (its
    observer live, the launch's deadline committed). When the launcher resumes it claims nothing: the other observer
    and the original deadline stand, and the launcher starts no observer of its own."""
    from datetime import timedelta

    from app.database import async_session_factory
    from app.platform.work_node_journal import read_journal
    from app.services import work_node_lifecycle, work_node_records

    fake: Any = FakeEc2() if cloud == "aws" else FakeGce()
    other = {"container_id": "other", "container_start": "boot:2", "pid": 9}
    claimed: dict = {}
    real_update = work_node_records.update_journal

    async def another_worker_claims_first(*args, **kwargs):
        row = await _fresh(kwargs["node_id"])
        if row.gce_instance_name and not claimed:
            journal = read_journal(row.provider_metadata)
            claimed["deadline"] = work_node_lifecycle.launch_readiness_deadline(journal, row.created_at).isoformat()
            claimed["runner"] = {**other, "seen_at": work_node_lifecycle._now().isoformat()}
            async with async_session_factory() as db:
                await db.execute(
                    text(
                        "UPDATE compute_sessions SET provider_metadata = jsonb_set(jsonb_set(provider_metadata, "
                        "'{launch_journal,readiness_runner}', CAST(:r AS jsonb)), "
                        "'{launch_journal,readiness_deadline}', CAST(:d AS jsonb)) WHERE id = :id"
                    ),
                    {"r": json.dumps(claimed["runner"]), "d": json.dumps(claimed["deadline"]), "id": row.id},
                )
                await db.commit()
        return await real_update(*args, **kwargs)

    later = work_node_lifecycle._now() + timedelta(minutes=6)
    async with _cloud(session, cloud, fake):
        with (
            patch.object(work_node_records, "update_journal", side_effect=another_worker_claims_first),
            patch("app.services.work_node_lifecycle.start_readiness") as started,
            patch.object(work_node_lifecycle, "_now", return_value=later),
        ):
            node_id = await _launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
    assert claimed, "the other worker claimed readiness after the bind"
    journal = read_journal((await _fresh(node_id)).provider_metadata)
    assert journal.readiness_runner == claimed["runner"]
    assert journal.readiness_deadline == claimed["deadline"]
    assert not started.called


@pytest.mark.asyncio
@pytest.mark.parametrize("failover", [False, True], ids=["one_zone", "failover"])
async def test_an_earlier_releases_bound_gce_launch_becomes_available_when_its_vm_is_ready(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, failover
):
    """Round 22 item 5: an earlier release's bound launch (its journal as that release wrote it, with and without
    zone failover) is resumed by the heartbeat. The readiness claim rewrites that journal; the observer decides on
    the binding as committed after its claim, so the healthy VM becomes `running` with its access published."""
    from datetime import timedelta

    from app.database import async_session_factory
    from app.services import work_node_lifecycle

    gce = FakeGce(zone_behaviors={"us-central1-b": "stockout"} if failover else {})
    async with _cloud(session, "gcp", gce) as adapter:
        with patch("app.services.work_node_lifecycle.start_readiness"):
            node_id = await _launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        ((zone, name),) = gce.instances
        gce.boot(zone, name, "34.0.0.7")
        made = {"key": zone, "zone": zone, "project": "test-project", "state": "created"}
        failed = {"key": "us-central1-b", "zone": "us-central1-b", "project": "test-project", "state": "failed"}
        legacy = {"runner": {"process": "gone"}, "requests": [failed, made] if failover else [made]}
        async with async_session_factory() as db:
            await db.execute(
                text(
                    "UPDATE compute_sessions SET provider_metadata = jsonb_set(provider_metadata #- '{allocation}', "
                    "'{launch_journal}', CAST(:j AS jsonb)) WHERE id = :id"
                ),
                {"j": json.dumps(legacy), "id": node_id},
            )
            await db.commit()
        # Late in the launch's window (four and a half minutes in), as the reviewer's run did: one pass claims.
        later = (await _fresh(node_id)).created_at + timedelta(minutes=4, seconds=30)
        with (
            patch.object(work_node_lifecycle, "runner_may_still_run", return_value=False),
            patch.object(work_node_lifecycle, "_now", return_value=later),
        ):
            await work_node_lifecycle.advance_launches(adapter, async_session_factory)
            for task in await _readiness_tasks():
                await asyncio.wait_for(task, 10)
    row = await _fresh(node_id)
    assert row.status == "running" and row.access_url, (row.status, row.failure_message)


def test_only_the_readiness_claim_and_its_renewal_write_the_readiness_bookkeeping():
    """Round 22 item 4: one guarded claim owns readiness. No other function in the application assigns the
    observer or the deadline (a launcher, discovery or resumption writing its own would displace a successor)."""
    import ast
    from pathlib import Path

    root = Path(__file__).resolve().parents[1] / "app"
    writers = set()
    for path in root.rglob("*.py"):
        tree = ast.parse(path.read_text())
        owners = [n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
        owners += [
            m
            for c in tree.body
            if isinstance(c, ast.ClassDef)
            for m in c.body
            if isinstance(m, ast.FunctionDef | ast.AsyncFunctionDef)
        ]
        for fn in owners:
            for node in ast.walk(fn):
                if isinstance(node, ast.Call) and any(
                    kw.arg in ("readiness_runner", "readiness_deadline") for kw in node.keywords
                ):
                    writers.add((path.name, fn.name))
    assert writers == {("work_node_lifecycle.py", "claim_readiness"), ("work_node_lifecycle.py", "_renew_observer")}, (
        writers
    )


# -- An interrupted read's marker: taken over by a complete re-read only once its owner cannot still be running it ----


async def _running_node_with_marker(session, user, env, project, cloud, fake, token):
    from app.database import async_session_factory
    from app.services import work_node_lifecycle, work_node_records as records

    with patch.object(work_node_lifecycle, "start_readiness") as ready:
        node_id = await _launch(user, env["ready_version"].id, project.id)
    _boot(cloud, fake)
    assert await work_node_lifecycle.observe_readiness(*ready.call_args.args, **ready.call_args.kwargs) == "running"
    row = await _fresh(node_id)
    assert await records.set_open_read(
        async_session_factory,
        node_id=node_id,
        org_id=row.organization_id,
        attempt_id=row.launch_attempt_id,
        held=None,
        token=token,
    )
    return node_id


def _foreign_marker(scope: str) -> str:
    import json

    runner = {"container_id": "first", "container_start": "past", "pid": 674}
    return json.dumps({"t": "interrupted", "s": scope, "p": "another-process", "r": runner})


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize("owner", ["dead", "running"])
async def test_an_interrupted_observation_is_reconciled_only_once_its_owner_is_gone(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud, owner
):
    """A bound VM's observation left its marker (its process ended mid-read, or its close could not be written). While
    its process may still run, nothing takes it over and Stop keeps the node; once that process cannot be running it,
    the next observation of the same VM takes it over, reads the VM again completely, and Stop completes."""
    from app.platform.work_node_journal import read_journal

    fake = FakeEc2() if cloud == "aws" else FakeGce()
    async with _cloud(session, cloud, fake):
        node_id = await _running_node_with_marker(
            session, comp_bio_user, seed_environment, seed_project, cloud, fake, _foreign_marker("bound")
        )
        await _seed(session, working_bucket_name="bioaf-working")
        from app.services import runner_identity

        # "dead": the container that wrote the marker has restarted since; "running": the same container and process
        # start, its process alive.
        now = {"container_id": "first", "container_start": "next" if owner == "dead" else "past", "pid": 675}
        with (
            patch.object(runner_identity, "current_runner", return_value=now),
            patch.object(runner_identity, "pid_alive", return_value=owner == "running"),
            contextlib.ExitStack() as stack,
        ):
            for p in _saved_then():
                stack.enter_context(p)
            status = await _stop(comp_bio_user, node_id)
        row = await _fresh(node_id)
    if owner == "dead":
        assert status == "stopped" and row.sync_private_key is None
    else:
        assert status == "stop_failed" and row.sync_private_key
        assert read_journal(row.provider_metadata).open_read == _foreign_marker("bound")


@pytest.mark.asyncio
async def test_a_read_that_lost_an_observation_is_never_taken_over_while_its_process_runs(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config
):
    """A read of this process that could not persist an observation owes it: its marker is never taken over while this
    process runs, whatever any check of other processes says."""
    from app.platform.work_node_journal import read_journal
    from app.services import work_node_lifecycle

    fake = FakeGce()
    from app.platform.work_node_journal import marker_token

    from app.services import work_node_service

    token = marker_token(scope="bound", owner=work_node_service.launch_runner(), unique="owed")
    async with _cloud(session, "gcp", fake):
        node_id = await _running_node_with_marker(
            session, comp_bio_user, seed_environment, seed_project, "gcp", fake, token
        )
        await _seed(session, working_bucket_name="bioaf-working")
        with (
            patch.object(work_node_lifecycle, "_HELD_READS", {token}),
            patch.object(
                work_node_lifecycle, "runner_may_still_run", side_effect=lambda r, *, active_here: active_here
            ),
            contextlib.ExitStack() as stack,
        ):
            for p in _saved_then():
                stack.enter_context(p)
            status = await _stop(comp_bio_user, node_id)
        row = await _fresh(node_id)
    assert status == "stop_failed" and row.sync_private_key
    assert read_journal(row.provider_metadata).open_read == token


def test_a_read_takes_over_only_markers_whose_sources_it_reads_itself():
    from app.services.work_node_lifecycle import _COVERS

    assert _COVERS["launch"] == {"launch", "send", "bound"}
    assert _COVERS["bound"] == {"bound"}
    assert _COVERS["send"] == set()


@pytest.mark.asyncio
async def test_a_replaced_container_hands_its_reads_over_through_the_startup_registration(session):
    """The handoff is the committed startup registration (one backend container per installation): only once this
    container's registration is committed is a read held by another container's earlier registration ended; a
    registration rolled back hands nothing over, and another container's PID is never consulted."""
    import json

    from app.models.component import PlatformConfig
    from app.services import runner_identity, work_node_lifecycle

    old = {"container_id": "first", "container_start": "past", "pid": 1}
    now = {"container_id": "replacement", "container_start": "new", "pid": 1}
    token = json.dumps({"t": "x", "s": "bound", "p": "gone", "r": old, "g": "first-backend"})
    with (
        patch.object(runner_identity, "current_runner", return_value=now),
        patch.object(runner_identity, "pid_alive", return_value=False),
        patch.object(work_node_lifecycle, "_REGISTERED_BACKEND", {}),
    ):
        assert work_node_lifecycle.marker_owner_running(token)  # unregistered: uncertain, whatever the PID says
        await work_node_lifecycle.register_backend(session)
        await session.rollback()
        assert work_node_lifecycle.marker_owner_running(token)  # a rolled-back registration hands nothing over
        await work_node_lifecycle.register_backend(session)
        assert work_node_lifecycle.marker_owner_running(token)  # not yet committed
        await session.commit()
        assert not work_node_lifecycle.marker_owner_running(token)  # replaced by this committed registration
        row = (
            await session.execute(
                select(PlatformConfig).where(PlatformConfig.key == work_node_lifecycle.BACKEND_RUNNER_KEY)
            )
        ).scalar_one()
        assert json.loads(row.value)["container_id"] == "replacement"


def test_the_backend_registers_before_any_work_node_work():
    from app import startup

    assert "work_node_backend" in [s.name for s in startup.NORMAL_STEPS]


@pytest.mark.asyncio
@pytest.mark.parametrize("restore", [False, True])
async def test_the_launch_reads_the_region_before_it_locks_the_credential_row(
    restore, session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config
):
    """A cloud read never runs while the launch holds the user's credential row: the region read happens before
    admission locks it, so a key replacement is never blocked behind GCE."""
    from google.cloud import compute_v1
    from sqlalchemy.exc import DBAPIError

    from app.database import async_session_factory
    from tests.support.work_node_clouds import FakeGce

    fake = FakeGce(zone_behaviors={"us-central1-b": "quota"})
    uid = comp_bio_user.id

    async def lock():
        async with async_session_factory() as other:
            try:
                result = await other.execute(
                    text("SELECT id FROM session_credentials WHERE user_id=:u FOR UPDATE NOWAIT"), {"u": uid}
                )
                assert result.scalar_one()
                return "free"
            except DBAPIError as ex:
                return str(ex.orig.sqlstate)
            finally:
                await other.rollback()

    inside, unblock = threading.Event(), threading.Event()
    async with _cloud(session, "gcp", fake) as adapter:
        if restore:
            # The zone is missing when the launch reads the region (nothing to read), then configured before
            # admission: launch_target must not read the region under the lock.
            await _seed(session, gcp_zone="")
            discovery = adapter.launch_discovery

            async def restore_during_admission(spec):
                result = await discovery(spec)
                await _seed(session, gcp_zone="us-central1-b")
                return result

            adapter.launch_discovery = restore_during_admission
        client = compute_v1.RegionsClient.return_value
        get = client.get.side_effect

        def hold(**kw):
            inside.set()
            assert unblock.wait(8)
            return get(**kw)

        client.get.side_effect = hold
        task = asyncio.create_task(_launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id))
        try:
            for _ in range(600):
                if inside.is_set() or task.done():
                    break
                await asyncio.sleep(0.01)
            during = await lock()
        finally:
            unblock.set()
            await task
        assert during == "free"
        assert client.get.call_count == (0 if restore else 1)
