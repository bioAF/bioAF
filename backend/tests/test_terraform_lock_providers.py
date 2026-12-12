"""The executor's state lock on both clouds, through the real S3 and GCS adapters over provider fakes.

The same assertions run for AWS (S3 native lock, ``<state key>.tflock``) and Google Cloud (GCS lock,
``<prefix>/default.tflock``): a plan takes and releases bioAF's lock around Terraform commands that never
take it themselves; a lock left by a crash is released only after an administrator recovers the
operation, without touching the state object; then the next plan runs normally. Simulated providers:
real S3/GCS behaviour is the owner's separate live validation.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import pytest_asyncio
from sqlalchemy import text

from app.adapters.storage.gcs import GcsStorageProvider
from app.adapters.storage.s3 import S3StorageProvider
from app.models.component import TerraformRun
from app.services import infrastructure_operations as ops
from app.services import terraform_lock, terraform_state_guard
from app.services.terraform_cloud import get_terraform_cloud
from app.services.terraform_executor import TerraformExecutor
from app.settings_contract import ComputeMode
from tests.support.fake_gcs import FakeClient, FakeGcs
from tests.support.fake_s3 import FakeS3
from tests.support.terraform_cli import terraform_cli
from tests.test_infrastructure_operations import _op, _running, _seed_user

pytestmark = pytest.mark.asyncio

MODULE = "billing_export"
CONFIG = {
    "aws": {
        "cloud_provider": "aws",
        "aws_account_id": "123456789012",
        "aws_region": "us-east-1",
        "terraform_initialized": "true",
    },
    "gcp": {
        "cloud_provider": "gcp",
        "gcp_project_id": "proj-1",
        "gcp_credentials_configured": "true",
        "gcp_credential_source": "vm_default",
        "terraform_state_bucket": "proj-1-tfstate",
        "terraform_initialized": "true",
    },
}


@pytest_asyncio.fixture(params=["aws", "gcp"])
async def cloud(request, session, mode_adapter_factory, monkeypatch):
    provider = request.param
    for key, value in CONFIG[provider].items():
        await session.execute(
            text(
                "INSERT INTO platform_config (key, value) VALUES (:k, :v) "
                "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"
            ).bindparams(k=key, v=value)
        )
    await session.commit()

    async def creds():
        return None

    if provider == "aws":
        adapter = mode_adapter_factory(S3StorageProvider, org_slug="t", mode=ComputeMode.KUBERNETES)
        adapter._region = "us-east-1"
        fake = FakeS3(versioning=True)
        monkeypatch.setattr(adapter, "_get_s3_client", lambda credentials=None, **_: fake)
    else:
        adapter = mode_adapter_factory(GcsStorageProvider, mode=ComputeMode.KUBERNETES)
        fake = FakeGcs(versioning=True)
        monkeypatch.setattr(adapter, "_get_gcs_client", lambda credentials=None: FakeClient(fake))
    monkeypatch.setattr(adapter, "_get_credentials", creds)
    # The state guard and the lock use the same store: the installation's state bucket.
    monkeypatch.setattr(terraform_state_guard, "state_store", lambda: adapter)
    target = get_terraform_cloud(provider).lock_target(CONFIG[provider], MODULE)
    return provider, adapter, fake, target


def _held(cloud) -> bool:
    _provider, _adapter, fake, target = cloud
    if isinstance(fake, FakeS3):
        return (target.bucket, target.lock_key) in fake.objects
    return fake.get(target.bucket, target.lock_key) is not None


def _state(cloud) -> bytes | None:
    _provider, _adapter, fake, target = cloud
    if isinstance(fake, FakeS3):
        obj = fake.objects.get((target.bucket, target.state_key))
    else:
        obj = fake.get(target.bucket, target.state_key)
    return None if obj is None else obj.data


def _put_state(cloud) -> None:
    _provider, _adapter, fake, target = cloud
    state = json.dumps(
        {"version": 4, "terraform_version": "1.17.2", "serial": 3, "lineage": "l-1", "resources": []}
    ).encode()
    if isinstance(fake, FakeS3):
        fake.put(target.bucket, target.state_key, state)
    else:
        fake.put(target.bucket, target.state_key, state)


EMPTY_STATE = json.dumps(
    {"version": 4, "terraform_version": "1.17.2", "serial": 0, "lineage": "new", "outputs": {}, "resources": []}
).encode()


def _backend_init(cloud) -> MagicMock:
    """Terraform 1.17.2 ``StateMgr`` on GCS and S3: a missing state is created under the backend's own lock,
    taken create-only whatever ``-lock`` says, then released (internal/backend/remote-state/*/backend_state.go)."""
    _provider, _adapter, fake, target = cloud
    if _state(cloud) is not None:
        return MagicMock(returncode=0, stdout="", stderr="")
    lock = json.dumps({"ID": "init-lock", "Operation": "init", "Path": target.payload_path}).encode()
    try:
        if isinstance(fake, FakeS3):
            fake.put_object(Bucket=target.bucket, Key=target.lock_key, Body=lock, IfNoneMatch="*")
        else:
            FakeClient(fake).bucket(target.bucket).blob(target.lock_key).upload_from_string(lock, if_generation_match=0)
    except Exception:
        return MagicMock(returncode=1, stdout="", stderr="Error: Error acquiring the state lock")
    if isinstance(fake, FakeS3):
        fake.put(target.bucket, target.state_key, EMPTY_STATE)
        fake.delete_object(Bucket=target.bucket, Key=target.lock_key)
    else:
        fake.put(target.bucket, target.state_key, EMPTY_STATE)
        FakeClient(fake).bucket(target.bucket).blob(target.lock_key).delete()
    return MagicMock(returncode=0, stdout="", stderr="")


def _scripted_terraform(commands: list, cloud):
    def cli(cmd, **_kwargs):
        commands.append((cmd, _held(cloud)))
        if cmd[1] == "init":
            return _backend_init(cloud)
        out = json.dumps({"resource_changes": []}) if cmd[1] == "show" else ""
        return MagicMock(returncode=0, stdout=out, stderr="")

    return cli


async def test_a_plan_holds_bioaf_s_lock_around_terraform_that_never_takes_it(session, cloud):
    user_id = await _seed_user(session)
    commands: list = []

    with (
        patch.object(TerraformExecutor, "_prepare_work_dir", return_value=Path("/tmp")),
        terraform_cli(side_effect=_scripted_terraform(commands, cloud)),
    ):
        run = await TerraformExecutor.run_plan(session, user_id, MODULE)

    assert run.status == "awaiting_confirmation"
    remote = [cmd for cmd, _ in commands if cmd[1] in ("init", "plan")]
    assert remote and all("-lock=false" in cmd for cmd in remote)
    # init may create a missing state under the backend's own lock, so it runs before bioAF takes its lock;
    # every command after it runs under bioAF's lock.
    assert [held for cmd, held in commands if cmd[1] == "init"] == [False]
    assert all(held for cmd, held in commands if cmd[1] != "init"), "a Terraform command ran without bioAF's lock"
    assert not _held(cloud)


async def test_the_first_plan_of_a_new_module_lets_terraform_create_its_state(session, cloud):
    """No state yet: Terraform's init creates it under the backend's own lock, which bioAF must not hold."""
    user_id = await _seed_user(session)
    assert _state(cloud) is None
    commands: list = []

    with (
        patch.object(TerraformExecutor, "_prepare_work_dir", return_value=Path("/tmp")),
        terraform_cli(side_effect=_scripted_terraform(commands, cloud)),
    ):
        run = await TerraformExecutor.run_plan(session, user_id, MODULE)

    assert run.status == "awaiting_confirmation", run.error_message
    assert _state(cloud) == EMPTY_STATE
    assert not _held(cloud)


async def test_a_crashed_operation_s_lock_is_released_by_recovery_then_the_next_plan_runs(session, cloud):
    provider, _adapter, _fake, target = cloud
    user_id = await _seed_user(session)
    _put_state(cloud)
    op_id = await _running(session, user_id)
    run = TerraformRun(
        triggered_by_user_id=user_id, action="apply", module_name=MODULE, status="applying", operation_id=op_id
    )
    session.add(run)
    await session.flush()
    await session.execute(
        text(
            "UPDATE infrastructure_operations SET child_run_ids = CAST(:c AS jsonb), status = 'recovery_required', "
            "error_category = 'runner_unconfirmed' WHERE id = :i"
        ).bindparams(c=f"[{run.id}]", i=op_id)
    )
    await session.commit()
    # The apply took the lock, then the server went away with Terraform possibly still running.
    await terraform_lock.acquire(target, command="apply", operation_id=op_id, run_id=run.id, terraform_version="1.17.2")
    state_before = _state(cloud)

    await ops.settle_pending_locks()
    assert _held(cloud), "a lock was released without proof that its Terraform stopped"

    op = await ops.recover(session, op_id, user_id, reason="old container checked")
    await session.commit()

    assert (op.status, op.exclusive_slot) == ("interrupted", None)
    assert not _held(cloud)
    assert _state(cloud) == state_before, "recovering the lock changed the state object"

    commands: list = []
    with (
        patch.object(TerraformExecutor, "_prepare_work_dir", return_value=Path("/tmp")),
        terraform_cli(side_effect=_scripted_terraform(commands, cloud)),
    ):
        next_run = await TerraformExecutor.run_plan(session, user_id, MODULE)
    assert next_run.status == "awaiting_confirmation"
    assert (await _op(session, op_id)).status == "interrupted"
