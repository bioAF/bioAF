"""Raw Service reads against the Kubernetes API verify the API server before sending the bearer token.

The notebook and cellxgene adapters read a Service with httpx (the SDK returns a stale ``ingress``). They used to
fall back to ``verify=False`` when the client had no CA file. A real local HTTPS server stands in for the API
server and records every request it receives, so the tests assert what reached it.
"""

from __future__ import annotations

import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from app.adapters.kubernetes.connection import api_client_for, service_get
from app.adapters.notebooks.kubernetes import KubernetesNotebookProvider
from app.settings_contract import ComputeMode
from tests.support import tls_certs

SEEN: list[dict] = []


async def _service(request: Request):
    SEEN.append({"path": request.url.path, "authorization": request.headers.get("authorization")})
    return JSONResponse({"kind": "Service", "status": {"loadBalancer": {"ingress": [{"ip": "203.0.113.9"}]}}})


@pytest.fixture(autouse=True)
def _reset():
    SEEN.clear()


def _client(port: int, ca: bytes | None):
    api = api_client_for(f"https://localhost:{port}", ca or b"", "authorization", "Bearer svc-token")
    if ca is None:
        api.configuration.ssl_ca_cert = None
    return api


async def _serve(certs):
    import asyncio
    import socket

    import uvicorn

    app = Starlette(routes=[Route("/api/v1/namespaces/{ns}/services/{name}", _service)])
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            log_level="error",
            ssl_certfile=str(certs.cert),
            ssl_keyfile=str(certs.key),
            lifespan="off",
            timeout_graceful_shutdown=1,
        )
    )
    task = asyncio.create_task(server.serve(sockets=[sock]))
    while not server.started:
        await asyncio.sleep(0.02)
    return server, task, sock.getsockname()[1]


@pytest.fixture
def certs(tmp_path):
    return tls_certs.issue(tmp_path, ["localhost"])


@pytest.mark.asyncio
async def test_a_service_read_with_the_cluster_ca_returns_the_document(certs):
    import asyncio

    server, task, port = await _serve(certs)
    try:
        resp = await asyncio.to_thread(service_get, _client(port, certs.ca.read_bytes()), "ns", "svc")
    finally:
        server.should_exit = True
        await task
    assert resp.status_code == 200
    assert SEEN == [{"path": "/api/v1/namespaces/ns/services/svc", "authorization": "Bearer svc-token"}]


@pytest.mark.asyncio
async def test_without_a_cluster_ca_an_untrusted_api_server_gets_no_token(certs):
    import asyncio

    import httpx

    server, task, port = await _serve(certs)
    try:
        with pytest.raises(httpx.ConnectError):
            await asyncio.to_thread(service_get, _client(port, None), "ns", "svc")
    finally:
        server.should_exit = True
        await task
    assert SEEN == []


@pytest.mark.asyncio
async def test_the_notebook_adapter_read_sends_no_token_to_an_unverified_api_server(certs, monkeypatch):
    import asyncio

    server, task, port = await _serve(certs)
    provider = KubernetesNotebookProvider(mode=ComputeMode.KUBERNETES)
    monkeypatch.setattr(provider, "_get_api_client", lambda: _client(port, None))
    try:
        result = await asyncio.to_thread(provider._service_document, "svc", "ns")
    finally:
        server.should_exit = True
        await task
    assert result == (None, None)
    assert SEEN == []


@pytest.mark.asyncio
async def test_the_notebook_adapter_read_still_works_with_the_cluster_ca(certs, monkeypatch):
    import asyncio

    server, task, port = await _serve(certs)
    provider = KubernetesNotebookProvider(mode=ComputeMode.KUBERNETES)
    monkeypatch.setattr(provider, "_get_api_client", lambda: _client(port, certs.ca.read_bytes()))
    try:
        status, doc = await asyncio.to_thread(provider._service_document, "svc", "ns")
    finally:
        server.should_exit = True
        await task
    assert status == 200
    assert doc is not None and doc["kind"] == "Service"
