"""Metadata probes are a bounded, validated signal, never an arbitrary HTTP request.

Requests go only to the fixed endpoint they are given, bypass any configured proxy, do not follow redirects,
read at most a small body, and a bare HTTP 200 is not proof of a cloud: GCE must answer with its
``Metadata-Flavor: Google`` header and EC2 must return a plausible IMDSv2 token. Cloud discovery as a whole has
an 8-second budget on top of the 2-second per-request timeout. Local HTTP servers stand in for the endpoints.
"""

from __future__ import annotations

import http.server
import threading
import time
from contextlib import contextmanager

import pytest

from app.services import bootstrap_metadata as bm


class _Handler(http.server.BaseHTTPRequestHandler):
    routes: dict = {}
    hits: list = []

    def _serve(self):
        type(self).hits.append((self.command, self.path))
        status, headers, body = type(self).routes.get(self.path, (404, {}, b""))
        self.send_response(status)
        for key, value in headers.items():
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = _serve
    do_PUT = _serve

    def log_message(self, *args):
        pass


@contextmanager
def _server(routes: dict):
    handler = type("H", (_Handler,), {"routes": routes, "hits": []})
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", handler
    finally:
        server.shutdown()
        server.server_close()


def test_a_redirect_is_not_followed():
    with _server({"/redirect": (302, {"Location": "/target"}, b""), "/target": (200, {}, b"followed")}) as (
        base,
        handler,
    ):
        assert bm._metadata_request(f"{base}/redirect") is None
        assert ("GET", "/target") not in handler.hits


def test_a_configured_proxy_is_not_used(monkeypatch):
    with _server({}) as (proxy, proxy_handler), _server({"/attr": (200, {}, b"value")}) as (base, _):
        monkeypatch.setenv("http_proxy", proxy)
        monkeypatch.setenv("HTTP_PROXY", proxy)
        monkeypatch.delenv("no_proxy", raising=False)
        monkeypatch.delenv("NO_PROXY", raising=False)
        response = bm._metadata_request(f"{base}/attr")
        assert response is not None and response.body == b"value"
        assert proxy_handler.hits == []


def test_an_oversized_body_is_refused():
    with _server({"/big": (200, {}, b"x" * (bm._METADATA_MAX_BYTES + 1))}) as (base, _):
        assert bm._metadata_request(f"{base}/big") is None


def test_gce_requires_the_metadata_flavor_response_header(monkeypatch):
    with _server({"/": (200, {}, b"ok")}) as (base, _):
        monkeypatch.setattr(bm, "_GCE_PROBE_URL", f"{base}/")
        assert bm._is_gce() is False
    with _server({"/": (200, {"Metadata-Flavor": "Google"}, b"ok")}) as (base, _):
        monkeypatch.setattr(bm, "_GCE_PROBE_URL", f"{base}/")
        assert bm._is_gce() is True


@pytest.mark.parametrize(
    "body, expected",
    [
        (b"AQAEAKcx7tP3mYb2Zx5pX9j1sHq3B2Ag8r-0lVQ2cE9LwK_mJ4hTnA==", True),
        (b"", False),
        (b"<html>captive portal</html>", False),
        (b"token with spaces", False),
    ],
)
def test_ec2_requires_a_plausible_imdsv2_token(monkeypatch, body, expected):
    with _server({"/latest/api/token": (200, {}, body)}) as (base, handler):
        monkeypatch.setattr(bm, "_IMDS_TOKEN_URL", f"{base}/latest/api/token")
        assert bm._is_ec2_imdsv2() is expected
        assert handler.hits and handler.hits[0][0] == "PUT"


def test_attribute_read_returns_the_trimmed_value_and_none_when_absent(monkeypatch):
    with _server({"/attr": (200, {"Metadata-Flavor": "Google"}, b" aws \n")}) as (base, _):
        assert bm._read_metadata_attribute(f"{base}/attr") == "aws"
        assert bm._read_metadata_attribute(f"{base}/missing") is None


def test_unreachable_endpoint_is_none_within_the_request_timeout(monkeypatch):
    monkeypatch.setattr(bm, "_METADATA_TIMEOUT_SECONDS", 0.2)
    started = time.monotonic()
    # A non-routable TEST-NET address: the connection cannot complete.
    assert bm._metadata_request("http://192.0.2.1/") is None
    assert time.monotonic() - started < 2.0


def test_discovery_stops_probing_once_the_total_budget_is_spent(monkeypatch):
    calls: list[float] = []
    clock = {"now": 0.0}

    def slow_request(url, *, method="GET", headers=None, timeout=None):
        calls.append(timeout)
        clock["now"] += timeout
        return None

    monkeypatch.setattr(bm, "_metadata_request", slow_request)
    monkeypatch.setattr(bm, "_monotonic", lambda: clock["now"])
    monkeypatch.setattr(bm, "_DISCOVERY_BUDGET_SECONDS", 3.0)
    monkeypatch.setattr(bm, "_METADATA_TIMEOUT_SECONDS", 2.0)
    with bm._discovery_budget():
        assert bm._read_explicit_cloud_provider() is None
        assert bm._detect_cloud_provider() is None
    # 2 s for the attribute, the 1 s left for the GCE probe, nothing for the EC2 probe.
    assert calls == [2.0, 1.0]
    assert sum(calls) <= 3.0
