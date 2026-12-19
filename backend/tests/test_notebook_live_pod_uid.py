"""Plan 03.5A: a notebook is opened only on the running Pod that carries its recorded identity."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from kubernetes.client.exceptions import ApiException

from app.adapters.notebooks.kubernetes import KubernetesNotebookProvider, notebook_workload
from app.exceptions import ConnectionUnavailableError
from app.settings_contract import ComputeMode
from tests.support.mode_adapters import build_mode_adapter

# The recorded identity a session is opened through (the shared access decision): its Pod's UID.
W = notebook_workload(
    41, 5, "jupyter", organization_id=3, namespace="bioaf-notebooks", pod_name="bioaf-notebook-41"
).model_copy(update={"pod_uid": "uid-1"})
LABELS = {"bioaf.io/session": "41", "bioaf.io/user": "5", "bioaf.io/type": "jupyter", "bioaf.io/organization": "3"}


def _pod(labels=LABELS, phase="Running", deleting=None, uid="uid-1"):
    return SimpleNamespace(
        metadata=SimpleNamespace(labels=labels, uid=uid, deletion_timestamp=deleting),
        status=SimpleNamespace(phase=phase),
    )


async def _uid(read):
    provider = build_mode_adapter(KubernetesNotebookProvider, mode=ComputeMode.KUBERNETES)
    core = MagicMock()
    if isinstance(read, Exception):
        core.read_namespaced_pod.side_effect = read
    else:
        core.read_namespaced_pod.return_value = read
    from unittest.mock import AsyncMock

    with (
        patch.object(provider, "_get_k8s_core_client", return_value=core),
        patch.object(provider, "_get_api_client_async", AsyncMock()),  # every acquisition refreshes first
    ):
        return await provider.live_pod_uid(W), core


@pytest.mark.asyncio
async def test_the_owned_running_pod_gives_its_uid():
    uid, core = await _uid(_pod())
    assert uid == "uid-1"
    assert core.read_namespaced_pod.call_args.args[:2] == ("bioaf-notebook-41", "bioaf-notebooks")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "pod",
    [
        _pod(labels={**LABELS, "bioaf.io/session": "42"}),
        _pod(labels={**LABELS, "bioaf.io/user": "6"}),
        _pod(labels={**LABELS, "bioaf.io/organization": "9"}),
        _pod(phase="Pending"),
        _pod(deleting="2026-11-25T00:00:00Z"),
        _pod(uid=None),
    ],
)
async def test_any_other_pod_is_refused(pod):
    with pytest.raises(ConnectionUnavailableError):
        await _uid(pod)


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [ApiException(status=404), ApiException(status=403), TimeoutError()])
async def test_an_unreadable_pod_is_refused(error):
    with pytest.raises(ConnectionUnavailableError):
        await _uid(error)


@pytest.mark.asyncio
async def test_a_cluster_deployed_after_startup_is_read_before_the_pod(session):
    """The gateway loads adapters at start, which on a new installation is before compute is deployed.

    Opening a session launched later must read the now-recorded cluster instead of refusing every access
    until the process restarts.
    """
    import base64

    from app.adapters.cluster_auth.gcp import GkeClusterAuthProvider
    from app.database import async_session_factory
    from app.platform.platform_config_service import PlatformConfigService

    class _Auth(GkeClusterAuthProvider):
        def bearer_token(self, cluster_config: dict) -> str:
            return "token"

    provider = KubernetesNotebookProvider(session_factory=async_session_factory, mode=ComputeMode.KUBERNETES)
    provider._gke._cluster_auth_provider = _Auth()
    await provider.load_cluster_config()  # startup: nothing deployed yet

    await PlatformConfigService.set(session, "gke_cluster_endpoint", "203.0.113.9")
    await PlatformConfigService.set(session, "gke_cluster_ca_cert", base64.b64encode(b"ca").decode())
    await session.commit()

    built = []
    core = MagicMock()
    core.read_namespaced_pod.return_value = _pod()

    def _core_v1(api_client=None):
        built.append(api_client.configuration.host)
        return core

    with patch("app.adapters.kubernetes.connection.client.CoreV1Api", side_effect=_core_v1):
        uid = await provider.live_pod_uid(W)

    assert uid == "uid-1"
    assert built == ["https://203.0.113.9"]


# -- plan amendment step 3: the gateway's verified destination -----------------------------------


def _proxy_adapter(pod, *, instance="instance-test"):
    from unittest.mock import AsyncMock

    from tests.support.notebook_identity import on_instance

    provider = build_mode_adapter(KubernetesNotebookProvider, mode=ComputeMode.KUBERNETES)
    core = MagicMock()
    core.read_namespaced_pod.return_value = pod
    api_client = MagicMock(name="api client")
    provider._get_k8s_core_client = lambda: core
    provider._get_api_client = lambda: api_client
    provider._get_api_client_async = AsyncMock()
    provider._gke._api_client = api_client
    on_instance(provider, instance)
    return provider, api_client


@pytest.mark.asyncio
async def test_the_proxy_reaches_only_the_recorded_pod_on_the_recorded_cluster():
    provider, api_client = _proxy_adapter(_pod(uid="uid-1"))
    assert await provider.proxy_client(W.model_copy(update={"cluster_instance": "instance-test"})) is api_client


@pytest.mark.parametrize(
    "pod,instance",
    [(_pod(uid="replacement"), "instance-test"), (_pod(uid="uid-1"), "replacement-cluster")],
    ids=["replacement pod", "refreshed to another cluster"],
)
@pytest.mark.asyncio
async def test_the_proxy_refuses_a_destination_other_than_the_verified_one(pod, instance):
    """Thirteenth review (finding 5): after authorization the proxy targeted a replacement cluster."""
    from app.adapters.notebooks.kubernetes import NotebookClusterChangedError

    provider, _ = _proxy_adapter(pod, instance=instance)
    with pytest.raises((ConnectionUnavailableError, NotebookClusterChangedError)):
        await provider.proxy_client(W.model_copy(update={"cluster_instance": "instance-test"}))


@pytest.mark.asyncio
async def test_a_cached_confirmation_never_applies_to_another_recorded_uid():
    from unittest.mock import AsyncMock

    from app.notebook_gateway.access import PodConfirmations

    adapter = MagicMock()
    adapter.live_pod_uid = AsyncMock(side_effect=["uid-1", "uid-2"])
    confirmations = PodConfirmations(ttl=60)
    first = W.model_copy(update={"cluster_instance": "instance-test", "pod_uid": "uid-1"})
    assert await confirmations.uid(adapter, first) == "uid-1"
    second = first.model_copy(update={"pod_uid": "uid-2"})
    assert await confirmations.uid(adapter, second) == "uid-2"  # read again, not the cached uid-1
    assert adapter.live_pod_uid.await_count == 2


# -- review of bb8ce971 (finding 6): every proxied request re-applies the shared Pod rule ----------------


@pytest.mark.parametrize(
    "pod",
    [
        _pod(labels={**LABELS, "bioaf.io/organization": "9"}),
        _pod(phase="Failed"),
        _pod(phase="Succeeded"),
        _pod(labels={**LABELS, "bioaf.io/user": "6"}),
        _pod(deleting="2026-11-25T00:00:00Z"),
    ],
    ids=["other organization", "failed", "succeeded", "other owner", "ending"],
)
@pytest.mark.asyncio
async def test_the_proxy_destination_must_still_be_the_sessions_running_pod(pod):
    """A cached confirmation never carries a request to a Pod whose Organization, owner or phase changed."""
    provider, _ = _proxy_adapter(pod)
    workload = W.model_copy(update={"cluster_instance": "instance-test"})
    with pytest.raises(ConnectionUnavailableError):
        await provider.proxy_client(workload)


@pytest.mark.asyncio
async def test_the_proxy_reaches_the_verified_workloads_pod():
    provider, api_client = _proxy_adapter(_pod(uid="uid-1"))
    assert await provider.proxy_client(W.model_copy(update={"cluster_instance": "instance-test"})) is api_client


@pytest.mark.asyncio
async def test_the_gateway_hands_the_transport_the_complete_verified_workload():
    from unittest.mock import AsyncMock

    from app.notebook_gateway.transport import KubernetesPodProxyTransport
    from app.services.notebook_access_grant import AccessGrant

    adapter = MagicMock()
    adapter.proxy_client = AsyncMock(side_effect=ConnectionUnavailableError("no", reason="unconfirmed"))
    workload = W.model_copy(update={"cluster_instance": "instance-test"})
    access = SimpleNamespace(cluster_instance="instance-test", pod_uid="uid-1", workload=workload)
    grant = AccessGrant(5, 3, 41, "uid-1", "bioaf-notebook-41", "bioaf-notebooks")
    with pytest.raises(ConnectionUnavailableError):
        await KubernetesPodProxyTransport(lambda: adapter).upstream(grant, "jupyter", access=access)
    assert adapter.proxy_client.await_args.args == (workload,)
