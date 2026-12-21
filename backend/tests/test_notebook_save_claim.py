"""Competing saves of one notebook session are serialized, and the obligation to save is durable first.

Stop, both idle stops and the periodic pass can reach the same session at once. Before any exec, the
save is claimed in a committed conditional update that also records ``save_outputs: true``, so a
crash mid-save leaves the obligation visible to every worker. A second save while the claim is held
does nothing (no exec, no delete); a claim older than the longest save expires. The claim is cleared
when the save returns.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.adapters.models import NotebookWorkload, ServiceState, TerminationResult
from app.models.notebook_session import NotebookSession
from tests.support.notebook_identity import bound
from tests.support.notebook_contract import NotebookContract
from tests.support.notebook_stop import stop_and_verify


class _SlowAdapter(NotebookContract):
    manages_workloads = True

    def __init__(self):
        self.started = asyncio.Event()
        self.finish = asyncio.Event()
        self.calls = 0

    def resolve_workload(self, ns):
        return (
            NotebookWorkload(
                session_id=ns.id,
                user_id=ns.user_id,
                session_type="jupyter",
                namespace="bioaf-notebooks",
                pod_name=ns.compute_job_ref,
                service_name=f"bioaf-notebook-svc-{ns.id}",
            ),
            None,
        )

    async def workload_cluster(self):
        return None

    async def terminate_session(self, session_id, **kwargs):
        self.calls += 1
        self.started.set()
        await self.finish.wait()
        return TerminationResult(status=ServiceState.STOPPED, saved=True)


async def _seed(session, admin_user, **lifecycle):
    ns = NotebookSession(
        user_id=admin_user.id,
        organization_id=admin_user.organization_id,
        session_type="jupyter",
        resource_profile="small",
        cpu_cores=1,
        memory_gb=2,
        status="running",
        compute_job_ref="bioaf-notebook-x",
        k8s_pod_name="bioaf-notebook-x",
        k8s_namespace="bioaf-notebooks",
        provider_metadata={
            "pod_name": "bioaf-notebook-x",
            "namespace": "bioaf-notebooks",
            "lifecycle": bound(lifecycle),
        },
    )
    session.add(ns)
    await session.commit()
    return ns


async def _lifecycle(factory, sid) -> dict:
    async with factory() as db:
        row = (await db.execute(select(NotebookSession).where(NotebookSession.id == sid))).scalar_one()
        return (row.provider_metadata or {}).get("lifecycle") or {}


@pytest.mark.asyncio
async def test_a_second_save_while_one_runs_does_nothing_and_the_obligation_is_durable(session, admin_user, db_engine):
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    ns = await _seed(session, admin_user)
    adapter = _SlowAdapter()

    async def first():
        async with factory() as db:
            row = await db.get(NotebookSession, ns.id)
            result = await stop_and_verify(db, row, adapter)
            await db.commit()
            return result

    task = asyncio.create_task(first())
    await asyncio.wait_for(adapter.started.wait(), 5)

    # Visible to every other worker while the save runs.
    during = await _lifecycle(factory, ns.id)
    assert during["cleanup"]["save_outputs"] is True
    assert during["save_claim"]["token"]

    async with factory() as db:
        row = await db.get(NotebookSession, ns.id)
        try:
            second = await asyncio.wait_for(stop_and_verify(db, row, adapter), 5)
        finally:
            adapter.finish.set()
        await db.commit()
    assert adapter.calls == 1
    assert second.provider_details == {}

    await asyncio.wait_for(task, 5)
    after = await _lifecycle(factory, ns.id)
    assert after.get("save_claim") is None


@pytest.mark.asyncio
async def test_an_expired_claim_does_not_block_a_retry(session, admin_user, db_engine):
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    stale = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    ns = await _seed(session, admin_user, save_claim={"token": "dead-worker", "at": stale})
    adapter = _SlowAdapter()
    adapter.finish.set()
    async with factory() as db:
        row = await db.get(NotebookSession, ns.id)
        await stop_and_verify(db, row, adapter)
        await db.commit()
    assert adapter.calls == 1


@pytest.mark.asyncio
async def test_stop_during_a_manual_sync_leaves_the_save_owed_and_cleanup_saves_it(
    session, admin_user, db_engine, monkeypatch
):
    """Third review: a manual sync holds the claim (it owes nothing); Stop's save must stay owed."""
    from app.services import notebook_lifecycle

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    now = datetime.now(timezone.utc).isoformat()
    ns = await _seed(session, admin_user, save_claim={"token": "manual-sync", "at": now, "obligation": False})
    adapter = _SlowAdapter()
    adapter.finish.set()

    async with factory() as db:
        row = await db.get(NotebookSession, ns.id)  # running: the Stop records its intent and owed save
        stopped = await stop_and_verify(db, row, adapter)
        await db.commit()
    assert adapter.calls == 0  # never while the manual sync runs
    assert stopped.provider_details == {}
    owed = await _lifecycle(factory, ns.id)
    assert owed["cleanup"]["save_outputs"] is True
    assert owed["cleanup"]["state"] == "pending"
    assert owed["save_claim"]["token"] == "manual-sync"  # the manual sync's claim is untouched

    # The manual sync finishes; the periodic pass then saves before it releases.
    async with factory() as db:
        row = await db.get(NotebookSession, ns.id)
        await notebook_lifecycle.release_save_claim(db, row, "manual-sync")
        await db.commit()
    monkeypatch.setattr(notebook_lifecycle, "get_notebook_adapter", lambda: adapter)
    released = []

    async def release(workload):
        released.append(workload)

    adapter.release_session_resources = release
    async with factory() as db:
        row = await db.get(NotebookSession, ns.id)
        await notebook_lifecycle.cleanup_session(db, row, now=datetime.now(timezone.utc))
        await db.commit()
    assert adapter.calls == 1  # the save ran
    assert released == []  # never a bare release


@pytest.mark.asyncio
async def test_a_stop_while_another_worker_holds_the_claim_records_its_intent_and_acts_on_nothing(
    session, admin_user, db_engine
):
    """A Stop while another worker holds the claim records its intent from the current row (stopped, its save
    owed) and acts on nothing; it adds no second obligation (review of 8d8c59b6)."""
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    now = datetime.now(timezone.utc).isoformat()
    ns = await _seed(session, admin_user, save_claim={"token": "stop", "at": now, "obligation": True})
    adapter = _SlowAdapter()
    async with factory() as db:
        row = await db.get(NotebookSession, ns.id)
        await stop_and_verify(db, row, adapter)  # a second Stop: a new request
        await db.commit()
    assert adapter.calls == 0
    cleanup = (await _lifecycle(factory, ns.id))["cleanup"]
    assert cleanup["save_outputs"] is True and "save_again" not in cleanup and cleanup["state"] == "pending"


# -- review of bb8ce971 (finding 7): manual sync acts only on a verified, recorded identity ------------


class _SyncAdapter(_SlowAdapter):
    def __init__(self, found):
        super().__init__()
        self.found = found
        self.synced: list = []

    async def read_owned_identity(self, workload):
        return self.found

    async def sync_session_storage(self, **kwargs):
        self.synced.append(kwargs["workload"])


def _window_open() -> dict:
    """A running session inside its launch window whose Pod UID was never recorded (a lost create reply)."""
    until = (datetime.now(timezone.utc) + timedelta(minutes=30)).isoformat()
    return {"late_launch_until": until}


async def _sync(factory, sid, adapter, monkeypatch):
    from app.api import notebook_sessions

    monkeypatch.setattr(notebook_sessions, "get_notebook_adapter", lambda: adapter)
    async with factory() as db:
        await notebook_sessions._manual_sync(db, await db.get(NotebookSession, sid))
    return await _lifecycle(factory, sid)


@pytest.mark.parametrize("state", ["nothing", "unreadable"])
@pytest.mark.asyncio
async def test_a_manual_sync_without_a_recorded_pod_uid_runs_no_command(
    session, admin_user, db_engine, monkeypatch, state
):
    from app.adapters.models import OwnedIdentity
    from tests.support.notebook_identity import INSTANCE

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    ns = await _seed(session, admin_user, **_window_open())
    lifecycle = await _lifecycle(factory, ns.id)
    lifecycle.pop("pod_uid", None)
    ns.provider_metadata = {**ns.provider_metadata, "lifecycle": {k: v for k, v in lifecycle.items() if k != "pod_uid"}}
    await session.commit()
    adapter = _SyncAdapter(OwnedIdentity(state=state, cluster_instance=INSTANCE))
    after = await _sync(factory, ns.id, adapter, monkeypatch)
    assert adapter.synced == []
    assert after["manual_sync"]["state"] == "not_attempted"
    assert "pod_uid" not in after


@pytest.mark.asyncio
async def test_a_manual_sync_inside_the_window_adopts_durably_then_syncs_that_pod(
    session, admin_user, db_engine, monkeypatch
):
    from app.adapters.models import OwnedIdentity
    from tests.support.notebook_identity import INSTANCE

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    ns = await _seed(session, admin_user, **_window_open())
    lifecycle = await _lifecycle(factory, ns.id)
    ns.provider_metadata = {**ns.provider_metadata, "lifecycle": {k: v for k, v in lifecycle.items() if k != "pod_uid"}}
    await session.commit()
    found = OwnedIdentity(state="bound", cluster_instance=INSTANCE, pod_name="bioaf-notebook-x", pod_uid="late-uid")
    adapter = _SyncAdapter(found)
    after = await _sync(factory, ns.id, adapter, monkeypatch)
    [workload] = adapter.synced
    assert workload.strict is True and workload.pod_uid == "late-uid"
    assert after["pod_uid"] == "late-uid" and after["manual_sync"]["state"] == "saved"


@pytest.mark.asyncio
async def test_the_adapter_refuses_a_manual_sync_without_a_strict_recorded_identity(mode_adapter_factory):
    from unittest.mock import MagicMock

    from app.adapters.notebooks.kubernetes import KubernetesNotebookProvider, notebook_workload
    from app.settings_contract import ComputeMode

    provider = mode_adapter_factory(KubernetesNotebookProvider, mode=ComputeMode.KUBERNETES)
    provider._api_client = MagicMock()
    workload = notebook_workload(5, 7, "jupyter").model_copy(update={"cluster_instance": "i", "strict": False})
    provider._client_on = MagicMock(side_effect=AssertionError("no client is acquired"))
    with pytest.raises(RuntimeError):
        await provider.sync_session_storage(5, pod_name="p", gcs_prefix="gs://b/h/", workload=workload)
    with pytest.raises(RuntimeError):
        await provider.sync_session_storage(
            5, pod_name="p", gcs_prefix="gs://b/h/", workload=workload.model_copy(update={"strict": True})
        )


# -- review of 4aefd563 (finding 7): a manual sync records its outcome only under its own claim -----------


@pytest.mark.parametrize("loss", ["expired", "taken over"])
@pytest.mark.asyncio
async def test_a_manual_sync_that_lost_its_claim_records_no_success(session, admin_user, db_engine, monkeypatch, loss):
    from app.adapters.models import OwnedIdentity
    from tests.support.notebook_identity import INSTANCE

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    ns = await _seed(session, admin_user)

    class _Losing(_SyncAdapter):
        async def sync_session_storage(self, **kwargs):
            await super().sync_session_storage(**kwargs)
            async with factory() as db:
                row = await db.get(NotebookSession, ns.id)
                assert row is not None and row.provider_metadata is not None
                lifecycle = dict(row.provider_metadata["lifecycle"])
                stale = (datetime.now(timezone.utc) - timedelta(minutes=46)).isoformat()
                claim = dict(lifecycle["save_claim"])
                claim.update(at=stale) if loss == "expired" else claim.update(token="another-worker")
                lifecycle["save_claim"] = claim
                row.provider_metadata = {**row.provider_metadata, "lifecycle": lifecycle}
                await db.commit()

    adapter = _Losing(OwnedIdentity(state="bound", cluster_instance=INSTANCE))
    after = await _sync(factory, ns.id, adapter, monkeypatch)
    assert len(adapter.synced) == 1
    assert (after.get("manual_sync") or {}).get("state") != "saved"


# -- review of 8d8c59b6 (finding 3): a manual sync claims only a running session on its recorded identity ---


@pytest.mark.parametrize("change", ["stopped", "cluster replaced"])
@pytest.mark.asyncio
async def test_a_manual_sync_read_before_a_change_runs_nothing(session, admin_user, db_engine, monkeypatch, change):
    from app.adapters.models import OwnedIdentity
    from app.api import notebook_sessions
    from tests.support.notebook_identity import INSTANCE

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    ns = await _seed(session, admin_user)
    adapter = _SyncAdapter(OwnedIdentity(state="bound", cluster_instance=INSTANCE))
    monkeypatch.setattr(notebook_sessions, "get_notebook_adapter", lambda: adapter)
    async with factory() as db:
        stale = await db.get(NotebookSession, ns.id)  # read while running
        async with factory() as other:
            row = await other.get(NotebookSession, ns.id)
            assert row is not None and row.provider_metadata is not None
            if change == "stopped":
                row.status = "stopped"
            else:
                row.provider_metadata = {
                    **row.provider_metadata,
                    "lifecycle": {**row.provider_metadata["lifecycle"], "cluster_instance": "a-replacement"},
                }
            await other.commit()
        await notebook_sessions._manual_sync(db, stale)
    assert adapter.synced == []
    assert ((await _lifecycle(factory, ns.id)).get("manual_sync") or {}).get("state") != "saved"
