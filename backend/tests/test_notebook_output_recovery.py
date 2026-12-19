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
from tests.support.notebook_identity import bound
from tests.support.object_store import recording_store
from tests.support.notebook_contract import NotebookContract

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
        provider_metadata={"lifecycle": bound()},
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


async def _recorded_then_finished(session, ns, files, *, working_bucket):
    """A confirmed save's inventory as the shared record writes it, then its one registration owner."""
    from app.services.notebook_lifecycle import record_confirmed_save

    await record_confirmed_save(session, ns, files, claim=None, working_bucket=working_bucket, register=True)
    return await NotebookService.finish_outputs(session, ns)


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
        assert await _recorded_then_finished(session, ns, files, working_bucket=WORK) is False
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
        assert await _recorded_then_finished(session, ns, files, working_bucket=WORK) is False
        await session.commit()
        pending, prefix = await _pending(factory, sid)
        assert pending is not None and prefix == f"gs://{WORK}/sessions/{sid}/outputs/"

        await _pass(factory)
    pending, prefix = await _pending(factory, sid)
    assert pending is None and prefix == f"gs://{RESULTS}/sessions/{sid}/"
    async with factory() as db:
        count = len((await db.execute(select(File.id).where(File.source_notebook_session_id == sid))).all())
    assert count == 2  # registered once each, across the retry


class _SavingAdapter(NotebookContract):
    """Saves (or fails to), then calls the caller's ``before_release`` with the saved files."""

    manages_workloads = False

    def __init__(self, files, *, saved=True, check=None):
        self.files = files
        self.saved = saved
        self.check = check
        self.calls = 0

    async def terminate_session(self, session_id, **kwargs):
        from app.adapters.models import ServiceState, StoredObject, TerminationResult

        self.calls += 1
        outputs = [
            StoredObject(filename=f["filename"], storage_uri=f["gcs_uri"], size_bytes=f["size_bytes"])
            for f in self.files
        ]
        if not self.saved:
            return TerminationResult(status=ServiceState.STOPPED, output_files=outputs, save_failed=True)
        hook = kwargs.get("before_release")
        if hook is not None:
            await hook(self.files)
        if self.check is not None:
            await self.check()
        release = {"pod": {"state": "absent"}, "service": {"state": "absent"}}
        return TerminationResult(status=ServiceState.STOPPED, output_files=outputs, saved=True, release=release)


async def test_the_inventory_is_committed_before_the_pod_is_released_and_survives_a_rollback(
    session, admin_user, db_engine
):
    from app.platform.platform_config_service import PlatformConfigService

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    ns, store, files = await _world(session, admin_user)
    sid = ns.id
    await PlatformConfigService.set(session, "working_bucket_name", WORK)
    await session.commit()
    seen = {}

    async def check():
        seen["pending"], _ = await _pending(factory, sid)  # another worker's view at release time

    with (
        patch("app.adapters.registry.get_storage_adapter", return_value=store),
        patch.object(SessionOutputService, "register_outputs", AsyncMock(side_effect=RuntimeError("crash"))),
    ):
        await NotebookService.terminate_and_save_outputs(
            session, ns, ran=True, adapter=_SavingAdapter(files, check=check)
        )
    assert seen["pending"] is not None  # durable before the Pod went
    await session.rollback()  # the caller's own transaction is lost
    pending, _ = await _pending(factory, sid)
    assert pending is not None
    with patch("app.adapters.registry.get_storage_adapter", return_value=store):
        await _pass(factory)
    pending, _ = await _pending(factory, sid)
    assert pending is None


async def test_an_unsuccessful_save_registers_nothing_and_a_retry_registers_its_own_bytes(
    session, admin_user, db_engine
):
    from app.platform.platform_config_service import PlatformConfigService

    ns, store, files = await _world(session, admin_user)
    sid = ns.id
    await PlatformConfigService.set(session, "working_bucket_name", WORK)
    await session.commit()
    with patch("app.adapters.registry.get_storage_adapter", return_value=store):
        await NotebookService.terminate_and_save_outputs(
            session, ns, ran=True, adapter=_SavingAdapter(files, saved=False)
        )
        await session.commit()
        assert (await session.execute(select(File.id).where(File.source_notebook_session_id == sid))).all() == []

        updated = [dict(f, size_bytes=f["size_bytes"] + 100) for f in files]
        for f in updated:
            store.put(f["gcs_uri"], b"x" * f["size_bytes"])
        await NotebookService.terminate_and_save_outputs(session, ns, ran=True, adapter=_SavingAdapter(updated))
        await session.commit()
    sizes = sorted(
        (await session.execute(select(File.size_bytes).where(File.source_notebook_session_id == sid))).scalars()
    )
    assert sizes == sorted(f["size_bytes"] for f in updated)


async def test_a_later_confirmed_save_refreshes_a_registered_file_at_the_same_path(session, admin_user):
    ns, store, files = await _world(session, admin_user)
    with patch("app.adapters.registry.get_storage_adapter", return_value=store):
        await SessionOutputService.register_outputs(
            session,
            session_id=ns.id,
            organization_id=ns.organization_id,
            project_id=None,
            experiment_id=None,
            user_id=ns.user_id,
            gcs_files=files,
        )
        await session.commit()
        newer = [dict(files[0], size_bytes=999)]
        assert (
            await SessionOutputService.register_outputs(
                session,
                session_id=ns.id,
                organization_id=ns.organization_id,
                project_id=None,
                experiment_id=None,
                user_id=ns.user_id,
                gcs_files=newer,
            )
            == 0
        )
        await session.commit()
    row = (await session.execute(select(File).where(File.storage_uri == files[0]["gcs_uri"]))).scalar_one()
    assert row.size_bytes == 999


class _LostReleaseReplyAdapter(NotebookContract):
    """A confirmed save whose inventory is recorded, then the release reply is lost."""

    manages_workloads = True

    def __init__(self, files):
        self.files = files
        self.terminate_calls: list[dict] = []

    def resolve_workload(self, ns):
        from app.adapters.notebooks.kubernetes import notebook_workload

        return notebook_workload(ns.id, ns.user_id, ns.session_type, pod_name=ns.compute_job_ref), None

    async def workload_cluster(self):
        return None

    async def terminate_session(self, session_id, **kwargs):
        self.terminate_calls.append(kwargs)
        await kwargs["before_release"](self.files)
        raise TimeoutError("the delete was sent; its reply was lost")


async def test_a_lost_release_reply_after_a_confirmed_save_never_saves_again(session, admin_user, db_engine):
    """Third review: a retried save left newer bytes in working while results kept the first save's."""
    from app.platform.platform_config_service import PlatformConfigService

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    ns, store, files = await _world(session, admin_user)
    sid = ns.id
    await PlatformConfigService.set(session, "working_bucket_name", WORK)
    await session.commit()
    adapter = _LostReleaseReplyAdapter(files)
    with patch("app.adapters.registry.get_storage_adapter", return_value=store):
        await NotebookService.terminate_and_save_outputs(session, ns, ran=True, adapter=adapter)
        await session.commit()
    async with factory() as db:
        row = await db.get(NotebookSession, sid)
        assert row is not None
        lifecycle = (row.provider_metadata or {})["lifecycle"]
    # The save was confirmed (its inventory recorded, then registered): what is owed now is only the release.
    assert lifecycle["cleanup"]["state"] == "pending"
    assert lifecycle["cleanup"]["save_outputs"] is False
    async with factory() as db:
        registered = (await db.execute(select(File.id).where(File.source_notebook_session_id == sid))).all()
    assert len(registered) == len(files)
    assert len(adapter.terminate_calls) == 1  # saved once


# -- fourth review --------------------------------------------------------------------------------


class _Crash(BaseException):
    """The worker dies; its open transaction is lost."""


class _CrashAfterRecording(_LostReleaseReplyAdapter):
    async def terminate_session(self, session_id, **kwargs):
        self.terminate_calls.append(kwargs)
        await kwargs["before_release"](self.files)
        raise _Crash()


class _ConfirmedAdapter(_LostReleaseReplyAdapter):
    async def terminate_session(self, session_id, **kwargs):
        from app.adapters.models import ServiceState, StoredObject, TerminationResult

        self.terminate_calls.append(kwargs)
        await kwargs["before_release"](self.files)
        outputs = [
            StoredObject(filename=f["filename"], storage_uri=f["gcs_uri"], size_bytes=f["size_bytes"])
            for f in self.files
        ]
        release = {"pod": {"state": "absent"}, "service": {"state": "absent"}}
        return TerminationResult(status=ServiceState.STOPPED, output_files=outputs, saved=True, release=release)


async def test_a_crash_during_stop_never_registers_a_still_running_sessions_first_save(session, admin_user, db_engine):
    """Fourth review: recovery moved the first save to results while the session ran on; a later Stop's
    newer bytes were then never registered."""
    from app.platform.platform_config_service import PlatformConfigService

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    ns, store, files = await _world(session, admin_user)
    sid = ns.id
    ns.status = "running"
    await PlatformConfigService.set(session, "working_bucket_name", WORK)
    await session.commit()
    with patch("app.adapters.registry.get_storage_adapter", return_value=store):
        with pytest.raises(_Crash):
            await NotebookService.terminate_and_save_outputs(session, ns, ran=True, adapter=_CrashAfterRecording(files))
    await session.rollback()

    with patch("app.adapters.registry.get_storage_adapter", return_value=store):
        await _pass(factory)  # the session still runs: its first save is not its result
    async with factory() as db:
        assert (await db.execute(select(File.id).where(File.source_notebook_session_id == sid))).all() == []

    async with factory() as db:  # the dead worker's claim expires (45 minutes) before the next Stop
        from datetime import datetime, timedelta, timezone

        row = await db.get(NotebookSession, sid)
        assert row is not None
        lifecycle = dict((row.provider_metadata or {})["lifecycle"])
        lifecycle["save_claim"] = {
            **lifecycle["save_claim"],
            "at": (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(),
        }
        row.provider_metadata = {**(row.provider_metadata or {}), "lifecycle": lifecycle}
        await db.commit()
    newer = [dict(f, size_bytes=f["size_bytes"] + 50) for f in files]
    for f in newer:
        store.put(f["gcs_uri"], b"n" * f["size_bytes"])
    async with factory() as db:
        row = await db.get(NotebookSession, sid)
        assert row is not None
        with patch("app.adapters.registry.get_storage_adapter", return_value=store):
            await NotebookService.terminate_and_save_outputs(db, row, ran=True, adapter=_ConfirmedAdapter(newer))
        await db.commit()
    async with factory() as db:
        sizes = sorted(
            s or 0
            for s in (await db.execute(select(File.size_bytes).where(File.source_notebook_session_id == sid))).scalars()
        )
    assert sizes == sorted(f["size_bytes"] for f in newer)


async def test_output_recovery_rotates_past_sessions_that_keep_failing(session, admin_user, db_engine, monkeypatch):
    """Fourth review: every pass retried the same lowest ids; a later session was never selected."""
    from app.services import notebook_lifecycle

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    monkeypatch.setattr(notebook_lifecycle, "CLEANUP_BATCH", 2)
    ids = []
    for _ in range(3):
        ns = NotebookSession(
            user_id=admin_user.id,
            organization_id=admin_user.organization_id,
            session_type="jupyter",
            resource_profile="small",
            cpu_cores=1,
            memory_gb=2,
            status="stopped",
            compute_job_ref="bioaf-notebook-x",
            provider_metadata={
                "lifecycle": {
                    "cleanup": {"state": "complete"},
                    "outputs_pending": {"files": [], "working_bucket": WORK},
                }
            },
        )
        session.add(ns)
        await session.commit()
        ids.append(ns.id)
    attempted: list[int] = []

    async def finish(db, ns, *_a, **_k):
        attempted.append(ns.id)
        return False  # keeps failing

    monkeypatch.setattr(NotebookService, "finish_outputs", staticmethod(finish))
    for _ in range(2):
        await _pass(factory)
    assert set(ids) <= set(attempted)


# -- fifth review ---------------------------------------------------------------------------------


async def test_a_second_stop_during_a_crashed_stops_claim_registers_nothing_early(session, admin_user, db_engine):
    """Fifth review: the second Stop marked the session stopped, and recovery registered the first save
    while a save was still owed (the later save's bytes were then never registered)."""
    from app.platform.platform_config_service import PlatformConfigService

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    ns, store, files = await _world(session, admin_user)
    sid = ns.id
    ns.status = "running"
    await PlatformConfigService.set(session, "working_bucket_name", WORK)
    await session.commit()
    with patch("app.adapters.registry.get_storage_adapter", return_value=store):
        with pytest.raises(_Crash):
            await NotebookService.terminate_and_save_outputs(session, ns, ran=True, adapter=_CrashAfterRecording(files))
    await session.rollback()
    async with factory() as db:  # the second Stop (a new request): the crashed worker's claim still holds
        row = await db.get(NotebookSession, sid)
        assert row is not None
        await NotebookService.terminate_and_save_outputs(
            db, row, ran=True, adapter=_ConfirmedAdapter(files), fresh=True
        )
        row.status = "stopped"
        await db.commit()
    with patch("app.adapters.registry.get_storage_adapter", return_value=store):
        await _pass(factory)
    async with factory() as db:
        assert (await db.execute(select(File.id).where(File.source_notebook_session_id == sid))).all() == []


async def test_registering_an_output_again_after_it_moved_skips_it(session, admin_user):
    """Fifth review: the manual registration route answered 500 (it skipped duplicates before)."""
    ns, store, files = await _world(session, admin_user)
    kwargs = dict(session_id=ns.id, organization_id=ns.organization_id, project_id=None, experiment_id=None)
    await SessionOutputService.register_outputs(session, **kwargs, user_id=ns.user_id, gcs_files=files)
    row = (await session.execute(select(File).where(File.storage_uri == files[0]["gcs_uri"]))).scalar_one()
    row.storage_uri = files[0]["gcs_uri"].replace(WORK, RESULTS)  # moved to results
    await session.commit()
    again = [dict(files[0], size_bytes=999)]
    assert await SessionOutputService.register_outputs(session, **kwargs, user_id=ns.user_id, gcs_files=again) == 0


async def test_concurrent_registrations_create_one_file(session, admin_user, db_engine):
    """Fifth review: two simultaneous registrations each created a File and a link."""
    import asyncio

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    ns, store, files = await _world(session, admin_user)
    kwargs = dict(session_id=ns.id, organization_id=ns.organization_id, project_id=None, experiment_id=None)

    async with factory() as first:
        await SessionOutputService.register_outputs(first, **kwargs, user_id=ns.user_id, gcs_files=files[:1])

        async def second():
            async with factory() as db:
                await SessionOutputService.register_outputs(db, **kwargs, user_id=ns.user_id, gcs_files=files[:1])
                await db.commit()

        task = asyncio.create_task(second())
        await asyncio.sleep(0.5)
        await first.commit()
    await asyncio.wait_for(task, 10)
    async with factory() as db:
        count = len((await db.execute(select(File.id).where(File.source_notebook_session_id == ns.id))).all())
    assert count == 1


async def test_a_locked_session_never_blocks_output_recovery_of_the_others(session, admin_user, db_engine, monkeypatch):
    """Fifth review: the processing loop waited on a session another worker held."""
    import asyncio

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    ids = []
    for _ in range(2):
        row = NotebookSession(
            user_id=admin_user.id,
            organization_id=admin_user.organization_id,
            session_type="jupyter",
            resource_profile="small",
            cpu_cores=1,
            memory_gb=2,
            status="stopped",
            compute_job_ref="bioaf-notebook-x",
            provider_metadata={
                "lifecycle": {
                    "cleanup": {"state": "complete"},
                    "outputs_pending": {"files": [], "working_bucket": WORK},
                }
            },
        )
        session.add(row)
        await session.commit()
        ids.append(row.id)
    attempted: list[int] = []

    async def finish(db, ns, *_a, **_k):
        attempted.append(ns.id)
        return False

    monkeypatch.setattr(NotebookService, "finish_outputs", staticmethod(finish))
    async with factory() as holder:
        await holder.execute(select(NotebookSession.id).where(NotebookSession.id == ids[0]).with_for_update())
        await asyncio.wait_for(_pass(factory), 10)
        await holder.rollback()
    assert ids[1] in attempted and ids[0] not in attempted


# -- sixth review ---------------------------------------------------------------------------------


async def test_registration_and_recovery_at_once_never_deadlock(session, admin_user, db_engine):
    """Sixth review: the registration advisory lock and the session row lock were taken in opposite orders
    (manual registration: advisory, then the row through its link's foreign key; recovery: row, then advisory)."""
    import asyncio

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    ns, store, files = await _world(session, admin_user)
    kwargs = dict(session_id=ns.id, organization_id=ns.organization_id, project_id=None, experiment_id=None)
    async with factory() as recovery:
        # Recovery holds the session row (its SKIP LOCKED claim of the item)...
        await recovery.execute(select(NotebookSession.id).where(NotebookSession.id == ns.id).with_for_update())

        async def manual():
            async with factory() as db:
                await SessionOutputService.register_outputs(db, **kwargs, user_id=ns.user_id, gcs_files=files)
                await db.commit()

        route = asyncio.create_task(manual())
        await asyncio.sleep(0.5)  # ...while the manual registration starts
        await SessionOutputService.register_outputs(recovery, **kwargs, user_id=ns.user_id, gcs_files=files)
        await recovery.commit()
    await asyncio.wait_for(route, 15)
    async with factory() as db:
        count = len((await db.execute(select(File.id).where(File.source_notebook_session_id == ns.id))).all())
    assert count == len(files)
