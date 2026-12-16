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

import pytest
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import Session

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
