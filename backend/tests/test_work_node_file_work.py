"""After-termination File work for a released Work Node: publication, registration and recovery cleanup.

Real local-mode object store, real database. Covers the data-preservation rules: an existing destination is
adopted only when it is provably this save's bytes, a later object never stands in for a saved one, and
cleanup removes only the exact recorded recovery copies.
"""

from __future__ import annotations

import contextlib
from unittest.mock import patch

import pytest
from sqlalchemy import select, text

from app.models.notebook_session import ComputeSession
from app.settings_contract import ComputeMode

WORKING = "bioaf-working"
RESULTS = "bioaf-results"


@contextlib.contextmanager
def _store(tmp_path):
    from app.adapters.storage.gcs import GcsStorageProvider
    from app.adapters.storage.local_fs import LocalObjectFilesystem

    store = GcsStorageProvider(mode=ComputeMode.LOCAL)
    fs = LocalObjectFilesystem(str(tmp_path / "objects"), store._parse_uri, store.build_uri)
    with (
        patch.object(store, "_local_fs", lambda: fs),
        patch("app.adapters.registry.get_storage_adapter", return_value=store),
    ):
        yield store


async def _config(session, **kv):
    for k, v in kv.items():
        await session.execute(
            text(
                "INSERT INTO platform_config (key, value) VALUES (:k, :v) "
                "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"
            ),
            {"k": k, "v": v},
        )
    await session.commit()


async def _put(store, uri: str, data: bytes):
    await store.write_bytes(uri, data)
    return await store.object_identity(uri)


def _entry(path: str, identity, md5: str = "") -> dict:
    return {
        "path": path,
        "uri": identity.uri,
        "size": identity.size_bytes,
        "version": identity.version,
        "md5": md5,
        "method": "native_md5" if md5 else "sha256_ranges",
        "ident": "1:1",
    }


async def _released(session, user, files: list[dict]) -> ComputeSession:
    node = ComputeSession(
        user_id=user.id,
        organization_id=user.organization_id,
        session_type="ssh",
        resource_profile="custom",
        machine_type="n2-standard-4",
        cpu_cores=4,
        memory_gb=16,
        status="stopped",
        provider_metadata={"file_work": {"state": "pending", "files": files}},
    )
    session.add(node)
    await session.commit()
    return node


async def _settle(user, node_id: int) -> bool:
    from app.database import async_session_factory
    from app.services.work_node_service import WorkNodeService

    async with async_session_factory() as db:
        return await WorkNodeService.settle_file_work(db, node_id, organization_id=user.organization_id)


async def _work(node_id: int) -> dict:
    from app.database import async_session_factory

    async with async_session_factory() as db:
        row = (await db.execute(select(ComputeSession).where(ComputeSession.id == node_id))).scalar_one()
        return (row.provider_metadata or {}).get("file_work") or {}


async def _registered(node_id: int) -> list[str]:
    from app.database import async_session_factory
    from app.models.file import File

    async with async_session_factory() as db:
        rows = await db.execute(select(File.storage_uri).where(File.source_notebook_session_id == node_id))
        return sorted(rows.scalars().all())


def _recovery(store, node_id: int, path: str, op: str = "op-1") -> str:
    return store.build_uri(WORKING, f"work-node-saves/{node_id}/{op}/{path}")


def _published(store, node_id: int, path: str) -> str:
    return store.build_uri(RESULTS, f"sessions/{node_id}/outputs/{path}")


@pytest.mark.asyncio
async def test_a_range_verified_copy_never_adopts_a_same_size_destination_with_other_bytes(
    session, comp_bio_user, tmp_path
):
    await _config(session, working_bucket_name=WORKING, results_bucket_name=RESULTS)
    with _store(tmp_path) as store:
        node = await _released(session, comp_bio_user, [])
        saved = await _put(store, _recovery(store, node.id, "a.bin"), b"verified")
        await _put(store, _published(store, node.id, "a.bin"), b"impostor")  # same size, other bytes
        node.provider_metadata = {"file_work": {"state": "pending", "files": [_entry("a.bin", saved)]}}
        await session.commit()

        assert not await _settle(comp_bio_user, node.id)
        assert await _registered(node.id) == []
        assert await store.read_bytes(saved.uri) == b"verified"  # the verified copy stays for the operator


@pytest.mark.asyncio
async def test_an_earlier_publication_of_this_save_is_adopted_after_a_lost_reply(session, comp_bio_user, tmp_path):
    from app.services.session_output_service import SessionOutputService

    await _config(session, working_bucket_name=WORKING, results_bucket_name=RESULTS)
    with _store(tmp_path) as store:
        node = await _released(session, comp_bio_user, [])
        saved = await _put(store, _recovery(store, node.id, "a.bin"), b"verified")
        dest = _published(store, node.id, "a.bin")
        # An earlier attempt published it (with this save's ownership) and lost the reply.
        await store.copy_create_only(
            saved.uri,
            dest,
            source_identity=saved,
            metadata=SessionOutputService.recovered_owner(node.id, node.organization_id, "a.bin"),
        )
        node.provider_metadata = {"file_work": {"state": "pending", "files": [_entry("a.bin", saved)]}}
        await session.commit()

        assert await _settle(comp_bio_user, node.id)
        assert await _registered(node.id) == [dest]


@pytest.mark.asyncio
async def test_an_identical_destination_without_this_saves_ownership_is_not_adopted(session, comp_bio_user, tmp_path):
    await _config(session, working_bucket_name=WORKING, results_bucket_name=RESULTS)
    with _store(tmp_path) as store:
        node = await _released(session, comp_bio_user, [])
        saved = await _put(store, _recovery(store, node.id, "a.bin"), b"verified")
        await _put(store, _published(store, node.id, "a.bin"), b"verified")  # someone else's object
        node.provider_metadata = {"file_work": {"state": "pending", "files": [_entry("a.bin", saved)]}}
        await session.commit()

        assert not await _settle(comp_bio_user, node.id)
        assert await _registered(node.id) == []


@pytest.mark.asyncio
async def test_publication_waits_while_storage_writes_are_paused(session, comp_bio_user, tmp_path):
    from app.services.storage_write_admission import PAUSED_KEY

    await _config(session, working_bucket_name=WORKING, results_bucket_name=RESULTS)
    with _store(tmp_path) as store:
        node = await _released(session, comp_bio_user, [])
        saved = await _put(store, _recovery(store, node.id, "a.bin"), b"verified")
        node.provider_metadata = {"file_work": {"state": "pending", "files": [_entry("a.bin", saved)]}}
        await session.commit()
        await _config(session, **{PAUSED_KEY: '{"since": null}'})

        assert not await _settle(comp_bio_user, node.id)
        assert not await store.list_objects(store.build_uri(RESULTS, f"sessions/{node.id}/"))
        assert (await _work(node.id))["state"] == "pending"


@pytest.mark.asyncio
async def test_a_later_object_at_a_saved_path_never_stands_in_for_the_saved_bytes(session, comp_bio_user, tmp_path):
    await _config(session, working_bucket_name=WORKING, results_bucket_name=RESULTS)
    with _store(tmp_path) as store:
        node = await _released(session, comp_bio_user, [])
        uri = store.build_uri(WORKING, f"sessions/{node.id}/outputs/a.txt")
        saved = await _put(store, uri, b"saved")
        await _put(store, uri, b"a late write replaced it")
        node.provider_metadata = {"file_work": {"state": "pending", "files": [_entry("a.txt", saved)]}}
        await session.commit()

        assert not await _settle(comp_bio_user, node.id)
        assert await _registered(node.id) == []
        assert (await _work(node.id))["state"] == "pending"


@pytest.mark.asyncio
async def test_a_late_object_at_a_saved_path_is_not_registered_a_second_time(session, comp_bio_user, tmp_path):
    await _config(session, working_bucket_name=WORKING, results_bucket_name="null")
    with _store(tmp_path) as store:
        node = await _released(session, comp_bio_user, [])
        saved = await _put(store, store.build_uri(WORKING, f"sessions/{node.id}/outputs/a.txt"), b"saved")
        late = store.build_uri(WORKING, f"sessions/{node.id}/b.txt")  # a shutdown capture at its own path
        await _put(store, late, b"late")
        node.provider_metadata = {"file_work": {"state": "pending", "files": [_entry("a.txt", saved)]}}
        await session.commit()

        assert await _settle(comp_bio_user, node.id)
        assert await _registered(node.id) == sorted([saved.uri, late])


@pytest.mark.asyncio
async def test_cleanup_removes_only_the_recorded_recovery_copies(session, comp_bio_user, tmp_path):
    await _config(session, working_bucket_name=WORKING, results_bucket_name=RESULTS)
    with _store(tmp_path) as store:
        node = await _released(session, comp_bio_user, [])
        saved = await _put(store, _recovery(store, node.id, "a.bin"), b"verified")
        # A partial copy from an abandoned attempt and a late arrival nobody recorded.
        stray = await _put(store, _recovery(store, node.id, "b.bin", op="op-0"), b"unrecorded")
        node.provider_metadata = {"file_work": {"state": "pending", "files": [_entry("a.bin", saved)]}}
        await session.commit()

        assert await _settle(comp_bio_user, node.id)
        assert await _registered(node.id) == [_published(store, node.id, "a.bin")]
        remaining = [o.storage_uri for o in await store.list_objects(store.build_uri(WORKING, "work-node-saves/"))]
        assert remaining == [stray.uri]
        work = await _work(node.id)
        assert work["state"] == "done"
        assert work["retained"] == [stray.uri]


@pytest.mark.asyncio
async def test_cleanup_keeps_a_recovery_copy_that_was_replaced_since_it_was_saved(session, comp_bio_user, tmp_path):
    await _config(session, working_bucket_name=WORKING, results_bucket_name=RESULTS)
    with _store(tmp_path) as store:
        node = await _released(session, comp_bio_user, [])
        uri = _recovery(store, node.id, "a.bin")
        saved = await _put(store, uri, b"verified")
        node.provider_metadata = {"file_work": {"state": "pending", "files": [_entry("a.bin", saved)]}}
        await session.commit()
        from app.services import work_node_service

        real = work_node_service._clean_recovery_prefixes

        async def replace_then_clean(*a, **kw):
            await store.write_bytes(uri, b"replaced!")
            return await real(*a, **kw)

        with patch.object(work_node_service, "_clean_recovery_prefixes", side_effect=replace_then_clean):
            assert await _settle(comp_bio_user, node.id)
        assert await store.read_bytes(uri) == b"replaced!"
        assert (await _work(node.id))["retained"] == [uri]
