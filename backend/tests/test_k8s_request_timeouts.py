"""Every Kubernetes API call made through the shared connection is bounded.

The kubernetes client sends ``timeout=None`` to urllib3 when a call passes no ``_request_timeout`` (no bound at all),
and silently drops a float ``_request_timeout``. Live (AWS, 2026-12-10): with the cluster endpoint unreachable, one
such call blocked the backend's event loop for about 12 minutes.
"""

import socket
import threading
import time
from unittest.mock import MagicMock, patch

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


def test_no_adapter_calls_the_kubernetes_sdk_directly_from_async_code():
    """Guard: inside an ``async def`` in the adapters, every Kubernetes API call goes through ``k8s_call`` (or
    another thread), so no call can hold the event loop. Reads source only."""
    import ast
    import re
    from pathlib import Path

    import app as app_package

    verbs = re.compile(
        r"^(list|read|create|patch|delete|replace|connect)_\w*namespace|^get_code$|^(create|patch)_cluster_role"
    )
    root = Path(app_package.__file__).resolve().parent / "adapters"
    direct = []
    for path in sorted(root.rglob("*.py")):
        tree = ast.parse(path.read_text())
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
                if id(node) in nested or not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                    continue
                if verbs.search(node.func.attr):
                    direct.append(f"{path.relative_to(root.parent.parent)}:{node.lineno} {node.func.attr}")
    assert direct == [], "run these through k8s_call: " + ", ".join(direct)
