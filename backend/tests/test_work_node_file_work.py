"""After-termination File work for a released Work Node: publication, registration and recovery cleanup.

Real local-mode object store, real database. Covers the data-preservation rules: an existing destination is
adopted only when it is provably this save's bytes, a later object never stands in for a saved one, and
cleanup removes only the exact recorded recovery copies.
"""

from __future__ import annotations

import contextlib
from unittest.mock import AsyncMock, patch

import pytest

from tests.support.work_node_clouds import reserve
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
        from app.services.session_output_service import SessionOutputService

        late = store.build_uri(WORKING, f"sessions/{node.id}/b.txt")  # a shutdown capture at its own path
        await store.write_bytes_create_only(late, b"late", metadata=SessionOutputService.capture_tags(node.id))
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


async def _interrupted_cleanup(session, store, user, *, legacy: bool = False):
    """A first pass published a recovery copy and was interrupted before cleanup finished."""
    from app.services.session_output_service import SessionOutputService

    node = await _released(session, user, [])
    saved = await _put(store, _recovery(store, node.id, "a.bin"), b"verified")
    dest = _published(store, node.id, "a.bin")
    published = await store.copy_create_only(
        saved.uri,
        dest,
        source_identity=saved,
        metadata=SessionOutputService.recovered_owner(node.id, node.organization_id, "a.bin"),
    )
    record = dest if legacy else {"uri": dest, "version": published.version, "size": published.size_bytes}
    node.provider_metadata = {
        "file_work": {"state": "cleanup", "files": [_entry("a.bin", saved)], "published": {"a.bin": record}}
    }
    await session.commit()
    return node, saved, dest


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy", [False, True])
async def test_a_retry_never_removes_the_recovery_copy_when_its_publication_was_replaced(
    session, comp_bio_user, tmp_path, legacy
):
    await _config(session, working_bucket_name=WORKING, results_bucket_name=RESULTS)
    with _store(tmp_path) as store:
        node, saved, dest = await _interrupted_cleanup(session, store, comp_bio_user, legacy=legacy)
        await store.delete(dest)
        await _put(store, dest, b"impostor")  # same size, other bytes, no ownership

        assert not await _settle(comp_bio_user, node.id)
        assert await store.read_bytes(saved.uri) == b"verified"  # the last verified copy is kept
        assert (await _work(node.id))["state"] == "pending"


@pytest.mark.asyncio
async def test_a_retry_republishes_a_removed_publication_before_removing_the_recovery_copy(
    session, comp_bio_user, tmp_path
):
    await _config(session, working_bucket_name=WORKING, results_bucket_name=RESULTS)
    with _store(tmp_path) as store:
        node, saved, dest = await _interrupted_cleanup(session, store, comp_bio_user)
        await store.delete(dest)

        assert await _settle(comp_bio_user, node.id)
        assert await store.read_bytes(dest) == b"verified"  # a copy remains before the source goes
        assert await _registered(node.id) == [dest]


@pytest.mark.asyncio
async def test_an_untagged_object_left_by_a_retired_transfer_is_never_registered(session, comp_bio_user, tmp_path):
    from app.services.session_output_service import SessionOutputService

    await _config(session, working_bucket_name=WORKING, results_bucket_name=RESULTS)
    with _store(tmp_path) as store:
        node = await _released(session, comp_bio_user, [])
        # The first directory sync used the usual prefix, was retired, and still wrote one file.
        await _put(store, store.build_uri(WORKING, f"sessions/{node.id}/outputs/obsolete.txt"), b"stale")
        capture = store.build_uri(WORKING, f"sessions/{node.id}/scripts/analysis.py")
        await store.write_bytes_create_only(capture, b"print(1)", metadata=SessionOutputService.capture_tags(node.id))
        node.provider_metadata = {
            "file_work": {"state": "pending", "files": []},
            "launch_journal": {
                "version": 2,
                "requests": [],
                "target": {"capture": "tagged"},
            },  # a node that tags its captures
        }
        reserve(node)  # as its reservation recorded the target
        await session.commit()

        assert await _settle(comp_bio_user, node.id)
        registered = await _registered(node.id)
        assert not any(uri.endswith("obsolete.txt") for uri in registered)
        assert any(uri.endswith("analysis.py") for uri in registered)


@pytest.mark.asyncio
async def test_a_changed_storage_generation_publishes_and_registers_nothing(session, comp_bio_user, tmp_path):
    await _config(session, working_bucket_name=WORKING, results_bucket_name=RESULTS, storage_stack_uid="gen-2")
    with _store(tmp_path) as store:
        node = await _released(session, comp_bio_user, [])
        saved = await _put(store, _recovery(store, node.id, "a.bin"), b"verified")
        node.provider_metadata = {
            "file_work": {"state": "pending", "files": [_entry("a.bin", saved)]},
            "launch_journal": {
                "version": 2,
                "requests": [],
                "target": {"storage": {"generation": "gen-1", "working_bucket": WORKING}},
            },
        }
        reserve(node)  # as its reservation recorded the target
        await session.commit()

        assert not await _settle(comp_bio_user, node.id)
        assert await _registered(node.id) == []
        assert not await store.list_objects(store.build_uri(RESULTS, f"sessions/{node.id}/"))
        assert await store.read_bytes(saved.uri) == b"verified"
        work = await _work(node.id)
        assert work["state"] == "exhausted" and work["last_error"] == "storage_generation_changed"


@pytest.mark.asyncio
async def test_file_work_ends_every_relay_writer_the_stop_left_open(session, comp_bio_user, tmp_path):
    from unittest.mock import AsyncMock

    from app.services import work_node_stop

    await _config(session, working_bucket_name=WORKING, results_bucket_name=RESULTS)
    with _store(tmp_path) as store:
        node = await _released(session, comp_bio_user, [])
        open_state = {"uri": _recovery(store, node.id, "big.bin", "op-9"), "size": 9, "upload_id": "u1"}
        done_state = {"uri": _recovery(store, node.id, "done.bin", "op-8"), "size": 9, "upload_id": "u2"}
        node.provider_metadata = {
            "file_work": {"state": "pending", "files": []},
            "stop": {
                "operations": [
                    {"kind": "relay", "state": "relaying", "relay_state": work_node_stop._sealed(open_state)},
                    {"kind": "relay", "state": "relayed", "relay_state": work_node_stop._sealed(done_state)},
                ]
            },
        }
        await session.commit()
        with patch.object(store, "abandon_relay", AsyncMock()) as abandon:
            assert await _settle(comp_bio_user, node.id)
        abandon.assert_awaited_once_with(open_state["uri"], open_state)


# -- Review round 3: the verified identity is carried through registration and relocation -----------------


@pytest.mark.asyncio
async def test_bytes_replaced_between_verification_and_registration_are_never_registered_or_moved(
    session, comp_bio_user, tmp_path
):
    from app.services.session_output_service import SessionOutputService

    await _config(session, working_bucket_name=WORKING, results_bucket_name=RESULTS)
    with _store(tmp_path) as store:
        node = await _released(session, comp_bio_user, [])
        uri = store.build_uri(WORKING, f"sessions/{node.id}/outputs/a.txt")
        saved = await _put(store, uri, b"saved")
        node.provider_metadata = {"file_work": {"state": "pending", "files": [_entry("a.txt", saved)]}}
        await session.commit()
        real = SessionOutputService.register_outputs

        async def replace_then_register(*a, **kw):
            await store.write_bytes(uri, b"swapped")  # after the version check, before registration
            return await real(*a, **kw)

        with patch.object(SessionOutputService, "register_outputs", side_effect=replace_then_register):
            assert not await _settle(comp_bio_user, node.id)
        assert (await _work(node.id))["state"] == "pending"
        moved = store.build_uri(RESULTS, f"sessions/{node.id}/outputs/a.txt")
        assert not await store.list_objects(store.build_uri(RESULTS, f"sessions/{node.id}/"))
        assert moved not in await _registered(node.id)


@pytest.mark.asyncio
async def test_file_work_that_outlasts_its_budget_stays_owed_and_counts_one_attempt(session, comp_bio_user, tmp_path):
    import asyncio
    from datetime import timedelta

    from app.database import async_session_factory
    from app.services import work_node_service
    from app.services.work_node_service import WorkNodeService

    await _config(session, working_bucket_name=WORKING, results_bucket_name=RESULTS)
    with _store(tmp_path):
        node = await _released(session, comp_bio_user, [])

        async def hang(db, node_id, *, organization_id, pass_id=None):
            from datetime import datetime, timezone

            from app.services.work_node_records import claim_file_work

            now = datetime.now(timezone.utc)
            assert await claim_file_work(
                db, node_id=node_id, org_id=organization_id, pass_id=pass_id, now=now, stale_before=now
            )
            await db.commit()  # claimed like a real pass, then it hangs
            await asyncio.sleep(10)

        with (
            patch.object(work_node_service, "FILE_WORK_BUDGET", timedelta(seconds=0.2)),
            patch.object(WorkNodeService, "settle_file_work", side_effect=hang),
        ):
            async with async_session_factory() as db:
                done = await WorkNodeService.bounded_file_work(db, node.id, organization_id=node.organization_id)
        assert not done
        work = await _work(node.id)
        assert (work["state"], work["attempts"], work["last_error"]) == ("pending", 1, "TimeoutError")


@pytest.mark.asyncio
@pytest.mark.parametrize("interrupted", [False, True])
async def test_a_node_from_before_tagged_captures_keeps_its_untagged_capture_unless_a_copy_was_interrupted(
    session, comp_bio_user, tmp_path, interrupted
):
    """Review round 3: existing GCP behavior for pre-upgrade nodes, except where leftovers could be mixed in."""
    await _config(session, working_bucket_name=WORKING, results_bucket_name="null")
    with _store(tmp_path) as store:
        node = await _released(session, comp_bio_user, [])
        script = store.build_uri(WORKING, f"sessions/{node.id}/scripts/analysis.py")
        await _put(store, script, b"print(1)")
        usual = store.build_uri(WORKING, f"sessions/{node.id}/outputs/")
        operations = [{"kind": "dir", "prefix": usual, "state": "retired" if interrupted else "ok"}]
        node.provider_metadata = {"file_work": {"state": "pending", "files": []}, "stop": {"operations": operations}}
        await session.commit()

        assert await _settle(comp_bio_user, node.id)
        assert (script in await _registered(node.id)) is (not interrupted)


@pytest.mark.asyncio
async def test_a_tagged_capture_arriving_after_the_first_pass_is_registered_within_the_late_window(
    session, comp_bio_user, tmp_path
):
    from datetime import datetime, timedelta, timezone

    from app.services import work_node_service
    from app.services.session_output_service import SessionOutputService

    await _config(session, working_bucket_name=WORKING, results_bucket_name="null")
    with _store(tmp_path) as store:
        node = await _released(session, comp_bio_user, [])
        node.provider_metadata = {
            "file_work": {"state": "pending", "files": [], "released_at": datetime.now(timezone.utc).isoformat()},
            "launch_journal": {"version": 2, "requests": [], "target": {"capture": "tagged"}},
        }
        reserve(node)  # as its reservation recorded the target
        await session.commit()
        assert await _settle(comp_bio_user, node.id)
        assert (await _work(node.id))["state"] == "late"
        late = store.build_uri(WORKING, f"sessions/{node.id}/scripts/late.py")
        await store.write_bytes_create_only(late, b"print(2)", metadata=SessionOutputService.capture_tags(node.id))
        assert await _settle(comp_bio_user, node.id)
        assert late in await _registered(node.id)
        with patch.object(work_node_service, "LATE_CAPTURE_WINDOW", timedelta(seconds=0)):
            assert await _settle(comp_bio_user, node.id)
        assert (await _work(node.id))["state"] == "done"


@pytest.mark.asyncio
async def test_two_file_work_passes_never_run_at_once_and_a_displaced_pass_records_nothing(
    session, comp_bio_user, tmp_path
):
    """Review round 3: File work writes are guarded by the pass that claimed it."""
    from datetime import datetime, timezone

    await _config(session, working_bucket_name=WORKING, results_bucket_name="null")
    with _store(tmp_path):
        node = await _released(session, comp_bio_user, [])
        held = {"id": "other-pass", "at": datetime.now(timezone.utc).isoformat()}
        node.provider_metadata = {"file_work": {"state": "pending", "files": [], "pass": held}}
        await session.commit()
        assert not await _settle(comp_bio_user, node.id)  # another pass holds it: nothing is done
        work = await _work(node.id)
        assert (work["state"], work.get("attempts"), work["pass"]) == ("pending", None, held)


@pytest.mark.asyncio
async def test_an_output_replaced_during_relocation_is_never_published_as_the_registered_file(
    session, comp_bio_user, tmp_path
):
    """Review round 4: relocation pins the registered version instead of reading the name again."""
    from app.services.file_organization import FileOrganizationService

    await _config(session, working_bucket_name=WORKING, results_bucket_name=RESULTS)
    with _store(tmp_path) as store:
        node = await _released(session, comp_bio_user, [])
        uri = store.build_uri(WORKING, f"sessions/{node.id}/outputs/a.txt")
        saved = await _put(store, uri, b"saved")
        node.provider_metadata = {"file_work": {"state": "pending", "files": [_entry("a.txt", saved)]}}
        await session.commit()
        real = FileOrganizationService.publish_copy

        async def swap_then_publish(*a, **kw):
            await store.write_bytes(uri, b"swapped")
            return await real(*a, **kw)

        with patch.object(FileOrganizationService, "publish_copy", side_effect=swap_then_publish):
            assert not await _settle(comp_bio_user, node.id)
        moved = store.build_uri(RESULTS, f"sessions/{node.id}/outputs/a.txt")
        listed = [o.storage_uri for o in await store.list_objects(store.build_uri(RESULTS, f"sessions/{node.id}/"))]
        assert moved not in listed or await store.read_bytes(moved) == b"saved"
        assert (await _work(node.id))["state"] == "pending"


@pytest.mark.asyncio
async def test_cleanup_ends_only_uploads_under_this_stops_recorded_copy_prefixes(session, comp_bio_user, tmp_path):
    """Review round 4: never every upload under the session's prefixes, only the recorded copies' own."""
    from unittest.mock import AsyncMock

    await _config(session, working_bucket_name=WORKING, results_bucket_name="null")
    with _store(tmp_path) as store:
        node = await _released(session, comp_bio_user, [])
        op_prefix = _recovery(store, node.id, "", "op-7")
        node.provider_metadata = {
            "file_work": {"state": "pending", "files": []},
            "stop": {"operations": [{"kind": "file", "prefix": op_prefix, "state": "retired"}]},
        }
        await session.commit()
        with patch.object(store, "abort_incomplete_uploads", AsyncMock(return_value=0)) as abort:
            assert await _settle(comp_bio_user, node.id)
        assert [c.args[0] for c in abort.await_args_list] == [op_prefix]


@pytest.mark.asyncio
async def test_a_failed_second_move_keeps_the_first_and_a_retry_finishes_both(session, comp_bio_user, tmp_path):
    """Review round 4: registration and completed moves survive a later move's failure."""
    from app.exceptions import ConflictError
    from app.services.file_organization import FileOrganizationService

    await _config(session, working_bucket_name=WORKING, results_bucket_name=RESULTS)
    with _store(tmp_path) as store:
        node = await _released(session, comp_bio_user, [])
        a = await _put(store, store.build_uri(WORKING, f"sessions/{node.id}/outputs/a.txt"), b"alpha")
        b = await _put(store, store.build_uri(WORKING, f"sessions/{node.id}/outputs/b.txt"), b"beta")
        node.provider_metadata = {"file_work": {"state": "pending", "files": [_entry("a.txt", a), _entry("b.txt", b)]}}
        await session.commit()
        real = FileOrganizationService.publish_copy
        calls = {"n": 0}

        async def fail_second(*args, **kw):
            calls["n"] += 1
            if calls["n"] == 2:
                raise ConflictError("transient")
            return await real(*args, **kw)

        with patch.object(FileOrganizationService, "publish_copy", side_effect=fail_second):
            assert not await _settle(comp_bio_user, node.id)
        assert len(await _registered(node.id)) == 2  # both registered, the first already moved
        assert await _settle(comp_bio_user, node.id)
        registered = await _registered(node.id)
        assert sorted(registered) == sorted(
            store.build_uri(RESULTS, f"sessions/{node.id}/outputs/{p}") for p in ("a.txt", "b.txt")
        )


@pytest.mark.asyncio
async def test_a_timed_out_pass_never_erases_its_successors_claim(session, comp_bio_user, tmp_path):
    import asyncio
    from datetime import datetime, timedelta, timezone

    from app.database import async_session_factory
    from app.services import work_node_service
    from app.services.work_node_service import WorkNodeService

    await _config(session, working_bucket_name=WORKING, results_bucket_name=RESULTS)
    with _store(tmp_path):
        node = await _released(session, comp_bio_user, [])
        successor = {"id": "successor", "at": datetime.now(timezone.utc).isoformat()}

        async def taken_over(db, node_id, *, organization_id, pass_id=None):
            from sqlalchemy import text

            async with async_session_factory() as other:
                await other.execute(
                    text(
                        "UPDATE compute_sessions SET provider_metadata = jsonb_set(provider_metadata, "
                        "'{file_work,pass}', CAST(:p AS jsonb)) WHERE id = :id"
                    ),
                    {"p": __import__("json").dumps(successor), "id": node_id},
                )
                await other.commit()
            await asyncio.sleep(10)

        with (
            patch.object(work_node_service, "FILE_WORK_BUDGET", timedelta(seconds=0.3)),
            patch.object(WorkNodeService, "settle_file_work", side_effect=taken_over),
        ):
            async with async_session_factory() as db:
                assert not await WorkNodeService.bounded_file_work(db, node.id, organization_id=node.organization_id)
        work = await _work(node.id)
        assert work["pass"] == successor and not work.get("attempts")


async def _set_work(node_id: int, **fields):
    import json

    from app.database import async_session_factory

    async with async_session_factory() as other:
        for key, value in fields.items():
            await other.execute(
                text(
                    "UPDATE compute_sessions SET provider_metadata = jsonb_set(provider_metadata, "
                    "ARRAY['file_work', CAST(:k AS text)], CAST(:v AS jsonb)) WHERE id = :id"
                ),
                {"k": key, "v": json.dumps(value), "id": node_id},
            )
        await other.commit()


@pytest.mark.asyncio
async def test_a_pass_works_from_the_file_work_as_its_claim_found_it(session, comp_bio_user, tmp_path):
    """Review round 5: retries recorded between the first read and the claim are never lost."""
    from app.services import work_node_records

    await _config(session, working_bucket_name=WORKING, results_bucket_name="")
    with _store(tmp_path) as store:
        node = await _released(session, comp_bio_user, [])
        saved = await _put(store, _recovery(store, node.id, "a.bin"), b"verified")
        node.provider_metadata = {"file_work": {"state": "pending", "files": [_entry("a.bin", saved)]}}
        await session.commit()
        real = work_node_records.claim_file_work

        async def retries_recorded_meanwhile(*a, **kw):
            await _set_work(node.id, attempts=6)
            return await real(*a, **kw)

        with patch.object(work_node_records, "claim_file_work", side_effect=retries_recorded_meanwhile):
            assert not await _settle(comp_bio_user, node.id)  # no results bucket: the staged copy waits
        assert (await _work(node.id))["attempts"] == 7


@pytest.mark.asyncio
async def test_a_displaced_pass_registers_nothing(session, comp_bio_user, tmp_path):
    from datetime import datetime, timezone

    from app.services.session_output_service import SessionOutputService

    await _config(session, working_bucket_name=WORKING, results_bucket_name="null")
    with _store(tmp_path) as store:
        node = await _released(session, comp_bio_user, [])
        saved = await _put(store, store.build_uri(WORKING, f"sessions/{node.id}/outputs/a.txt"), b"saved")
        node.provider_metadata = {"file_work": {"state": "pending", "files": [_entry("a.txt", saved)]}}
        await session.commit()
        real = SessionOutputService.register_outputs
        successor = {"id": "successor", "at": datetime.now(timezone.utc).isoformat()}

        async def taken_over_then_register(*a, **kw):
            await _set_work(node.id, **{"pass": successor})
            return await real(*a, **kw)

        with patch.object(SessionOutputService, "register_outputs", side_effect=taken_over_then_register):
            assert not await _settle(comp_bio_user, node.id)
        assert await _registered(node.id) == []
        assert (await _work(node.id))["pass"] == successor


@pytest.mark.asyncio
async def test_a_registered_output_whose_bytes_were_replaced_is_never_downloaded(
    client, session, comp_bio_user, comp_bio_token, tmp_path
):
    """Review round 5: the verified identity reaches download; replacement bytes are refused, not served."""
    from app.models.file import File

    await _config(session, working_bucket_name=WORKING, results_bucket_name="null")
    with _store(tmp_path) as store:
        node = await _released(session, comp_bio_user, [])
        uri = store.build_uri(WORKING, f"sessions/{node.id}/outputs/a.txt")
        saved = await _put(store, uri, b"saved")
        node.provider_metadata = {"file_work": {"state": "pending", "files": [_entry("a.txt", saved)]}}
        await session.commit()
        assert await _settle(comp_bio_user, node.id)
        file_id = (await session.execute(select(File.id).where(File.storage_uri == uri))).scalar_one()
        await store.write_bytes(uri, b"swapped")
        with patch.object(store, "generate_signed_url", AsyncMock(return_value="https://signed"), create=True):
            response = await client.get(
                f"/api/files/{file_id}/download", headers={"Authorization": f"Bearer {comp_bio_token}"}
            )
        assert response.status_code == 409


@pytest.mark.asyncio
async def test_an_untagged_capture_after_a_retried_or_interrupted_stop_is_never_trusted(
    session, comp_bio_user, tmp_path
):
    """Review round 5: a Stop that failed or was interrupted before (possibly before the upgrade) may have left
    copies indistinguishable from a capture."""
    await _config(session, working_bucket_name=WORKING, results_bucket_name="null")
    with _store(tmp_path) as store:
        node = await _released(session, comp_bio_user, [])
        script = store.build_uri(WORKING, f"sessions/{node.id}/scripts/analysis.py")
        await _put(store, script, b"print(1)")
        usual = store.build_uri(WORKING, f"sessions/{node.id}/outputs/")
        node.stop_attempts = 1
        node.provider_metadata = {
            "file_work": {"state": "pending", "files": []},
            "stop": {"operations": [{"kind": "dir", "prefix": usual, "state": "ok"}]},
        }
        await session.commit()
        assert await _settle(comp_bio_user, node.id)
        assert script not in await _registered(node.id)


@pytest.mark.asyncio
async def test_cleanup_never_ends_uploads_under_the_shared_usual_prefix(session, comp_bio_user, tmp_path):
    """Review round 5: the first sync's usual prefix is shared; a prefix alone proves no ownership."""
    await _config(session, working_bucket_name=WORKING, results_bucket_name="null")
    with _store(tmp_path) as store:
        node = await _released(session, comp_bio_user, [])
        usual = store.build_uri(WORKING, f"sessions/{node.id}/outputs/")
        own = _recovery(store, node.id, "", "op-2")
        node.provider_metadata = {
            "file_work": {"state": "pending", "files": []},
            "stop": {
                "operations": [
                    {"kind": "dir", "prefix": usual, "state": "ok"},
                    {"kind": "file", "prefix": own, "state": "retired"},
                ]
            },
        }
        await session.commit()
        with patch.object(store, "abort_incomplete_uploads", AsyncMock(return_value=0)) as abort:
            assert await _settle(comp_bio_user, node.id)
        assert [c.args[0] for c in abort.await_args_list] == [own]


@pytest.mark.asyncio
async def test_an_output_copy_is_published_with_no_file_row_lock_held(session, comp_bio_user, tmp_path):
    """Review round 5: the remote copy runs unlocked; the File is locked only to record the move."""
    from app.database import async_session_factory
    from app.services.file_organization import FileOrganizationService

    await _config(session, working_bucket_name=WORKING, results_bucket_name=RESULTS)
    with _store(tmp_path) as store:
        node = await _released(session, comp_bio_user, [])
        saved = await _put(store, store.build_uri(WORKING, f"sessions/{node.id}/outputs/a.txt"), b"saved")
        node.provider_metadata = {"file_work": {"state": "pending", "files": [_entry("a.txt", saved)]}}
        await session.commit()
        real = FileOrganizationService.publish_copy
        unlocked = []

        async def check_unlocked(db, file, **kw):
            async with async_session_factory() as other:
                await other.execute(text("SELECT id FROM files WHERE id = :id FOR UPDATE NOWAIT"), {"id": file.id})
                unlocked.append(True)
                await other.rollback()
            return await real(db, file, **kw)

        with patch.object(FileOrganizationService, "publish_copy", side_effect=check_unlocked):
            assert await _settle(comp_bio_user, node.id)
        assert unlocked


@pytest.mark.asyncio
async def test_a_pass_displaced_mid_batch_publishes_nothing_more_and_no_file_stays_locked(
    session, comp_bio_user, tmp_path
):
    """Review round 6: ownership is proved before each file's effect; each move commits by itself."""
    from datetime import datetime, timezone

    from app.database import async_session_factory
    from app.services.file_organization import FileOrganizationService

    await _config(session, working_bucket_name=WORKING, results_bucket_name=RESULTS)
    with _store(tmp_path) as store:
        node = await _released(session, comp_bio_user, [])
        a = await _put(store, store.build_uri(WORKING, f"sessions/{node.id}/outputs/a.txt"), b"alpha")
        b = await _put(store, store.build_uri(WORKING, f"sessions/{node.id}/outputs/b.txt"), b"beta")
        node.provider_metadata = {"file_work": {"state": "pending", "files": [_entry("a.txt", a), _entry("b.txt", b)]}}
        await session.commit()
        real = FileOrganizationService.publish_copy
        published: list[int] = []
        locked_during_second: list[bool] = []

        async def first_then_lose_ownership(db, file, **kw):
            if published:
                async with async_session_factory() as other:
                    try:
                        await other.execute(
                            text("SELECT id FROM files WHERE id = :id FOR UPDATE NOWAIT"), {"id": published[0]}
                        )
                        locked_during_second.append(False)
                    except Exception:
                        locked_during_second.append(True)
                    await other.rollback()
            result = await real(db, file, **kw)
            published.append(file.id)
            if len(published) == 1:
                await _set_work(node.id, **{"pass": {"id": "successor", "at": datetime.now(timezone.utc).isoformat()}})
            return result

        with patch.object(FileOrganizationService, "publish_copy", side_effect=first_then_lose_ownership):
            assert not await _settle(comp_bio_user, node.id)
        assert len(published) == 1  # the displaced pass published nothing after losing ownership
        assert not any(locked_during_second)


@pytest.mark.asyncio
async def test_a_pass_displaced_during_the_copy_records_no_relocation(session, comp_bio_user, tmp_path):
    """Review round 7: ownership is proved again after the remote copy and held until the relocation
    commits. A successor that took over during the copy finds the File still at its registered place."""
    from datetime import datetime, timezone

    from app.services.file_organization import FileOrganizationService

    await _config(session, working_bucket_name=WORKING, results_bucket_name=RESULTS)
    with _store(tmp_path) as store:
        node = await _released(session, comp_bio_user, [])
        a = await _put(store, store.build_uri(WORKING, f"sessions/{node.id}/outputs/a.txt"), b"alpha")
        node.provider_metadata = {"file_work": {"state": "pending", "files": [_entry("a.txt", a)]}}
        await session.commit()
        real = FileOrganizationService.publish_copy

        async def copy_then_lose_ownership(db, file, **kw):
            result = await real(db, file, **kw)
            await _set_work(node.id, **{"pass": {"id": "successor", "at": datetime.now(timezone.utc).isoformat()}})
            return result

        with patch.object(FileOrganizationService, "publish_copy", side_effect=copy_then_lose_ownership):
            assert not await _settle(comp_bio_user, node.id)
        assert await _registered(node.id) == [a.uri]  # never moved by the displaced pass
        assert (await _work(node.id))["pass"]["id"] == "successor"


@pytest.mark.asyncio
async def test_a_pass_displaced_during_cleanup_deletes_nothing_more(session, comp_bio_user, tmp_path):
    """Review round 7: ownership is proved before every abort and removal of the recovery cleanup."""
    from datetime import datetime, timezone

    await _config(session, working_bucket_name=WORKING, results_bucket_name="null")
    with _store(tmp_path) as store:
        node = await _released(session, comp_bio_user, [])
        prefixes = [_recovery(store, node.id, "", f"op-{i}") for i in (1, 2, 3)]
        node.provider_metadata = {
            "file_work": {"state": "pending", "files": []},
            "stop": {"operations": [{"kind": "file", "prefix": p, "state": "retired"} for p in prefixes]},
        }
        await session.commit()
        aborted: list[str] = []

        async def abort_then_lose_ownership(scope):
            aborted.append(scope)
            await _set_work(node.id, **{"pass": {"id": "successor", "at": datetime.now(timezone.utc).isoformat()}})
            return 0

        with patch.object(store, "abort_incomplete_uploads", side_effect=abort_then_lose_ownership):
            assert not await _settle(comp_bio_user, node.id)
        assert aborted == [prefixes[0]]  # nothing after the takeover


@pytest.mark.asyncio
@pytest.mark.parametrize("version", ["etag:abc", "local"])
async def test_a_registered_version_the_store_cannot_pin_is_never_downloaded_unpinned(
    client, session, comp_bio_user, comp_bio_token, tmp_path, version
):
    """Review round 7: the storage BAL decides whether a recorded version can be pinned. A version it cannot
    pin (an S3 ETag: a later write can reuse the key) is refused, never signed as whatever is at the name."""
    from app.adapters.models import ObjectIdentity
    from app.models.file import File

    await _config(session, working_bucket_name=WORKING, results_bucket_name="null")
    with _store(tmp_path) as store:
        node = await _released(session, comp_bio_user, [])
        uri = store.build_uri(WORKING, f"sessions/{node.id}/outputs/a.txt")
        saved = await _put(store, uri, b"saved")
        real = store.object_identity
        if version != "local":

            async def unversioned(u):
                found = await real(u)
                return ObjectIdentity(uri=found.uri, size_bytes=found.size_bytes, version=version)

            stack = patch.object(store, "object_identity", side_effect=unversioned)
            saved = ObjectIdentity(uri=saved.uri, size_bytes=saved.size_bytes, version=version)
        else:
            stack = contextlib.nullcontext()
        with stack:
            node.provider_metadata = {"file_work": {"state": "pending", "files": [_entry("a.txt", saved)]}}
            await session.commit()
            assert await _settle(comp_bio_user, node.id)
            file_id = (await session.execute(select(File.id).where(File.storage_uri == uri))).scalar_one()
            signed = AsyncMock(return_value="https://signed")
            with patch.object(store, "generate_signed_url", signed, create=True):
                response = await client.get(
                    f"/api/files/{file_id}/download", headers={"Authorization": f"Bearer {comp_bio_token}"}
                )
        if version == "local":
            assert response.status_code == 200  # the positive control: the local store's own version
        else:
            assert response.status_code == 409
            signed.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_registered_output_is_shown_only_as_its_registered_version(
    client, session, comp_bio_user, comp_bio_token, tmp_path
):
    """Review round 7: the content proxy reads the registered version through the storage BAL, never
    whatever is at the name now."""
    from app.models.file import File

    await _config(session, working_bucket_name=WORKING, results_bucket_name="null")
    with _store(tmp_path) as store:
        node = await _released(session, comp_bio_user, [])
        uri = store.build_uri(WORKING, f"sessions/{node.id}/outputs/plot.png")
        saved = await _put(store, uri, b"saved")
        node.provider_metadata = {"file_work": {"state": "pending", "files": [_entry("plot.png", saved)]}}
        await session.commit()
        assert await _settle(comp_bio_user, node.id)
        file_id = (await session.execute(select(File.id).where(File.storage_uri == uri))).scalar_one()
        headers = {"Authorization": f"Bearer {comp_bio_token}"}
        shown = await client.get(f"/api/files/{file_id}/content", headers=headers)
        assert shown.status_code == 200 and shown.content == b"saved"
        await store.write_bytes(uri, b"swapped")
        refused = await client.get(f"/api/files/{file_id}/content", headers=headers)
        assert refused.status_code == 409 and b"swapped" not in refused.content


@pytest.mark.asyncio
async def test_an_unanswered_relay_abandonment_leaves_the_file_work_owed_within_its_bound(
    session, comp_bio_user, tmp_path
):
    """Review round 7: ending a relay writer is a bounded storage call; an unanswered store ends the pass with
    the work still owed instead of holding it."""
    import asyncio
    import time

    from app.services import work_node_stop

    await _config(session, working_bucket_name=WORKING, results_bucket_name=RESULTS)
    with _store(tmp_path) as store:
        node = await _released(session, comp_bio_user, [])
        open_state = {"uri": _recovery(store, node.id, "big.bin", "op-9"), "size": 9, "upload_id": "u1"}
        node.provider_metadata = {
            "file_work": {"state": "pending", "files": []},
            "stop": {
                "operations": [
                    {"kind": "relay", "state": "relaying", "relay_state": work_node_stop._sealed(open_state)}
                ]
            },
        }
        await session.commit()

        async def never(*a, **kw):
            await asyncio.sleep(30)

        with (
            patch.object(store, "abandon_relay", side_effect=never),
            patch.object(work_node_stop, "STORAGE_TIMEOUT", 0.3),
        ):
            started = time.monotonic()
            assert not await _settle(comp_bio_user, node.id)
            assert time.monotonic() - started < 10
        assert (await _work(node.id))["state"] in ("pending", "cleanup")


@pytest.mark.asyncio
async def test_a_pass_displaced_between_relay_cancellations_cancels_nothing_more(session, comp_bio_user, tmp_path):
    """Round 8 item 13: ownership is proved before each relay cancellation."""
    from datetime import datetime, timezone

    from app.services import work_node_stop

    await _config(session, working_bucket_name=WORKING, results_bucket_name=RESULTS)
    with _store(tmp_path) as store:
        node = await _released(session, comp_bio_user, [])
        states = [
            {"uri": _recovery(store, node.id, f"big{i}.bin", f"op-{i}"), "size": 9, "upload_id": f"u{i}"}
            for i in (1, 2)
        ]
        node.provider_metadata = {
            "file_work": {"state": "pending", "files": []},
            "stop": {
                "operations": [
                    {"kind": "relay", "state": "relaying", "relay_state": work_node_stop._sealed(st)} for st in states
                ]
            },
        }
        await session.commit()
        cancelled: list[str] = []

        async def cancel_then_lose(uri, state):
            cancelled.append(uri)
            await _set_work(node.id, **{"pass": {"id": "successor", "at": datetime.now(timezone.utc).isoformat()}})

        with patch.object(store, "abandon_relay", side_effect=cancel_then_lose):
            assert not await _settle(comp_bio_user, node.id)
        assert cancelled == [states[0]["uri"]]


@pytest.mark.asyncio
async def test_a_registered_output_replaced_before_an_experiment_unlink_is_never_moved_or_served(
    client, session, comp_bio_user, comp_bio_token, tmp_path
):
    """Round 8 item 3: the shared move of a replaced output records its evidence as invalidated (unproven),
    and such a File is never served unless its bytes are positively proven to be the recorded ones."""
    from app.models.file import File
    from app.services.file_organization import FileOrganizationService

    await _config(session, working_bucket_name=WORKING, results_bucket_name="null")
    with _store(tmp_path) as store:
        node = await _released(session, comp_bio_user, [])
        uri = store.build_uri(WORKING, f"sessions/{node.id}/outputs/a.txt")
        saved = await _put(store, uri, b"saved")
        node.provider_metadata = {"file_work": {"state": "pending", "files": [_entry("a.txt", saved)]}}
        await session.commit()
        assert await _settle(comp_bio_user, node.id)
        file_id = (await session.execute(select(File.id).where(File.storage_uri == uri))).scalar_one()
        nid = node.id
        await store.write_bytes(uri, b"swapped")
        # The established move rule: unverified bytes are moved and their evidence recorded as unproven.
        await FileOrganizationService.unlink_file_from_experiment(
            session, org_id=comp_bio_user.organization_id, file_id=file_id, user_id=comp_bio_user.id
        )
        assert await _registered(nid) != [uri]
        headers = {"Authorization": f"Bearer {comp_bio_token}"}
        signed = AsyncMock(return_value="https://signed")
        with patch.object(store, "generate_signed_url", signed, create=True):
            assert (await client.get(f"/api/files/{file_id}/download", headers=headers)).status_code == 409
            assert (await client.get(f"/api/files/{file_id}/content", headers=headers)).status_code == 409
        signed.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_file_whose_recorded_evidence_was_invalidated_is_never_served(
    client, session, comp_bio_user, comp_bio_token, tmp_path
):
    """Round 8 item 3: an earlier move recorded `unproven-copy`; that File is refused, never treated like a
    legacy File without evidence."""
    from app.models.file import File
    from app.models.file_verification import FileVerification

    await _config(session, working_bucket_name=WORKING, results_bucket_name="null")
    with _store(tmp_path) as store:
        node = await _released(session, comp_bio_user, [])
        uri = store.build_uri(WORKING, f"sessions/{node.id}/outputs/a.txt")
        saved = await _put(store, uri, b"saved")
        node.provider_metadata = {"file_work": {"state": "pending", "files": [_entry("a.txt", saved)]}}
        await session.commit()
        assert await _settle(comp_bio_user, node.id)
        file_id = (await session.execute(select(File.id).where(File.storage_uri == uri))).scalar_one()
        record = (
            (await session.execute(select(FileVerification).where(FileVerification.file_id == file_id)))
            .scalars()
            .first()
        )
        context = dict(record.discovery_context or {})
        context["resolved_identity"] = {"uri": uri, "version": "unproven-copy", "size_bytes": 5}
        record.discovery_context = context
        await session.commit()
        headers = {"Authorization": f"Bearer {comp_bio_token}"}
        with patch.object(store, "generate_signed_url", AsyncMock(return_value="https://signed"), create=True):
            assert (await client.get(f"/api/files/{file_id}/download", headers=headers)).status_code == 409
            assert (await client.get(f"/api/files/{file_id}/content", headers=headers)).status_code == 409


@pytest.mark.asyncio
@pytest.mark.parametrize("recovered", [False, True], ids=["saved_in_place", "recovered_copy"])
async def test_a_saved_outputs_whole_file_digest_is_kept_as_independent_evidence(
    session, comp_bio_user, tmp_path, recovered
):
    """Round 11 item 7: the digest a save proved is carried through publication and registration into the
    File's evidence, so a later copy is provable from it, for ordinary and recovered outputs alike."""
    import hashlib

    from app.models.file import File
    from app.services.file_verification_service import current_record

    await _config(session, working_bucket_name=WORKING, results_bucket_name=RESULTS)
    with _store(tmp_path) as store:
        node = await _released(session, comp_bio_user, [])
        uri = (
            _recovery(store, node.id, "a.txt")
            if recovered
            else store.build_uri(WORKING, f"sessions/{node.id}/outputs/a.txt")
        )
        saved = await _put(store, uri, b"saved")
        md5 = hashlib.md5(b"saved").hexdigest()
        node.provider_metadata = {"file_work": {"state": "pending", "files": [_entry("a.txt", saved, md5=md5)]}}
        await session.commit()
        assert await _settle(comp_bio_user, node.id)
        f = (await session.execute(select(File).where(File.source_notebook_session_id == node.id))).scalar_one()
        record = await current_record(session, f.id)
        assert record is not None
        assert (record.discovery_context or {})["resolved_identity"].get("md5") == md5
