"""A Work Node row is never reachable through the notebook routes or the notebook Stop statement.

Work Nodes (``session_type`` ``ssh``) share ``compute_sessions`` with notebooks; their Stop, outputs and
release belong to the Work Node lifecycle only. Every notebook lookup answers 404 for one, before any record
change, and the notebook Stop statement never applies to one.
"""

from __future__ import annotations

import pytest
from sqlalchemy import select

from app.models.file import File
from app.models.notebook_session import ComputeSession


def _bearer(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


async def _work_node(session, user) -> ComputeSession:
    node = ComputeSession(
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
        provider_instance_id="555",
        launch_attempt_id="attempt-1",
    )
    session.add(node)
    await session.commit()
    return node


async def _status(node_id: int) -> str:
    from app.database import async_session_factory

    async with async_session_factory() as db:
        return (await db.execute(select(ComputeSession.status).where(ComputeSession.id == node_id))).scalar_one()


@pytest.mark.asyncio
@pytest.mark.parametrize("prefix", ["/api/notebooks", "/api/v1/notebooks"])
async def test_the_notebook_routes_neither_show_nor_stop_a_work_node(
    client, session, comp_bio_token, comp_bio_user, prefix
):
    node = await _work_node(session, comp_bio_user)
    shown = await client.get(f"{prefix}/sessions/{node.id}", headers=_bearer(comp_bio_token))
    stopped = await client.post(f"{prefix}/sessions/{node.id}/stop", headers=_bearer(comp_bio_token))
    assert (shown.status_code, stopped.status_code) == (404, 404)
    assert await _status(node.id) == "running"


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["access", "sync", "provenance"])
async def test_the_other_notebook_session_routes_refuse_a_work_node(
    client, session, comp_bio_token, comp_bio_user, action
):
    node = await _work_node(session, comp_bio_user)
    url = f"/api/v1/notebooks/sessions/{node.id}/{action}"
    call = client.get if action == "provenance" else client.post
    response = await call(url, headers=_bearer(comp_bio_token))
    assert response.status_code == 404
    assert await _status(node.id) == "running"


@pytest.mark.asyncio
async def test_manual_output_registration_refuses_a_work_node(client, session, comp_bio_token, comp_bio_user):
    node = await _work_node(session, comp_bio_user)
    response = await client.post(
        f"/api/v1/notebooks/sessions/{node.id}/register-outputs",
        json={
            "outputs": [
                {
                    "filename": "a.txt",
                    "gcs_uri": f"gs://bioaf-working/sessions/{node.id}/outputs/a.txt",
                    "size_bytes": 1,
                }
            ]
        },
        headers=_bearer(comp_bio_token),
    )
    assert response.status_code == 404
    rows = (await session.execute(select(File.id).where(File.source_notebook_session_id == node.id))).all()
    assert rows == []


@pytest.mark.asyncio
async def test_the_notebook_stop_statement_never_applies_to_a_work_node(session, comp_bio_user):
    from app.services.notebook_lifecycle import request_stop

    node = await _work_node(session, comp_bio_user)
    assert await request_stop(session, node) == "conflict"
    await session.commit()
    assert await _status(node.id) == "running"
