"""Headless executions keep their results and never leave a Pod behind (step 10, stage 4).

The validation driver stays the caller and ``NotebookExecutionService`` the owner. The session and
the caller's link are committed before the launch, so a restart or a lost launch reply cannot start a
duplicate. Termination addresses the numeric session ID (the storage prefix registration and the move
use), never the Pod name. A headless run never writes the user's interactive home. Every terminal
path, success or failure, saves what it can and releases the Pod (sidecar included) after verifying it
is this run's; a save that fails keeps the Pod and a retry record that the periodic pass settles.
Unknown, pending and running states are bounded. The shell's exit masking is unchanged (known defect).
"""

from __future__ import annotations

import asyncio
import json
import os
import stat
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from tests.support.notebook_identity import recorded
from app.adapters.models import ServiceState, SessionInfo, SessionStatus, StoredObject, TerminationResult
from app.models.file import File
from app.models.notebook_session import ComputeSession
from app.services import notebook_execution_service as nes
from app.services.notebook_execution_service import NotebookExecutionService
from tests.test_notebook_execution import _patch_common, _template


def _adapter(*, launch=None, status=ServiceState.RUNNING, terminate=None, launch_error=None):
    a = MagicMock()
    if launch_error:
        a.launch_session = AsyncMock(side_effect=launch_error)
    else:
        a.launch_session = AsyncMock(
            return_value=launch
            or SessionInfo(
                session_id="s",
                status=ServiceState.RUNNING,
                pod_name="bioaf-notebook-x",
                namespace="bioaf-notebooks",
            )
        )
    a.get_session_status = AsyncMock(return_value=SessionStatus(session_id="s", status=status))
    a.terminate_session = AsyncMock(return_value=terminate or TerminationResult(saved=True))
    return a


async def _launch(session, admin_user, monkeypatch, adapter, **kwargs):
    _patch_common(monkeypatch)
    tmpl = await _template(session, admin_user.organization_id)
    with patch.object(nes, "get_notebook_adapter", return_value=adapter):
        return await NotebookExecutionService.execute_template(
            session,
            org_id=admin_user.organization_id,
            user_id=admin_user.id,
            template_id=tmpl.id,
            parameters={},
            **kwargs,
        )


def _managed(adapter, cs, *, uid="pod-uid-1", instance="instance-a"):
    """``adapter`` as a managed cluster backend whose read of the run's names finds its own Pod (``uid``)."""
    from app.adapters.models import OwnedIdentity

    adapter.manages_workloads = True
    adapter.workload_cluster_instance = AsyncMock(return_value=instance)
    # A managed backend's status read proves the Pod is the run's (as the real adapter's ``pod_state``): without it
    # the startup decision reads the observation as unverifiable.
    status = getattr(adapter.get_session_status, "return_value", None)
    if isinstance(status, SessionStatus):
        if status.pod_state is None:
            adapter.get_session_status.return_value = status.model_copy(update={"pod_state": "owned"})
    else:
        # A bare mock: its run's own Pod, running.
        adapter.get_session_status = AsyncMock(
            return_value=SessionStatus(session_id=str(cs.id), status=ServiceState.RUNNING, pod_state="owned")
        )
    adapter.read_owned_identity = AsyncMock(
        return_value=OwnedIdentity(
            state="bound", cluster_instance=instance, pod_name=f"bioaf-notebook-{cs.id}", pod_uid=uid
        )
    )
    return adapter


async def _poll(session, cs, adapter):
    with patch.object(nes, "get_notebook_adapter", return_value=adapter):
        return await NotebookExecutionService.poll_execution(session, cs)


@pytest.mark.asyncio
async def test_finalizing_addresses_the_numeric_session_not_the_pod(session, admin_user, monkeypatch):
    """Reproduction 3: finalizing session 55 passed ``bioaf-notebook-55`` to termination."""
    adapter = _adapter(status=ServiceState.STOPPED)
    cs = await _launch(session, admin_user, monkeypatch, adapter)
    cs = await _poll(session, cs, adapter)
    assert cs.status == "completed"
    call = adapter.terminate_session.await_args
    assert call.args[0] == str(cs.id)
    assert call.kwargs["session_type"] == "headless"
    assert call.kwargs["user_id"] == cs.user_id
    assert call.kwargs["ran"] is True
    assert call.kwargs["gcs_home_prefix"] == ""  # a background run never writes the interactive home


@pytest.mark.asyncio
async def test_a_failed_execution_saves_and_releases_but_registers_nothing(session, admin_user, monkeypatch):
    out = StoredObject(filename="partial.csv", storage_uri="gs://w/sessions/1/outputs/partial.csv", size_bytes=1)
    adapter = _adapter(status=ServiceState.ERROR, terminate=TerminationResult(output_files=[out], saved=True))
    cs = await _launch(session, admin_user, monkeypatch, adapter)
    with patch("app.services.session_output_service.SessionOutputService.register_outputs", AsyncMock()) as register:
        cs = await _poll(session, cs, adapter)
    assert cs.status == "failed"
    adapter.terminate_session.assert_awaited()
    assert adapter.terminate_session.await_args.kwargs["ran"] is True
    register.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_session_and_caller_link_are_committed_before_the_launch(session, admin_user, monkeypatch, db_engine):
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    seen = {}

    async def launch(spec):
        async with factory() as other:
            row = await other.get(ComputeSession, spec["session_id"])
            seen["row"] = row is not None
            seen["lifecycle"] = ((row.provider_metadata or {}).get("lifecycle") or {}) if row else {}
            seen["link"] = linked.get("id")
        return SessionInfo(session_id="s", status=ServiceState.RUNNING, pod_name="bioaf-notebook-x")

    linked: dict = {}

    async def link(cs):
        linked["id"] = cs.id

    adapter = _adapter()
    adapter.launch_session = AsyncMock(side_effect=launch)
    cs = await _launch(session, admin_user, monkeypatch, adapter, on_reserved=link)
    assert seen["row"] is True
    assert seen["lifecycle"].get("launch") == "pending"
    assert seen["link"] == cs.id


@pytest.mark.asyncio
async def test_a_launch_that_raises_releases_what_it_may_have_created(session, admin_user, monkeypatch):
    """Sixth review: never a terminate here (a lost reply may hide an executed Pod). A confirmed absence
    fails the run; the existing-Pod and unreadable cases are covered through the real adapter below."""
    adapter = _adapter(launch_error=TimeoutError("launch reply lost"))
    cs = await _launch(session, admin_user, monkeypatch, adapter)
    assert cs.status == "failed"  # at once, with the launch reason (as on GCP; seventh review)
    adapter.terminate_session.assert_not_awaited()
    assert nes._lifecycle(cs)["cleanup"]["state"] == "pending"
    assert nes._lifecycle(cs)["late_launch_until"]  # watched for a late Pod
    assert NotebookExecutionService.failed_to_launch(cs)


@pytest.mark.asyncio
async def test_a_launch_outcome_never_recorded_fails_after_the_startup_deadline(session, admin_user, monkeypatch):
    adapter = _adapter()
    cs = await _launch(session, admin_user, monkeypatch, adapter)
    cs.status = "pending"
    cs.compute_job_ref = None
    cs.started_at = datetime.now(timezone.utc) - timedelta(hours=1)
    await session.flush()
    # The run's Pod is confirmed absent (fifth review: a Pod that exists is adopted, not failed).
    adapter.get_session_status = AsyncMock(
        return_value=SessionStatus(session_id="s", status=ServiceState.UNKNOWN, pod_state="absent")
    )
    cs = await _poll(session, cs, adapter)
    assert cs.status == "failed"
    assert "did not start" in cs.failure_message
    # No Pod, so nothing is saved; what the launch may have created (its key Secret) is released through the
    # shared release (review of 3d73e336, finding 3; supersedes the sixth review's "nothing to release").
    assert [c.kwargs["ran"] for c in adapter.terminate_session.await_args_list] == [False]


@pytest.mark.asyncio
async def test_an_unknown_state_is_bounded(session, admin_user, monkeypatch):
    adapter = _adapter(status=ServiceState.UNKNOWN)
    cs = await _launch(session, admin_user, monkeypatch, adapter)
    cs.started_at = datetime.now(timezone.utc) - nes.HEADLESS_RUN_DEADLINE - timedelta(minutes=1)
    await session.flush()
    cs = await _poll(session, cs, adapter)
    assert cs.status == "failed"
    assert adapter.terminate_session.await_args.kwargs["ran"] is True


@pytest.mark.asyncio
async def test_a_running_execution_within_its_deadline_keeps_running(session, admin_user, monkeypatch):
    adapter = _adapter(status=ServiceState.RUNNING)
    cs = await _launch(session, admin_user, monkeypatch, adapter)
    cs = await _poll(session, cs, adapter)
    assert cs.status == "running"
    adapter.terminate_session.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_save_that_fails_keeps_the_pod_and_is_retried_by_the_periodic_pass(
    session, admin_user, monkeypatch, db_engine
):
    adapter = _adapter(status=ServiceState.STOPPED, terminate=TerminationResult(save_failed=True))
    cs = await _launch(session, admin_user, monkeypatch, adapter)
    cs = await _poll(session, cs, adapter)
    assert cs.status == "running"  # not completed: the results are not saved yet
    await session.commit()

    # The driver may stop polling (it degraded, or restarted); the periodic pass settles the run from
    # exactly the state the application committed.
    healthy = _adapter(
        status=ServiceState.STOPPED,
        terminate=TerminationResult(saved=True, release={"pod": {"state": "absent"}, "service": {"state": "absent"}}),
    )
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    with patch.object(nes, "get_notebook_adapter", return_value=healthy):
        settled = await NotebookExecutionService.reconcile_pending(factory)
    assert settled == 1
    async with factory() as db:
        row = await db.get(ComputeSession, cs.id)
        assert row.status == "completed"
        assert (row.provider_metadata or {})["lifecycle"]["cleanup"]["state"] == "complete"


@pytest.mark.asyncio
async def test_a_blocked_release_is_not_counted_as_saved(session, admin_user, monkeypatch):
    """No ``saved`` (a foreign or unreadable Pod): never completed, the save stays owed."""
    blocked = {"release": {"pod": {"state": "blocked"}, "service": {"state": "absent"}}}
    adapter = _adapter(status=ServiceState.STOPPED, terminate=TerminationResult(provider_details=blocked))
    cs = await _launch(session, admin_user, monkeypatch, adapter)
    cs = await _poll(session, cs, adapter)
    assert cs.status == "running"
    assert (cs.provider_metadata or {})["lifecycle"]["cleanup"] == {
        **(cs.provider_metadata or {})["lifecycle"]["cleanup"],
        "state": "pending",
        "save_outputs": True,
    }


# -- adapter ---------------------------------------------------------------------------------------


@pytest.fixture
def k8s(mode_adapter_factory):
    import time

    from app.adapters.notebooks.kubernetes import KubernetesNotebookProvider
    from app.settings_contract import ComputeMode

    provider = mode_adapter_factory(KubernetesNotebookProvider, mode=ComputeMode.KUBERNETES)
    provider._api_client = MagicMock()
    provider._client_created_at = time.monotonic()
    return provider


async def _terminate_headless(k8s, core, **kwargs):
    from app.adapters.notebooks.kubernetes import EXIT_MARKER, notebook_workload
    from tests.support.notebook_identity import INSTANCE
    from tests.test_notebook_terminate_safety import _storage

    _on_instance(k8s, INSTANCE)
    recorded_instance = kwargs.get("cluster_instance", INSTANCE)

    k8s._get_k8s_core_client = lambda: core
    execs = []

    def stream(fn, **kw):
        execs.append(" ".join(kw.get("command") or []))
        return f"ok\n{EXIT_MARKER}0\n"

    with (
        patch("app.adapters.registry.get_storage_adapter", return_value=_storage()),
        patch("kubernetes.stream.stream", side_effect=stream),
    ):
        result = await k8s.terminate_session(
            "55",
            pod_name="bioaf-notebook-55",
            namespace="bioaf-notebooks",
            gcs_home_prefix="s3://bioaf-working/notebooks/7/",
            working_bucket="bioaf-working",
            session_type="headless",
            user_id=7,
            ran=True,
            **(
                {
                    "workload": recorded(notebook_workload(55, 7, "headless"), service_uid=None).model_copy(
                        update={"cluster_instance": recorded_instance}
                    )
                }
                | kwargs
            ),
        )
    return result, execs


@pytest.mark.asyncio
async def test_headless_termination_never_writes_the_interactive_home(k8s):
    from tests.support.notebook_k8s_fakes import FakeCore, notebook_pod

    core = FakeCore(pods=[notebook_pod(55, 7, "headless")])
    core.delete_is_immediate = True
    result, execs = await _terminate_headless(k8s, core)
    assert not any("notebooks/7/" in c for c in execs)
    assert any("sessions/55/outputs/" in c for c in execs)
    assert result.save_outcome == "confirmed"
    assert "bioaf-notebook-55" not in core.pods  # the Pod, and its sleeping sidecar, are released


@pytest.mark.asyncio
async def test_headless_termination_never_deletes_another_runs_pod(k8s):
    from tests.support.notebook_k8s_fakes import FakeCore, notebook_pod

    core = FakeCore(pods=[notebook_pod(55, user_id=8, session_type="headless")])
    core.delete_is_immediate = True
    _, execs = await _terminate_headless(k8s, core)
    assert execs == []
    assert "bioaf-notebook-55" in core.pods


def test_the_shell_still_masks_a_failed_cell(k8s, tmp_path):
    """Known defect, kept in step 10 (owner direction): ``|| true`` masks the whole nbconvert chain, so
    a failing notebook's container exits 0. Removing it would change completed/failed outcomes on GCP.
    The driver's required-result check still catches a run that wrote no output."""
    from app.adapters.storage.s3 import S3StorageProvider

    with patch("app.adapters.registry.get_storage_adapter", return_value=S3StorageProvider.__new__(S3StorageProvider)):
        manifest = k8s._build_pod_manifest(
            {"session_type": "headless", "session_id": 55, "user_id": 7, "notebook_json": {"cells": []}}
        )
    [notebook] = [c for c in manifest["spec"]["containers"] if c["name"] == "notebook"]
    script = (
        notebook["command"][2]
        .replace("/outputs", str(tmp_path / "outputs"))
        .replace("/tmp/exec", str(tmp_path / "exec"))
    )
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    jupyter = bin_dir / "jupyter"
    jupyter.write_text("#!/bin/sh\nexit 17\n")
    jupyter.chmod(jupyter.stat().st_mode | stat.S_IEXEC)
    done = subprocess.run(
        ["/bin/sh", "-c", script], env={**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"}, capture_output=True
    )
    assert done.returncode == 0
    assert json.loads((tmp_path / "exec" / "input.ipynb").read_text()) == {"cells": []}


@pytest.mark.asyncio
async def test_headless_termination_never_acts_through_another_cluster_instance(k8s):
    from tests.support.notebook_k8s_fakes import FakeCore, notebook_pod

    core = FakeCore(pods=[notebook_pod(55, 7, "headless")])
    result, *_ = await _terminate_headless(k8s, core, cluster_instance="recorded-instance")
    # Reported (never raised) as no verified client: nothing ran and nothing was deleted.
    assert result.save_outcome == "client_unavailable"
    assert "bioaf-notebook-55" in core.pods and core.deletes() == []


@pytest.mark.asyncio
async def test_a_headless_run_whose_caller_never_polls_is_observed_by_the_periodic_pass(
    session, admin_user, monkeypatch, db_engine
):
    """Second review: no cleanup obligation exists yet, and the driver stopped polling."""
    adapter = _adapter(status=ServiceState.RUNNING)
    cs = await _launch(session, admin_user, monkeypatch, adapter)
    await session.commit()
    finished = _adapter(status=ServiceState.STOPPED)
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    with patch.object(nes, "get_notebook_adapter", return_value=finished):
        await NotebookExecutionService.reconcile_pending(factory)
    finished.get_session_status.assert_awaited()
    async with factory() as db:
        assert (await db.get(ComputeSession, cs.id)).status == "completed"


@pytest.mark.asyncio
async def test_headless_results_whose_registration_failed_are_finished_without_the_pod(
    session, admin_user, monkeypatch, db_engine
):
    from app.services.session_output_service import SessionOutputService

    out = StoredObject(
        filename="deg_results.csv", storage_uri="gs://w/sessions/1/outputs/deg_results.csv", size_bytes=3
    )

    async def terminate(session_id, **kwargs):
        files = [{"filename": out.filename, "gcs_uri": out.storage_uri, "size_bytes": 3}]
        await kwargs["before_release"](files)
        release = {"pod": {"state": "absent"}, "service": {"state": "absent"}}
        return TerminationResult(output_files=[out], saved=True, release=release)

    adapter = _adapter(status=ServiceState.STOPPED)
    adapter.terminate_session = AsyncMock(side_effect=terminate)
    cs = await _launch(session, admin_user, monkeypatch, adapter)
    with patch.object(SessionOutputService, "register_outputs", AsyncMock(side_effect=RuntimeError("db hiccup"))):
        cs = await _poll(session, cs, adapter)
    assert cs.status == "running"
    await session.commit()
    adapter.terminate_session.reset_mock()
    cs = await _poll(session, cs, adapter)
    assert cs.status == "completed"
    adapter.terminate_session.assert_not_awaited()  # finished from the record, not the (gone) Pod


# -- third review ---------------------------------------------------------------------------------


class _Crash(BaseException):
    """The worker process dies: nothing after this point runs, and its open transaction is lost."""


def _saving_terminate(out, *, after=None):
    async def terminate(session_id, **kwargs):
        files = [{"filename": out.filename, "gcs_uri": out.storage_uri, "size_bytes": 3}]
        await kwargs["before_release"](files)
        if after is not None:
            raise after
        release = {"pod": {"state": "absent"}, "service": {"state": "absent"}}
        return TerminationResult(output_files=[out], saved=True, release=release)

    return terminate


_OUT = StoredObject(filename="deg.csv", storage_uri="gs://w/sessions/1/outputs/deg.csv", size_bytes=3)


@pytest.mark.asyncio
async def test_a_crash_after_the_inventory_is_recorded_still_releases_the_pod(session, admin_user, monkeypatch):
    """Third review: recovery finished the results from the record but never released the live Pod."""
    adapter = _adapter(status=ServiceState.STOPPED)
    adapter.terminate_session = AsyncMock(side_effect=_saving_terminate(_OUT, after=_Crash()))
    cs = await _launch(session, admin_user, monkeypatch, adapter)
    await session.commit()
    with pytest.raises(_Crash):
        await _poll(session, cs, adapter)
    await session.rollback()
    await session.refresh(cs)
    assert cs.status == "running" and nes._lifecycle(cs).get("outputs_pending")

    recovery = _adapter(
        status=ServiceState.STOPPED,
        terminate=TerminationResult(release={"pod": {"state": "absent"}, "service": {"state": "absent"}}),
    )
    cs = await _poll(session, cs, recovery)
    assert cs.status == "completed"
    recovery.terminate_session.assert_awaited_once()
    assert recovery.terminate_session.await_args.kwargs["ran"] is False  # released, never saved again
    assert nes._lifecycle(cs)["cleanup"]["state"] == "complete"


@pytest.mark.asyncio
async def test_a_lost_release_reply_after_a_confirmed_headless_save_owes_only_the_release(
    session, admin_user, monkeypatch
):
    adapter = _adapter(status=ServiceState.STOPPED)
    adapter.terminate_session = AsyncMock(side_effect=_saving_terminate(_OUT, after=TimeoutError("reply lost")))
    cs = await _launch(session, admin_user, monkeypatch, adapter)
    cs = await _poll(session, cs, adapter)
    cleanup = nes._lifecycle(cs)["cleanup"]
    assert cleanup["state"] == "pending" and cleanup["save_outputs"] is False


@pytest.mark.asyncio
async def test_an_idle_headless_run_is_saved_and_released_through_its_own_identity(session, admin_user, monkeypatch):
    """Third review: the idle stop omitted the run's organization, so nothing was saved or released."""
    from app.services.session_monitor import SessionMonitorService

    adapter = _adapter(status=ServiceState.RUNNING)
    cs = await _launch(session, admin_user, monkeypatch, adapter)
    await session.commit()
    adapter.terminate_session = AsyncMock(side_effect=_saving_terminate(_OUT))
    with (
        patch.object(nes, "get_notebook_adapter", return_value=adapter),
        patch("app.adapters.registry.get_notebook_adapter", return_value=adapter),
    ):
        await SessionMonitorService._terminate_idle_session(session, cs)
    kwargs = adapter.terminate_session.await_args.kwargs
    assert kwargs["session_type"] == "headless"
    assert kwargs["organization_id"] == admin_user.organization_id
    assert kwargs["ran"] is True
    assert cs.status == "stopped"
    assert nes._lifecycle(cs)["cleanup"]["state"] == "complete"


@pytest.mark.asyncio
async def test_headless_reconciliation_rotates_through_every_unfinished_run(
    session, admin_user, monkeypatch, db_engine
):
    """Third review: each pass picked the same lowest ids, so later runs were never observed."""
    adapter = _adapter(status=ServiceState.RUNNING)
    ids = []
    for _ in range(3):
        cs = await _launch(session, admin_user, monkeypatch, adapter)
        await session.commit()
        ids.append(cs.id)
    observed: list[str] = []
    watcher = _adapter(status=ServiceState.RUNNING)

    async def status(ref, **kwargs):
        observed.append(ref)
        return SessionStatus(session_id="s", status=ServiceState.RUNNING)

    watcher.get_session_status = AsyncMock(side_effect=status)
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    seen_ids = []
    with patch.object(nes, "get_notebook_adapter", return_value=watcher):
        for _ in range(3):
            before = len(observed)
            await NotebookExecutionService.reconcile_pending(factory, limit=1)
            assert len(observed) == before + 1
            async with factory() as db:
                rows = [await db.get(ComputeSession, i) for i in ids]
                seen_ids = [r.id for r in rows if nes._lifecycle(r).get("observed_at")]
    assert sorted(seen_ids) == sorted(ids)


# -- fourth review --------------------------------------------------------------------------------


@pytest.mark.parametrize("recorded", ["new-instance", None], ids=["instance recorded", "none recorded"])
@pytest.mark.asyncio
async def test_a_client_refresh_never_splits_the_ownership_check_from_the_delete(k8s, recorded):
    """Fourth review: ownership read through the pre-refresh client (no Pod there), delete through the new one."""
    from tests.support.notebook_k8s_fakes import FakeCore, notebook_pod

    old_core = FakeCore()  # the cluster the cached client targeted before the refresh: no such Pod
    new_core = FakeCore(pods=[notebook_pod(55, 7, "headless")])
    new_core.delete_is_immediate = True
    current = {"core": old_core, "instance": "old-instance"}

    async def refresh():
        current.update(core=new_core, instance="new-instance")

    k8s._get_api_client_async = refresh
    k8s._gke.client_instance = lambda: current["instance"]
    from app.adapters.notebooks.kubernetes import EXIT_MARKER
    from tests.test_notebook_terminate_safety import _storage

    k8s._get_k8s_core_client = lambda: current["core"]
    execs = []

    def stream(fn, **kw):
        execs.append(" ".join(kw.get("command") or []))
        return f"ok\n{EXIT_MARKER}0\n"

    with (
        patch("app.adapters.registry.get_storage_adapter", return_value=_storage()),
        patch("kubernetes.stream.stream", side_effect=stream),
    ):
        try:
            await k8s.terminate_session(
                "55",
                pod_name="bioaf-notebook-55",
                namespace="bioaf-notebooks",
                working_bucket="bioaf-working",
                session_type="headless",
                user_id=7,
                ran=True,
                cluster_instance=recorded,
            )
        except Exception:
            pass
    if "bioaf-notebook-55" not in new_core.pods:
        assert execs, "the run's Pod was deleted without a single save command"


async def _crash_in_terminate(session, cs, adapter, ending):
    """Run ``ending`` with a terminate that records the saved files and then the worker dies."""
    adapter.terminate_session = AsyncMock(side_effect=_saving_terminate(_OUT, after=_Crash()))
    with patch.object(nes, "get_notebook_adapter", return_value=adapter):
        with pytest.raises(_Crash):
            await ending(session, cs)
    await session.rollback()


@pytest.mark.parametrize("ending", ["failed", "idle stop"])
@pytest.mark.asyncio
async def test_a_crash_before_releasing_a_failed_or_idle_stopped_run_still_releases_it(
    session, admin_user, monkeypatch, db_engine, ending
):
    """Fourth review: three passes made no release attempt for these endings."""
    adapter = _adapter(status=ServiceState.RUNNING)
    cs = await _launch(session, admin_user, monkeypatch, adapter)
    await session.commit()
    sid = cs.id
    if ending == "failed":

        async def end(db, run):
            await NotebookExecutionService._fail(db, run, "boom", ran=True)
    else:

        async def end(db, run):
            await NotebookExecutionService.stop_idle(db, run)

    await _crash_in_terminate(session, cs, adapter, end)
    released = _adapter(
        terminate=TerminationResult(release={"pod": {"state": "absent"}, "service": {"state": "absent"}})
    )
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    with patch.object(nes, "get_notebook_adapter", return_value=released):
        for _ in range(3):
            await NotebookExecutionService.reconcile_pending(factory)
    released.terminate_session.assert_awaited()
    assert released.terminate_session.await_args.kwargs["ran"] is False  # released, never saved again
    async with factory() as db:
        row = await db.get(ComputeSession, sid)
        assert nes._lifecycle(row)["cleanup"]["state"] == "complete"


@pytest.mark.asyncio
async def test_a_failed_run_never_registers_its_partial_results(session, admin_user, monkeypatch, db_engine):
    """Fourth review: the periodic pass registered a failed run's files (contract: saved, never registered)."""
    from sqlalchemy import select

    from app.models.file import File

    adapter = _adapter(status=ServiceState.RUNNING)
    cs = await _launch(session, admin_user, monkeypatch, adapter)
    await session.commit()
    adapter.terminate_session = AsyncMock(side_effect=_saving_terminate(_OUT))
    with patch.object(nes, "get_notebook_adapter", return_value=adapter):
        await NotebookExecutionService._fail(session, cs, "boom", ran=True)
        await session.commit()
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    with patch.object(nes, "get_notebook_adapter", return_value=adapter):
        await NotebookExecutionService.reconcile_pending(factory)
    async with factory() as db:
        files = (await db.execute(select(File.id).where(File.source_notebook_session_id == cs.id))).all()
    assert files == []


@pytest.mark.asyncio
async def test_a_locked_run_never_blocks_reconciliation_of_the_others(session, admin_user, monkeypatch, db_engine):
    """Fourth review: the bulk observation stamp waited on a row another worker held."""
    import asyncio

    from sqlalchemy import select

    adapter = _adapter(status=ServiceState.RUNNING)
    first = await _launch(session, admin_user, monkeypatch, adapter)
    await session.commit()
    second = await _launch(session, admin_user, monkeypatch, adapter)
    await session.commit()
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory() as holder:
        await holder.execute(select(ComputeSession.id).where(ComputeSession.id == first.id).with_for_update())
        watcher = _adapter(status=ServiceState.RUNNING)
        with patch.object(nes, "get_notebook_adapter", return_value=watcher):
            await asyncio.wait_for(NotebookExecutionService.reconcile_pending(factory), 10)
        await holder.rollback()
    async with factory() as db:
        assert nes._lifecycle(await db.get(ComputeSession, second.id)).get("observed_at")


# -- fifth review ---------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_replacement_pod_never_decides_a_headless_runs_status(k8s):
    """Fifth review: a Pod with another UID under the run's name marked the run failed."""
    from app.adapters.notebooks.kubernetes import notebook_workload
    from tests.support.notebook_k8s_fakes import FakeCore, notebook_pod

    core = FakeCore(pods=[notebook_pod(55, 7, "headless", uid="replacement-uid", notebook="terminated")])
    k8s._get_k8s_core_client = lambda: core
    workload = notebook_workload(55, 7, "headless").model_copy(update={"pod_uid": "original-uid"})
    status = await k8s.get_session_status(
        "55", pod_name="bioaf-notebook-55", namespace="bioaf-notebooks", session_type="headless", workload=workload
    )
    assert status.status == ServiceState.UNKNOWN
    assert status.provider_details.get("pod_state") == "foreign"


@pytest.mark.asyncio
async def test_an_absent_headless_pod_is_reported_absent(k8s):
    from tests.support.notebook_k8s_fakes import FakeCore

    k8s._get_k8s_core_client = lambda: FakeCore()
    status = await k8s.get_session_status("55", pod_name="bioaf-notebook-55", session_type="headless")
    assert status.status == ServiceState.UNKNOWN
    assert status.provider_details.get("pod_state") == "absent"


@pytest.mark.asyncio
async def test_the_poll_passes_the_runs_identity_to_the_status_read(session, admin_user, monkeypatch):
    adapter = _adapter(status=ServiceState.RUNNING)
    cs = await _launch(session, admin_user, monkeypatch, adapter)
    await _poll(session, cs, adapter)
    workload = adapter.get_session_status.await_args.kwargs["workload"]
    assert (workload.session_id, workload.user_id, workload.organization_id, workload.session_type) == (
        cs.id,
        admin_user.id,
        admin_user.organization_id,
        "headless",
    )


@pytest.mark.asyncio
async def test_a_lost_launch_outcome_adopts_the_runs_pod_and_saves_its_results(session, admin_user, monkeypatch):
    """Fifth review: after the start deadline the executed Pod was deleted without a save."""
    adapter = _adapter(status=ServiceState.RUNNING)
    cs = await _launch(session, admin_user, monkeypatch, adapter)
    # The crash: the Pod was created, but the launch outcome was never recorded.
    cs.compute_job_ref = None
    cs.status = "pending"
    cs.started_at = datetime.now(timezone.utc) - timedelta(hours=1)
    cs.provider_metadata = {
        "lifecycle": {
            "launch": "pending",
            "cluster_instance": "instance-a",
            # Every reservation opens its launch window; a lost outcome leaves it open.
            "late_launch_until": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
        }
    }
    await session.commit()
    finished = _adapter(status=ServiceState.STOPPED)
    # As the adapter does: an unnamed headless status read addresses the run's Pod and reports its name
    # and, once verified as the run's, its UID (seventh review: adoption pins it).
    finished.get_session_status = AsyncMock(
        return_value=SessionStatus(
            session_id="s",
            status=ServiceState.STOPPED,
            pod_name=f"bioaf-notebook-{cs.id}",
            pod_uid="pod-uid-1",
            pod_state="owned",
        )
    )
    finished.terminate_session = AsyncMock(side_effect=_saving_terminate(_OUT))
    _managed(finished, cs)
    cs = await _poll(session, cs, finished)
    kwargs = finished.terminate_session.await_args.kwargs
    assert kwargs["ran"] is True and kwargs["pod_uid"] == "pod-uid-1"
    assert cs.compute_job_ref == f"bioaf-notebook-{cs.id}"
    assert cs.status == "completed"


@pytest.mark.asyncio
async def test_a_lost_launch_outcome_with_no_pod_fails_without_a_save(session, admin_user, monkeypatch):
    adapter = _adapter(status=ServiceState.RUNNING)
    cs = await _launch(session, admin_user, monkeypatch, adapter)
    cs.compute_job_ref = None
    cs.status = "pending"
    cs.started_at = datetime.now(timezone.utc) - timedelta(hours=1)
    await session.commit()
    gone = _adapter()
    gone.get_session_status = AsyncMock(
        return_value=SessionStatus(session_id="s", status=ServiceState.UNKNOWN, pod_state="absent")
    )
    cs = await _poll(session, cs, gone)
    assert cs.status == "failed"
    # Confirmed absent: nothing to save; the launch's other resources go through the shared release.
    assert [c.kwargs["ran"] for c in gone.terminate_session.await_args_list] == [False]


@pytest.mark.parametrize("stale", ["idle monitor", "deadline"])
@pytest.mark.asyncio
async def test_a_stale_worker_never_overwrites_a_completed_run(session, admin_user, monkeypatch, db_engine, stale):
    """Fifth review: completed became stopped (idle monitor) or failed (deadline), and was terminated again."""
    from app.services.session_monitor import SessionMonitorService

    adapter = _adapter(status=ServiceState.RUNNING)
    cs = await _launch(session, admin_user, monkeypatch, adapter)
    cs.started_at = datetime.now(timezone.utc) - timedelta(hours=30)
    await session.commit()
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory() as stale_db:
        stale_row = await stale_db.get(ComputeSession, cs.id)  # read while running
        async with factory() as db:  # meanwhile another worker completes the run
            row = await db.get(ComputeSession, cs.id)
            row.status = "completed"
            row.provider_metadata = {**(row.provider_metadata or {}), "lifecycle": {"cleanup": {"state": "complete"}}}
            await db.commit()
        late = _adapter(status=ServiceState.RUNNING)
        with (
            patch.object(nes, "get_notebook_adapter", return_value=late),
            patch("app.adapters.registry.get_notebook_adapter", return_value=late),
        ):
            if stale == "idle monitor":
                await SessionMonitorService._terminate_idle_session(stale_db, stale_row)
            else:
                await NotebookExecutionService.poll_execution(stale_db, stale_row)
            await stale_db.commit()
        late.terminate_session.assert_not_awaited()
    async with factory() as db:
        assert (await db.get(ComputeSession, cs.id)).status == "completed"


# -- sixth review: through the real Kubernetes adapter (only the cluster API and storage are faked) -------


def _executed_pod(session_id, user_id, org_id, *, uid="pod-uid-1", exit_code=0):
    """A headless run's Pod, as the launch labels it, whose notebook container has exited."""
    from tests.support.notebook_k8s_fakes import notebook_pod

    pod = notebook_pod(
        session_id,
        user_id,
        "headless",
        uid=uid,
        notebook="terminated",
        labels={
            "bioaf.io/session": str(session_id),
            "bioaf.io/user": str(user_id),
            "bioaf.io/type": "headless",
            "bioaf.io/organization": str(org_id),
        },
    )
    pod.status.container_statuses[0].state.terminated.exit_code = exit_code
    return pod


def _real(k8s, core):
    """The real adapter against ``core``; returns the exec log (commands, in order, with deletes)."""
    from app.adapters.notebooks.kubernetes import EXIT_MARKER

    k8s._get_k8s_core_client = lambda: core
    log: list[str] = []

    def stream(fn, **kw):
        log.append("exec " + " ".join(kw.get("command") or []))
        return f"ok\n{EXIT_MARKER}0\n"

    original = core.delete_namespaced_pod

    def delete(name, namespace, body=None, **kw):
        log.append(f"delete {name}")
        return original(name, namespace, body, **kw)

    core.delete_namespaced_pod = delete
    return log, stream


async def _poll_real(session, cs, k8s, core):
    from tests.test_notebook_terminate_safety import _storage

    log, stream = _real(k8s, core)
    with (
        patch.object(nes, "get_notebook_adapter", return_value=k8s),
        patch("app.adapters.registry.get_storage_adapter", return_value=_storage()),
        patch("kubernetes.stream.stream", side_effect=stream),
        patch.object(NotebookExecutionService, "_working_bucket", AsyncMock(return_value="bioaf-working")),
    ):
        cs = await NotebookExecutionService.poll_execution(session, cs)
    return cs, log


@pytest.mark.asyncio
async def test_real_adapter_a_lost_launch_outcome_is_adopted_and_saved(session, admin_user, monkeypatch, k8s):
    """Sixth review: without the session type the adapter read /pods/, took the 404 as absence and
    the run's correctly named Pod was then deleted unsaved."""
    from tests.support.notebook_k8s_fakes import FakeCore

    cs = await _launch(session, admin_user, monkeypatch, _adapter())
    cs.compute_job_ref = None
    cs.status = "pending"
    cs.started_at = datetime.now(timezone.utc) - timedelta(hours=1)
    cs.provider_metadata = {
        "lifecycle": {
            "launch": "pending",
            "cluster_instance": "instance-a",
            # Every reservation opens its launch window; a lost outcome leaves it open.
            "late_launch_until": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
        }
    }
    await session.commit()
    core = FakeCore(pods=[_executed_pod(cs.id, admin_user.id, admin_user.organization_id)])
    core.delete_is_immediate = True
    _on_instance(k8s, "instance-a")
    cs, log = await _poll_real(session, cs, k8s, core)
    deletes = [i for i, line in enumerate(log) if line.startswith("delete")]
    execs = [i for i, line in enumerate(log) if line.startswith("exec")]
    assert execs, log
    assert not deletes or min(deletes) > max(execs), log  # saved before anything is deleted
    assert cs.compute_job_ref == f"bioaf-notebook-{cs.id}"
    assert nes._lifecycle(cs)["pod_uid"] == "pod-uid-1"


def _on_instance(k8s, instance):
    """The adapter's client targets ``instance`` (refreshing changes nothing)."""

    async def refresh():
        return None

    k8s._get_api_client_async = refresh
    k8s._gke.client_instance = lambda: instance


async def _reconcile_real(db_engine, k8s, core):
    """One periodic pass through the real adapter; returns the exec/delete log."""
    from tests.test_notebook_terminate_safety import _storage

    log, stream = _real(k8s, core)
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    with (
        patch.object(nes, "get_notebook_adapter", return_value=k8s),
        patch("app.adapters.registry.get_storage_adapter", return_value=_storage()),
        patch("kubernetes.stream.stream", side_effect=stream),
        patch.object(NotebookExecutionService, "_working_bucket", AsyncMock(return_value="bioaf-working")),
    ):
        await NotebookExecutionService.reconcile_pending(factory)
    return log


async def _input_file(session, admin_user):
    f = File(
        organization_id=admin_user.organization_id,
        filename="matrix.h5ad",
        storage_uri="gs://w/matrix.h5ad",
        file_type="h5ad",
    )
    session.add(f)
    await session.commit()
    return f.id


async def _inputs_of(db_engine, sid):
    from sqlalchemy import select

    from app.models.notebook_session_file import NotebookSessionFile

    async with async_sessionmaker(db_engine)() as db:
        return list(
            (
                await db.execute(
                    select(NotebookSessionFile.file_id).where(
                        NotebookSessionFile.session_id == sid, NotebookSessionFile.access_type == "input"
                    )
                )
            )
            .scalars()
            .all()
        )


def _saved_before_deleted(log):
    deletes = [i for i, line in enumerate(log) if line.startswith("delete")]
    execs = [i for i, line in enumerate(log) if line.startswith("exec")]
    return bool(execs) and (not deletes or min(deletes) > max(execs))


@pytest.mark.asyncio
async def test_real_adapter_a_lost_launch_reply_never_deletes_the_run_unsaved(
    session, admin_user, monkeypatch, k8s, db_engine
):
    """Sixth review: the Pod was created, the reply was lost and the first read failed: the exception
    handler terminated with ran=False and deleted an executed Pod with no save. Seventh review: the run
    fails at once with its launch reason (as on GCP), and the Pod is later saved, linked and released."""
    from tests.support.notebook_k8s_fakes import FakeCore

    core = FakeCore(errors={})
    core.delete_is_immediate = True
    _on_instance(k8s, "instance-a")
    name = {}

    async def launch(spec):
        name["pod"] = f"bioaf-notebook-{spec['session_id']}"
        core.pods[name["pod"]] = _executed_pod(spec["session_id"], admin_user.id, admin_user.organization_id)
        core.errors[("read", "pod", name["pod"])] = 503  # the first verification read fails too
        raise TimeoutError("the create was sent; its reply was lost")

    k8s.launch_session = launch
    fid = await _input_file(session, admin_user)
    cs = await _launch(session, admin_user, monkeypatch, k8s, input_file_ids=[fid])
    await session.commit()
    assert cs.status == "failed" and NotebookExecutionService.failed_to_launch(cs)
    assert name["pod"] in core.pods  # never deleted unsaved

    log = await _reconcile_real(db_engine, k8s, core)  # still unreadable: nothing happens
    assert log == [] and name["pod"] in core.pods
    del core.errors[("read", "pod", name["pod"])]
    log = await _reconcile_real(db_engine, k8s, core)
    assert _saved_before_deleted(log), log
    assert await _inputs_of(db_engine, cs.id) == [fid]  # its input provenance (seventh review)


@pytest.mark.asyncio
async def test_real_adapter_a_late_pod_after_a_confirmed_absence_is_still_saved(
    session, admin_user, monkeypatch, k8s, db_engine
):
    """Seventh review: absence right after a lost reply closed cleanup; a Pod created afterward survived."""
    from tests.support.notebook_k8s_fakes import FakeCore

    core = FakeCore()
    core.delete_is_immediate = True
    _on_instance(k8s, "instance-a")

    async def launch(spec):
        raise TimeoutError("the create is still landing")

    k8s.launch_session = launch
    cs = await _launch(session, admin_user, monkeypatch, k8s)
    await session.commit()
    assert await _reconcile_real(db_engine, k8s, core) == []  # absent, inside the start window
    core.pods[f"bioaf-notebook-{cs.id}"] = _executed_pod(cs.id, admin_user.id, admin_user.organization_id)
    log = await _reconcile_real(db_engine, k8s, core)
    assert _saved_before_deleted(log), log
    assert f"bioaf-notebook-{cs.id}" not in core.pods


@pytest.mark.asyncio
async def test_real_adapter_an_adopted_run_never_acts_on_a_replacement_pod(session, admin_user, monkeypatch, k8s):
    """Seventh review: adoption kept the name only; a replacement Pod then received the saves and the delete."""
    from tests.support.notebook_k8s_fakes import FakeCore

    cs = await _launch(session, admin_user, monkeypatch, _adapter())
    cs.compute_job_ref = None
    cs.status = "pending"
    cs.started_at = datetime.now(timezone.utc) - timedelta(hours=1)
    cs.provider_metadata = {
        "lifecycle": {
            "launch": "pending",
            "cluster_instance": "instance-a",
            # Every reservation opens its launch window; a lost outcome leaves it open.
            "late_launch_until": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
        }
    }
    await session.commit()
    running = _executed_pod(cs.id, admin_user.id, admin_user.organization_id, uid="original-uid")
    running.status.container_statuses[0].state.terminated = None
    from kubernetes.client import V1ContainerStateRunning

    running.status.container_statuses[0].state.running = V1ContainerStateRunning()
    core = FakeCore(pods=[running])
    core.delete_is_immediate = True
    _on_instance(k8s, "instance-a")
    cs, log = await _poll_real(session, cs, k8s, core)  # adopted while running
    assert cs.status == "running" and nes._lifecycle(cs)["pod_uid"] == "original-uid"
    await session.commit()
    core.pods[f"bioaf-notebook-{cs.id}"] = _executed_pod(
        cs.id, admin_user.id, admin_user.organization_id, uid="replacement-uid"
    )
    cs, log = await _poll_real(session, cs, k8s, core)
    assert log == [], log
    assert cs.status == "running"
    assert core.pods[f"bioaf-notebook-{cs.id}"].metadata.uid == "replacement-uid"


@pytest.mark.asyncio
async def test_real_adapter_a_status_read_through_another_cluster_decides_nothing(
    session, admin_user, monkeypatch, k8s
):
    """Sixth review: the cached client still targeted the old cluster, whose failed Pod (no recorded
    UID to tell them apart) ended the healthy run on the current cluster."""
    from tests.support.notebook_k8s_fakes import FakeCore

    cs = await _launch(session, admin_user, monkeypatch, _adapter())
    cs.provider_metadata = {**(cs.provider_metadata or {}), "lifecycle": {"cluster_instance": "current"}}
    cs.compute_job_ref = f"bioaf-notebook-{cs.id}"
    await session.commit()
    old_cluster = FakeCore(pods=[_executed_pod(cs.id, admin_user.id, admin_user.organization_id, exit_code=1)])
    k8s._gke.client_instance = lambda: "old"

    async def no_refresh():
        return None

    k8s._get_api_client_async = no_refresh
    cs, log = await _poll_real(session, cs, k8s, old_cluster)
    assert cs.status == "running"
    assert log == []


@pytest.mark.asyncio
async def test_two_overlapping_terminal_reconciliations_keep_the_inventory(session, admin_user, monkeypatch, db_engine):
    """Sixth review: the terminal path decided from a copy read before its lock; a second worker saved
    again, erased the confirmed inventory and recorded the work as lost."""
    adapter = _adapter(status=ServiceState.RUNNING)
    cs = await _launch(session, admin_user, monkeypatch, adapter)
    cs.status = "stopped"
    cs.provider_metadata = {
        **(cs.provider_metadata or {}),
        "lifecycle": {"cleanup": {"state": "pending", "save_outputs": True}},
    }
    await session.commit()
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    gone = _adapter()

    async def terminate(session_id, **kwargs):
        # As the adapter reports it: the Pod is gone, which is a loss only when a save was attempted.
        details = {"saved": True, "release": {"pod": {"state": "absent"}, "service": {"state": "absent"}}}
        if kwargs.get("ran"):
            details["pod_gone_before_save"] = True
        return TerminationResult(provider_details=details)

    gone.terminate_session = AsyncMock(side_effect=terminate)
    # Worker B read the run before worker A settled it; A's save is confirmed and its files recorded.
    import contextlib

    stale_db = factory()
    await stale_db.get(ComputeSession, cs.id)  # B's copy, in B's identity map
    async with factory() as db:
        row = await db.get(ComputeSession, cs.id)
        lifecycle = {
            "cleanup": {"state": "pending", "save_outputs": False},
            "outputs_pending": {"files": [{"filename": "deg.csv", "gcs_uri": "gs://w/x", "size_bytes": 3}]},
        }
        row.provider_metadata = {**(row.provider_metadata or {}), "lifecycle": lifecycle}
        await db.commit()
    calls = {"n": 0}

    def worker_b():
        calls["n"] += 1
        if calls["n"] == 1:
            return factory()  # the selection

        @contextlib.asynccontextmanager
        async def item():
            yield stale_db  # B's item step, holding its stale copy

        return item()

    from app.services.session_output_service import SessionOutputService

    with (
        patch.object(nes, "get_notebook_adapter", return_value=gone),
        patch.object(SessionOutputService, "register_outputs", AsyncMock(return_value=1)),
    ):
        await NotebookExecutionService.reconcile_pending(worker_b)
    await stale_db.close()
    if gone.terminate_session.await_args is not None:
        assert gone.terminate_session.await_args.kwargs["ran"] is False  # never a second save
    async with factory() as db:
        row = await db.get(ComputeSession, cs.id)
        assert "work_lost" not in (nes._lifecycle(row).get("cleanup") or {})


@pytest.mark.asyncio
async def test_an_idle_stop_that_was_skipped_is_never_announced(session, admin_user, monkeypatch, db_engine):
    """Sixth review: the run another worker held was announced as stopped while it kept running."""
    from sqlalchemy import select

    from app.services import session_monitor
    from app.services.session_monitor import SessionMonitorService

    adapter = _adapter(status=ServiceState.RUNNING)
    cs = await _launch(session, admin_user, monkeypatch, adapter)
    await session.commit()
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    announced = MagicMock()
    monkeypatch.setattr(session_monitor, "defer_event", announced)
    async with factory() as holder:
        await holder.execute(select(ComputeSession.id).where(ComputeSession.id == cs.id).with_for_update())
        async with factory() as db:
            row = await db.get(ComputeSession, cs.id)
            with patch.object(nes, "get_notebook_adapter", return_value=adapter):
                await SessionMonitorService._terminate_idle_session(db, row)
            await db.commit()
        await holder.rollback()
    announced.assert_not_called()
    async with factory() as db:
        assert (await db.get(ComputeSession, cs.id)).status == "running"


# -- eighth review --------------------------------------------------------------------------------


async def _unrecorded_without_instance(session, admin_user, monkeypatch, *, hours):
    cs = await _launch(session, admin_user, monkeypatch, _adapter())
    cs.compute_job_ref = None
    cs.status = "pending"
    cs.started_at = datetime.now(timezone.utc) - timedelta(hours=hours)
    cs.provider_metadata = {"lifecycle": {"launch": "pending", "reserved_at": "2026-12-18T00:00:00+00:00"}}
    await session.commit()
    return cs


@pytest.mark.asyncio
async def test_real_adapter_recovery_never_acts_without_the_runs_cluster_identity(
    session, admin_user, monkeypatch, k8s
):
    """Eighth review: with no recorded cluster instance, recovery exec'd into and deleted a namesake Pod."""
    from tests.support.notebook_k8s_fakes import FakeCore

    cs = await _unrecorded_without_instance(session, admin_user, monkeypatch, hours=30)
    namesake = _executed_pod(cs.id, admin_user.id, admin_user.organization_id, uid="namesake")
    namesake.metadata.creation_timestamp = datetime.now(timezone.utc)  # created long after this launch
    core = FakeCore(pods=[namesake])
    core.delete_is_immediate = True
    _on_instance(k8s, "some-other-instance")
    cs, log = await _poll_real(session, cs, k8s, core)
    assert log == [], log
    assert f"bioaf-notebook-{cs.id}" in core.pods
    assert nes._lifecycle(cs)["cleanup"]["state"] == "blocked"


@pytest.mark.asyncio
async def test_real_adapter_absence_without_the_runs_cluster_identity_closes_nothing(
    session, admin_user, monkeypatch, k8s
):
    """Eighth review: absence on the current cluster was taken as final while the Pod ran on another."""
    from tests.support.notebook_k8s_fakes import FakeCore

    cs = await _unrecorded_without_instance(session, admin_user, monkeypatch, hours=1)
    _on_instance(k8s, "some-other-instance")
    cs, log = await _poll_real(session, cs, k8s, FakeCore())
    assert (nes._lifecycle(cs).get("cleanup") or {}).get("state") != "complete"


@pytest.mark.asyncio
async def test_real_adapter_a_launch_without_a_readable_cluster_instance_proceeds_as_before(
    session, admin_user, monkeypatch, k8s
):
    """Ninth review: refusing the launch changed GCP behavior (the study went to ``error``). The launch
    proceeds; the instance its create went through is recorded, and without one the run is bound by
    evidence before anything acts on it."""
    _on_instance(k8s, None)
    launched = AsyncMock(
        return_value=SessionInfo(
            session_id="s",
            status=ServiceState.RUNNING,
            pod_name="bioaf-notebook-x",
            namespace="bioaf-notebooks",
            cluster_instance="c",
        )
    )
    k8s.launch_session = launched
    cs = await _launch(session, admin_user, monkeypatch, k8s)
    launched.assert_awaited_once()
    assert cs.status == "running"
    assert nes._lifecycle(cs)["cluster_instance"] == "c"  # what the create reported


@pytest.mark.asyncio
async def test_real_adapter_a_late_pod_that_never_started_is_never_released_unsaved(
    session, admin_user, monkeypatch, k8s, db_engine
):
    """Eighth review: a late Pod stuck before its notebook ran was retried for impossible saves forever."""
    from tests.support.notebook_k8s_fakes import FakeCore, notebook_pod

    core = FakeCore()
    core.delete_is_immediate = True
    _on_instance(k8s, "instance-a")

    async def launch(spec):
        raise TimeoutError("the create is still landing")

    k8s.launch_session = launch
    cs = await _launch(session, admin_user, monkeypatch, k8s)
    await session.commit()
    core.pods[f"bioaf-notebook-{cs.id}"] = notebook_pod(
        cs.id,
        admin_user.id,
        "headless",
        phase="Pending",
        notebook="waiting",
        labels={
            "bioaf.io/session": str(cs.id),
            "bioaf.io/user": str(admin_user.id),
            "bioaf.io/type": "headless",
            "bioaf.io/organization": str(admin_user.organization_id),
        },
    )
    log = await _reconcile_real(db_engine, k8s, core)
    assert log == [], log  # not started yet: nothing to save, and nothing is deleted (ninth review)
    assert f"bioaf-notebook-{cs.id}" in core.pods
    async with async_sessionmaker(db_engine)() as db:  # still never started at the run deadline
        row = await db.get(ComputeSession, cs.id)
        row.started_at = datetime.now(timezone.utc) - timedelta(hours=25)
        await db.commit()
    # Tenth review: never released unsaved (it could start between the read and the delete). A save is
    # attempted; in a Pod whose notebook never started it cannot run, so the Pod is kept and the attempt
    # counted (bounded, then left for an operator).
    from tests.test_notebook_terminate_safety import _storage

    attempts: list[str] = []

    def no_exec(fn, **kw):
        attempts.append("exec " + " ".join(kw.get("command") or []))
        raise RuntimeError("container not found (the notebook never started)")

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    k8s._get_k8s_core_client = lambda: core
    with (
        patch.object(nes, "get_notebook_adapter", return_value=k8s),
        patch("app.adapters.registry.get_storage_adapter", return_value=_storage()),
        patch("kubernetes.stream.stream", side_effect=no_exec),
        patch.object(NotebookExecutionService, "_working_bucket", AsyncMock(return_value="bioaf-working")),
    ):
        await NotebookExecutionService.reconcile_pending(factory)
    assert f"bioaf-notebook-{cs.id}" in core.pods  # kept: nothing was saved
    async with async_sessionmaker(db_engine)() as db:
        row = await db.get(ComputeSession, cs.id)
        cleanup = nes._lifecycle(row)["cleanup"]
        assert cleanup["state"] == "pending" and cleanup["save_attempts"] == 1


@pytest.mark.asyncio
async def test_a_failed_runs_save_that_keeps_failing_is_left_for_an_operator(
    session, admin_user, monkeypatch, db_engine
):
    adapter = _adapter(terminate=TerminationResult(save_failed=True))
    cs = await _launch(session, admin_user, monkeypatch, _adapter())
    cs.status = "failed"
    cs.provider_metadata = {
        **(cs.provider_metadata or {}),
        "lifecycle": {**nes._lifecycle(cs), "cleanup": {"state": "pending", "save_outputs": True}},
    }
    await session.commit()
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    with patch.object(nes, "get_notebook_adapter", return_value=adapter):
        for _ in range(nes.MAX_SAVE_ATTEMPTS + 2):
            await NotebookExecutionService.reconcile_pending(factory)
    assert adapter.terminate_session.await_count == nes.MAX_SAVE_ATTEMPTS
    async with factory() as db:
        row = await db.get(ComputeSession, cs.id)
        assert nes._lifecycle(row)["cleanup"]["state"] == "blocked"


# -- ninth review ---------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_real_adapter_a_run_from_before_the_upgrade_never_acts_on_a_replacement(
    session, admin_user, monkeypatch, k8s
):
    """Ninth review: a run created by the previous release (no lifecycle) ran three commands in, and
    deleted, a replacement cluster's namesake Pod, then read ``completed``."""
    from tests.support.notebook_k8s_fakes import FakeCore

    cs = await _launch(session, admin_user, monkeypatch, _adapter())
    cs.provider_metadata = {"pod_name": f"bioaf-notebook-{cs.id}", "namespace": "bioaf-notebooks"}
    cs.compute_job_ref = f"bioaf-notebook-{cs.id}"
    cs.started_at = datetime.now(timezone.utc) - timedelta(hours=2)
    await session.commit()
    namesake = _executed_pod(cs.id, admin_user.id, admin_user.organization_id, uid="replacement")
    namesake.metadata.creation_timestamp = datetime.now(timezone.utc)  # the replacement cluster's
    core = FakeCore(pods=[namesake])
    core.delete_is_immediate = True
    _on_instance(k8s, "replacement-cluster")
    cs, log = await _poll_real(session, cs, k8s, core)
    assert log == [], log
    assert f"bioaf-notebook-{cs.id}" in core.pods
    assert cs.status != "completed"


@pytest.mark.asyncio
async def test_real_adapter_a_pre_upgrade_run_is_finished_once_the_upgrade_step_binds_it(
    session, admin_user, monkeypatch, k8s, db_engine
):
    """Tenth review and the owner's decision: a run from before identities were recorded is not acted on
    until the upgrade identity step records its cluster instance and Pod UID; then it is saved."""
    from app.services.notebook_lifecycle import bind_records_at_upgrade
    from tests.support.notebook_k8s_fakes import FakeCore

    cs = await _launch(session, admin_user, monkeypatch, _adapter())
    cs.provider_metadata = {"pod_name": f"bioaf-notebook-{cs.id}", "namespace": "bioaf-notebooks"}
    cs.compute_job_ref = f"bioaf-notebook-{cs.id}"
    cs.started_at = datetime.now(timezone.utc) - timedelta(hours=2)
    await session.commit()
    core = FakeCore(pods=[_executed_pod(cs.id, admin_user.id, admin_user.organization_id, uid="own")])
    core.delete_is_immediate = True
    _on_instance(k8s, "instance-a")
    cs, log = await _poll_real(session, cs, k8s, core)
    assert log == [] and cs.status == "running"  # not acted on before the step
    await session.commit()
    k8s._get_k8s_core_client = lambda: core
    async with async_sessionmaker(db_engine, expire_on_commit=False)() as db:
        [finding] = await bind_records_at_upgrade(db, k8s, apply=True)
    assert finding.state == "bound"
    await session.refresh(cs)
    assert (nes._lifecycle(cs)["cluster_instance"], nes._lifecycle(cs)["pod_uid"]) == ("instance-a", "own")
    cs, log = await _poll_real(session, cs, k8s, core)
    assert _saved_before_deleted(log), log


@pytest.mark.parametrize("first", ["pending", "saved then delete fails"])
@pytest.mark.asyncio
async def test_real_adapter_a_late_pod_that_starts_later_is_saved_before_it_is_deleted(
    session, admin_user, monkeypatch, k8s, db_engine, first
):
    """Ninth review: a late Pod first seen pending (or whose first delete failed) started, then was
    deleted unsaved."""
    from tests.support.notebook_k8s_fakes import FakeCore, notebook_pod

    core = FakeCore()
    core.delete_is_immediate = True
    _on_instance(k8s, "instance-a")

    async def launch(spec):
        raise TimeoutError("the create is still landing")

    k8s.launch_session = launch
    cs = await _launch(session, admin_user, monkeypatch, k8s)
    await session.commit()
    name = f"bioaf-notebook-{cs.id}"
    labels = {
        "bioaf.io/session": str(cs.id),
        "bioaf.io/user": str(admin_user.id),
        "bioaf.io/type": "headless",
        "bioaf.io/organization": str(admin_user.organization_id),
    }
    if first == "pending":
        core.pods[name] = notebook_pod(
            cs.id, admin_user.id, "headless", phase="Pending", notebook="waiting", labels=labels
        )
        assert await _reconcile_real(db_engine, k8s, core) == []
    else:
        # It ran and was saved (the save is committed), but the delete failed: the retry must not save again.
        core.pods[name] = _executed_pod(cs.id, admin_user.id, admin_user.organization_id)
        core.errors[("delete", "pod", name)] = 500
        log = await _reconcile_real(db_engine, k8s, core)
        assert _saved_before_deleted(log) or any(line.startswith("exec") for line in log), log
        assert name in core.pods
        del core.errors[("delete", "pod", name)]
        log = await _reconcile_real(db_engine, k8s, core)
        assert not any(line.startswith("exec") for line in log), log  # tenth review: no second save
        assert name not in core.pods
        return
    core.pods[name] = _executed_pod(cs.id, admin_user.id, admin_user.organization_id)  # it started and ran
    log = await _reconcile_real(db_engine, k8s, core)
    assert _saved_before_deleted(log), log  # it started: saved before it is deleted
    assert name not in core.pods


@pytest.mark.asyncio
async def test_a_completed_run_whose_saves_keep_failing_fails_and_is_never_touched_again(
    session, admin_user, monkeypatch, db_engine
):
    """Ninth review: the run stayed ``running`` through eight attempts, and a worker later resumed
    saving and deleted a Pod marked ``blocked``."""
    adapter = _adapter(status=ServiceState.STOPPED, terminate=TerminationResult(save_failed=True))
    cs = await _launch(session, admin_user, monkeypatch, adapter)
    await session.commit()
    for _ in range(nes.MAX_SAVE_ATTEMPTS + 3):
        cs = await _poll(session, cs, adapter)
        await session.commit()
    assert adapter.terminate_session.await_count == nes.MAX_SAVE_ATTEMPTS
    assert cs.status == "failed"
    assert nes._lifecycle(cs)["cleanup"]["state"] == "blocked"
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    with patch.object(nes, "get_notebook_adapter", return_value=adapter):
        await NotebookExecutionService.reconcile_pending(factory)
    assert adapter.terminate_session.await_count == nes.MAX_SAVE_ATTEMPTS


# -- tenth review ---------------------------------------------------------------------------------


@pytest.mark.parametrize("ending", ["lost release reply", "worker crash"])
@pytest.mark.asyncio
async def test_a_late_pods_confirmed_save_is_never_repeated(session, admin_user, monkeypatch, db_engine, ending):
    """Tenth review: after the save was committed, a lost release reply (or a crash) led the retry to run
    the save commands again; the persisted confirmation is what the retry reads."""
    cs = await _launch(session, admin_user, monkeypatch, _adapter(launch_error=TimeoutError("reply lost")))
    cs.provider_metadata = {
        **(cs.provider_metadata or {}),
        "lifecycle": {**nes._lifecycle(cs), "cluster_instance": "instance-a"},
    }
    await session.commit()
    sid = cs.id
    found = SessionStatus(
        session_id="s",
        status=ServiceState.STOPPED,
        pod_name=f"bioaf-notebook-{cs.id}",
        pod_uid="late-uid",
        pod_state="owned",
    )
    first = _managed(_adapter(), cs, uid="late-uid")
    first.get_session_status = AsyncMock(return_value=found)
    first.terminate_session = AsyncMock(
        side_effect=_saving_terminate(
            _OUT, after=TimeoutError("reply lost") if ending == "lost release reply" else _Crash()
        )
    )
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    with patch.object(nes, "get_notebook_adapter", return_value=first):
        try:
            await NotebookExecutionService.reconcile_pending(factory)
        except _Crash:
            pass
    assert first.terminate_session.await_args.kwargs["ran"] is True
    if ending == "worker crash":
        # The dead worker's claim is taken over only once it expires (no release starts beside a claim).
        from tests.test_notebook_terminate_safety import _ago, _set_claim

        await _set_claim(factory, sid, at=_ago(46))
    retry = _adapter(
        terminate=TerminationResult(saved=True, release={"pod": {"state": "absent"}, "service": {"state": "absent"}})
    )
    retry.get_session_status = AsyncMock(return_value=found)
    _managed(retry, cs, uid="late-uid")
    with patch.object(nes, "get_notebook_adapter", return_value=retry):
        await NotebookExecutionService.reconcile_pending(factory)
    assert retry.terminate_session.await_args.kwargs["ran"] is False  # released only: never a second save


# -- eleventh review ------------------------------------------------------------------------------


@pytest.mark.parametrize("ending", ["idle stop", "timeout"])
@pytest.mark.asyncio
async def test_real_adapter_a_headless_end_before_the_upgrade_step_saves_once_bound(
    session, admin_user, monkeypatch, k8s, db_engine, ending
):
    """Eleventh review: blocked for want of identity, the run recorded no owed save; after the upgrade
    step its Pod was deleted without a single save command."""
    from app.services.notebook_lifecycle import bind_records_at_upgrade
    from tests.support.notebook_k8s_fakes import FakeCore

    cs = await _launch(session, admin_user, monkeypatch, _adapter())
    cs.provider_metadata = {"pod_name": f"bioaf-notebook-{cs.id}", "namespace": "bioaf-notebooks"}
    cs.compute_job_ref = f"bioaf-notebook-{cs.id}"
    cs.started_at = datetime.now(timezone.utc) - timedelta(hours=30 if ending == "timeout" else 2)
    await session.commit()
    running = _executed_pod(cs.id, admin_user.id, admin_user.organization_id, uid="own")
    from kubernetes.client import V1ContainerStateRunning

    running.status.container_statuses[0].state.terminated = None
    running.status.container_statuses[0].state.running = V1ContainerStateRunning()
    core = FakeCore(pods=[running])
    core.delete_is_immediate = True
    _on_instance(k8s, "instance-a")
    log, stream = _real(k8s, core)
    from tests.test_notebook_terminate_safety import _storage

    with (
        patch.object(nes, "get_notebook_adapter", return_value=k8s),
        patch("app.adapters.registry.get_storage_adapter", return_value=_storage()),
        patch("kubernetes.stream.stream", side_effect=stream),
        patch.object(NotebookExecutionService, "_working_bucket", AsyncMock(return_value="bioaf-working")),
    ):
        if ending == "idle stop":
            await NotebookExecutionService.stop_idle(session, cs)
        else:
            await NotebookExecutionService._fail(session, cs, "deadline", ran=True)
        await session.commit()
        assert log == []
        assert nes._lifecycle(cs)["cleanup"]["save_outputs"] is True
        async with async_sessionmaker(db_engine, expire_on_commit=False)() as db:
            await bind_records_at_upgrade(db, k8s, apply=True)
        await NotebookExecutionService.reconcile_pending(async_sessionmaker(db_engine, expire_on_commit=False))
    assert _saved_before_deleted(log), log


@pytest.mark.asyncio
async def test_real_adapter_headless_crash_recovery_keeps_watching_for_the_whole_launch_window(
    session, admin_user, monkeypatch, k8s, db_engine
):
    """Eleventh review: at 31 minutes absence closed cleanup though the launch window had 29 to run."""
    from tests.support.notebook_k8s_fakes import FakeCore

    cs = await _launch(session, admin_user, monkeypatch, _adapter())
    started = datetime.now(timezone.utc) - timedelta(minutes=31)
    cs.compute_job_ref = None
    cs.status = "pending"
    cs.started_at = started
    cs.provider_metadata = {
        "lifecycle": {
            "launch": "pending",
            "reserved_at": started.isoformat(),
            "cluster_instance": "instance-a",
            "late_launch_until": (started + timedelta(hours=1)).isoformat(),
        }
    }
    await session.commit()
    core = FakeCore()
    core.delete_is_immediate = True
    _on_instance(k8s, "instance-a")
    cs, _ = await _poll_real(session, cs, k8s, core)
    await session.commit()
    assert nes._lifecycle(cs)["cleanup"]["state"] == "pending"  # still watched
    core.pods[f"bioaf-notebook-{cs.id}"] = _executed_pod(cs.id, admin_user.id, admin_user.organization_id)
    log = await _reconcile_real(db_engine, k8s, core)
    assert _saved_before_deleted(log), log


# -- amendment step 3: one conditional adoption write ---------------------------------------------


@pytest.mark.asyncio
async def test_real_adapter_a_lost_launchs_adoption_is_durable_before_its_first_command(
    session, admin_user, monkeypatch, k8s, db_engine
):
    """Adoption (the run's name, its Pod UID and its input links, once) is committed before any command, so
    an interruption at the first save leaves the identity recorded for the next worker."""
    from tests.support.notebook_k8s_fakes import FakeCore

    class _Crash(BaseException):
        pass

    fid = await _input_file(session, admin_user)
    cs = await _launch(session, admin_user, monkeypatch, _adapter(), input_file_ids=[fid])
    cs.compute_job_ref = None
    cs.status = "pending"
    cs.started_at = datetime.now(timezone.utc) - timedelta(hours=1)
    cs.provider_metadata = {
        "lifecycle": {
            "launch": "pending",
            "cluster_instance": "instance-a",
            "input_file_ids": [fid],
            "late_launch_until": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
        }
    }
    await session.commit()
    sid = cs.id
    core = FakeCore(pods=[_executed_pod(sid, admin_user.id, admin_user.organization_id)])
    _on_instance(k8s, "instance-a")
    with patch.object(NotebookExecutionService, "_terminate", AsyncMock(side_effect=_Crash())):
        with pytest.raises(_Crash):
            await _poll_real(session, cs, k8s, core)
    await session.rollback()
    async with async_sessionmaker(db_engine)() as db:
        row = await db.get(ComputeSession, sid)
        assert row.compute_job_ref == f"bioaf-notebook-{sid}"
        assert nes._lifecycle(row)["pod_uid"] == "pod-uid-1"
    assert await _inputs_of(db_engine, sid) == [fid]


@pytest.mark.asyncio
async def test_a_late_headless_launch_reply_never_undoes_a_stop_or_replaces_the_adopted_pod(
    session, admin_user, monkeypatch, db_engine
):
    """The launch reply lands after another worker adopted the run's Pod and stopped it with its save owed:
    the reply fills nothing that is recorded, never revives the run and keeps the owed save."""
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    adapter = _adapter()

    async def launch(spec):
        async with factory() as db:
            row = await db.get(ComputeSession, spec["session_id"])
            name = f"bioaf-notebook-{row.id}"
            row.compute_job_ref = name
            row.status = "stopped"
            lifecycle = {
                **nes._lifecycle(row),
                "launch": "adopted",
                "pod_uid": "adopted-uid",
                "cleanup": {"state": "pending", "save_outputs": True},
            }
            row.provider_metadata = {**(row.provider_metadata or {}), "pod_name": name, "lifecycle": lifecycle}
            await db.commit()
        return SessionInfo(
            session_id="s",
            status=ServiceState.RUNNING,
            pod_name=name,
            namespace="bioaf-notebooks",
            pod_uid="reply-uid",
        )

    adapter.launch_session = launch
    cs = await _launch(session, admin_user, monkeypatch, adapter)
    await session.commit()
    async with factory() as db:
        row = await db.get(ComputeSession, cs.id)
        lifecycle = nes._lifecycle(row)
        assert row.status == "stopped"
        assert lifecycle["pod_uid"] == "adopted-uid"
        assert lifecycle["cleanup"]["save_outputs"] is True
        assert lifecycle["late_launch_until"] is None


# -- amendment step 4: one save and release decision ----------------------------------------------


@pytest.mark.asyncio
async def test_real_adapter_a_headless_save_is_owed_and_claimed_before_its_first_command(
    session, admin_user, monkeypatch, k8s, db_engine
):
    """An interruption during the first save command leaves the owed save and its claim committed, so no
    worker can release the Pod unsaved or start a second save while the claim holds."""
    from tests.support.notebook_k8s_fakes import FakeCore
    from tests.test_notebook_terminate_safety import _storage

    class _Crash(BaseException):
        pass

    cs = await _launch(session, admin_user, monkeypatch, _adapter())
    sid = cs.id
    cs.compute_job_ref = f"bioaf-notebook-{sid}"
    cs.status = "running"
    cs.provider_metadata = {
        "pod_name": cs.compute_job_ref,
        "lifecycle": {"launch": "accepted", "cluster_instance": "instance-a", "pod_uid": "pod-uid-1"},
    }
    await session.commit()
    core = FakeCore(pods=[_executed_pod(sid, admin_user.id, admin_user.organization_id)])
    _on_instance(k8s, "instance-a")
    _real(k8s, core)

    def crash(fn, **kw):
        raise _Crash()

    with (
        patch.object(nes, "get_notebook_adapter", return_value=k8s),
        patch("app.adapters.registry.get_storage_adapter", return_value=_storage()),
        patch("kubernetes.stream.stream", side_effect=crash),
        patch.object(NotebookExecutionService, "_working_bucket", AsyncMock(return_value="bioaf-working")),
    ):
        with pytest.raises(_Crash):
            await NotebookExecutionService.poll_execution(session, cs)
    await session.rollback()
    async with async_sessionmaker(db_engine)() as db:
        lifecycle = nes._lifecycle(await db.get(ComputeSession, sid))
    assert lifecycle["cleanup"]["save_outputs"] is True
    assert (lifecycle.get("save_claim") or {}).get("token")
    assert f"bioaf-notebook-{sid}" in core.pods


@pytest.mark.asyncio
async def test_real_adapter_a_late_pod_released_inside_its_window_stays_pending_until_it_closes(
    session, admin_user, monkeypatch, k8s, db_engine
):
    """A release inside an open launch window is not final (the launch may still create what it named): the
    cleanup stays pending, through the shared release record, and completes once the window has passed."""
    from tests.support.notebook_k8s_fakes import FakeCore

    core = FakeCore()
    core.delete_is_immediate = True
    _on_instance(k8s, "instance-a")

    async def launch(spec):
        raise TimeoutError("the create is still landing")

    k8s.launch_session = launch
    cs = await _launch(session, admin_user, monkeypatch, k8s)
    await session.commit()
    sid = cs.id
    core.pods[f"bioaf-notebook-{sid}"] = _executed_pod(sid, admin_user.id, admin_user.organization_id)
    log = await _reconcile_real(db_engine, k8s, core)
    assert _saved_before_deleted(log), log
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory() as db:
        row = await db.get(ComputeSession, sid)
        assert nes._lifecycle(row)["cleanup"]["state"] == "pending"
        past = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
        row.provider_metadata = {
            **row.provider_metadata,
            "lifecycle": {**nes._lifecycle(row), "late_launch_until": past},
        }
        await db.commit()
    await _reconcile_real(db_engine, k8s, core)
    async with factory() as db:
        assert nes._lifecycle(await db.get(ComputeSession, sid))["cleanup"]["state"] == "complete"


# -- review of bb8ce971 (findings 2 and 3): the same claimed save and release as interactive Stop -------


async def _bound_run(session, admin_user, monkeypatch, *, status="failed"):
    cs = await _launch(session, admin_user, monkeypatch, _adapter())
    cs.compute_job_ref = f"bioaf-notebook-{cs.id}"
    cs.status = status
    cs.provider_metadata = {
        "pod_name": cs.compute_job_ref,
        "lifecycle": {"launch": "accepted", "cluster_instance": "instance-a", "pod_uid": "pod-uid-1"},
    }
    await session.commit()
    return cs


async def _headless_terminate(db_engine, sid, adapter, *, ran=True):
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory() as db:
        cs = await db.get(ComputeSession, sid)
        with (
            patch.object(nes, "get_notebook_adapter", return_value=adapter),
            patch.object(NotebookExecutionService, "_working_bucket", AsyncMock(return_value="bioaf-working")),
        ):
            result = await NotebookExecutionService._terminate(db, cs, ran=ran)
        await db.commit()
    async with factory() as db:
        return result, nes._lifecycle(await db.get(ComputeSession, sid))


@pytest.mark.parametrize("point", ["between", "after_confirm"])
@pytest.mark.asyncio
async def test_a_displaced_headless_claimant_deletes_nothing_and_never_clears_the_newer_obligation(
    session, admin_user, monkeypatch, db_engine, point
):
    from tests.test_notebook_terminate_safety import _saving_terminate, _take_over, _take_over_release

    cs = await _bound_run(session, admin_user, monkeypatch)
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    deleted: list = []

    async def displaced():
        # Before its delete was authorized another worker's save may take over; after it, only a release.
        await (_take_over if point == "between" else _take_over_release)(factory, cs.id)

    adapter = _managed(MagicMock(), cs, instance="instance-a")
    adapter.terminate_session = _saving_terminate(deleted, **{point: displaced})
    result, lifecycle = await _headless_terminate(db_engine, cs.id, adapter)
    assert lifecycle["cleanup"].get("state") != "complete"
    if point == "between":
        assert deleted == []  # the successor (decided from the row) only releases
    assert lifecycle["cleanup"]["save_outputs"] is False  # its confirmed save stays confirmed


@pytest.mark.asyncio
async def test_a_headless_release_that_owes_no_save_holds_the_claim(session, admin_user, monkeypatch, db_engine):
    """A run released without a save (it never ran) claims exclusively too: no save starts beside it."""
    from app.services.notebook_lifecycle import acquire

    cs = await _bound_run(session, admin_user, monkeypatch)
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    competing: list = []

    async def terminate_session(session_id, **kw):
        async with factory() as db:  # a worker that owes the run's save, while the release runs
            competing.append(await acquire(db, await db.get(ComputeSession, cs.id), default_owed=True))
        confirm = kw.get("confirm_release")
        assert confirm is not None
        if not await confirm():
            return TerminationResult(release=None)
        return TerminationResult(saved=True)

    adapter = _managed(MagicMock(), cs, instance="instance-a")
    adapter.terminate_session = terminate_session
    _result, lifecycle = await _headless_terminate(db_engine, cs.id, adapter, ran=False)
    assert competing == [None]
    assert lifecycle["cleanup"]["save_outputs"] is True


# -- review of bb8ce971 (finding 4): every launch outcome and status change is a guarded transition -------


async def _another_worker(db_engine, sid, **changes):
    """Another worker's committed change to the run (status, reference, recorded identity)."""
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory() as db:
        row = await db.get(ComputeSession, sid)
        lifecycle = {**nes._lifecycle(row), **changes.pop("lifecycle", {})}
        for key, value in changes.items():
            setattr(row, key, value)
        row.provider_metadata = {**(row.provider_metadata or {}), "lifecycle": lifecycle}
        await db.commit()


async def _stored(db_engine, sid):
    async with async_sessionmaker(db_engine, expire_on_commit=False)() as db:
        return await db.get(ComputeSession, sid)


@pytest.mark.parametrize(
    "error",
    [TimeoutError("reply lost"), __import__("app.exceptions", fromlist=["ValidationError"]).ValidationError("refused")],
    ids=["delayed exception", "delayed refusal"],
)
@pytest.mark.asyncio
async def test_a_delayed_launch_outcome_never_overwrites_a_run_another_worker_adopted_and_completed(
    session, admin_user, monkeypatch, db_engine, error
):
    adapter = _adapter()

    async def launch(spec):
        sid = spec["session_id"]
        await _another_worker(
            db_engine,
            sid,
            status="completed",
            compute_job_ref=f"bioaf-notebook-{sid}",
            lifecycle={"pod_uid": "adopted-uid", "launch": "adopted"},
        )
        raise error

    adapter.launch_session = launch
    sid = None
    try:
        cs = await _launch(session, admin_user, monkeypatch, adapter)
        sid = cs.id
    except Exception:
        pass
    await session.commit()
    if sid is None:
        sid = (await session.execute(__import__("sqlalchemy").select(ComputeSession.id))).scalars().all()[-1]
    row = await _stored(db_engine, sid)
    assert row.status == "completed"
    assert nes._lifecycle(row)["pod_uid"] == "adopted-uid"
    assert nes._lifecycle(row)["launch"] == "adopted"


@pytest.mark.asyncio
async def test_a_poller_whose_adoption_raced_a_stop_never_revives_the_run(session, admin_user, monkeypatch, db_engine):
    """The adoption commits (releasing the run's lock); a Stop that lands then stands."""
    cs = await _launch(session, admin_user, monkeypatch, _adapter(launch_error=TimeoutError("reply lost")))
    sid = cs.id
    await session.commit()
    await _another_worker(db_engine, sid, status="pending", lifecycle={"cluster_instance": "instance-a"})
    found = SessionStatus(
        session_id="s", status=ServiceState.RUNNING, pod_name=f"bioaf-notebook-{sid}", pod_uid="u1", pod_state="owned"
    )
    adapter = _managed(_adapter(), cs, uid="u1")
    adapter.get_session_status = AsyncMock(return_value=found)
    from app.services import notebook_lifecycle

    real_adopt = notebook_lifecycle.adopt_in_window

    async def adopt_then_stop(*a, **kw):
        adopted = await real_adopt(*a, **kw)  # committed: the poller's row lock is released here
        await _another_worker(db_engine, sid, status="stopped")
        return adopted

    monkeypatch.setattr(notebook_lifecycle, "adopt_in_window", adopt_then_stop)
    async with async_sessionmaker(db_engine, expire_on_commit=False)() as db:
        row = await db.get(ComputeSession, sid)
        row.started_at = datetime.now(timezone.utc) - nes.HEADLESS_START_DEADLINE - timedelta(minutes=1)
        await db.commit()
        row = await db.get(ComputeSession, sid)
        with patch.object(nes, "get_notebook_adapter", return_value=adapter):
            await NotebookExecutionService.poll_execution(db, row)
        await db.commit()
    assert (await _stored(db_engine, sid)).status == "stopped"


@pytest.mark.asyncio
async def test_a_stale_poller_never_overwrites_another_workers_completed_result(
    session, admin_user, monkeypatch, db_engine
):
    """The save claim commits (releasing the poll's lock); a result another worker records then stands."""
    from app.services import notebook_lifecycle

    cs = await _bound_run(session, admin_user, monkeypatch, status="pending")  # a recorded launch, not yet seen
    sid = cs.id
    adapter = _managed(MagicMock(), cs, instance="instance-a")
    adapter.get_session_status = AsyncMock(
        return_value=SessionStatus(session_id="s", status=ServiceState.STOPPED, pod_state="owned")
    )
    adapter.terminate_session = AsyncMock(return_value=TerminationResult(save_failed=True))
    real_acquire = notebook_lifecycle.acquire

    async def claim_then_another_completes(db, row, **kw):
        acquired = await real_acquire(db, row, **kw)
        await _another_worker(db_engine, sid, status="completed")
        return acquired

    monkeypatch.setattr(notebook_lifecycle, "acquire", claim_then_another_completes)
    async with async_sessionmaker(db_engine, expire_on_commit=False)() as db:
        row = await db.get(ComputeSession, sid)
        with (
            patch.object(nes, "get_notebook_adapter", return_value=adapter),
            patch.object(NotebookExecutionService, "_working_bucket", AsyncMock(return_value="bioaf-working")),
        ):
            await NotebookExecutionService.poll_execution(db, row)
        await db.commit()
    assert (await _stored(db_engine, sid)).status == "completed"


# -- review of 4aefd563 (findings 3 and 5): headless runs settle through the shared orchestration ---------


class _SaveInterrupted(BaseException):
    pass


@pytest.mark.parametrize("ending", ["failed", "idle stop"])
@pytest.mark.asyncio
async def test_real_adapter_an_interrupted_headless_save_is_recovered_once_its_claim_expires(
    session, admin_user, monkeypatch, k8s, db_engine, ending
):
    """The first save command is interrupted (the worker dies). The claim carries the complete recovery
    obligation, so once it expires a recovery pass finds the run, saves and releases its Pod."""
    from tests.support.notebook_k8s_fakes import FakeCore
    from tests.test_notebook_terminate_safety import _ago, _set_claim, _storage

    cs = await _launch(session, admin_user, monkeypatch, _adapter())
    sid = cs.id
    cs.compute_job_ref = f"bioaf-notebook-{sid}"
    cs.status = "running"
    cs.provider_metadata = {
        "pod_name": cs.compute_job_ref,
        "lifecycle": {"launch": "accepted", "cluster_instance": "instance-a", "pod_uid": "pod-uid-1"},
    }
    await session.commit()
    core = FakeCore(pods=[_executed_pod(sid, admin_user.id, admin_user.organization_id)])
    core.delete_is_immediate = True
    _on_instance(k8s, "instance-a")
    log, stream = _real(k8s, core)

    def interrupted(fn, **kw):
        raise _SaveInterrupted()

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    with (
        patch.object(nes, "get_notebook_adapter", return_value=k8s),
        patch("app.adapters.registry.get_storage_adapter", return_value=_storage()),
        patch("kubernetes.stream.stream", side_effect=interrupted),
        patch.object(NotebookExecutionService, "_working_bucket", AsyncMock(return_value="bioaf-working")),
    ):
        async with factory() as db:
            run = await db.get(ComputeSession, sid)
            with pytest.raises(_SaveInterrupted):
                if ending == "failed":
                    await NotebookExecutionService._fail(db, run, "boom", ran=True)
                else:
                    await NotebookExecutionService.stop_idle(db, run)
    await _set_claim(factory, sid, at=_ago(46))  # the dead worker's claim expires
    with (
        patch.object(nes, "get_notebook_adapter", return_value=k8s),
        patch("app.adapters.registry.get_storage_adapter", return_value=_storage()),
        patch("kubernetes.stream.stream", side_effect=stream),
        patch.object(NotebookExecutionService, "_working_bucket", AsyncMock(return_value="bioaf-working")),
    ):
        for _ in range(2):
            await NotebookExecutionService.reconcile_pending(factory)
    assert any(line.startswith("exec") for line in log), log
    assert f"bioaf-notebook-{sid}" not in core.pods
    async with factory() as db:
        assert nes._lifecycle(await db.get(ComputeSession, sid))["cleanup"]["state"] == "complete"


@pytest.mark.asyncio
async def test_an_overlapping_poller_never_completes_a_run_while_its_save_is_owed(
    session, admin_user, monkeypatch, db_engine
):
    """Poller B arrives while poller A saves: B retries the same ending (records nothing, completes nothing);
    A completes the run once its save is confirmed."""
    from tests.test_notebook_terminate_safety import _gone

    cs = await _bound_run(session, admin_user, monkeypatch, status="running")
    sid = cs.id
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    adapter = _managed(MagicMock(), cs, instance="instance-a")
    adapter.get_session_status = AsyncMock(
        return_value=SessionStatus(session_id="s", status=ServiceState.STOPPED, pod_state="owned")
    )
    calls: list = []
    seen_by_b: list = []

    async def terminate_session(session_id, **kw):
        calls.append(kw["ran"])
        if len(calls) == 1:
            async with factory() as other:  # poller B, while A's save runs
                run = await other.get(ComputeSession, sid)
                await NotebookExecutionService.poll_execution(other, run)
                await other.commit()
                seen_by_b.append((run.status, dict(nes._lifecycle(run).get("cleanup") or {})))
        await kw["before_release"]([])
        assert await kw["confirm_release"]()
        return TerminationResult(saved=True, release=_gone())

    adapter.terminate_session = terminate_session
    with (
        patch.object(nes, "get_notebook_adapter", return_value=adapter),
        patch.object(NotebookExecutionService, "_working_bucket", AsyncMock(return_value="bioaf-working")),
    ):
        async with factory() as db:
            await NotebookExecutionService.poll_execution(db, await db.get(ComputeSession, sid))
            await db.commit()
    assert calls == [True]  # B ran no second save
    assert seen_by_b and seen_by_b[0][0] != "completed"
    assert "save_again" not in seen_by_b[0][1]
    stored = await _stored(db_engine, sid)
    assert stored.status == "completed"
    assert nes._lifecycle(stored)["cleanup"].get("save_outputs") is not True


@pytest.mark.asyncio
async def test_a_headless_save_confirmed_near_claim_expiry_stays_confirmed(session, admin_user, monkeypatch, db_engine):
    from tests.test_notebook_terminate_safety import _ago, _saving_terminate, _set_claim

    cs = await _bound_run(session, admin_user, monkeypatch)
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    deleted: list = []

    async def aged():
        await _set_claim(factory, cs.id, at=_ago(40))  # past the delete margin after the save was recorded

    adapter = _managed(MagicMock(), cs, instance="instance-a")
    adapter.terminate_session = _saving_terminate(deleted, between=aged)
    settled, lifecycle = await _headless_terminate(db_engine, cs.id, adapter)
    assert deleted == []
    assert settled.save_confirmed and not settled.save_owed
    assert lifecycle["cleanup"]["save_outputs"] is False and lifecycle["cleanup"]["state"] == "pending"


@pytest.mark.asyncio
async def test_a_failed_runs_confirmed_save_is_never_repeated(session, admin_user, monkeypatch, db_engine):
    """A run whose save was confirmed (another worker, then a crash before its status) errors on the next
    poll: it is released, never saved again."""
    cs = await _bound_run(session, admin_user, monkeypatch, status="running")
    sid = cs.id
    await _another_worker(db_engine, sid, lifecycle={"cleanup": {"state": "pending", "save_outputs": False}})
    adapter = _managed(MagicMock(), cs, instance="instance-a")
    adapter.get_session_status = AsyncMock(
        return_value=SessionStatus(session_id="s", status=ServiceState.ERROR, failure_message="boom")
    )
    adapter.terminate_session = AsyncMock(return_value=TerminationResult(release=None))
    with (
        patch.object(nes, "get_notebook_adapter", return_value=adapter),
        patch.object(NotebookExecutionService, "_working_bucket", AsyncMock(return_value="bioaf-working")),
    ):
        async with async_sessionmaker(db_engine, expire_on_commit=False)() as db:
            await NotebookExecutionService.poll_execution(db, await db.get(ComputeSession, sid))
            await db.commit()
    assert adapter.terminate_session.await_args.kwargs["ran"] is False
    assert (await _stored(db_engine, sid)).status == "failed"


@pytest.mark.asyncio
async def test_headless_recovery_saves_an_owed_save_even_when_cleanup_reads_complete(
    session, admin_user, monkeypatch, db_engine
):
    """Review of 6c12d335 (finding 6): recovery skipped a persisted owed save because cleanup read complete."""
    cs = await _bound_run(session, admin_user, monkeypatch, status="failed")
    await _another_worker(db_engine, cs.id, lifecycle={"cleanup": {"state": "complete", "save_outputs": True}})
    adapter = _managed(MagicMock(), cs, instance="instance-a")
    adapter.terminate_session = AsyncMock(return_value=TerminationResult(save_failed=True))
    with (
        patch.object(nes, "get_notebook_adapter", return_value=adapter),
        patch.object(NotebookExecutionService, "_working_bucket", AsyncMock(return_value="bioaf-working")),
    ):
        await NotebookExecutionService.reconcile_pending(async_sessionmaker(db_engine, expire_on_commit=False))
    adapter.terminate_session.assert_awaited()
    assert adapter.terminate_session.await_args.kwargs["ran"] is True


@pytest.mark.parametrize("ending", ["failed", "idle stop"])
@pytest.mark.asyncio
async def test_a_headless_ending_commits_its_obligation_with_its_status(
    session, admin_user, monkeypatch, db_engine, ending
):
    """The ending's status and its owed save are one transition: a crash before the claim still leaves the
    run for recovery."""

    class _Dies(BaseException):
        pass

    cs = await _bound_run(session, admin_user, monkeypatch, status="running")
    sid = cs.id
    from app.services import notebook_lifecycle

    async def dies(*a, **kw):
        raise _Dies()

    monkeypatch.setattr(notebook_lifecycle, "acquire", dies)
    adapter = _managed(MagicMock(), cs, instance="instance-a")
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    with patch.object(nes, "get_notebook_adapter", return_value=adapter):
        async with factory() as db:
            run = await db.get(ComputeSession, sid)
            with pytest.raises(_Dies):
                if ending == "failed":
                    await NotebookExecutionService._fail(db, run, "boom", ran=True)
                else:
                    await NotebookExecutionService.stop_idle(db, run)
    stored = await _stored(db_engine, sid)
    assert stored.status in ("failed", "stopped")
    cleanup = nes._lifecycle(stored)["cleanup"]
    assert cleanup["save_outputs"] is True and cleanup["state"] == "pending"


@pytest.mark.asyncio
async def test_recovery_of_an_adopted_runs_interrupted_idle_stop_registers_its_outputs(
    session, admin_user, monkeypatch, db_engine
):
    """Review of 8d8c59b6 (finding 6): an adopted run (its launch reply lost, its Pod adopted) whose idle stop was
    interrupted is settled like any run: saved, registered, released (not the failed-launch watch)."""
    from sqlalchemy import select

    from tests.test_notebook_terminate_safety import _gone

    cs = await _bound_run(session, admin_user, monkeypatch, status="stopped")
    sid = cs.id
    until = (datetime.now(timezone.utc) + timedelta(minutes=30)).isoformat()
    await _another_worker(
        db_engine,
        sid,
        lifecycle={
            "launch": "adopted",
            "late_launch_until": until,
            "cleanup": {"state": "pending", "save_outputs": True},
        },
    )
    adapter = _managed(MagicMock(), cs, instance="instance-a")
    out = {
        "filename": "result.csv",
        "gcs_uri": f"gs://bioaf-working/sessions/{sid}/outputs/result.csv",
        "size_bytes": 3,
    }

    async def terminate_session(session_id, **kw):
        assert kw["ran"] is True
        await kw["before_release"]([out])
        assert await kw["confirm_release"]()
        return TerminationResult(saved=True, release=_gone())

    adapter.terminate_session = terminate_session
    adapter.get_session_status = AsyncMock(
        return_value=SessionStatus(session_id="s", status=ServiceState.RUNNING, pod_state="owned", pod_uid="pod-uid-1")
    )
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    with (
        patch.object(nes, "get_notebook_adapter", return_value=adapter),
        patch.object(NotebookExecutionService, "_working_bucket", AsyncMock(return_value="bioaf-working")),
        patch(
            "app.services.session_output_service.SessionOutputService.move_outputs_to_results_bucket",
            AsyncMock(return_value=""),
        ),
    ):
        await NotebookExecutionService.reconcile_pending(factory)
    async with factory() as db:
        names = (await db.execute(select(File.filename).where(File.source_notebook_session_id == sid))).scalars().all()
    assert names == ["result.csv"]


# -- review of 18327fd9 (finding 5): registration eligibility is the current run status, decided by its owner --


def _saving_then(sid, out, between):
    async def terminate_session(session_id, **kw):
        from tests.test_notebook_terminate_safety import _gone

        await kw["before_release"]([out])
        await between()
        assert await kw["confirm_release"]()
        return TerminationResult(saved=True, release=_gone())

    return terminate_session


async def _files_of(db_engine, sid):
    from sqlalchemy import select

    async with async_sessionmaker(db_engine, expire_on_commit=False)() as db:
        return (await db.execute(select(File.filename).where(File.source_notebook_session_id == sid))).scalars().all()


@pytest.mark.asyncio
async def test_a_run_failed_by_a_competing_timeout_never_registers_the_success_paths_save(
    session, admin_user, monkeypatch, db_engine
):
    """The success path saves (inventory recorded); before it registers, a competing worker's timeout fails the
    run. The registration owner checks the current run status: nothing is registered, the save is kept on
    record (not pending registration), and the run stays failed."""
    cs = await _bound_run(session, admin_user, monkeypatch, status="running")
    sid = cs.id
    out = {
        "filename": "result.csv",
        "gcs_uri": f"gs://bioaf-working/sessions/{sid}/outputs/result.csv",
        "size_bytes": 3,
    }

    async def competing_timeout():
        await _another_worker(db_engine, sid, status="failed", failure_message="time limit")

    adapter = _managed(MagicMock(), cs, instance="instance-a")
    adapter.terminate_session = _saving_then(sid, out, competing_timeout)
    adapter.get_session_status = AsyncMock(
        return_value=SessionStatus(session_id="s", status=ServiceState.STOPPED, pod_state="owned", pod_uid="pod-uid-1")
    )
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    with (
        patch.object(nes, "get_notebook_adapter", return_value=adapter),
        patch.object(NotebookExecutionService, "_working_bucket", AsyncMock(return_value="bioaf-working")),
        patch(
            "app.services.session_output_service.SessionOutputService.move_outputs_to_results_bucket",
            AsyncMock(return_value=""),
        ),
    ):
        async with factory() as db:
            row = await db.get(ComputeSession, sid)
            await NotebookExecutionService.poll_execution(db, row)
            await db.commit()
        await NotebookExecutionService.reconcile_pending(factory)
    assert await _files_of(db_engine, sid) == []
    stored = await _stored(db_engine, sid)
    lifecycle = nes._lifecycle(stored)
    assert stored.status == "failed"
    assert not isinstance(lifecycle.get("outputs_pending"), dict)
    assert [f["filename"] for f in lifecycle["outputs_unregistered"]["files"]] == ["result.csv"]


@pytest.mark.asyncio
async def test_an_interrupted_save_of_a_run_that_then_failed_leaves_no_outstanding_inventory(
    session, admin_user, monkeypatch, db_engine
):
    """A success path's save was recorded, then its worker died; the run was failed meanwhile. Recovery settles
    the inventory through the registration owner: never registered, no longer outstanding, kept on record."""
    cs = await _bound_run(session, admin_user, monkeypatch, status="failed")
    sid = cs.id
    out = {
        "filename": "result.csv",
        "gcs_uri": f"gs://bioaf-working/sessions/{sid}/outputs/result.csv",
        "size_bytes": 3,
    }
    await _another_worker(
        db_engine,
        sid,
        lifecycle={
            "cleanup": {"state": "complete", "save_outputs": False},
            "outputs_pending": {"id": "inv-1", "files": [out], "working_bucket": "bioaf-working", "at": "t"},
        },
    )
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    adapter = _managed(MagicMock(), cs, instance="instance-a")
    with patch.object(nes, "get_notebook_adapter", return_value=adapter):
        await NotebookExecutionService.reconcile_pending(factory)
    assert await _files_of(db_engine, sid) == []
    lifecycle = nes._lifecycle(await _stored(db_engine, sid))
    assert not isinstance(lifecycle.get("outputs_pending"), dict)
    assert lifecycle["outputs_unregistered"]["id"] == "inv-1"


# -- review of 18327fd9 (finding 7): input provenance owed durably, retried by recovery ---------------------


def _failing_once(monkeypatch):
    from app.services import notebook_lifecycle

    real = getattr(notebook_lifecycle, "_insert_input_links", None)
    calls: list = []

    async def insert(db, ns, wanted):
        calls.append(ns.id)
        if len(calls) == 1:
            raise RuntimeError("database hiccup")
        return await real(db, ns, wanted)

    monkeypatch.setattr(notebook_lifecycle, "_insert_input_links", insert, raising=False)
    return calls


@pytest.mark.asyncio
async def test_a_headless_runs_failed_input_links_are_retried_by_recovery(session, admin_user, monkeypatch, db_engine):
    """The first link fails (isolated: the launch stands); the obligation is recorded, and the periodic pass
    retries it idempotently whatever the run's cleanup, until the links exist."""
    fid = await _input_file(session, admin_user)
    _failing_once(monkeypatch)
    adapter = _adapter(status=ServiceState.RUNNING)
    cs = await _launch(session, admin_user, monkeypatch, adapter, input_file_ids=[fid])
    await session.commit()
    assert await _inputs_of(db_engine, cs.id) == []
    assert nes._lifecycle(await _stored(db_engine, cs.id))["input_links"] == "owed"
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    for _ in range(2):
        with patch.object(nes, "get_notebook_adapter", return_value=adapter):
            await NotebookExecutionService.reconcile_pending(factory)
    assert await _inputs_of(db_engine, cs.id) == [fid]
    assert nes._lifecycle(await _stored(db_engine, cs.id))["input_links"] == "linked"


# -- review of 3d73e336 (finding 3): a failed launch's resources go through the shared release -------------


class _WorkerDied(BaseException):
    """The launching worker dies: its launch outcome is never recorded."""


@pytest.mark.parametrize("ending", ["rejected", "interrupted"])
@pytest.mark.asyncio
async def test_real_adapter_a_failed_launch_never_leaves_its_key_secret(
    session, admin_user, monkeypatch, k8s, db_engine, ending
):
    """The launch staged the run's key Secret, then its Pod create was rejected (or the worker died). Recovery
    finds no Pod and must not just record the cleanup complete: it releases the run's resources through the
    shared release, so the key Secret is deleted before cleanup completes."""
    from app.adapters.notebooks.kubernetes import ownership_labels
    from app.adapters.notebooks.lifecycle import key_secret_name
    from app.exceptions import ValidationError
    from tests.support.notebook_k8s_fakes import FakeCore

    core = FakeCore()
    core.delete_is_immediate = True
    _on_instance(k8s, "instance-a")

    async def launch(spec):
        from app.adapters.models import LaunchIncomplete, SessionInfo

        sid = spec["session_id"]
        staged = core.create_namespaced_secret(
            "bioaf-notebooks",
            {
                "metadata": {
                    "name": key_secret_name(sid),
                    "labels": ownership_labels({**spec, "session_type": "headless"}),
                }
            },
        )
        if ending == "rejected":
            # As the adapter reports a launch that failed after staging (the typed partial result): the Secret's
            # identity, with the refusal as its cause.
            info = SessionInfo(
                session_id=str(sid), status="error", key_secret_uid=staged.metadata.uid, cluster_instance="instance-a"
            )
            raise LaunchIncomplete(info, "the Pod create was rejected") from ValidationError(
                "the Pod create was rejected"
            )
        raise _WorkerDied()

    k8s.launch_session = launch
    with pytest.raises(ValidationError if ending == "rejected" else _WorkerDied):
        await _launch(session, admin_user, monkeypatch, k8s)
    await session.commit() if ending == "rejected" else await session.rollback()
    cs = (await session.execute(__import__("sqlalchemy").select(ComputeSession))).scalars().one()
    sid = cs.id
    assert key_secret_name(sid) in core.secrets
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    if ending == "interrupted":
        # Nothing reported the Secret: a pass inside the launch window (past the start deadline) identifies it (the
        # run's labels, owned by nothing else) and records its UID before anything acts; only then does it close.
        async with factory() as db:
            row = await db.get(ComputeSession, sid)
            row.started_at = datetime.now(timezone.utc) - timedelta(minutes=40)
            await db.commit()
        await _reconcile_real(db_engine, k8s, core)
        async with factory() as db:
            assert nes._lifecycle(await db.get(ComputeSession, sid))["key_secret_uid"]
    async with factory() as db:
        row = await db.get(ComputeSession, sid)
        past = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
        row.started_at = datetime.now(timezone.utc) - timedelta(hours=2)
        row.provider_metadata = {
            **row.provider_metadata,
            "lifecycle": {**nes._lifecycle(row), "late_launch_until": past},
        }
        await db.commit()
    for _ in range(3):
        await _reconcile_real(db_engine, k8s, core)
    async with factory() as db:
        lifecycle = nes._lifecycle(await db.get(ComputeSession, sid))
    assert key_secret_name(sid) not in core.secrets
    assert lifecycle["cleanup"]["state"] == "complete"


# -- review of 06db1679 (finding 2): a partial reply's identity is recorded whatever moved the run -------------


@pytest.mark.parametrize("cause", ["failure", "refusal"])
@pytest.mark.asyncio
async def test_a_partial_launch_reply_after_reconciliation_failed_the_run_still_records_its_key_secret(
    session, admin_user, monkeypatch, k8s, db_engine, cause
):
    """The launch staged the run's key Secret; while its create was in flight, reconciliation failed the
    reservation. The partial reply (``LaunchIncomplete``) arrives after: its verified key Secret identity is
    recorded although the requested transition (out of ``pending``) no longer applies, so recovery deletes only
    that Secret and never adopts a replacement."""
    from sqlalchemy import update

    from app.adapters.models import LaunchIncomplete, SessionInfo
    from app.exceptions import ValidationError

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    _on_instance(k8s, "instance-a")

    async def launch(spec):
        sid = spec["session_id"]
        async with factory() as db:  # meanwhile: reconciliation fails the reservation
            await db.execute(
                update(ComputeSession)
                .where(ComputeSession.id == sid)
                .values(status="failed", failure_message="the launch outcome was never recorded")
            )
            await db.commit()
        info = SessionInfo(
            session_id=str(sid), status="error", key_secret_uid="staged-key", cluster_instance="instance-a"
        )
        if cause == "refusal":
            raise LaunchIncomplete(info, "rejected") from ValidationError("rejected")
        raise LaunchIncomplete(info, "the Pod create failed") from RuntimeError("the Pod create failed")

    k8s.launch_session = launch
    if cause == "refusal":
        with pytest.raises(ValidationError):
            await _launch(session, admin_user, monkeypatch, k8s)
    else:
        await _launch(session, admin_user, monkeypatch, k8s)
    await session.commit()
    async with factory() as db:
        row = (await db.execute(__import__("sqlalchemy").select(ComputeSession))).scalars().one()
        assert row.status == "failed"
        assert nes._lifecycle(row)["key_secret_uid"] == "staged-key"


# -- review of 1a358662 (finding 1): one recovery decision for every late launch result ------------------------


def _starting_pod(session_id, user_id, org_id, *, uid="pod-uid-1"):
    """The run's Pod as the launch labels it, its notebook container not started yet."""
    from tests.support.notebook_k8s_fakes import notebook_pod

    return notebook_pod(
        session_id,
        user_id,
        "headless",
        uid=uid,
        phase="Pending",
        ready=False,
        notebook="waiting",
        labels={
            "bioaf.io/session": str(session_id),
            "bioaf.io/user": str(user_id),
            "bioaf.io/type": "headless",
            "bioaf.io/organization": str(org_id),
        },
    )


async def _launch_answering_late(
    session,
    admin_user,
    monkeypatch,
    k8s,
    db_engine,
    *,
    reply,
    status="failed",
    job_ref=None,
    raises=None,
    **launch_kwargs,
):
    """A headless launch whose run reconciliation failed and settled (no Pod found: cleanup ``complete``, no save
    owed, its window closed) while the create was in flight; the launch then answers with ``reply`` (a complete
    reply, or a partial one raised as ``LaunchIncomplete``), naming the Pod it created."""
    from sqlalchemy import update

    from app.adapters.models import LaunchIncomplete, SessionInfo

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    _on_instance(k8s, "instance-a")

    async def launch(spec):
        sid = spec["session_id"]
        async with factory() as db:
            row = await db.get(ComputeSession, sid)
            past = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
            lifecycle = {
                **nes._lifecycle(row),
                "launch": "unknown",
                "late_launch_until": past,
                "cleanup": {"state": "complete", "save_outputs": False, "updated_at": past},
            }
            await db.execute(
                update(ComputeSession)
                .where(ComputeSession.id == sid)
                .values(
                    status=status,
                    failure_message="the launch outcome was never recorded",
                    provider_metadata={**(row.provider_metadata or {}), "lifecycle": lifecycle},
                    **({"compute_job_ref": job_ref} if job_ref else {}),
                )
            )
            await db.commit()
        info = SessionInfo(
            session_id=str(sid),
            status=ServiceState.RUNNING,
            pod_name=f"bioaf-notebook-{sid}",
            namespace="bioaf-notebooks",
            pod_uid="pod-uid-1",
            cluster_instance="instance-a",
        )
        if reply == "partial":
            raise LaunchIncomplete(info, "the launch did not finish") from RuntimeError("the launch did not finish")
        return info

    k8s.launch_session = launch
    if raises is not None:
        with pytest.raises(raises):
            await _launch(session, admin_user, monkeypatch, k8s, **launch_kwargs)
    else:
        await _launch(session, admin_user, monkeypatch, k8s, **launch_kwargs)
    await session.commit()
    async with factory() as db:
        return (await db.execute(__import__("sqlalchemy").select(ComputeSession))).scalars().one()


@pytest.mark.parametrize("reply", ["complete", "partial"])
@pytest.mark.asyncio
async def test_a_late_launch_result_after_cleanup_completed_saves_then_releases_its_pod(
    session, admin_user, monkeypatch, k8s, db_engine, reply
):
    """A complete or partial launch result naming a Pod arrives after reconciliation settled the run with nothing
    found. That cleanup was not a confirmed save: the one late-result decision reopens it with the save owed, so the
    Pod is saved before it is deleted, never left running and never deleted unsaved."""
    from tests.support.notebook_k8s_fakes import FakeCore

    cs = await _launch_answering_late(session, admin_user, monkeypatch, k8s, db_engine, reply=reply)
    core = FakeCore(pods=[_executed_pod(cs.id, admin_user.id, admin_user.organization_id)])
    core.delete_is_immediate = True
    log: list[str] = []
    for _ in range(3):
        log += await _reconcile_real(db_engine, k8s, core)
    deletes = [i for i, line in enumerate(log) if line.startswith("delete")]
    execs = [i for i, line in enumerate(log) if line.startswith("exec")]
    assert deletes, log  # never left running
    assert execs and min(deletes) > max(execs), log  # saved before it is deleted
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory() as db:
        lifecycle = nes._lifecycle(await db.get(ComputeSession, cs.id))
    assert lifecycle["pod_uid"] == "pod-uid-1"
    assert lifecycle["cleanup"]["state"] == "complete"


@pytest.mark.asyncio
async def test_a_late_launch_result_for_a_starting_pod_waits_for_it_to_start(
    session, admin_user, monkeypatch, k8s, db_engine
):
    """A complete late reply names a Pod whose notebook has not started. Recovery waits (no command, no save attempt
    spent, never blocked) and saves and releases it once it has run."""
    from tests.support.notebook_k8s_fakes import FakeCore

    cs = await _launch_answering_late(session, admin_user, monkeypatch, k8s, db_engine, reply="complete")
    core = FakeCore(pods=[_starting_pod(cs.id, admin_user.id, admin_user.organization_id)])
    core.delete_is_immediate = True
    log: list[str] = []
    for _ in range(nes.MAX_SAVE_ATTEMPTS + 2):
        log += await _reconcile_real(db_engine, k8s, core)
    assert log == [], log
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory() as db:
        cleanup = nes._lifecycle(await db.get(ComputeSession, cs.id))["cleanup"]
    assert cleanup["state"] == "pending" and cleanup.get("save_outputs") is True, cleanup
    core.pods[f"bioaf-notebook-{cs.id}"] = _executed_pod(cs.id, admin_user.id, admin_user.organization_id)
    for _ in range(2):
        log += await _reconcile_real(db_engine, k8s, core)
    deletes = [i for i, line in enumerate(log) if line.startswith("delete")]
    execs = [i for i, line in enumerate(log) if line.startswith("exec")]
    assert deletes and execs and min(deletes) > max(execs), log


# -- review of f421e1f9 (finding 1): an unverifiable startup observation defers, never proceeds -----------------


@pytest.mark.parametrize("failures", ["once", "every pass"])
@pytest.mark.asyncio
async def test_an_unreadable_status_never_counts_as_a_started_notebook(
    session, admin_user, monkeypatch, k8s, db_engine, failures
):
    """The run's Pod is still starting (its sidecar running) and a save is owed. A status read that fails (HTTP 503)
    proves neither startup nor absence: recovery defers without a command, a delete, a confirmed save or a spent
    save attempt (once, or on every pass), and saves then releases the Pod once it is read as having run."""
    from kubernetes.client.exceptions import ApiException

    from tests.support.notebook_k8s_fakes import FakeCore

    cs = await _launch_answering_late(session, admin_user, monkeypatch, k8s, db_engine, reply="complete")
    core = FakeCore(pods=[_starting_pod(cs.id, admin_user.id, admin_user.organization_id)])
    core.delete_is_immediate = True
    real_read = core.read_namespaced_pod
    failed: list = []

    def flaky_read(name, namespace, **kw):
        if failures == "every pass" or not failed:
            failed.append(name)
            raise ApiException(status=503)
        return real_read(name, namespace, **kw)

    core.read_namespaced_pod = flaky_read
    log: list[str] = []
    for _ in range(nes.MAX_SAVE_ATTEMPTS + 1 if failures == "every pass" else 1):
        log += await _reconcile_real(db_engine, k8s, core)
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory() as db:
        cleanup = nes._lifecycle(await db.get(ComputeSession, cs.id))["cleanup"]
    assert log == [], log
    assert f"bioaf-notebook-{cs.id}" in core.pods
    assert cleanup["state"] == "pending" and cleanup.get("save_outputs") is True, cleanup
    assert not cleanup.get("save_confirmed") and not cleanup.get("save_attempts"), cleanup
    core.read_namespaced_pod = real_read
    core.pods[f"bioaf-notebook-{cs.id}"] = _executed_pod(cs.id, admin_user.id, admin_user.organization_id)
    for _ in range(2):
        log += await _reconcile_real(db_engine, k8s, core)
    deletes = [i for i, line in enumerate(log) if line.startswith("delete")]
    execs = [i for i, line in enumerate(log) if line.startswith("exec")]
    assert deletes and execs and min(deletes) > max(execs), log


# -- review of f421e1f9 (finding 3): a late launch result acts only on a compatible record -------------------------


@pytest.mark.parametrize("status", ["stopped", "failed", "completed"])
@pytest.mark.parametrize("reply", ["complete", "partial"])
@pytest.mark.asyncio
async def test_a_late_launch_result_for_another_workload_reference_changes_nothing_actionable(
    session, admin_user, monkeypatch, k8s, db_engine, reply, status
):
    """The run's workload reference changed while its create was in flight (the record now names another Pod). The
    late result (complete or partial) is incompatible: its identity is not recorded, its cleanup is not reopened and
    its status is not moved; the conflicting evidence is kept for an operator (``launch_conflict``) and recovery
    records no lost work and completes nothing."""
    from tests.support.notebook_k8s_fakes import FakeCore

    cs = await _launch_answering_late(
        session, admin_user, monkeypatch, k8s, db_engine, reply=reply, status=status, job_ref="bioaf-notebook-other"
    )
    lifecycle = nes._lifecycle(cs)
    assert cs.status == status and cs.compute_job_ref == "bioaf-notebook-other"
    assert lifecycle.get("pod_uid") is None and lifecycle.get("cluster_instance") in (None, "instance-a")
    assert lifecycle["cleanup"]["state"] == "complete" and lifecycle["cleanup"].get("save_outputs") is False
    conflict = lifecycle.get("launch_conflict") or {}
    assert conflict.get("pod_uid") == "pod-uid-1" and conflict.get("pod_name") == f"bioaf-notebook-{cs.id}"
    core = FakeCore(pods=[_executed_pod(cs.id, admin_user.id, admin_user.organization_id)])
    core.delete_is_immediate = True
    log = await _reconcile_real(db_engine, k8s, core)
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory() as db:
        after = nes._lifecycle(await db.get(ComputeSession, cs.id))
    assert log == [], log
    assert not after["cleanup"].get("work_lost"), after["cleanup"]
    assert f"bioaf-notebook-{cs.id}" in core.pods


# -- review of 0f33f14c (finding 4): input provenance follows the one launch-result decision ------------------------


@pytest.mark.parametrize("reply", ["complete", "partial"])
@pytest.mark.parametrize("compatible", [True, False], ids=["compatible", "another workload"])
@pytest.mark.asyncio
async def test_a_late_launch_results_input_links_follow_the_launch_result_decision(
    session, admin_user, monkeypatch, k8s, db_engine, reply, compatible
):
    """A late complete or partial result naming the run's Pod links its inputs exactly when the shared decision
    accepts it: a compatible one links them (also a partial one), one for another workload never does."""
    fid = await _input_file(session, admin_user)
    cs = await _launch_answering_late(
        session,
        admin_user,
        monkeypatch,
        k8s,
        db_engine,
        reply=reply,
        job_ref=None if compatible else "bioaf-notebook-other",
        input_file_ids=[fid],
    )
    assert await _inputs_of(db_engine, cs.id) == ([fid] if compatible else [])
    assert nes._lifecycle(cs).get("input_links") == ("linked" if compatible else None)


# -- review of 0f33f14c (finding 3): uncertainty never changes the save-attempt count --------------------------------


@pytest.mark.parametrize("unreadable", ["first ownership read", "read before the first command"])
@pytest.mark.asyncio
async def test_an_unreadable_ownership_read_neither_erases_nor_spends_save_attempts(
    session, admin_user, monkeypatch, k8s, db_engine, unreadable
):
    """After four real save failures, an ownership read that cannot be made (HTTP 503), at the termination's first
    check or right before its first command, keeps the count at four, never blocks and runs no command."""
    from kubernetes.client.exceptions import ApiException
    from sqlalchemy import update

    from tests.support.notebook_k8s_fakes import FakeCore

    cs = await _launch_answering_late(session, admin_user, monkeypatch, k8s, db_engine, reply="complete")
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory() as db:
        row = await db.get(ComputeSession, cs.id)
        lifecycle = nes._lifecycle(row)
        lifecycle["cleanup"] = {**lifecycle["cleanup"], "save_attempts": nes.MAX_SAVE_ATTEMPTS - 1}
        await db.execute(
            update(ComputeSession)
            .where(ComputeSession.id == cs.id)
            .values(provider_metadata={**(row.provider_metadata or {}), "lifecycle": lifecycle})
        )
        await db.commit()
    core = FakeCore(pods=[_executed_pod(cs.id, admin_user.id, admin_user.organization_id)])
    core.delete_is_immediate = True
    real_read = core.read_namespaced_pod
    reads: list = []
    # Read 1: the startup decision's status read; read 2: the termination's ownership read; read 3: the check right
    # before the first command.
    failing = 2 if unreadable == "first ownership read" else 3

    def read(name, namespace, **kw):
        reads.append(name)
        if len(reads) == failing:
            raise ApiException(status=503)
        return real_read(name, namespace, **kw)

    core.read_namespaced_pod = read
    log = await _reconcile_real(db_engine, k8s, core)
    async with factory() as db:
        cleanup = nes._lifecycle(await db.get(ComputeSession, cs.id))["cleanup"]
    assert len(reads) >= failing, reads
    assert [line for line in log if line.startswith("delete")] == [], log
    assert cleanup["save_attempts"] == nes.MAX_SAVE_ATTEMPTS - 1, cleanup
    assert cleanup["state"] == "pending" and cleanup["save_outputs"] is True, cleanup


# -- review of 0c0c3ca3 (finding 1): only a save that ran spends an attempt ------------------------------------------


async def _owed_run(session, admin_user, monkeypatch, k8s, db_engine, prior: int):
    """A finished headless run whose save is owed, with ``prior`` real save failures already counted, and its Pod."""
    from sqlalchemy import update

    from tests.support.notebook_k8s_fakes import FakeCore

    cs = await _launch_answering_late(session, admin_user, monkeypatch, k8s, db_engine, reply="complete")
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    if prior:
        async with factory() as db:
            row = await db.get(ComputeSession, cs.id)
            lifecycle = nes._lifecycle(row)
            lifecycle["cleanup"] = {**lifecycle["cleanup"], "save_attempts": prior}
            await db.execute(
                update(ComputeSession)
                .where(ComputeSession.id == cs.id)
                .values(provider_metadata={**(row.provider_metadata or {}), "lifecycle": lifecycle})
            )
            await db.commit()
    core = FakeCore(pods=[_executed_pod(cs.id, admin_user.id, admin_user.organization_id)])
    core.delete_is_immediate = True
    return cs, core, factory


def _outage_during_termination(k8s):
    """The client refresh fails (a token timeout) only inside a termination, while ``outage["on"]``."""
    outage = {"on": True, "terminating": False}
    real_terminate = k8s.terminate_session

    async def terminate(session_id, **kw):
        outage["terminating"] = True
        try:
            return await real_terminate(session_id, **kw)
        finally:
            outage["terminating"] = False

    async def refresh():
        if outage["on"] and outage["terminating"]:
            raise asyncio.TimeoutError("token refresh timed out")

    k8s.terminate_session = terminate
    k8s._get_api_client_async = refresh
    return outage


@pytest.mark.parametrize("backend", ["gke", "eks"])
@pytest.mark.parametrize("prior", [0, nes.MAX_SAVE_ATTEMPTS - 1])
@pytest.mark.asyncio
async def test_client_failures_during_termination_spend_no_attempts_and_the_save_follows_once_connected(
    session, admin_user, monkeypatch, k8s, db_engine, backend, prior
):
    """Five client refresh timeouts during termination run no command, spend no save attempt (from zero or from four
    real failures) and never block; once connectivity returns the save runs and the run's Pod is released."""
    from tests.test_viewer_exposure import _backend

    cs, core, factory = await _owed_run(session, admin_user, monkeypatch, k8s, db_engine, prior)
    outage = _outage_during_termination(k8s)
    with patch("app.platform.cloud_provider.backend_for", _backend(backend)):
        for _ in range(nes.MAX_SAVE_ATTEMPTS):
            log = await _reconcile_real(db_engine, k8s, core)
            async with factory() as db:
                cleanup = nes._lifecycle(await db.get(ComputeSession, cs.id))["cleanup"]
            assert log == [], log
            assert int(cleanup.get("save_attempts") or 0) == prior, cleanup
            assert cleanup["state"] == "pending" and cleanup["save_outputs"] is True, cleanup
        outage["on"] = False
        log = await _reconcile_real(db_engine, k8s, core)
    async with factory() as db:
        cleanup = nes._lifecycle(await db.get(ComputeSession, cs.id))["cleanup"]
    execs = [i for i, line in enumerate(log) if line.startswith("exec")]
    deletes = [i for i, line in enumerate(log) if line.startswith("delete")]
    assert execs and deletes and min(deletes) > max(execs), log
    assert cleanup["save_outputs"] is False and cleanup.get("save_confirmed") is True, cleanup


@pytest.mark.parametrize("backend", ["gke", "eks"])
@pytest.mark.asyncio
async def test_five_genuine_save_failures_still_block_recovery(
    session, admin_user, monkeypatch, k8s, db_engine, backend
):
    """A save that runs and exits non-zero spends an attempt each time; the fifth blocks for an operator and nothing
    is deleted."""
    from app.adapters.notebooks.kubernetes import EXIT_MARKER
    from tests.test_viewer_exposure import _backend

    cs, core, factory = await _owed_run(session, admin_user, monkeypatch, k8s, db_engine, 0)
    real = _real

    def failing_real(k8s_, core_):
        log, _stream = real(k8s_, core_)

        def stream(fn, **kw):
            command = " ".join(kw.get("command") or [])
            log.append("exec " + command)
            return f"denied\n{EXIT_MARKER}1\n" if "/outputs" in command else f"ok\n{EXIT_MARKER}0\n"

        return log, stream

    monkeypatch.setattr(sys.modules[__name__], "_real", failing_real)
    with patch("app.platform.cloud_provider.backend_for", _backend(backend)):
        for attempt in range(1, nes.MAX_SAVE_ATTEMPTS + 1):
            log = await _reconcile_real(db_engine, k8s, core)
            async with factory() as db:
                cleanup = nes._lifecycle(await db.get(ComputeSession, cs.id))["cleanup"]
            assert [line for line in log if line.startswith("delete")] == [], log
            assert cleanup["save_attempts"] == attempt, cleanup
    assert cleanup["state"] == "blocked" and cleanup["save_outputs"] is True, cleanup
