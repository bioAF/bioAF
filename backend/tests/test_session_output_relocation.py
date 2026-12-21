"""Session outputs are registered by exact path and moved to results through the File owners (ADR-039/040).

Registration is scoped by Organization, numeric session ID and the exact path below ``sessions/{id}/``:
two outputs that share a basename in different folders are both registered, and a retry registers
neither twice. The recovery copy of an unconfirmed home is never registered as an output.

The move to the results store is per File, through step 09's relocation: a create-only copy to the
same session path in results (never the RAW layout), the new reference and the old object's cleanup
committed together, and the source removed only after that commit by the cleanup pass. A copy that
fails leaves that File readable in the working store; a rollback leaves everything as it was.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest
import pytest_asyncio
from sqlalchemy import select, text, update

from app.models.file import File
from app.models.notebook_session import NotebookSession
from app.services import storage_cleanup
from app.services.session_output_service import SessionOutputService
from tests.support.object_store import recording_store

pytestmark = pytest.mark.asyncio

WORK = "bioaf-working-test"
RESULTS = "bioaf-results-test"


@pytest_asyncio.fixture
async def world(session, admin_user):
    ns = NotebookSession(
        user_id=admin_user.id,
        organization_id=admin_user.organization_id,
        session_type="jupyter",
        resource_profile="small",
        cpu_cores=1,
        memory_gb=2,
        status="stopped",
    )
    session.add(ns)
    await session.commit()
    store = recording_store()
    with patch("app.adapters.registry.get_storage_adapter", return_value=store):
        yield {"ns": ns, "sid": ns.id, "store": store, "org": admin_user.organization_id, "user": admin_user.id}


def _out(world, rel: str, data: bytes = b"x") -> dict:
    uri = f"gs://{WORK}/sessions/{world['ns'].id}/{rel}"
    world["store"].put(uri, data)
    return {"filename": rel.rsplit("/", 1)[-1], "gcs_uri": uri, "size_bytes": len(data)}


async def _register(session, world, files, source_type="notebook_output") -> int:
    ns = world["ns"]
    return await SessionOutputService.register_outputs(
        session,
        session_id=ns.id,
        organization_id=world["org"],
        project_id=None,
        experiment_id=None,
        user_id=world["user"],
        gcs_files=files,
        source_type=source_type,
    )


async def _files(session, world) -> list[File]:
    rows = await session.execute(select(File).where(File.source_notebook_session_id == world["sid"]).order_by(File.id))
    return list(rows.scalars().all())


async def test_same_basenames_in_different_folders_are_both_registered_and_a_retry_adds_none(session, world):
    files = [_out(world, "outputs/a/plot.png", b"a"), _out(world, "outputs/b/plot.png", b"b")]
    assert await _register(session, world, files) == 2
    await session.commit()
    assert await _register(session, world, files) == 0
    uris = sorted(f.storage_uri or "" for f in await _files(session, world))
    assert uris == [f["gcs_uri"] for f in files]


async def test_a_retry_after_the_move_still_recognizes_each_path(session, world):
    files = [_out(world, "outputs/plot.png")]
    await _register(session, world, files)
    await SessionOutputService.move_outputs_to_results_bucket(
        session, session_id=world["ns"].id, organization_id=world["org"], working_bucket=WORK, results_bucket=RESULTS
    )
    await session.commit()
    assert await _register(session, world, files) == 0


async def test_the_unconfirmed_home_copy_is_never_an_output(session, world):
    files = [_out(world, "home-unverified/notes.ipynb"), _out(world, "outputs/table.csv")]
    assert await _register(session, world, files) == 1
    [only] = await _files(session, world)
    assert only.filename == "table.csv"


async def test_each_output_moves_create_only_to_the_same_session_path_and_the_source_goes_after_commit(session, world):
    store, sid = world["store"], world["ns"].id
    files = [_out(world, "outputs/a/plot.png", b"a"), _out(world, "scripts/analysis.ipynb", b"nb")]
    await _register(session, world, files)

    prefix = await SessionOutputService.move_outputs_to_results_bucket(
        session, session_id=sid, organization_id=world["org"], working_bucket=WORK, results_bucket=RESULTS
    )
    assert prefix == f"gs://{RESULTS}/sessions/{sid}/"
    moved = await _files(session, world)
    assert sorted(f.storage_uri or "" for f in moved) == [
        f"gs://{RESULTS}/sessions/{sid}/outputs/a/plot.png",
        f"gs://{RESULTS}/sessions/{sid}/scripts/analysis.ipynb",
    ]
    assert all(f.pending_storage_cleanup for f in moved)
    # Nothing is deleted before the new references commit.
    assert all(f["gcs_uri"] in store.objects for f in files)
    assert store.count("delete") == 0 and store.count("delete_if_unchanged") == 0
    assert store.count("copy_create_only") == 2

    await session.commit()
    await storage_cleanup.reconcile_due()
    assert not any(f["gcs_uri"] in store.objects for f in files)
    assert store.objects[f"gs://{RESULTS}/sessions/{sid}/outputs/a/plot.png"].data == b"a"


async def test_a_rollback_keeps_every_source_and_reference(session, world):
    store = world["store"]
    files = [_out(world, "outputs/plot.png")]
    await _register(session, world, files)
    await session.commit()
    await SessionOutputService.move_outputs_to_results_bucket(
        session, session_id=world["sid"], organization_id=world["org"], working_bucket=WORK, results_bucket=RESULTS
    )
    await session.rollback()
    [f] = await _files(session, world)
    assert f.storage_uri == files[0]["gcs_uri"] and not f.pending_storage_cleanup
    assert files[0]["gcs_uri"] in store.objects


async def test_a_failed_copy_leaves_that_output_readable_where_it_was(session, world):
    store = world["store"]
    files = [_out(world, "outputs/one.csv", b"1"), _out(world, "outputs/two.csv", b"2")]
    await _register(session, world, files)
    store.fail("copy_create_only", times=1, exc=RuntimeError("results store unavailable"))

    # Partial: the caller keeps the working prefix (and its pending record) until every File has moved.
    with pytest.raises(RuntimeError, match="1 of session"):
        await SessionOutputService.move_outputs_to_results_bucket(
            session,
            session_id=world["ns"].id,
            organization_id=world["org"],
            working_bucket=WORK,
            results_bucket=RESULTS,
        )
    await session.commit()
    by_name = {f.filename: f for f in await _files(session, world)}
    assert by_name["one.csv"].storage_uri == files[0]["gcs_uri"]  # kept in working, still referenced
    assert by_name["one.csv"].pending_storage_cleanup is None
    assert by_name["two.csv"].storage_uri.startswith(f"gs://{RESULTS}/")
    assert files[0]["gcs_uri"] in store.objects


async def test_outputs_move_in_file_order_whatever_order_postgres_reads_them(session, world):
    # An updated row is rewritten later in the table; a sequential scan (the planner's choice on a
    # larger table) then returns the first File last unless the read is ordered.
    store = world["store"]
    files = [_out(world, "outputs/one.csv", b"1"), _out(world, "outputs/two.csv", b"2")]
    await _register(session, world, files)
    await session.commit()
    first = (await _files(session, world))[0]
    await session.execute(update(File).where(File.id == first.id).values(filename=first.filename))
    await session.commit()
    await session.execute(text("SET LOCAL enable_indexscan = off"))
    await session.execute(text("SET LOCAL enable_bitmapscan = off"))
    store.fail("copy_create_only", times=1, exc=RuntimeError("results store unavailable"))

    with pytest.raises(RuntimeError, match="1 of session"):
        await SessionOutputService.move_outputs_to_results_bucket(
            session,
            session_id=world["ns"].id,
            organization_id=world["org"],
            working_bucket=WORK,
            results_bucket=RESULTS,
        )
    await session.commit()
    by_name = {f.filename: f for f in await _files(session, world)}
    assert by_name["one.csv"].storage_uri == files[0]["gcs_uri"]
    assert by_name["two.csv"].storage_uri.startswith(f"gs://{RESULTS}/")


async def test_another_organizations_file_is_never_moved(session, world):
    from app.models.organization import Organization

    foreign = Organization(name="Foreign", setup_complete=True)
    session.add(foreign)
    await session.flush()
    stray = _out(world, "outputs/theirs.csv")
    session.add(
        File(
            organization_id=foreign.id,
            storage_uri=stray["gcs_uri"],
            filename="theirs.csv",
            file_type="csv",
            source_type="notebook_output",
            source_notebook_session_id=world["ns"].id,
        )
    )
    await session.commit()
    await SessionOutputService.move_outputs_to_results_bucket(
        session, session_id=world["ns"].id, organization_id=world["org"], working_bucket=WORK, results_bucket=RESULTS
    )
    await session.commit()
    row = (await session.execute(select(File).where(File.organization_id == foreign.id))).scalar_one()
    assert row.storage_uri == stray["gcs_uri"]


async def test_paused_storage_writes_move_nothing(session, world):
    from app.services import storage_write_admission

    files = [_out(world, "outputs/plot.png")]
    await _register(session, world, files)
    with patch.object(storage_write_admission, "writes_paused", return_value=True, create=True):
        from contextlib import asynccontextmanager

        @asynccontextmanager
        async def paused(*_a, error=None, **_k):
            raise (error or storage_write_admission.StorageWritesPaused)("paused")
            yield

        with patch.object(storage_write_admission, "admitted", paused), pytest.raises(RuntimeError):
            # Nothing could move: as before, the caller keeps the working prefix.
            await SessionOutputService.move_outputs_to_results_bucket(
                session,
                session_id=world["ns"].id,
                organization_id=world["org"],
                working_bucket=WORK,
                results_bucket=RESULTS,
            )
    await session.commit()
    [f] = await _files(session, world)
    assert f.storage_uri == files[0]["gcs_uri"]


async def test_work_node_outputs_move_the_same_way(session, world):
    files = [_out(world, "outputs/w.txt")]
    await _register(session, world, files, source_type="work_node_output")
    await SessionOutputService.move_outputs_to_results_bucket(
        session, session_id=world["ns"].id, organization_id=world["org"], working_bucket=WORK, results_bucket=RESULTS
    )
    [f] = await _files(session, world)
    assert f.storage_uri == f"gs://{RESULTS}/sessions/{world['ns'].id}/outputs/w.txt"
