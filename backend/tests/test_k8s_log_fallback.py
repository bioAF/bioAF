"""Tests that _k8s_get_job_logs falls back to pod status when kubelet is gone.

When a GKE node scales down, the kubelet becomes unavailable and
read_namespaced_pod_log raises an ApiException. The adapter should
fall back to reading the container's termination reason, exit code,
and message from the pod status object (which the API server retains).
"""

from unittest.mock import MagicMock, patch

import pytest
from kubernetes.client.rest import ApiException

from app.settings_contract import ComputeMode
from app.adapters.compute.kubernetes import KubernetesComputeProvider
from tests.support.bound_cluster import verified_connection


@pytest.fixture
def adapter(mode_adapter_factory):
    provider = mode_adapter_factory(KubernetesComputeProvider, mode=ComputeMode.KUBERNETES)
    provider._namespace_ready = True
    # Owner-approved change (review round 8, finding 2): a live read needs a verified cluster instance.
    verified_connection(provider)
    return provider


def _make_pod(exit_code=1, reason="Error", message="", phase="Failed"):
    """Build a mock pod object with container status info."""
    pod = MagicMock()
    pod.metadata.name = "bioaf-pipeline-1-abc12"
    pod.status.phase = phase

    container_status = MagicMock()
    container_status.name = "pipeline"
    terminated = MagicMock()
    terminated.exit_code = exit_code
    terminated.reason = reason
    terminated.message = message
    container_status.state.terminated = terminated
    container_status.state.waiting = None

    pod.status.container_statuses = [container_status]
    pod.status.init_container_statuses = []
    return pod


class TestLogFallback:
    @pytest.mark.asyncio
    async def test_falls_back_to_pod_status_when_kubelet_unavailable(self, adapter):
        """When read_namespaced_pod_log fails, extract info from pod status."""
        pod = _make_pod(exit_code=1, reason="Error", message="")
        pod_list = MagicMock()
        pod_list.items = [pod]

        mock_core = MagicMock()
        mock_core.list_namespaced_pod.return_value = pod_list
        mock_core.read_namespaced_pod_log.side_effect = ApiException(status=500, reason="No agent available")

        with patch.object(adapter, "_get_k8s_core_client", return_value=mock_core):
            logs = await adapter._k8s_get_job_logs("bioaf-pipeline-1")

        # Should contain useful info, not "could not retrieve logs"
        assert "exit code" in logs.lower() or "exit_code" in logs.lower()
        assert "1" in logs

    @pytest.mark.asyncio
    async def test_includes_termination_message_when_available(self, adapter):
        """If the container has a termination message, include it."""
        pod = _make_pod(exit_code=137, reason="OOMKilled", message="memory limit exceeded")
        pod_list = MagicMock()
        pod_list.items = [pod]

        mock_core = MagicMock()
        mock_core.list_namespaced_pod.return_value = pod_list
        mock_core.read_namespaced_pod_log.side_effect = ApiException(status=500, reason="No agent available")

        with patch.object(adapter, "_get_k8s_core_client", return_value=mock_core):
            logs = await adapter._k8s_get_job_logs("bioaf-pipeline-1")

        assert "OOMKilled" in logs
        assert "137" in logs

    @pytest.mark.asyncio
    async def test_returns_normal_logs_when_kubelet_available(self, adapter):
        """Happy path: kubelet is up, return actual container logs."""
        pod = _make_pod()
        pod_list = MagicMock()
        pod_list.items = [pod]

        mock_core = MagicMock()
        mock_core.list_namespaced_pod.return_value = pod_list
        mock_core.read_namespaced_pod_log.return_value = "Nextflow output here..."

        with patch.object(adapter, "_get_k8s_core_client", return_value=mock_core):
            logs = await adapter._k8s_get_job_logs("bioaf-pipeline-1")

        assert logs == "Nextflow output here..."

    @pytest.mark.asyncio
    async def test_decodes_bytes_pod_logs(self, adapter):
        """Newer kubernetes clients (>=31) return bytes from read_namespaced_pod_log.

        The adapter's contract is ``-> str``; if it passes bytes through, the log
        renders as a Python bytes repr (``b"...\\n..."`` with literal newlines).
        Decode defensively so the contract holds across client versions.
        """
        pod = _make_pod()
        pod_list = MagicMock()
        pod_list.items = [pod]

        mock_core = MagicMock()
        mock_core.list_namespaced_pod.return_value = pod_list
        mock_core.read_namespaced_pod_log.return_value = b"process.executor = 'k8s'\nNextflow output\n"

        with patch.object(adapter, "_get_k8s_core_client", return_value=mock_core):
            logs = await adapter._k8s_get_job_logs("bioaf-pipeline-1")

        assert isinstance(logs, str)
        assert logs == "process.executor = 'k8s'\nNextflow output\n"
        assert not logs.startswith("b'") and not logs.startswith('b"')


# Review round 4, finding 4: the live head lookup (display and capture) checks the Job and lists its pods through one
# acquisition, so a rotation while its clients are built can never check the Job on one cluster and list pods on
# another. The installed SDK's API classes run; only their network operations are recorded.
@pytest.mark.asyncio
@pytest.mark.parametrize("refresh", [False, True], ids=["stable", "rotation-while-acquiring"])
async def test_the_head_lookup_never_mixes_cluster_clients(mode_adapter_factory, monkeypatch, refresh):
    from types import SimpleNamespace as Obj
    from unittest.mock import AsyncMock

    from kubernetes import client

    from app.adapters.compute import kubernetes as compute

    p = mode_adapter_factory(KubernetesComputeProvider, mode=ComputeMode.KUBERNETES)
    p._ensure_cluster_config_fresh = AsyncMock()
    calls = []

    def select(name):
        host = f"https://{name}.invalid"
        cfg = {"gke_cluster_endpoint": host, "gke_cluster_ca_cert": "ca-" + name}
        p._cluster_config = cfg
        api = client.ApiClient(client.Configuration(host=host))
        api._bioaf_config = cfg
        p._gke._entry = api, (host, "ca-" + name)

    select("a")
    monkeypatch.setattr(p._gke, "get_api_client", lambda: p._gke._entry[0])
    original = p._get_k8s_core_client

    def core():
        built = original()
        if refresh and built.api_client.configuration.host == "https://a.invalid":
            select("b")  # the connection rotates while this operation builds its clients
        return built

    def job(api, **kw):
        calls.append(("job", api.api_client.configuration.host))
        return Obj(metadata=Obj(labels={compute.PIPELINE_RUN_LABEL: "42"}, uid="job-uid"))

    def pods(api, **kw):
        calls.append(("list", api.api_client.configuration.host))
        return Obj(items=[])

    monkeypatch.setattr(p, "_get_k8s_core_client", core)
    monkeypatch.setattr(client.BatchV1Api, "read_namespaced_job", job)
    monkeypatch.setattr(client.CoreV1Api, "list_namespaced_pod", pods)
    await p._head_pod("head", "bioaf-pipelines", 42, "job-uid")
    if not refresh:
        assert calls == [("job", "https://a.invalid"), ("list", "https://a.invalid")]
    assert [kind for kind, _ in calls] == ["job", "list"]
    assert len({host for _, host in calls}) == 1, calls


# Review round 4, finding 7: the live selector applies the one head pod rule (head_pod.controlling_job).
@pytest.mark.parametrize(
    "owners,attributed",
    [
        ([{"kind": "Job", "controller": True, "name": "head", "uid": "job-uid"}], True),
        ([{"kind": "Job", "controller": False, "name": "head", "uid": "job-uid"}], False),
        ([{"kind": "Job", "controller": True, "name": "", "uid": "job-uid"}], False),
        (
            [
                {"kind": "Job", "controller": True, "name": "head", "uid": "job-uid"},
                {"kind": "Job", "controller": True, "name": "other", "uid": "other-uid"},
            ],
            False,
        ),
    ],
    ids=["one-controller", "not-a-controller", "empty-name", "two-controllers"],
)
def test_the_live_selector_attributes_only_a_single_controlling_job(owners, attributed):
    from types import SimpleNamespace

    from app.adapters.compute.kubernetes import _select_head_pod

    # Owner-approved change (review round 6, finding 5): the pod carries its own name and UID, as the API writes it.
    pod = SimpleNamespace(metadata=SimpleNamespace(name="head-x7k2p", uid="pod-uid", owner_references=owners))
    assert (_select_head_pod([pod], "job-uid", "head") is pod) is attributed


# Review round 5, finding 6: a pod is a head only with its own complete identity (name and UID).
@pytest.mark.parametrize("missing", ["name", "uid"])
def test_the_live_selector_refuses_a_pod_without_its_own_name_or_uid(missing):
    from types import SimpleNamespace

    from app.adapters.compute.kubernetes import _select_head_pod

    owners = [{"kind": "Job", "controller": True, "name": "head", "uid": "job-uid"}]
    metadata = dict(name="head-x7k2p", uid="pod-uid", owner_references=owners)
    metadata[missing] = ""
    pod = SimpleNamespace(metadata=SimpleNamespace(**metadata))
    assert _select_head_pod([pod], "job-uid", "head") is None
