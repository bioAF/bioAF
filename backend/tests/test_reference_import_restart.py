"""A backend restart in the middle of a Reference Dataset URL import.

The generic startup pass settles interrupted proxied uploads by whether their object exists. An
imported output belongs to its import operation instead: startup hands it to that operation (its
lease lapses so it is resumed) and never cancels, fails, purges or promotes it because a restart
happened. Until the operation settles it stays a storage writer even though this process has no
record of it in memory. A checkpoint whose operation binding is missing or does not match stays
visible as needing recovery, and nothing is deleted for it.
"""

from __future__ import annotations

import pytest
import pytest_asyncio
from sqlalchemy import select

from app.models.reference_dataset import ReferenceDataset, ReferenceDatasetFile
from app.models.reference_transfer import ReferenceTransferOperation
from app.models.upload_checkpoint import UploadCheckpoint
from app.services import storage_write_admission
from tests.support.reference_transfers import BASE, PROVIDERS, auth, configure_refs_bucket, data_of, import_provider
from tests.test_reference_import_operations import _Crash, _Resp, _Source, _serve, _start


@pytest_asyncio.fixture
async def refs_bucket(session):
    await configure_refs_bucket(session)


@pytest.fixture(params=PROVIDERS)
def store(request, refs_bucket, mode_adapter_factory, monkeypatch):
    monkeypatch.setattr("time.sleep", lambda *_: None)
    monkeypatch.setattr("app.services.reference_imports.ReferenceImports._schedule", staticmethod(lambda op_id: None))
    monkeypatch.setattr(
        "app.services.reference_data_service.ReferenceDataService._schedule_import",
        staticmethod(lambda *, dataset_id, request: f"refimport-{dataset_id}-inproc"),
    )
    with import_provider(request.param, mode_adapter_factory, monkeypatch) as adapter:
        yield request.param, adapter


async def _op(session, reference_id) -> ReferenceTransferOperation:
    return await session.scalar(
        select(ReferenceTransferOperation)
        .where(ReferenceTransferOperation.reference_dataset_id == reference_id)
        .execution_options(populate_existing=True)
    )


async def _cps(session, op_id) -> list[UploadCheckpoint]:
    rows = await session.execute(
        select(UploadCheckpoint)
        .where(UploadCheckpoint.reference_operation == op_id)
        .execution_options(populate_existing=True)
    )
    return list(rows.scalars())


async def _restart(session):
    """What a restart does: this process forgets its in-flight writers, then startup reconciles."""
    from app.services.upload_service import reconcile_transfers_on_startup

    storage_write_admission._in_flight.clear()
    counts = await reconcile_transfers_on_startup(session)
    await session.commit()
    return counts


async def _writers(session) -> set[str]:
    return {w.upload_id for w in await storage_write_admission.outstanding_writers(session)}


def _crash_upload(adapter, *, after_store: bool):
    """The next output upload stops the process: after its object landed (a lost reply) or before."""
    real = adapter.upload_file
    state = {"done": False}

    async def upload_file(uri, file_obj, **kw):
        if state["done"]:
            return await real(uri, file_obj, **kw)
        state["done"] = True
        if after_store:
            await real(uri, file_obj, **kw)
        raise _Crash()

    adapter.upload_file = upload_file


async def _crashed_import(client, token, session, adapter, monkeypatch, *, after_store: bool):
    from app.services.reference_imports import ReferenceImports

    data = data_of(200_000)
    _serve(monkeypatch, _Source(_Resp(200, data, {"content-length": str(len(data))})))
    reference_id = await _start(client, token)
    op = await _op(session, reference_id)
    _crash_upload(adapter, after_store=after_store)
    with pytest.raises(_Crash):
        await ReferenceImports.run(op.id)
    return reference_id, op.id, data


@pytest.mark.asyncio
@pytest.mark.parametrize("after_store", [True, False], ids=["output-stored-reply-lost", "output-absent"])
async def test_startup_hands_an_interrupted_output_to_its_import_which_finishes_it(
    client, comp_bio_token, session, store, monkeypatch, after_store
):
    from app.services.reference_imports import ReferenceImports

    _name, adapter = store
    reference_id, op_id, data = await _crashed_import(
        client, comp_bio_token, session, adapter, monkeypatch, after_store=after_store
    )
    [cp] = await _cps(session, op_id)
    assert cp.stage == "transferring"

    counts = await _restart(session)
    assert counts == {"received": 0, "failed": 0}
    [cp] = await _cps(session, op_id)
    assert (cp.stage, cp.cancel_from_stage, cp.file_id) == ("transferring", None, None)
    # Still a writer, with nothing in this process's memory.
    writers = await _writers(session)
    assert cp.id in writers and f"reference-import:{op_id}" in writers

    # A second restart before the import resumed changes nothing.
    await _restart(session)
    assert [c.stage for c in await _cps(session, op_id)] == ["transferring"]

    resumed = _Source()
    _serve(monkeypatch, resumed)
    scheduled: list[str] = []
    assert await ReferenceImports.resume_due(schedule=scheduled.append) == 1
    await ReferenceImports.run(scheduled[0])
    assert resumed.requests == []  # the staged source was complete: nothing downloaded again
    op = await _op(session, reference_id)
    assert op.state == "completed", op.error_message
    rows = (
        (
            await session.execute(
                select(ReferenceDatasetFile)
                .where(ReferenceDatasetFile.reference_dataset_id == reference_id)
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .all()
    )
    assert len(rows) == 1
    assert await adapter.read_bytes(rows[0].storage_uri) == data
    assert f"reference-import:{op_id}" not in await _writers(session)


@pytest.mark.asyncio
async def test_a_cancellation_recorded_before_the_restart_is_settled_by_the_resumed_import(
    client, comp_bio_token, session, store, monkeypatch
):
    from app.services.reference_imports import ReferenceImports
    from tests.support.reference_transfers import settle_all

    _name, adapter = store
    reference_id, op_id, _data = await _crashed_import(
        client, comp_bio_token, session, adapter, monkeypatch, after_store=True
    )
    [cp] = await _cps(session, op_id)
    output_uri = cp.source_uri
    resp = await client.post(f"{BASE}/{reference_id}/import-cancel", headers=auth(comp_bio_token))
    assert resp.status_code == 204
    await _restart(session)
    assert cp.id in await _writers(session)  # the output may still be removed: it stays visible

    scheduled: list[str] = []
    await ReferenceImports.resume_due(schedule=scheduled.append)
    await ReferenceImports.run(scheduled[0])
    assert (await _op(session, reference_id)).state == "cancelled"
    await settle_all()
    assert [c.stage for c in await _cps(session, op_id)] == ["cancelled"]
    assert not await adapter.exists(output_uri)
    assert await _writers(session) == set()


@pytest.mark.asyncio
@pytest.mark.parametrize("binding", ["ghostop", None], ids=["unknown-operation", "no-operation"])
async def test_an_output_whose_operation_binding_is_missing_needs_recovery_and_is_never_deleted(
    session, admin_user, refs_bucket, binding
):
    from app.services.upload_service import _new_checkpoint
    from tests.support.reference_transfers import settle_all

    await _new_checkpoint(
        id="orphan-output",
        organization_id=admin_user.organization_id,
        user_id=admin_user.id,
        purpose="reference",
        kind="proxied",
        stage="transferring",
        filename="genome.fa",
        source_uri="gs://bioaf-references-test/genome/x/v1/ghostop/genome.fa",
        reference_dataset_id=999_999,
        reference_operation=binding,
    )
    counts = await _restart(session)
    assert counts == {"received": 0, "failed": 0}
    await settle_all()
    cp = await session.get(UploadCheckpoint, "orphan-output", populate_existing=True)
    assert (cp.stage, cp.last_error_category) == ("transferring", "recovery_required")
    assert "orphan-output" in await _writers(session)


@pytest.mark.asyncio
async def test_a_resumed_import_that_finds_storage_writes_paused_writes_nothing_and_fails(
    client, comp_bio_token, session, store, monkeypatch
):
    from app.services.reference_imports import ReferenceImports

    _name, adapter = store
    reference_id, op_id, _data = await _crashed_import(
        client, comp_bio_token, session, adapter, monkeypatch, after_store=False
    )
    await _restart(session)
    await storage_write_admission.pause_writes(session, operation_id=None)
    await session.commit()
    uploads_before = len([k for k in getattr(adapter, "objects", {})])

    scheduled: list[str] = []
    await ReferenceImports.resume_due(schedule=scheduled.append)
    await ReferenceImports.run(scheduled[0])
    op = await _op(session, reference_id)
    assert op.state == "failed" and "paused" in op.error_message.lower()
    dataset = await session.get(ReferenceDataset, reference_id, populate_existing=True)
    assert dataset.status == "failed"
    assert len([k for k in getattr(adapter, "objects", {})]) <= uploads_before
    assert f"reference-import:{op_id}" not in await _writers(session)


@pytest.mark.asyncio
@pytest.mark.parametrize("binding", ["ghost2", None], ids=["unknown-operation", "no-operation"])
async def test_an_administrator_can_release_an_output_needing_recovery_and_nothing_is_deleted(
    session, admin_user, refs_bucket, binding
):
    from app.services.upload_service import _new_checkpoint
    from app.services.upload_settlement import release

    await _new_checkpoint(
        id="orphan-release",
        organization_id=admin_user.organization_id,
        user_id=admin_user.id,
        purpose="reference",
        kind="proxied",
        stage="transferring",
        filename="genome.fa",
        source_uri="gs://bioaf-references-test/genome/x/v1/ghost2/genome.fa",
        reference_dataset_id=999_998,
        reference_operation=binding,
    )
    await _restart(session)
    writers = await storage_write_admission.outstanding_writers(session)
    [writer] = [w for w in writers if w.upload_id == "orphan-release"]
    assert writer.needs_release
    cp = await release(
        session, admin_user.organization_id, "orphan-release", admin_user.id, reason="bucket checked", acknowledged=True
    )
    await session.commit()
    assert cp.stage == "cancelled"
    assert "orphan-release" not in await _writers(session)


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["staging-download", "writing-output"])
async def test_a_server_shutdown_mid_import_leaves_it_running_to_resume_not_failed(
    client, comp_bio_token, session, store, monkeypatch, phase
):
    """Seen live: ``./bioaf restart`` closed the runtime while an import was downloading; the worker's
    next storage call was refused (``OwnerClosed``) and the import was failed and its staging removed.
    A shutdown is an interruption: the operation stays running with what it staged, and resumes."""
    from app.models.reference_import_progress import ReferenceImportProgress
    from app.runtime import OwnerClosed
    from app.workers import reference_importer
    from app.services.reference_imports import ReferenceImports

    _name, adapter = store
    monkeypatch.setattr(reference_importer, "CHUNK_BYTES", 64 * 1024)  # several staged chunks
    data = data_of(200_000)
    _serve(monkeypatch, _Source(_Resp(200, data, {"content-length": str(len(data))})))
    reference_id = await _start(client, comp_bio_token)
    op_id = (await _op(session, reference_id)).id
    name = "write_bytes_create_only" if phase == "staging-download" else "upload_file"
    real = getattr(adapter, name)
    calls = {"n": 0}

    async def refused_at_shutdown(*a, **kw):
        calls["n"] += 1
        if calls["n"] == 2 or name == "upload_file":
            raise OwnerClosed("application is shutting down")
        return await real(*a, **kw)

    monkeypatch.setattr(adapter, name, refused_at_shutdown)
    await ReferenceImports.run(op_id)

    op = await _op(session, reference_id)
    assert op.state == "running", op.error_message
    dataset = await session.get(ReferenceDataset, reference_id, populate_existing=True)
    assert dataset.status == "uploading"
    progress = await session.get(ReferenceImportProgress, reference_id, populate_existing=True)
    assert progress.status != "failed" and not progress.error_message

    monkeypatch.setattr(adapter, name, real)
    await _restart(session)
    _serve(monkeypatch, _Source(_Resp(200, data, {"content-length": str(len(data))})))
    scheduled: list[str] = []
    assert await ReferenceImports.resume_due(schedule=scheduled.append) == 1
    await ReferenceImports.run(scheduled[0])
    op = await _op(session, reference_id)
    assert op.state == "completed", op.error_message
    [row] = (
        (
            await session.execute(
                select(ReferenceDatasetFile)
                .where(ReferenceDatasetFile.reference_dataset_id == reference_id)
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .all()
    )
    assert await adapter.read_bytes(row.storage_uri) == data
