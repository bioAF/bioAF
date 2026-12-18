"""A saved session's outputs are always registered and moved, even if the Pod is gone (step 10 review).

The saved files are recorded (``lifecycle.outputs_pending``) with the release that may remove the Pod,
so a registration that fails, or a move to results that only partly completes, is finished later by
any worker from the record. The session's output prefix moves to results only once every File has.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.models.file import File
from app.models.notebook_session import NotebookSession
from app.services.notebook_service import NotebookService
from app.services.session_output_service import SessionOutputService
from tests.support.object_store import recording_store

pytestmark = pytest.mark.asyncio

WORK, RESULTS = "bioaf-working-test", "bioaf-results-test"


async def _world(session, admin_user):
    from app.platform.platform_config_service import PlatformConfigService

    await PlatformConfigService.set(session, "results_bucket_name", RESULTS)
    ns = NotebookSession(
        user_id=admin_user.id,
        organization_id=admin_user.organization_id,
        session_type="jupyter",
        resource_profile="small",
        cpu_cores=1,
        memory_gb=2,
        status="stopped",
        compute_job_ref="bioaf-notebook-x",
        provider_metadata={"lifecycle": {}},
    )
    session.add(ns)
    await session.commit()
    store = recording_store()
    files = []
    for rel in ("outputs/a.csv", "outputs/b.csv"):
        uri = f"gs://{WORK}/sessions/{ns.id}/{rel}"
        store.put(uri, rel.encode())
        files.append({"filename": rel.rsplit("/", 1)[1], "gcs_uri": uri, "size_bytes": len(rel)})
    return ns, store, files


async def _pending(factory, sid):
    async with factory() as db:
        row = await db.get(NotebookSession, sid)
        return ((row.provider_metadata or {}).get("lifecycle") or {}).get("outputs_pending"), row.gcs_output_prefix


async def _pass(factory):
    from app.services import notebook_lifecycle

    class _Adapter:
        manages_workloads = True

    with patch.object(notebook_lifecycle, "get_notebook_adapter", return_value=_Adapter()):
        await notebook_lifecycle.reconcile_pass(factory)


async def test_a_failed_registration_is_finished_later_without_the_pod(session, admin_user, db_engine):
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    ns, store, files = await _world(session, admin_user)
    sid = ns.id
    with (
        patch("app.adapters.registry.get_storage_adapter", return_value=store),
        patch.object(SessionOutputService, "register_outputs", AsyncMock(side_effect=RuntimeError("db hiccup"))),
    ):
        assert await NotebookService.finish_outputs(session, ns, files, working_bucket=WORK) is False
    await session.commit()
    pending, _ = await _pending(factory, sid)
    assert [f["gcs_uri"] for f in pending["files"]] == [f["gcs_uri"] for f in files]

    with patch("app.adapters.registry.get_storage_adapter", return_value=store):
        await _pass(factory)
    pending, prefix = await _pending(factory, sid)
    assert pending is None
    assert prefix == f"gs://{RESULTS}/sessions/{sid}/"
    async with factory() as db:
        uris = sorted(
            [
                u or ""
                for u in (await db.execute(select(File.storage_uri).where(File.source_notebook_session_id == sid)))
                .scalars()
                .all()
            ]
        )
    assert uris == [f"gs://{RESULTS}/sessions/{sid}/outputs/a.csv", f"gs://{RESULTS}/sessions/{sid}/outputs/b.csv"]


async def test_a_partial_move_keeps_the_working_prefix_until_every_file_has_moved(session, admin_user, db_engine):
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    ns, store, files = await _world(session, admin_user)
    sid = ns.id
    ns.gcs_output_prefix = f"gs://{WORK}/sessions/{sid}/outputs/"
    store.fail("copy_create_only", times=1, exc=RuntimeError("results store unavailable"))
    with patch("app.adapters.registry.get_storage_adapter", return_value=store):
        assert await NotebookService.finish_outputs(session, ns, files, working_bucket=WORK) is False
        await session.commit()
        pending, prefix = await _pending(factory, sid)
        assert pending is not None and prefix == f"gs://{WORK}/sessions/{sid}/outputs/"

        await _pass(factory)
    pending, prefix = await _pending(factory, sid)
    assert pending is None and prefix == f"gs://{RESULTS}/sessions/{sid}/"
    async with factory() as db:
        count = len((await db.execute(select(File.id).where(File.source_notebook_session_id == sid))).all())
    assert count == 2  # registered once each, across the retry
