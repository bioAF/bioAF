"""bioAF's Terraform state lock: taken with a durable claim, released only on two proofs.

Runs through the real S3 and GCS adapters over stateful provider fakes (``FakeS3``, ``FakeGcs``). The
fakes model the conditional requests themselves (``IfNoneMatch``, ``IfMatch``, ``ifGenerationMatch``),
so a replacement writer is refused by the modelled provider, not by a sequential ID comparison. These
are simulated providers: real S3/GCS behaviour is the owner's separate live validation.
"""

from __future__ import annotations

import json

import pytest
import pytest_asyncio
from sqlalchemy import select, text

from app.adapters.storage.gcs import GcsStorageProvider
from app.adapters.storage.s3 import S3StorageProvider
from app.models.terraform_lock_claim import TerraformLockClaim
from app.services import terraform_lock
from app.services.terraform_cloud import get_terraform_cloud
from app.services.terraform_lock import LockClaimUnresolved, LockNotTaken, Outcome, StateLocked
from app.settings_contract import ComputeMode
from tests.support.fake_gcs import FakeClient, FakeGcs
from tests.support.fake_s3 import FakeS3

pytestmark = pytest.mark.asyncio

CONFIG = {
    "aws": {"cloud_provider": "aws", "aws_account_id": "123456789012", "aws_region": "us-east-1"},
    "gcp": {"cloud_provider": "gcp", "gcp_project_id": "proj-1", "terraform_state_bucket": "proj-1-tfstate"},
}


async def _config(session, values: dict) -> None:
    for key, value in values.items():
        await session.execute(
            text(
                "INSERT INTO platform_config (key, value) VALUES (:k, :v) "
                "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"
            ).bindparams(k=key, v=value)
        )
    await session.commit()


class Backend:
    def __init__(self, provider, adapter, fake, target):
        self.provider, self.adapter, self.fake, self.target = provider, adapter, fake, target

    @property
    def uri(self) -> str:
        return self.adapter.build_uri(self.target.bucket, self.target.lock_key)

    def current(self) -> bytes | None:
        if isinstance(self.fake, FakeS3):
            obj = self.fake.objects.get((self.target.bucket, self.target.lock_key))
        else:
            obj = self.fake.get(self.target.bucket, self.target.lock_key)
        return None if obj is None else obj.data

    def put(self, data: bytes) -> None:
        """Another writer's object at the lock key."""
        if isinstance(self.fake, FakeS3):
            self.fake.put(self.target.bucket, self.target.lock_key, data)
        else:
            self.fake.put(self.target.bucket, self.target.lock_key, data)

    def remove(self) -> None:
        if isinstance(self.fake, FakeS3):
            self.fake.delete_object(Bucket=self.target.bucket, Key=self.target.lock_key)
        else:
            FakeClient(self.fake).bucket(self.target.bucket).blob(self.target.lock_key).delete()

    def deny(self, what: str) -> None:
        if isinstance(self.fake, FakeS3):
            self.fake.denied.add({"read": "GetObject", "delete": "DeleteObject"}[what])
        else:
            self.fake.denied.add(what)

    def lose_delete_reply(self) -> None:
        if isinstance(self.fake, FakeS3):
            self.fake.lose_delete_replies = 1
        else:
            self.fake.lose_current_delete_replies = 1

    def foreign_payload(self, lock_id: str = "4f1c0c5e-9b8f-4a51-8e3f-1b2a3c4d5e6f") -> bytes:
        return json.dumps(
            {
                "ID": lock_id,
                "Operation": "OperationTypeApply",
                "Info": "",
                "Who": "someone@laptop",
                "Version": "1.17.2",
                "Created": "2026-12-11T10:00:00.000000Z",
                "Path": self.target.payload_path,
            }
        ).encode()


@pytest_asyncio.fixture(params=["aws", "gcp"])
async def backend(request, session, mode_adapter_factory, monkeypatch):
    provider = request.param
    await _config(session, CONFIG[provider])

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
    monkeypatch.setattr(terraform_lock, "state_store", lambda: adapter)
    target = get_terraform_cloud(provider).lock_target(CONFIG[provider], "storage")
    return Backend(provider, adapter, fake, target)


async def _acquire(backend, command="apply", run_id=7) -> int:
    return await terraform_lock.acquire(
        backend.target, command=command, operation_id=None, run_id=run_id, terraform_version="1.17.2"
    )


async def _claim(session, claim_id: int) -> TerraformLockClaim:
    session.expire_all()
    return (await session.execute(select(TerraformLockClaim).where(TerraformLockClaim.id == claim_id))).scalar_one()


async def test_the_lock_is_terraform_s_own_lock_object_carrying_the_claimed_id(backend, session):
    claim_id = await _acquire(backend)

    claim = await _claim(session, claim_id)
    payload = json.loads(backend.current())
    assert claim.status == "held"
    assert payload["ID"] == claim.lock_id
    assert payload["Path"] == backend.target.payload_path
    assert payload["Operation"] == "OperationTypeApply"
    assert payload["Version"] == "1.17.2"
    assert set(payload) == {"ID", "Operation", "Info", "Who", "Version", "Created", "Path"}


async def test_a_proven_exit_releases_the_lock_and_settles_the_claim(backend, session):
    claim_id = await _acquire(backend)

    assert await terraform_lock.settle(claim_id, exit_proof="exited") is Outcome.RELEASED
    claim = await _claim(session, claim_id)
    assert (claim.status, claim.outcome, claim.exit_proof) == ("settled", "released", "exited")
    assert backend.current() is None


async def test_repeated_locks_on_a_versioned_bucket_never_resurrect_an_older_one(backend):
    for _ in range(3):
        claim_id = await _acquire(backend)
        assert await terraform_lock.settle(claim_id, exit_proof="exited") is Outcome.RELEASED
        assert backend.current() is None
    noncurrent = [entry for entry in backend.fake.noncurrent if entry[1] == backend.target.lock_key]
    assert len(noncurrent) == 3


async def test_without_proof_that_terraform_exited_the_lock_is_kept(backend, session):
    claim_id = await _acquire(backend)

    assert await terraform_lock.settle(claim_id, exit_proof=None) is Outcome.OWNED_ACTIVE
    claim = await _claim(session, claim_id)
    assert (claim.status, claim.outcome) == ("held", "owned_active")
    assert backend.current() is not None


async def test_another_writer_s_lock_is_never_taken_or_touched(backend, session):
    backend.put(backend.foreign_payload())

    with pytest.raises(StateLocked) as refused:
        await _acquire(backend)

    assert backend.current() == backend.foreign_payload()
    assert "someone@laptop" not in str(refused.value)
    claim = (await session.execute(select(TerraformLockClaim))).scalar_one()
    assert (claim.status, claim.outcome) == ("settled", "not_acquired")
    # The blocker's ID is the one force-unlock takes: the payload ID on S3, the generation on GCS.
    if backend.provider == "aws":
        assert "4f1c0c5e-9b8f-4a51-8e3f-1b2a3c4d5e6f" in str(refused.value)


async def test_an_unsettled_claim_blocks_the_next_claim_on_that_lock(backend):
    claim_id = await _acquire(backend)
    await terraform_lock.settle(claim_id, exit_proof=None)

    with pytest.raises(LockClaimUnresolved):
        await _acquire(backend, run_id=8)


async def test_a_lock_replaced_before_recovery_is_left_with_its_new_writer(backend, session):
    claim_id = await _acquire(backend)
    backend.remove()
    backend.put(backend.foreign_payload())

    assert await terraform_lock.settle(claim_id, exit_proof="exited") is Outcome.FOREIGN
    assert backend.current() == backend.foreign_payload()
    assert (await _claim(session, claim_id)).status == "settled"


async def test_a_lock_replaced_between_the_read_and_the_release_is_not_deleted(backend, monkeypatch):
    claim_id = await _acquire(backend)
    read = backend.adapter.read_current

    async def read_then_replace(uri, *, max_bytes):
        seen = await read(uri, max_bytes=max_bytes)
        monkeypatch.setattr(backend.adapter, "read_current", read)
        backend.remove()
        backend.put(backend.foreign_payload())
        return seen

    monkeypatch.setattr(backend.adapter, "read_current", read_then_replace)

    assert await terraform_lock.settle(claim_id, exit_proof="exited") is Outcome.FOREIGN
    assert backend.current() == backend.foreign_payload()


async def test_a_lost_release_reply_is_read_back_before_it_is_called_released(backend, session):
    claim_id = await _acquire(backend)
    backend.lose_delete_reply()

    assert await terraform_lock.settle(claim_id, exit_proof="exited") is Outcome.RELEASED
    assert backend.current() is None
    assert (await _claim(session, claim_id)).status == "settled"


async def test_denied_reads_and_deletes_keep_the_claim_unresolved(backend, session):
    claim_id = await _acquire(backend)
    backend.deny("delete")
    assert await terraform_lock.settle(claim_id, exit_proof="exited") is Outcome.RELEASE_DENIED
    backend.deny("read")
    assert await terraform_lock.settle(claim_id, exit_proof="exited") is Outcome.INSPECTION_DENIED

    claim = await _claim(session, claim_id)
    assert claim.status == "held"
    assert backend.current() is not None


@pytest.mark.parametrize(
    "garbage",
    [b"not json", b"x" * (terraform_lock.PAYLOAD_MAX_BYTES + 1), b'{"ID": 3}', b"[]"],
    ids=["unparseable", "oversized", "bad-id", "not-an-object"],
)
async def test_an_unverifiable_lock_object_is_never_released(backend, session, garbage):
    claim_id = await _acquire(backend)
    backend.remove()
    backend.put(garbage)

    assert await terraform_lock.settle(claim_id, exit_proof="exited") is Outcome.MALFORMED
    assert backend.current() == garbage
    assert (await _claim(session, claim_id)).status == "held"


async def test_a_lock_for_another_state_path_is_unverifiable(backend):
    claim_id = await _acquire(backend)
    claim_payload = json.loads(backend.current())
    backend.remove()
    backend.put(json.dumps({**claim_payload, "Path": "elsewhere/terraform.tfstate"}).encode())

    assert await terraform_lock.settle(claim_id, exit_proof="exited") is Outcome.MALFORMED


async def test_a_changed_state_location_stops_recovery_at_the_recorded_lock(backend, session):
    claim_id = await _acquire(backend)
    await _config(session, {"terraform_state_bucket": "some-other-bucket"})

    assert await terraform_lock.settle(claim_id, exit_proof="exited") is Outcome.TARGET_CHANGED
    assert backend.current() is not None


async def test_a_second_recovery_of_the_same_claim_waits_its_turn(backend, session):
    claim_id = await _acquire(backend)
    from app import database

    async with database.async_session_factory() as holder:
        await holder.execute(select(TerraformLockClaim).where(TerraformLockClaim.id == claim_id).with_for_update())
        assert await terraform_lock.settle(claim_id, exit_proof="exited") is Outcome.BUSY
        await holder.rollback()
    assert backend.current() is not None
    assert await terraform_lock.settle(claim_id, exit_proof="exited") is Outcome.RELEASED


async def test_a_crash_before_the_lock_write_settles_as_no_lock(backend, session):
    session.add(_unwritten_claim(backend))
    await session.commit()
    claim = (await session.execute(select(TerraformLockClaim))).scalar_one()

    assert await terraform_lock.settle(claim.id, exit_proof=None) is Outcome.NO_LOCK
    assert (await _claim(session, claim.id)).status == "settled"


async def test_a_crash_after_the_write_is_recovered_from_the_claimed_id(backend, session):
    claim_id = await _acquire(backend)
    await session.execute(
        text("UPDATE terraform_lock_claims SET status = 'claiming' WHERE id = :i").bindparams(i=claim_id)
    )
    await session.commit()

    assert await terraform_lock.settle(claim_id, exit_proof=None) is Outcome.OWNED_ACTIVE
    assert await terraform_lock.settle(claim_id, exit_proof="container_restart") is Outcome.RELEASED


async def test_a_lost_reply_on_the_lock_write_releases_the_lock_and_runs_nothing(session, backend):
    if backend.provider != "aws":
        pytest.skip("the GCS fake does not model a lost upload reply")
    backend.fake.lose_put_replies = 1

    with pytest.raises(LockNotTaken):
        await _acquire(backend)

    assert backend.current() is None
    claim = (await session.execute(select(TerraformLockClaim))).scalar_one()
    assert (claim.status, claim.outcome, claim.exit_proof) == ("settled", "released", "not_started")


async def test_a_settled_claim_answers_its_outcome_without_reading_again(backend, monkeypatch):
    claim_id = await _acquire(backend)
    await terraform_lock.settle(claim_id, exit_proof="exited")

    async def unreachable(*_a, **_k):
        raise AssertionError("a settled claim was read again")

    monkeypatch.setattr(backend.adapter, "read_current", unreachable)
    assert await terraform_lock.settle(claim_id, exit_proof="exited") is Outcome.RELEASED


def _unwritten_claim(backend) -> TerraformLockClaim:
    t = backend.target
    return TerraformLockClaim(
        operation_id=None,
        run_id=1,
        command="apply",
        provider=t.provider,
        scope=t.scope,
        bucket=t.bucket,
        module=t.module,
        workspace=t.workspace,
        state_key=t.state_key,
        lock_key=t.lock_key,
        payload_path=t.payload_path,
        lock_id="00000000-0000-4000-8000-000000000001",
        runner={"container_id": "c", "container_start": "s", "pid": 1},
        status="claiming",
    )


async def test_a_lock_read_that_times_out_is_unavailable_and_changes_nothing(backend, session, monkeypatch):
    import asyncio

    claim_id = await _acquire(backend)

    async def slow(*_a, **_k):
        raise asyncio.TimeoutError()

    monkeypatch.setattr(backend.adapter, "read_current", slow)
    assert await terraform_lock.settle(claim_id, exit_proof="exited") is Outcome.UNAVAILABLE
    assert (await _claim(session, claim_id)).status == "held"
    assert backend.current() is not None


async def test_another_account_or_project_stops_recovery_at_the_recorded_lock(backend, session):
    claim_id = await _acquire(backend)
    scope_key = "aws_account_id" if backend.provider == "aws" else "gcp_project_id"
    await _config(session, {scope_key: "999999999999", "terraform_state_bucket": backend.target.bucket})

    assert await terraform_lock.settle(claim_id, exit_proof="exited") is Outcome.TARGET_CHANGED
    assert backend.current() is not None


async def test_a_timed_out_lock_write_stays_unresolved_until_it_ends_then_is_released(backend, session, monkeypatch):
    import asyncio

    monkeypatch.setattr(terraform_lock, "CALL_TIMEOUT_SECONDS", 0.05)
    write = backend.adapter.write_bytes_create_only
    proceed = asyncio.Event()

    async def slow_write(uri, data, **kwargs):
        await proceed.wait()
        return await write(uri, data, **kwargs)

    monkeypatch.setattr(backend.adapter, "write_bytes_create_only", slow_write)

    with pytest.raises(LockNotTaken):
        await _acquire(backend)
    claim = (await session.execute(select(TerraformLockClaim))).scalar_one()
    assert claim.status == "claiming", "the claim settled while its write could still create the lock"

    proceed.set()
    from app.adapters.storage import workers

    for _ in range(200):
        if not workers.running():
            break
        await asyncio.sleep(0.01)
    claim = await _claim(session, claim.id)
    assert (claim.status, claim.outcome) == ("settled", "released")
    assert backend.current() is None


async def test_a_retried_write_refused_because_of_its_own_lock_still_holds_it(backend, session, monkeypatch):
    """A PUT whose reply was lost, retried by the SDK, answers 412 against bioAF's own new lock."""
    from app.adapters.models import DestinationExists

    write = backend.adapter.write_bytes_create_only

    async def applied_then_refused(uri, data, **kwargs):
        await write(uri, data, **kwargs)
        raise DestinationExists(uri)

    monkeypatch.setattr(backend.adapter, "write_bytes_create_only", applied_then_refused)
    claim_id = await _acquire(backend)

    claim = await _claim(session, claim_id)
    assert claim.status == "held"
    assert json.loads(backend.current())["ID"] == claim.lock_id
    assert await terraform_lock.settle(claim_id, exit_proof="exited") is Outcome.RELEASED


async def test_a_delayed_write_that_fails_resumes_the_operation_it_held(backend, session, monkeypatch):
    import asyncio

    from app.services import infrastructure_operations as ops
    from tests.test_infrastructure_operations import _op, _running, _seed_user

    user_id = await _seed_user(session)
    op_id = await _running(session, user_id)
    monkeypatch.setattr(terraform_lock, "CALL_TIMEOUT_SECONDS", 0.05)
    write = backend.adapter.write_bytes_create_only
    proceed = asyncio.Event()

    async def slow_then_lost(uri, data, **kwargs):
        await proceed.wait()
        await write(uri, data, **kwargs)
        raise RuntimeError("reply lost")

    monkeypatch.setattr(backend.adapter, "write_bytes_create_only", slow_then_lost)
    token = ops._current.set(op_id)
    try:
        with pytest.raises(LockNotTaken):
            await terraform_lock.acquire(
                backend.target, command="plan", operation_id=op_id, run_id=1, terraform_version="1.17.2"
            )
        await ops.finish(op_id, ops.failed("Planning failed.", "plan_failed"))
    finally:
        ops._reset(token)
    assert (await _op(session, op_id)).error_category == ops.LOCK_PENDING

    proceed.set()
    from app.adapters.storage import workers

    for _ in range(300):
        op = await _op(session, op_id)
        if op.exclusive_slot is None and not workers.running():
            break
        await asyncio.sleep(0.01)
    assert backend.current() is None
    assert (op.status, op.exclusive_slot, op.message) == ("failed", None, "Planning failed.")
