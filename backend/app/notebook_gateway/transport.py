"""How the notebook gateway reaches a session's IDE (plan 03.5A).

The target is always derived from the grant (recorded namespace, Pod and session type), never from the
request. ``KubernetesPodProxyTransport`` goes through the Kubernetes API ``pods/{name}:{port}/proxy``
subresource with the backend's existing authenticated client (cluster CA verified, credentials
refreshed by the client); no Pod or Service address is reached directly.
"""

from __future__ import annotations

import ssl
from dataclasses import dataclass, field
from typing import Protocol

import httpx
import websockets

from app.adapters.kubernetes.connection import api_client_auth_header
from app.services.notebook_access_grant import AccessGrant

IDE_PORTS = {"jupyter": 8888, "rstudio": 8787}
# Connect/TLS deadline for every upstream connection (HTTP and WebSocket). Reads stay open: IDE responses stream.
CONNECT_TIMEOUT = 30.0
MAX_WS_MESSAGE = 64 * 1024 * 1024


@dataclass(frozen=True)
class Upstream:
    # Origin + path prefix the IDE path is appended to, for HTTP and WebSocket.
    http_base: str
    ws_base: str
    # Credentials for the transport itself (the Kubernetes API), never shown to the browser.
    headers: dict = field(default_factory=dict)
    verify: ssl.SSLContext | bool = True
    # A prefix the transport may write into HTML and redirects (the API server's proxy path); the
    # gateway removes it so the browser stays on gateway paths.
    rewrite_prefix: str = ""


class NotebookTransport(Protocol):
    async def upstream(self, grant: AccessGrant, session_type: str, *, access=None) -> Upstream: ...


def ide_path(session_type: str, session_id: int, rest: str) -> str:
    """The path the IDE serves for gateway path ``/s/{id}/{rest}``.

    Jupyter runs with ``base_url=/s/{id}/`` so it sees the full path; RStudio runs with
    ``www-root-path=/s/{id}/`` and expects the prefix removed.
    """
    if session_type == "jupyter":
        return f"/s/{session_id}/{rest}"
    return f"/{rest}"


class DirectTransport:
    """A fixed upstream origin (tests and local proofs). Never used for a cloud installation."""

    def __init__(self, base: str):
        self._base = base.rstrip("/")

    async def upstream(self, grant: AccessGrant, session_type: str, *, access=None) -> Upstream:
        ws = self._base.replace("https://", "wss://", 1).replace("http://", "ws://", 1)
        return Upstream(http_base=self._base, ws_base=ws)


class KubernetesPodProxyTransport:
    """Through the Kubernetes API server's Pod proxy, with the notebook adapter's client."""

    def __init__(self, adapter_provider):
        self._adapter_provider = adapter_provider

    async def upstream(self, grant: AccessGrant, session_type: str, *, access=None) -> Upstream:
        # The client for the destination just verified (``access``: the recorded instance and Pod UID), with
        # the Pod's UID confirmed again through that same client: never a refreshed client for another
        # cluster, nor a replacement Pod under the granted name.
        workload = getattr(access, "workload", None)
        if (
            access is None
            or workload is None
            or (workload.namespace, workload.pod_name) != (grant.namespace, grant.pod_name)
            or workload.pod_uid != grant.pod_uid
        ):
            from app.exceptions import ConnectionUnavailableError

            raise ConnectionUnavailableError("This session's destination cannot be confirmed.", reason="unconfirmed")
        # The complete verified workload: the adapter re-applies the shared Pod rule through the client it returns.
        api_client = await self._adapter_provider().proxy_client(workload)
        config = api_client.configuration
        host = config.host.rstrip("/")
        port = IDE_PORTS[session_type]
        prefix = f"/api/v1/namespaces/{grant.namespace}/pods/{grant.pod_name}:{port}/proxy"
        context = ssl.create_default_context(cafile=config.ssl_ca_cert) if config.ssl_ca_cert else True
        # The adapter's client carries its bearer token as a default header (GKE and EKS casings).
        token = api_client_auth_header(api_client)
        headers = {"Authorization": token} if token else {}
        ws_host = host.replace("https://", "wss://", 1).replace("http://", "ws://", 1)
        return Upstream(
            http_base=host + prefix,
            ws_base=ws_host + prefix,
            headers=headers,
            verify=context,
            rewrite_prefix=prefix,
        )


def upstream_http_client(upstream: Upstream) -> httpx.AsyncClient:
    """The HTTP client for one gateway request to the IDE: the upstream's own trust, a connect deadline."""
    return httpx.AsyncClient(verify=upstream.verify, timeout=httpx.Timeout(CONNECT_TIMEOUT, read=None))


async def connect_upstream_websocket(upstream: Upstream, url: str, headers: dict, subprotocols: list | None):
    """The WebSocket to the IDE for one gateway connection, with the upstream's own trust for ``wss://``."""
    ssl_context = upstream.verify if url.startswith("wss://") and not isinstance(upstream.verify, bool) else None
    return await websockets.connect(
        url,
        additional_headers=headers,
        subprotocols=subprotocols or None,
        ssl=ssl_context,
        open_timeout=CONNECT_TIMEOUT,
        max_size=MAX_WS_MESSAGE,
        compression=None,
    )
