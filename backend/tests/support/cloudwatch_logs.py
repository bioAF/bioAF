"""A loopback CloudWatch Logs receiver: real botocore requests over HTTP, scripted answers.

The AWS SDK serializes each call exactly as it would for CloudWatch Logs (the awsJson1.1 protocol, signed with
the test's static credentials) and sends it to this server on 127.0.0.1, selected through botocore's own
``AWS_ENDPOINT_URL_CLOUDWATCH_LOGS`` setting. Nothing in production code knows about it. The receiver records
every request body and answers ``CreateLogStream``, ``PutLogEvents``, ``FilterLogEvents`` and
``DescribeLogGroups`` from in-memory state, or with a scripted failure, delay or partial rejection.

It proves what bioAF sends and how it handles CloudWatch's documented responses. It does not prove
authentication, IAM evaluation, quotas or delivery to AWS.
"""

from __future__ import annotations

import contextlib
import json
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

TARGET_PREFIX = "Logs_20140328."


@dataclass
class Call:
    operation: str
    body: dict[str, Any]
    headers: dict[str, str]


@dataclass
class Scripted:
    """A scripted reply for the next matching call: an error, a delay, or a body to return instead."""

    operation: str
    status: int = 200
    error: str | None = None
    body: dict[str, Any] | None = None
    delay: float = 0.0
    times: int = 1


@dataclass
class CloudWatchLogsReceiver:
    calls: list[Call] = field(default_factory=list)
    streams: dict[str, set[str]] = field(default_factory=dict)
    events: dict[tuple[str, str], list[dict[str, Any]]] = field(default_factory=dict)
    groups: dict[str, dict[str, Any]] = field(default_factory=dict)
    scripted: list[Scripted] = field(default_factory=list)
    # FilterLogEvents pages, answered in order (each a full response body), when set.
    filter_pages: list[dict[str, Any]] | None = None
    on_call: Callable[[Call], None] | None = None
    lock: threading.Lock = field(default_factory=threading.Lock)
    url: str = ""

    def script(self, operation: str, **kwargs: Any) -> None:
        with self.lock:
            self.scripted.append(Scripted(operation, **kwargs))

    def operations(self) -> list[str]:
        with self.lock:
            return [c.operation for c in self.calls]

    def put_messages(self, group: str | None = None) -> list[str]:
        """Every message accepted by PutLogEvents, in arrival order."""
        with self.lock:
            out: list[str] = []
            for (g, _stream), items in self.events.items():
                if group is None or g == group:
                    out += [item["message"] for item in items]
            return out

    # --- request handling -----------------------------------------------------------------

    def _take_script(self, operation: str) -> Scripted | None:
        with self.lock:
            for scripted in self.scripted:
                if scripted.operation == operation:
                    scripted.times -= 1
                    if scripted.times <= 0:
                        self.scripted.remove(scripted)
                    return scripted
        return None

    def handle(self, operation: str, body: dict[str, Any], headers: dict[str, str]) -> tuple[int, dict[str, Any]]:
        call = Call(operation, body, headers)
        with self.lock:
            self.calls.append(call)
        if self.on_call is not None:
            self.on_call(call)
        scripted = self._take_script(operation)
        if scripted is not None:
            if scripted.delay:
                time.sleep(scripted.delay)
            if scripted.error:
                return scripted.status if scripted.status != 200 else 400, {
                    "__type": scripted.error,
                    "message": "scripted failure",
                }
            if scripted.body is not None:
                return scripted.status, scripted.body
        handler = getattr(self, f"_op_{operation}", None)
        if handler is None:
            return 400, {"__type": "UnknownOperationException", "message": operation}
        return handler(body)

    def _op_CreateLogStream(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        group, stream = body["logGroupName"], body["logStreamName"]
        with self.lock:
            existing = self.streams.setdefault(group, set())
            if stream in existing:
                return 400, {"__type": "ResourceAlreadyExistsException", "message": "exists"}
            existing.add(stream)
        return 200, {}

    def _op_PutLogEvents(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        group, stream = body["logGroupName"], body["logStreamName"]
        with self.lock:
            if stream not in self.streams.get(group, set()):
                return 400, {"__type": "ResourceNotFoundException", "message": "no stream"}
            self.events.setdefault((group, stream), []).extend(body.get("logEvents", []))
        return 200, {}

    def _op_FilterLogEvents(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        with self.lock:
            if self.filter_pages is not None:
                if not self.filter_pages:
                    return 200, {"events": []}
                return 200, self.filter_pages.pop(0)
        return 200, {"events": []}

    def _op_DescribeLogGroups(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        prefix = body.get("logGroupNamePrefix", "")
        with self.lock:
            found = [dict(g, logGroupName=name) for name, g in self.groups.items() if name.startswith(prefix)]
        return 200, {"logGroups": found}


def _handler_for(receiver: CloudWatchLogsReceiver) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:  # keep test output quiet
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b"{}"
            target = self.headers.get("X-Amz-Target", "")
            operation = target[len(TARGET_PREFIX) :] if target.startswith(TARGET_PREFIX) else target
            status, reply = receiver.handle(operation, json.loads(raw or b"{}"), dict(self.headers))
            data = json.dumps(reply).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/x-amz-json-1.1")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("x-amzn-RequestId", "00000000-0000-0000-0000-000000000000")
            self.end_headers()
            self.wfile.write(data)

    return Handler


@contextlib.contextmanager
def running(monkeypatch: Any | None = None) -> Iterator[CloudWatchLogsReceiver]:
    """Serve a receiver on loopback; with ``monkeypatch``, point the SDK at it with static test credentials."""
    receiver = CloudWatchLogsReceiver()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _handler_for(receiver))
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, name="cloudwatch-logs-receiver", daemon=True)
    thread.start()
    receiver.url = f"http://127.0.0.1:{server.server_address[1]}"
    if monkeypatch is not None:
        monkeypatch.setenv("AWS_ENDPOINT_URL_CLOUDWATCH_LOGS", receiver.url)
        monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIDTESTONLY0000000")
        monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "test-only-secret-not-a-credential")
        monkeypatch.delenv("AWS_SESSION_TOKEN", raising=False)
        monkeypatch.delenv("AWS_PROFILE", raising=False)
        monkeypatch.setenv("AWS_CONFIG_FILE", "/dev/null")
        monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", "/dev/null")
    try:
        yield receiver
    finally:
        server.shutdown()
        server.server_close()
