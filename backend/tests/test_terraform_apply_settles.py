"""Applying a confirmed plan through the Terraform apply route settles its operation and run.

Live on the AWS throwaway (2026-12-16): the apply finished in Terraform, but the route never
returned. The request's session had linked the run to its operation (``terraform_runs.operation_id``,
a foreign key, so PostgreSQL holds a key-share lock on the operation row) and kept that transaction
open until the stream ended. Settling the operation clears ``exclusive_slot``, a unique column, which
needs a stronger row lock: it waited for the request's transaction, which waited for it. The run
stayed "awaiting_confirmation" and the operation "running", holding installation-wide exclusion.
"""

from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import Session

from app.services import infrastructure_operations as ops_module
from app.services import terraform_executor
from app.services.terraform_executor import TerraformExecutor, TerraformProgressEvent

pytestmark = pytest.mark.asyncio


class _LockBounded(Session):
    """The operation's own sessions give up on a row lock after 5 s, so a deadlock fails the test."""


@event.listens_for(_LockBounded, "after_begin")
def _bound_lock_waits(session, transaction, connection):
    connection.exec_driver_sql("SET LOCAL lock_timeout = '5s'")


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


def _events(body: str) -> list[str]:
    return [json.loads(line[6:])["event_type"] for line in body.splitlines() if line.startswith("data: ")]


@pytest.mark.parametrize("outcome", ["apply_complete", "apply_error"])
async def test_an_apply_that_joins_its_operation_settles_both(
    client, admin_token, admin_user, session, db_engine, monkeypatch, outcome
):
    from app.models.component import TerraformRun

    run = TerraformRun(
        triggered_by_user_id=admin_user.id, action="plan", module_name="compute", status="awaiting_confirmation"
    )
    session.add(run)
    await session.commit()
    run_id = run.id

    async def apply(session, run_id, user_id):
        # What the real apply does to its own session before Terraform runs: link the run to the
        # operation that owns it, then record the outcome on the run.
        row = await session.get(TerraformRun, run_id)
        await TerraformExecutor._join_operation(session, row)
        yield TerraformProgressEvent(event_type="progress", message="applying")
        row.status = "completed" if outcome == "apply_complete" else "failed"
        await session.flush()
        yield TerraformProgressEvent(event_type=outcome, message="done")

    monkeypatch.setattr(TerraformExecutor, "run_apply", staticmethod(apply))
    bounded = async_sessionmaker(
        db_engine, class_=AsyncSession, sync_session_class=_LockBounded, expire_on_commit=False
    )
    monkeypatch.setattr("app.services.infrastructure_operations._session_factory", lambda: bounded)

    response = await asyncio.wait_for(
        client.post(f"/api/v1/infrastructure/terraform/apply/{run_id}", headers=_auth(admin_token)), timeout=20
    )
    assert _events(response.text)[-1] == outcome

    factory = async_sessionmaker(db_engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as other:
        status = (await other.execute(text("SELECT status FROM terraform_runs WHERE id = :i"), {"i": run_id})).scalar()
        op = (
            await other.execute(
                text(
                    "SELECT o.status, o.exclusive_slot FROM infrastructure_operations o "
                    "JOIN terraform_runs r ON r.operation_id = o.id WHERE r.id = :i"
                ),
                {"i": run_id},
            )
        ).one()
    assert status == ("completed" if outcome == "apply_complete" else "failed")
    assert op.status == ("succeeded" if outcome == "apply_complete" else "failed")
    assert op.exclusive_slot is None


# --- One reviewed plan is applied once (review of 1e1ae20f) ---------------------------------------
#
# The operation used to release exclusion before the request committed the run's outcome, and the
# route checked the run's status only before taking exclusion. A second request for the same plan in
# that interval was admitted against the stale "awaiting_confirmation" and applied it again; when it
# failed it overwrote the first outcome and took over the run's operation link.


async def _plan(session, admin_user):
    from app.models.component import TerraformRun

    run = TerraformRun(
        triggered_by_user_id=admin_user.id, action="plan", module_name="compute", status="awaiting_confirmation"
    )
    session.add(run)
    await session.commit()
    return run.id


def _scripted_apply(calls: list[int], outcomes: list[str], gate: asyncio.Event | None = None):
    from app.models.component import TerraformRun

    async def apply(session, run_id, user_id):
        calls.append(run_id)
        outcome = outcomes[min(len(calls), len(outcomes)) - 1]
        row = await session.get(TerraformRun, run_id)
        await TerraformExecutor._join_operation(session, row)
        row.status = "applying"
        await session.flush()
        await ops_module.record_terraform_launch(run_id, "apply", "compute")  # where the executor launches Terraform
        yield TerraformProgressEvent(event_type="progress", message="applying")
        if gate is not None:
            await gate.wait()
        row.status = "completed" if outcome == "apply_complete" else "failed"
        await session.flush()
        yield TerraformProgressEvent(event_type=outcome, message="done")

    return apply


async def _run_and_link(db_engine, run_id):
    factory = async_sessionmaker(db_engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as other:
        return (
            await other.execute(text("SELECT status, operation_id FROM terraform_runs WHERE id = :i"), {"i": run_id})
        ).one()


async def _operations(db_engine):
    factory = async_sessionmaker(db_engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as other:
        return (
            await other.execute(
                text("SELECT id, status FROM infrastructure_operations WHERE action = 'terraform_apply' ORDER BY id")
            )
        ).all()


@pytest.mark.parametrize("outcome", ["apply_complete", "apply_error"])
async def test_a_second_request_after_the_slot_is_released_does_not_apply_again(
    client, admin_token, admin_user, session, db_engine, monkeypatch, outcome
):
    from app.services import infrastructure_operations as ops

    run_id = await _plan(session, admin_user)
    calls: list[int] = []
    monkeypatch.setattr(TerraformExecutor, "run_apply", staticmethod(_scripted_apply(calls, [outcome, "apply_error"])))

    released, resume = asyncio.Event(), asyncio.Event()
    real_finish = ops.finish

    async def finish_then_pause(operation_id, result):
        await real_finish(operation_id, result)
        if not released.is_set():
            released.set()  # the slot is free now; the first request has not returned yet
            await resume.wait()

    monkeypatch.setattr(ops, "finish", finish_then_pause)
    first = asyncio.create_task(
        client.post(f"/api/v1/infrastructure/terraform/apply/{run_id}", headers=_auth(admin_token))
    )
    await asyncio.wait_for(released.wait(), timeout=20)
    try:
        second = await asyncio.wait_for(
            client.post(f"/api/v1/infrastructure/terraform/apply/{run_id}", headers=_auth(admin_token)), timeout=10
        )
    finally:
        resume.set()
    first_response = await asyncio.wait_for(first, timeout=20)

    assert second.status_code == 409
    assert "is not awaiting confirmation" in second.json()["detail"]
    assert _events(first_response.text)[-1] == outcome
    assert calls == [run_id]
    status, link = await _run_and_link(db_engine, run_id)
    first_op = (await _operations(db_engine))[0]
    assert status == ("completed" if outcome == "apply_complete" else "failed")
    assert link == first_op.id


async def test_a_request_that_read_the_plan_before_the_first_settled_is_refused_after_admission(
    client, admin_token, admin_user, session, db_engine, monkeypatch
):
    """The second request saw "awaiting_confirmation", then took exclusion after the first settled."""
    import app.api.terraform_executor as route

    run_id = await _plan(session, admin_user)
    calls: list[int] = []
    gate = asyncio.Event()
    monkeypatch.setattr(
        TerraformExecutor, "run_apply", staticmethod(_scripted_apply(calls, ["apply_complete", "apply_error"], gate))
    )

    real_accept = route._accept
    second_read, first_done = asyncio.Event(), asyncio.Event()
    accepted: list[int] = []

    async def accept(current_user, action, key=None, inputs=None):
        if accepted:  # the second request: it has read the run already; let the first finish first
            second_read.set()
            await first_done.wait()
            op_id = await real_accept(current_user, action, key, inputs)
            accepted.append(op_id)
            return op_id
        op_id = await real_accept(current_user, action, key, inputs)
        accepted.append(op_id)
        # The first request holds exclusion but has not claimed the plan yet when the second reads it.
        await second_read.wait()
        return op_id

    monkeypatch.setattr(route, "_accept", accept)
    first = asyncio.create_task(
        client.post(f"/api/v1/infrastructure/terraform/apply/{run_id}", headers=_auth(admin_token))
    )
    while not accepted:
        await asyncio.sleep(0.02)
    second = asyncio.create_task(
        client.post(f"/api/v1/infrastructure/terraform/apply/{run_id}", headers=_auth(admin_token))
    )
    await asyncio.wait_for(second_read.wait(), timeout=20)
    gate.set()
    await asyncio.wait_for(first, timeout=20)
    first_done.set()
    second_response = await asyncio.wait_for(second, timeout=20)

    assert second_response.status_code == 409
    assert calls == [run_id]
    status, link = await _run_and_link(db_engine, run_id)
    assert (status, link) == ("completed", accepted[0])
    # The refused request's operation settles and does not hold exclusion.
    ops_rows = await _operations(db_engine)
    assert [row.status for row in ops_rows] == ["succeeded", "failed"]


async def test_an_interrupted_stream_settles_terraform_and_the_request_before_the_operation():
    """On disconnect the executor stops first, then the request records it, then exclusion ends."""
    from unittest.mock import patch

    from app.services import infrastructure_operations as ops

    order: list[str] = []

    async def executor():
        try:
            yield TerraformProgressEvent(event_type="progress")
            await asyncio.sleep(3600)
        finally:
            order.append("executor settled")

    async def settle(kind):
        order.append(f"request {kind}")

    async def finish(operation_id, result):
        order.append(f"operation {result.status}")

    async def noop(*_a, **_k):
        return None

    with (
        patch.object(ops, "finish", finish),
        patch.object(ops, "_start", noop),
        patch.object(ops.OperationHandle, "step", noop),
    ):
        stream = ops.operation_stream(1, executor(), terminal="terraform", settle=settle)
        assert (await stream.__anext__()).event_type == "progress"
        await stream.aclose()
    assert order == ["executor settled", "request interrupted", "operation interrupted"]


# --- Recovery when an apply fails part way (review of 1048be28) -----------------------------------


async def _op_rows(db_engine):
    factory = async_sessionmaker(db_engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as other:
        return (
            await other.execute(
                text(
                    "SELECT id, status, exclusive_slot, error_category FROM infrastructure_operations "
                    "WHERE action = 'terraform_apply' ORDER BY id"
                )
            )
        ).all()


def _after_success(calls: list[int], fault):
    """Terraform succeeds; then recording the result fails as ``fault`` makes it."""
    from app.models.component import TerraformRun

    async def apply(session, run_id, user_id):
        calls.append(run_id)
        row = await session.get(TerraformRun, run_id)
        await TerraformExecutor._join_operation(session, row)
        row.status = "applying"
        await session.flush()
        await ops_module.record_terraform_launch(run_id, "apply", "compute")  # where the executor launches Terraform
        yield TerraformProgressEvent(event_type="progress", message="applying")
        row.status = "completed"
        await session.flush()
        yield TerraformProgressEvent(event_type="apply_complete", message="Apply complete")
        await fault(session)

    return apply


async def _audit_fails(session):
    # The executor's audit entry after the terminal event, failing in PostgreSQL.
    await session.execute(text("SELECT 1/0"))


async def _commit_fails(session):
    """A violation PostgreSQL only reports at commit: a deferred unique constraint on a temporary table."""
    await session.execute(
        text(
            "CREATE TEMP TABLE IF NOT EXISTS commit_probe (v int, "
            "CONSTRAINT commit_probe_v UNIQUE (v) DEFERRABLE INITIALLY DEFERRED) ON COMMIT DROP"
        )
    )
    await session.execute(text("INSERT INTO commit_probe (v) VALUES (1), (1)"))
    # The insert itself succeeded: only the commit can fail now.
    assert (await session.execute(text("SELECT count(*) FROM commit_probe"))).scalar_one() == 2


@pytest.mark.parametrize("fault", [_audit_fails, _commit_fails], ids=["audit write", "request commit"])
async def test_an_apply_whose_result_cannot_be_recorded_is_never_applied_again(
    client, admin_token, admin_user, session, db_engine, monkeypatch, fault
):
    run_id = await _plan(session, admin_user)
    calls: list[int] = []
    monkeypatch.setattr(TerraformExecutor, "run_apply", staticmethod(_after_success(calls, fault)))

    first = await client.post(f"/api/v1/infrastructure/terraform/apply/{run_id}", headers=_auth(admin_token))
    events = _events(first.text)
    # One consistent result: never "complete" followed by an error.
    assert events.count("apply_complete") == 0
    assert events[-1] == "apply_error"
    assert "could not record the result" in first.text

    status, link = await _run_and_link(db_engine, run_id)
    ops_rows = await _op_rows(db_engine)
    assert status == "applying" and link == ops_rows[0].id
    assert (ops_rows[0].status, ops_rows[0].exclusive_slot, ops_rows[0].error_category) == (
        "recovery_required",
        1,
        "outcome_not_saved",
    )

    again = await client.post(f"/api/v1/infrastructure/terraform/apply/{run_id}", headers=_auth(admin_token))
    assert again.status_code == 409
    assert calls == [run_id]


async def test_the_deferred_violation_fails_at_commit_and_not_before(session, admin_user):
    """Control for the fault above: the insert succeeds; the commit is what fails."""
    from sqlalchemy.exc import DBAPIError

    _ = admin_user
    await _commit_fails(session)  # raises nothing: the violation is deferred
    with pytest.raises(DBAPIError):
        await session.commit()
    await session.rollback()


@pytest.mark.parametrize("fault", ["database error", "cancelled"])
async def test_a_request_stopped_at_its_claim_releases_exclusion_and_the_plan(
    client, admin_token, admin_user, session, db_engine, monkeypatch, fault
):
    import app.api.terraform_executor as route

    run_id = await _plan(session, admin_user)
    calls: list[int] = []
    monkeypatch.setattr(TerraformExecutor, "run_apply", staticmethod(_scripted_apply(calls, ["apply_complete"])))
    real_update = route.update

    def broken_update(table):
        if fault == "cancelled":
            raise asyncio.CancelledError()
        # A claim PostgreSQL rejects (NOT NULL), as a real database error at that statement.
        return real_update(table).values(triggered_by_user_id=None)

    monkeypatch.setattr(route, "update", broken_update)
    with pytest.raises(BaseException):
        response = await client.post(f"/api/v1/infrastructure/terraform/apply/{run_id}", headers=_auth(admin_token))
        if response.status_code >= 500:
            raise RuntimeError("500")
    monkeypatch.setattr(route, "update", real_update)

    ops_rows = await _op_rows(db_engine)
    assert [(row.status, row.exclusive_slot) for row in ops_rows] == [("interrupted", None)]
    assert (await _run_and_link(db_engine, run_id)) == ("awaiting_confirmation", None)

    retry = await client.post(f"/api/v1/infrastructure/terraform/apply/{run_id}", headers=_auth(admin_token))
    assert retry.status_code == 200 and _events(retry.text)[-1] == "apply_complete"
    assert calls == [run_id]


async def test_a_disconnect_while_the_headers_are_sent_releases_exclusion_and_the_plan(
    client, admin_token, admin_user, session, db_engine, monkeypatch
):
    import app.main as main_module

    run_id = await _plan(session, admin_user)
    calls: list[int] = []
    monkeypatch.setattr(TerraformExecutor, "run_apply", staticmethod(_scripted_apply(calls, ["apply_complete"])))
    path = f"/api/v1/infrastructure/terraform/apply/{run_id}"
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [(b"host", b"test"), (b"authorization", f"Bearer {admin_token}".encode())],
        "client": ("127.0.0.1", 1),
        "server": ("test", 80),
        "state": {},
    }

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        if message["type"] == "http.response.start":
            raise OSError("client went away")

    with pytest.raises(OSError):
        await main_module.app(scope, receive, send)

    assert calls == []
    ops_rows = await _op_rows(db_engine)
    assert [(row.status, row.exclusive_slot) for row in ops_rows] == [("interrupted", None)]
    assert (await _run_and_link(db_engine, run_id)) == ("awaiting_confirmation", None)

    retry = await client.post(path, headers=_auth(admin_token))
    assert retry.status_code == 200 and calls == [run_id]


async def test_a_refusal_before_the_first_event_restores_the_plan(
    client, admin_token, admin_user, session, db_engine, monkeypatch
):
    from app.exceptions import StateError

    run_id = await _plan(session, admin_user)

    async def refuses(session, run_id, user_id):
        raise StateError("refused before Terraform ran")
        yield  # pragma: no cover

    monkeypatch.setattr(TerraformExecutor, "run_apply", staticmethod(refuses))
    response = await client.post(f"/api/v1/infrastructure/terraform/apply/{run_id}", headers=_auth(admin_token))
    assert _events(response.text)[-1] == "apply_error"
    assert (await _run_and_link(db_engine, run_id)) == ("awaiting_confirmation", None)
    ops_rows = await _op_rows(db_engine)
    assert [(row.status, row.exclusive_slot) for row in ops_rows] == [("failed", None)]


# --- Operation ownership and administrator recovery (review of c57317f8) ---------------------------


async def _recover(client, admin_token, op_id):
    return await client.post(
        f"/api/v1/infrastructure/operations/{op_id}/recover",
        headers=_auth(admin_token),
        json={"confirm": True, "reason": "checked the infrastructure", "release_locks": []},
    )


@pytest.mark.parametrize("fault", [_audit_fails, _commit_fails], ids=["audit write", "request commit"])
async def test_after_recovery_the_same_plan_is_still_refused(
    client, admin_token, admin_user, session, db_engine, monkeypatch, fault
):
    """The launch decision holds through every settlement callback, and recovery settles the run."""
    run_id = await _plan(session, admin_user)
    calls: list[int] = []
    monkeypatch.setattr(TerraformExecutor, "run_apply", staticmethod(_after_success(calls, fault)))
    first = await client.post(f"/api/v1/infrastructure/terraform/apply/{run_id}", headers=_auth(admin_token))
    assert _events(first.text)[-1] == "apply_error"
    status, link = await _run_and_link(db_engine, run_id)
    op_id = (await _op_rows(db_engine))[0].id
    assert (status, link) == ("applying", op_id)

    during = await client.post(f"/api/v1/infrastructure/terraform/apply/{run_id}", headers=_auth(admin_token))
    assert during.status_code == 409
    recovered = await _recover(client, admin_token, op_id)
    assert recovered.status_code == 200, recovered.text
    status, link = await _run_and_link(db_engine, run_id)
    assert (status, link) == ("failed", op_id)  # settled together with its operation, never "applying"

    after = await client.post(f"/api/v1/infrastructure/terraform/apply/{run_id}", headers=_auth(admin_token))
    assert after.status_code == 409
    assert calls == [run_id]


async def test_recovery_is_refused_while_the_runs_terraform_process_is_tracked(
    client, admin_token, admin_user, session, db_engine, monkeypatch
):
    import os
    from types import SimpleNamespace

    run_id = await _plan(session, admin_user)
    calls: list[int] = []
    monkeypatch.setattr(TerraformExecutor, "run_apply", staticmethod(_after_success(calls, _audit_fails)))
    await client.post(f"/api/v1/infrastructure/terraform/apply/{run_id}", headers=_auth(admin_token))
    op_id = (await _op_rows(db_engine))[0].id

    # A process for the run is still alive as far as this server can tell.
    monkeypatch.setitem(terraform_executor._active_processes, run_id, SimpleNamespace(pid=os.getpid(), returncode=None))
    refused = await _recover(client, admin_token, op_id)
    assert refused.status_code == 409
    row = (await _op_rows(db_engine))[0]
    assert (row.status, row.exclusive_slot) == ("recovery_required", 1)

    terraform_executor._active_processes.pop(run_id)
    assert (await _recover(client, admin_token, op_id)).status_code == 200
    row = (await _op_rows(db_engine))[0]
    assert row.exclusive_slot is None


async def test_the_claimed_run_is_listed_on_its_operation_while_it_applies(
    client, admin_token, admin_user, session, db_engine, monkeypatch
):
    run_id = await _plan(session, admin_user)
    calls: list[int] = []
    gate = asyncio.Event()
    monkeypatch.setattr(TerraformExecutor, "run_apply", staticmethod(_scripted_apply(calls, ["apply_complete"], gate)))
    applying = asyncio.create_task(
        client.post(f"/api/v1/infrastructure/terraform/apply/{run_id}", headers=_auth(admin_token))
    )
    factory = async_sessionmaker(db_engine, class_=AsyncSession, expire_on_commit=False)
    children: list = []
    for _ in range(200):
        async with factory() as other:
            children = (
                (
                    await other.execute(
                        text("SELECT child_run_ids FROM infrastructure_operations WHERE action = 'terraform_apply'")
                    )
                )
                .scalars()
                .all()
            )
        if calls and children:
            break
        await asyncio.sleep(0.02)
    assert children and run_id in (children[0] or [])
    gate.set()
    await asyncio.wait_for(applying, timeout=20)


async def test_a_crash_after_the_claim_and_before_the_stream_is_reconciled_at_startup(
    admin_user, session, db_engine, monkeypatch
):
    """No cleanup runs in a crash: startup must settle the operation and its claimed run together."""
    from sqlalchemy import update

    from app.models.component import TerraformRun
    from app.services import infrastructure_operations as ops

    run_id = await _plan(session, admin_user)
    op_id, _ = await ops.accept(
        action="terraform_apply",
        principal=ops.Principal(user_id=admin_user.id),
        idempotency_key=None,
        inputs={"run_id": run_id},
    )
    await session.execute(
        update(TerraformRun).where(TerraformRun.id == run_id).values(status="applying", operation_id=op_id)
    )
    await ops.OperationHandle(op_id).attach_run(run_id)
    await session.commit()

    factory = async_sessionmaker(db_engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as fresh:
        await ops.reconcile_on_startup(fresh)
        await fresh.commit()
    # The operation never started (no runner), so Terraform never ran: the plan is ready again.
    assert await _run_and_link(db_engine, run_id) == ("awaiting_confirmation", None)
    row = [r for r in await _op_rows(db_engine) if r.id == op_id][0]
    assert (row.status, row.exclusive_slot) == ("interrupted", None)


# --- Every executor caller keeps a used plan used (review of 892fa032) ------------------------------


async def _real_plan(session):
    """A reviewed compute plan from the real executor, committed as the stack caller commits it."""
    from tests.test_terraform_executor import (
        _make_plan_output,
        _make_show_json_output,
        _mock_subprocess_run,
        _patch_work_dir,
        _seed_gcp_config,
        _seed_user,
    )
    from tests.support.terraform_cli import terraform_cli

    user_id = await _seed_user(session)
    await _seed_gcp_config(session, configured=True, initialized=True)
    show_stdout = _make_show_json_output(1)

    def mock_plan(cmd, **kwargs):
        if "show" in cmd:
            return _mock_subprocess_run(show_stdout)
        return _mock_subprocess_run(_make_plan_output(1))

    with terraform_cli(side_effect=mock_plan):
        with _patch_work_dir():
            run = await TerraformExecutor.run_plan(session=session, user_id=user_id, module_name="compute")
    await session.commit()
    return run.id, user_id


def _real_apply_patches(launches: list):
    from unittest.mock import patch

    from tests.test_terraform_executor import _mock_async_process, _mock_subprocess_run, _patch_work_dir
    from tests.support.terraform_cli import terraform_cli

    def launch(*args, **kwargs):
        launches.append(args)
        return _mock_async_process('{"@level":"info","type":"apply_complete"}\n', returncode=0)

    return (
        patch("asyncio.create_subprocess_exec", side_effect=launch),
        terraform_cli(return_value=_mock_subprocess_run("{}")),
        _patch_work_dir(),
    )


async def test_a_stack_style_caller_whose_transaction_rolls_back_cannot_reuse_the_plan(
    client, admin_token, admin_user, session, db_engine
):
    """The launch is committed on the operation before Terraform starts; a caller's rollback cannot undo it."""
    from app.services import infrastructure_operations as ops

    run_id, user_id = await _real_plan(session)
    op_id, _ = await ops.accept(
        action="terraform_apply", principal=ops.Principal(user_id=admin_user.id), idempotency_key=None, inputs={}
    )
    launches: list = []
    factory = async_sessionmaker(db_engine, class_=AsyncSession, expire_on_commit=False)

    async def body(handle):
        p = _real_apply_patches(launches)
        async with factory() as bg:
            with p[0], p[1], p[2]:
                async for _ in TerraformExecutor.run_apply(session=bg, run_id=run_id, user_id=user_id):
                    pass
            await bg.rollback()  # a failed hook, audit or commit: none of the caller's work is kept
        return ops.failed("could not record")

    await ops.run_operation(op_id, body)
    assert len(launches) == 1
    # The run row went back with the rollback; the operation's launch record did not.
    assert (await _run_and_link(db_engine, run_id))[0] == "awaiting_confirmation"
    row = [r for r in await _op_rows(db_engine) if r.id == op_id][0]
    assert (row.status, row.exclusive_slot, row.error_category) == ("recovery_required", 1, "outcome_not_saved")
    again = await client.post(f"/api/v1/infrastructure/terraform/apply/{run_id}", headers=_auth(admin_token))
    assert again.status_code == 409 and len(launches) == 1
    assert (await _recover(client, admin_token, op_id)).status_code == 200
    assert (await _run_and_link(db_engine, run_id))[0] == "failed"  # recovery settles the run
    after = await client.post(f"/api/v1/infrastructure/terraform/apply/{run_id}", headers=_auth(admin_token))
    assert after.status_code == 409 and len(launches) == 1


async def test_an_interruption_before_terraform_launches_records_no_launch(admin_user, session, db_engine):
    """Nothing ran: no launch is recorded, and a caller that rolls back keeps the reviewed plan."""
    from app.services import infrastructure_operations as ops

    run_id, user_id = await _real_plan(session)
    op_id, _ = await ops.accept(
        action="terraform_apply", principal=ops.Principal(user_id=admin_user.id), idempotency_key=None, inputs={}
    )
    launches: list = []
    factory = async_sessionmaker(db_engine, class_=AsyncSession, expire_on_commit=False)

    async def body(handle):
        p = _real_apply_patches(launches)
        async with factory() as bg:
            with p[0], p[1], p[2]:
                events = TerraformExecutor.run_apply(session=bg, run_id=run_id, user_id=user_id)
                assert (await events.__anext__()).event_type == "planned_resources"  # before the subprocess
                await events.aclose()
            await bg.rollback()
        return ops.OperationResult("interrupted", "closed", "interrupted")

    await ops.run_operation(op_id, body)
    assert launches == []
    assert (await _run_and_link(db_engine, run_id))[0] == "awaiting_confirmation"
    row = [r for r in await _op_rows(db_engine) if r.id == op_id][0]
    assert (row.status, row.exclusive_slot) == ("interrupted", None)


async def _stream_with(settle, events_list, terminal):
    from unittest.mock import patch

    from app.services import infrastructure_operations as ops

    finished: list = []

    async def events():
        for e in events_list:
            yield e

    async def finish(operation_id, result):
        finished.append((result.status, result.category))

    async def noop(*_a, **_k):
        return None

    with (
        patch.object(ops, "finish", finish),
        patch.object(ops, "_start", noop),
        patch.object(ops.OperationHandle, "step", noop),
    ):
        stream = ops.operation_stream(1, events(), terminal=terminal, settle=settle)
        seen = []
        try:
            async for e in stream:
                seen.append(e.event_type)
        except ops.OutcomeNotSaved:
            seen.append("outcome not saved")
    return seen, finished


async def test_a_stack_that_cannot_record_its_outcome_reports_no_success():
    """The stack route's final commit failing must not leave a succeeded operation (finding 1)."""

    async def settle(kind):
        if kind == "outcome":
            raise RuntimeError("commit failed")

    seen, finished = await _stream_with(
        settle,
        [
            TerraformProgressEvent(event_type="apply_complete", message="module"),
            TerraformProgressEvent(event_type="stack_complete", message="done"),
        ],
        "stack",
    )
    # A module's apply_complete still passes through; the stack's own result is withheld.
    assert seen == ["apply_complete", "outcome not saved"]
    assert finished == [("recovery_required", "outcome_not_saved")]


async def test_an_interruption_that_cannot_be_recorded_requires_recovery():
    """Finding 2: a failed interruption write never releases exclusion."""
    from unittest.mock import patch

    from app.services import infrastructure_operations as ops

    finished: list = []

    async def executor():
        yield TerraformProgressEvent(event_type="progress")
        await asyncio.sleep(3600)

    async def settle(kind):
        if kind == "interrupted":
            raise RuntimeError("could not record the interruption")

    async def finish(operation_id, result):
        finished.append((result.status, result.category))

    async def noop(*_a, **_k):
        return None

    with (
        patch.object(ops, "finish", finish),
        patch.object(ops, "_start", noop),
        patch.object(ops.OperationHandle, "step", noop),
    ):
        stream = ops.operation_stream(1, executor(), terminal="terraform", settle=settle)
        await stream.__anext__()
        await stream.aclose()
    assert finished == [("recovery_required", "outcome_not_saved")]


# --- Review of 2148ec2f -----------------------------------------------------------------------------


async def test_a_failure_before_launch_records_no_launch(admin_user, session, db_engine):
    from unittest.mock import patch

    from app.services import infrastructure_operations as ops
    from tests.test_terraform_executor import _mock_async_process, _mock_subprocess_run, _patch_work_dir
    from tests.support.terraform_cli import terraform_cli

    run_id, user_id = await _real_plan(session)
    op_id, _ = await ops.accept(
        action="terraform_apply", principal=ops.Principal(user_id=admin_user.id), idempotency_key=None, inputs={}
    )
    factory = async_sessionmaker(db_engine, class_=AsyncSession, expire_on_commit=False)
    calls: list = []

    async def body(handle):
        proc = _mock_async_process("", returncode=1, stderr="Error")
        async with factory() as bg:
            # `terraform show` prints nothing: the executor refuses before launching the apply.
            with patch("asyncio.create_subprocess_exec", return_value=proc) as launch:
                with terraform_cli(return_value=_mock_subprocess_run("")):
                    with _patch_work_dir():
                        async for _ in TerraformExecutor.run_apply(session=bg, run_id=run_id, user_id=user_id):
                            pass
            calls.append(launch.call_count)
            await bg.commit()
        return ops.failed("apply failed")

    await ops.run_operation(op_id, body)
    assert calls == [0]
    assert (await _run_and_link(db_engine, run_id))[0] == "failed"
    row = [r for r in await _op_rows(db_engine) if r.id == op_id][0]
    assert (row.status, row.exclusive_slot) == ("failed", None)  # no launch, so no recovery needed


async def test_a_background_operation_that_fails_after_terraform_ran_requires_recovery(
    client, admin_token, admin_user, session, db_engine
):
    """Finding 2: a failed hook or phase commit after the apply never leaves a stranded run."""
    from app.services import infrastructure_operations as ops

    run_id, user_id = await _real_plan(session)
    op_id, _ = await ops.accept(
        action="terraform_apply", principal=ops.Principal(user_id=admin_user.id), idempotency_key=None, inputs={}
    )
    launches: list = []
    factory = async_sessionmaker(db_engine, class_=AsyncSession, expire_on_commit=False)

    async def body(handle):
        p = _real_apply_patches(launches)
        async with factory() as bg:
            with p[0], p[1], p[2]:
                async for _ in TerraformExecutor.run_apply(session=bg, run_id=run_id, user_id=user_id):
                    pass
            await bg.rollback()  # the post-apply hook or phase commit failed
        raise RuntimeError("post-apply hook failed")

    await ops.run_operation(op_id, body)
    assert len(launches) == 1
    row = [r for r in await _op_rows(db_engine) if r.id == op_id][0]
    assert (row.status, row.exclusive_slot, row.error_category) == ("recovery_required", 1, "outcome_not_saved")
    assert (await _recover(client, admin_token, op_id)).status_code == 200
    assert (await _run_and_link(db_engine, run_id))[0] == "failed"
    again = await client.post(f"/api/v1/infrastructure/terraform/apply/{run_id}", headers=_auth(admin_token))
    assert again.status_code == 409 and len(launches) == 1


# --- Review of 7ca92de4: an interruption between the claim and the start ----------------------------


@pytest.mark.parametrize(
    "where, fault",
    [("after claim", RuntimeError("database error")), ("after claim", asyncio.CancelledError())],
    ids=["post-claim error", "post-claim cancelled"],
)
async def test_an_operation_stopped_before_terraform_launches_leaves_the_plan_ready(
    client, admin_token, admin_user, session, db_engine, monkeypatch, where, fault
):
    """Zero apply calls must never leave a run "applying" behind a settled operation."""
    from app.services import infrastructure_operations as ops
    from app.services import terraform_executor as tx

    run_id, user_id = await _real_plan(session)
    op_id, _ = await ops.accept(
        action="terraform_apply", principal=ops.Principal(user_id=admin_user.id), idempotency_key=None, inputs={}
    )
    launches: list = []
    factory = async_sessionmaker(db_engine, class_=AsyncSession, expire_on_commit=False)
    real_progress = tx.StreamProgress
    monkeypatch.setattr(tx, "StreamProgress", MagicMock(side_effect=fault))

    async def body(handle):
        p = _real_apply_patches(launches)
        async with factory() as bg:
            with p[0], p[1], p[2]:
                async for _ in TerraformExecutor.run_apply(session=bg, run_id=run_id, user_id=user_id):
                    pass
        return ops.succeeded("unreachable")

    if isinstance(fault, asyncio.CancelledError):
        with pytest.raises(asyncio.CancelledError):
            await ops.run_operation(op_id, body)
    else:
        await ops.run_operation(op_id, body)
    assert launches == []
    row = [r for r in await _op_rows(db_engine) if r.id == op_id][0]
    assert row.exclusive_slot is None
    assert await _run_and_link(db_engine, run_id) == ("awaiting_confirmation", None)

    # Only the injected fault is removed; the simulated CLI stays for the retry.
    monkeypatch.setattr(tx, "StreamProgress", real_progress)
    p = _real_apply_patches(launches)
    with p[0], p[1], p[2]:
        retry = await client.post(f"/api/v1/infrastructure/terraform/apply/{run_id}", headers=_auth(admin_token))
    assert retry.status_code == 200
    assert _events(retry.text)[-1] == "apply_complete", retry.text
    assert len(launches) == 1
    status, _ = await _run_and_link(db_engine, run_id)
    assert status == "completed"


async def test_a_teardown_whose_completion_is_not_recorded_never_becomes_an_approval(
    client, admin_token, admin_user, session, db_engine
):
    """Review of the claim handoff: releases apply only to plans claimed for an apply."""
    import json as _json

    from app.services import infrastructure_operations as ops
    from tests.test_terraform_operations import _hook, _process, _seed, _terraform

    user_id = await _seed(session)
    await session.commit()
    op_id, _ = await ops.accept(
        action="terraform_apply", principal=ops.Principal(user_id=admin_user.id), idempotency_key=None, inputs={}
    )
    factory = async_sessionmaker(db_engine, class_=AsyncSession, expire_on_commit=False)
    destroyed: list[int] = []

    async def body(handle):
        process = _process(
            [
                _json.dumps({"type": "planned_change", "@message": "will destroy a.one"}),
                _hook("apply_complete", "a.one"),
            ]
        )
        async with factory() as bg:
            with _terraform(process):
                async for event in TerraformExecutor.run_destroy(bg, user_id, "compute"):
                    if not destroyed:
                        run_row = (
                            await bg.execute(text("SELECT id FROM terraform_runs WHERE action = 'destroy'"))
                        ).scalar_one()
                        destroyed.append(run_row)
                        await bg.commit()  # the background worker commits its progress
            await bg.rollback()  # the completion commit fails
        raise RuntimeError("completion commit failed")

    await ops.run_operation(op_id, body)
    status, link = await _run_and_link(db_engine, destroyed[0])
    assert status == "applying" and link == op_id  # never "awaiting_confirmation"
    row = [r for r in await _op_rows(db_engine) if r.id == op_id][0]
    assert (row.status, row.error_category) == ("recovery_required", "outcome_not_saved")
    assert (await _recover(client, admin_token, op_id)).status_code == 200
    assert (await _run_and_link(db_engine, destroyed[0]))[0] == "failed"


async def test_a_teardown_whose_caller_records_nothing_requires_recovery(
    client, admin_token, admin_user, session, db_engine
):
    """Review of teardown recovery: the run row goes with the rollback; the operation's launch record does not."""
    import json as _json

    from app.services import infrastructure_operations as ops
    from tests.test_terraform_operations import _hook, _process, _seed, _terraform

    user_id = await _seed(session)
    await session.commit()
    op_id, _ = await ops.accept(
        action="terraform_apply", principal=ops.Principal(user_id=admin_user.id), idempotency_key=None, inputs={}
    )
    factory = async_sessionmaker(db_engine, class_=AsyncSession, expire_on_commit=False)

    async def body(handle):
        process = _process(
            [
                _json.dumps({"type": "planned_change", "@message": "will destroy a.one"}),
                _hook("apply_complete", "a.one"),
            ]
        )
        async with factory() as bg:
            with _terraform(process):
                async for _ in TerraformExecutor.run_destroy(bg, user_id, "compute"):
                    pass
            await bg.rollback()  # the audit, progress or completion commit failed: nothing of the caller's is kept
        raise RuntimeError("could not record the teardown")

    await ops.run_operation(op_id, body)
    async with factory() as other:
        launches = (
            await other.execute(
                text("SELECT terraform_launches FROM infrastructure_operations WHERE id = :o"), {"o": op_id}
            )
        ).scalar_one()
    assert [(entry["action"], entry["module"]) for entry in launches] == [("destroy", "compute")]
    row = [r for r in await _op_rows(db_engine) if r.id == op_id][0]
    assert (row.status, row.exclusive_slot, row.error_category) == ("recovery_required", 1, "outcome_not_saved")
    # Exclusion is held: another teardown (any infrastructure action) cannot start meanwhile.
    with pytest.raises(ops.InfrastructureBusyError):
        await ops.accept(
            action="terraform_apply", principal=ops.Principal(user_id=admin_user.id), idempotency_key=None, inputs={}
        )
    assert (await _recover(client, admin_token, op_id)).status_code == 200
    assert [r for r in await _op_rows(db_engine) if r.id == op_id][0].exclusive_slot is None


async def test_a_teardown_that_fails_before_terraform_launches_needs_no_recovery(admin_user, session, db_engine):
    from unittest.mock import patch

    from app.services import infrastructure_operations as ops
    from tests.test_terraform_operations import _seed

    user_id = await _seed(session)
    await session.commit()
    op_id, _ = await ops.accept(
        action="terraform_apply", principal=ops.Principal(user_id=admin_user.id), idempotency_key=None, inputs={}
    )
    factory = async_sessionmaker(db_engine, class_=AsyncSession, expire_on_commit=False)

    async def body(handle):
        async with factory() as bg:
            with patch.object(
                TerraformExecutor, "_resolve_cloud_and_config", AsyncMock(side_effect=RuntimeError("setup"))
            ):
                with pytest.raises(RuntimeError):
                    async for _ in TerraformExecutor.run_destroy(bg, user_id, "compute"):
                        pass
            await bg.rollback()
        return ops.failed("setup failed")

    await ops.run_operation(op_id, body)
    row = [r for r in await _op_rows(db_engine) if r.id == op_id][0]
    assert (row.status, row.exclusive_slot) == ("failed", None)
    async with factory() as other:
        launches = (
            await other.execute(
                text("SELECT terraform_launches FROM infrastructure_operations WHERE id = :o"), {"o": op_id}
            )
        ).scalar_one()
    assert launches == []


async def test_a_launched_plan_restored_by_a_rollback_is_refused_by_the_route_and_the_executor(
    client, admin_token, admin_user, session, db_engine
):
    """The launch record, not the run row, decides: even an "awaiting_confirmation" row is refused."""
    from sqlalchemy import update

    from app.exceptions import StateError
    from app.models.component import TerraformRun
    from app.services import infrastructure_operations as ops

    run_id, user_id = await _real_plan(session)
    op_id, _ = await ops.accept(
        action="terraform_apply", principal=ops.Principal(user_id=admin_user.id), idempotency_key=None, inputs={}
    )
    factory = async_sessionmaker(db_engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as s:
        await s.execute(
            update(ops.InfrastructureOperation)
            .where(ops.InfrastructureOperation.id == op_id)
            .values(
                terraform_launches=[{"run_id": run_id, "action": "apply", "module": "compute"}],
                status="failed",
                exclusive_slot=None,
            )
        )
        await s.execute(update(TerraformRun).where(TerraformRun.id == run_id).values(status="awaiting_confirmation"))
        await s.commit()

    route = await client.post(f"/api/v1/infrastructure/terraform/apply/{run_id}", headers=_auth(admin_token))
    assert route.status_code == 409 and "already applied" in route.text
    launches: list = []
    p = _real_apply_patches(launches)
    with p[0], p[1], p[2], pytest.raises(StateError):
        async for _ in TerraformExecutor.run_apply(session=session, run_id=run_id, user_id=user_id):
            pass
    assert launches == []


async def test_status_polling_answers_while_a_teardown_runs_beside_a_plan_awaiting_approval(
    client, admin_token, admin_user, session, db_engine
):
    """Review of d2abb809, finding 1."""
    import json as _json

    from app.services import infrastructure_operations as ops
    from tests.test_terraform_operations import _hook, _process, _terraform

    await _plan(session, admin_user)  # a plan awaiting confirmation
    from tests.test_terraform_operations import _seed

    user_id = await _seed(session)
    await session.commit()
    op_id, _ = await ops.accept(
        action="terraform_apply", principal=ops.Principal(user_id=admin_user.id), idempotency_key=None, inputs={}
    )
    factory = async_sessionmaker(db_engine, class_=AsyncSession, expire_on_commit=False)
    polls: list[int] = []

    async def body(handle):
        process = _process(
            [
                _json.dumps({"type": "planned_change", "@message": "will destroy a.one"}),
                _hook("apply_complete", "a.one"),
            ]
        )
        async with factory() as bg:
            with _terraform(process):
                async for _ in TerraformExecutor.run_destroy(bg, user_id, "compute"):
                    polls.append(
                        (
                            await client.get("/api/v1/infrastructure/terraform/status", headers=_auth(admin_token))
                        ).status_code
                    )
                    await bg.commit()  # progress committed, as the background worker does
            await bg.commit()
        return ops.succeeded("torn down")

    await ops.run_operation(op_id, body)
    final = await client.get("/api/v1/infrastructure/terraform/status", headers=_auth(admin_token))
    assert polls and set(polls) == {200} and final.status_code == 200


async def test_an_unused_claim_is_released_even_while_another_session_holds_the_run(
    client, admin_token, admin_user, session, db_engine, monkeypatch
):
    """Review of d2abb809, finding 3: the release waits for the lock instead of skipping the run."""
    from app.exceptions import StateError

    run_id = await _plan(session, admin_user)
    factory = async_sessionmaker(db_engine, class_=AsyncSession, expire_on_commit=False)
    holding, release = asyncio.Event(), asyncio.Event()

    async def holder():
        async with factory() as other:
            await other.execute(text("SELECT id FROM terraform_runs WHERE id = :i FOR UPDATE"), {"i": run_id})
            holding.set()
            await release.wait()
            await other.rollback()

    async def refuses_before_launch(session, run_id, user_id):
        task = asyncio.create_task(holder())
        await holding.wait()
        asyncio.get_running_loop().call_later(0.5, release.set)
        try:
            raise StateError("refused before Terraform ran")
        finally:
            del task
        yield  # pragma: no cover

    monkeypatch.setattr(TerraformExecutor, "run_apply", staticmethod(refuses_before_launch))
    response = await asyncio.wait_for(
        client.post(f"/api/v1/infrastructure/terraform/apply/{run_id}", headers=_auth(admin_token)), timeout=20
    )
    assert _events(response.text)[-1] == "apply_error"
    assert await _run_and_link(db_engine, run_id) == ("awaiting_confirmation", None)
    row = (await _op_rows(db_engine))[0]
    assert row.exclusive_slot is None


# --- Review of 21d367c9 -------------------------------------------------------------------------------


@pytest.mark.parametrize("caller", ["storage", "billing"])
async def test_an_ordinary_terraform_failure_in_a_module_deploy_needs_no_recovery(
    admin_user, session, db_engine, monkeypatch, caller
):
    """Finding 1: the failed result is committed, so settlement sees an outcome and exclusion is released."""
    from app.api import billing_export, storage_deploy
    from app.models.component import TerraformRun
    from app.services import infrastructure_operations as ops

    run_id = await _plan(session, admin_user)
    await session.execute(
        text(
            "INSERT INTO platform_config (key, value) VALUES ('storage_deployed', 'true') "
            "ON CONFLICT (key) DO UPDATE SET value = 'true'"
        )
    )
    await session.commit()

    async def plan(session, user_id, module_name):
        return await session.get(TerraformRun, run_id)

    async def failing_apply(session, run_id, user_id):
        row = await session.get(TerraformRun, run_id)
        await TerraformExecutor._join_operation(session, row)
        row.status = "applying"
        await session.flush()
        await ops.record_terraform_launch(run_id, "apply", "storage")
        row.status, row.error_message = "failed", "exit status 1"
        await session.flush()
        yield TerraformProgressEvent(event_type="apply_error", message="exit status 1")

    monkeypatch.setattr(TerraformExecutor, "run_plan", staticmethod(plan))
    monkeypatch.setattr(TerraformExecutor, "run_apply", staticmethod(failing_apply))
    op_id, _ = await ops.accept(
        action="terraform_apply", principal=ops.Principal(user_id=admin_user.id), idempotency_key=None, inputs={}
    )
    factory = async_sessionmaker(db_engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as request:
        async with ops.owned(op_id):
            deploy = (
                storage_deploy.deploy_storage_module
                if caller == "storage"
                else billing_export.deploy_billing_export_module
            )
            result = await deploy(request, admin_user.id)
        await ops.finish(op_id, ops.failed("Applying failed.", "apply_failed"))
    assert result["status"] == "failed"
    assert (await _run_and_link(db_engine, run_id))[0] == "failed"
    row = [r for r in await _op_rows(db_engine) if r.id == op_id][0]
    assert (row.status, row.exclusive_slot) == ("failed", None)


async def test_a_claim_that_cannot_be_released_requires_recovery(
    client, admin_token, admin_user, session, db_engine, monkeypatch
):
    """Finding 2: a failed release never ends the operation with the plan still "applying"."""
    import app.api.terraform_executor as route
    import app.main as main_module

    run_id = await _plan(session, admin_user)
    calls: list[int] = []
    monkeypatch.setattr(TerraformExecutor, "run_apply", staticmethod(_scripted_apply(calls, ["apply_complete"])))
    monkeypatch.setattr(route, "_RESTORE_BACKOFF_SECONDS", 0.0)
    real_update = route.update
    seen: list[int] = []

    def update_then_fail(table):
        seen.append(1)
        if len(seen) == 1:
            return real_update(table)  # the claim
        return real_update(table).values(triggered_by_user_id=None)  # every release attempt is rejected

    monkeypatch.setattr(route, "update", update_then_fail)
    path = f"/api/v1/infrastructure/terraform/apply/{run_id}"
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [(b"host", b"test"), (b"authorization", f"Bearer {admin_token}".encode())],
        "client": ("127.0.0.1", 1),
        "server": ("test", 80),
        "state": {},
    }

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        if message["type"] == "http.response.start":
            raise OSError("client went away")

    with pytest.raises(OSError):
        await main_module.app(scope, receive, send)
    monkeypatch.setattr(route, "update", real_update)

    assert calls == [] and len(seen) == 1 + route._RESTORE_ATTEMPTS
    op_id = (await _op_rows(db_engine))[0].id
    row = (await _op_rows(db_engine))[0]
    assert (row.status, row.exclusive_slot, row.error_category) == ("recovery_required", 1, "claim_not_released")
    assert (await _run_and_link(db_engine, run_id))[0] == "applying"
    assert (await _recover(client, admin_token, op_id)).status_code == 200
    assert (await _run_and_link(db_engine, run_id))[0] == "failed"
    assert (await _op_rows(db_engine))[0].exclusive_slot is None


# --- Review of cb417813 -------------------------------------------------------------------------------


@pytest.mark.parametrize("caller", ["storage", "billing"])
async def test_an_interrupted_module_deploy_is_never_reported_as_completed(
    admin_user, session, db_engine, monkeypatch, caller
):
    """Inherited from main: only a confirmed apply_complete is success; billing records no dataset."""
    from app.api import billing_export, storage_deploy
    from app.models.component import TerraformRun
    from app.services import infrastructure_operations as ops
    from app.services.terraform_stream import INTERRUPTED_EVENT, UNFINISHED_APPLY_MESSAGE

    run_id = await _plan(session, admin_user)
    await session.execute(
        text(
            "INSERT INTO platform_config (key, value) VALUES ('storage_deployed', 'true') "
            "ON CONFLICT (key) DO UPDATE SET value = 'true'"
        )
    )
    await session.commit()

    async def plan(session, user_id, module_name):
        return await session.get(TerraformRun, run_id)

    async def interrupted_apply(session, run_id, user_id):
        row = await session.get(TerraformRun, run_id)
        await TerraformExecutor._join_operation(session, row)
        row.status = "applying"
        await session.flush()
        await ops.record_terraform_launch(run_id, "apply", caller)
        row.status, row.error_message = "failed", "interrupted"
        await session.flush()
        yield TerraformProgressEvent(event_type=INTERRUPTED_EVENT)

    monkeypatch.setattr(TerraformExecutor, "run_plan", staticmethod(plan))
    monkeypatch.setattr(TerraformExecutor, "run_apply", staticmethod(interrupted_apply))
    op_id, _ = await ops.accept(
        action="terraform_apply", principal=ops.Principal(user_id=admin_user.id), idempotency_key=None, inputs={}
    )
    factory = async_sessionmaker(db_engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as request:
        async with ops.owned(op_id):
            deploy = (
                storage_deploy.deploy_storage_module
                if caller == "storage"
                else billing_export.deploy_billing_export_module
            )
            result = await deploy(request, admin_user.id)
    assert result == {"status": "failed", "message": UNFINISHED_APPLY_MESSAGE, "interrupted": True}
    assert (await _run_and_link(db_engine, run_id))[0] == "failed"
    async with factory() as other:
        dataset = (
            await other.execute(text("SELECT value FROM platform_config WHERE key = 'billing_export_dataset'"))
        ).scalar_one_or_none()
    assert dataset is None


async def test_a_release_blocked_by_a_lock_held_elsewhere_ends_in_recovery_not_a_wait(
    client, admin_token, admin_user, session, db_engine, monkeypatch
):
    """Review of cb417813, finding 1: each release attempt is bounded by a lock timeout."""
    import time as _time

    import app.api.terraform_executor as route
    import app.main as main_module
    from app.services import infrastructure_operations as ops

    run_id = await _plan(session, admin_user)
    monkeypatch.setattr(route, "_RESTORE_LOCK_TIMEOUT", "100ms")
    monkeypatch.setattr(route, "_RESTORE_BACKOFF_SECONDS", 0.0)
    factory = async_sessionmaker(db_engine, class_=AsyncSession, expire_on_commit=False)
    holding, release = asyncio.Event(), asyncio.Event()

    async def holder():
        async with factory() as other:
            # Waits for the claim to commit, then holds the run row.
            await other.execute(text("SELECT id FROM terraform_runs WHERE id = :i FOR UPDATE"), {"i": run_id})
            holding.set()
            await release.wait()
            await other.rollback()

    real_attach = ops.OperationHandle.attach_run
    tasks: list = []

    async def attach_and_start_holder(self, child_run_id):
        await real_attach(self, child_run_id)
        tasks.append(asyncio.create_task(holder()))

    monkeypatch.setattr(ops.OperationHandle, "attach_run", attach_and_start_holder)
    path = f"/api/v1/infrastructure/terraform/apply/{run_id}"
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [(b"host", b"test"), (b"authorization", f"Bearer {admin_token}".encode())],
        "client": ("127.0.0.1", 1),
        "server": ("test", 80),
        "state": {},
    }

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        if message["type"] == "http.response.start":
            await asyncio.wait_for(holding.wait(), timeout=10)
            raise OSError("client went away")

    started = _time.monotonic()
    with pytest.raises(OSError):
        await asyncio.wait_for(main_module.app(scope, receive, send), timeout=20)
    assert _time.monotonic() - started < 10
    row = (await _op_rows(db_engine))[0]
    assert (row.status, row.exclusive_slot, row.error_category) == ("recovery_required", 1, "claim_not_released")

    release.set()
    await asyncio.wait_for(tasks[0], timeout=10)
    monkeypatch.setattr(ops.OperationHandle, "attach_run", real_attach)
    assert (await _recover(client, admin_token, row.id)).status_code == 200
    assert (await _run_and_link(db_engine, run_id))[0] == "failed"


@pytest.mark.parametrize("caller", ["storage", "billing"])
async def test_a_cancelled_module_deploy_is_recorded_as_cancelled(admin_user, session, db_engine, monkeypatch, caller):
    """Review of the cancellation status: the operation history says cancelled, not an apply failure."""
    from unittest.mock import patch

    from app.api import billing_export, storage_deploy
    from app.models.component import TerraformRun
    from app.services import infrastructure_operations as ops
    from app.services.terraform_stream import INTERRUPTED_EVENT

    run_id = await _plan(session, admin_user)
    await session.execute(
        text(
            "INSERT INTO platform_config (key, value) VALUES ('storage_deployed', 'true') "
            "ON CONFLICT (key) DO UPDATE SET value = 'true'"
        )
    )
    await session.commit()
    running = asyncio.Event()

    async def plan(session, user_id, module_name):
        return await session.get(TerraformRun, run_id)

    async def cancellable_apply(session, run_id, user_id):
        # As the real executor does: a cancellation becomes the interrupted event after Terraform stops.
        row = await session.get(TerraformRun, run_id)
        await TerraformExecutor._join_operation(session, row)
        row.status = "applying"
        await session.flush()
        await ops.record_terraform_launch(run_id, "apply", caller)
        yield TerraformProgressEvent(event_type="progress", message="applying")
        try:
            running.set()
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            row.status, row.error_message = "failed", "interrupted"
            await session.flush()
            yield TerraformProgressEvent(event_type=INTERRUPTED_EVENT)

    monkeypatch.setattr(TerraformExecutor, "run_plan", staticmethod(plan))
    monkeypatch.setattr(TerraformExecutor, "run_apply", staticmethod(cancellable_apply))
    user = {"sub": str(admin_user.id), "org_id": str(admin_user.organization_id)}
    factory = async_sessionmaker(db_engine, class_=AsyncSession, expire_on_commit=False)

    async def run():
        async with factory() as request:
            if caller == "storage":
                with patch("app.services.infrastructure_definitions.capture", AsyncMock()):
                    return await storage_deploy._storage_operation(request, user, "storage_deploy")
            return await billing_export._deploy_as_operation(request, user)

    deploying = asyncio.create_task(run())
    await asyncio.wait_for(running.wait(), timeout=10)
    async with factory() as s:
        op_id = (
            await s.execute(text("SELECT id FROM infrastructure_operations WHERE exclusive_slot = 1"))
        ).scalar_one()
    async with factory() as s:
        with patch.object(ops, "_cancel_watchdog", AsyncMock()):
            await ops.request_cancel(s, op_id, admin_user.id)
    result = await asyncio.wait_for(deploying, timeout=10)
    assert result["status"] == "failed"
    async with factory() as s:
        op = await s.get(ops.InfrastructureOperation, op_id)
        assert op is not None
        assert (op.status, op.error_category, op.exclusive_slot) == ("cancelled", "cancelled", None)
