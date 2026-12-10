"""A Kubernetes API server stand-in for the cluster transport fixtures (dec-sec step 04c).

Runs in the backend serving image (starlette + uvicorn are there): ``python cluster_apiserver.py hybrid|classical``.
TLS on 8443 with /w/srv.crt and /w/srv.key; ``classical`` limits key exchange to secp256r1, ``hybrid`` keeps the
OpenSSL default (X25519MLKEM768 first). Serves ``/version/``, a pod exec WebSocket (``v4.channel.k8s.io``) and the
pod proxy (HTTP and WebSocket echo), all requiring ``Authorization: Bearer`` with the token in /w/token.
"""

import asyncio
import json
import sys

import uvicorn
from starlette.applications import Starlette
from starlette.responses import JSONResponse, PlainTextResponse
from starlette.routing import Route, WebSocketRoute

TOKEN = open("/w/token").read().strip()
VERSION = {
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


def ok(headers):
    return headers.get("authorization") == f"Bearer {TOKEN}"


async def version(request):
    return JSONResponse(VERSION) if ok(request.headers) else JSONResponse({"code": 401}, status_code=401)


async def proxy_http(request):
    return PlainTextResponse("ide") if ok(request.headers) else PlainTextResponse("no", status_code=401)


async def exec_ws(ws):
    if not ok(ws.headers):
        await ws.close(code=1008)
        return
    await ws.accept(subprotocol="v4.channel.k8s.io")
    await ws.send_bytes(b"\x01")
    await ws.send_bytes(b"\x03" + json.dumps({"metadata": {}, "status": "Success"}).encode())
    await ws.close()


async def proxy_ws(ws):
    if not ok(ws.headers):
        await ws.close(code=1008)
        return
    await ws.accept()
    await ws.send_text(await ws.receive_text())
    await ws.close()


BASE = "/api/v1/namespaces/{ns}/pods/{pod}"
app = Starlette(
    routes=[
        Route("/version/", version),
        Route(BASE + ":{port:int}/proxy/{rest:path}", proxy_http),
        WebSocketRoute(BASE + "/exec", exec_ws),
        WebSocketRoute(BASE + ":{port:int}/proxy/{rest:path}", proxy_ws),
    ]
)

config = uvicorn.Config(
    app,
    host="0.0.0.0",
    port=8443,
    ssl_certfile="/w/srv.crt",
    ssl_keyfile="/w/srv.key",
    log_level="warning",
    lifespan="off",
    timeout_graceful_shutdown=1,
)
config.load()
if sys.argv[1] == "classical":
    config.ssl.set_ecdh_curve("prime256v1")
asyncio.run(uvicorn.Server(config).serve())
