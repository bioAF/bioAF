"""Notebook lifecycle writes are conditional, and launch identity is durable before creation.

Blackbird, 2026-11-13: sessions 1 and 2 were stopped within seconds of launch. Five minutes later
the launch's readiness check, still running, gave up and overwrote "stopped" with "failed". An
observer may only move a session that is still starting under the same workload; a stop that
lands first always wins. A launch records the workload it is about to create, committed, before
any provider call, so a crash between creating resources and saving the response still leaves a
record that names them. Cleanup progress is recorded apart from the failure reason.
"""

import asyncio
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.adapters.models import (
    NotebookWorkload,
    ResourceRelease,
    SessionInfo,
    TerminationResult,
    WorkloadRelease,
)
from app.adapters.notebooks.kubernetes import KubernetesNotebookProvider
from app.models.notebook_session import NotebookSession
from app.settings_contract import ComputeMode
from tests.support.notebook_identity import bound, on_instance
from tests.support.notebook_k8s_fakes import FakeCore, notebook_pod, notebook_service, serve_services_over_http
from tests.support.notebook_contract import NotebookContract

POD, SVC = "bioaf-notebook-{}", "bioaf-notebook-svc-{}"
T0 = datetime(2026, 11, 13, 2, 44, 59, tzinfo=timezone.utc)
# A reserved launch always records its (complete) cluster identity.
CLUSTER = "lab-proj/us-east1/bioaf-lab"


@pytest.fixture
def factory(db_engine):
    return async_sessionmaker(db_engine, expire_on_commit=False)


async def _seed(session, admin_user, *, status="starting", job_ref="auto", metadata=None, unbound=False):
    ns = NotebookSession(
        user_id=admin_user.id,
        organization_id=admin_user.organization_id,
        session_type="jupyter",
        resource_profile="small",
        cpu_cores=2,
        memory_gb=8,
        status=status,
        started_at=T0,
    )
    session.add(ns)
    await session.flush()
    ns.compute_job_ref = POD.format(ns.id) if job_ref == "auto" else job_ref
    ns.provider_metadata = (
        metadata
        if metadata is not None
        else {
            "pod_name": ns.compute_job_ref,
            "namespace": "bioaf-notebooks",
            "lifecycle": {"reserved_at": T0.isoformat(), "cluster": CLUSTER},
        }
    )
    if not unbound:
        # The recorded identity (bound at launch, or by the upgrade identity step for older records).
        ns.provider_metadata = {**ns.provider_metadata, "lifecycle": bound(ns.provider_metadata.get("lifecycle"))}
    await session.commit()
    return ns


async def _row(factory, session_id):
    async with factory() as db:
        return (await db.execute(select(NotebookSession).where(NotebookSession.id == session_id))).scalar_one()


def _k8s(mode_adapter_factory, monkeypatch, core, url=None):
    provider = mode_adapter_factory(KubernetesNotebookProvider, mode=ComputeMode.KUBERNETES)
    provider._api_client = MagicMock()
    provider._client_created_at = time.monotonic()
    monkeypatch.setattr(provider, "_get_k8s_core_client", lambda: core)
    on_instance(provider)
    # The real address resolver, answered by the fake cluster's Services (see the fakes module).
    provider.service_reads = serve_services_over_http(monkeypatch, provider, core, url)

    async def cluster():
        return CLUSTER

    monkeypatch.setattr(provider, "workload_cluster", cluster)
    return provider


async def _pass(factory, adapter, monkeypatch, now):
    from app.services import notebook_lifecycle

    monkeypatch.setattr(notebook_lifecycle, "get_notebook_adapter", lambda: adapter)
    return await notebook_lifecycle.reconcile_pass(factory, now=now)


def _pending_core(ns):
    core = FakeCore(
        pods=[notebook_pod(ns.id, ns.user_id, phase="Pending", ready=False, notebook="waiting")],
        services=[notebook_service(ns.id)],
    )
    core.delete_is_immediate = True
    return core


def _stop_during_read(core, factory, ns, loop, **values):
    """A stop request commits while the pass is reading the pod (the incident's interleaving)."""
    original = core.read_namespaced_pod

    def read(name, namespace, **kw):
        async def stop():
            async with factory() as db:
                await db.execute(update(NotebookSession).where(NotebookSession.id == ns.id).values(**values))
                await db.commit()

        asyncio.run_coroutine_threadsafe(stop(), loop).result(timeout=10)
        core.read_namespaced_pod = original
        return original(name, namespace, **kw)

    core.read_namespaced_pod = read


@pytest.mark.parametrize("minutes", [31, 13], ids=["late-failure", "late-ready"])
@pytest.mark.asyncio
async def test_a_stop_that_lands_during_observation_always_wins(
    session, admin_user, factory, mode_adapter_factory, monkeypatch, minutes
):
    ns = await _seed(session, admin_user)
    core = (
        _pending_core(ns)
        if minutes == 31
        else FakeCore(pods=[notebook_pod(ns.id, ns.user_id)], services=[notebook_service(ns.id)])
    )
    _stop_during_read(core, factory, ns, asyncio.get_running_loop(), status="stopped")
    adapter = _k8s(mode_adapter_factory, monkeypatch, core, url="http://1.2.3.4:8888")

    await _pass(factory, adapter, monkeypatch, T0 + timedelta(minutes=minutes))

    row = await _row(factory, ns.id)
    assert (row.status, row.access_url) == ("stopped", None)
    assert row.failure_reason is None and row.failure_message is None


@pytest.mark.asyncio
async def test_an_observation_for_a_different_workload_changes_nothing(
    session, admin_user, factory, mode_adapter_factory, monkeypatch
):
    ns = await _seed(session, admin_user)
    core = _pending_core(ns)
    _stop_during_read(core, factory, ns, asyncio.get_running_loop(), compute_job_ref="bioaf-notebook-other")
    adapter = _k8s(mode_adapter_factory, monkeypatch, core)

    await _pass(factory, adapter, monkeypatch, T0 + timedelta(minutes=31))

    row = await _row(factory, ns.id)
    assert (row.status, row.failure_reason) == ("starting", None)


@pytest.mark.asyncio
async def test_a_failed_launch_records_pending_cleanup_before_deleting_then_its_result(
    session, admin_user, factory, mode_adapter_factory, monkeypatch
):
    ns = await _seed(
        session,
        admin_user,
        metadata={
            "pod_name": POD.format(1),
            "keep": "me",
            "lifecycle": {"reserved_at": T0.isoformat(), "cluster": CLUSTER},
        },
    )
    core = _pending_core(ns)
    loop = asyncio.get_running_loop()
    seen_before_delete = []
    original = core.delete_namespaced_pod

    def delete_pod(name, namespace, body=None, **kw):
        row = asyncio.run_coroutine_threadsafe(_row(factory, ns.id), loop).result(timeout=10)
        seen_before_delete.append((row.status, ((row.provider_metadata or {}).get("lifecycle") or {}).get("cleanup")))
        return original(name, namespace, body=body, **kw)

    core.delete_namespaced_pod = delete_pod
    adapter = _k8s(mode_adapter_factory, monkeypatch, core)

    await _pass(factory, adapter, monkeypatch, T0 + timedelta(minutes=31))

    [(status_then, cleanup_then)] = seen_before_delete
    assert status_then == "failed" and (cleanup_then or {}).get("state") == "pending"
    row = await _row(factory, ns.id)
    assert (row.status, row.failure_reason) == ("failed", "startup_timeout")
    assert row.provider_metadata["keep"] == "me"  # unrelated keys survive
    cleanup = row.provider_metadata["lifecycle"]["cleanup"]
    assert (cleanup["state"], cleanup["pod"], cleanup["service"]) == ("complete", "absent", "absent")


@pytest.mark.asyncio
async def test_a_cold_start_still_pulling_after_five_minutes_becomes_usable_at_thirteen(
    session, admin_user, factory, mode_adapter_factory, monkeypatch
):
    """Acceptance 1 and 11: Unknown at 26 s, still pulling at 6 min, ready at 13 min."""
    ns = await _seed(session, admin_user)
    core = FakeCore(services=[notebook_service(ns.id)], events=[("TriggeredScaleUp", "Pod triggered scale-up")])
    adapter = _k8s(mode_adapter_factory, monkeypatch, core, url="http://1.2.3.4:8888")
    observations = [
        (timedelta(seconds=26), notebook_pod(ns.id, ns.user_id, phase="Unknown", ready=False, notebook=None)),
        (timedelta(minutes=6), notebook_pod(ns.id, ns.user_id, phase="Pending", ready=False, notebook="waiting")),
        (timedelta(minutes=13), notebook_pod(ns.id, ns.user_id)),
    ]
    for offset, pod in observations[:2]:
        core.pods[pod.metadata.name] = pod
        await _pass(factory, adapter, monkeypatch, T0 + offset)
        assert (await _row(factory, ns.id)).status == "starting", offset

    offset, pod = observations[2]
    core.pods[pod.metadata.name] = pod
    await _pass(factory, adapter, monkeypatch, T0 + offset)

    row = await _row(factory, ns.id)
    assert (row.status, row.access_url) == ("running", "http://1.2.3.4:8888")
    assert core.deletes() == []


@pytest.mark.parametrize("phase", ["Pending", "Failed"])
@pytest.mark.asyncio
async def test_a_failed_or_expired_launch_is_released(
    session, admin_user, factory, mode_adapter_factory, monkeypatch, phase
):
    """A confirmed failure fails at once; a launch still pending fails only at the deadline."""
    ns = await _seed(session, admin_user)
    pod = notebook_pod(
        ns.id, ns.user_id, phase=phase, ready=False, notebook="waiting" if phase == "Pending" else "terminated"
    )
    core = FakeCore(pods=[pod], services=[notebook_service(ns.id)])
    core.delete_is_immediate = True
    adapter = _k8s(mode_adapter_factory, monkeypatch, core)

    await _pass(factory, adapter, monkeypatch, T0 + timedelta(minutes=29))
    assert ((await _row(factory, ns.id)).status == "failed") is (phase == "Failed")

    await _pass(factory, adapter, monkeypatch, T0 + timedelta(minutes=30))
    row = await _row(factory, ns.id)
    assert row.status == "failed"
    assert row.failure_reason == ("startup_timeout" if phase == "Pending" else "unknown")
    assert not core.pods and not core.services
    assert row.provider_metadata["lifecycle"]["cleanup"]["state"] == "complete"


# -- launch reservation and stop ------------------------------------------------------------------


class _Adapter(NotebookContract):
    """Notebook adapter double: records what the database held when each provider call started."""

    def __init__(self, factory, *, launch_error=None, release=None):
        self.factory = factory
        self.launch_error = launch_error
        self.release = release
        self.row_at_launch = None

    def reserve_workload(self, session_id, user_id, session_type, *, organization_id=None):
        return NotebookWorkload(
            session_id=session_id,
            user_id=user_id,
            session_type=session_type,
            namespace="bioaf-notebooks",
            pod_name=POD.format(session_id),
            service_name=SVC.format(session_id),
            organization_id=organization_id,
        )

    async def workload_cluster(self):
        return "lab-proj/bioaf-lab-abc123"

    async def launch_session(self, spec):
        self.row_at_launch = await _row(self.factory, spec["session_id"])
        if self.launch_error:
            raise self.launch_error
        sid = spec["session_id"]
        return SessionInfo(
            session_id=str(sid),
            status="starting",
            pod_name=POD.format(sid),
            namespace="bioaf-notebooks",
        )

    async def terminate_session(self, session_id, **kwargs):
        # As the real adapter orders it: a save's files recorded through the caller, the delete authorized.
        if kwargs.get("ran") and kwargs.get("before_release") is not None:
            await kwargs["before_release"]([])
        confirm = kwargs.get("confirm_release")
        if confirm is not None and not await confirm():
            return TerminationResult(release=_release("failed", "failed"))
        return TerminationResult(saved=True, release=self.release)


async def _launch(session, admin_user, adapter, monkeypatch):
    from app.services import notebook_service as svc_module
    from app.services.notebook_service import NotebookService

    monkeypatch.setattr(svc_module, "get_notebook_adapter", lambda: adapter)
    monkeypatch.setattr(svc_module.QuotaService, "check_quota", AsyncMock(return_value=(True, "")))
    ns = await NotebookService.launch_session(
        session,
        user_id=admin_user.id,
        org_id=admin_user.organization_id,
        session_type="jupyter",
        resource_profile="small",
    )
    await session.commit()
    return ns


@pytest.mark.asyncio
async def test_the_workload_is_recorded_and_committed_before_the_provider_creates_it(
    session, admin_user, factory, monkeypatch
):
    adapter = _Adapter(factory)
    ns = await _launch(session, admin_user, adapter, monkeypatch)

    seen = adapter.row_at_launch
    assert seen.compute_job_ref == POD.format(ns.id)
    assert seen.provider_metadata["namespace"] == "bioaf-notebooks"
    assert seen.provider_metadata["service_name"] == SVC.format(ns.id)
    launch = seen.provider_metadata["lifecycle"]
    assert launch["reserved_at"] and launch["cluster"] == "lab-proj/bioaf-lab-abc123"
    assert (await _row(factory, ns.id)).status == "starting"


@pytest.mark.asyncio
async def test_a_launch_error_after_the_reservation_leaves_cleanup_pending(session, admin_user, factory, monkeypatch):
    adapter = _Adapter(factory, launch_error=RuntimeError("connection reset after create"))
    ns = await _launch(session, admin_user, adapter, monkeypatch)

    row = await _row(factory, ns.id)
    assert row.status == "failed"
    assert row.compute_job_ref == POD.format(ns.id)
    assert row.provider_metadata["lifecycle"]["cleanup"]["state"] == "pending"
    assert row.failure_message  # the launch error is kept apart from cleanup progress


def _release(pod, service):
    return WorkloadRelease(pod=ResourceRelease(state=pod), service=ResourceRelease(state=service))


@pytest.mark.parametrize(
    "release,expected",
    [(("absent", "absent"), "complete"), (("absent", "terminating"), "pending"), (("blocked", "absent"), "blocked")],
)
@pytest.mark.asyncio
async def test_stop_records_whether_its_resources_are_gone(
    session, admin_user, factory, monkeypatch, release, expected
):
    from app.services import notebook_service as svc_module
    from app.services.notebook_service import NotebookService

    ns = await _seed(session, admin_user, status="running")
    adapter = _Adapter(factory, release=_release(*release))
    monkeypatch.setattr(svc_module, "get_notebook_adapter", lambda: adapter)

    await NotebookService.stop_session(session, ns.id, admin_user.id)
    await session.commit()

    row = await _row(factory, ns.id)
    assert row.status == "stopped"
    cleanup = row.provider_metadata["lifecycle"]["cleanup"]
    assert (cleanup["state"], cleanup["pod"], cleanup["service"]) == (expected, release[0], release[1])


# -- review of 4aefd563 (finding 1): an incomplete launch reports its evidence; the application decides ----


def _incomplete(session_id, *, uid="pod-uid-late"):
    from app.adapters.models import LaunchIncomplete
    from tests.support.notebook_identity import INSTANCE

    info = SessionInfo(
        session_id=str(session_id),
        status="starting",
        pod_name=POD.format(session_id),
        namespace="bioaf-notebooks",
        pod_uid=uid,
        cluster_instance=INSTANCE,
    )
    try:
        raise RuntimeError("the Service create reply and its read-back failed")
    except RuntimeError as cause:
        error = LaunchIncomplete(info)
        error.__cause__ = cause
        return error


class _MovedDuringLaunch(_Adapter):
    """Another worker moves the session while its launch is in flight, then the launch reports an incomplete
    create (its Pod exists; its Service reply was lost)."""

    def __init__(self, factory, **moved):
        super().__init__(factory)
        self.moved = moved

    async def launch_session(self, spec):
        sid = spec["session_id"]
        async with self.factory() as db:
            row = await db.get(NotebookSession, sid)
            lifecycle = {**(row.provider_metadata or {}).get("lifecycle", {}), **self.moved.pop("lifecycle", {})}
            for key, value in self.moved.items():
                setattr(row, key, value)
            row.provider_metadata = {**(row.provider_metadata or {}), "lifecycle": lifecycle}
            await db.commit()
        raise _incomplete(sid)


@pytest.mark.asyncio
async def test_an_incomplete_launch_of_a_session_already_running_keeps_it_running_and_records_its_pod(
    session, admin_user, factory, monkeypatch
):
    adapter = _MovedDuringLaunch(factory, status="running")
    ns = await _launch(session, admin_user, adapter, monkeypatch)
    row = await _row(factory, ns.id)
    assert row.status == "running"
    assert row.provider_metadata["lifecycle"]["pod_uid"] == "pod-uid-late"
    assert (row.provider_metadata["lifecycle"].get("cleanup") or {}).get("state") != "pending"


@pytest.mark.asyncio
async def test_an_incomplete_launch_of_a_stopped_session_owing_a_save_keeps_the_obligation_and_the_pod_identity(
    session, admin_user, factory, monkeypatch
):
    adapter = _MovedDuringLaunch(
        factory, status="stopped", lifecycle={"cleanup": {"state": "pending", "save_outputs": True}}
    )
    ns = await _launch(session, admin_user, adapter, monkeypatch)
    row = await _row(factory, ns.id)
    lifecycle = row.provider_metadata["lifecycle"]
    assert row.status == "stopped"
    assert lifecycle["pod_uid"] == "pod-uid-late"
    assert lifecycle["cleanup"]["save_outputs"] is True and lifecycle["cleanup"]["state"] == "pending"


@pytest.mark.asyncio
async def test_an_incomplete_launch_of_a_pending_session_fails_it_with_its_pod_recorded_for_cleanup(
    session, admin_user, factory, monkeypatch
):
    adapter = _MovedDuringLaunch(factory)
    ns = await _launch(session, admin_user, adapter, monkeypatch)
    row = await _row(factory, ns.id)
    assert row.status == "failed"
    assert row.provider_metadata["lifecycle"]["pod_uid"] == "pod-uid-late"
    assert row.provider_metadata["lifecycle"]["cleanup"]["state"] == "pending"


# -- review of 6c12d335 (finding 1): the home destination and inputs are recorded before anything exists ----


async def _input_file(session, admin_user):
    from app.models.file import File

    f = File(
        organization_id=admin_user.organization_id,
        filename="counts.h5ad",
        storage_uri="gs://bioaf-working/counts.h5ad",
        file_type="h5ad",
    )
    session.add(f)
    await session.commit()
    return f


async def _launch_with_inputs(session, admin_user, adapter, monkeypatch, file_ids):
    from app.services import notebook_service as svc_module
    from app.services.notebook_service import NotebookService

    monkeypatch.setattr(svc_module, "get_notebook_adapter", lambda: adapter)
    monkeypatch.setattr(svc_module.QuotaService, "check_quota", AsyncMock(return_value=(True, "")))
    ns = await NotebookService.launch_session(
        session,
        user_id=admin_user.id,
        org_id=admin_user.organization_id,
        session_type="jupyter",
        resource_profile="small",
        input_file_ids=file_ids,
    )
    await session.commit()
    return ns


class _SeesSpec(_Adapter):
    async def launch_session(self, spec):
        self.spec = spec
        reply = await super().launch_session(spec)
        # As the real adapter replies to a create: the created Pod's UID (positive evidence of the workload).
        return reply.model_copy(update={"pod_uid": f"pod-uid-{spec['session_id']}"})


@pytest.mark.parametrize("reply", ["returned without a home", "lost"])
@pytest.mark.asyncio
async def test_the_home_destination_and_inputs_are_committed_before_the_provider_creates_anything(
    session, admin_user, factory, monkeypatch, reply
):
    from sqlalchemy import select as _select

    from app.adapters.registry import get_storage_adapter
    from app.models.notebook_session_file import NotebookSessionFile
    from app.platform.platform_config_service import PlatformConfigService

    await PlatformConfigService.set(session, "working_bucket_name", "bioaf-working")
    await session.commit()
    f = await _input_file(session, admin_user)
    adapter = _SeesSpec(factory, launch_error=RuntimeError("reply lost") if reply == "lost" else None)
    ns = await _launch_with_inputs(session, admin_user, adapter, monkeypatch, [f.id])

    expected = get_storage_adapter().build_uri("bioaf-working", f"notebooks/{admin_user.id}/")
    seen = adapter.row_at_launch
    assert seen.gcs_home_prefix == expected  # committed before the provider call
    assert seen.provider_metadata["lifecycle"]["input_file_ids"] == [f.id]  # intended inputs, with the reservation
    assert adapter.spec["home_prefix"] == expected  # the destination the Pod is given
    async with factory() as db:
        links = (
            (await db.execute(_select(NotebookSessionFile.file_id).where(NotebookSessionFile.session_id == ns.id)))
            .scalars()
            .all()
        )
        row = await db.get(NotebookSession, ns.id)
    # Provenance links only once the workload is confirmed: by the launch reply (or later by an adoption).
    assert links == ([] if reply == "lost" else [f.id])
    assert row.gcs_home_prefix == expected  # kept whatever the reply (or its absence) said


@pytest.mark.asyncio
async def test_a_launch_rejected_before_creating_anything_reports_no_inputs(session, admin_user, factory, monkeypatch):
    """Review of 8d8c59b6 (finding 7): as on ``origin/main``, a rejected launch has no input provenance."""
    from sqlalchemy import select as _select

    from app.exceptions import ValidationError
    from app.models.notebook_session_file import NotebookSessionFile

    f = await _input_file(session, admin_user)
    adapter = _SeesSpec(factory, launch_error=ValidationError("the image was refused"))
    with pytest.raises(ValidationError):
        await _launch_with_inputs(session, admin_user, adapter, monkeypatch, [f.id])
    async with factory() as db:
        links = (await db.execute(_select(NotebookSessionFile.file_id))).scalars().all()
    assert links == []


@pytest.mark.asyncio
async def test_an_adopted_launch_links_its_intended_inputs_once(session, admin_user, factory, monkeypatch):
    from sqlalchemy import select as _select

    from app.adapters.models import OwnedIdentity
    from app.models.notebook_session_file import NotebookSessionFile
    from app.services import notebook_lifecycle
    from tests.support.notebook_identity import INSTANCE

    f = await _input_file(session, admin_user)
    adapter = _SeesSpec(factory, launch_error=RuntimeError("reply lost"))
    ns = await _launch_with_inputs(session, admin_user, adapter, monkeypatch, [f.id])
    adapter.read_owned_identity = AsyncMock(  # type: ignore[method-assign,misc]
        return_value=OwnedIdentity(
            state="bound", cluster_instance=INSTANCE, pod_name=POD.format(ns.id), pod_uid="adopted-uid"
        )
    )
    async with factory() as db:
        row = await db.get(NotebookSession, ns.id)
        row.provider_metadata = {
            **row.provider_metadata,
            "lifecycle": {**row.provider_metadata["lifecycle"], "cluster_instance": INSTANCE},
        }
        await db.commit()
        workload, _ = KubernetesNotebookProvider.resolve_workload(MagicMock(is_local=False), row)
        workload = workload.model_copy(update={"cluster_instance": INSTANCE, "strict": False})
        for _ in range(2):
            await notebook_lifecycle.adopt_in_window(db, adapter, row, workload)
    async with factory() as db:
        links = (
            (await db.execute(_select(NotebookSessionFile.file_id).where(NotebookSessionFile.session_id == ns.id)))
            .scalars()
            .all()
        )
    assert links == [f.id]


# -- review of fda5b510 (findings 3 and 6): inputs once, linked only on positive evidence ------------------


@pytest.mark.asyncio
async def test_a_repeated_input_id_is_one_input_and_the_session_still_stops_and_recovers(
    session, admin_user, factory, monkeypatch
):
    from sqlalchemy import select as _select

    from app.models.notebook_session_file import NotebookSessionFile
    from app.services import notebook_service as svc_module

    f = await _input_file(session, admin_user)
    adapter = _SeesSpec(factory)
    ns = await _launch_with_inputs(session, admin_user, adapter, monkeypatch, [f.id, f.id])
    assert adapter.spec["input_files"] and len(adapter.spec["input_files"]) == 1
    async with factory() as db:
        links = (
            (await db.execute(_select(NotebookSessionFile.file_id).where(NotebookSessionFile.session_id == ns.id)))
            .scalars()
            .all()
        )
    assert links == [f.id]
    monkeypatch.setattr(svc_module, "get_notebook_adapter", lambda: adapter)
    async with factory() as db:
        await svc_module.NotebookService.stop_session(db, ns.id, ns.user_id)
        await db.commit()
    assert (await _row(factory, ns.id)).status == "stopped"


@pytest.mark.asyncio
async def test_a_provenance_failure_never_undoes_the_identity_or_blocks_cleanup(session, admin_user, factory):
    """The links are written in an isolated savepoint: a failing link is logged and the caller's work stands."""
    from app.services.notebook_lifecycle import link_inputs

    ns = await _seed(session, admin_user, status="running")
    ns.provider_metadata = {
        **ns.provider_metadata,
        "lifecycle": {**ns.provider_metadata["lifecycle"], "input_file_ids": [987654321]},  # no such File
    }
    await session.commit()
    async with factory() as db:
        row = await db.get(NotebookSession, ns.id)
        await link_inputs(db, row)
        row.status = "stopped"
        await db.commit()
    assert (await _row(factory, ns.id)).status == "stopped"


@pytest.mark.asyncio
async def test_a_rejected_launch_gets_no_provenance_from_later_recovery_passes(
    session, admin_user, factory, monkeypatch, mode_adapter_factory
):
    """Rejected before creating anything: the scheduled passes find no Pod (an empty inventory confirms
    nothing) and never link its inputs."""
    from sqlalchemy import select as _select

    from app.exceptions import ValidationError
    from app.models.notebook_session_file import NotebookSessionFile

    f = await _input_file(session, admin_user)
    with pytest.raises(ValidationError):
        await _launch_with_inputs(
            session, admin_user, _SeesSpec(factory, launch_error=ValidationError("refused")), monkeypatch, [f.id]
        )
    async with factory() as db:
        row = (await db.execute(_select(NotebookSession))).scalars().first()
        row.provider_metadata = {
            **row.provider_metadata,
            # The cluster the passes' adapter reports, so recovery reaches the adoption inside the window.
            "lifecycle": {
                **row.provider_metadata["lifecycle"],
                "cluster": CLUSTER,
                "cluster_instance": "instance-test",
            },
        }
        await db.commit()
    core = FakeCore()
    adapter = _k8s(mode_adapter_factory, monkeypatch, core)
    for _ in range(2):
        await _pass(factory, adapter, monkeypatch, None)
    async with factory() as db:
        links = (await db.execute(_select(NotebookSessionFile.file_id))).scalars().all()
    assert links == []


# -- review of 18327fd9 (finding 7): input provenance owed durably, retried by recovery ---------------------


@pytest.mark.asyncio
async def test_an_interactive_sessions_failed_input_links_are_retried_by_recovery(
    session, admin_user, factory, monkeypatch
):
    """The launch's link fails (isolated: the session starts); the obligation is recorded with it, and the
    periodic pass retries it idempotently, independently of the session's cleanup."""
    from sqlalchemy import select as _select

    from app.models.notebook_session_file import NotebookSessionFile
    from tests.test_headless_lifecycle import _failing_once

    async def links(sid):
        async with factory() as db:
            query = _select(NotebookSessionFile.file_id).where(NotebookSessionFile.session_id == sid)
            return (await db.execute(query)).scalars().all()

    f = await _input_file(session, admin_user)
    _failing_once(monkeypatch)
    adapter = _SeesSpec(factory)
    ns = await _launch_with_inputs(session, admin_user, adapter, monkeypatch, [f.id])
    assert await links(ns.id) == []
    assert (await _row(factory, ns.id)).provider_metadata["lifecycle"]["input_links"] == "owed"
    for _ in range(2):
        await _pass(factory, adapter, monkeypatch, None)
    assert await links(ns.id) == [f.id]
    assert (await _row(factory, ns.id)).provider_metadata["lifecycle"]["input_links"] == "linked"


# -- review of 3d73e336 (finding 7): owed input links rotate, least recently attempted first ---------------


@pytest.mark.parametrize("session_type", ["jupyter", "headless"])
@pytest.mark.asyncio
async def test_persistently_failing_input_links_never_starve_a_later_session(
    session, admin_user, factory, monkeypatch, session_type
):
    """A full batch (25) of sessions whose links keep failing, then one more: the 26th is reached on the next
    pass (least recently attempted first, stamped before the attempt), as recorded outputs already rotate."""
    from sqlalchemy import select as _select

    from app.models.notebook_session_file import NotebookSessionFile
    from app.services import notebook_lifecycle

    f = await _input_file(session, admin_user)
    rows = []
    for _ in range(notebook_lifecycle.CLEANUP_BATCH + 1):
        ns = await _seed(session, admin_user, status="running")
        ns.session_type = session_type
        ns.provider_metadata = {
            **ns.provider_metadata,
            "lifecycle": {**ns.provider_metadata["lifecycle"], "input_file_ids": [f.id], "input_links": "owed"},
        }
        rows.append(ns)
    await session.commit()
    last = rows[-1].id
    real = notebook_lifecycle._insert_input_links

    async def insert(db, ns, wanted):
        if ns.id != last:
            raise RuntimeError("these keep failing")
        return await real(db, ns, wanted)

    monkeypatch.setattr(notebook_lifecycle, "_insert_input_links", insert)
    for _ in range(2):
        await notebook_lifecycle.retry_input_links(factory, session_types=(session_type,))
    async with factory() as db:
        query = _select(NotebookSessionFile.session_id).where(NotebookSessionFile.file_id == f.id)
        assert (await db.execute(query)).scalars().all() == [last]


# -- review of 8afe6d0b (finding 6): a locked session never stalls provenance recovery ---------------------


@pytest.mark.parametrize("session_type", ["jupyter", "headless"])
@pytest.mark.asyncio
async def test_a_session_another_worker_holds_never_stalls_input_link_recovery(
    session, admin_user, factory, session_type
):
    """Another worker holds the first owed session's row (a Stop, a cleanup). The pass skips it (it was not
    claimed) instead of waiting on it, and links the next session."""
    import asyncio

    from sqlalchemy import select as _select

    from app.models.notebook_session_file import NotebookSessionFile
    from app.services import notebook_lifecycle

    f = await _input_file(session, admin_user)
    rows = []
    for _ in range(2):
        ns = await _seed(session, admin_user, status="running")
        ns.session_type = session_type
        ns.provider_metadata = {
            **ns.provider_metadata,
            "lifecycle": {**ns.provider_metadata["lifecycle"], "input_file_ids": [f.id], "input_links": "owed"},
        }
        rows.append(ns)
    await session.commit()
    held, free = rows[0].id, rows[1].id
    async with factory() as holder:
        await holder.execute(_select(NotebookSession.id).where(NotebookSession.id == held).with_for_update())
        await asyncio.wait_for(notebook_lifecycle.retry_input_links(factory, session_types=(session_type,)), 10)
        await holder.rollback()
    async with factory() as db:
        query = _select(NotebookSessionFile.session_id).where(NotebookSessionFile.file_id == f.id)
        assert (await db.execute(query)).scalars().all() == [free]


# -- review of 7cb40c8d (finding 5): a fully locked batch never starves the next session ------------------


@pytest.mark.parametrize("session_type", ["jupyter", "headless"])
@pytest.mark.asyncio
async def test_a_batch_of_locked_sessions_never_starves_the_next_owed_session(
    session, admin_user, factory, session_type
):
    """Other workers hold the 25 least recently attempted owed sessions; the pass selects past them (locked rows
    are skipped in the ordered selection itself), so the 26th is linked."""
    import asyncio

    from sqlalchemy import select as _select

    from app.models.notebook_session_file import NotebookSessionFile
    from app.services import notebook_lifecycle

    f = await _input_file(session, admin_user)
    rows = []
    for _ in range(notebook_lifecycle.CLEANUP_BATCH + 1):
        ns = await _seed(session, admin_user, status="running")
        ns.session_type = session_type
        ns.provider_metadata = {
            **ns.provider_metadata,
            "lifecycle": {**ns.provider_metadata["lifecycle"], "input_file_ids": [f.id], "input_links": "owed"},
        }
        rows.append(ns)
    await session.commit()
    held = [r.id for r in rows[:-1]]
    async with factory() as holder:
        await holder.execute(_select(NotebookSession.id).where(NotebookSession.id.in_(held)).with_for_update())
        for _ in range(3):
            await asyncio.wait_for(notebook_lifecycle.retry_input_links(factory, session_types=(session_type,)), 10)
        await holder.rollback()
    async with factory() as db:
        query = _select(NotebookSessionFile.session_id).where(NotebookSessionFile.file_id == f.id)
        assert (await db.execute(query)).scalars().all() == [rows[-1].id]
