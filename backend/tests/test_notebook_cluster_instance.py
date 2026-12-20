"""A notebook session is bound to the cluster instance it launched on, not only to its name.

The recorded ``project-or-account/location/name`` survives a same-name replacement (teardown and
redeploy), so a reservation also records the instance: a fingerprint of the endpoint and CA the
backend's client was built for. A launch whose client now points elsewhere creates nothing; stop and
cleanup never act on a replacement (blocked, never redirected); records without an instance keep
the name check alone. A cluster that cannot be read right now defers work.
"""

from __future__ import annotations

import base64
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.adapters.kubernetes.connection import GkeConnection
from app.adapters.notebooks.kubernetes import KubernetesNotebookProvider, NotebookClusterChangedError
from app.models.notebook_session import NotebookSession
from app.services.notebook_lifecycle import verify_workload
from app.settings_contract import ComputeMode

CA_A = base64.b64encode(b"-----CA A-----").decode()
CA_B = base64.b64encode(b"-----CA B-----").decode()


def test_the_instance_changes_with_the_endpoint_or_the_ca_and_not_otherwise():
    a = GkeConnection.instance_of("https://10.0.0.1", CA_A)
    assert a == GkeConnection.instance_of("https://10.0.0.1", CA_A)
    assert a != GkeConnection.instance_of("https://10.0.0.2", CA_A)
    assert a != GkeConnection.instance_of("https://10.0.0.1", CA_B)
    assert GkeConnection.instance_of("", CA_A) is None
    assert GkeConnection.instance_of("https://10.0.0.1", "") is None


def _provider(mode_adapter_factory, endpoint="https://10.0.0.1", ca=CA_A):
    provider = mode_adapter_factory(KubernetesNotebookProvider, mode=ComputeMode.KUBERNETES)
    provider._gke._cluster_config = {"gke_cluster_endpoint": endpoint, "gke_cluster_ca_cert": ca}
    provider._gke._api_client = MagicMock()
    provider._gke._client_created_at = time.monotonic()
    provider._gke._cached_cluster_fingerprint = (endpoint, ca)
    return provider


@pytest.mark.asyncio
async def test_the_adapter_reports_the_instance_its_client_targets(mode_adapter_factory):
    provider = _provider(mode_adapter_factory)
    with patch.object(provider._gke, "load_cluster_config", AsyncMock(return_value=provider._gke._cluster_config)):
        instance = await provider.workload_cluster_instance()
    assert instance == GkeConnection.instance_of("https://10.0.0.1", CA_A)


@pytest.mark.asyncio
async def test_a_launch_whose_client_targets_another_instance_creates_nothing(mode_adapter_factory):
    provider = _provider(mode_adapter_factory, endpoint="https://10.0.0.2", ca=CA_B)
    core = MagicMock()
    spec = {
        "session_type": "jupyter",
        "session_id": 42,
        "user_id": 7,
        "cpu_cores": 1,
        "memory_gb": 2,
        "cluster_instance": GkeConnection.instance_of("https://10.0.0.1", CA_A),
    }
    with (
        patch.object(provider, "_get_api_client_async", AsyncMock()),
        patch.object(provider, "_get_k8s_core_client", return_value=core),
        patch.object(provider, "_get_k8s_rbac_client", return_value=MagicMock()),
    ):
        with pytest.raises(NotebookClusterChangedError):
            await provider._k8s_launch_session(spec)
    core.create_namespaced_pod.assert_not_called()
    core.create_namespaced_secret.assert_not_called()
    core.create_namespaced_service.assert_not_called()


def _session(lifecycle: dict) -> NotebookSession:
    return NotebookSession(
        id=42,
        user_id=7,
        organization_id=1,
        session_type="jupyter",
        status="running",
        slurm_job_id="42",
        compute_job_ref="bioaf-notebook-42",
        k8s_pod_name="bioaf-notebook-42",
        k8s_namespace="bioaf-notebooks",
        provider_metadata={
            "pod_name": "bioaf-notebook-42",
            "namespace": "bioaf-notebooks",
            "lifecycle": {"reserved_at": "2026-12-17T00:00:00+00:00", **lifecycle},
        },
    )


def _verifying_adapter(mode_adapter_factory, *, cluster: str | None, instance: str | None):
    provider = mode_adapter_factory(KubernetesNotebookProvider, mode=ComputeMode.KUBERNETES)
    provider.workload_cluster = AsyncMock(return_value=cluster)
    provider.workload_cluster_instance = AsyncMock(return_value=instance)
    return provider


@pytest.mark.asyncio
async def test_a_same_name_replacement_blocks_cleanup(mode_adapter_factory):
    ns = _session({"cluster": "p/us-east1/bioaf", "cluster_instance": "aaaa"})
    adapter = _verifying_adapter(mode_adapter_factory, cluster="p/us-east1/bioaf", instance="bbbb")
    verdict = await verify_workload(adapter, ns)
    assert verdict.kind == "blocked"
    assert "replaced" in (verdict.cleanup or {})["detail"]


@pytest.mark.asyncio
async def test_the_same_instance_is_acted_on(mode_adapter_factory):
    ns = _session({"cluster": "p/us-east1/bioaf", "cluster_instance": "aaaa"})
    adapter = _verifying_adapter(mode_adapter_factory, cluster="p/us-east1/bioaf", instance="aaaa")
    verdict = await verify_workload(adapter, ns)
    assert verdict.kind == "ok"
    assert verdict.workload.cluster_instance == "aaaa"


@pytest.mark.asyncio
async def test_an_unreadable_instance_defers_cleanup(mode_adapter_factory):
    ns = _session({"cluster": "p/us-east1/bioaf", "cluster_instance": "aaaa"})
    adapter = _verifying_adapter(mode_adapter_factory, cluster="p/us-east1/bioaf", instance=None)
    verdict = await verify_workload(adapter, ns)
    assert verdict.kind == "deferred"


@pytest.mark.asyncio
async def test_a_record_without_an_instance_is_never_acted_on_automatically(mode_adapter_factory):
    """Ninth and tenth reviews: the name check, and inferred evidence, let cleanup act on a replacement
    cluster. A record without a recorded instance is blocked until the upgrade identity step binds it."""
    from app.services.notebook_lifecycle import IDENTITY_STEP_DETAIL

    ns = _session({"cluster": "p/us-east1/bioaf"})
    adapter = _verifying_adapter(mode_adapter_factory, cluster="p/us-east1/bioaf", instance="bbbb")
    verdict = await verify_workload(adapter, ns)
    assert verdict.kind == "blocked" and (verdict.cleanup or {})["detail"] == IDENTITY_STEP_DETAIL


@pytest.mark.asyncio
async def test_a_region_change_alone_blocks_cleanup(mode_adapter_factory):
    ns = _session({"cluster": "123/us-west-1/bioaf", "cluster_instance": "aaaa"})
    adapter = _verifying_adapter(mode_adapter_factory, cluster="123/us-west-2/bioaf", instance="aaaa")
    verdict = await verify_workload(adapter, ns)
    assert verdict.kind == "blocked"


@pytest.mark.asyncio
async def test_terminate_refuses_a_workload_bound_to_another_instance(mode_adapter_factory):
    """The adapter repeats the check with the client it is about to use: no exec, no delete."""
    from app.adapters.notebooks.kubernetes import notebook_workload

    provider = _provider(mode_adapter_factory, endpoint="https://10.0.0.2", ca=CA_B)
    workload = notebook_workload(42, 7, "jupyter", organization_id=1).model_copy(
        update={"cluster_instance": GkeConnection.instance_of("https://10.0.0.1", CA_A)}
    )
    core = MagicMock()
    with (
        patch.object(provider, "_get_api_client_async", AsyncMock()),
        patch.object(provider, "_get_k8s_core_client", return_value=core),
        patch("kubernetes.stream.stream") as stream,
    ):
        result = await provider._k8s_terminate_session(
            session_id=42,
            pod_name="bioaf-notebook-42",
            namespace="bioaf-notebooks",
            gcs_home_prefix="",
            session_type="jupyter",
            user_id=7,
            ran=True,
            workload=workload,
        )
        # Reported (never raised) as no verified client, so the application spends no save attempt on it.
        assert result["save_outcome"] == "client_unavailable"
        with pytest.raises(NotebookClusterChangedError):
            await provider.release_session_resources(workload)
    stream.assert_not_called()
    core.delete_namespaced_pod.assert_not_called()
    core.delete_namespaced_service.assert_not_called()


@pytest.fixture
def factory(db_engine):
    from sqlalchemy.ext.asyncio import async_sessionmaker

    return async_sessionmaker(db_engine, expire_on_commit=False)


@pytest.mark.asyncio
async def test_reservation_records_the_instance_and_the_launch_carries_it(session, admin_user, factory, monkeypatch):
    from tests.test_notebook_lifecycle_state import _Adapter, _launch

    class InstanceAdapter(_Adapter):
        spec: dict = {}

        async def workload_cluster_instance(self):
            return "aaaa"

        async def launch_session(self, spec):
            InstanceAdapter.spec = dict(spec)
            return await super().launch_session(spec)

    adapter = InstanceAdapter(factory)
    ns = await _launch(session, admin_user, adapter, monkeypatch)
    lifecycle = ns.provider_metadata["lifecycle"]
    assert lifecycle["cluster"] == "lab-proj/bioaf-lab-abc123"
    assert lifecycle["cluster_instance"] == "aaaa"
    assert InstanceAdapter.spec["cluster_instance"] == "aaaa"


@pytest.mark.parametrize("kind", ["notebook", "cellxgene"])
@pytest.mark.asyncio
async def test_a_replacement_cluster_gets_its_namespace_set_up_again(mode_adapter_factory, kind):
    """The namespace-ready cache belongs to one cluster instance; a replacement starts empty."""
    from kubernetes.client.rest import ApiException

    from app.adapters.cellxgene.kubernetes import KubernetesCellxgeneProvider

    if kind == "notebook":
        provider = _provider(mode_adapter_factory)
        ensure = provider.ensure_notebook_namespace
    else:
        provider = KubernetesCellxgeneProvider()
        provider._gke._cluster_config = {"gke_cluster_endpoint": "https://10.0.0.1", "gke_cluster_ca_cert": CA_A}
        provider._gke._api_client = MagicMock()
        provider._gke._cached_cluster_fingerprint = ("https://10.0.0.1", CA_A)
        ensure = provider.ensure_cellxgene_namespace
    core, rbac = MagicMock(), MagicMock()
    core.read_namespace.side_effect = ApiException(status=404)
    with (
        patch.object(provider, "_get_k8s_core_client", return_value=core),
        patch.object(provider, "_get_k8s_rbac_client", return_value=rbac),
    ):
        await ensure()
        assert core.create_namespace.call_count == 1
        await ensure()
        assert core.create_namespace.call_count == 1  # same instance: cached
        replacement = MagicMock(name="client-for-the-replacement")  # a rebuild, as the real build stamps it
        replacement._bioaf_config = {"gke_cluster_endpoint": "https://10.0.0.2", "gke_cluster_ca_cert": CA_B}
        provider._gke._entry = (replacement, ("https://10.0.0.2", CA_B))
        await ensure()
    assert core.create_namespace.call_count == 2


@pytest.mark.asyncio
async def test_the_launch_records_the_pod_uid_and_cleanup_addresses_only_that_pod(
    session, admin_user, factory, monkeypatch, mode_adapter_factory
):
    from app.adapters.models import SessionInfo
    from tests.test_notebook_lifecycle_state import POD, _Adapter, _launch

    class UidAdapter(_Adapter):
        async def launch_session(self, spec):
            sid = spec["session_id"]
            return SessionInfo(
                session_id=str(sid),
                status="starting",
                pod_name=POD.format(sid),
                namespace="bioaf-notebooks",
                pod_uid="uid-77",
            )

    ns = await _launch(session, admin_user, UidAdapter(factory), monkeypatch)
    assert ns.provider_metadata["lifecycle"]["pod_uid"] == "uid-77"
    provider = mode_adapter_factory(KubernetesNotebookProvider, mode=ComputeMode.KUBERNETES)
    workload, _ = provider.resolve_workload(ns)
    assert workload.pod_uid == "uid-77"


@pytest.mark.parametrize(
    "apply,states,code",
    [(False, ["bound"], 3), (True, ["bound", "nothing"], 0), (True, ["bound", "foreign"], 3), (True, [], 0)],
    ids=["report only", "all bound", "one not bound", "nothing to bind"],
)
def test_the_upgrade_identity_step_reports_and_exits_by_outcome(monkeypatch, capsys, apply, states, code):
    import contextlib

    from app.cli import bind_notebook_identity
    from app.services.notebook_lifecycle import BindingFinding

    seen = {}

    async def bind(session, adapter, *, apply):
        seen["apply"] = apply
        return [BindingFinding(i + 1, "jupyter", state) for i, state in enumerate(states)]

    @contextlib.asynccontextmanager
    async def factory():
        yield object()

    async def initialize(*a, **k):
        return None

    monkeypatch.setattr("app.services.notebook_lifecycle.bind_records_at_upgrade", bind)
    monkeypatch.setattr("app.adapters.registry.initialize_adapters", initialize)
    monkeypatch.setattr("app.adapters.registry.get_notebook_adapter", lambda: object())
    monkeypatch.setattr("app.database.async_session_factory", factory)
    argv = ["--confirm-cluster-not-replaced"] if apply else []
    assert bind_notebook_identity.main(argv) == code
    assert seen["apply"] is apply
    out = capsys.readouterr().out
    if not apply and states:
        assert "Nothing was written" in out
    for state in states:
        assert f": {state} (" in out
