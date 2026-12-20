"""Stopping a notebook never acts on someone else's workload and never deletes unsaved work.

Live ownership is verified before the first command runs inside the pod, not only before the
delete. If saving the session's work (home directory or outputs) fails, the pod and its Service
are kept and the stop reports that saving did not happen, so a retry can save before deleting.
A new launch must know exactly which cluster it runs on, and the startup deadline holds even
when a status read hangs.
"""

import time
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio

from app.adapters.notebooks.kubernetes import KubernetesNotebookProvider
from app.settings_contract import ComputeMode
from app.adapters.notebooks.kubernetes import notebook_workload
from tests.support.notebook_identity import recorded
from tests.support.notebook_k8s_fakes import FakeCore, notebook_pod, notebook_service
from tests.support.notebook_stop import stop_and_settle

POD, SVC = "bioaf-notebook-42", "bioaf-notebook-svc-42"


@pytest_asyncio.fixture
async def working_bucket(session):
    """A configured working bucket: a stop with none keeps the Pod (nowhere to save; step 10 review)."""
    from app.platform.platform_config_service import PlatformConfigService

    await PlatformConfigService.set(session, "working_bucket_name", "bioaf-working")
    await session.commit()


@pytest.fixture
def adapter(mode_adapter_factory):
    provider = mode_adapter_factory(KubernetesNotebookProvider, mode=ComputeMode.KUBERNETES)
    provider._api_client = MagicMock()
    provider._client_created_at = time.monotonic()
    return provider


def _storage():
    s = MagicMock()
    s.cli_auth_command.return_value = ""
    s.build_uri.side_effect = lambda b, k: f"s3://{b}/{k}"
    s.sync_out_command.side_effect = lambda d, prefix, **_: ["/bin/sh", "-c", f"aws s3 sync {d} {prefix}"]
    s.cli_copy_out_file.side_effect = lambda local, uri: f"aws s3 cp {local} {uri}"
    s.list_objects = AsyncMock(return_value=[])
    return s


def _shell_output(command: str, exit_code: int) -> str:
    """What the real client returns: captured output only, never the remote exit code itself.

    A command that reports its own status (bioAF's save commands do) prints it in its output.
    """
    from app.adapters.notebooks.kubernetes import EXIT_MARKER

    return f"some output\n{EXIT_MARKER}{exit_code}\n" if EXIT_MARKER in command else "some output\n"


async def _terminate(adapter, core, *, failing=None, exits_nonzero=None, **extra):
    """Stop session 42 (owner 7) with home and output saving.

    ``failing`` picks commands whose connection raises; ``exits_nonzero`` picks commands that run
    over a healthy connection but exit 1 (the real client returns normally either way).
    """
    from tests.support.notebook_identity import INSTANCE, on_instance

    adapter._get_k8s_core_client = lambda: core
    on_instance(adapter)
    execs = []

    def stream(fn, **kw):
        command = " ".join(kw.get("command") or [])
        execs.append(command)
        if failing and failing(command):
            raise RuntimeError("storage unavailable")
        return _shell_output(command, 1 if exits_nonzero and exits_nonzero(command) else 0)

    with (
        patch("app.adapters.registry.get_storage_adapter", return_value=_storage()),
        patch("kubernetes.stream.stream", side_effect=stream),
    ):
        result = await adapter._k8s_terminate_session(
            session_id=42,
            pod_name=POD,
            namespace="bioaf-notebooks",
            gcs_home_prefix="s3://bioaf-working/notebooks/42/",
            working_bucket="bioaf-working",
            session_type="jupyter",
            user_id=7,
            # The recorded identity an action is authorized by (its cluster and the UIDs of the fake cluster's objects).
            workload=recorded(notebook_workload(42, 7, "jupyter")).model_copy(update={"cluster_instance": INSTANCE}),
            **{"ran": True, **extra},
        )
    return result, execs


@pytest.mark.parametrize(
    "pod,errors,state",
    [
        (notebook_pod(42, user_id=8), {}, "blocked"),  # another owner under the recorded name
        (notebook_pod(42, 7), {("read", "pod", POD): 500}, "failed"),  # ownership cannot be read
    ],
    ids=["foreign", "unreadable"],
)
@pytest.mark.asyncio
async def test_no_command_runs_in_a_pod_whose_ownership_is_not_verified(adapter, pod, errors, state):
    core = FakeCore(pods=[pod], services=[notebook_service(42)], errors=errors)

    result, execs = await _terminate(adapter, core)

    assert execs == []
    # The pod is never deleted. A foreign pod blocks only itself: the session's own Service (its
    # labels and selector name this session) is still released; an unreadable pod defers both.
    assert [c[1] for c in core.deletes()] == (["service"] if state == "blocked" else [])
    assert result["release"]["pod"]["state"] == state


@pytest.mark.asyncio
async def test_a_pod_already_gone_is_not_exec_into_and_its_service_is_released(adapter):
    core = FakeCore(services=[notebook_service(42)])
    core.delete_is_immediate = True

    result, execs = await _terminate(adapter, core)

    assert execs == []
    assert result["release"]["pod"]["state"] == "absent" and result["release"]["service"]["state"] == "absent"


@pytest.mark.asyncio
async def test_an_owned_pod_is_saved_then_released(adapter):
    core = FakeCore(pods=[notebook_pod(42, 7)], services=[notebook_service(42)])
    core.delete_is_immediate = True

    result, execs = await _terminate(adapter, core)

    assert any("aws s3 sync /home/jovyan" in c for c in execs)
    assert any("/outputs" in c for c in execs)
    assert result["save_outcome"] == "confirmed"
    assert not core.pods and not core.services


@pytest.mark.parametrize(
    "which",
    [lambda c: "sync /home/jovyan" in c, lambda c: "/outputs" in c],
    ids=["home", "outputs"],
)
@pytest.mark.asyncio
async def test_a_failed_save_keeps_the_pod_and_service_for_a_retry(adapter, which):
    core = FakeCore(pods=[notebook_pod(42, 7)], services=[notebook_service(42)])
    core.delete_is_immediate = True

    result, _ = await _terminate(adapter, core, failing=which)

    assert result["save_outcome"] == "save_unknown"  # the command's connection failed: its result is unknown
    assert core.deletes() == []
    assert POD in core.pods and SVC in core.services
    assert result["release"]["pod"]["state"] == "failed"
    assert "not saved" in result["release"]["pod"]["detail"]


@pytest.mark.parametrize(
    "which",
    [lambda c: "sync /home/jovyan" in c, lambda c: "/outputs" in c],
    ids=["home", "outputs"],
)
@pytest.mark.asyncio
async def test_a_save_command_that_exits_nonzero_keeps_the_pod(adapter, which):
    """The client returns captured output without the exit code: a failed rsync must still count as failed."""
    core = FakeCore(pods=[notebook_pod(42, 7)], services=[notebook_service(42)])
    core.delete_is_immediate = True

    result, _ = await _terminate(adapter, core, exits_nonzero=which)

    assert result["save_outcome"] == "save_failed"
    assert core.deletes() == []


@pytest.mark.asyncio
async def test_a_save_whose_exit_status_is_missing_is_not_assumed_to_have_worked(adapter):
    core = FakeCore(pods=[notebook_pod(42, 7)], services=[notebook_service(42)])
    core.delete_is_immediate = True
    adapter._get_k8s_core_client = lambda: core
    from tests.support.notebook_identity import INSTANCE, on_instance

    on_instance(adapter)
    streams = MagicMock(return_value="")

    with (
        patch("app.adapters.registry.get_storage_adapter", return_value=_storage()),
        patch("kubernetes.stream.stream", streams),
    ):
        result = await adapter._k8s_terminate_session(
            session_id=42,
            pod_name=POD,
            namespace="bioaf-notebooks",
            gcs_home_prefix="s3://bioaf-working/notebooks/42/",
            working_bucket="bioaf-working",
            session_type="jupyter",
            user_id=7,
            ran=True,
            workload=recorded(
                notebook_workload(42, 7, "jupyter", namespace="bioaf-notebooks", pod_name=POD)
            ).model_copy(update={"cluster_instance": INSTANCE}),
        )

    assert streams.called  # the save commands ran
    assert result["save_outcome"] == "save_unknown"  # no exit status reported
    assert core.deletes() == []


@pytest.mark.asyncio
async def test_an_unreadable_running_pod_keeps_its_obligation_to_save(adapter):
    core = FakeCore(pods=[notebook_pod(42, 7)], services=[notebook_service(42)], errors={("read", "pod", POD): 500})

    result, execs = await _terminate(adapter, core)

    assert execs == [] and core.deletes() == []
    assert result["save_outcome"] == "ownership_unverified"


@pytest.mark.asyncio
async def test_a_stop_during_a_cluster_outage_saves_first_once_it_recovers(
    session, admin_user, db_engine, monkeypatch, mode_adapter_factory, working_bucket
):
    """Both steps: Stop cannot read the pod's ownership; the next healthy pass saves, then deletes."""
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app.services import notebook_service as svc_module
    from tests.test_notebook_lifecycle_state import T0, _k8s, _pass, _row, _seed

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    ns = await _seed(session, admin_user, status="running")
    ns.gcs_home_prefix = f"s3://bioaf-working/notebooks/{ns.id}/"
    await session.commit()
    pod_name = f"bioaf-notebook-{ns.id}"
    core = FakeCore(
        pods=[notebook_pod(ns.id, ns.user_id)],
        services=[notebook_service(ns.id)],
        errors={("read", "pod", pod_name): 500},
    )
    core.delete_is_immediate = True
    adapter = _k8s(mode_adapter_factory, monkeypatch, core)
    monkeypatch.setattr(svc_module, "get_notebook_adapter", lambda: adapter)
    order = []

    def stream(fn, **kw):
        command = " ".join(kw.get("command") or [])
        order.append(("exec", command))
        return _shell_output(command, 0)

    original_delete = core.delete_namespaced_pod

    def delete_pod(name, namespace, body=None, **kw):
        order.append(("delete", name))
        return original_delete(name, namespace, body=body, **kw)

    core.delete_namespaced_pod = delete_pod

    with (
        patch("app.adapters.registry.get_storage_adapter", return_value=_storage()),
        patch("kubernetes.stream.stream", side_effect=stream),
    ):
        await svc_module.NotebookService.stop_session(session, ns.id, ns.user_id)
        await session.commit()
        cleanup = (await _row(factory, ns.id)).provider_metadata["lifecycle"]["cleanup"]
        assert cleanup["state"] == "pending" and cleanup["save_outputs"] is True
        assert order == []

        core.errors.clear()  # the cluster recovers
        await _pass(factory, adapter, monkeypatch, T0 + timedelta(minutes=5))

    home_saves = [i for i, (kind, c) in enumerate(order) if kind == "exec" and "sync /home/jovyan" in c]
    deletes = [i for i, (kind, _) in enumerate(order) if kind == "delete"]
    assert home_saves and deletes and home_saves[0] < deletes[0]
    assert (await _row(factory, ns.id)).provider_metadata["lifecycle"]["cleanup"]["state"] == "complete"


@pytest.mark.asyncio
async def test_a_failed_git_commit_alone_does_not_block_release(adapter):
    """No repository (or no remote) is ordinary; it is not the session's only copy of anything."""
    core = FakeCore(pods=[notebook_pod(42, 7)], services=[notebook_service(42)])
    core.delete_is_immediate = True

    result, _ = await _terminate(adapter, core, failing=lambda c: "git add" in c)

    assert result["save_outcome"] == "confirmed"
    assert not core.pods


# -- the service keeps the save obligation when the adapter reports a failed save -----------------


@pytest.mark.asyncio
async def test_stop_records_a_failed_save_as_a_pending_retry_with_saving(session, admin_user, db_engine, monkeypatch):
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app.adapters.models import ResourceRelease, TerminationResult, WorkloadRelease
    from app.services import notebook_service as svc_module
    from tests.test_notebook_lifecycle_state import _row, _seed
    from tests.test_notebook_reconcile import FakeAdapter

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    ns = await _seed(session, admin_user, status="running")
    adapter = FakeAdapter()
    kept = WorkloadRelease(
        pod=ResourceRelease(state="failed", detail="outputs not saved"), service=ResourceRelease(state="failed")
    )
    adapter.terminate_session = AsyncMock(return_value=TerminationResult(release=kept.model_dump(), save_failed=True))
    monkeypatch.setattr(svc_module, "get_notebook_adapter", lambda: adapter)

    await svc_module.NotebookService.stop_session(session, ns.id, ns.user_id)
    await session.commit()

    cleanup = (await _row(factory, ns.id)).provider_metadata["lifecycle"]["cleanup"]
    assert cleanup["state"] == "pending" and cleanup["save_outputs"] is True


# -- a new launch needs a complete cluster identity ------------------------------------------------


@pytest.mark.parametrize(
    "cfg",
    [
        {"gke_cluster_name": "bioaf-lab", "gcp_project_id": "lab-proj", "gke_cluster_location": "us-east1"},
        {"gke_cluster_name": "bioaf-lab", "gcp_project_id": "lab-proj"},  # location discovered
    ],
)
@pytest.mark.asyncio
async def test_the_cluster_identity_is_complete_or_none(adapter, monkeypatch, cfg):
    from types import SimpleNamespace

    from app.adapters.kubernetes import exec_access

    monkeypatch.setattr(exec_access, "backend_for_cluster_auth", lambda: "gke")
    adapter._gke.load_cluster_config = AsyncMock(return_value=dict(cfg))
    monkeypatch.setattr(
        adapter,
        "_gke_list_clusters",
        lambda parent, timeout: SimpleNamespace(
            clusters=[SimpleNamespace(name="bioaf-lab", location="us-east1")], missing_zones=[]
        ),
    )
    assert await adapter.workload_cluster() == "lab-proj/us-east1/bioaf-lab"


@pytest.mark.parametrize(
    "cfg",
    [
        {"gke_cluster_name": "bioaf-lab", "gke_cluster_location": "us-east1"},  # no project
        {"gcp_project_id": "lab-proj", "gke_cluster_location": "us-east1"},  # no cluster
        {"gke_cluster_name": "bioaf-lab", "gcp_project_id": "lab-proj"},  # location undiscoverable
    ],
)
@pytest.mark.asyncio
async def test_an_incomplete_cluster_identity_is_none(adapter, monkeypatch, cfg):
    from types import SimpleNamespace

    from app.adapters.kubernetes import exec_access

    monkeypatch.setattr(exec_access, "backend_for_cluster_auth", lambda: "gke")
    adapter._gke.load_cluster_config = AsyncMock(return_value=dict(cfg))
    monkeypatch.setattr(
        adapter, "_gke_list_clusters", lambda parent, timeout: SimpleNamespace(clusters=[], missing_zones=[])
    )
    assert await adapter.workload_cluster() is None


@pytest.mark.asyncio
async def test_eks_identity_needs_account_region_and_cluster(adapter, monkeypatch):
    from app.adapters.kubernetes import exec_access

    monkeypatch.setattr(exec_access, "backend_for_cluster_auth", lambda: "eks")
    adapter._gke.load_cluster_config = AsyncMock(
        return_value={"gke_cluster_name": "bioaf-lab", "aws_account_id": "123456789012", "aws_region": "us-east-1"}
    )
    assert await adapter.workload_cluster() == "123456789012/us-east-1/bioaf-lab"
    adapter._gke.load_cluster_config = AsyncMock(
        return_value={"gke_cluster_name": "bioaf-lab", "aws_region": "us-east-1"}
    )
    assert await adapter.workload_cluster() is None


@pytest.mark.asyncio
async def test_a_launch_without_a_known_cluster_is_refused_before_anything_is_created(
    session, admin_user, db_engine, monkeypatch
):
    from sqlalchemy import func, select
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app.exceptions import ConflictError
    from app.models.notebook_session import NotebookSession
    from tests.test_notebook_lifecycle_state import _Adapter, _launch

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    adapter = _Adapter(factory)
    adapter.workload_cluster = AsyncMock(return_value=None)
    adapter.launch_session = AsyncMock()

    with pytest.raises(ConflictError) as exc:
        await _launch(session, admin_user, adapter, monkeypatch)
    await session.rollback()

    assert str(exc.value) == (
        "bioAF could not confirm which cluster this session would run on, so it was not started. "
        "Ask an administrator to check the compute stack."
    )
    adapter.launch_session.assert_not_awaited()
    async with factory() as db:
        assert (await db.execute(select(func.count(NotebookSession.id)))).scalar() == 0


@pytest.mark.asyncio
async def test_a_reservation_without_a_cluster_is_never_cleaned_on_the_current_one(
    session, admin_user, db_engine, monkeypatch, mode_adapter_factory
):
    """A new-style reservation with no recorded cluster (as an older build could write) is blocked."""
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from tests.test_notebook_lifecycle_state import T0, _k8s, _pass, _row, _seed

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    ns = await _seed(
        session, admin_user, status="failed", metadata={"lifecycle": {"reserved_at": T0.isoformat()}}
    )  # a reservation with no cluster recorded
    core = FakeCore(pods=[notebook_pod(ns.id, ns.user_id)], services=[notebook_service(ns.id)])
    adapter = _k8s(mode_adapter_factory, monkeypatch, core)
    adapter.workload_cluster = AsyncMock(return_value="lab-proj/us-east1/bioaf-lab")

    await _pass(factory, adapter, monkeypatch, T0 + timedelta(minutes=5))

    assert core.deletes() == []
    cleanup = (await _row(factory, ns.id)).provider_metadata["lifecycle"]["cleanup"]
    assert cleanup["state"] == "blocked" and "cluster" in cleanup["detail"]


# -- a hung status read still meets the deadline --------------------------------------------------


@pytest.mark.asyncio
async def test_a_hung_status_read_is_uncertainty_and_the_deadline_still_applies(
    session, admin_user, db_engine, monkeypatch
):
    import asyncio

    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app.services import notebook_lifecycle
    from tests.test_notebook_lifecycle_state import T0, _row, _seed
    from tests.test_notebook_reconcile import FakeAdapter, _pass

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    monkeypatch.setattr(notebook_lifecycle, "STATUS_READ_TIMEOUT_SECONDS", 0.05)
    ns = await _seed(session, admin_user)

    class Hung(FakeAdapter):
        async def get_session_status(self, session_id, **kw):
            await asyncio.sleep(5)

    await _pass(factory, Hung(), monkeypatch, now=T0 + timedelta(minutes=31))

    row = await _row(factory, ns.id)
    assert (row.status, row.failure_reason) == ("failed", "startup_timeout")


@pytest.mark.asyncio
async def test_a_second_stop_after_an_outage_still_saves_before_deleting(
    session, admin_user, db_engine, monkeypatch, mode_adapter_factory, working_bucket
):
    """The persisted obligation to save wins over the session's status, whoever retries."""
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app.services import notebook_service as svc_module
    from tests.test_notebook_lifecycle_state import _k8s, _row, _seed

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    ns = await _seed(session, admin_user, status="running")
    ns.gcs_home_prefix = f"s3://bioaf-working/notebooks/{ns.id}/"
    await session.commit()
    pod_name = f"bioaf-notebook-{ns.id}"
    core = FakeCore(
        pods=[notebook_pod(ns.id, ns.user_id)],
        services=[notebook_service(ns.id)],
        errors={("read", "pod", pod_name): 500},
    )
    core.delete_is_immediate = True
    adapter = _k8s(mode_adapter_factory, monkeypatch, core)
    monkeypatch.setattr(svc_module, "get_notebook_adapter", lambda: adapter)
    order = []

    def stream(fn, **kw):
        command = " ".join(kw.get("command") or [])
        order.append(("exec", command))
        return _shell_output(command, 0)

    original_delete = core.delete_namespaced_pod

    def delete_pod(name, namespace, body=None, **kw):
        order.append(("delete", name))
        return original_delete(name, namespace, body=body, **kw)

    core.delete_namespaced_pod = delete_pod

    with (
        patch("app.adapters.registry.get_storage_adapter", return_value=_storage()),
        patch("kubernetes.stream.stream", side_effect=stream),
    ):
        await svc_module.NotebookService.stop_session(session, ns.id, ns.user_id)
        await session.commit()
        assert (await _row(factory, ns.id)).status == "stopped"

        core.errors.clear()  # the cluster recovers; the user presses Stop again
        await svc_module.NotebookService.stop_session(session, ns.id, ns.user_id)
        await session.commit()

    home_saves = [i for i, (kind, c) in enumerate(order) if kind == "exec" and "sync /home/jovyan" in c]
    deletes = [i for i, (kind, _) in enumerate(order) if kind == "delete"]
    assert home_saves and deletes and home_saves[0] < deletes[0]
    assert (await _row(factory, ns.id)).provider_metadata["lifecycle"]["cleanup"]["state"] == "complete"


@pytest.mark.parametrize("same_org", [True, False], ids=["same-organization", "other-organization"])
@pytest.mark.asyncio
async def test_stop_respects_the_organization_label_on_new_resources(
    session, admin_user, db_engine, monkeypatch, mode_adapter_factory, same_org, working_bucket
):
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app.services import notebook_service as svc_module
    from tests.test_notebook_lifecycle_state import _k8s, _row, _seed

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    ns = await _seed(session, admin_user, status="running")
    org = str(admin_user.organization_id if same_org else admin_user.organization_id + 1)
    pod, svc = notebook_pod(ns.id, ns.user_id), notebook_service(ns.id)
    for obj in (pod, svc):
        obj.metadata.labels = {**obj.metadata.labels, "bioaf.io/organization": org}
    core = FakeCore(pods=[pod], services=[svc])
    core.delete_is_immediate = True
    adapter = _k8s(mode_adapter_factory, monkeypatch, core)
    monkeypatch.setattr(svc_module, "get_notebook_adapter", lambda: adapter)
    execs = []

    def stream(fn, **kw):
        command = " ".join(kw.get("command") or [])
        execs.append(command)
        return _shell_output(command, 0)

    with (
        patch("app.adapters.registry.get_storage_adapter", return_value=_storage()),
        patch("kubernetes.stream.stream", side_effect=stream),
    ):
        await svc_module.NotebookService.stop_session(session, ns.id, ns.user_id)
        await session.commit()

    cleanup = (await _row(factory, ns.id)).provider_metadata["lifecycle"]["cleanup"]
    if same_org:
        assert not core.pods and not core.services and cleanup["state"] == "complete"
    else:
        assert execs == [] and core.deletes() == [] and cleanup["state"] == "blocked"


@pytest.mark.asyncio
async def test_a_blocked_stop_never_erases_an_owed_save(
    session, admin_user, db_engine, monkeypatch, mode_adapter_factory, working_bucket
):
    """Outage (save owed) -> conflicting organization label (blocked) -> label corrected -> save, then delete."""
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app.services import notebook_service as svc_module
    from tests.test_notebook_lifecycle_state import _k8s, _row, _seed

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    ns = await _seed(session, admin_user, status="running")
    ns.gcs_home_prefix = f"s3://bioaf-working/notebooks/{ns.id}/"
    await session.commit()
    pod_name = f"bioaf-notebook-{ns.id}"
    pod = notebook_pod(ns.id, ns.user_id)
    core = FakeCore(pods=[pod], services=[notebook_service(ns.id)], errors={("read", "pod", pod_name): 500})
    core.delete_is_immediate = True
    adapter = _k8s(mode_adapter_factory, monkeypatch, core)
    monkeypatch.setattr(svc_module, "get_notebook_adapter", lambda: adapter)
    order = []

    def stream(fn, **kw):
        command = " ".join(kw.get("command") or [])
        order.append(("exec", command))
        return _shell_output(command, 0)

    original_delete = core.delete_namespaced_pod

    def delete_pod(name, namespace, body=None, **kw):
        order.append(("delete", name))
        return original_delete(name, namespace, body=body, **kw)

    core.delete_namespaced_pod = delete_pod

    async def cleanup():
        return (await _row(factory, ns.id)).provider_metadata["lifecycle"]["cleanup"]

    with (
        patch("app.adapters.registry.get_storage_adapter", return_value=_storage()),
        patch("kubernetes.stream.stream", side_effect=stream),
    ):
        await svc_module.NotebookService.stop_session(session, ns.id, ns.user_id)
        await session.commit()
        assert (await cleanup())["save_outputs"] is True

        core.errors.clear()
        pod.metadata.labels = {**pod.metadata.labels, "bioaf.io/organization": str(admin_user.organization_id + 1)}
        await svc_module.NotebookService.stop_session(session, ns.id, ns.user_id)
        await session.commit()
        state = await cleanup()
        assert state["state"] == "blocked" and state["save_outputs"] is True
        assert order == []

        pod.metadata.labels = {**pod.metadata.labels, "bioaf.io/organization": str(admin_user.organization_id)}
        await svc_module.NotebookService.stop_session(session, ns.id, ns.user_id)
        await session.commit()

    home_saves = [i for i, (kind, c) in enumerate(order) if kind == "exec" and "sync /home/jovyan" in c]
    deletes = [i for i, (kind, _) in enumerate(order) if kind == "delete"]
    assert home_saves and deletes and home_saves[0] < deletes[0]
    final = await cleanup()
    assert final["state"] == "complete" and not final.get("save_outputs")  # confirmed save clears it


@pytest.mark.asyncio
async def test_a_blocked_periodic_cleanup_never_erases_an_owed_save(session, admin_user, db_engine, monkeypatch):
    """The pass's own records (blocked, deferred) keep the obligation too."""
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from tests.test_notebook_lifecycle_state import T0, _row, _seed
    from tests.test_notebook_reconcile import FakeAdapter, _pass

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    ns = await _seed(session, admin_user, status="stopped")
    lifecycle = {**ns.provider_metadata["lifecycle"], "cluster": "a/b/old"}
    lifecycle["cleanup"] = {"state": "pending", "save_outputs": True}
    ns.provider_metadata = {**ns.provider_metadata, "lifecycle": lifecycle}
    await session.commit()

    adapter = FakeAdapter(cluster="a/b/new")  # the cluster changed: blocked
    await _pass(factory, adapter, monkeypatch, now=T0 + timedelta(minutes=5))

    cleanup = (await _row(factory, ns.id)).provider_metadata["lifecycle"]["cleanup"]
    assert cleanup["state"] == "blocked" and cleanup["save_outputs"] is True


@pytest.mark.asyncio
async def test_each_save_command_names_the_container_that_can_run_it(adapter):
    """A notebook pod has two containers; an exec without one is refused (live: HTTP 400 handshake).

    The home directory is saved from the gcs-sync sidecar (it mounts home and has the storage CLI
    and credentials, like the outputs save); the git commit runs in the notebook container.
    """
    from tests.support.notebook_identity import INSTANCE, on_instance

    core = FakeCore(pods=[notebook_pod(42, 7)], services=[notebook_service(42)])
    core.delete_is_immediate = True
    adapter._get_k8s_core_client = lambda: core
    on_instance(adapter)
    calls = []

    def stream(fn, **kw):
        command = " ".join(kw.get("command") or [])
        calls.append((kw.get("container"), command))
        return _shell_output(command, 0)

    with (
        patch("app.adapters.registry.get_storage_adapter", return_value=_storage()),
        patch("kubernetes.stream.stream", side_effect=stream),
    ):
        await adapter._k8s_terminate_session(
            session_id=42,
            pod_name=POD,
            namespace="bioaf-notebooks",
            gcs_home_prefix="s3://bioaf-working/notebooks/42/",
            working_bucket="bioaf-working",
            session_type="jupyter",
            user_id=7,
            ran=True,
            workload=recorded(
                notebook_workload(42, 7, "jupyter", namespace="bioaf-notebooks", pod_name=POD)
            ).model_copy(update={"cluster_instance": INSTANCE}),
        )

    assert all(container for container, _ in calls), calls
    [(home_container, _)] = [c for c in calls if "sync /home/jovyan" in c[1]]
    [(git_container, _)] = [c for c in calls if "git add" in c[1]]
    assert (home_container, git_container) == ("gcs-sync", "notebook")


@pytest.mark.asyncio
async def test_a_retried_save_registers_each_output_once(session, admin_user, db_engine, monkeypatch):
    """Live on blackbird: each retry registered the same output again (two file rows in a minute)."""
    from sqlalchemy import func, select

    from app.adapters.models import ResourceRelease, StoredObject, TerminationResult, WorkloadRelease
    from app.models.file import File
    from app.services import notebook_service as svc_module
    from tests.test_notebook_lifecycle_state import _seed
    from tests.test_notebook_reconcile import FakeAdapter

    ns = await _seed(session, admin_user, status="running")  # a Stop of a session that ran: its save is owed
    kept = WorkloadRelease(pod=ResourceRelease(state="failed"), service=ResourceRelease(state="failed"))
    output = StoredObject(
        filename="result.csv", storage_uri=f"gs://w/sessions/{ns.id}/outputs/result.csv", size_bytes=12
    )
    adapter = FakeAdapter()
    failed = TerminationResult(output_files=[output], release=kept.model_dump(), save_failed=True)
    # Two saves that failed (nothing registered: their bytes are not the results), then two confirmed
    # saves of the same output (step 10 review): registered exactly once.
    saved = TerminationResult(output_files=[output], release=kept.model_dump(), saved=True)
    script = [failed, failed, saved, saved]

    async def terminate_session(session_id, **kw):
        result = script.pop(0)
        if result.saved and kw.get("before_release") is not None:
            # As the adapter does: a confirmed save's files are recorded through the caller before anything else.
            await kw["before_release"](
                [
                    {"filename": o.filename, "gcs_uri": o.storage_uri, "size_bytes": o.size_bytes}
                    for o in result.output_files
                ]
            )
        return result

    adapter.terminate_session = terminate_session
    monkeypatch.setattr(svc_module, "get_notebook_adapter", lambda: adapter)

    for _ in range(4):
        await stop_and_settle(session, ns, adapter=None)
        await session.commit()

    count = (
        await session.execute(
            select(func.count(File.id)).where(File.source_notebook_session_id == ns.id, File.filename == "result.csv")
        )
    ).scalar()
    assert count == 1


def _home_restore(session_type):
    from app.adapters.notebooks.kubernetes import KubernetesNotebookProvider

    spec = {
        "session_type": session_type,
        "session_id": 77,
        "user_id": 7,
        "image": "test-image:latest",
        "cpu_cores": 2,
        "memory_gb": 4,
        "node_pool": "interactive",
    }
    if session_type == "rstudio":
        spec["session_credentials"] = {"username": "analyst", "password_hash": "h"}
    manifest = KubernetesNotebookProvider()._build_pod_manifest(spec)
    [restore] = [c for c in manifest["spec"]["initContainers"] if "rsync" in " ".join(c["command"])]
    return restore["command"][-1]


def test_a_restored_jupyter_home_belongs_to_the_notebook_user():
    """Live on blackbird: a saved home restored by the root init container left .local owned by root, and
    JupyterLab exited with PermissionError writing its runtime file. The restore hands the home to
    jovyan (uid 1000, gid 100) and drops the previous server's runtime files."""
    script = _home_restore("jupyter")
    assert "chown -R 1000:100 /home/jovyan" in script
    assert "rm -rf /home/jovyan/.local/share/jupyter/runtime" in script
    assert script.index("rsync") < script.index("rm -rf") < script.index("chown")


def test_the_rstudio_restore_is_unchanged():
    """RStudio runs as root and chowns its own home at startup."""
    assert "chown" not in _home_restore("rstudio")


# -- amendment step 4: one save and release decision ----------------------------------------------


@pytest.mark.parametrize("ran", [True, False])
@pytest.mark.asyncio
async def test_nothing_is_released_once_the_callers_decision_no_longer_holds(adapter, ran):
    """The adapter asks the caller to confirm its decision right before any delete (saved or not); a decision
    that no longer holds (claim lost, reference changed, a save newly owed) releases nothing."""
    core = FakeCore(pods=[notebook_pod(42, 7)], services=[notebook_service(42)])
    core.delete_is_immediate = True
    asked = []

    async def confirm_release():
        asked.append(True)
        return False

    result, _execs = await _terminate(adapter, core, confirm_release=confirm_release, **({} if ran else {"ran": False}))
    assert asked
    assert core.deletes() == []
    assert result["release"]["pod"]["state"] == "failed"


@pytest.mark.asyncio
async def test_a_stop_whose_claim_was_taken_over_records_nothing_and_releases_nothing(
    session, admin_user, db_engine, monkeypatch
):
    """A Stop whose save claim expired and was taken over by another worker never records its files as the
    results and never deletes: only the current claimant completes."""
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app.adapters.models import ResourceRelease, StoredObject, TerminationResult, WorkloadRelease
    from tests.test_notebook_lifecycle_state import _row, _seed

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    ns = await _seed(session, admin_user, status="running")
    deleted = []

    async def terminate_session(session_id, **kw):
        async with factory() as db:  # meanwhile: this claim expired and another worker claimed the save
            row = await db.get(type(ns), ns.id)
            lifecycle = {**row.provider_metadata["lifecycle"], "save_claim": {"token": "other", "at": "z"}}
            row.provider_metadata = {**row.provider_metadata, "lifecycle": lifecycle}
            await db.commit()
        files = [{"filename": "a.csv", "gcs_uri": "s3://w/a.csv", "size_bytes": 1}]
        kept = WorkloadRelease(pod=ResourceRelease(state="failed"), service=ResourceRelease(state="failed"))
        try:
            await kw["before_release"](files)
        except Exception:
            return TerminationResult(save_failed=True, release=kept)
        confirm = kw.get("confirm_release")
        if confirm is not None and not await confirm():
            return TerminationResult(save_failed=True, release=kept)
        deleted.append(session_id)
        out = StoredObject(filename="a.csv", storage_uri="s3://w/a.csv", size_bytes=1)
        gone = WorkloadRelease(pod=ResourceRelease(state="absent"), service=ResourceRelease(state="absent"))
        return TerminationResult(saved=True, output_files=[out], release=gone)

    adapter = MagicMock()
    adapter.manages_workloads = True
    adapter.terminate_session = terminate_session
    from tests.support.notebook_identity import INSTANCE
    from tests.test_notebook_lifecycle_state import CLUSTER

    adapter.workload_cluster = AsyncMock(return_value=CLUSTER)
    adapter.workload_cluster_instance = AsyncMock(return_value=INSTANCE)
    from app.adapters.notebooks.kubernetes import KubernetesNotebookProvider

    adapter.resolve_workload = lambda row: KubernetesNotebookProvider.resolve_workload(MagicMock(is_local=False), row)
    async with factory() as db:
        row = await db.get(type(ns), ns.id)
        await stop_and_settle(db, row, adapter=adapter)
        await db.commit()
    assert deleted == []
    stored = (await _row(factory, ns.id)).provider_metadata["lifecycle"]
    assert not stored.get("outputs_pending")
    assert stored["cleanup"]["save_outputs"] is True


# -- review of bb8ce971 (findings 2 and 3): one exclusive claim; one confirmed-save record ---------------


def _stub_adapter(*, terminate_session=None, release_session_resources=None):
    """A managed notebook adapter whose provider calls the test scripts (the recorded identity verifies)."""
    from app.adapters.notebooks.kubernetes import KubernetesNotebookProvider
    from tests.support.notebook_identity import INSTANCE
    from tests.test_notebook_lifecycle_state import CLUSTER

    adapter = MagicMock()
    adapter.manages_workloads = True
    adapter.workload_cluster = AsyncMock(return_value=CLUSTER)
    adapter.workload_cluster_instance = AsyncMock(return_value=INSTANCE)
    adapter.resolve_workload = lambda row: KubernetesNotebookProvider.resolve_workload(MagicMock(is_local=False), row)
    adapter.release_session_resources = release_session_resources or AsyncMock(side_effect=AssertionError("release"))

    async def releasing(session_id, **kw):
        # The real adapter's order for a release that owes no save: the caller authorizes, then it releases.
        from app.adapters.models import ResourceRelease, TerminationResult, WorkloadRelease

        assert not kw.get("ran"), "a save ran where only a release was owed"
        confirm = kw.get("confirm_release")
        if confirm is not None and not await confirm():
            held = ResourceRelease(state="failed")
            return TerminationResult(release=WorkloadRelease(pod=held, service=held))
        return TerminationResult(saved=True, release=await adapter.release_session_resources(kw["workload"]))

    adapter.terminate_session = terminate_session or releasing
    return adapter


def _gone():
    from app.adapters.models import ResourceRelease, WorkloadRelease

    return WorkloadRelease(pod=ResourceRelease(state="absent"), service=ResourceRelease(state="absent"))


async def _set_claim(factory, ns_id, **claim):
    """Another worker's view of the claim (its token or its age), written and committed now."""
    from app.models.notebook_session import NotebookSession

    async with factory() as db:
        row = await db.get(NotebookSession, ns_id)
        lifecycle = dict(row.provider_metadata["lifecycle"])
        lifecycle["save_claim"] = {**(lifecycle.get("save_claim") or {}), **claim}
        row.provider_metadata = {**row.provider_metadata, "lifecycle": lifecycle}
        await db.commit()


def _ago(minutes: int) -> str:
    from datetime import datetime, timezone

    return (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat()


async def _take_over(factory, ns_id):
    """The claim expired and another worker took it over through the one acquisition (a save if one is still
    owed, else a release): returns its token."""
    from app.models.notebook_session import NotebookSession
    from app.services.notebook_lifecycle import acquire

    await _set_claim(factory, ns_id, at=_ago(46))
    async with factory() as db:
        acquired = await acquire(db, await db.get(NotebookSession, ns_id), default_owed=True)
    assert acquired is not None
    return acquired.token


async def _take_over_release(factory, ns_id):
    """The claim expired and a recovery worker took the authorized release over (the real acquisition)."""
    from app.models.notebook_session import NotebookSession
    from app.services.notebook_lifecycle import acquire

    await _set_claim(factory, ns_id, at=_ago(46))
    async with factory() as db:
        acquired = await acquire(db, await db.get(NotebookSession, ns_id), default_owed=False)
    assert acquired is not None and acquired.owes_save is False
    return acquired.token


def _saving_terminate(deleted, *, before_save=None, between=None, after_confirm=None, crash=None):
    """A terminate that saves (records the files through the caller), confirms, then deletes; the hooks run
    another worker's step at each point, and ``crash`` ends the process ("after_save" or "after_delete")."""
    from app.adapters.models import ResourceRelease, StoredObject, TerminationResult, WorkloadRelease

    async def terminate_session(session_id, **kw):
        if before_save:
            await before_save()
        files = [{"filename": "a.csv", "gcs_uri": "s3://w/a.csv", "size_bytes": 1}]
        kept = WorkloadRelease(pod=ResourceRelease(state="failed"), service=ResourceRelease(state="failed"))
        if kw.get("before_release") is not None:
            try:
                await kw["before_release"](files)
            except Exception:
                return TerminationResult(save_failed=True, release=kept)
        if crash == "after_save":
            raise SystemExit("the worker died after the save was confirmed")
        if between:
            await between()
        confirm = kw.get("confirm_release")
        if confirm is not None and not await confirm():
            return TerminationResult(release=kept)
        if after_confirm:
            await after_confirm()
        deleted.append(session_id)
        if crash == "after_delete":
            raise SystemExit("the worker died after the delete")
        out = StoredObject(filename="a.csv", storage_uri="s3://w/a.csv", size_bytes=1)
        return TerminationResult(saved=True, output_files=[out], release=_gone())

    return terminate_session


async def _stop(factory, ns_id, adapter):
    from app.models.notebook_session import NotebookSession

    async with factory() as db:
        row = await db.get(NotebookSession, ns_id)
        result = await stop_and_settle(db, row, adapter=adapter)
        await db.commit()
    return result


async def _lifecycle_of(factory, ns_id) -> dict:
    from tests.test_notebook_lifecycle_state import _row

    return dict((await _row(factory, ns_id)).provider_metadata.get("lifecycle") or {})


async def _registered(factory, ns_id) -> int:
    from sqlalchemy import func, select

    from app.models.file import File

    async with factory() as db:
        return await db.scalar(select(func.count(File.id)).where(File.source_notebook_session_id == ns_id)) or 0


@pytest.fixture
def factory(db_engine):
    from sqlalchemy.ext.asyncio import async_sessionmaker

    return async_sessionmaker(db_engine, expire_on_commit=False)


@pytest.mark.asyncio
async def test_release_only_cleanup_holds_the_claim_so_no_save_starts_on_a_pod_it_deletes(
    session, admin_user, factory, monkeypatch
):
    """Release-only cleanup claims exclusively: a save request arriving while its authorized delete runs cannot
    start a save on the Pod being deleted, and records nothing (review of 4aefd563: a request recorded then
    could never be served, and recovery reported the work lost)."""
    from app.models.notebook_session import NotebookSession
    from app.services import notebook_lifecycle
    from tests.test_notebook_lifecycle_state import _seed

    ns = await _seed(session, admin_user, status="failed")
    ns.provider_metadata = {
        **ns.provider_metadata,
        "lifecycle": {**ns.provider_metadata["lifecycle"], "cleanup": {"state": "pending"}},
    }
    await session.commit()
    competing: list = []

    async def release(workload):
        async with factory() as db:  # another worker, while this release is running
            row = await db.get(NotebookSession, ns.id)
            competing.append(await notebook_lifecycle.acquire(db, row, statuses=("stopped", "failed")))
        return _gone()

    adapter = _stub_adapter(release_session_resources=AsyncMock(side_effect=release))
    monkeypatch.setattr(notebook_lifecycle, "get_notebook_adapter", lambda: adapter)
    from datetime import datetime, timezone

    async with factory() as db:
        row = await db.get(NotebookSession, ns.id)
        await notebook_lifecycle.cleanup_session(db, row, now=datetime.now(timezone.utc))
        await db.commit()
    assert competing == [None]  # no save ever ran beside this release
    cleanup = (await _lifecycle_of(factory, ns.id))["cleanup"]
    assert cleanup["save_outputs"] is not True and cleanup["state"] == "complete" and "work_lost" not in cleanup


@pytest.mark.asyncio
async def test_release_only_cleanup_never_releases_once_a_save_is_owed_before_it_deletes(
    session, admin_user, factory, monkeypatch
):
    from datetime import datetime, timezone

    from app.models.notebook_session import NotebookSession
    from app.services import notebook_lifecycle
    from tests.test_notebook_lifecycle_state import _seed

    ns = await _seed(session, admin_user, status="failed")
    ns.provider_metadata = {
        **ns.provider_metadata,
        "lifecycle": {**ns.provider_metadata["lifecycle"], "cleanup": {"state": "pending"}},
    }
    await session.commit()
    adapter = _stub_adapter(release_session_resources=AsyncMock(return_value=_gone()))
    monkeypatch.setattr(notebook_lifecycle, "get_notebook_adapter", lambda: adapter)
    real_adopt = notebook_lifecycle.adopt_in_window

    async def adopt_then_a_save_becomes_owed(db, adapter_, ns_, workload, **kw):
        found = await real_adopt(db, adapter_, ns_, workload, **kw)
        await _set_row(factory, ns.id, lifecycle={"cleanup": {"state": "pending", "save_outputs": True}})
        return found

    calls: list = []
    adapter.terminate_session = _recording_saver(calls)
    monkeypatch.setattr(notebook_lifecycle, "adopt_in_window", adopt_then_a_save_becomes_owed)
    async with factory() as db:
        row = await db.get(NotebookSession, ns.id)
        await notebook_lifecycle.cleanup_session(db, row, now=datetime.now(timezone.utc))
        await db.commit()
    # The claim decides from the row as it is when taken: a save owed by then is saved first, never released.
    assert calls == [True]
    adapter.release_session_resources.assert_not_called()


@pytest.mark.parametrize("age", [46, 40], ids=["expired", "too close to expiry to delete"])
@pytest.mark.asyncio
async def test_a_claimant_whose_claim_expired_or_is_expiring_deletes_nothing_and_keeps_its_confirmed_save(
    session, admin_user, factory, working_bucket, age
):
    """The save was confirmed under a valid claim; the claim then aged past the delete margin. Nothing is
    deleted, and the confirmed save is never turned back into an owed one (review of 4aefd563, finding 5)."""
    from tests.test_notebook_lifecycle_state import _seed

    ns = await _seed(session, admin_user, status="running")
    deleted: list = []

    async def age_the_claim():
        await _set_claim(factory, ns.id, at=_ago(age))

    adapter = _stub_adapter(terminate_session=_saving_terminate(deleted, between=age_the_claim))
    result = await _stop(factory, ns.id, adapter)
    assert deleted == []
    assert result.saved is True  # confirmed; only the release is still owed
    cleanup = (await _lifecycle_of(factory, ns.id))["cleanup"]
    assert cleanup.get("state") == "pending" and cleanup.get("save_outputs") is False
    assert await _registered(factory, ns.id) == 1


@pytest.mark.asyncio
async def test_a_claimant_whose_claim_expired_before_its_save_was_recorded_records_no_success(
    session, admin_user, factory, working_bucket
):
    age = 46
    from tests.test_notebook_lifecycle_state import _seed

    ns = await _seed(session, admin_user, status="running")
    deleted: list = []

    async def age_the_claim():
        await _set_claim(factory, ns.id, at=_ago(age))

    adapter = _stub_adapter(terminate_session=_saving_terminate(deleted, before_save=age_the_claim))
    result = await _stop(factory, ns.id, adapter)
    assert deleted == [] and result.saved is False
    cleanup = (await _lifecycle_of(factory, ns.id))["cleanup"]
    if age == 46:
        assert cleanup.get("save_outputs") is True and not (await _lifecycle_of(factory, ns.id)).get("outputs_pending")
        assert await _registered(factory, ns.id) == 0
    assert cleanup.get("state") != "complete"


@pytest.mark.asyncio
async def test_a_claimant_displaced_before_it_deletes_releases_nothing_and_keeps_its_confirmed_save(
    session, admin_user, factory, working_bucket
):
    """Displaced after its confirmed save and before its delete: the successor (decided from the row) only
    releases; the displaced worker deletes nothing and its confirmed save stands."""
    from tests.test_notebook_lifecycle_state import _seed

    ns = await _seed(session, admin_user, status="running")
    deleted: list = []
    taken: list = []

    async def displaced():
        taken.append(await _take_over(factory, ns.id))

    adapter = _stub_adapter(terminate_session=_saving_terminate(deleted, between=displaced))
    await _stop(factory, ns.id, adapter)
    assert deleted == []
    lifecycle = await _lifecycle_of(factory, ns.id)
    assert lifecycle["cleanup"]["save_outputs"] is False  # the confirmed save stands; nothing more is owed
    assert (lifecycle.get("save_claim") or {}).get("token") == taken[0]
    assert await _registered(factory, ns.id) == 1  # its confirmed inventory, registered once by the owner


@pytest.mark.asyncio
async def test_a_claimant_displaced_after_it_deleted_records_nothing_over_the_newer_claimant(
    session, admin_user, factory, working_bucket
):
    """Displaced after its delete was authorized: only a release can take an authorized release over, so its
    confirmed save stays confirmed (registered once); its own outcome is not recorded over the successor's
    claim (review of 6c12d335)."""
    from tests.test_notebook_lifecycle_state import _seed

    ns = await _seed(session, admin_user, status="running")
    deleted: list = []
    successor: list = []

    async def displaced():
        successor.append(await _take_over_release(factory, ns.id))

    adapter = _stub_adapter(terminate_session=_saving_terminate(deleted, after_confirm=displaced))
    await _stop(factory, ns.id, adapter)
    lifecycle = await _lifecycle_of(factory, ns.id)
    assert lifecycle["cleanup"]["save_outputs"] is False  # never turned back into an owed save
    assert lifecycle["cleanup"].get("state") == "pending"  # the successor has not released yet
    assert lifecycle["save_claim"]["token"] == successor[0]
    assert await _registered(factory, ns.id) == 1


@pytest.mark.asyncio
async def test_a_claimant_displaced_while_it_records_its_inventory_commits_nothing(
    session, admin_user, factory, db_engine, working_bucket
):
    """The inventory is written by one statement guarded by the claim: a takeover committed just before it
    lands leaves no inventory from the displaced worker (and the Pod is kept)."""
    from sqlalchemy import event

    from tests.test_notebook_lifecycle_state import _seed

    ns = await _seed(session, admin_user, status="running")
    deleted: list = []
    fired: list = []

    def take_over_first(conn, cursor, statement, parameters, context, executemany):
        written = f"{statement} {parameters}"
        if fired or "outputs_pending" not in written or not statement.lstrip().upper().startswith("UPDATE"):
            return
        fired.append(True)
        # Another worker's takeover commits on its own connection just before this statement executes.
        with db_engine.sync_engine.begin() as other:
            from sqlalchemy import text

            other.execute(
                text(
                    "UPDATE compute_sessions SET provider_metadata = jsonb_set(provider_metadata, "
                    "'{lifecycle,save_claim}', CAST(:claim AS jsonb)) WHERE id = :id"
                ),
                {"claim": '{"token": "newer", "at": "%s", "obligation": true}' % _ago(0), "id": ns.id},
            )

    event.listen(db_engine.sync_engine, "before_cursor_execute", take_over_first)
    try:
        adapter = _stub_adapter(terminate_session=_saving_terminate(deleted))
        result = await _stop(factory, ns.id, adapter)
    finally:
        event.remove(db_engine.sync_engine, "before_cursor_execute", take_over_first)
    assert fired
    lifecycle = await _lifecycle_of(factory, ns.id)
    assert not lifecycle.get("outputs_pending")
    assert lifecycle["cleanup"]["save_outputs"] is True
    assert deleted == [] and result.saved is False


@pytest.mark.parametrize("crash", ["after_save", "after_delete"])
@pytest.mark.asyncio
async def test_a_stop_interrupted_after_its_confirmed_save_is_recovered_without_saving_again_or_losing_work(
    session, admin_user, factory, working_bucket, monkeypatch, crash
):
    """A user Stop dies after its confirmed save (before or after the delete). Nothing is set by hand: the Stop's
    intent (stopped, with its obligation) was committed before any remote work, so once the dead worker's
    claim expires the periodic pass finds the session, only releases, registers the confirmed outputs and never
    reports the work lost; a later Stop records nothing lost either (review of 6c12d335, finding 5)."""
    from app.models.notebook_session import NotebookSession
    from app.services import notebook_service as svc_module
    from tests.test_notebook_lifecycle_state import _seed

    ns = await _seed(session, admin_user, status="running")
    deleted: list = []
    adapter = _stub_adapter(terminate_session=_saving_terminate(deleted, crash=crash))
    monkeypatch.setattr(svc_module, "get_notebook_adapter", lambda: adapter)
    with pytest.raises(SystemExit):
        async with factory() as db:
            await svc_module.NotebookService.stop_session(db, ns.id, ns.user_id)
    async with factory() as db:
        row = await db.get(NotebookSession, ns.id)
        assert row.status == "stopped"  # the Stop's intent, committed before the remote work
    lifecycle = await _lifecycle_of(factory, ns.id)
    assert lifecycle["cleanup"]["save_outputs"] is False and lifecycle["cleanup"]["state"] == "pending"
    assert lifecycle["outputs_pending"]["files"][0]["filename"] == "a.csv"
    await _set_claim(factory, ns.id, at=_ago(46))  # the dead worker's claim expires

    # Recovery may only release (the stub's terminate refuses a save).
    recovery = _stub_adapter(release_session_resources=AsyncMock(return_value=_gone()))
    from tests.test_notebook_lifecycle_state import _pass

    for _ in range(2):
        await _pass(factory, recovery, monkeypatch, None)
    recovery.release_session_resources.assert_awaited_once()
    cleanup = (await _lifecycle_of(factory, ns.id))["cleanup"]
    assert cleanup["state"] == "complete" and "work_lost" not in cleanup
    assert await _registered(factory, ns.id) == 1
    monkeypatch.setattr(svc_module, "get_notebook_adapter", lambda: recovery)
    async with factory() as db:  # the user presses Stop again
        await svc_module.NotebookService.stop_session(db, ns.id, ns.user_id)
        await db.commit()
    assert "work_lost" not in (await _lifecycle_of(factory, ns.id))["cleanup"]


@pytest.mark.asyncio
async def test_a_second_stop_during_another_workers_save_records_nothing_new_and_acts_on_nothing(
    session, admin_user, factory, working_bucket, monkeypatch
):
    """A second Stop while the first saves: the session is already stopped (the first Stop's intent), so the
    second records no obligation and claims nothing; the first worker's save and release stand (review of
    8d8c59b6: a Stop consumes the obligation it recorded, never adds a fresh one)."""
    from app.models.notebook_session import NotebookSession
    from app.services import notebook_service as svc_module
    from tests.test_notebook_lifecycle_state import _seed

    ns = await _seed(session, admin_user, status="running")
    deleted: list = []
    second_calls: list = []

    async def a_second_stop():
        monkeypatch.setattr(
            svc_module, "get_notebook_adapter", lambda: _stub_adapter(terminate_session=_recording_saver(second_calls))
        )
        async with factory() as db:
            await svc_module.NotebookService.stop_session(db, ns.id, ns.user_id)
            await db.commit()

    adapter = _stub_adapter(terminate_session=_saving_terminate(deleted, before_save=a_second_stop))
    result = await _stop(factory, ns.id, adapter)
    assert second_calls == [] and deleted and result.saved is True
    lifecycle = await _lifecycle_of(factory, ns.id)
    assert lifecycle["cleanup"]["state"] == "complete" and lifecycle["cleanup"]["save_outputs"] is False
    assert "work_lost" not in lifecycle["cleanup"]
    async with factory() as db:
        assert (await db.get(NotebookSession, ns.id)).status == "stopped"


# -- review of 4aefd563 (findings 2 and 4): the move to deletion is serialized; retries are idempotent -----


async def _real_stop_world(session, admin_user, db_engine, monkeypatch, mode_adapter_factory):
    """A running session on the real notebook adapter (fake cluster, scripted execs), its Pod and Service."""
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from tests.test_notebook_lifecycle_state import _k8s, _seed

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    ns = await _seed(session, admin_user, status="running")
    ns.gcs_home_prefix = f"s3://bioaf-working/notebooks/{ns.id}/"
    await session.commit()
    core = FakeCore(pods=[notebook_pod(ns.id, ns.user_id)], services=[notebook_service(ns.id)])
    core.delete_is_immediate = True
    adapter = _k8s(mode_adapter_factory, monkeypatch, core)
    execs: list[str] = []

    def stream(fn, **kw):
        command = " ".join(kw.get("command") or [])
        execs.append(command)
        return _shell_output(command, 0)

    return factory, ns, core, adapter, execs, stream


async def _second_stop(factory, ns_id):
    """Another user Stop through the real path: its intent (the session is already stopped) and its claim
    attempt. Returns the claim it took (None: it took none)."""
    from app.models.notebook_session import NotebookSession
    from app.services.notebook_lifecycle import acquire, request_stop

    async with factory() as db:
        row = await db.get(NotebookSession, ns_id)
        await request_stop(db, row)
        acquired = await acquire(db, row, statuses=("stopped", "failed"))
    return acquired.token if acquired is not None else None


async def _recover(factory, ns_id, adapter, monkeypatch, stream, execs):
    from datetime import datetime, timezone

    from app.models.notebook_session import NotebookSession
    from app.services import notebook_lifecycle

    monkeypatch.setattr(notebook_lifecycle, "get_notebook_adapter", lambda: adapter)
    before = len(execs)
    with (
        patch("app.adapters.registry.get_storage_adapter", return_value=_storage()),
        patch("kubernetes.stream.stream", side_effect=stream),
    ):
        async with factory() as db:
            await notebook_lifecycle.cleanup_session(
                db, await db.get(NotebookSession, ns_id), now=datetime.now(timezone.utc)
            )
            await db.commit()
    return execs[before:]


@pytest.mark.asyncio
async def test_real_adapter_a_second_stop_during_the_delete_is_never_lost(
    session, admin_user, db_engine, monkeypatch, mode_adapter_factory, working_bucket
):
    """The first Stop confirmed its save and authorized its delete; a second Stop arrives while the deletes
    run. It records nothing (the delete stands on the confirmed save), and recovery neither saves nor reports
    the work lost."""
    from app.services import notebook_lifecycle
    from app.services import notebook_service as svc_module

    factory, ns, core, adapter, execs, stream = await _real_stop_world(
        session, admin_user, db_engine, monkeypatch, mode_adapter_factory
    )
    monkeypatch.setattr(svc_module, "get_notebook_adapter", lambda: adapter)
    real_authorize = notebook_lifecycle.authorize_release
    second: list = []

    async def authorize_then_a_second_stop(*a, **kw):
        authorized = await real_authorize(*a, **kw)
        if authorized and not second:  # the delete is authorized and about to run
            second.append(await _second_stop(factory, ns.id))
        return authorized

    monkeypatch.setattr(notebook_lifecycle, "authorize_release", authorize_then_a_second_stop)
    with (
        patch("app.adapters.registry.get_storage_adapter", return_value=_storage()),
        patch("kubernetes.stream.stream", side_effect=stream),
    ):
        await svc_module.NotebookService.stop_session(session, ns.id, ns.user_id)
        await session.commit()
    assert second == [None]
    assert not core.pods  # the first Stop's delete ran
    lifecycle = await _lifecycle_of(factory, ns.id)
    assert lifecycle["cleanup"].get("save_outputs") is not True and "save_again" not in lifecycle["cleanup"]
    monkeypatch.setattr(notebook_lifecycle, "authorize_release", real_authorize)
    assert await _recover(factory, ns.id, adapter, monkeypatch, stream, execs) == []
    cleanup = (await _lifecycle_of(factory, ns.id))["cleanup"]
    assert "work_lost" not in cleanup and cleanup["state"] == "complete"


@pytest.mark.asyncio
async def test_real_adapter_a_second_stop_after_the_confirmed_save_adds_nothing_and_the_delete_stands(
    session, admin_user, db_engine, monkeypatch, mode_adapter_factory, working_bucket
):
    """A second Stop between the first Stop's confirmed save and its delete: the session is already stopped, so
    it records nothing and claims nothing; the first Stop deletes; recovery has nothing to save and nothing is
    reported lost (review of 8d8c59b6: a Stop consumes the obligation it recorded)."""
    from app.services import notebook_lifecycle
    from app.services import notebook_service as svc_module

    factory, ns, core, adapter, execs, stream = await _real_stop_world(
        session, admin_user, db_engine, monkeypatch, mode_adapter_factory
    )
    monkeypatch.setattr(svc_module, "get_notebook_adapter", lambda: adapter)
    real_record = notebook_lifecycle.record_confirmed_save
    second: list = []

    async def record_then_a_second_stop(*a, **kw):
        await real_record(*a, **kw)
        second.append(await _second_stop(factory, ns.id))

    monkeypatch.setattr(notebook_lifecycle, "record_confirmed_save", record_then_a_second_stop)
    with (
        patch("app.adapters.registry.get_storage_adapter", return_value=_storage()),
        patch("kubernetes.stream.stream", side_effect=stream),
    ):
        await svc_module.NotebookService.stop_session(session, ns.id, ns.user_id)
        await session.commit()
    monkeypatch.setattr(notebook_lifecycle, "record_confirmed_save", real_record)
    assert second == [None]
    assert not core.pods  # the first Stop's delete stood
    assert (await _lifecycle_of(factory, ns.id))["cleanup"]["save_outputs"] is False
    assert await _recover(factory, ns.id, adapter, monkeypatch, stream, execs) == []
    cleanup = (await _lifecycle_of(factory, ns.id))["cleanup"]
    assert "work_lost" not in cleanup and cleanup["state"] == "complete"


@pytest.mark.asyncio
async def test_overlapping_recovery_workers_save_once_and_converge(session, admin_user, factory, working_bucket):
    """Recovery retries an existing obligation: a worker finding the claim held records nothing new, so three
    overlapping passes run one save and finish with nothing owed (review of 4aefd563, finding 4)."""
    from datetime import datetime, timezone

    from app.models.notebook_session import NotebookSession
    from app.services import notebook_lifecycle
    from tests.test_notebook_lifecycle_state import _seed

    ns = await _seed(session, admin_user, status="failed")
    ns.provider_metadata = {
        **ns.provider_metadata,
        "lifecycle": {**ns.provider_metadata["lifecycle"], "cleanup": {"state": "pending", "save_outputs": True}},
    }
    await session.commit()
    saves: list = []

    async def overlapping_pass():
        async with factory() as db:
            await notebook_lifecycle.cleanup_session(
                db, await db.get(NotebookSession, ns.id), now=datetime.now(timezone.utc)
            )
            await db.commit()

    async def terminate_session(session_id, **kw):
        saves.append(kw["ran"])
        await overlapping_pass()
        await overlapping_pass()
        await kw["before_release"]([{"filename": "a.csv", "gcs_uri": "s3://w/a.csv", "size_bytes": 1}])
        assert await kw["confirm_release"]()
        from app.adapters.models import TerminationResult

        return TerminationResult(saved=True, release=_gone())

    adapter = _stub_adapter(terminate_session=terminate_session)
    from unittest.mock import patch as _patch

    with _patch.object(notebook_lifecycle, "get_notebook_adapter", lambda: adapter):
        await overlapping_pass()
    assert saves == [True]
    cleanup = (await _lifecycle_of(factory, ns.id))["cleanup"]
    assert cleanup["state"] == "complete" and cleanup.get("save_outputs") is not True
    assert "save_again" not in cleanup


# -- review of 6c12d335 (finding 7): recovery evidence survives every later cleanup write -----------------


def _saving_with_recovery_home(*, crash=False):
    from app.adapters.models import TerminationResult

    async def terminate_session(session_id, **kw):
        files = [{"filename": "a.csv", "gcs_uri": "s3://w/a.csv", "size_bytes": 1}]
        await kw["before_release"](files, home_recovery_prefix="s3://w/sessions/1/home-unverified/")
        if crash:
            raise RuntimeError("the release's reply was lost")
        assert await kw["confirm_release"]()
        return TerminationResult(saved=True, release=_gone(), home_recovery_prefix="s3://w/sessions/1/home-unverified/")

    return terminate_session


@pytest.mark.asyncio
async def test_the_recovery_home_is_recorded_with_the_confirmed_save_even_if_the_release_is_interrupted(
    session, admin_user, factory, working_bucket
):
    from tests.test_notebook_lifecycle_state import _seed

    ns = await _seed(session, admin_user, status="running")
    await _stop(factory, ns.id, _stub_adapter(terminate_session=_saving_with_recovery_home(crash=True)))
    cleanup = (await _lifecycle_of(factory, ns.id))["cleanup"]
    assert cleanup["home_recovery_prefix"] == "s3://w/sessions/1/home-unverified/"
    assert cleanup["save_outputs"] is False and cleanup["state"] == "pending"


@pytest.mark.asyncio
async def test_later_cleanup_writes_keep_the_recovery_home_and_the_lost_work_record(
    session, admin_user, factory, working_bucket, monkeypatch
):
    from datetime import datetime, timezone

    from app.models.notebook_session import NotebookSession
    from app.services import notebook_lifecycle
    from tests.test_notebook_lifecycle_state import _seed

    ns = await _seed(session, admin_user, status="stopped")
    lifecycle = {
        **ns.provider_metadata["lifecycle"],
        "cleanup": {"state": "pending", "work_lost": "the pod was gone", "home_recovery_prefix": "s3://w/h/"},
    }
    ns.provider_metadata = {**ns.provider_metadata, "lifecycle": lifecycle}
    await session.commit()
    adapter = _stub_adapter(release_session_resources=AsyncMock(return_value=_gone()))
    monkeypatch.setattr(notebook_lifecycle, "get_notebook_adapter", lambda: adapter)
    async with factory() as db:
        await notebook_lifecycle.cleanup_session(
            db, await db.get(NotebookSession, ns.id), now=datetime.now(timezone.utc)
        )
        await db.commit()
    cleanup = (await _lifecycle_of(factory, ns.id))["cleanup"]
    assert cleanup["state"] == "complete"
    assert cleanup["work_lost"] == "the pod was gone" and cleanup["home_recovery_prefix"] == "s3://w/h/"


# -- review of 6c12d335 (findings 2 and 6): one ownership decision, taken from the current row -------------


@pytest.mark.asyncio
async def test_real_adapter_a_worker_resumed_after_its_release_was_taken_over_deletes_nothing(
    session, admin_user, db_engine, monkeypatch, mode_adapter_factory, working_bucket
):
    """The Stop is paused while acquiring its client for the delete; its claim expires and a recovery worker
    takes the release over. The resumed worker re-checks its claim before each delete and deletes nothing;
    the successor then releases (once)."""
    from app.services import notebook_service as svc_module

    factory, ns, core, adapter, execs, stream = await _real_stop_world(
        session, admin_user, db_engine, monkeypatch, mode_adapter_factory
    )
    monkeypatch.setattr(svc_module, "get_notebook_adapter", lambda: adapter)
    real_client_on = adapter._client_on
    calls: list = []
    successor: list = []

    async def client_on(expected, **kw):
        calls.append(expected)
        if len(calls) == 2:  # paused while acquiring the client for its delete; another worker takes over
            successor.append(await _take_over_release(factory, ns.id))
        return await real_client_on(expected, **kw)

    monkeypatch.setattr(adapter, "_client_on", client_on)
    with (
        patch("app.adapters.registry.get_storage_adapter", return_value=_storage()),
        patch("kubernetes.stream.stream", side_effect=stream),
    ):
        await svc_module.NotebookService.stop_session(session, ns.id, ns.user_id)
        await session.commit()
    assert successor and core.deletes() == []  # the resumed worker deleted nothing
    assert core.pods and core.services
    lifecycle = await _lifecycle_of(factory, ns.id)
    assert lifecycle["save_claim"]["token"] == successor[0]  # its outcome was not recorded over the successor
    monkeypatch.setattr(adapter, "_client_on", real_client_on)
    await _set_claim(factory, ns.id, at=_ago(46))  # the successor's own pass (modelled by the next recovery)
    assert await _recover(factory, ns.id, adapter, monkeypatch, stream, execs) == []  # only releases
    assert not core.pods and not core.services
    assert sorted(c[1] for c in core.deletes()) == ["pod", "service"]
    cleanup = (await _lifecycle_of(factory, ns.id))["cleanup"]
    assert cleanup["state"] == "complete" and "work_lost" not in cleanup


@pytest.mark.asyncio
async def test_an_authorized_release_is_taken_over_only_by_a_release(session, admin_user, factory):
    """Once a release is authorized its claim expiring hands it only to another release: a new save request
    records nothing and claims nothing; a release keeps the release-in-progress mark."""
    from app.models.notebook_session import NotebookSession
    from app.services.notebook_lifecycle import acquire
    from tests.test_notebook_lifecycle_state import _seed

    ns = await _seed(session, admin_user, status="stopped")
    ns.provider_metadata = {
        **ns.provider_metadata,
        "lifecycle": {
            **ns.provider_metadata["lifecycle"],
            "cleanup": {"state": "pending", "save_outputs": False},
            "save_claim": {"token": "dead", "at": _ago(46), "obligation": True, "releasing": True},
        },
    }
    await session.commit()
    async with factory() as db:  # a worker that would save: it takes the interrupted release over, as a release
        acquired = await acquire(db, await db.get(NotebookSession, ns.id), default_owed=True)
    assert acquired is not None and acquired.owes_save is False
    lifecycle = await _lifecycle_of(factory, ns.id)
    assert lifecycle["save_claim"]["kind"] == "release" and lifecycle["save_claim"]["releasing"] is True
    assert lifecycle["cleanup"]["save_outputs"] is False  # no save is owed again
    async with factory() as db:  # held now: another acquisition behind a release in progress records nothing
        assert await acquire(db, await db.get(NotebookSession, ns.id), default_owed=True) is None
    assert (await _lifecycle_of(factory, ns.id))["cleanup"]["save_outputs"] is False


@pytest.mark.asyncio
async def test_a_delayed_recovery_worker_decides_from_the_current_record(session, admin_user, factory, working_bucket):
    """A recovery worker read the record while a save was owed, then waited; another worker saved and released
    meanwhile. The delayed worker's claim decides from the current row: it saves nothing and loses nothing."""
    from datetime import datetime, timezone

    from app.models.notebook_session import NotebookSession
    from app.services import notebook_lifecycle
    from tests.test_notebook_lifecycle_state import _seed

    ns = await _seed(session, admin_user, status="failed")
    ns.provider_metadata = {
        **ns.provider_metadata,
        "lifecycle": {**ns.provider_metadata["lifecycle"], "cleanup": {"state": "pending", "save_outputs": True}},
    }
    await session.commit()
    async with factory() as delayed_db:
        stale = await delayed_db.get(NotebookSession, ns.id)  # read while the save was owed
        assert stale.provider_metadata["lifecycle"]["cleanup"]["save_outputs"] is True

        async def saving(session_id, **kw):
            await kw["before_release"]([{"filename": "a.csv", "gcs_uri": "s3://w/a.csv", "size_bytes": 1}])
            assert await kw["confirm_release"]()
            from app.adapters.models import TerminationResult

            return TerminationResult(saved=True, release=_gone())

        first = _stub_adapter(terminate_session=saving)
        with patch.object(notebook_lifecycle, "get_notebook_adapter", lambda: first):
            async with factory() as db:
                await notebook_lifecycle.cleanup_session(
                    db, await db.get(NotebookSession, ns.id), now=datetime.now(timezone.utc)
                )
                await db.commit()
        late = _stub_adapter(release_session_resources=AsyncMock(return_value=_gone()))  # refuses any save
        with patch.object(notebook_lifecycle, "get_notebook_adapter", lambda: late):
            await notebook_lifecycle.cleanup_session(delayed_db, stale, now=datetime.now(timezone.utc))
            await delayed_db.commit()
    cleanup = (await _lifecycle_of(factory, ns.id))["cleanup"]
    assert cleanup["state"] == "complete" and "work_lost" not in cleanup and cleanup.get("save_outputs") is not True


# -- review of 6c12d335 (finding 3): registration processes only the persisted inventory -----------------


@pytest.mark.asyncio
async def test_a_displaced_worker_never_registers_its_files_over_the_winners_inventory(
    session, admin_user, factory, working_bucket
):
    """Worker A recorded its save, was displaced, and a newer worker recorded its own confirmed inventory.
    A's registration processes what is recorded (the winner's) and never its local files, and clears only that
    inventory."""
    from sqlalchemy import select

    from app.models.file import File
    from app.models.notebook_session import NotebookSession
    from app.services.notebook_lifecycle import record_confirmed_save
    from tests.test_notebook_lifecycle_state import _seed

    ns = await _seed(session, admin_user, status="running")
    deleted: list = []

    async def a_newer_worker_saves():
        token = await _take_over(factory, ns.id)
        async with factory() as db:
            row = await db.get(NotebookSession, ns.id)
            winner = [{"filename": "winner.csv", "gcs_uri": "s3://bioaf-working/winner.csv", "size_bytes": 2}]
            from app.services.notebook_lifecycle import Ownership

            ownership = Ownership.of(row).claimed(token)
            await record_confirmed_save(db, row, winner, ownership=ownership, working_bucket="bioaf-working")

    adapter = _stub_adapter(terminate_session=_saving_terminate(deleted, between=a_newer_worker_saves))
    await _stop(factory, ns.id, adapter)
    async with factory() as db:
        names = (
            (await db.execute(select(File.filename).where(File.source_notebook_session_id == ns.id))).scalars().all()
        )
    assert "a.csv" not in names
    assert names.count("winner.csv") <= 1
    lifecycle = await _lifecycle_of(factory, ns.id)
    pending = lifecycle.get("outputs_pending")
    assert pending is None or [f["filename"] for f in pending["files"]] == ["winner.csv"]
    assert deleted == []


# -- review of 8d8c59b6 (findings 1, 3, 5): decisions from the current row, at the moment they are taken ---


def _recording_saver(calls):
    """A terminate that saves when asked (records its files through the caller) and releases when authorized."""
    from app.adapters.models import TerminationResult

    async def terminate_session(session_id, **kw):
        calls.append(kw["ran"])
        if kw["ran"]:
            await kw["before_release"]([{"filename": "a.csv", "gcs_uri": "s3://w/a.csv", "size_bytes": 1}])
        confirm = kw.get("confirm_release")
        if confirm is not None and not await confirm():
            return TerminationResult(release=None)
        return TerminationResult(saved=True, release=_gone())

    return terminate_session


async def _set_row(factory, ns_id, **changes):
    from app.models.notebook_session import NotebookSession

    async with factory() as db:
        row = await db.get(NotebookSession, ns_id)
        lifecycle = {**row.provider_metadata.get("lifecycle", {}), **changes.pop("lifecycle", {})}
        for key, value in changes.items():
            setattr(row, key, value)
        row.provider_metadata = {**row.provider_metadata, "lifecycle": lifecycle}
        await db.commit()


@pytest.mark.asyncio
async def test_a_stop_that_read_starting_saves_a_session_that_became_running_before_its_intent(
    session, admin_user, factory, working_bucket, monkeypatch
):
    from app.services import notebook_service as svc_module
    from tests.test_notebook_lifecycle_state import _seed

    ns = await _seed(session, admin_user, status="starting")
    calls: list = []
    monkeypatch.setattr(
        svc_module, "get_notebook_adapter", lambda: _stub_adapter(terminate_session=_recording_saver(calls))
    )
    real_get = svc_module.NotebookService.get_session

    async def read_then_readiness_lands(db, session_id):
        row = await real_get(db, session_id)  # Stop reads ``starting``
        await _set_row(factory, ns.id, status="running")  # the readiness worker commits ``running``
        return row

    monkeypatch.setattr(svc_module.NotebookService, "get_session", staticmethod(read_then_readiness_lands))
    async with factory() as db:
        await svc_module.NotebookService.stop_session(db, ns.id, ns.user_id)
        await db.commit()
    assert calls == [True]  # saved before anything was deleted
    cleanup = (await _lifecycle_of(factory, ns.id))["cleanup"]
    assert cleanup["state"] == "complete" and cleanup["save_outputs"] is False


@pytest.mark.asyncio
async def test_a_stop_whose_workload_changed_before_its_intent_does_no_remote_work(
    session, admin_user, factory, working_bucket, monkeypatch
):
    from app.services import notebook_service as svc_module
    from tests.test_notebook_lifecycle_state import _seed

    ns = await _seed(session, admin_user, status="running")
    calls: list = []
    monkeypatch.setattr(
        svc_module, "get_notebook_adapter", lambda: _stub_adapter(terminate_session=_recording_saver(calls))
    )
    real_get = svc_module.NotebookService.get_session

    async def read_then_the_reference_changes(db, session_id):
        row = await real_get(db, session_id)
        await _set_row(factory, ns.id, compute_job_ref="bioaf-notebook-other")
        return row

    monkeypatch.setattr(svc_module.NotebookService, "get_session", staticmethod(read_then_the_reference_changes))
    async with factory() as db:
        await svc_module.NotebookService.stop_session(db, ns.id, ns.user_id)
        await db.commit()
    assert calls == []
    async with factory() as db:
        from app.models.notebook_session import NotebookSession

        assert (await db.get(NotebookSession, ns.id)).status == "running"


@pytest.mark.asyncio
async def test_a_stop_consumes_the_obligation_it_recorded_when_recovery_saved_first(
    session, admin_user, factory, working_bucket, monkeypatch
):
    """Recovery completed the save after Stop committed its intent and before Stop claimed: Stop only releases
    (no second save, no lost work), as does a concurrent idle stop."""
    from datetime import datetime, timezone

    from app.models.notebook_session import NotebookSession
    from app.services import notebook_lifecycle
    from app.services import notebook_service as svc_module
    from tests.test_notebook_lifecycle_state import _seed

    ns = await _seed(session, admin_user, status="running")
    stop_calls: list = []
    recovery_calls: list = []
    monkeypatch.setattr(
        svc_module, "get_notebook_adapter", lambda: _stub_adapter(terminate_session=_recording_saver(stop_calls))
    )
    real_request = notebook_lifecycle.request_stop

    async def intent_then_recovery(db, row, **kw):
        outcome = await real_request(db, row, **kw)
        recovery = _stub_adapter(terminate_session=_recording_saver(recovery_calls))
        with patch.object(notebook_lifecycle, "get_notebook_adapter", lambda: recovery):
            async with factory() as other:
                await notebook_lifecycle.cleanup_session(
                    other, await other.get(NotebookSession, ns.id), now=datetime.now(timezone.utc)
                )
                await other.commit()
        return outcome

    monkeypatch.setattr(notebook_lifecycle, "request_stop", intent_then_recovery)
    async with factory() as db:
        await svc_module.NotebookService.stop_session(db, ns.id, ns.user_id)
        await db.commit()
    assert recovery_calls == [True] and stop_calls in ([], [False])
    cleanup = (await _lifecycle_of(factory, ns.id))["cleanup"]
    assert cleanup["state"] == "complete" and "work_lost" not in cleanup


@pytest.mark.asyncio
async def test_recovery_never_acts_on_a_session_blocked_after_it_was_read(session, admin_user, factory, working_bucket):
    from datetime import datetime, timezone

    from app.models.notebook_session import NotebookSession
    from app.services import notebook_lifecycle
    from tests.test_notebook_lifecycle_state import _seed

    ns = await _seed(session, admin_user, status="failed")
    await _set_row(factory, ns.id, lifecycle={"cleanup": {"state": "pending", "save_outputs": True}})
    calls: list = []
    async with factory() as db:
        stale = await db.get(NotebookSession, ns.id)
        await _set_row(factory, ns.id, lifecycle={"cleanup": {"state": "blocked", "save_outputs": True, "detail": "x"}})
        with patch.object(
            notebook_lifecycle, "get_notebook_adapter", lambda: _stub_adapter(terminate_session=_recording_saver(calls))
        ):
            await notebook_lifecycle.cleanup_session(db, stale, now=datetime.now(timezone.utc))
            await db.commit()
    assert calls == []
    assert (await _lifecycle_of(factory, ns.id))["cleanup"]["state"] == "blocked"


@pytest.mark.asyncio
async def test_no_command_reaches_a_pod_whose_recorded_uid_changed_before_the_claim(
    session, admin_user, factory, working_bucket
):
    from datetime import datetime, timezone

    from app.models.notebook_session import NotebookSession
    from app.services import notebook_lifecycle
    from tests.test_notebook_lifecycle_state import _seed

    ns = await _seed(session, admin_user, status="failed")
    await _set_row(factory, ns.id, lifecycle={"cleanup": {"state": "pending", "save_outputs": True}})
    calls: list = []
    async with factory() as db:
        stale = await db.get(NotebookSession, ns.id)  # read with the old Pod UID
        await _set_row(factory, ns.id, lifecycle={"pod_uid": "a-newer-pod"})
        with patch.object(
            notebook_lifecycle, "get_notebook_adapter", lambda: _stub_adapter(terminate_session=_recording_saver(calls))
        ):
            await notebook_lifecycle.cleanup_session(db, stale, now=datetime.now(timezone.utc))
            await db.commit()
    assert calls == []


@pytest.mark.asyncio
async def test_real_adapter_a_takeover_during_the_resource_read_stops_that_delete(
    session, admin_user, db_engine, monkeypatch, mode_adapter_factory, working_bucket
):
    """Review of 8d8c59b6 (finding 4): authorized, then the Pod is read; during that read the claim expires and a
    successor takes the release over. The displaced worker re-checks after the read and deletes nothing."""
    from app.services import notebook_service as svc_module

    factory, ns, core, adapter, execs, stream = await _real_stop_world(
        session, admin_user, db_engine, monkeypatch, mode_adapter_factory
    )
    monkeypatch.setattr(svc_module, "get_notebook_adapter", lambda: adapter)
    from app.adapters.notebooks.lifecycle import ReleaseStep

    real_inspect = ReleaseStep.inspect
    reads: list = []
    successor: list = []

    import asyncio

    loop = asyncio.get_running_loop()

    def inspect(step):
        outcome = real_inspect(step)
        reads.append(step.kind)
        if step.kind == "pod" and not successor:  # during the release's read of the Pod (a worker thread)
            successor.append(asyncio.run_coroutine_threadsafe(_take_over_release(factory, ns.id), loop).result(30))
        return outcome

    monkeypatch.setattr(ReleaseStep, "inspect", inspect)
    with (
        patch("app.adapters.registry.get_storage_adapter", return_value=_storage()),
        patch("kubernetes.stream.stream", side_effect=stream),
    ):
        await svc_module.NotebookService.stop_session(session, ns.id, ns.user_id)
        await session.commit()
    assert successor, reads
    assert [c for c in core.deletes() if c[1] == "pod"] == []
    assert core.pods


# -- review of fda5b510 (findings 2 and 5): one ownership rule for every guarded transition ----------------


@pytest.mark.parametrize(
    "change",
    [
        {"cleanup": {"state": "blocked", "detail": "cluster changed", "save_outputs": False}},
        {"cluster_instance": "a-replacement"},
        {"service_uid": "a-replacement-service"},
    ],
    ids=["blocked by another worker", "cluster instance changed", "service uid changed"],
)
@pytest.mark.asyncio
async def test_a_claimant_whose_ownership_changed_mid_settlement_deletes_nothing_and_records_nothing(
    session, admin_user, factory, working_bucket, monkeypatch, change
):
    """Worker A holds the claim; meanwhile another worker blocks the session or its recorded identity changes.
    A's delete authorization and outcome check the same rule as its acquisition: nothing is deleted, nothing is
    recorded complete, and later recovery passes leave it as the other worker left it."""
    from tests.test_notebook_lifecycle_state import _pass, _seed

    ns = await _seed(session, admin_user, status="running")
    deleted: list = []

    async def another_worker_changes_it():
        await _set_row(factory, ns.id, lifecycle=change)

    adapter = _stub_adapter(terminate_session=_saving_terminate(deleted, between=another_worker_changes_it))
    await _stop(factory, ns.id, adapter)
    assert deleted == []
    lifecycle = await _lifecycle_of(factory, ns.id)
    assert lifecycle["cleanup"].get("state") != "complete"
    if "cleanup" in change:
        recovery_calls: list = []
        recovery = _stub_adapter(terminate_session=_recording_saver(recovery_calls))
        await _set_claim(factory, ns.id, at=_ago(46))
        for _ in range(2):
            await _pass(factory, recovery, monkeypatch, None)
        assert recovery_calls == []  # a blocked session is left for an operator
        assert (await _lifecycle_of(factory, ns.id))["cleanup"]["state"] == "blocked"


@pytest.mark.asyncio
async def test_a_delayed_recovery_worker_never_reopens_a_completed_cleanup(
    session, admin_user, factory, working_bucket
):
    from datetime import datetime, timezone

    from app.models.notebook_session import NotebookSession
    from app.services import notebook_lifecycle
    from tests.test_notebook_lifecycle_state import _seed

    ns = await _seed(session, admin_user, status="failed")
    await _set_row(factory, ns.id, lifecycle={"cleanup": {"state": "pending"}})
    async with factory() as delayed:
        stale = await delayed.get(NotebookSession, ns.id)  # read while cleanup was pending
        await _set_row(
            factory, ns.id, lifecycle={"cleanup": {"state": "complete", "pod": "absent", "service": "absent"}}
        )

        async def provider_error(session_id, **kw):
            raise RuntimeError("the provider failed")

        failing = _stub_adapter(terminate_session=provider_error)
        with patch.object(notebook_lifecycle, "get_notebook_adapter", lambda: failing):
            await notebook_lifecycle.cleanup_session(delayed, stale, now=datetime.now(timezone.utc))
            await delayed.commit()
    assert (await _lifecycle_of(factory, ns.id))["cleanup"]["state"] == "complete"


# -- review of 18327fd9 (finding 4): verification writes and an explicit Stop follow the one rule ----------


@pytest.mark.parametrize(
    "settled",
    [
        {"state": "complete", "pod": "absent", "service": "absent", "save_outputs": False},
        {"state": "blocked", "detail": "an operator must review it", "save_outputs": False},
    ],
    ids=["completed meanwhile", "blocked meanwhile"],
)
@pytest.mark.parametrize("verdict", ["deferred", "blocked", "adoption unverifiable"])
@pytest.mark.asyncio
async def test_a_delayed_verification_outcome_never_reopens_or_replaces_what_another_worker_recorded(
    session, admin_user, factory, working_bucket, monkeypatch, settled, verdict
):
    """A worker reads a stopped session, then another worker completes or blocks it; the delayed worker's
    verification outcome (deferred, blocked, or an adoption not verifiable now) is written under the same
    eligibility rule as every acquisition: nothing completed is reopened, no block is replaced."""
    from app.models.notebook_session import NotebookSession
    from app.services import notebook_lifecycle
    from app.services.notebook_service import NotebookService
    from tests.test_notebook_lifecycle_state import _seed

    ns = await _seed(session, admin_user, status="stopped")
    await _set_row(factory, ns.id, lifecycle={"cleanup": {"state": "pending"}})
    async with factory() as delayed:
        stale = await delayed.get(NotebookSession, ns.id)

        async def verify(adapter, row, **kw):
            await _set_row(factory, ns.id, lifecycle={"cleanup": settled})
            if verdict == "adoption unverifiable":
                return notebook_lifecycle.Verdict("ok", adapter.resolve_workload(row))
            state = "pending" if verdict == "deferred" else "blocked"
            cleanup = {"state": state, "detail": "the cluster could not be confirmed"}
            return notebook_lifecycle.Verdict(verdict, cleanup=cleanup)

        monkeypatch.setattr(notebook_lifecycle, "verify_workload", verify)
        monkeypatch.setattr(notebook_lifecycle, "adopt_in_window", AsyncMock(return_value=None))
        await NotebookService.terminate_and_save_outputs(delayed, stale, adapter=_stub_adapter())
        await delayed.commit()
    cleanup = (await _lifecycle_of(factory, ns.id))["cleanup"]
    assert (cleanup["state"], cleanup.get("detail")) == (settled["state"], settled.get("detail"))


@pytest.mark.asyncio
async def test_an_explicit_stop_never_overrides_a_block_committed_after_its_intent(
    session, admin_user, factory, working_bucket, monkeypatch
):
    """The Stop's intent is committed; then another worker blocks the session (a new block). The Stop's
    settlement takes nothing: no save, no delete, and the new block stands."""
    from app.services import notebook_lifecycle
    from app.services import notebook_service as svc_module
    from tests.test_notebook_lifecycle_state import _seed

    ns = await _seed(session, admin_user, status="running")
    deleted: list = []
    adapter = _stub_adapter(terminate_session=_saving_terminate(deleted))
    real_request_stop = notebook_lifecycle.request_stop

    async def intent_then_a_new_block(db, row, **kw):
        outcome = await real_request_stop(db, row, **kw)
        new_block = {"state": "blocked", "detail": "a conflicting Pod appeared", "updated_at": _ago(0)}
        await _set_row(factory, ns.id, lifecycle={"cleanup": {"save_outputs": True, **new_block}})
        return outcome

    monkeypatch.setattr(notebook_lifecycle, "request_stop", intent_then_a_new_block)
    monkeypatch.setattr(svc_module, "get_notebook_adapter", lambda: adapter)
    async with factory() as db:
        await svc_module.NotebookService.stop_session(db, ns.id, ns.user_id)
        await db.commit()
    assert deleted == []
    cleanup = (await _lifecycle_of(factory, ns.id))["cleanup"]
    assert (cleanup["state"], cleanup["detail"], cleanup["save_outputs"]) == (
        "blocked",
        "a conflicting Pod appeared",
        True,
    )


@pytest.mark.parametrize("status", ["stopped", "failed"])
@pytest.mark.asyncio
async def test_an_explicit_stop_retries_the_block_it_found_and_recovery_never_does(
    session, admin_user, factory, working_bucket, monkeypatch, status
):
    """A session left blocked before the Stop: recovery passes leave it; the user's Stop reopens exactly that
    block in its intent and settles it once it verifies."""
    from app.services import notebook_service as svc_module
    from tests.test_notebook_lifecycle_state import _pass, _seed

    ns = await _seed(session, admin_user, status=status)
    await _set_row(
        factory, ns.id, lifecycle={"cleanup": {"state": "blocked", "detail": "unverified", "save_outputs": False}}
    )
    calls: list = []
    adapter = _stub_adapter(terminate_session=_recording_saver(calls))
    for _ in range(2):
        await _pass(factory, adapter, monkeypatch, None)
    assert calls == []
    monkeypatch.setattr(svc_module, "get_notebook_adapter", lambda: adapter)
    async with factory() as db:
        await svc_module.NotebookService.stop_session(db, ns.id, ns.user_id)
        await db.commit()
    assert calls == [False]
    assert (await _lifecycle_of(factory, ns.id))["cleanup"]["state"] == "complete"


# -- review of 3d73e336 (finding 6): an unclaimed write respects an active claim ---------------------------


@pytest.mark.asyncio
async def test_an_unclaimed_verification_outcome_never_overwrites_a_session_another_worker_holds(
    session, admin_user, factory, working_bucket, monkeypatch
):
    """Another worker holds an unexpired claim (it is saving); a verification that cannot confirm the cluster now
    writes nothing over it: the holder's outcome is the one recorded."""
    from app.models.notebook_session import NotebookSession
    from app.services import notebook_lifecycle
    from app.services.notebook_service import NotebookService
    from tests.test_notebook_lifecycle_state import _seed

    ns = await _seed(session, admin_user, status="stopped")
    await _set_row(
        factory, ns.id, lifecycle={"cleanup": {"state": "pending", "save_outputs": True, "detail": "saving"}}
    )
    await _set_claim(factory, ns.id, token="holder", at=_ago(1), obligation=True, kind="save")

    async def deferred(adapter, row, **kw):
        return notebook_lifecycle.Verdict("deferred", cleanup={"state": "pending", "detail": "cluster unconfirmed"})

    monkeypatch.setattr(notebook_lifecycle, "verify_workload", deferred)
    async with factory() as db:
        row = await db.get(NotebookSession, ns.id)
        await NotebookService.terminate_and_save_outputs(db, row, adapter=_stub_adapter())
        await db.commit()
    assert (await _lifecycle_of(factory, ns.id))["cleanup"]["detail"] == "saving"


# -- review of 06db1679 (finding 4): no Pod command without verified execution authority ----------------------


def _unverified_workload(case):
    from tests.support.notebook_identity import INSTANCE

    base = notebook_workload(42, 7, "jupyter")
    if case == "no recorded cluster":
        return recorded(base).model_copy(update={"strict": True})
    if case == "label-only":
        return base.model_copy(update={"cluster_instance": INSTANCE, "strict": False})
    return None


@pytest.mark.parametrize("case", ["no recorded cluster", "label-only", "no workload", "owner only"])
@pytest.mark.asyncio
async def test_termination_runs_no_pod_command_without_verified_execution_authority(adapter, case):
    """Through the public BAL method: a termination whose workload has no recorded cluster, is verified by labels
    only, or is not named at all (nor its owner, or only its owner) runs no command in any Pod and deletes nothing."""
    from tests.support.notebook_identity import on_instance

    core = FakeCore(pods=[notebook_pod(42, 7)], services=[notebook_service(42)])
    core.delete_is_immediate = True
    adapter._get_k8s_core_client = lambda: core
    on_instance(adapter)
    execs: list = []

    def stream(fn, **kw):
        execs.append(" ".join(kw.get("command") or []))
        return _shell_output(execs[-1], 0)

    kwargs = dict(
        pod_name=POD,
        namespace="bioaf-notebooks",
        gcs_home_prefix="s3://bioaf-working/notebooks/42/",
        working_bucket="bioaf-working",
        session_type="jupyter",
        ran=True,
    )
    workload = _unverified_workload(case)
    if workload is not None:
        kwargs["workload"] = workload
    if case == "owner only":
        kwargs["user_id"] = 7
    with (
        patch("app.adapters.registry.get_storage_adapter", return_value=_storage()),
        patch("kubernetes.stream.stream", side_effect=stream),
    ):
        result = await adapter.terminate_session("42", **kwargs)
    assert execs == []
    assert core.deletes() == []
    assert not result.saved


@pytest.mark.parametrize("case", ["no recorded cluster", "label-only", "no workload"])
@pytest.mark.asyncio
async def test_manual_sync_runs_no_pod_command_without_verified_execution_authority(adapter, case):
    """Through the public BAL method: a manual sync without a recorded cluster, verified by labels only, or naming
    no workload runs no command in any Pod (and raises: the caller reports it)."""
    from tests.support.notebook_identity import on_instance

    core = FakeCore(pods=[notebook_pod(42, 7)], services=[notebook_service(42)])
    adapter._get_k8s_core_client = lambda: core
    on_instance(adapter)
    execs: list = []

    def stream(fn, **kw):
        execs.append(" ".join(kw.get("command") or []))
        return _shell_output(execs[-1], 0)

    kwargs = dict(pod_name=POD, gcs_prefix="s3://bioaf-working/notebooks/7/")
    workload = _unverified_workload(case)
    if workload is not None:
        kwargs["workload"] = workload
    with (
        patch("app.adapters.registry.get_storage_adapter", return_value=_storage()),
        patch("kubernetes.stream.stream", side_effect=stream),
    ):
        with pytest.raises(Exception):
            await adapter.sync_session_storage("42", **kwargs)
    assert execs == []
