"""Fetching user-supplied public URLs from the server (Reference Dataset URL imports).

The one outbound path for a URL a user gave bioAF to download. Every hop is authorized before it
is dialed, and HTTPX never resolves a hostname itself:

- An ``http``/``https`` URL with a host and no userinfo. Anything else is refused.
- An IP literal must be a public address (``outbound_destination.is_public_address``). A hostname
  must resolve, and every answer must be public: an empty or failed resolution, or any private,
  loopback, link-local (cloud metadata), shared, reserved or translated answer, is refused.
- The connection pool dials only the authorized numeric addresses of the approved host, so a second
  DNS lookup (rebinding) cannot move the request. TLS still verifies the original hostname.
- Redirects are never followed automatically. Each ``Location`` is authorized as a new hop, at most
  ``MAX_REDIRECTS`` of them. A credential the user supplied (``Authorization``) is sent only to the
  original origin; once a redirect leaves it, it is never sent again.
- Environment proxies are ignored. Connect, read (idle), write and pool timeouts are finite; there
  is no total time limit, so a large download that keeps making progress is not cut off.

``PublicHttpClient.stream`` has the shape the import worker uses (``with client.stream(...) as r``).
Known limit (shared with the webhook transport): classification cannot see installation-specific
NAT64 or routing translation; such deployments also need egress controls.
"""

from __future__ import annotations

import ipaddress
import socket
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit

import httpcore
import httpx

from app.exceptions import ValidationError
from app.services.outbound_destination import IPAddress, canonical_hostname, is_public_address, parse_ip_literal

MAX_REDIRECTS = 5
CONNECT_TIMEOUT = 30.0
READ_TIMEOUT = 60.0
WRITE_TIMEOUT = 60.0
POOL_TIMEOUT = 30.0


class FetchRefused(ValidationError):
    """The URL (or a redirect it led to) is not a public http(s) destination."""

    code = "url_not_allowed"


@dataclass(frozen=True)
class Destination:
    scheme: str
    host: str
    port: int
    addresses: tuple[IPAddress, ...]

    @property
    def origin(self) -> tuple[str, str, int]:
        return (self.scheme, self.host, self.port)


def _resolve(host: str, port: int) -> list[str]:
    """The system resolver. Replaced by a controlled resolver in tests."""
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)
    return [str(info[4][0]) for info in infos]


def _network_backend() -> httpcore.NetworkBackend:
    """The real dialer. Replaced by a routing backend in tests."""
    return httpcore.SyncBackend()


def origin_of(url: str) -> tuple[str, str, int] | None:
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return None
    scheme = (parts.scheme or "").lower()
    host = (parts.hostname or "").lower()
    return (scheme, host, port or (443 if scheme == "https" else 80))


def authorize(url: str) -> Destination:
    """Resolve and authorize one hop, or raise FetchRefused. Nothing is dialed here."""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        raise FetchRefused("The URL is malformed.") from None
    scheme = (parts.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise FetchRefused("Only http:// and https:// URLs can be imported.")
    if parts.username is not None or parts.password is not None:
        raise FetchRefused("A URL with a user name or password in it cannot be imported.")
    raw_host = parts.hostname or ""
    if not raw_host:
        raise FetchRefused("The URL has no host.")
    port = port or (443 if scheme == "https" else 80)
    literal = parse_ip_literal(raw_host)
    if literal is not None:
        if not is_public_address(literal):
            raise FetchRefused("The URL's host is not a public address.")
        return Destination(scheme, raw_host.lower(), port, (literal,))
    host = canonical_hostname(raw_host)
    if host is None:
        raise FetchRefused("The URL's host name is malformed.")
    try:
        answers = _resolve(host, port)
    except (OSError, UnicodeError):
        raise FetchRefused("The URL's host could not be resolved.") from None
    if not answers:
        raise FetchRefused("The URL's host could not be resolved.")
    addresses: list[IPAddress] = []
    for answer in answers:
        try:
            ip = ipaddress.ip_address(answer.split("%", 1)[0])
        except ValueError:
            raise FetchRefused("The URL's host resolved to an address bioAF cannot check.") from None
        if not is_public_address(ip):
            raise FetchRefused("The URL's host resolves to a non-public address.")
        if ip not in addresses:
            addresses.append(ip)
    return Destination(scheme, host, port, tuple(addresses))


class _PinnedBackend(httpcore.NetworkBackend):
    """Dial only the approved host, and only at its authorized numeric addresses."""

    def __init__(self, destination: Destination, inner: httpcore.NetworkBackend) -> None:
        self._destination = destination
        self._inner = inner

    def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        dest = self._destination
        if host.strip("[]").lower() != dest.host or port != dest.port:
            raise httpcore.ConnectError("connection to an unapproved host refused")
        last: Exception | None = None
        for address in dest.addresses:
            try:
                return self._inner.connect_tcp(
                    str(address), port, timeout=timeout, local_address=local_address, socket_options=socket_options
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                last = exc
        assert last is not None
        raise last

    def connect_unix_socket(self, path, timeout=None, socket_options=None):
        raise httpcore.ConnectError("unix sockets are not import sources")

    def sleep(self, seconds: float) -> None:
        self._inner.sleep(seconds)


def timeouts() -> httpx.Timeout:
    return httpx.Timeout(connect=CONNECT_TIMEOUT, read=READ_TIMEOUT, write=WRITE_TIMEOUT, pool=POOL_TIMEOUT)


def _client(destination: Destination) -> httpx.Client:
    context = httpx.create_ssl_context(verify=True)
    transport = httpx.HTTPTransport(verify=context, http1=True, http2=False, retries=0)
    transport._pool = httpcore.ConnectionPool(
        ssl_context=context,
        max_connections=1,
        max_keepalive_connections=0,
        http1=True,
        http2=False,
        retries=0,
        network_backend=_PinnedBackend(destination, _network_backend()),
    )
    return httpx.Client(transport=transport, trust_env=False, follow_redirects=False, timeout=timeouts())


class PublicHttpClient:
    """The import worker's HTTP client: public destinations only, every hop authorized and pinned."""

    def __init__(self, *, max_redirects: int = MAX_REDIRECTS) -> None:
        self._max_redirects = max_redirects

    @contextmanager
    def stream(self, method: str, url: str, *, headers=None, follow_redirects: bool = False) -> Iterator:
        current = url
        hop_headers = dict(headers or {})
        first_origin: tuple[str, str, int] | None = None
        for _hop in range(self._max_redirects + 1):
            destination = authorize(current)
            first_origin = first_origin or destination.origin
            if destination.origin != first_origin:
                # A credential stays on the origin the user gave it for, for the rest of the chain.
                hop_headers = {k: v for k, v in hop_headers.items() if k.lower() != "authorization"}
            with _client(destination) as client:
                with client.stream(method, current, headers=hop_headers) as response:
                    if response.is_redirect:
                        location = response.headers.get("location")
                        if not location:
                            raise FetchRefused("The URL redirected without a location.")
                        current = urljoin(current, location)
                        continue
                    yield response
                    return
        raise FetchRefused("The URL redirected too many times.")
