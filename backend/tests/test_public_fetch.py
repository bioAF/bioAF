"""The outbound policy for user-supplied import URLs, exercised through the production transport.

A local HTTP server stands in for the internet: the test resolver answers public addresses, and a
routing network backend sends dials for those numeric addresses to the local server. Every dial is
recorded, so a refused destination is shown never to have been dialed.
"""

from __future__ import annotations

import http.server
import os
import socket
import threading
import time

import httpcore
import httpx
import pytest

from app.services import public_fetch
from app.services.public_fetch import FetchRefused, PublicHttpClient

PUBLIC_A = "93.184.216.34"
PUBLIC_B = "93.184.216.35"


class _Handler(http.server.BaseHTTPRequestHandler):
    routes: dict = {}
    seen: list = []

    def log_message(self, *_a):
        return None

    def do_GET(self):  # noqa: N802
        host = self.headers.get("Host", "")
        type(self).seen.append((host, self.path, dict(self.headers)))
        action = type(self).routes.get((host.split(":")[0], self.path))
        if action is None:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if action[0] == "redirect":
            self.send_response(302)
            self.send_header("Location", action[1])
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if action[0] == "stall":
            time.sleep(action[1])
            return
        body = action[1]
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture
def net(monkeypatch):
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    _Handler.routes, _Handler.seen = {}, []
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()
    port = server.server_address[1]
    answers: dict[str, list[str]] = {}
    dials: list[tuple[str, int]] = []
    resolved: list[str] = []

    def resolve(host, _port):
        resolved.append(host)
        answer = answers.get(host)
        if answer is None:
            raise socket.gaierror("unknown host")
        return answer() if callable(answer) else list(answer)

    class Routing(httpcore.NetworkBackend):
        def __init__(self):
            self._real = httpcore.SyncBackend()

        def connect_tcp(self, host, p, timeout=None, local_address=None, socket_options=None):
            dials.append((host, p))
            if host not in (PUBLIC_A, PUBLIC_B):
                raise httpcore.ConnectError(f"tests do not dial {host}")
            return self._real.connect_tcp("127.0.0.1", port, timeout=timeout)

        def connect_unix_socket(self, *a, **k):
            raise httpcore.ConnectError("no")

        def sleep(self, seconds):
            time.sleep(seconds)

    monkeypatch.setattr(public_fetch, "_resolve", resolve)
    monkeypatch.setattr(public_fetch, "_network_backend", Routing)

    class Net:
        pass

    n = Net()
    n.port, n.answers, n.dials, n.resolved, n.routes, n.seen = (
        80,
        answers,
        dials,
        resolved,
        _Handler.routes,
        _Handler.seen,
    )
    yield n
    server.shutdown()


def _get(url, headers=None):
    with PublicHttpClient().stream("GET", url, headers=headers or {}) as response:
        return response.status_code, response.read()


def test_a_public_host_is_fetched_by_its_authorized_address(net):
    net.answers["refs.example"] = [PUBLIC_A]
    net.routes[("refs.example", "/g.fa")] = ("body", b"ACGT")
    assert _get("http://refs.example/g.fa") == (200, b"ACGT")
    assert net.dials == [(PUBLIC_A, 80)]


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/x",
        "http://10.0.0.5/x",
        "http://169.254.169.254/latest/meta-data/",
        "http://[::1]/x",
        "http://[fd00:ec2::254]/x",
        "http://0.0.0.0/x",
        "http://100.64.0.1/x",
        "ftp://refs.example/x",
        "file:///etc/passwd",
        "http://user:pw@refs.example/x",
        "http:///nohost",
    ],
)
def test_non_public_or_unsafe_urls_are_refused_and_never_dialed(net, url):
    net.answers["refs.example"] = [PUBLIC_A]
    with pytest.raises(FetchRefused):
        _get(url)
    assert net.dials == []


def test_a_host_with_any_non_public_answer_is_refused(net):
    net.answers["mixed.example"] = [PUBLIC_A, "10.1.2.3"]
    with pytest.raises(FetchRefused, match="non-public"):
        _get("http://mixed.example/x")
    assert net.dials == []


def test_an_unresolvable_host_is_refused(net):
    with pytest.raises(FetchRefused, match="resolved"):
        _get("http://nowhere.example/x")


def test_dns_rebinding_cannot_move_the_connection(net):
    """The host is resolved once per hop; the pool dials only that answer, never a second lookup."""
    answers = iter([[PUBLIC_A], ["127.0.0.1"], ["127.0.0.1"]])
    net.answers["rebind.example"] = lambda: next(answers)
    net.routes[("rebind.example", "/g.fa")] = ("body", b"ok")
    assert _get("http://rebind.example/g.fa") == (200, b"ok")
    assert net.resolved == ["rebind.example"]
    assert net.dials == [(PUBLIC_A, 80)]


def test_a_redirect_to_a_private_address_is_refused_before_it_is_dialed(net):
    net.answers["refs.example"] = [PUBLIC_A]
    net.answers["internal.example"] = ["10.0.0.7"]
    net.routes[("refs.example", "/g.fa")] = ("redirect", "http://internal.example/secret")
    with pytest.raises(FetchRefused):
        _get("http://refs.example/g.fa")
    assert net.dials == [(PUBLIC_A, 80)]
    net.routes[("refs.example", "/meta")] = ("redirect", "http://169.254.169.254/latest/")
    with pytest.raises(FetchRefused):
        _get("http://refs.example/meta")


def test_a_public_redirect_is_followed_and_the_credential_never_leaves_its_origin(net):
    net.answers["refs.example"] = [PUBLIC_A]
    net.answers["cdn.example"] = [PUBLIC_B]
    net.routes[("refs.example", "/g.fa")] = ("redirect", "/v2/g.fa")
    net.routes[("refs.example", "/v2/g.fa")] = ("redirect", "http://cdn.example/g.fa")
    net.routes[("cdn.example", "/g.fa")] = ("redirect", "http://refs.example/final")
    net.routes[("refs.example", "/final")] = ("body", b"done")
    assert _get("http://refs.example/g.fa", {"Authorization": "Bearer secret"}) == (200, b"done")
    auth = [(h.split(":")[0], p, "authorization" in {k.lower() for k in hdrs}) for h, p, hdrs in net.seen]
    assert auth == [
        ("refs.example", "/g.fa", True),
        ("refs.example", "/v2/g.fa", True),  # same origin: kept
        ("cdn.example", "/g.fa", False),  # another origin: dropped
        ("refs.example", "/final", False),  # and never restored
    ]


def test_a_redirect_loop_is_cut_off(net):
    net.answers["loop.example"] = [PUBLIC_A]
    net.routes[("loop.example", "/a")] = ("redirect", "/b")
    net.routes[("loop.example", "/b")] = ("redirect", "/a")
    with pytest.raises(FetchRefused, match="too many"):
        _get("http://loop.example/a")
    assert len(net.dials) == public_fetch.MAX_REDIRECTS + 1


def test_environment_proxies_are_ignored(net, monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", "http://10.9.9.9:3128")
    monkeypatch.setenv("http_proxy", "http://10.9.9.9:3128")
    net.answers["refs.example"] = [PUBLIC_A]
    net.routes[("refs.example", "/g.fa")] = ("body", b"x")
    assert _get("http://refs.example/g.fa") == (200, b"x")
    assert net.dials == [(PUBLIC_A, 80)]
    assert os.environ["HTTP_PROXY"]


def test_a_stalled_source_times_out_instead_of_hanging(net, monkeypatch):
    monkeypatch.setattr(public_fetch, "READ_TIMEOUT", 0.3)
    net.answers["slow.example"] = [PUBLIC_A]
    net.routes[("slow.example", "/g.fa")] = ("stall", 1.0)
    with pytest.raises(httpx.ReadTimeout):
        _get("http://slow.example/g.fa")
