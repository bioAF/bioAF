"""Every Kubernetes API call made through the shared connection is bounded.

The kubernetes client sends ``timeout=None`` to urllib3 when a call passes no ``_request_timeout`` (no bound at all),
and silently drops a float ``_request_timeout``. Live (AWS, 2026-12-10): with the cluster endpoint unreachable, one
such call blocked the backend's event loop for about 12 minutes.
"""

import socket
import threading
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.adapters.kubernetes import connection
from tests.test_gke_connection import _conn


def _real_ca_b64() -> str:
    """A real (self-signed) CA, so the client gets as far as the TLS handshake with the test server."""
    import base64
    import datetime

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "test-ca")])
    now = datetime.datetime.now(datetime.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(1)
        .not_valid_before(now)
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    return base64.b64encode(cert.public_bytes(serialization.Encoding.PEM)).decode()


_CA = _real_ca_b64()


def _client(endpoint="https://127.0.0.1:1"):
    conn = _conn()
    conn._cluster_config = {"gke_cluster_endpoint": endpoint, "gke_cluster_ca_cert": _CA}
    creds = MagicMock()
    creds.token = "tok"
    with patch("app.adapters.credentials.credential_injector.load_gcp_credentials", return_value=creds):
        return conn.build_out_of_cluster_client()


def _timeout_sent(api_client, **kwargs):
    sent = {}

    def capture(method, url, **kw):
        sent["timeout"] = kw.get("timeout")
        response = MagicMock(status=200, data=b"{}", reason="OK")
        response.getheaders.return_value = {}
        return response

    with patch.object(api_client.rest_client.pool_manager, "request", side_effect=capture):
        api_client.rest_client.request("GET", "https://127.0.0.1:1/version", **kwargs)
    return sent["timeout"]


def test_a_call_without_a_timeout_gets_the_default_bound():
    timeout = _timeout_sent(_client())
    assert type(timeout).__name__ == "Timeout"
    assert timeout.connect_timeout == connection.K8S_CONNECT_TIMEOUT_SECONDS
    assert timeout.read_timeout == connection.K8S_READ_TIMEOUT_SECONDS


def test_an_explicit_whole_second_timeout_is_kept():
    assert _timeout_sent(_client(), _request_timeout=1800).total == 1800


def test_a_fractional_timeout_is_honored_rather_than_dropped():
    timeout = _timeout_sent(_client(), _request_timeout=2.5)
    assert type(timeout).__name__ == "Timeout"
    assert (timeout.connect_timeout, timeout.read_timeout) == (2.5, 2.5)


def test_a_connection_and_read_pair_is_kept():
    timeout = _timeout_sent(_client(), _request_timeout=(3, 7))
    assert (timeout.connect_timeout, timeout.read_timeout) == (3, 7)


def test_a_cluster_that_never_answers_fails_the_call_within_the_bound(monkeypatch):
    """A listener that accepts and never responds: the call ends near the read bound, not never."""
    monkeypatch.setattr(connection, "K8S_READ_TIMEOUT_SECONDS", 1)
    monkeypatch.setattr(connection, "K8S_CONNECT_TIMEOUT_SECONDS", 1)
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(8)
    held = []
    stop = threading.Event()

    def accept():
        server.settimeout(0.2)
        while not stop.is_set():
            try:
                held.append(server.accept()[0])
            except OSError:
                continue

    thread = threading.Thread(target=accept, daemon=True)
    thread.start()
    api_client = _client(f"https://127.0.0.1:{server.getsockname()[1]}")
    api_client.configuration.retries = 0
    api_client.rest_client.pool_manager.connection_pool_kw["retries"] = False
    started = time.monotonic()
    try:
        with pytest.raises(Exception):
            api_client.rest_client.request("GET", f"https://127.0.0.1:{server.getsockname()[1]}/version")
        assert time.monotonic() - started < 10
    finally:
        stop.set()
        thread.join(2)
        for s in held:
            s.close()
        server.close()


class _HangingServer:
    """Accepts connections and never answers; counts the attempts."""

    def __init__(self):
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(16)
        self.accepted = []
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    @property
    def url(self):
        return f"https://127.0.0.1:{self.sock.getsockname()[1]}"

    def _run(self):
        self.sock.settimeout(0.05)
        while not self._stop.is_set():
            try:
                self.accepted.append(self.sock.accept()[0])
            except OSError:
                continue

    def close(self):
        self._stop.set()
        self._thread.join(2)
        for s in self.accepted:
            s.close()
        self.sock.close()


@pytest.fixture
def hanging(monkeypatch):
    monkeypatch.setattr(connection, "K8S_CONNECT_TIMEOUT_SECONDS", 0.25)
    monkeypatch.setattr(connection, "K8S_READ_TIMEOUT_SECONDS", 0.25)
    server = _HangingServer()
    yield server
    server.close()


def test_a_call_to_an_unanswering_cluster_makes_one_attempt(hanging):
    """Review: with a 0.25 s timeout a real call made four attempts (urllib3's default retries)."""
    from kubernetes import client as k8s

    core = k8s.CoreV1Api(api_client=_client(hanging.url))
    started = time.monotonic()
    with pytest.raises(Exception):
        core.list_namespaced_pod(namespace="bioaf-notebooks")
    assert time.monotonic() - started < 1.0
    time.sleep(0.2)
    assert len(hanging.accepted) == 1


@pytest.mark.asyncio
async def test_listing_notebook_sessions_does_not_block_scheduled_work(hanging, mode_adapter_factory):
    """The BAL list_sessions call waits off the event loop: a heartbeat keeps its schedule meanwhile."""
    import asyncio

    from kubernetes import client as k8s

    from app.adapters.notebooks.kubernetes import KubernetesNotebookProvider
    from app.settings_contract import ComputeMode

    provider = mode_adapter_factory(KubernetesNotebookProvider, mode=ComputeMode.KUBERNETES)
    api_client = _client(hanging.url)
    provider._get_k8s_core_client = lambda: k8s.CoreV1Api(api_client=api_client)

    gaps = []

    async def heartbeat():
        last = time.monotonic()
        for _ in range(8):
            await asyncio.sleep(0.05)
            now = time.monotonic()
            gaps.append(now - last)
            last = now

    beat = asyncio.create_task(heartbeat())
    await asyncio.sleep(0.06)  # the heartbeat is on its schedule before the call starts
    with pytest.raises(Exception):
        await provider._k8s_list_sessions()
    await beat
    assert max(gaps) < 0.2, gaps
    assert len(hanging.accepted) == 1


_SDK_VERBS = (
    r"^(list|read|create|patch|delete|replace|connect)_\w*namespace|^get_code$|^(create|patch)_cluster_role|^stream$"
)
# Building or refreshing a client can mint a token over the network.
_CLIENT_SINKS = {"get_api_client", "build_out_of_cluster_client", "client_for_loaded_config", "bearer_token"}


def test_no_adapter_blocks_the_event_loop_on_kubernetes_directly_or_through_a_helper():
    """Guard: inside an ``async def`` in the adapters, nothing that reaches the Kubernetes SDK (an API call, a client
    getter, or a sync helper that makes either, transitively) is called directly; it goes through ``k8s_call``.
    Reads source only. Review 5 found the indirect path (``_patch_sa_annotation``) the direct-call guard missed."""
    import ast
    import re
    from pathlib import Path

    import app as app_package

    verbs = re.compile(_SDK_VERBS)
    root = Path(app_package.__file__).resolve().parent / "adapters"
    trees = {path: ast.parse(path.read_text()) for path in sorted(root.rglob("*.py"))}

    def called(node):
        return node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", None)

    sync_calls: dict[str, set] = {}
    for tree in trees.values():
        for fn in ast.walk(tree):
            if isinstance(fn, ast.FunctionDef):
                names = {called(c) for c in ast.walk(fn) if isinstance(c, ast.Call)} - {None}
                sync_calls.setdefault(fn.name, set()).update(names)
    blocking = set(_CLIENT_SINKS)
    grew = True
    while grew:
        grew = False
        for name, calls in sync_calls.items():
            if name not in blocking and (calls & blocking or any(verbs.search(c) for c in calls)):
                blocking.add(name)
                grew = True

    direct = []
    for path, tree in trees.items():
        for fn in ast.walk(tree):
            if not isinstance(fn, ast.AsyncFunctionDef):
                continue
            nested = {
                id(m)
                for n in ast.walk(fn)
                if n is not fn and isinstance(n, (ast.FunctionDef, ast.Lambda, ast.AsyncFunctionDef))
                for m in ast.walk(n)
            }
            for node in ast.walk(fn):
                if id(node) in nested or not isinstance(node, ast.Call):
                    continue
                name = called(node)
                if name and (name in blocking or verbs.search(name)):
                    direct.append(f"{path.relative_to(root.parent.parent)}:{node.lineno} {name}")
    assert "_patch_sa_annotation" in blocking and "_get_k8s_core_client" in blocking  # the guard sees indirect paths
    assert direct == [], "run these through k8s_call: " + ", ".join(direct)


class _NamespaceExists:
    """A CoreV1Api whose namespace read succeeds; everything else goes to the real (hanging) cluster."""

    def __init__(self, real):
        self._real = real

    def read_namespace(self, **kwargs):
        return None

    def __getattr__(self, name):
        return getattr(self._real, name)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("module", "provider_name", "ensure"),
    [
        ("app.adapters.notebooks.kubernetes", "KubernetesNotebookProvider", "ensure_notebook_namespace"),
        ("app.adapters.compute.kubernetes", "KubernetesComputeProvider", "ensure_pipeline_namespace"),
        ("app.adapters.cellxgene.kubernetes", "KubernetesCellxgeneProvider", "ensure_cellxgene_namespace"),
    ],
)
async def test_namespace_setup_patching_the_service_account_does_not_block_scheduled_work(
    hanging, mode_adapter_factory, module, provider_name, ensure
):
    """Review 5: the service-account annotation helper made blocking calls from namespace setup (heartbeat slipped
    0.41 s at a 0.4 s timeout). The namespace exists, so setup goes straight to the annotation patch."""
    import asyncio
    import importlib

    from kubernetes import client as k8s

    from app.adapters.pod_identity.aws import EksIrsaPodIdentityProvider
    from app.settings_contract import ComputeMode

    cls = getattr(importlib.import_module(module), provider_name)
    # The cellxgene provider takes no compute mode.
    provider = (
        cls() if ensure == "ensure_cellxgene_namespace" else mode_adapter_factory(cls, mode=ComputeMode.KUBERNETES)
    )
    provider._pod_identity_provider = EksIrsaPodIdentityProvider()
    core = _NamespaceExists(k8s.CoreV1Api(api_client=_client(hanging.url)))
    provider._get_k8s_core_client = lambda: core
    provider._get_k8s_rbac_client = lambda: object()

    gaps = []

    async def heartbeat():
        last = time.monotonic()
        for _ in range(10):
            await asyncio.sleep(0.05)
            now = time.monotonic()
            gaps.append(now - last)
            last = now

    beat = asyncio.create_task(heartbeat())
    await asyncio.sleep(0.06)
    await getattr(provider, ensure)("bioaf-test", gcp_sa_email="arn:aws:iam::1:role/runner")
    await beat
    assert hanging.accepted, "the annotation read reached the cluster"
    assert max(gaps) < 0.2, gaps


@pytest.mark.asyncio
async def test_syncing_session_storage_to_a_silent_cluster_neither_blocks_nor_waits_for_the_peer(
    hanging, mode_adapter_factory, monkeypatch
):
    """Review 6: the exec stream (a websocket, outside the HTTP timeout) ran on the event loop and ended only when
    the peer closed. Now it runs off the loop with a connection deadline and an execution deadline."""
    import asyncio

    from kubernetes import client as k8s

    from app.adapters.notebooks.kubernetes import KubernetesNotebookProvider
    from app.settings_contract import ComputeMode

    monkeypatch.setattr(connection, "K8S_EXEC_CONNECT_TIMEOUT_SECONDS", 0.25)
    provider = mode_adapter_factory(KubernetesNotebookProvider, mode=ComputeMode.KUBERNETES)
    api_client = _client(hanging.url)
    core = k8s.CoreV1Api(api_client=api_client)
    provider._get_k8s_core_client = lambda: core
    # The session's recorded identity and an owned Pod (a command needs both); only the exec meets the silent peer.
    from app.adapters.notebooks import lifecycle
    from app.adapters.notebooks.kubernetes import notebook_workload
    from tests.support.notebook_identity import INSTANCE, recorded

    provider._client_on = AsyncMock(return_value=(core, INSTANCE))
    monkeypatch.setattr(lifecycle, "pod_ownership", lambda *a, **k: "owned")
    workload = recorded(notebook_workload(7, 7, "jupyter", pod_name="nb-7")).model_copy(
        update={"cluster_instance": INSTANCE}
    )
    storage = MagicMock()
    storage.sync_out_command.return_value = ["true"]

    gaps = []

    async def heartbeat():
        last = time.monotonic()
        for _ in range(10):
            await asyncio.sleep(0.05)
            now = time.monotonic()
            gaps.append(now - last)
            last = now

    beat = asyncio.create_task(heartbeat())
    await asyncio.sleep(0.06)
    started = time.monotonic()
    with patch("app.adapters.registry.get_storage_adapter", return_value=storage), pytest.raises(Exception):
        await provider.sync_session_storage("7", pod_name="nb-7", gcs_prefix="gs://b/p", workload=workload)
    elapsed = time.monotonic() - started
    await beat
    assert hanging.accepted, "the exec reached the cluster"
    assert max(gaps) < 0.2, gaps
    assert elapsed < 2.0, elapsed  # the connection deadline, not the peer, ended it


@pytest.mark.asyncio
async def test_an_exec_always_has_an_execution_deadline():
    """``k8s_exec`` cannot be called without one, and passes it to the stream as its run deadline."""
    import inspect

    assert inspect.signature(connection.k8s_exec).parameters["timeout"].default is inspect.Parameter.empty
    seen = {}

    def fake_stream(fn, *args, **kwargs):
        seen.update(kwargs)
        return "ok"

    with patch("kubernetes.stream.stream", fake_stream):
        assert await connection.k8s_exec(object(), timeout=42, name="p", command=["true"]) == "ok"
    assert seen["_request_timeout"] == 42


@pytest.mark.asyncio
async def test_concurrent_execs_never_touch_the_shared_client():
    """Review 7: ``stream`` swaps its API client's ``request`` for the websocket call while it runs. On the shared
    client, an ordinary request made during an exec went out as a websocket, and two overlapping execs left it
    swapped for good. Each exec now gets its own client (same configuration, CA and auth header)."""
    import asyncio
    import functools
    import threading

    from kubernetes import client as k8s
    from kubernetes.stream import stream as real_stream

    shared = k8s.CoreV1Api(api_client=_client())
    entered = []
    release = threading.Event()

    def fake_websocket_call(configuration, method, url, **kwargs):
        entered.append((configuration, kwargs.get("headers") or {}))
        release.wait(5)
        from kubernetes.stream.ws_client import WSResponse

        return WSResponse("ok")

    # The SDK's own swap logic (_websocket_request), with the websocket I/O replaced.
    fake_stream = functools.partial(real_stream.func, fake_websocket_call, None)

    def run_exec():
        return connection.k8s_exec(
            shared.connect_get_namespaced_pod_exec,
            timeout=5,
            name="nb-1",
            namespace="bioaf-notebooks",
            command=["true"],
            stderr=True,
            stdin=False,
            stdout=True,
            tty=False,
        )

    with patch("kubernetes.stream.stream", fake_stream):
        first, second = asyncio.create_task(run_exec()), asyncio.create_task(run_exec())
        for _ in range(100):
            if len(entered) == 2:
                break
            await asyncio.sleep(0.02)
        assert len(entered) == 2
        # Both execs are mid-flight: the shared client still makes ordinary HTTP requests.
        assert "request" not in vars(shared.api_client)
        http = []

        def http_request(method, url, **kw):
            http.append(url)
            response = MagicMock(status=200, data=b'{"kind": "PodList", "apiVersion": "v1", "items": []}', reason="OK")
            response.getheaders.return_value = {}
            return response

        with patch.object(shared.api_client.rest_client.pool_manager, "request", side_effect=http_request):
            pods = await connection.k8s_call(shared.list_namespaced_pod, namespace="bioaf-notebooks")
        assert pods.items == [] and len(http) == 1 and "/pods" in http[0]
        assert len(entered) == 2  # the list was not sent as a websocket
        release.set()
        await asyncio.gather(first, second)

    assert "request" not in vars(shared.api_client)
    for configuration, headers in entered:
        assert configuration is shared.api_client.configuration  # same host and CA verification
        auth = next(v for k, v in headers.items() if k.lower() == "authorization")
        assert auth == "Bearer tok"
