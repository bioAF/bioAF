"""``python -m app.cli.cluster_transport_probe`` (dec-sec step 04c): the backend's and gateway's own Kubernetes clients,
driven once each against a designated API server.

A real local HTTPS server stands in for the API server: ``/version``, a pod exec WebSocket speaking the
``v4.channel.k8s.io`` protocol, and the pod proxy (HTTP and WebSocket). It checks the bearer token on every route.
The probe must build its clients through the product's own constructors (``connection.api_client_for``,
``KubernetesPodProxyTransport`` and the gateway's upstream connect functions) and report only sanitized outcomes.
The negotiated group is not visible to Python 3.12; the passive observer measures it (tests/shell).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import socket
import subprocess
import sys
from pathlib import Path

import pytest
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse
from starlette.routing import Route, WebSocketRoute
from starlette.websockets import WebSocket

from app.cli import cluster_transport_probe as probe
from tests.support import tls_certs

BACKEND = Path(__file__).resolve().parents[1]

TOKEN = "probe-token-value"
NS, POD, PORT = "bioaf-notebooks", "bioaf-notebook-7", 8888
TRANSPORTS = ["rest", "exec", "gateway-http", "gateway-ws"]


def _authorized(headers) -> bool:
    return headers.get("authorization") == f"Bearer {TOKEN}"


async def _version(request: Request):
    if not _authorized(request.headers):
        return JSONResponse({"kind": "Status", "code": 401}, status_code=401)
    return JSONResponse(
        {
            "major": "1",
            "minor": "35",
            "gitVersion": "v1.35.0",
            "gitCommit": "0" * 40,
            "gitTreeState": "clean",
            "buildDate": "2026-12-01T00:00:00Z",
            "goVersion": "go1.25.5",
            "compiler": "gc",
            "platform": "linux/amd64",
        }
    )


async def _exec(ws: WebSocket):
    if not _authorized(ws.headers):
        await ws.close(code=1008)
        return
    # A bioAF notebook pod has two containers, so the API server refuses an exec that names none (400 Bad Request).
    if ws.query_params.get("container") != "notebook":
        await ws.send_denial_response(PlainTextResponse("a container name must be specified", status_code=400))
        return
    await ws.accept(subprotocol="v4.channel.k8s.io")
    await ws.send_bytes(b"\x01")
    await ws.send_bytes(b"\x03" + json.dumps({"metadata": {}, "status": "Success"}).encode())
    await ws.close()


async def _proxy_http(request: Request):
    if not _authorized(request.headers):
        return PlainTextResponse("no", status_code=401)
    return PlainTextResponse("ide ok")


async def _proxy_ws(ws: WebSocket):
    if not _authorized(ws.headers):
        await ws.close(code=1008)
        return
    await ws.accept()
    message = await ws.receive_text()
    await ws.send_text(message)
    await ws.close()


def _app() -> Starlette:
    base = f"/api/v1/namespaces/{NS}/pods"
    return Starlette(
        routes=[
            Route("/version/", _version),
            Route(base + f"/{POD}:{PORT}/proxy/{{rest:path}}", _proxy_http),
            WebSocketRoute(base + f"/{POD}/exec", _exec),
            WebSocketRoute(base + f"/{POD}:{PORT}/proxy/{{rest:path}}", _proxy_ws),
        ]
    )


@contextlib.asynccontextmanager
async def _api_server(certs: tls_certs.IssuedCert):
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    config = uvicorn.Config(
        _app(),
        log_level="error",
        ssl_certfile=str(certs.cert),
        ssl_keyfile=str(certs.key),
        lifespan="off",
        # websocket-client leaves the exec socket for the server to drop; do not wait for it.
        timeout_graceful_shutdown=1,
    )
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve(sockets=[sock]))
    while not server.started:
        await asyncio.sleep(0.02)
    try:
        yield port
    finally:
        server.should_exit = True
        await task


@pytest.fixture
def certs(tmp_path):
    return tls_certs.issue(tmp_path, ["localhost"])


async def _run(transport: str, port: int, ca: bytes, token: str | None = TOKEN, host: str = "localhost") -> dict:
    return await probe.run_transport(
        transport,
        api_server=f"https://{host}:{port}",
        ca_pem=ca,
        token=token,
        namespace=NS,
        pod=POD,
        port=PORT,
        timeout=10,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", TRANSPORTS)
async def test_each_transport_reaches_the_api_server_with_its_own_client(transport, certs):
    async with _api_server(certs) as port:
        result = await _run(transport, port, certs.ca.read_bytes())
    assert result["outcome"] == "ok", result
    assert result["transport"] == transport
    assert result["target"] == f"localhost:{port}"
    assert result["library"].startswith("OpenSSL")


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", TRANSPORTS)
async def test_a_certificate_from_another_authority_is_refused(transport, certs, tmp_path):
    other = tls_certs.issue(tmp_path / "other", ["localhost"])
    async with _api_server(certs) as port:
        result = await _run(transport, port, other.ca.read_bytes())
    assert result["outcome"] == "tls_failed", result


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", TRANSPORTS)
async def test_a_certificate_for_another_name_is_refused(transport, tmp_path):
    wrong = tls_certs.issue(tmp_path, ["api.other.example"])
    async with _api_server(wrong) as port:
        result = await _run(transport, port, wrong.ca.read_bytes())
    assert result["outcome"] == "tls_failed", result


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", TRANSPORTS)
async def test_a_wrong_token_is_unauthorized_not_ok(transport, certs):
    async with _api_server(certs) as port:
        result = await _run(transport, port, certs.ca.read_bytes(), token="not-the-token")
    assert result["outcome"] == "unauthorized", result


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", TRANSPORTS)
async def test_nothing_listening_is_unreachable(transport, certs):
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    result = await _run(transport, port, certs.ca.read_bytes())
    assert result["outcome"] == "unreachable", result


@pytest.mark.asyncio
async def test_a_silent_listener_times_out_within_the_bound(certs):
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen(1)
    port = sock.getsockname()[1]
    try:
        result = await probe.run_transport(
            "rest",
            api_server=f"https://localhost:{port}",
            ca_pem=certs.ca.read_bytes(),
            token=TOKEN,
            namespace=NS,
            pod=POD,
            port=PORT,
            timeout=1,
        )
    finally:
        sock.close()
    assert result["outcome"] == "timeout", result
    assert result["elapsed_ms"] < 5000


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", TRANSPORTS)
async def test_the_report_carries_no_token_or_response_body(transport, certs):
    async with _api_server(certs) as port:
        result = await _run(transport, port, certs.ca.read_bytes())
    text = json.dumps(result)
    assert TOKEN not in text
    assert "ide ok" not in text and "v1.35.0" not in text


def test_the_command_line_reads_the_token_and_ca_from_files_and_prints_one_document(certs, tmp_path):
    # A child process: the command may end its process with os._exit, which must never end the test run.
    token_file = tmp_path / "token"
    token_file.write_text(TOKEN)

    async def scenario():
        async with _api_server(certs) as port:
            return await asyncio.to_thread(
                subprocess.run,
                [
                    sys.executable,
                    "-m",
                    "app.cli.cluster_transport_probe",
                    "rest",
                    "--api-server",
                    f"https://localhost:{port}",
                    "--ca-file",
                    str(certs.ca),
                    "--token-file",
                    str(token_file),
                ],
                cwd=BACKEND,
                env={**os.environ, "PYTHONPATH": str(BACKEND)},
                capture_output=True,
                text=True,
                timeout=60,
            )

    proc = asyncio.run(scenario())
    document = json.loads(proc.stdout)
    assert proc.returncode == 0, proc.stderr
    assert document["schema"] == probe.SCHEMA
    assert document["results"][0]["outcome"] == "ok"
    assert TOKEN not in proc.stdout + proc.stderr


@pytest.mark.parametrize(
    "argv",
    [
        ["rest"],
        ["rest", "--api-server", "http://localhost:1", "--ca-file", "/dev/null"],
        ["rest", "--api-server", "https://user:pw@localhost:1", "--ca-file", "/dev/null"],
        ["sideways", "--api-server", "https://localhost:1", "--ca-file", "/dev/null"],
        ["exec", "--api-server", "https://localhost:1", "--ca-file", "/dev/null", "--pod", "bad pod"],
    ],
)
def test_invalid_invocations_exit_2_without_echoing_input(argv, capsys):
    assert probe.main(argv) == 2
    captured = capsys.readouterr()
    assert "pw@" not in captured.out + captured.err
