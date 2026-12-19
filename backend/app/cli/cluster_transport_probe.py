"""Drive the backend's and notebook gateway's own Kubernetes clients once: ``python -m app.cli.cluster_transport_probe``
(dec-sec step 04c).

Run inside the serving image, where the Python, OpenSSL and client libraries that reach the API server are loaded.
Each transport is built through the product's own constructors, so a passive observer
(``scripts/security/crypto_diagnostics.py --observe-container``) watching this process's connections sees what that
client negotiates:

- ``rest``: one ``GET /version`` with the backend's Kubernetes REST client (``connection.api_client_for``: urllib3,
  one bounded attempt, cluster CA).
- ``exec``: one pod exec running ``true`` in the ``notebook`` container (``--container`` to change it) through
  ``connection.k8s_exec`` (websocket-client, isolated exec client).
- ``gateway-http``: one ``GET`` of the pod proxy root through ``KubernetesPodProxyTransport`` and the gateway's
  upstream HTTP client (httpx).
- ``gateway-ws``: one WebSocket message through the same transport and the gateway's upstream WebSocket (websockets).

Fixture mode, against a designated API server:
``rest|exec|gateway-http|gateway-ws|all --api-server https://HOST:PORT --ca-file PEM [--token-file FILE]
[--namespace NS --pod NAME --container NAME --session-type jupyter|rstudio] [--timeout S]``

Installation mode, in the backend container, with the Installation's own cluster client (endpoint, CA and token
from platform configuration, as the backend builds it):
``rest|exec|all --installation [--organization-id N --session-id M] [--timeout S]``. ``exec`` runs ``true`` in
that organization's running notebook session's pod (looked up within the organization, pod from the adapter's own
``resolve_workload``). Gateway transports are not offered here: observe the notebook-gateway container while a
scientist opens the session instead, which is the real request.

Python 3.12's ``ssl`` cannot report the negotiated group, so this reports outcomes only: ``ok``, ``tls_failed``,
``unauthorized``, ``unreachable``, ``timeout`` or ``protocol_error``. No token, header, body or address other than the
designated target appears. Exit status: 0 every transport ok; 1 one or more did not; 2 usage.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import errno
import json
import os
import re
import socket
import ssl
import sys
import time
from typing import NoReturn
from urllib.parse import urlsplit

# A bioAF notebook pod has two containers; the API server refuses an exec that names none.
from app.adapters.kubernetes.exec_access import NOTEBOOK_CONTAINER
from app.cli.bounded import EXIT_GRACE, hard_exit, run_bounded

SCHEMA = "bioaf-cluster-transport/1"
TRANSPORTS = ("rest", "exec", "gateway-http", "gateway-ws")
DEFAULT_TIMEOUT = 20.0
SESSION_PORTS = {"jupyter": 8888, "rstudio": 8787}
_UNREACHABLE = {errno.ECONNREFUSED, errno.EHOSTUNREACH, errno.ENETUNREACH}
_NAME = re.compile(r"^[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?$")
_HOST = re.compile(r"^(?:[A-Za-z0-9](?:[A-Za-z0-9.-]{0,252})|\[[0-9A-Fa-f:]{2,45}\])$")


class _Provider:
    """What ``KubernetesPodProxyTransport`` asks of the notebook adapter: the client for the verified
    destination. The probe's destination is the operator's designated Pod, through the designated client."""

    def __init__(self, api_client):
        self._api_client = api_client

    async def proxy_client(self, workload):
        return self._api_client


def _chain(exc: BaseException) -> list:
    seen, todo = [], [exc]
    while todo and len(seen) < 16:
        item = todo.pop(0)
        if item is None or any(item is s for s in seen):
            continue
        seen.append(item)
        nested = [item.__cause__, item.__context__, getattr(item, "reason", None), *getattr(item, "args", ())]
        todo += [n for n in nested if isinstance(n, BaseException)]
    return seen


def _status_of(item: BaseException) -> int | None:
    for attr in ("status", "status_code"):
        value = getattr(item, attr, None)
        if isinstance(value, int) and value:
            return value
    response = getattr(item, "response", None)
    value = getattr(response, "status_code", None)
    if isinstance(value, int):
        return value
    match = re.search(r"Handshake status (\d{3})", str(item))
    return int(match.group(1)) if match else None


def classify(exc: BaseException) -> str:
    """The sanitized outcome for an exception from any of the four clients."""
    import httpx

    chain = _chain(exc)
    if any(isinstance(i, ssl.SSLError) for i in chain):
        return "tls_failed"
    if any(_status_of(i) in (401, 403) for i in chain):
        return "unauthorized"
    names = {type(i).__name__ for i in chain}
    if any(isinstance(i, (TimeoutError, socket.timeout, asyncio.TimeoutError, httpx.TimeoutException)) for i in chain):
        return "timeout"
    if names & {"ReadTimeoutError", "ConnectTimeoutError", "WebSocketTimeoutException"}:
        return "timeout"
    if any(isinstance(i, (ConnectionRefusedError, socket.gaierror)) for i in chain):
        return "unreachable"
    # asyncio reports every address it tried in one OSError ("Multiple exceptions: ... Connect call failed").
    if any(isinstance(i, OSError) and (i.errno in _UNREACHABLE or "Connect call failed" in str(i)) for i in chain):
        return "unreachable"
    if names & {"NewConnectionError", "NameResolutionError", "ConnectError"}:
        return "unreachable"
    return "protocol_error"


async def _rest(api_client, timeout: float) -> None:
    from app.adapters.kubernetes.connection import probe_version

    await probe_version(api_client, timeout)


async def _exec(api_client, namespace: str, pod: str, container: str, timeout: float) -> None:
    from app.adapters.kubernetes.connection import probe_exec

    await probe_exec(api_client, namespace, pod, container, timeout)


async def _upstream(api_client, namespace: str, pod: str, session_type: str):
    from app.notebook_gateway.transport import KubernetesPodProxyTransport
    from app.services.notebook_access_grant import AccessGrant

    from app.notebook_gateway.access import SessionAccess

    from app.adapters.notebooks.kubernetes import notebook_workload

    grant = AccessGrant(user_id=0, organization_id=0, session_id=0, pod_uid="probe", pod_name=pod, namespace=namespace)
    # The designated target stands in for a verified destination (the probe checks transport, not identity).
    workload = notebook_workload(0, 0, session_type, namespace=namespace, pod_name=pod).model_copy(
        update={"cluster_instance": "probe", "pod_uid": "probe"}
    )
    access = SessionAccess(
        session_type=session_type, ide_secret=None, cluster_instance="probe", pod_uid="probe", workload=workload
    )
    return await KubernetesPodProxyTransport(lambda: _Provider(api_client)).upstream(grant, session_type, access=access)


async def _gateway_http(api_client, namespace: str, pod: str, session_type: str) -> None:
    import httpx

    from app.notebook_gateway.transport import upstream_http_client

    upstream = await _upstream(api_client, namespace, pod, session_type)
    async with upstream_http_client(upstream) as http:
        reply = await http.get(upstream.http_base + "/", headers=upstream.headers)
    if reply.status_code >= 400:
        raise httpx.HTTPStatusError("upstream status", request=reply.request, response=reply)


async def _gateway_ws(api_client, namespace: str, pod: str, session_type: str) -> None:
    from app.notebook_gateway.transport import connect_upstream_websocket

    upstream = await _upstream(api_client, namespace, pod, session_type)
    remote = await connect_upstream_websocket(upstream, upstream.ws_base + "/", dict(upstream.headers), None)
    try:
        await remote.send("bioaf-probe")
        await remote.recv()
    finally:
        await remote.close()


async def run_transport(
    transport: str,
    *,
    api_server: str = "",
    ca_pem: bytes = b"",
    token: str | None = None,
    api_client=None,
    namespace: str = "default",
    pod: str = "",
    container: str = NOTEBOOK_CONTAINER,
    port: int | None = None,
    session_type: str | None = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> dict:
    """One transport, once, within ``timeout`` seconds. Never raises: the result says what happened."""
    from app.adapters.kubernetes.connection import api_client_for

    owned = api_client is None
    parts = urlsplit(api_server if owned else api_client.configuration.host)
    if session_type is None:
        session_type = next((k for k, v in SESSION_PORTS.items() if v == port), "jupyter")
    result = {
        "transport": transport,
        "target": parts.netloc,
        "library": ssl.OPENSSL_VERSION,
        "outcome": "protocol_error",
        "elapsed_ms": 0,
    }
    started = time.monotonic()
    authorization = f"Bearer {token}" if token is not None else None
    try:
        if owned:
            api_client = api_client_for(api_server, ca_pem, "authorization", authorization)
        if transport == "rest":
            work = _rest(api_client, timeout)
        elif transport == "exec":
            work = _exec(api_client, namespace, pod, container, timeout)
        elif transport == "gateway-http":
            work = _gateway_http(api_client, namespace, pod, session_type)
        else:
            work = _gateway_ws(api_client, namespace, pod, session_type)
        await asyncio.wait_for(work, timeout)
        result["outcome"] = "ok"
    except BaseException as exc:  # noqa: BLE001  every failure becomes a sanitized outcome
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            raise
        result["outcome"] = classify(exc)
    finally:
        if owned and api_client is not None:
            # Release the pooled connection and the CA temp file now: one probe, one connection.
            api_client.rest_client.pool_manager.clear()
            api_client.close()
            with contextlib.suppress(OSError):
                os.unlink(api_client.configuration.ssl_ca_cert)
    result["elapsed_ms"] = int((time.monotonic() - started) * 1000)
    return result


INSTALLATION_TRANSPORTS = ("rest", "exec")


async def _session_pod(factory, adapter, organization_id: int, session_id: int):
    """(namespace, pod) of the organization's running notebook session, or the outcome that stops the probe."""
    from sqlalchemy import select

    from app.models.notebook_session import ComputeSession
    from app.services.notebook_access_grant import OPENABLE_STATES, OPENABLE_TYPES

    async with factory() as session:
        nb = (
            await session.execute(
                select(ComputeSession).where(
                    ComputeSession.id == session_id, ComputeSession.organization_id == organization_id
                )
            )
        ).scalar_one_or_none()
    if nb is None:
        return None, "session_not_found"
    if nb.session_type not in OPENABLE_TYPES or nb.status not in OPENABLE_STATES:
        return None, "session_not_running"
    workload, _why = adapter.resolve_workload(nb)
    if workload is None:
        return None, "session_not_running"
    return (workload.namespace, workload.pod_name), None


async def run_installation(
    transports,
    *,
    organization_id: int | None = None,
    session_id: int | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    factory=None,
    adapter=None,
) -> list[dict]:
    """REST and/or exec with the Installation's own cluster client (as the backend builds it from platform
    configuration). Exec targets the organization's running notebook session. Never raises."""
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

    from app.config import settings

    engine = None
    if factory is None:
        engine = create_async_engine(settings.database_url)
        factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    results: list[dict] = []
    try:
        if adapter is None:
            from app.adapters.registry import get_notebook_adapter, initialize_adapters

            async with factory() as session:
                await asyncio.wait_for(initialize_adapters(session, session_factory=factory), timeout)
            adapter = get_notebook_adapter()
        api_client = await asyncio.wait_for(adapter._get_api_client_async(), timeout)
        for transport in transports:
            pod = None
            if transport == "exec":
                pod, stopped = await asyncio.wait_for(
                    _session_pod(factory, adapter, organization_id, session_id), timeout
                )
                if pod is None:
                    results.append({"transport": transport, "outcome": stopped, "library": ssl.OPENSSL_VERSION})
                    continue
            results.append(
                await run_transport(
                    transport,
                    api_client=api_client,
                    namespace=pod[0] if pod else "default",
                    pod=pod[1] if pod else "",
                    timeout=timeout,
                )
            )
    except BaseException as exc:  # noqa: BLE001
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            raise
        results.append({"transport": "installation", "outcome": classify(exc), "library": ssl.OPENSSL_VERSION})
    finally:
        if engine is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(engine.dispose(), 2)
    return results


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:  # never echo the offending argument
        raise SystemExit(2)


def _parser() -> argparse.ArgumentParser:
    parser = _Parser(prog="cluster_transport_probe", add_help=True)
    parser.add_argument("transport", choices=TRANSPORTS + ("all",))
    parser.add_argument("--installation", action="store_true")
    parser.add_argument("--organization-id", type=int)
    parser.add_argument("--session-id", type=int)
    parser.add_argument("--api-server")
    parser.add_argument("--ca-file")
    parser.add_argument("--token-file")
    parser.add_argument("--namespace", default="default")
    parser.add_argument("--pod", default="")
    parser.add_argument("--container", default=NOTEBOOK_CONTAINER)
    parser.add_argument("--session-type", choices=tuple(SESSION_PORTS), default="jupyter")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT)
    return parser


def _read(path: str, limit: int = 1024 * 1024) -> bytes:
    with open(path, "rb") as handle:
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise ValueError("too large")
    return data


def _valid(args) -> bool:
    if not 0.5 <= args.timeout <= 120:
        return False
    if args.installation:
        if args.api_server or args.ca_file or args.token_file:
            return False
        wanted = INSTALLATION_TRANSPORTS if args.transport == "all" else (args.transport,)
        if any(t not in INSTALLATION_TRANSPORTS for t in wanted):
            return False
        if "exec" in wanted and (args.organization_id is None or args.session_id is None):
            return False
        return True
    if args.organization_id is not None or args.session_id is not None or not (args.api_server and args.ca_file):
        return False
    parts = urlsplit(args.api_server)
    if parts.scheme != "https" or parts.username or parts.password or parts.path not in ("", "/") or parts.query:
        return False
    host = parts.netloc.rsplit(":", 1)[0] if not parts.netloc.endswith("]") else parts.netloc
    if not _HOST.match(host):
        return False
    if args.transport != "rest" and not (
        _NAME.match(args.namespace) and _NAME.match(args.pod) and _NAME.match(args.container)
    ):
        return False
    return True


def main(argv: list[str] | None = None) -> int:
    try:
        args = _parser().parse_args(argv)
    except SystemExit as exc:
        if exc.code not in (0, None):
            print("cluster_transport_probe: invalid arguments; see --help", file=sys.stderr)
            return 2
        return 0
    if not _valid(args):
        print("cluster_transport_probe: invalid arguments; see --help", file=sys.stderr)
        return 2
    if args.installation:
        wanted = INSTALLATION_TRANSPORTS if args.transport == "all" else (args.transport,)
        # Adapter setup and the API client each get one timeout; each transport its session lookup and its call.
        bound = args.timeout * (2 + 2 * len(wanted)) + EXIT_GRACE

        def make_installation():
            return run_installation(
                wanted, organization_id=args.organization_id, session_id=args.session_id, timeout=args.timeout
            )

        fallback = [{"transport": t, "outcome": "timeout", "library": ssl.OPENSSL_VERSION} for t in wanted]
        return _report([(make_installation, bound, fallback)])
    try:
        ca_pem = _read(args.ca_file)
        token = _read(args.token_file, 64 * 1024).decode().strip() if args.token_file else None
    except (OSError, ValueError, UnicodeDecodeError):
        print("cluster_transport_probe: unreadable --ca-file or --token-file", file=sys.stderr)
        return 2
    transports = TRANSPORTS if args.transport == "all" else (args.transport,)

    api_server = args.api_server.rstrip("/")

    def make_transport(transport: str):
        async def one() -> list[dict]:
            return [
                await run_transport(
                    transport,
                    api_server=api_server,
                    ca_pem=ca_pem,
                    token=token,
                    namespace=args.namespace,
                    pod=args.pod,
                    container=args.container,
                    session_type=args.session_type,
                    timeout=args.timeout,
                )
            ]

        return one

    # Each transport is bounded on its own: one stuck SDK call times out that transport, not the ones after it.
    return _report(
        [(make_transport(t), args.timeout + EXIT_GRACE, [_timed_out(t, api_server, args.timeout)]) for t in transports]
    )


def _timed_out(transport: str, api_server: str, timeout: float) -> dict:
    return {
        "transport": transport,
        "target": urlsplit(api_server).netloc,
        "library": ssl.OPENSSL_VERSION,
        "outcome": "timeout",
        "elapsed_ms": int(timeout * 1000),
    }


def _report(jobs) -> int:
    """Run each (make, bound, results if it times out) job within its bound, print one document, and end the process
    without waiting for an SDK call that outlived its timeout (it cannot be cancelled; normal exit would wait)."""
    results: list[dict] = []
    left_running = False
    try:
        for make, bound, fallback in jobs:
            done, stuck = run_bounded(make, bound, "cluster-probe")
            results.extend(done if done is not None else fallback)
            left_running = left_running or stuck
    except KeyboardInterrupt:
        print("cluster_transport_probe: interrupted", file=sys.stderr)
        hard_exit(130)
    print(json.dumps({"schema": SCHEMA, "results": results}, sort_keys=True))
    status = 0 if all(r["outcome"] == "ok" for r in results) else 1
    if left_running:
        hard_exit(status)
    return status


if __name__ == "__main__":
    sys.exit(main())
