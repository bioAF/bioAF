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
