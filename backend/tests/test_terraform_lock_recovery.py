"""Operations own their Terraform state locks: no slot is released while a lock is unresolved.

A held lock keeps the operation's outcome as recovery required, with the original outcome kept. A
confirmed container restart proves its Terraform exited, and the lock is then released in the
background; a reload or another container proves nothing, so an administrator recovers it. A lock bioAF
cannot attribute (taken before this release) is released only after an administrator reviewed exactly
that object. Runs against the per-test local state store (``terraform_state``), which models the
conditional reads and deletes on a filesystem.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import select, text

from app.exceptions import ConflictError, StateError, ValidationError
from app.models.audit_log import AuditLog
from app.models.component import TerraformRun
from app.models.infrastructure_operation import InfrastructureOperation
from app.services import infrastructure_operations as ops
from app.services import terraform_lock
from app.services.terraform_cloud import GcpTerraformCloud
from app.services.terraform_executor import TerraformExecutor
from tests.support.terraform_cli import terraform_cli
from tests.test_infrastructure_operations import RUNNER, _op, _running, _seed_user

pytestmark = pytest.mark.asyncio

CONFIG = {"gcp_project_id": "proj", "terraform_state_bucket": "bioaf-tfstate"}


async def _seed_config(session) -> None:
    for key, value in {
        **CONFIG,
        "gcp_credentials_configured": "true",
        "gcp_credential_source": "vm_default",
        "gcp_region": "us-central1",
        "terraform_initialized": "true",
    }.items():
        await session.execute(
            text(
                "INSERT INTO platform_config (key, value) VALUES (:k, :v) "
                "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"
            ).bindparams(k=key, v=value)
        )
    await session.commit()


def _target(module="compute"):
    return GcpTerraformCloud().lock_target(CONFIG, module)


def _uri(store, module="compute") -> str:
    target = _target(module)
    return store.build_uri(target.bucket, target.lock_key)


async def _lock_present(terraform_state, module="compute") -> bool:
    return await terraform_state.store.exists(_uri(terraform_state.store, module))


def _terraform_lock(terraform_state, lock_id="tf-held-lock", module="compute") -> bytes:
    """A lock Terraform itself took (an earlier bioAF release): no claim names it."""
    payload = json.dumps(
        {
            "ID": lock_id,
            "Operation": "OperationTypeApply",
            "Info": "",
            "Who": "root@old-container",
            "Version": "1.17.2",
            "Created": "2026-12-01T10:00:00.000000Z",
            "Path": _target(module).payload_path,
        }
    ).encode()
    path = Path(terraform_state.store._local_fs().path(_uri(terraform_state.store, module)))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)
    return payload


async def _operation_with_lock(session, user_id, *, runner=RUNNER, module="compute") -> tuple[int, int]:
    """A running operation whose apply run took the module's state lock in ``runner``'s container."""
    op_id = await _running(session, user_id, runner=runner)
    run = TerraformRun(
        triggered_by_user_id=user_id, action="apply", module_name=module, status="applying", operation_id=op_id
    )
    session.add(run)
    await session.flush()
    await session.execute(
        text("UPDATE infrastructure_operations SET child_run_ids = CAST(:c AS jsonb) WHERE id=:i").bindparams(
            c=f"[{run.id}]", i=op_id
        )
    )
    await session.commit()
    with patch("app.services.runner_identity.current_runner", return_value=runner):
        claim_id = await terraform_lock.acquire(
            _target(module), command="apply", operation_id=op_id, run_id=run.id, terraform_version="1.17.2"
        )
    return op_id, claim_id


async def _claim(session, claim_id):
    from app.models.terraform_lock_claim import TerraformLockClaim

    session.expire_all()
    return (await session.execute(select(TerraformLockClaim).where(TerraformLockClaim.id == claim_id))).scalar_one()


async def _audit_actions(session, op_id) -> list[str]:
    rows = await session.execute(
        select(AuditLog.action).where(AuditLog.entity_type == "infrastructure_operation", AuditLog.entity_id == op_id)
    )
    return list(rows.scalars())


# ---------------------------------------------------------------------------
# an outcome with an unresolved lock
# ---------------------------------------------------------------------------


async def test_an_unresolved_lock_holds_the_outcome_and_the_slot(session, terraform_state):
    user_id = await _seed_user(session)
    await _seed_config(session)
    op_id, _claim_id = await _operation_with_lock(session, user_id)

    await ops.finish(op_id, ops.failed("Terraform reported an error.", "stack_error"))

    op = await _op(session, op_id)
    assert (op.status, op.exclusive_slot, op.error_category) == ("recovery_required", 1, ops.LOCK_PENDING)
    assert op.message.startswith("Terraform reported an error.")
    assert (op.partial_effects or {})["original_result"] == {
        "status": "failed",
        "message": "Terraform reported an error.",
        "category": "stack_error",
    }
    view = await ops.describe(session, op)
    assert [lock["module"] for lock in view["terraform_locks"]] == ["compute"]


async def test_an_outcome_waiting_on_builds_also_waits_on_its_lock(session, terraform_state):
    user_id = await _seed_user(session)
    await _seed_config(session)
    op_id, _claim_id = await _operation_with_lock(session, user_id)
    await session.execute(
        text(
            "UPDATE infrastructure_operations SET external_builds = CAST(:b AS jsonb), "
            "partial_effects = CAST(:p AS jsonb) WHERE id = :i"
        ).bindparams(
            b=json.dumps([{"kind": "notebook", "build_id": "b1", "status": "WORKING"}]),
            p=json.dumps({"pending_result": {"status": "succeeded", "message": "Done."}}),
            i=op_id,
        )
    )
    await session.commit()

    await ops.settle_external_build("b1", "SUCCESS")

    op = await _op(session, op_id)
    assert (op.status, op.exclusive_slot, op.error_category) == ("recovery_required", 1, ops.LOCK_PENDING)
    assert (op.partial_effects or {})["original_result"]["status"] == "succeeded"


# ---------------------------------------------------------------------------
# startup
# ---------------------------------------------------------------------------


async def test_a_confirmed_restart_releases_the_lock_then_settles_the_operation(session, terraform_state):
    user_id = await _seed_user(session)
    await _seed_config(session)
    op_id, claim_id = await _operation_with_lock(session, user_id)
    restarted = {**RUNNER, "container_start": "boot-1:999", "pid": 1}

    with patch("app.services.infrastructure_operations.current_runner", return_value=restarted):
        counts = await ops.reconcile_on_startup(session)
    await session.commit()

    op = await _op(session, op_id)
    assert counts["lock_pending"] == 1
    assert (op.status, op.exclusive_slot, op.error_category) == ("recovery_required", 1, ops.LOCK_PENDING)
    assert (await _claim(session, claim_id)).exit_proof == "container_restart"
    assert await _lock_present(terraform_state)

    assert await ops.settle_pending_locks() == {"settled": 1, "pending": 0}

    op = await _op(session, op_id)
    assert (op.status, op.exclusive_slot) == ("interrupted", None)
    assert op.message == ops.RESTARTED_MESSAGE
    assert "original_result" not in (op.partial_effects or {})
    assert not await _lock_present(terraform_state)


@pytest.mark.parametrize(
    "now",
    [{**RUNNER, "pid": 99}, {**RUNNER, "container_id": "another", "container_start": "boot-9:1"}],
    ids=["server-reload", "another-container"],
)
async def test_a_restart_that_proves_nothing_never_releases_the_lock(session, terraform_state, now):
    user_id = await _seed_user(session)
    await _seed_config(session)
    op_id, claim_id = await _operation_with_lock(session, user_id)

    with patch("app.services.infrastructure_operations.current_runner", return_value=now):
        await ops.reconcile_on_startup(session)
    await session.commit()
    await ops.settle_pending_locks()

    op = await _op(session, op_id)
    assert (op.status, op.exclusive_slot, op.error_category) == ("recovery_required", 1, "runner_unconfirmed")
    assert (await _claim(session, claim_id)).exit_proof is None
    assert await _lock_present(terraform_state)


async def test_a_restart_leaves_a_replacement_writer_s_lock_alone(session, terraform_state):
    user_id = await _seed_user(session)
    await _seed_config(session)
    op_id, claim_id = await _operation_with_lock(session, user_id)
    Path(terraform_state.store._local_fs().path(_uri(terraform_state.store))).unlink()
    replacement = _terraform_lock(terraform_state, lock_id="new-writer")

    with patch(
        "app.services.infrastructure_operations.current_runner",
        return_value={**RUNNER, "container_start": "boot-1:999", "pid": 1},
    ):
        await ops.reconcile_on_startup(session)
    await session.commit()
    await ops.settle_pending_locks()

    assert (await _claim(session, claim_id)).outcome == "foreign"
    assert (await terraform_state.store.read_current(_uri(terraform_state.store), max_bytes=4096)).data == replacement
    assert (await _op(session, op_id)).status == "interrupted"


# ---------------------------------------------------------------------------
# administrator recovery
# ---------------------------------------------------------------------------


async def _needs_recovery(session, user_id) -> tuple[int, int]:
    op_id, claim_id = await _operation_with_lock(session, user_id)
    await session.execute(
        text(
            "UPDATE infrastructure_operations SET status = 'recovery_required', error_category = 'runner_unconfirmed' "
            "WHERE id = :i"
        ).bindparams(i=op_id)
    )
    await session.commit()
    return op_id, claim_id


async def test_recovery_records_the_attestation_then_releases_the_claimed_lock(session, terraform_state):
    user_id = await _seed_user(session)
    await _seed_config(session)
    op_id, claim_id = await _needs_recovery(session, user_id)

    op = await ops.recover(session, op_id, user_id, reason="checked the old container: gone")
    await session.commit()

    assert (op.status, op.exclusive_slot, op.error_category) == ("interrupted", None, "recovered")
    assert (await _claim(session, claim_id)).exit_proof == "operator"
    assert not await _lock_present(terraform_state)
    assert await _audit_actions(session, op_id) == [
        "infrastructure_operation_recovered",
        "infrastructure_operation_lock_recovery",
    ]


async def test_a_lock_that_cannot_be_released_keeps_the_operation_in_recovery(session, terraform_state, monkeypatch):
    from app.adapters.models import StorageAccessDenied

    user_id = await _seed_user(session)
    await _seed_config(session)
    op_id, claim_id = await _needs_recovery(session, user_id)

    async def denied(uri, condition):
        raise StorageAccessDenied(uri, "AccessDenied")

    monkeypatch.setattr(terraform_state.store, "delete_current", denied)
    op = await ops.recover(session, op_id, user_id, reason="old container gone")
    await session.commit()

    assert (op.status, op.exclusive_slot, op.error_category) == ("recovery_required", 1, ops.LOCK_PENDING)
    assert "not allowed to delete the lock" in (op.message or "")
    assert op.recovered_at is not None
    assert await _lock_present(terraform_state)
    assert (await _claim(session, claim_id)).outcome == "release_denied"

    monkeypatch.undo()
    from tests.support import terraform_state as harness

    harness.install(monkeypatch, Path(terraform_state.store._local_fs()._base()).parent)
    op = await ops.recover(session, op_id, user_id, reason="access restored")
    await session.commit()
    assert (op.status, op.exclusive_slot) == ("interrupted", None)


async def test_recovery_is_refused_while_bioaf_still_sees_the_process(session, terraform_state):
    user_id = await _seed_user(session)
    await _seed_config(session)
    op_id, _claim_id = await _needs_recovery(session, user_id)

    with patch.object(ops, "_process_still_seen", return_value=True), pytest.raises(StateError):
        await ops.recover(session, op_id, user_id, reason="it stopped")
    assert await _lock_present(terraform_state)


# ---------------------------------------------------------------------------
# locks bioAF cannot attribute: reviewed by an administrator
# ---------------------------------------------------------------------------


async def _settled_by_older_code(session, user_id, module="compute") -> int:
    """An operation an earlier release settled after a crash; Terraform's own lock stayed behind."""
    op_id = await _running(session, user_id)
    run = TerraformRun(
        triggered_by_user_id=user_id, action="apply", module_name=module, status="failed", operation_id=op_id
    )
    session.add(run)
    await session.flush()
    await session.execute(
        text(
            "UPDATE infrastructure_operations SET child_run_ids = CAST(:c AS jsonb), status = 'interrupted', "
            "exclusive_slot = NULL, error_category = 'recovered' WHERE id = :i"
        ).bindparams(c=f"[{run.id}]", i=op_id)
    )
    await session.commit()
    return op_id


async def test_inspection_shows_an_unattributed_lock_as_reviewable_without_its_user(session, terraform_state):
    user_id = await _seed_user(session)
    await _seed_config(session)
    op_id = await _settled_by_older_code(session, user_id)
    _terraform_lock(terraform_state)

    [lock] = await ops.inspect_locks(session, await _op(session, op_id))

    assert lock["module"] == "compute"
    assert lock["backend"] == "gcp:bioaf-tfstate/compute/default.tflock"
    assert lock["claim"] is None
    assert lock["reviewable"] is True
    assert lock["observed"]["lock_id"] == "tf-held-lock"
    assert lock["observed"]["operation"] == "OperationTypeApply"
    assert "old-container" not in json.dumps(lock)


async def test_a_reviewed_lock_of_a_settled_operation_is_released_under_exclusion(session, terraform_state):
    user_id = await _seed_user(session)
    await _seed_config(session)
    op_id = await _settled_by_older_code(session, user_id)
    _terraform_lock(terraform_state)
    [lock] = await ops.inspect_locks(session, await _op(session, op_id))
    reviewed = ops.ReviewedLock(module="compute", version=lock["observed"]["version"], lock_id="tf-held-lock")

    op = await ops.recover(session, op_id, user_id, reason="lock left by the 2026.12 release", release_locks=[reviewed])
    await session.commit()

    assert (op.status, op.exclusive_slot) == ("interrupted", None)
    assert not await _lock_present(terraform_state)


async def test_a_lock_that_changed_since_review_is_refused(session, terraform_state):
    user_id = await _seed_user(session)
    await _seed_config(session)
    op_id = await _settled_by_older_code(session, user_id)
    _terraform_lock(terraform_state)
    [lock] = await ops.inspect_locks(session, await _op(session, op_id))
    Path(terraform_state.store._local_fs().path(_uri(terraform_state.store))).unlink()
    newer = _terraform_lock(terraform_state, lock_id="new-writer")

    with pytest.raises(ConflictError, match="changed since it was reviewed"):
        await ops.recover(
            session,
            op_id,
            user_id,
            reason="stale review",
            release_locks=[
                ops.ReviewedLock(module="compute", version=lock["observed"]["version"], lock_id="tf-held-lock")
            ],
        )
    await session.rollback()

    assert (await terraform_state.store.read_current(_uri(terraform_state.store), max_bytes=4096)).data == newer
    assert (await _op(session, op_id)).exclusive_slot is None


async def test_a_reviewed_lock_must_be_one_the_operation_used(session, terraform_state):
    user_id = await _seed_user(session)
    await _seed_config(session)
    op_id = await _settled_by_older_code(session, user_id)
    _terraform_lock(terraform_state, module="storage")

    with pytest.raises(ValidationError, match="storage"):
        await ops.recover(
            session, op_id, user_id, reason="x", release_locks=[ops.ReviewedLock(module="storage", version="local:1")]
        )


async def test_a_settled_operation_waits_for_another_operation_s_exclusion(session, terraform_state):
    user_id = await _seed_user(session)
    await _seed_config(session)
    op_id = await _settled_by_older_code(session, user_id)
    _terraform_lock(terraform_state)
    [lock] = await ops.inspect_locks(session, await _op(session, op_id))
    await _running(session, user_id)

    with pytest.raises(ops.InfrastructureBusyError):
        await ops.recover(
            session,
            op_id,
            user_id,
            reason="x",
            release_locks=[
                ops.ReviewedLock(module="compute", version=lock["observed"]["version"], lock_id="tf-held-lock")
            ],
        )
    assert await _lock_present(terraform_state)


async def test_a_settled_operation_without_reviewed_locks_is_not_recovered_again(session, terraform_state):
    user_id = await _seed_user(session)
    await _seed_config(session)
    op_id = await _settled_by_older_code(session, user_id)

    with pytest.raises(StateError, match="needs recovery"):
        await ops.recover(session, op_id, user_id, reason="x")


# ---------------------------------------------------------------------------
# the next action
# ---------------------------------------------------------------------------


async def test_after_recovery_the_next_plan_takes_the_lock_normally(session, terraform_state):
    user_id = await _seed_user(session)
    await _seed_config(session)
    op_id, _claim_id = await _needs_recovery(session, user_id)

    # The operation keeps installation-wide exclusion until its lock is recovered.
    with pytest.raises(ops.InfrastructureBusyError):
        await TerraformExecutor.run_plan(session, user_id, "compute")

    await ops.recover(session, op_id, user_id, reason="old container gone")
    await session.commit()

    def cli(cmd, **_kwargs):
        out = json.dumps({"resource_changes": []}) if cmd[1] == "show" else ""
        return MagicMock(returncode=0, stdout=out, stderr="")

    with (
        patch.object(TerraformExecutor, "_prepare_work_dir", return_value=Path("/tmp")),
        terraform_cli(side_effect=cli),
    ):
        run = await TerraformExecutor.run_plan(session, user_id, "compute")
    assert run.status == "awaiting_confirmation"
    assert not await _lock_present(terraform_state)


async def test_operations_settled_before_this_release_keep_their_outcome(session):
    """No claim is ever invented for an existing operation: one without claims recovers as before."""
    user_id = await _seed_user(session)
    op_id = await _running(session, user_id)
    await session.execute(
        text("UPDATE infrastructure_operations SET status = 'recovery_required' WHERE id = :i").bindparams(i=op_id)
    )
    await session.commit()

    op = await ops.recover(session, op_id, user_id, reason="gone")
    assert (op.status, op.exclusive_slot) == ("interrupted", None)
    assert (await session.execute(select(InfrastructureOperation.id))).scalars().all() == [op_id]


# ---------------------------------------------------------------------------
# settling a held outcome reuses the build and storage barriers
# ---------------------------------------------------------------------------


async def _lock_pending_with_build(session, user_id) -> tuple[int, int]:
    """A successful operation whose image build still runs, held only by its unreleased state lock."""
    op_id, claim_id = await _operation_with_lock(session, user_id)
    await session.execute(
        text("UPDATE infrastructure_operations SET external_builds = CAST(:b AS jsonb) WHERE id = :i").bindparams(
            b=json.dumps([{"kind": "notebook", "build_id": "b9", "status": "WORKING"}]), i=op_id
        )
    )
    await session.commit()
    await ops.finish(op_id, ops.succeeded("Deployed."))
    return op_id, claim_id


async def test_releasing_the_lock_never_releases_exclusion_under_a_running_build(session, terraform_state):
    user_id = await _seed_user(session)
    await _seed_config(session)
    op_id, claim_id = await _lock_pending_with_build(session, user_id)
    assert (await _op(session, op_id)).error_category == ops.LOCK_PENDING

    await terraform_lock.settle(claim_id, exit_proof="exited")
    await ops.settle_if_locks_released(op_id)

    op = await _op(session, op_id)
    assert op.exclusive_slot == 1, "exclusion released while an image build still runs"
    assert op.status != "succeeded"

    await ops.settle_external_build("b9", "SUCCESS")
    op = await _op(session, op_id)
    assert (op.status, op.exclusive_slot, op.message) == ("succeeded", None, "Deployed.")


async def test_recovery_keeps_the_outcome_a_command_reached_before_its_lock_was_held(session, terraform_state):
    user_id = await _seed_user(session)
    await _seed_config(session)
    op_id, _claim_id = await _operation_with_lock(session, user_id)
    await ops.finish(op_id, ops.succeeded("Deployed."))
    assert (await _op(session, op_id)).error_category == ops.LOCK_PENDING

    op = await ops.recover(session, op_id, user_id, reason="released by hand after access was fixed")
    await session.commit()

    op = await _op(session, op_id)
    assert (op.status, op.exclusive_slot, op.message) == ("succeeded", None, "Deployed.")
    assert op.recovered_at is not None
    assert not await _lock_present(terraform_state)


async def test_recovering_an_unconfirmed_process_waits_for_its_running_build(session, terraform_state):
    user_id = await _seed_user(session)
    await _seed_config(session)
    op_id = await _running(session, user_id)
    await session.execute(
        text(
            "UPDATE infrastructure_operations SET status = 'recovery_required', error_category = 'runner_unconfirmed', "
            "external_builds = CAST(:b AS jsonb) WHERE id = :i"
        ).bindparams(b=json.dumps([{"kind": "notebook", "build_id": "b7", "status": "WORKING"}]), i=op_id)
    )
    await session.commit()

    await ops.recover(session, op_id, user_id, reason="old container gone")
    await session.commit()

    op = await _op(session, op_id)
    assert op.exclusive_slot == 1, "recovery released exclusion while an image build still runs"
    await ops.settle_external_build("b7", "SUCCESS")
    op = await _op(session, op_id)
    assert (op.status, op.exclusive_slot, op.error_category) == ("interrupted", None, "recovered")


async def test_a_crash_during_init_leaves_the_module_recoverable(session, terraform_state):
    """init runs before bioAF's lock and may leave Terraform's own init lock; the claim recorded before it
    keeps the module and backend findable even when the run row is lost."""
    user_id = await _seed_user(session)
    await _seed_config(session)
    op_id = await _running(session, user_id)
    seen_claims: list = []

    async def init_then_crash(*_args, **_kwargs):
        from app.models.terraform_lock_claim import TerraformLockClaim

        async with __import__("app.database", fromlist=["x"]).async_session_factory() as other:
            seen_claims.extend(
                (await other.execute(select(TerraformLockClaim.status, TerraformLockClaim.module))).all()
            )
        _terraform_lock(terraform_state, lock_id="init-lock")
        raise RuntimeError("backend container killed during init")

    token = ops._current.set(op_id)
    try:
        with (
            patch.object(TerraformExecutor, "_prepare_work_dir", return_value=Path("/tmp")),
            patch.object(TerraformExecutor, "_run_init", side_effect=init_then_crash),
        ):
            await TerraformExecutor.run_plan(session, user_id, "compute")
    finally:
        ops._reset(token)
    await session.rollback()  # the run row never committed

    assert seen_claims == [("preparing", "compute")]
    await ops.finish(op_id, ops.failed("Planning failed.", "plan_failed"))
    [lock] = await ops.inspect_locks(session, await _op(session, op_id))
    assert (lock["module"], lock["reviewable"], lock["observed"]["lock_id"]) == ("compute", True, "init-lock")

    reviewed = ops.ReviewedLock(module="compute", version=lock["observed"]["version"], lock_id="init-lock")
    await ops.recover(session, op_id, user_id, reason="init lock left by the crash", release_locks=[reviewed])
    await session.commit()
    assert not await _lock_present(terraform_state)


async def test_a_lock_write_still_running_after_the_executor_gives_up_is_not_settled_early(
    session, terraform_state, monkeypatch
):
    """take() times out, the executor's cleanup runs, and only then does the write land: it is released."""
    import asyncio

    from app.adapters.storage import workers

    user_id = await _seed_user(session)
    await _seed_config(session)
    op_id = await _running(session, user_id)
    monkeypatch.setattr(terraform_lock, "CALL_TIMEOUT_SECONDS", 0.05)
    write = terraform_state.store.write_bytes_create_only
    proceed = asyncio.Event()

    async def slow_write(uri, data, **kwargs):
        if uri.endswith(".tflock"):  # the state guard's own create-only writes are not delayed
            await proceed.wait()
        return await write(uri, data, **kwargs)

    monkeypatch.setattr(terraform_state.store, "write_bytes_create_only", slow_write)

    def cli(cmd, **_kwargs):
        return MagicMock(
            returncode=0, stdout=json.dumps({"resource_changes": []}) if cmd[1] == "show" else "", stderr=""
        )

    from app.models.terraform_lock_claim import TerraformLockClaim

    token = ops._current.set(op_id)
    try:
        with (
            patch.object(TerraformExecutor, "_prepare_work_dir", return_value=Path("/tmp")),
            terraform_cli(side_effect=cli),
        ):
            run = await TerraformExecutor.run_plan(session, user_id, "compute")
        run_status = run.status
        await session.commit()
        await ops.finish(op_id, ops.failed("Planning failed.", "plan_failed"))
        session.expire_all()
        status_while_writing = (await session.execute(select(TerraformLockClaim.status))).scalar_one()
    finally:
        ops._reset(token)
        proceed.set()  # never leave the tracked write waiting (it would hold the test's shutdown)
    assert run_status == "failed"
    assert status_while_writing != "settled", "the claim settled while its lock write was still running"
    for _ in range(300):
        op = await _op(session, op_id)
        if op.exclusive_slot is None and not workers.running():
            break
        await asyncio.sleep(0.01)
    assert not await _lock_present(terraform_state)
    assert (op.status, op.exclusive_slot) == ("failed", None)


async def test_a_lock_settled_while_the_outcome_is_recorded_does_not_strand_the_operation(
    session, terraform_state, monkeypatch
):
    """The last claim settles (and its resume runs) between finish() deciding and recording: no stale hold."""
    user_id = await _seed_user(session)
    await _seed_config(session)
    op_id, claim_id = await _operation_with_lock(session, user_id)
    update = ops.OperationHandle._update
    raced = []

    async def update_after_a_racing_settle(self, change, **kwargs):
        if not raced:
            raced.append(True)
            await terraform_lock.settle(claim_id, exit_proof="exited")
            await ops.settle_if_locks_released(op_id)
        return await update(self, change, **kwargs)

    monkeypatch.setattr(ops.OperationHandle, "_update", update_after_a_racing_settle)
    await ops.finish(op_id, ops.succeeded("Deployed."))

    op = await _op(session, op_id)
    assert (op.status, op.exclusive_slot) == ("succeeded", None)
