"""Independent review regressions for the interactive lifecycle (step 10 review at bf6c56d3a).

Adversarial scheduling and data-integrity cases an independent review reproduced: a late deploy reply,
a reconciler that ran first, repeated legacy Unpublish, headless recovery after the caller stops, a lost
headless Pod, deleted Files offered for publishing, publication without version evidence, an executed
notebook standing in for a scientific result, a missing working bucket, teardown against a mismatched
record, and a headless round trip through the production manifest labels on both storage providers.
They use test schemas, simulated storage and the project's Kubernetes fakes.
"""

from datetime import datetime, timezone
from types import SimpleNamespace as _NS
from unittest.mock import AsyncMock, patch

import pytest
from app.adapters.models import (
    ServiceState,
    SessionInfo,
    TerminationResult,
    ViewerObservation,
)
from app.adapters.storage.gcs import GcsStorageProvider
from app.adapters.storage.s3 import S3StorageProvider
from app.models.cellxgene_publication import CellxgenePublication
from app.models.cellxgene_viewer_workload import CellxgeneViewerWorkload
from app.models.file import File
from app.models.notebook_session_file import NotebookSessionFile
from app.services import notebook_execution_service as nes
from app.services.cellxgene_service import (
    CellxgeneService,
    ViewerListenerCleanupIncomplete,
)
from app.services.file_service import FileService
from app.services.notebook_execution_service import NotebookExecutionService
from app.services.validation_driver_service import ValidationDriverService
from app.services.validation_study_service import ValidationStudyService
from sqlalchemy.ext.asyncio import async_sessionmaker
from tests.support.notebook_k8s_fakes import FakeCore, notebook_pod
from tests.support.object_store import recording_store
from tests.test_cellxgene_lifecycle import _pass, _publish, _state
from tests.test_cellxgene_lifecycle import world as world
from tests.test_headless_lifecycle import _adapter, _launch, _poll
from tests.test_notebook_save_integrity import _owned
from tests.test_notebook_save_integrity import adapter as adapter
from tests.test_notebook_terminate_safety import POD, _shell_output, _storage
from tests.test_notebook_terminate_safety import working_bucket as working_bucket
from tests.test_teardown_viewer_listeners import FakeCluster, _run, _svc

pytestmark = pytest.mark.asyncio


async def test_late_deploy_reply_preserves_file_deletion(session, world):
    """A File deletion requested while the viewer is being created waits for the create, then retains it."""
    import asyncio

    pending = []

    async def delete(other_factory):
        async with other_factory() as other:
            store = recording_store()
            store.put("gs://bioaf-results-test/x/data.h5ad", b"h5")
            with patch("app.adapters.registry.get_storage_adapter", return_value=store):
                assert await FileService.delete_file_record(other, world["file"], world["org"], world["user"])
            await other.commit()

    async def delete_while_deploying(w):
        pending.append(asyncio.create_task(delete(world["factory"])))
        await asyncio.sleep(0.2)  # the deletion is now waiting on the attempt being created

    world["fake"].on_deploy = delete_while_deploying
    with patch("app.services.cellxgene_service._dataset_version", return_value="version-A"):
        pub = await _publish(session, world)
        await asyncio.wait_for(pending[0], 10)
    _, [rec] = await _state(world, pub)
    initial = rec.state
    world["fake"].observation = ViewerObservation(phase="ready", address="192.0.2.1")
    await _pass(world)
    await _pass(world)
    _, [rec] = await _state(world, pub)
    assert (initial, rec.state, len(world["fake"].released)) == (
        "retained",
        "retained",
        0,
    )


@pytest.mark.parametrize("version", ["generation:1700000000000001", "versionid:3HL4kqtJ"], ids=["gcs", "s3"])
async def test_an_unpublish_during_the_create_still_releases_what_was_created(session, world, version):
    """Unpublish completing while the viewer is being created waits for the create and then releases it,
    so no Deployment or load balancer survives an ``unpublished`` publication (second review, critical)."""
    import asyncio

    created: set = set()
    pending = []
    fake = world["fake"]
    real_release = fake.release_viewer

    async def release(workload, *, service_only=False):
        created.discard(workload.attempt)
        return await real_release(workload, service_only=service_only)

    fake.release_viewer = release

    async def unpublish_while_deploying(w):
        async def unpublish():
            async with world["factory"]() as other:
                await CellxgeneService.unpublish_dataset(other, world["org"], w.publication_id, world["user"])
                await other.commit()

        pending.append(asyncio.create_task(unpublish()))
        await asyncio.sleep(0.2)
        created.add(w.attempt)  # the cluster finishes creating the viewer only now

    fake.on_deploy = unpublish_while_deploying
    with patch("app.services.cellxgene_service._dataset_version", return_value=version):
        pub = await _publish(session, world)
        await asyncio.wait_for(pending[0], 10)
        await _pass(world)
    p, [rec] = await _state(world, pub)
    assert p.status == "unpublished"
    assert rec.state == "released" and not created


async def test_publication_when_reconciler_already_ran(session, world):
    async def ready_before_deploy_returns(w):
        world["fake"].observation = ViewerObservation(phase="ready", address="192.0.2.1")
        await _pass(world)

    world["fake"].on_deploy = ready_before_deploy_returns
    with patch("app.services.cellxgene_service._dataset_version", return_value="version-A"):
        pub = await _publish(session, world)
        await _pass(world)
        await _pass(world)
    p, [r] = await _state(world, pub)
    assert (p.status, r.state, len(world["fake"].released)) == (
        "published",
        "serving",
        0,
    )


async def test_repeat_legacy_unpublish(session, world):
    pub = CellxgenePublication(
        organization_id=world["org"],
        file_id=world["file"],
        dataset_name="DS",
        status="published",
    )
    session.add(pub)
    await session.commit()
    world["fake"].legacy_services = (pub.id,)  # its viewer Service is on the current cluster
    for _ in range(2):
        await CellxgeneService.unpublish_dataset(session, world["org"], pub.id, world["user"])
        await session.commit()
    assert pub.status == "unpublished"


async def test_headless_save_retry_after_caller_stops(session, admin_user, monkeypatch, db_engine):
    adapter = _adapter(
        status=ServiceState.STOPPED,
        terminate=TerminationResult(save_failed=True),
    )
    cs = await _launch(session, admin_user, monkeypatch, adapter)
    await _poll(session, cs, adapter)
    await session.commit()
    healthy = _adapter(
        status=ServiceState.STOPPED,
        terminate=TerminationResult(saved=True),
    )
    with patch.object(nes, "get_notebook_adapter", return_value=healthy):
        await NotebookExecutionService.reconcile_pending(async_sessionmaker(db_engine, expire_on_commit=False))
    assert healthy.terminate_session.await_count >= 1, cs.status


async def test_lost_pod_is_not_completed(session, admin_user, monkeypatch):
    adapter = _adapter(
        status=ServiceState.STOPPED,
        terminate=TerminationResult(
            saved=True, pod_gone_before_save=True, release={"pod": {"state": "absent"}, "service": {"state": "absent"}}
        ),
    )
    cs = await _launch(session, admin_user, monkeypatch, adapter)
    await _poll(session, cs, adapter)
    assert cs.status != "completed" or cs.provider_metadata["lifecycle"]["cleanup"].get("work_lost"), (
        cs.status,
        cs.provider_metadata,
    )


async def test_deleted_file_missing_from_publishable_files(session, world):

    f = await session.get(File, world["file"])
    f.deleted_at = datetime.now(timezone.utc)
    f.storage_deleted = True
    await session.commit()
    files = await CellxgeneService.list_publishable_files(session, world["org"])
    assert f.id not in [file.id for file in files]


async def test_no_published_state_without_version_verification(session, world):
    with patch("app.services.cellxgene_service._dataset_version", return_value=None):
        pub = await _publish(session, world)
        world["fake"].observation = ViewerObservation(phase="ready", address="192.0.2.1")
        await _pass(world)
    p, [r] = await _state(world, pub)
    assert p.status != "published", (r.dataset_version, p.status)


async def test_executed_notebook_alone_does_not_count_as_a_scientific_result(session, admin_user, monkeypatch):

    a = _adapter()
    cs = await _launch(session, admin_user, monkeypatch, a)
    f = File(
        organization_id=admin_user.organization_id,
        filename="executed.ipynb",
        storage_uri=f"gs://storage/sessions/{cs.id}/outputs/executed.ipynb",
        file_type="ipynb",
    )
    session.add(f)
    await session.flush()
    session.add(NotebookSessionFile(session_id=cs.id, file_id=f.id, access_type="output"))
    await session.commit()
    with patch("app.services.validation_driver_service.get_storage_adapter") as get:
        get.return_value.read_text = AsyncMock(return_value='{"cells": []}')
        answer = await ValidationDriverService._read_reproduction_output(session, cs)
    assert answer is None, answer


async def test_missing_working_bucket_keeps_owed_pod(adapter):
    core = _owned()
    adapter._get_k8s_core_client = lambda: core

    def stream(fn, **kw):
        return _shell_output(" ".join(kw["command"]), 0)

    with (
        patch("app.adapters.registry.get_storage_adapter", return_value=_storage()),
        patch("kubernetes.stream.stream", side_effect=stream),
    ):
        result = await adapter._k8s_terminate_session(
            session_id=42,
            pod_name=POD,
            user_id=7,
            namespace="bioaf-notebooks",
            gcs_home_prefix="s3://bioaf-working/notebooks/7/",
            working_bucket="",
            session_type="jupyter",
            ran=True,
        )
    assert POD in core.pods and not result.get("saved"), (
        core.deletes(),
        result.get("saved"),
    )


async def test_teardown_leaves_mismatched_record_alone(session, admin_user, db_engine):

    r = CellxgeneViewerWorkload(
        organization_id=admin_user.organization_id,
        publication_id=7,
        attempt="a7",
        cluster_instance="old-cluster",
        namespace="bioaf-cellxgene",
        deployment_name="cellxgene-7",
        service_name="cellxgene-7",
        service_uid="old-uid",
        state="serving",
    )
    session.add(r)
    await session.commit()
    cluster = FakeCluster([[_svc(7, attempt="a7", uid="different-uid")], []])
    try:
        await _run(cluster, async_sessionmaker(db_engine, expire_on_commit=False))
    except ViewerListenerCleanupIncomplete:
        pass
    assert not cluster.released, [(w.cluster_instance, w.service_uid) for w in cluster.released]


async def test_missing_version_at_publication_readiness(session, world):
    with patch(
        "app.services.cellxgene_service._dataset_version",
        side_effect=["version-A", None],
    ):
        pub = await _publish(session, world)
        world["fake"].observation = ViewerObservation(phase="ready", address="192.0.2.1")
        await _pass(world)
    p, [r] = await _state(world, pub)
    assert p.status != "published", (r.dataset_version, p.status)


@pytest.mark.parametrize("exit_code", [0, 1])
@pytest.mark.parametrize("provider", [GcsStorageProvider, S3StorageProvider])
async def test_headless_roundtrip_preserves_org(session, admin_user, monkeypatch, adapter, exit_code, provider):

    async def launch(spec):
        with patch(
            "app.adapters.registry.get_storage_adapter",
            return_value=provider.__new__(provider),
        ):
            manifest = adapter._build_pod_manifest(spec)
        sid = spec["session_id"]
        pod = notebook_pod(
            sid,
            spec["user_id"],
            "headless",
            notebook="terminated",
            labels=manifest["metadata"]["labels"],
        )
        pod.status.container_statuses[0].state.terminated.exit_code = exit_code
        core.pods[pod.metadata.name] = pod
        return SessionInfo(
            session_id=str(sid),
            status=ServiceState.STARTING,
            pod_name=pod.metadata.name,
            namespace=pod.metadata.namespace,
            pod_uid=pod.metadata.uid,
        )

    core = FakeCore()
    core.delete_is_immediate = True
    adapter._get_k8s_core_client = lambda: core
    adapter._get_api_client_async = AsyncMock()
    adapter._gke.client_instance = lambda: "instance-a"  # a launch needs its cluster instance (eighth review)
    adapter.launch_session = AsyncMock(side_effect=launch)
    cs = await _launch(session, admin_user, monkeypatch, adapter)
    storage = provider.__new__(provider)
    storage.list_objects = AsyncMock(return_value=[])
    storage.cli_auth_command = lambda key: ""
    execs = []

    def stream(fn, **kw):
        cmd = " ".join(kw["command"])
        execs.append(cmd)
        return _shell_output(cmd, 0)

    with (
        patch("app.adapters.registry.get_storage_adapter", return_value=storage),
        patch("kubernetes.stream.stream", side_effect=stream),
        patch.object(
            NotebookExecutionService,
            "_working_bucket",
            AsyncMock(return_value="bioaf-working"),
        ),
    ):
        await _poll(session, cs, adapter)
    state = cs.provider_metadata["lifecycle"]["cleanup"]
    assert execs and not core.pods and state["state"] == "complete", (
        exit_code,
        cs.status,
        state,
        len(execs),
        list(core.pods),
    )


async def test_teardown_refuses_a_recorded_attempt_when_the_cluster_cannot_be_confirmed(session, admin_user, db_engine):
    """Second review: an unreadable current cluster instance never passes verification."""
    r = CellxgeneViewerWorkload(
        organization_id=admin_user.organization_id,
        publication_id=8,
        attempt="a8",
        cluster_instance="recorded-cluster",
        namespace="bioaf-cellxgene",
        deployment_name="cellxgene-8",
        service_name="cellxgene-8",
        service_uid="svc-8",
        state="serving",
    )
    session.add(r)
    await session.commit()
    cluster = FakeCluster([[_svc(8, attempt="a8", uid="svc-8")], []], instance=None)  # no readable cluster instance
    with pytest.raises(ViewerListenerCleanupIncomplete, match="cannot be confirmed"):
        await _run(cluster, async_sessionmaker(db_engine, expire_on_commit=False))
    assert not cluster.released


async def test_a_publication_deleted_during_its_publish_answers_404(client, session, world, admin_token):
    from app.services.component_service import ComponentService

    with (
        patch.object(ComponentService, "is_enabled", AsyncMock(return_value=True)),
        patch("app.adapters.registry.require_capability"),
        patch.object(CellxgeneService, "get_publication", AsyncMock(return_value=None)),
    ):
        response = await client.post(
            "/api/cellxgene/publish",
            json={"file_id": world["file"], "dataset_name": "DS"},
            headers={"Authorization": f"Bearer {admin_token}"},
        )
    assert response.status_code == 404


# -- third review ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "missing", ["cluster_instance", "service_uid", "both"], ids=["no instance", "no service uid", "neither"]
)
async def test_teardown_refuses_a_recorded_attempt_without_complete_ownership_evidence(
    session, admin_user, db_engine, missing
):
    """Third review: a recorded attempt with no recorded cluster instance or Service UID was released."""
    r = CellxgeneViewerWorkload(
        organization_id=admin_user.organization_id,
        publication_id=9,
        attempt="a9",
        cluster_instance=None if missing in ("cluster_instance", "both") else "instance-a",
        namespace="bioaf-cellxgene",
        deployment_name="cellxgene-9",
        service_name="cellxgene-9",
        service_uid=None if missing in ("service_uid", "both") else "svc-9",
        state="serving",
    )
    session.add(r)
    await session.commit()
    cluster = FakeCluster([[_svc(9, attempt="a9", uid="svc-9")], []])
    cluster.workload_cluster_instance = AsyncMock(return_value="instance-a")
    with pytest.raises(ViewerListenerCleanupIncomplete):
        await _run(cluster, async_sessionmaker(db_engine, expire_on_commit=False))
    assert not cluster.released


async def test_readiness_and_unpublish_at_once_never_deadlock(session, world):
    """Third review: Unpublish's autoflush locked the publication before the attempt record."""
    import asyncio

    pub_id = await _publish(session, world)
    fake = world["fake"]
    observing, proceed = asyncio.Event(), asyncio.Event()

    async def observe(workload):
        observing.set()
        await proceed.wait()
        return ViewerObservation(phase="ready", address="192.0.2.1")

    fake.observe_viewer = observe
    reconcile = asyncio.create_task(_pass(world))
    await asyncio.wait_for(observing.wait(), 5)

    async def unpublish():
        async with world["factory"]() as db:
            pub = await CellxgeneService.unpublish_dataset(db, world["org"], pub_id, world["user"])
            await db.commit()
            return pub

    withdraw = asyncio.create_task(unpublish())
    await asyncio.sleep(0.5)  # Unpublish is now waiting on the attempt the pass holds
    proceed.set()
    counts, pub = await asyncio.wait_for(asyncio.gather(reconcile, withdraw), 15)
    assert counts["errors"] == 0
    assert pub.status == "unpublished"
    p, _ = await _state(world, pub_id)
    assert p.status == "unpublished"


async def test_a_file_deleted_while_unpublish_releases_its_viewer_raises_nothing(session, world):
    """Third review: the publication row vanished under Unpublish, whose flush raised StaleDataError."""
    from sqlalchemy import delete

    from app.services.cellxgene_service import retain_viewers_of_deleted_file

    pub_id = await _publish(session, world)
    fake = world["fake"]
    original = fake.release_viewer

    async def release(workload, *, service_only=False):
        async with world["factory"]() as db:  # File deletion, committed while the release is in flight
            await retain_viewers_of_deleted_file(db, world["file"], world["org"])
            await db.execute(delete(CellxgenePublication).where(CellxgenePublication.file_id == world["file"]))
            await db.commit()
        return await original(workload, service_only=service_only)

    fake.release_viewer = release
    async with world["factory"]() as db:
        await CellxgeneService.unpublish_dataset(db, world["org"], pub_id, world["user"])
        await db.commit()
    p, [r] = await _state(world, pub_id)
    assert p is None
    assert r.state == "released" and r.publication_deleted_at is not None


# -- fifth review ---------------------------------------------------------------------------------


async def test_a_file_deleted_while_publishing_never_gets_a_viewer(session, world):
    """Fifth review: deletion committed between the publish's File check and its record; the stored object
    (shared with another File) was still readable, and a public viewer was requested."""
    from app.services import cellxgene_service as svc

    async def deleted_meanwhile(uri):
        async with world["factory"]() as db:
            f = await db.get(File, world["file"])
            f.deleted_at = datetime.now(timezone.utc)
            await db.commit()
        return "generation:1"  # the object itself remains (another File references it)

    with patch.object(svc, "_dataset_version", side_effect=deleted_meanwhile):
        pub_id = await _publish(session, world)
    assert world["fake"].deployed == []
    p, [r] = await _state(world, pub_id)
    assert p.status == "failed"
    assert r.state == "released"


# -- seventh review ---------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_two_workers_on_one_study_launch_one_execution(session, admin_user, monkeypatch, db_engine):
    """Seventh review: two workers each created and launched a session; the study kept the second."""
    import asyncio
    import itertools

    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app.models.validation_study import ValidationStudy

    ids = itertools.count(900)
    launches: list[int] = []

    async def _fake_exec(db, **k):
        await asyncio.sleep(0.3)  # the launch takes a moment; the other worker arrives meanwhile
        reserved = _NS(id=next(ids), status="pending")
        await k["on_reserved"](reserved)
        await db.commit()
        launches.append(reserved.id)
        return _NS(id=reserved.id, status="running")

    monkeypatch.setattr(NotebookExecutionService, "execute_template", _fake_exec)
    study = await ValidationStudyService.create_study(session, admin_user.organization_id, admin_user.id)
    study.state = "reproducing"
    study.evidence_json = {"level3": {"template_id": 1, "kind": "gene"}}
    await session.commit()
    factory = async_sessionmaker(db_engine, expire_on_commit=False)

    async def worker():
        async with factory() as db:
            row = await db.get(ValidationStudy, study.id)
            await ValidationDriverService._handle_reproducing(db, row)
            await db.commit()

    await asyncio.wait_for(asyncio.gather(worker(), worker()), 15)
    assert len(launches) == 1
    async with factory() as db:
        row = await db.get(ValidationStudy, study.id)
        assert row is not None
        assert (row.evidence_json or {})["level3_run_session_id"] == launches[0]


async def test_a_publication_whose_cluster_lookup_failed_creates_nothing(session, world):
    """Seventh review, superseded by the review of 18327fd9 (finding 1): the publish-time lookup failed. Without a
    verified deployment target nothing is created (a deploy's own report is never a substitute: every later
    observation and release must be verified against the target recorded before the create)."""
    fake = world["fake"]

    async def unreadable():
        return None

    fake.workload_cluster_instance = unreadable
    pub_id = await _publish(session, world)
    pub, [r] = await _state(world, pub_id)
    assert fake.deployed == []
    assert (pub.status, r.state, r.cluster_instance) == ("failed", "released", None)


async def test_a_worker_never_launches_for_a_study_that_left_reproducing(session, admin_user, monkeypatch, db_engine):
    """Eighth review: a worker holding a stale copy launched after the study had entered ``error``."""
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app.models.validation_study import ValidationStudy

    launched = AsyncMock()
    monkeypatch.setattr(NotebookExecutionService, "execute_template", launched)
    study = await ValidationStudyService.create_study(session, admin_user.organization_id, admin_user.id)
    study.state = "reproducing"
    study.evidence_json = {"level3": {"template_id": 1, "kind": "gene"}}
    await session.commit()
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory() as stale_db:
        stale = await stale_db.get(ValidationStudy, study.id)
        async with factory() as db:
            row = await db.get(ValidationStudy, study.id)
            assert row is not None
            row.state = "error"
            await db.commit()
        await ValidationDriverService._handle_reproducing(stale_db, stale)
        await stale_db.commit()
    launched.assert_not_awaited()


# -- ninth review ---------------------------------------------------------------------------------


async def test_an_unbound_interactive_record_is_never_acted_on_until_the_upgrade_step_binds_it(
    session, admin_user, db_engine, monkeypatch, mode_adapter_factory
):
    """Ninth and tenth reviews: no inferred identity. A record without a recorded instance is never
    acted on (a namesake would be indistinguishable); the operator's upgrade step records its identity,
    after which cleanup resumes and releases exactly its own objects."""
    from datetime import timedelta

    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app.services.notebook_lifecycle import bind_records_at_upgrade
    from tests.support.notebook_k8s_fakes import notebook_pod, notebook_service
    from tests.test_notebook_lifecycle_state import T0, _k8s, _pass, _row, _seed

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    ns = await _seed(session, admin_user, status="failed", unbound=True)
    core = FakeCore(pods=[notebook_pod(ns.id, ns.user_id)], services=[notebook_service(ns.id)])
    core.delete_is_immediate = True
    adapter = _k8s(mode_adapter_factory, monkeypatch, core)
    adapter._get_api_client_async = AsyncMock()
    await _pass(factory, adapter, monkeypatch, T0 + timedelta(days=3))
    assert core.deletes() == []
    assert (await _row(factory, ns.id)).provider_metadata["lifecycle"]["cleanup"]["state"] == "blocked"

    async with factory() as db:
        report = await bind_records_at_upgrade(db, adapter, apply=False)  # the report writes nothing
    assert [(f.session_id, f.state) for f in report] == [(ns.id, "bound")]
    assert "cluster_instance" not in (await _row(factory, ns.id)).provider_metadata["lifecycle"]
    async with factory() as db:
        await bind_records_at_upgrade(db, adapter, apply=True)
    lifecycle = (await _row(factory, ns.id)).provider_metadata["lifecycle"]
    assert (lifecycle["pod_uid"], lifecycle["service_uid"]) == ("pod-uid-1", "svc-uid-1")
    assert lifecycle["cleanup"]["state"] == "pending"  # blocked only for want of identity: resumed
    await _pass(factory, adapter, monkeypatch, T0 + timedelta(days=3))
    assert {d[1] for d in core.deletes()} == {"pod", "service"}


async def test_the_upgrade_step_never_binds_a_record_whose_names_hold_something_else(
    session, admin_user, db_engine, monkeypatch, mode_adapter_factory
):
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app.services.notebook_lifecycle import bind_records_at_upgrade
    from tests.support.notebook_k8s_fakes import notebook_pod
    from tests.test_notebook_lifecycle_state import _k8s, _row, _seed

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    ns = await _seed(session, admin_user, status="failed", unbound=True)
    core = FakeCore(pods=[notebook_pod(ns.id, ns.user_id + 999)])  # another user's Pod under its name
    adapter = _k8s(mode_adapter_factory, monkeypatch, core)
    adapter._get_api_client_async = AsyncMock()
    async with factory() as db:
        [finding] = await bind_records_at_upgrade(db, adapter, apply=True)
    assert finding.state == "foreign"
    assert "cluster_instance" not in (await _row(factory, ns.id)).provider_metadata["lifecycle"]


@pytest.mark.parametrize("case", ["replacement service", "replacement pod on retry", "appears after absence"])
async def test_interactive_cleanup_acts_only_on_recorded_uids(
    session, admin_user, db_engine, monkeypatch, mode_adapter_factory, case
):
    """Tenth review: a replacement Service, a replacement Pod on a retry, and objects appearing after an
    absence were deleted. Identity is the recorded UIDs, per object, on every attempt."""
    from datetime import timedelta

    from sqlalchemy.ext.asyncio import async_sessionmaker

    from tests.support.notebook_k8s_fakes import notebook_pod, notebook_service
    from tests.test_notebook_lifecycle_state import T0, _k8s, _pass, _seed

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    ns = await _seed(session, admin_user, status="failed")  # bound: pod-uid-1, svc-uid-1
    if case == "replacement service":
        core = FakeCore(services=[notebook_service(ns.id, uid="svc-replacement")])
    elif case == "replacement pod on retry":
        core = FakeCore(pods=[notebook_pod(ns.id, ns.user_id, uid="pod-replacement")])
    else:
        core = FakeCore()
    core.delete_is_immediate = True
    adapter = _k8s(mode_adapter_factory, monkeypatch, core)
    await _pass(factory, adapter, monkeypatch, T0 + timedelta(days=3))
    if case == "appears after absence":
        # Same names and labels, after the first pass found nothing (no launch window is open).
        core.pods[f"bioaf-notebook-{ns.id}"] = notebook_pod(ns.id, ns.user_id, uid="pod-later")
        core.services[f"bioaf-notebook-svc-{ns.id}"] = notebook_service(ns.id, uid="svc-later")
        await _pass(factory, adapter, monkeypatch, T0 + timedelta(days=3))
    assert core.deletes() == [], core.deletes()


async def test_a_delayed_interactive_launch_is_cleaned_up_once_it_appears(
    session, admin_user, db_engine, monkeypatch, mode_adapter_factory
):
    """Tenth review: after a lost launch reply cleanup read ``complete`` before the Pod appeared."""
    from datetime import timedelta

    from sqlalchemy.ext.asyncio import async_sessionmaker

    from tests.support.notebook_k8s_fakes import notebook_pod, notebook_service
    from tests.test_notebook_lifecycle_state import CLUSTER, _k8s, _pass, _row, _seed

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    now = datetime.now(timezone.utc)
    lifecycle = {
        "reserved_at": now.isoformat(),
        "cluster": CLUSTER,
        "cluster_instance": "instance-test",
        "late_launch_until": (now + timedelta(hours=1)).isoformat(),  # the reply was lost: still open
        "cleanup": {"state": "pending"},
    }
    ns = await _seed(session, admin_user, status="failed", metadata={"lifecycle": lifecycle}, unbound=True)
    core = FakeCore()
    core.delete_is_immediate = True
    adapter = _k8s(mode_adapter_factory, monkeypatch, core)
    await _pass(factory, adapter, monkeypatch, now)
    assert (await _row(factory, ns.id)).provider_metadata["lifecycle"]["cleanup"]["state"] == "pending"
    core.pods[f"bioaf-notebook-{ns.id}"] = notebook_pod(ns.id, ns.user_id, uid="late-uid")
    core.services[f"bioaf-notebook-svc-{ns.id}"] = notebook_service(ns.id, uid="late-svc")
    await _pass(factory, adapter, monkeypatch, now)
    assert {d[1] for d in core.deletes()} == {"pod", "service"}


# -- eleventh review ------------------------------------------------------------------------------


def _exec_log(monkeypatch, core):
    """Record exec commands and deletes, in order, through the real adapter."""
    from tests.test_notebook_terminate_safety import _shell_output

    log: list[str] = []

    def stream(fn, **kw):
        command = " ".join(kw.get("command") or [])
        log.append("exec " + command)
        return _shell_output(command, 0)

    original = core.delete_namespaced_pod

    def delete(name, namespace, body=None, **kw):
        log.append("delete " + name)
        return original(name, namespace, body, **kw)

    core.delete_namespaced_pod = delete
    monkeypatch.setattr("kubernetes.stream.stream", stream)
    return log


async def test_a_stop_before_the_upgrade_step_still_saves_once_it_is_bound(
    session, admin_user, db_engine, monkeypatch, mode_adapter_factory, working_bucket
):
    """Eleventh review: a Stop blocked for want of identity recorded no owed save; after the upgrade step
    the cleanup deleted the Pod without a single save command."""
    from datetime import timedelta

    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app.services import notebook_service as svc_module
    from app.services.notebook_lifecycle import bind_records_at_upgrade
    from app.services.notebook_service import NotebookService
    from tests.support.notebook_k8s_fakes import notebook_pod, notebook_service
    from tests.test_notebook_lifecycle_state import T0, _k8s, _pass, _row, _seed
    from tests.test_notebook_terminate_safety import _storage

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    ns = await _seed(session, admin_user, status="running", unbound=True)
    ns.gcs_home_prefix = f"s3://bioaf-working/notebooks/{ns.id}/"
    await session.commit()
    core = FakeCore(pods=[notebook_pod(ns.id, ns.user_id)], services=[notebook_service(ns.id)])
    core.delete_is_immediate = True
    adapter = _k8s(mode_adapter_factory, monkeypatch, core)
    adapter._get_api_client_async = AsyncMock()
    monkeypatch.setattr(svc_module, "get_notebook_adapter", lambda: adapter)
    monkeypatch.setattr("app.adapters.registry.get_storage_adapter", lambda: _storage())
    log = _exec_log(monkeypatch, core)
    async with factory() as db:
        row = await db.get(type(ns), ns.id)
        await NotebookService.stop_session(db, row.id, admin_user.id)
        await db.commit()
    assert log == []  # nothing acted on before the step
    assert (await _row(factory, ns.id)).provider_metadata["lifecycle"]["cleanup"]["save_outputs"] is True
    async with factory() as db:
        await bind_records_at_upgrade(db, adapter, apply=True)
    await _pass(factory, adapter, monkeypatch, T0 + timedelta(minutes=5))
    deletes = [i for i, line in enumerate(log) if line.startswith("delete")]
    execs = [i for i, line in enumerate(log) if line.startswith("exec")]
    assert execs and deletes and min(deletes) > max(execs), log


async def test_the_upgrade_step_keeps_a_recorded_uid_and_never_binds_a_replacement(
    session, admin_user, db_engine, monkeypatch, mode_adapter_factory
):
    """Eleventh review: the step discarded recorded UIDs, then bound and deleted a replacement."""
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app.services.notebook_lifecycle import bind_records_at_upgrade
    from tests.support.notebook_k8s_fakes import notebook_pod, notebook_service
    from tests.test_notebook_lifecycle_state import T0, _k8s, _row, _seed

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    lifecycle = {"reserved_at": T0.isoformat(), "pod_uid": "original-pod"}  # launched; its instance was not read
    ns = await _seed(session, admin_user, status="failed", metadata={"lifecycle": lifecycle}, unbound=True)
    core = FakeCore(pods=[notebook_pod(ns.id, ns.user_id, uid="replacement-pod")], services=[notebook_service(ns.id)])
    adapter = _k8s(mode_adapter_factory, monkeypatch, core)
    adapter._get_api_client_async = AsyncMock()
    async with factory() as db:
        [finding] = await bind_records_at_upgrade(db, adapter, apply=True)
    assert finding.state == "foreign"
    assert (await _row(factory, ns.id)).provider_metadata["lifecycle"]["pod_uid"] == "original-pod"


async def test_the_upgrade_step_never_overwrites_a_newer_identity_and_reopens_a_concurrent_stop(
    session, admin_user, db_engine, monkeypatch, mode_adapter_factory
):
    """Eleventh review: the step overwrote an identity recorded meanwhile, reported success for an update
    that matched nothing, and left a session stopped meanwhile blocked for good."""
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app.services.notebook_lifecycle import IDENTITY_STEP_DETAIL, bind_records_at_upgrade
    from tests.support.notebook_k8s_fakes import notebook_pod, notebook_service
    from tests.test_notebook_lifecycle_state import _k8s, _row, _seed

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    newer = await _seed(session, admin_user, status="running", unbound=True)
    stopped = await _seed(session, admin_user, status="running", unbound=True)
    core = FakeCore(
        pods=[notebook_pod(newer.id, newer.user_id), notebook_pod(stopped.id, stopped.user_id, uid="pod-2")],
        services=[notebook_service(newer.id), notebook_service(stopped.id, uid="svc-2")],
    )
    adapter = _k8s(mode_adapter_factory, monkeypatch, core)
    adapter._get_api_client_async = AsyncMock()
    original = adapter.read_owned_identity

    async def read_then_race(workload):
        found = await original(workload)
        async with factory() as db:  # meanwhile: one record is bound by something else, one is stopped
            row = await db.get(type(newer), workload.session_id)
            lc = dict(row.provider_metadata["lifecycle"])
            if workload.session_id == newer.id:
                lc["cluster_instance"] = "newer-instance"
            else:
                row.status = "stopped"
                lc["cleanup"] = {"state": "blocked", "detail": IDENTITY_STEP_DETAIL, "save_outputs": True}
            row.provider_metadata = {**row.provider_metadata, "lifecycle": lc}
            await db.commit()
        return found

    adapter.read_owned_identity = read_then_race
    async with factory() as db:
        findings = {f.session_id: f.state for f in await bind_records_at_upgrade(db, adapter, apply=True)}
    assert findings[newer.id] == "changed"
    assert (await _row(factory, newer.id)).provider_metadata["lifecycle"]["cluster_instance"] == "newer-instance"
    cleanup = (await _row(factory, stopped.id)).provider_metadata["lifecycle"]["cleanup"]
    assert cleanup["state"] == "pending" and cleanup["save_outputs"] is True


async def test_a_launch_windows_adopted_uids_are_kept_for_every_retry(
    session, admin_user, db_engine, monkeypatch, mode_adapter_factory
):
    """Eleventh review: cleanup inside the launch window did not persist what it adopted, so a retry
    deleted a replacement Pod and Service."""
    from datetime import datetime, timedelta, timezone

    from sqlalchemy.ext.asyncio import async_sessionmaker

    from tests.support.notebook_k8s_fakes import notebook_pod, notebook_service
    from tests.test_notebook_lifecycle_state import CLUSTER, _k8s, _pass, _row, _seed

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    now = datetime.now(timezone.utc)
    lifecycle = {
        "reserved_at": now.isoformat(),
        "cluster": CLUSTER,
        "cluster_instance": "instance-test",
        "late_launch_until": (now + timedelta(hours=1)).isoformat(),
        "cleanup": {"state": "pending"},
    }
    ns = await _seed(session, admin_user, status="failed", metadata={"lifecycle": lifecycle}, unbound=True)
    core = FakeCore(
        pods=[notebook_pod(ns.id, ns.user_id, uid="launched")], services=[notebook_service(ns.id, uid="svc-l")]
    )
    core.errors[("delete", "pod", f"bioaf-notebook-{ns.id}")] = 500  # the first release fails
    core.errors[("delete", "service", f"bioaf-notebook-svc-{ns.id}")] = 500
    adapter = _k8s(mode_adapter_factory, monkeypatch, core)
    await _pass(factory, adapter, monkeypatch, now)
    recorded = (await _row(factory, ns.id)).provider_metadata["lifecycle"]
    assert (recorded["pod_uid"], recorded["service_uid"]) == ("launched", "svc-l")
    core.errors.clear()
    core.pods[f"bioaf-notebook-{ns.id}"] = notebook_pod(ns.id, ns.user_id, uid="replacement")
    core.services[f"bioaf-notebook-svc-{ns.id}"] = notebook_service(ns.id, uid="svc-replacement")
    calls_before = len(core.deletes())
    await _pass(factory, adapter, monkeypatch, now)
    assert [
        c for c in core.deletes()[calls_before:] if c[0] == "delete" and c[4] in ("replacement", "svc-replacement")
    ] == []
    assert core.pods[f"bioaf-notebook-{ns.id}"].metadata.uid == "replacement"


async def test_a_launch_settled_after_a_stop_or_readiness_keeps_its_uids(session, admin_user, db_engine):
    """Eleventh review: a concurrent Stop dropped the Service UID; readiness finishing first left both UIDs
    unrecorded, so Stop and save were impossible afterwards."""
    from types import SimpleNamespace

    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app.services.notebook_service import _complete_reserved_launch
    from tests.test_notebook_lifecycle_state import _row, _seed

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    for status in ("stopped", "running"):
        ns = await _seed(session, admin_user, status=status, metadata={"lifecycle": {"reserved_at": "x"}}, unbound=True)
        result = SimpleNamespace(
            status="starting",
            access_url=None,
            pod_uid="p-1",
            service_uid="s-1",
            cluster_instance="instance-test",
        )
        async with factory() as db:
            row = await db.get(type(ns), ns.id)
            await _complete_reserved_launch(db, row, result)
            await db.commit()
        lifecycle = (await _row(factory, ns.id)).provider_metadata["lifecycle"]
        assert (lifecycle["pod_uid"], lifecycle["service_uid"], lifecycle["cluster_instance"]) == (
            "p-1",
            "s-1",
            "instance-test",
        ), status
        assert (await _row(factory, ns.id)).status == status  # whatever moved it stands


async def test_an_access_secret_whose_owner_patch_failed_is_still_released(
    session, admin_user, db_engine, monkeypatch, mode_adapter_factory
):
    """Eleventh review: strict UID checks refused the Secret and cleanup reported complete with it left behind. Its
    launch records the UID it created (review of 14e54543), so the Secret is released under it."""
    from datetime import timedelta

    from kubernetes.client import V1ObjectMeta, V1Secret
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from tests.test_notebook_lifecycle_state import T0, _k8s, _pass, _row, _seed

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    ns = await _seed(session, admin_user, status="failed")
    row = await _row(factory, ns.id)
    await _set_lifecycle(factory, ns.id, {**row.provider_metadata["lifecycle"], "access_secret_uid": "secret-uid"})
    core = FakeCore()
    core.delete_is_immediate = True
    name = f"bioaf-notebook-access-{ns.id}"
    core.secrets[name] = V1Secret(
        metadata=V1ObjectMeta(
            name=name,
            namespace="bioaf-notebooks",
            uid="secret-uid",
            # As every access Secret is created (bioAF's ownership labels, managed label included).
            labels={
                "bioaf.io/managed": "true",
                "bioaf.io/session": str(ns.id),
                "bioaf.io/user": str(ns.user_id),
                "bioaf.io/type": "jupyter",
            },
        )
    )
    adapter = _k8s(mode_adapter_factory, monkeypatch, core)
    await _pass(factory, adapter, monkeypatch, T0 + timedelta(days=1))
    assert name not in core.secrets
    assert (await _row(factory, ns.id)).provider_metadata["lifecycle"]["cleanup"]["state"] == "complete"


async def test_a_replacement_service_never_supplies_the_sessions_address(
    session, admin_user, db_engine, monkeypatch, mode_adapter_factory
):
    """Eleventh review: a replacement Service's address made the session ``running``."""
    from datetime import timedelta

    from sqlalchemy.ext.asyncio import async_sessionmaker

    from tests.support.notebook_k8s_fakes import notebook_pod, notebook_service
    from tests.test_notebook_lifecycle_state import T0, _k8s, _pass, _row, _seed

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    ns = await _seed(session, admin_user)  # starting; recorded svc-uid-1
    core = FakeCore(pods=[notebook_pod(ns.id, ns.user_id)], services=[notebook_service(ns.id, uid="svc-replacement")])
    adapter = _k8s(mode_adapter_factory, monkeypatch, core, url="http://9.9.9.9:8888")
    await _pass(factory, adapter, monkeypatch, T0 + timedelta(minutes=2))
    row = await _row(factory, ns.id)
    assert row.access_url != "http://9.9.9.9:8888"
    assert row.status != "running"


async def test_a_stop_during_a_launch_whose_worker_then_dies_still_cleans_up_its_objects(
    session, admin_user, db_engine, monkeypatch, mode_adapter_factory, working_bucket
):
    """Eleventh review: Stop found nothing yet and recorded ``complete``; the launch worker then created the
    Pod, Service and Secret and died, and nothing ever released them."""
    from datetime import datetime, timedelta, timezone

    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app.services import notebook_service as svc_module
    from app.services.notebook_service import NotebookService
    from tests.support.notebook_k8s_fakes import notebook_pod, notebook_service
    from tests.test_notebook_lifecycle_state import CLUSTER, _k8s, _pass, _row, _seed

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    now = datetime.now(timezone.utc)
    lifecycle = {
        "reserved_at": now.isoformat(),
        "cluster": CLUSTER,
        "cluster_instance": "instance-test",
        "late_launch_until": (now + timedelta(hours=1)).isoformat(),
    }
    ns = await _seed(session, admin_user, status="pending", metadata={"lifecycle": lifecycle}, unbound=True)
    core = FakeCore()
    core.delete_is_immediate = True
    adapter = _k8s(mode_adapter_factory, monkeypatch, core)
    monkeypatch.setattr(svc_module, "get_notebook_adapter", lambda: adapter)
    async with factory() as db:
        await NotebookService.stop_session(db, ns.id, admin_user.id)
        await db.commit()
    assert (await _row(factory, ns.id)).provider_metadata["lifecycle"]["cleanup"]["state"] == "pending"
    core.pods[f"bioaf-notebook-{ns.id}"] = notebook_pod(ns.id, ns.user_id, uid="late")
    core.services[f"bioaf-notebook-svc-{ns.id}"] = notebook_service(ns.id, uid="late-svc")
    await _pass(factory, adapter, monkeypatch, now)
    assert {d[1] for d in core.deletes()} == {"pod", "service"}


# -- twelfth review -------------------------------------------------------------------------------


def _window_lifecycle(**extra):
    from datetime import datetime, timedelta, timezone

    from tests.test_notebook_lifecycle_state import CLUSTER

    now = datetime.now(timezone.utc)
    return {
        "reserved_at": now.isoformat(),
        "cluster": CLUSTER,
        "cluster_instance": "instance-test",
        "late_launch_until": (now + timedelta(hours=1)).isoformat(),
        **extra,
    }


async def test_a_refresh_between_the_check_and_the_client_never_deletes_on_another_cluster(
    mode_adapter_factory, monkeypatch
):
    """Twelfth review: release checked the instance, then a refresh handed it a client for another cluster."""
    from app.adapters.notebooks.kubernetes import NotebookClusterChangedError, notebook_workload
    from tests.support.notebook_k8s_fakes import notebook_pod, notebook_service
    from tests.test_notebook_lifecycle_state import _k8s

    other = FakeCore(pods=[notebook_pod(42, 7)], services=[notebook_service(42)])
    adapter = _k8s(mode_adapter_factory, monkeypatch, FakeCore())
    current = {"instance": "instance-test", "core": FakeCore()}

    def instance():
        seen = current["instance"]
        current.update(instance="other-instance", core=other)  # a concurrent refresh lands right after the check
        return seen

    adapter._gke.client_instance = instance
    adapter._get_k8s_core_client = lambda: current["core"]
    adapter._get_api_client_async = AsyncMock()
    workload = notebook_workload(42, 7, "jupyter").model_copy(
        update={"cluster_instance": "instance-test", "pod_uid": "pod-uid-1", "service_uid": "svc-uid-1"}
    )
    with pytest.raises(NotebookClusterChangedError):
        await adapter.release_session_resources(workload)
    assert other.deletes() == []


@pytest.mark.parametrize("case", ["another worker adopted first", "identity unreadable"])
async def test_launch_window_cleanup_acts_only_on_the_uids_recorded(
    session, admin_user, db_engine, monkeypatch, mode_adapter_factory, case
):
    """Twelfth review: a worker that lost the adoption race went on by labels (replacements deleted), and a
    failed identity read still let cleanup proceed."""
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from tests.support.notebook_k8s_fakes import notebook_pod, notebook_service
    from tests.test_notebook_lifecycle_state import _k8s, _pass, _row, _seed

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    ns = await _seed(
        session,
        admin_user,
        status="failed",
        metadata={"lifecycle": _window_lifecycle(cleanup={"state": "pending"})},
        unbound=True,
    )
    core = FakeCore(
        pods=[notebook_pod(ns.id, ns.user_id, uid="replacement")], services=[notebook_service(ns.id, uid="svc-r")]
    )
    core.delete_is_immediate = True
    adapter = _k8s(mode_adapter_factory, monkeypatch, core)
    original = adapter.read_owned_identity

    async def racing(workload):
        if case == "identity unreadable":
            return {"state": "unreadable"}
        found = await original(workload)
        async with factory() as db:  # the other worker recorded the launch's own UIDs first
            row = await db.get(type(ns), ns.id)
            lc = {**row.provider_metadata["lifecycle"], "pod_uid": "original", "service_uid": "svc-o"}
            row.provider_metadata = {**row.provider_metadata, "lifecycle": lc}
            await db.commit()
        return found

    adapter.read_owned_identity = racing
    await _pass(factory, adapter, monkeypatch, None)
    assert core.deletes() == [], core.deletes()
    if case == "another worker adopted first":
        assert (await _row(factory, ns.id)).provider_metadata["lifecycle"]["pod_uid"] == "original"


async def test_a_crash_after_deleting_leaves_the_adopted_uids_recorded(
    session, admin_user, db_engine, monkeypatch, mode_adapter_factory
):
    """Twelfth review: adopted UIDs were committed after the deletes; a crash in between let the next
    attempt adopt (and delete) replacements."""
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from tests.support.notebook_k8s_fakes import notebook_pod, notebook_service
    from tests.test_notebook_lifecycle_state import _k8s, _pass, _row, _seed

    class _Crash(BaseException):
        pass

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    ns = await _seed(
        session,
        admin_user,
        status="failed",
        metadata={"lifecycle": _window_lifecycle(cleanup={"state": "pending"})},
        unbound=True,
    )
    core = FakeCore(
        pods=[notebook_pod(ns.id, ns.user_id, uid="launched")], services=[notebook_service(ns.id, uid="svc-l")]
    )
    core.delete_is_immediate = True
    adapter = _k8s(mode_adapter_factory, monkeypatch, core)
    delete = core.delete_namespaced_pod

    def delete_then_crash(name, namespace, body=None, **kw):
        delete(name, namespace, body, **kw)
        raise _Crash()

    core.delete_namespaced_pod = delete_then_crash
    with pytest.raises(_Crash):
        await _pass(factory, adapter, monkeypatch, None)
    recorded = (await _row(factory, ns.id)).provider_metadata["lifecycle"]
    assert (recorded["pod_uid"], recorded["service_uid"]) == ("launched", "svc-l")  # durable before the delete
    core.delete_namespaced_pod = delete
    core.pods[f"bioaf-notebook-{ns.id}"] = notebook_pod(ns.id, ns.user_id, uid="replacement")
    before = len(core.deletes())
    await _pass(factory, adapter, monkeypatch, None)
    assert all(c[4] != "replacement" for c in core.deletes()[before:] if c[1] == "pod")
    assert core.pods[f"bioaf-notebook-{ns.id}"].metadata.uid == "replacement"


async def test_readiness_inside_the_launch_window_records_the_uids_before_running(
    session, admin_user, db_engine, monkeypatch, mode_adapter_factory
):
    """Twelfth review: readiness made the session ``running`` before the launch reply, with no UIDs recorded."""
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from tests.support.notebook_k8s_fakes import notebook_pod, notebook_service
    from tests.test_notebook_lifecycle_state import _k8s, _pass, _row, _seed

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    ns = await _seed(session, admin_user, status="starting", metadata={"lifecycle": _window_lifecycle()}, unbound=True)
    core = FakeCore(
        pods=[notebook_pod(ns.id, ns.user_id, uid="launched")], services=[notebook_service(ns.id, uid="svc-l")]
    )
    adapter = _k8s(mode_adapter_factory, monkeypatch, core, url="http://1.2.3.4:8888")
    await _pass(factory, adapter, monkeypatch, None)
    row = await _row(factory, ns.id)
    lifecycle = row.provider_metadata["lifecycle"]
    assert (lifecycle.get("pod_uid"), lifecycle.get("service_uid")) == ("launched", "svc-l")


@pytest.mark.parametrize("race", ["pod uid recorded meanwhile", "workload changed meanwhile"])
async def test_the_upgrade_step_refuses_a_record_that_changed_during_verification(
    session, admin_user, db_engine, monkeypatch, mode_adapter_factory, race
):
    """Twelfth review: the step overwrote a Pod UID recorded meanwhile, and reported ``bound`` after the
    record's workload reference changed."""
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app.services.notebook_lifecycle import bind_records_at_upgrade
    from tests.support.notebook_k8s_fakes import notebook_pod, notebook_service
    from tests.test_notebook_lifecycle_state import _k8s, _row, _seed

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    ns = await _seed(session, admin_user, status="running", unbound=True)
    core = FakeCore(pods=[notebook_pod(ns.id, ns.user_id)], services=[notebook_service(ns.id)])
    adapter = _k8s(mode_adapter_factory, monkeypatch, core)
    adapter._get_api_client_async = AsyncMock()
    original = adapter.read_owned_identity

    async def racing(workload):
        found = await original(workload)
        async with factory() as db:
            row = await db.get(type(ns), ns.id)
            if race == "pod uid recorded meanwhile":
                lc = {**row.provider_metadata["lifecycle"], "pod_uid": "recorded-meanwhile"}
                row.provider_metadata = {**row.provider_metadata, "lifecycle": lc}
            else:
                row.compute_job_ref = "bioaf-notebook-relaunched"
            await db.commit()
        return found

    adapter.read_owned_identity = racing
    async with factory() as db:
        [finding] = await bind_records_at_upgrade(db, adapter, apply=True)
    assert finding.state == "changed"
    lifecycle = (await _row(factory, ns.id)).provider_metadata["lifecycle"]
    assert "cluster_instance" not in lifecycle
    if race == "pod uid recorded meanwhile":
        assert lifecycle["pod_uid"] == "recorded-meanwhile"


async def test_an_access_secret_attached_to_an_unverified_pod_is_never_deleted(
    session, admin_user, db_engine, monkeypatch, mode_adapter_factory
):
    """Twelfth review: with no Pod UID recorded, a Secret naming some Pod owner was deleted anyway."""
    from datetime import timedelta

    from kubernetes.client import V1ObjectMeta, V1OwnerReference, V1Secret
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from tests.support.notebook_identity import bound
    from tests.test_notebook_lifecycle_state import T0, _k8s, _pass, _seed

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    ns = await _seed(
        session, admin_user, status="failed", metadata={"lifecycle": bound({}, pod_uid=None)}, unbound=True
    )
    core = FakeCore()
    name = f"bioaf-notebook-access-{ns.id}"
    core.secrets[name] = V1Secret(
        metadata=V1ObjectMeta(
            name=name,
            namespace="bioaf-notebooks",
            uid="secret-uid",
            labels={"bioaf.io/session": str(ns.id), "bioaf.io/user": str(ns.user_id), "bioaf.io/type": "jupyter"},
            owner_references=[V1OwnerReference(api_version="v1", kind="Pod", name="x", uid="some-pod")],
        )
    )
    adapter = _k8s(mode_adapter_factory, monkeypatch, core)
    await _pass(factory, adapter, monkeypatch, T0 + timedelta(days=1))
    assert name in core.secrets


# -- plan amendment step 2 ------------------------------------------------------------------------


@pytest.mark.parametrize("pod_state", ["running", "failed"], ids=["replacement ready", "replacement failed"])
async def test_readiness_through_a_client_for_another_cluster_decides_nothing(
    session, admin_user, db_engine, monkeypatch, mode_adapter_factory, pod_state
):
    """Thirteenth review (finding 6): the status read ran on whichever cluster the cached client targeted,
    so a replacement reported the session running, or failed a healthy one."""
    from datetime import timedelta

    from sqlalchemy.ext.asyncio import async_sessionmaker

    from tests.support.notebook_k8s_fakes import notebook_pod, notebook_service
    from tests.test_notebook_lifecycle_state import T0, _k8s, _pass, _row, _seed

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    ns = await _seed(session, admin_user)  # starting, bound to instance-test
    pod = (
        notebook_pod(ns.id, ns.user_id)
        if pod_state == "running"
        else notebook_pod(ns.id, ns.user_id, notebook="terminated", phase="Failed")
    )
    original_cluster = FakeCore()  # the session's Pod is not visible yet on its own cluster
    other_cluster = FakeCore(pods=[pod], services=[notebook_service(ns.id)])
    adapter = _k8s(mode_adapter_factory, monkeypatch, original_cluster, url="http://9.9.9.9:8888")
    current = {"core": original_cluster, "instance": "instance-test"}

    async def checked_then_refreshed():
        seen = current["instance"]  # the service's check passes on the recorded cluster...
        current.update(core=other_cluster, instance="replacement-instance")  # ...then a refresh lands
        return seen

    adapter.workload_cluster_instance = checked_then_refreshed
    adapter._get_k8s_core_client = lambda: current["core"]
    adapter._gke.client_instance = lambda: current["instance"]
    await _pass(factory, adapter, monkeypatch, T0 + timedelta(minutes=2))
    row = await _row(factory, ns.id)
    assert row.status == "starting" and row.access_url is None


# -- amendment step 3: one conditional adoption write ---------------------------------------------


@pytest.mark.parametrize("race", ["workload reference changed", "launch window closed", "observed on another cluster"])
async def test_a_launch_window_adoption_writes_nothing_once_its_premises_changed(
    session, admin_user, db_engine, monkeypatch, mode_adapter_factory, race
):
    """The adoption write is conditional on the same record, workload reference, cluster and open window it
    read; a changed premise records nothing and authorizes nothing (deferred to a fresh decision)."""
    from datetime import datetime, timedelta, timezone

    from sqlalchemy.ext.asyncio import async_sessionmaker

    from tests.support.notebook_k8s_fakes import notebook_pod, notebook_service
    from tests.test_notebook_lifecycle_state import _k8s, _pass, _row, _seed

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    ns = await _seed(
        session,
        admin_user,
        status="failed",
        metadata={"lifecycle": _window_lifecycle(cleanup={"state": "pending"})},
        unbound=True,
    )
    core = FakeCore(
        pods=[notebook_pod(ns.id, ns.user_id, uid="launched")], services=[notebook_service(ns.id, uid="svc-l")]
    )
    core.delete_is_immediate = True
    adapter = _k8s(mode_adapter_factory, monkeypatch, core)
    original = adapter.read_owned_identity

    async def racing(workload):
        found = await original(workload)
        if race == "observed on another cluster":
            return found.model_copy(update={"cluster_instance": "other-instance"})
        async with factory() as db:
            row = await db.get(type(ns), ns.id)
            if race == "workload reference changed":
                row.compute_job_ref = "bioaf-notebook-elsewhere"
            else:
                past = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
                row.provider_metadata = {
                    **row.provider_metadata,
                    "lifecycle": {**row.provider_metadata["lifecycle"], "late_launch_until": past},
                }
            await db.commit()
        return found

    adapter.read_owned_identity = racing
    await _pass(factory, adapter, monkeypatch, None)
    assert core.deletes() == [], core.deletes()
    lifecycle = (await _row(factory, ns.id)).provider_metadata["lifecycle"]
    assert lifecycle.get("pod_uid") is None and lifecycle.get("service_uid") is None


@pytest.mark.parametrize("present", ["pod and service", "service only", "pod only", "neither"])
async def test_the_upgrade_step_keeps_known_uids_of_absent_objects_and_report_agrees_with_apply(
    session, admin_user, db_engine, monkeypatch, mode_adapter_factory, present
):
    """The step compares the row as read with the row as stored, independently of which objects survive: an
    absent object keeps its known UID, survivors are bound, and report and apply agree on unchanged input."""
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app.services.notebook_lifecycle import bind_records_at_upgrade
    from tests.support.notebook_k8s_fakes import notebook_pod, notebook_service
    from tests.test_notebook_lifecycle_state import T0, _k8s, _row, _seed

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    lifecycle = {"reserved_at": T0.isoformat(), "pod_uid": "original-pod", "service_uid": "original-svc"}
    ns = await _seed(session, admin_user, status="running", metadata={"lifecycle": lifecycle}, unbound=True)
    pods = [notebook_pod(ns.id, ns.user_id, uid="original-pod")] if "pod" in present else []
    services = [notebook_service(ns.id, uid="original-svc")] if "service" in present else []
    adapter = _k8s(mode_adapter_factory, monkeypatch, FakeCore(pods=pods, services=services))
    adapter._get_api_client_async = AsyncMock()
    async with factory() as db:
        [reported] = await bind_records_at_upgrade(db, adapter, apply=False)
    assert (
        "cluster_instance" not in (await _row(factory, ns.id)).provider_metadata["lifecycle"]
    )  # a report writes nothing
    async with factory() as db:
        [applied] = await bind_records_at_upgrade(db, adapter, apply=True)
    assert applied.state == reported.state == ("nothing" if present == "neither" else "bound")
    stored = (await _row(factory, ns.id)).provider_metadata["lifecycle"]
    assert stored["cluster_instance"] == "instance-test"
    assert (stored["pod_uid"], stored["service_uid"]) == ("original-pod", "original-svc")


@pytest.mark.parametrize("status", ["pending", "running", "stopped"])
@pytest.mark.parametrize("reply_pod", ["adopted-pod", "reply-pod"], ids=["same pod", "another pod"])
async def test_a_late_launch_reply_fills_missing_identity_without_replacing_recorded_uids(
    session, admin_user, db_engine, status, reply_pod
):
    """A launch reply that arrives after adoption recorded the launch's objects fills only what is missing:
    the adopted UIDs stand, whatever status the session reached meanwhile. A reply naming another Pod than the
    adopted one is incompatible (review of f421e1f9): it records nothing, and its evidence is kept for an
    operator."""
    from types import SimpleNamespace

    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app.services.notebook_service import _complete_reserved_launch
    from tests.test_notebook_lifecycle_state import _row, _seed

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    adopted = {"reserved_at": "x", "cluster_instance": "instance-test", "pod_uid": "adopted-pod"}
    ns = await _seed(session, admin_user, status=status, metadata={"lifecycle": adopted}, unbound=True)
    result = SimpleNamespace(
        status="starting", access_url=None, pod_uid=reply_pod, service_uid="reply-svc", cluster_instance=None
    )
    async with factory() as db:
        row = await db.get(type(ns), ns.id)
        await _complete_reserved_launch(db, row, result)
        await db.commit()
    lifecycle = (await _row(factory, ns.id)).provider_metadata["lifecycle"]
    assert lifecycle["late_launch_until"] is None
    if reply_pod == "adopted-pod":
        assert (lifecycle["pod_uid"], lifecycle["service_uid"]) == ("adopted-pod", "reply-svc")
    else:
        assert lifecycle["pod_uid"] == "adopted-pod" and "service_uid" not in lifecycle
        assert lifecycle["launch_conflict"]["pod_uid"] == "reply-pod"


# -- amendment step 4: one save and release decision ----------------------------------------------


async def test_a_release_decided_before_a_save_became_owed_releases_nothing(
    session, admin_user, db_engine, monkeypatch, mode_adapter_factory
):
    """Periodic cleanup decided to release only (no save owed); a Stop then recorded an owed save before the
    delete. The old decision authorizes nothing: the Pod stays for the save."""
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from tests.support.notebook_k8s_fakes import notebook_pod, notebook_service
    from tests.test_notebook_lifecycle_state import _k8s, _pass, _row, _seed

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    ns = await _seed(
        session,
        admin_user,
        status="failed",
        metadata={
            "lifecycle": {
                "reserved_at": "x",
                "cluster": _window_lifecycle()["cluster"],
                "cleanup": {"state": "pending"},
            }
        },
    )
    core = FakeCore(pods=[notebook_pod(ns.id, ns.user_id)], services=[notebook_service(ns.id)])
    core.delete_is_immediate = True
    adapter = _k8s(mode_adapter_factory, monkeypatch, core)
    instance = adapter.workload_cluster_instance

    async def then_owed():
        async with factory() as db:  # meanwhile: a save becomes owed
            row = await db.get(type(ns), ns.id)
            lifecycle = {**row.provider_metadata["lifecycle"], "cleanup": {"state": "pending", "save_outputs": True}}
            row.provider_metadata = {**row.provider_metadata, "lifecycle": lifecycle}
            await db.commit()
        return await instance()

    adapter.workload_cluster_instance = then_owed
    await _pass(factory, adapter, monkeypatch, None)
    assert core.deletes() == [], core.deletes()
    assert (await _row(factory, ns.id)).provider_metadata["lifecycle"]["cleanup"]["save_outputs"] is True


async def test_a_service_arriving_alone_inside_the_window_is_settled_and_no_namesake_after_it(
    session, admin_user, db_engine, monkeypatch, mode_adapter_factory
):
    """After Stop, a launch whose reply was lost delivers only its Service, between one pass and the next. It
    is adopted (verified) and released on a later pass with no launch reply; the cleanup stays pending while
    the window is open; after it closes, a namesake Service is never adopted or deleted."""
    from datetime import datetime, timedelta, timezone

    from sqlalchemy.ext.asyncio import async_sessionmaker

    from tests.support.notebook_k8s_fakes import notebook_service
    from tests.test_notebook_lifecycle_state import _k8s, _pass, _row, _seed

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    ns = await _seed(
        session,
        admin_user,
        status="stopped",
        metadata={"lifecycle": _window_lifecycle(cleanup={"state": "pending"})},
        unbound=True,
    )
    core = FakeCore()
    core.delete_is_immediate = True
    adapter = _k8s(mode_adapter_factory, monkeypatch, core)
    await _pass(factory, adapter, monkeypatch, None)  # nothing yet: not final inside the window
    assert (await _row(factory, ns.id)).provider_metadata["lifecycle"]["cleanup"]["state"] == "pending"

    late = notebook_service(ns.id, uid="svc-late")
    core.services[late.metadata.name] = late
    await _pass(factory, adapter, monkeypatch, None)
    lifecycle = (await _row(factory, ns.id)).provider_metadata["lifecycle"]
    assert lifecycle["service_uid"] == "svc-late"
    assert [c[4] for c in core.deletes() if c[1] == "service"] == ["svc-late"]
    assert lifecycle["cleanup"]["state"] == "pending"

    async with factory() as db:  # the window passes
        row = await db.get(type(ns), ns.id)
        past = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
        row.provider_metadata = {
            **row.provider_metadata,
            "lifecycle": {**row.provider_metadata["lifecycle"], "late_launch_until": past},
        }
        await db.commit()
    namesake = notebook_service(ns.id, uid="svc-namesake")
    core.services[namesake.metadata.name] = namesake
    await _pass(factory, adapter, monkeypatch, None)
    assert namesake.metadata.name in core.services
    assert all(c[4] != "svc-namesake" for c in core.deletes())
    assert (await _row(factory, ns.id)).provider_metadata["lifecycle"]["service_uid"] == "svc-late"


# -- review of bb8ce971 (finding 5): unseen objects are not conflicts; the real deadline decides ---------


@pytest.mark.parametrize("arrives", ["pod and service", "service alone"])
async def test_objects_arriving_between_the_inventory_and_the_release_are_adopted_later_not_blocked(
    session, admin_user, db_engine, monkeypatch, mode_adapter_factory, arrives
):
    """The launch's objects land after this pass read its inventory (nothing) and before it released: never a
    conflict (no UID was recorded to differ), so the cleanup stays pending and a later pass inside the window
    adopts and releases them."""
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from tests.support.notebook_k8s_fakes import notebook_pod, notebook_service
    from tests.test_notebook_lifecycle_state import _k8s, _pass, _row, _seed

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    ns = await _seed(
        session,
        admin_user,
        status="stopped",
        metadata={"lifecycle": _window_lifecycle(cleanup={"state": "pending"})},
        unbound=True,
    )
    core = FakeCore()
    core.delete_is_immediate = True
    adapter = _k8s(mode_adapter_factory, monkeypatch, core)
    real_read = adapter.read_owned_identity
    landed: list = []

    async def inventory_then_the_launch_lands(workload):
        found = await real_read(workload)
        if not landed:
            landed.append(True)
            if arrives == "pod and service":
                pod = notebook_pod(ns.id, ns.user_id, uid="pod-late")
                core.pods[pod.metadata.name] = pod
            svc = notebook_service(ns.id, uid="svc-late")
            core.services[svc.metadata.name] = svc
        return found

    monkeypatch.setattr(adapter, "read_owned_identity", inventory_then_the_launch_lands)
    await _pass(factory, adapter, monkeypatch, None)
    cleanup = (await _row(factory, ns.id)).provider_metadata["lifecycle"]["cleanup"]
    assert cleanup["state"] == "pending", cleanup
    assert core.deletes() == []

    await _pass(factory, adapter, monkeypatch, None)  # inside the window: adopted, then released
    lifecycle = (await _row(factory, ns.id)).provider_metadata["lifecycle"]
    assert lifecycle["service_uid"] == "svc-late"
    assert lifecycle["cleanup"]["state"] != "blocked"
    deleted = {c[4] for c in core.deletes()}
    assert "svc-late" in deleted
    if arrives == "pod and service":
        assert lifecycle["pod_uid"] == "pod-late" and "pod-late" in deleted


async def test_a_pod_first_appearing_after_the_deadline_is_never_adopted_even_by_a_pass_that_began_before_it(
    session, admin_user, db_engine, monkeypatch, mode_adapter_factory
):
    """A pass that started inside the window reaches the session after the window closed: its earlier time
    does not reopen the window. The Pod is not adopted and not deleted; an operator reviews it."""
    from datetime import datetime, timedelta, timezone

    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app.services import notebook_lifecycle
    from tests.support.notebook_k8s_fakes import notebook_pod
    from tests.test_notebook_lifecycle_state import _k8s, _row, _seed

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    real_now = datetime.now(timezone.utc)
    lifecycle = _window_lifecycle(
        cleanup={"state": "pending"}, late_launch_until=(real_now - timedelta(minutes=1)).isoformat()
    )
    ns = await _seed(session, admin_user, status="stopped", metadata={"lifecycle": lifecycle}, unbound=True)
    core = FakeCore()
    core.delete_is_immediate = True
    pod = notebook_pod(ns.id, ns.user_id, uid="pod-after-deadline")
    core.pods[pod.metadata.name] = pod
    adapter = _k8s(mode_adapter_factory, monkeypatch, core)
    monkeypatch.setattr(notebook_lifecycle, "get_notebook_adapter", lambda: adapter)
    await notebook_lifecycle.reconcile_pass(factory, now=real_now - timedelta(minutes=5))  # began in the window
    stored = (await _row(factory, ns.id)).provider_metadata["lifecycle"]
    assert "pod_uid" not in stored
    assert core.deletes() == []
    assert pod.metadata.name in core.pods


# -- review of 18327fd9 (finding 6): upgrade selection uses the one outstanding-work rule -----------------


async def test_the_upgrade_step_selects_a_finished_record_whose_save_is_still_owed(
    session, admin_user, db_engine, monkeypatch, mode_adapter_factory
):
    """A pre-upgrade record whose release finished but whose save is still owed (``save_outputs: true``) still
    has outstanding work: the upgrade step selects it like recovery would (``WORK_REMAINS_SQL``)."""
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app.services.notebook_lifecycle import bind_records_at_upgrade
    from tests.test_notebook_lifecycle_state import _k8s, _row, _seed

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    owed = await _seed(session, admin_user, status="stopped", unbound=True)
    settled = await _seed(session, admin_user, status="stopped", unbound=True)
    for ns, cleanup in (
        (owed, {"state": "complete", "save_outputs": True}),
        (settled, {"state": "complete", "save_outputs": False}),
    ):
        async with factory() as db:
            row = await db.get(type(ns), ns.id)
            row.provider_metadata = {
                **row.provider_metadata,
                "lifecycle": {**row.provider_metadata["lifecycle"], "cleanup": cleanup},
            }
            await db.commit()
    adapter = _k8s(mode_adapter_factory, monkeypatch, FakeCore())
    adapter._get_api_client_async = AsyncMock()
    async with factory() as db:
        report = await bind_records_at_upgrade(db, adapter, apply=False)
    assert [f.session_id for f in report] == [owed.id]
    assert "cluster_instance" not in (await _row(factory, settled.id)).provider_metadata["lifecycle"]


# -- review of 3d73e336 (finding 6): an unclaimed write checks the identity it observed --------------------


async def test_a_stale_worker_never_blocks_a_record_the_upgrade_step_bound_meanwhile(
    session, admin_user, db_engine, monkeypatch, mode_adapter_factory, working_bucket
):
    """A worker read the stopped, unbound record (no identity: it would block it for the upgrade step); the
    step binds it; the worker's delayed verdict is refused (the identity it observed changed). Recovery then
    saves the owed work before releasing, and a later upgrade run changes nothing."""
    from datetime import timedelta

    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app.services import notebook_service as svc_module
    from app.services.notebook_lifecycle import bind_records_at_upgrade
    from app.services.notebook_service import NotebookService
    from tests.support.notebook_k8s_fakes import notebook_pod, notebook_service
    from tests.test_notebook_lifecycle_state import T0, _k8s, _pass, _row, _seed
    from tests.test_notebook_terminate_safety import _storage

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    ns = await _seed(session, admin_user, status="running", unbound=True)
    ns.gcs_home_prefix = f"s3://bioaf-working/notebooks/{ns.id}/"
    await session.commit()
    core = FakeCore(pods=[notebook_pod(ns.id, ns.user_id)], services=[notebook_service(ns.id)])
    core.delete_is_immediate = True
    adapter = _k8s(mode_adapter_factory, monkeypatch, core)
    adapter._get_api_client_async = AsyncMock()
    monkeypatch.setattr(svc_module, "get_notebook_adapter", lambda: adapter)
    monkeypatch.setattr("app.adapters.registry.get_storage_adapter", lambda: _storage())
    log = _exec_log(monkeypatch, core)
    from app.services.notebook_lifecycle import request_stop

    async with factory() as db:
        row = await db.get(type(ns), ns.id)
        assert await request_stop(db, row) == "stopped"
    async with factory() as stale_db:
        stale = await stale_db.get(type(ns), ns.id)  # read before the step: no identity
        async with factory() as db:
            await bind_records_at_upgrade(db, adapter, apply=True)
        await NotebookService.terminate_and_save_outputs(stale_db, stale, adapter=adapter)
        await stale_db.commit()
    cleanup = (await _row(factory, ns.id)).provider_metadata["lifecycle"]["cleanup"]
    assert cleanup["state"] != "blocked" and cleanup["save_outputs"] is True
    await _pass(factory, adapter, monkeypatch, T0 + timedelta(minutes=5))
    deletes = [i for i, line in enumerate(log) if line.startswith("delete")]
    execs = [i for i, line in enumerate(log) if line.startswith("exec")]
    assert execs and deletes and min(deletes) > max(execs), log
    async with factory() as db:
        assert [f.state for f in await bind_records_at_upgrade(db, adapter, apply=True)] == []


# -- review of 14e54543: one ownership contract for every notebook resource -----------------------------------


def _session_secret(ns, name: str, uid: str, *, owner_uid: str | None = None):
    """A Secret under one of the session's Secret names carrying its labels (as launch creates them)."""
    from kubernetes.client import V1ObjectMeta, V1OwnerReference, V1Secret

    owners = (
        [V1OwnerReference(api_version="v1", kind="Pod", name=f"bioaf-notebook-{ns.id}", uid=owner_uid)]
        if owner_uid
        else None
    )
    return V1Secret(
        metadata=V1ObjectMeta(
            name=name,
            namespace="bioaf-notebooks",
            uid=uid,
            owner_references=owners,
            labels={
                "bioaf.io/managed": "true",
                "bioaf.io/session": str(ns.id),
                "bioaf.io/user": str(ns.user_id),
                "bioaf.io/type": "jupyter",
                "bioaf.io/organization": str(ns.organization_id),
            },
        )
    )


def _secret_name(kind: str, session_id: int) -> str:
    return f"bioaf-notebook-access-{session_id}" if kind == "access" else f"bioaf-notebook-key-{session_id}"


@pytest.mark.parametrize("kind", ["access", "key"])
async def test_a_replacement_session_secret_is_never_deleted_under_the_sessions_labels(
    session, admin_user, db_engine, monkeypatch, mode_adapter_factory, kind
):
    """Finding 2: the launch recorded the Secret it created; another Secret now holds the name with the session's
    labels and no owner. Cleanup deletes Secrets only under their recorded identity: the replacement stays."""
    from datetime import timedelta

    from tests.test_notebook_lifecycle_state import T0, _k8s, _pass, _seed

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    ns = await _seed(session, admin_user, status="failed")
    row = await _row_of(factory, ns.id)
    lifecycle = {**row.provider_metadata["lifecycle"], f"{kind}_secret_uid": "created-secret"}
    await _set_lifecycle(factory, ns.id, lifecycle)
    core = FakeCore()
    core.delete_is_immediate = True
    name = _secret_name(kind, ns.id)
    core.secrets[name] = _session_secret(ns, name, "replacement")
    adapter = _k8s(mode_adapter_factory, monkeypatch, core)
    await _pass(factory, adapter, monkeypatch, T0 + timedelta(days=1))
    assert core.secrets[name].metadata.uid == "replacement"
    assert not [c for c in core.secret_calls if c[0] == "delete"]


@pytest.mark.parametrize("kind", ["access", "key"])
async def test_a_session_secret_whose_owner_attachment_failed_is_released_under_its_recorded_identity(
    session, admin_user, db_engine, monkeypatch, mode_adapter_factory, kind
):
    """Finding 2, the legitimate recovery kept: the owner reference was never attached, and the Secret is released
    under the UID its launch recorded."""
    from datetime import timedelta

    from tests.test_notebook_lifecycle_state import T0, _k8s, _pass, _row, _seed

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    ns = await _seed(session, admin_user, status="failed")
    row = await _row_of(factory, ns.id)
    await _set_lifecycle(factory, ns.id, {**row.provider_metadata["lifecycle"], f"{kind}_secret_uid": "created"})
    core = FakeCore()
    core.delete_is_immediate = True
    name = _secret_name(kind, ns.id)
    core.secrets[name] = _session_secret(ns, name, "created")
    adapter = _k8s(mode_adapter_factory, monkeypatch, core)
    await _pass(factory, adapter, monkeypatch, T0 + timedelta(days=1))
    assert name not in core.secrets
    assert (await _row(factory, ns.id)).provider_metadata["lifecycle"]["cleanup"]["state"] == "complete"


async def _row_of(factory, session_id):
    from tests.test_notebook_lifecycle_state import _row

    return await _row(factory, session_id)


async def _set_lifecycle(factory, session_id, lifecycle):
    from sqlalchemy import update

    from app.models.notebook_session import NotebookSession

    async with factory() as db:
        row = await db.get(NotebookSession, session_id)
        await db.execute(
            update(NotebookSession)
            .where(NotebookSession.id == session_id)
            .values(provider_metadata={**(row.provider_metadata or {}), "lifecycle": lifecycle})
        )
        await db.commit()


class _SecretLaunchCore:
    """A launch's cluster: Secrets and the Pod created and answered with their UIDs; one step may fail."""

    def __init__(self, fail: str | None = None):
        from tests.test_notebook_protected_launch import _LaunchCore

        self.core = _LaunchCore(fail_pod=fail == "pod")
        if fail == "service":

            def refuse(namespace, body, **_):
                from kubernetes.client.exceptions import ApiException

                raise ApiException(status=500)

            self.core.create_namespaced_service = refuse


async def _launch_with_key(adapter, monkeypatch, core):
    from app.adapters.kubernetes import key_secret
    from tests.test_notebook_protected_launch import _spec

    monkeypatch.setattr(adapter, "_get_k8s_core_client", lambda: core)
    monkeypatch.setattr(adapter, "_ensure_gcs_secret", lambda *a: key_secret.StagedSecret(uid="key-uid"))

    async def ready(*a, **k):
        return None

    async def key_mode(*a, **k):
        return {}

    monkeypatch.setattr(adapter, "ensure_notebook_namespace", ready)
    monkeypatch.setattr(key_secret, "staging_config", key_mode)
    return await adapter._k8s_launch_session(_spec())


async def test_a_launch_reports_the_identity_of_every_secret_it_created(adapter, monkeypatch):
    """Finding 2: the launch's result carries the UIDs the API server returned for its access and key Secrets."""
    launched = await _launch_with_key(adapter, monkeypatch, _SecretLaunchCore().core)
    assert (launched["access_secret_uid"], launched["key_secret_uid"]) == ("secret-uid", "key-uid")


@pytest.mark.parametrize("fail", ["pod", "service"])
async def test_a_partial_launch_reports_its_secrets_identities(adapter, monkeypatch, fail):
    """Finding 2: the Pod (or the Service) cannot be created after the Secrets were. The typed partial result
    (``LaunchIncomplete``) carries every identity created, the Secrets' included, and nothing is deleted."""
    from app.adapters.models import LaunchIncomplete

    launch = _SecretLaunchCore(fail)
    with pytest.raises(LaunchIncomplete) as raised:
        await _launch_with_key(adapter, monkeypatch, launch.core)
    info = raised.value.info
    assert (info.access_secret_uid, info.key_secret_uid) == ("secret-uid", "key-uid")
    assert info.pod_uid == (None if fail == "pod" else "pod-uid-9")
    assert not [c for c in launch.core.calls if c[0] == "delete_secret"]


@pytest.mark.parametrize("outcome", ["complete", "incomplete"])
async def test_the_service_records_every_secret_identity_a_launch_reports(session, admin_user, db_engine, outcome):
    """Finding 2: the application records the Secret identities with the Pod's, from a complete launch reply and
    from a partial one alike (filled only where nothing is recorded)."""
    from types import SimpleNamespace

    from app.services.notebook_service import _complete_reserved_launch, _fail_reserved_launch
    from tests.test_notebook_lifecycle_state import _row, _seed

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    ns = await _seed(session, admin_user, status="pending", metadata={"lifecycle": {"reserved_at": "x"}}, unbound=True)
    identity = {
        "pod_uid": "p-1",
        "service_uid": None,
        "access_secret_uid": "a-1",
        "key_secret_uid": "k-1",
        "cluster_instance": "instance-test",
    }
    async with factory() as db:
        row = await db.get(type(ns), ns.id)
        if outcome == "complete":
            await _complete_reserved_launch(db, row, SimpleNamespace(status="starting", access_url=None, **identity))
        else:
            from app.adapters.models import LaunchIncomplete, SessionInfo
            from app.services.notebook_service import launch_identity

            info = SessionInfo(session_id=str(ns.id), status="starting", **identity)
            await _fail_reserved_launch(db, row, "unknown", "x", identity=launch_identity(LaunchIncomplete(info).info))
        await db.commit()
    lifecycle = (await _row(factory, ns.id)).provider_metadata["lifecycle"]
    assert (lifecycle["access_secret_uid"], lifecycle["key_secret_uid"]) == ("a-1", "k-1")


async def test_a_headless_run_records_its_key_secret_identity(session, admin_user, monkeypatch):
    """Finding 2: a headless run's key Secret (key mode) is recorded from its launch reply and carried in the run's
    workload, so its cleanup deletes it only under that identity."""
    from app.adapters.models import SessionInfo

    launch = SessionInfo(
        session_id="s",
        status=ServiceState.RUNNING,
        pod_name="bioaf-notebook-x",
        namespace="bioaf-notebooks",
        pod_uid="pod-1",
        key_secret_uid="key-1",
        cluster_instance="instance-a",
    )
    cs = await _launch(session, admin_user, monkeypatch, _adapter(launch=launch))
    await session.refresh(cs)
    assert cs.provider_metadata["lifecycle"]["key_secret_uid"] == "key-1"
    assert nes._workload(cs).key_secret_uid == "key-1"


async def test_the_notebook_bal_never_deletes_by_labels_alone(adapter):
    """Finding 5: the provider's release, called directly on a verified cluster with ``strict=False`` and no
    recorded UIDs, deletes nothing: delete authority is the recorded identity, enforced at the boundary."""
    from app.adapters.notebooks.kubernetes import notebook_workload
    from tests.support.notebook_identity import INSTANCE, on_instance
    from tests.support.notebook_k8s_fakes import notebook_service

    core = FakeCore(pods=[notebook_pod(42, 7)], services=[notebook_service(42)])
    core.delete_is_immediate = True
    adapter._get_k8s_core_client = lambda: core
    on_instance(adapter)
    workload = notebook_workload(42, 7, "jupyter").model_copy(update={"cluster_instance": INSTANCE, "strict": False})
    release = await adapter.release_session_resources(workload)
    assert core.deletes() == [] and not release.complete


async def test_the_notebook_bal_never_deletes_without_a_recorded_cluster(adapter):
    """Finding 5: recorded UIDs but no recorded cluster instance: absence or presence on whatever cluster the client
    reaches proves nothing, so nothing is deleted (as the viewer's release)."""
    from app.adapters.notebooks.kubernetes import notebook_workload
    from tests.support.notebook_identity import on_instance, recorded
    from tests.support.notebook_k8s_fakes import notebook_service

    core = FakeCore(pods=[notebook_pod(42, 7)], services=[notebook_service(42)])
    core.delete_is_immediate = True
    adapter._get_k8s_core_client = lambda: core
    on_instance(adapter)
    release = await adapter.release_session_resources(recorded(notebook_workload(42, 7, "jupyter")))
    assert core.deletes() == [] and release.blocked and not release.complete


async def test_the_notebook_terminate_without_a_verified_workload_deletes_nothing(adapter):
    """Finding 5: a terminate that names neither a verified workload nor its owner (the unverified path) deletes
    nothing on a managed cluster."""
    from tests.support.notebook_identity import on_instance
    from tests.support.notebook_k8s_fakes import notebook_service

    core = FakeCore(pods=[notebook_pod(42, 7)], services=[notebook_service(42)])
    core.delete_is_immediate = True
    adapter._get_k8s_core_client = lambda: core
    on_instance(adapter)
    await adapter.terminate_session("42", pod_name="bioaf-notebook-42", ran=False)
    assert core.deletes() == []


async def test_containment_never_changes_a_service_without_its_recorded_identity(adapter):
    """Finding 5: containment's only change (a public Service made ClusterIP) needs the recorded cluster and the
    Service's recorded UID; a label-only workload changes nothing."""
    from unittest.mock import MagicMock

    from app.adapters.notebooks.kubernetes import notebook_workload
    from tests.support.notebook_identity import INSTANCE, on_instance
    from tests.support.notebook_k8s_fakes import notebook_service

    svc = notebook_service(42)
    svc.spec.type = "LoadBalancer"
    core = FakeCore(pods=[notebook_pod(42, 7)], services=[svc])
    core.replace_namespaced_service = MagicMock()
    adapter._get_k8s_core_client = lambda: core
    on_instance(adapter)
    workload = notebook_workload(42, 7, "jupyter").model_copy(update={"cluster_instance": INSTANCE, "strict": False})
    observed = await adapter.inspect_exposure(workload, apply=True)
    core.replace_namespaced_service.assert_not_called()
    assert observed.contained is False


async def test_a_secret_from_a_launch_whose_reply_was_lost_is_adopted_in_its_window_then_released(
    session, admin_user, db_engine, monkeypatch, mode_adapter_factory
):
    """Finding 2: the launch's reply was lost after its Pod, Service and access Secret were created. Inside the
    launch window the shared adoption records the Secret's UID with the Pod's (never the labels alone at delete
    time), and the release deletes it under that UID."""
    from tests.support.notebook_k8s_fakes import notebook_service
    from tests.test_notebook_lifecycle_state import _k8s, _pass, _row, _seed

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    ns = await _seed(
        session,
        admin_user,
        status="failed",
        metadata={"lifecycle": _window_lifecycle(cleanup={"state": "pending"})},
        unbound=True,
    )
    core = FakeCore(pods=[notebook_pod(ns.id, ns.user_id, uid="late-pod")], services=[notebook_service(ns.id)])
    core.delete_is_immediate = True
    name = f"bioaf-notebook-access-{ns.id}"
    core.secrets[name] = _session_secret(ns, name, "late-secret")
    adapter = _k8s(mode_adapter_factory, monkeypatch, core)
    await _pass(factory, adapter, monkeypatch, datetime.now(timezone.utc))
    lifecycle = (await _row(factory, ns.id)).provider_metadata["lifecycle"]
    assert lifecycle["access_secret_uid"] == "late-secret"
    assert name not in core.secrets
    assert ("delete", name, "late-secret") in core.secret_calls


# -- review of 06db1679 ---------------------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["access", "key"])
async def test_a_secret_identity_recorded_during_a_cleanup_claim_ends_that_claims_authority(
    session, admin_user, db_engine, monkeypatch, mode_adapter_factory, kind
):
    """Finding 1: a worker holds the cleanup claim for a record with no Secret UID; a late launch reply then records
    the Secret its launch created. A replacement Secret under the name carries the recorded Pod's owner reference.
    The claim was taken under an identity that no longer holds: nothing is deleted and cleanup is not complete."""
    from datetime import timedelta

    from tests.test_notebook_lifecycle_state import T0, _k8s, _pass, _row, _seed

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    ns = await _seed(session, admin_user, status="failed")
    core = FakeCore(pods=[notebook_pod(ns.id, ns.user_id)])
    core.delete_is_immediate = True
    name = _secret_name(kind, ns.id)
    core.secrets[name] = _session_secret(ns, name, "replacement", owner_uid="pod-uid-1")
    adapter = _k8s(mode_adapter_factory, monkeypatch, core)
    from app.services import notebook_lifecycle

    authorize = notebook_lifecycle.authorize_release
    filled = []

    async def late_reply_while_claimed(db, row, **kwargs):
        lifecycle = (await _row_of(factory, ns.id)).provider_metadata["lifecycle"]
        if not filled and (lifecycle.get("save_claim") or {}).get("token"):
            filled.append(True)  # the late reply's identity fill: only where nothing is recorded
            await _set_lifecycle(factory, ns.id, {**lifecycle, f"{kind}_secret_uid": "original"})
        return await authorize(db, row, **kwargs)

    monkeypatch.setattr(notebook_lifecycle, "authorize_release", late_reply_while_claimed)
    await _pass(factory, adapter, monkeypatch, T0 + timedelta(days=1))
    assert filled, "the late reply never arrived during the claim"
    assert core.secrets[name].metadata.uid == "replacement"
    assert not [c for c in core.secret_calls if c[0] == "delete"]
    lifecycle = (await _row(factory, ns.id)).provider_metadata["lifecycle"]
    assert lifecycle["cleanup"]["state"] != "complete"
    assert lifecycle[f"{kind}_secret_uid"] == "original"


@pytest.mark.parametrize("fail", ["manifest", "access secret"])
async def test_a_launch_failing_after_its_key_was_staged_reports_the_key_secret(adapter, monkeypatch, fail):
    """Finding 2: the key Secret was staged (its UID returned), then the Pod manifest could not be built or the
    access Secret could not be created. The launch reports the staged key's identity (``LaunchIncomplete``)."""
    from app.adapters.models import LaunchIncomplete

    launch = _SecretLaunchCore()
    if fail == "manifest":

        def broken(*a, **k):
            raise ValueError("manifest")

        monkeypatch.setattr(adapter, "_build_pod_manifest", broken)
    else:

        def refuse(namespace, body, **_):
            from kubernetes.client.exceptions import ApiException

            raise ApiException(status=500)

        def absent(name, namespace, **_):
            from kubernetes.client.exceptions import ApiException

            raise ApiException(status=404)

        launch.core.create_namespaced_secret = refuse
        launch.core.read_namespaced_secret = absent
    with pytest.raises(LaunchIncomplete) as raised:
        await _launch_with_key(adapter, monkeypatch, launch.core)
    info = raised.value.info
    assert (info.key_secret_uid, info.access_secret_uid, info.pod_uid) == ("key-uid", None, None)
    assert info.cluster_instance


async def test_a_partial_launch_reply_records_its_identities_whatever_moved_the_session(session, admin_user, db_engine):
    """Finding 2: the partial reply arrives after the session was failed and left for an operator (``blocked``), a
    state none of the launch's requested transitions apply to. Its verified identities are recorded anyway (only
    where nothing is), so a later release acts only on what this launch created."""
    from app.adapters.models import LaunchIncomplete, SessionInfo
    from app.services.notebook_service import _fail_reserved_launch, launch_identity
    from tests.test_notebook_lifecycle_state import _row, _seed

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    ns = await _seed(
        session,
        admin_user,
        status="failed",
        metadata={"lifecycle": {"reserved_at": "x", "cleanup": {"state": "blocked", "detail": "operator"}}},
        unbound=True,
    )
    info = SessionInfo(
        session_id=str(ns.id), status="starting", key_secret_uid="k-1", access_secret_uid="a-1", cluster_instance="i-1"
    )
    async with factory() as db:
        row = await db.get(type(ns), ns.id)
        await _fail_reserved_launch(db, row, "unknown", "x", identity=launch_identity(LaunchIncomplete(info).info))
        await db.commit()
    lifecycle = (await _row(factory, ns.id)).provider_metadata["lifecycle"]
    assert (lifecycle["key_secret_uid"], lifecycle["access_secret_uid"], lifecycle["cluster_instance"]) == (
        "k-1",
        "a-1",
        "i-1",
    )
    assert lifecycle["cleanup"]["state"] == "blocked"


# -- review of 0f33f14c (finding 4) -------------------------------------------------------------------------------


@pytest.mark.parametrize("reply", ["complete", "partial"])
async def test_an_interactive_launch_result_for_another_pod_links_no_inputs(session, admin_user, db_engine, reply):
    """A complete or partial launch result naming another Pod than the one adopted is a recorded conflict; its
    inputs are not linked (provenance follows the one launch-result decision)."""
    from types import SimpleNamespace

    from app.adapters.models import LaunchIncomplete, SessionInfo
    from app.models.file import File
    from app.models.notebook_session_file import NotebookSessionFile
    from app.services.notebook_service import _complete_reserved_launch, _fail_reserved_launch, launch_identity
    from sqlalchemy import select
    from tests.test_notebook_lifecycle_state import _row, _seed

    f = File(
        organization_id=admin_user.organization_id, storage_uri="gs://w/in.h5ad", filename="in.h5ad", file_type="h5ad"
    )
    session.add(f)
    await session.commit()
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    adopted = {
        "reserved_at": "x",
        "cluster_instance": "instance-test",
        "pod_uid": "adopted-pod",
        "input_file_ids": [f.id],
    }
    ns = await _seed(session, admin_user, status="stopped", metadata={"lifecycle": adopted}, unbound=True)
    async with factory() as db:
        row = await db.get(type(ns), ns.id)
        if reply == "complete":
            result = SimpleNamespace(status="starting", access_url=None, pod_uid="other-pod", cluster_instance=None)
            await _complete_reserved_launch(db, row, result)
        else:
            info = SessionInfo(session_id=str(ns.id), status="starting", pod_uid="other-pod")
            await _fail_reserved_launch(db, row, "unknown", "x", identity=launch_identity(LaunchIncomplete(info).info))
        await db.commit()
    lifecycle = (await _row(factory, ns.id)).provider_metadata["lifecycle"]
    assert lifecycle["launch_conflict"]["pod_uid"] == "other-pod"
    async with factory() as db:
        links = (await db.execute(select(NotebookSessionFile).where(NotebookSessionFile.session_id == ns.id))).all()
    assert links == [] and lifecycle.get("input_links") is None
