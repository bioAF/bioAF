"""The installed google-cloud-logging SDK over a simulated HTTP transport (review round 2, finding 1).

Tests drive the adapter's own ``google.cloud.logging.Client`` call; the client is the real one (REST, anonymous
credentials, the adapter's bounded session) and only the network under the authorized session is replaced: each ``entries:list`` request is answered
with the next simulated page and a continuation token until the pages run out. Nothing here invents an SDK
interface: what ``list_entries`` returns, how it pages and how it parses entries are the SDK's.
"""

from __future__ import annotations

import json
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from unittest.mock import patch

import requests

PROJECT = "my-project"
CLUSTER = "bioaf-cluster"
LOCATION = "us-east1"
NAMESPACE = "bioaf-pipelines"


def log_entry(
    payload: Any,
    *,
    job: str,
    uid: str | None,
    pod: str | None = None,
    stamp: str = "2026-12-31T00:00:00Z",
    uid_label: str = "k8s-pod/batch_kubernetes_io/controller-uid",
    **resource: str,
) -> dict:
    """One ``k8s_container`` entry as Cloud Logging's REST API returns it."""
    labels = {
        "project_id": PROJECT,
        "cluster_name": CLUSTER,
        "location": LOCATION,
        "namespace_name": NAMESPACE,
        "container_name": "pipeline",
        "pod_name": pod if pod is not None else f"{job}-x7k2p",
    }
    labels.update(resource)
    pod_labels = {"k8s-pod/job-name": job}
    if uid is not None:
        pod_labels[uid_label] = uid
    entry: dict[str, Any] = {
        "logName": f"projects/{PROJECT}/logs/stdout",
        "resource": {"type": "k8s_container", "labels": labels},
        "labels": pod_labels,
        "timestamp": stamp,
        "insertId": f"{time.monotonic_ns()}",
    }
    if isinstance(payload, dict):
        entry["jsonPayload"] = payload
    elif payload is not None:
        entry["textPayload"] = payload
    return entry


class Transport:
    """A ``requests.Session`` stand-in answering ``entries:list``: page i, then a token for page i + 1."""

    def __init__(self, pages: list[list[dict]], *, fail_at: int | None = None, delay: float = 0.0, gate: Any = None):
        self.pages = pages
        self.fail_at = fail_at
        self.delay = delay
        self.gate = gate  # a threading.Event the first request waits on (a request still in flight)
        self.bodies: list[dict] = []
        self.timeouts: list[Any] = []

    @property
    def fetched(self) -> int:
        return len(self.bodies)

    def request(
        self, method: str, url: str, data: Any = None, headers: Any = None, timeout: Any = None, **_kw: Any
    ) -> requests.Response:
        body = json.loads(data) if data else {}
        index = len(self.bodies)
        self.bodies.append(body)
        self.timeouts.append(timeout)
        if self.gate is not None and index == 0:
            self.gate.wait(5)
        if self.delay:
            time.sleep(self.delay)
        response = requests.Response()
        response.request = requests.Request(method, url).prepare()
        response.headers["Content-Type"] = "application/json"
        if self.fail_at is not None and index >= self.fail_at:
            response.status_code = 503
            response._content = json.dumps({"error": {"code": 503, "message": "unavailable"}}).encode()
            return response
        assert body.get("pageToken", None) == (f"t{index}" if index else None), "continuation follows the token"
        page = self.pages[index] if index < len(self.pages) else []
        answer: dict[str, Any] = {"entries": page}
        if index + 1 < len(self.pages):
            answer["nextPageToken"] = f"t{index + 1}"
        response.status_code = 200
        response._content = json.dumps(answer).encode()
        return response


@contextmanager
def cloud_logging(pages: list[list[dict]], **transport: Any) -> Iterator[Transport]:
    """Patch the SDK client the adapter builds so it talks to a simulated transport; yields that transport."""
    import google.cloud.logging
    from google.auth.credentials import AnonymousCredentials

    real = google.cloud.logging.Client
    simulated = Transport(pages, **transport)

    def client(*, project: str, credentials: Any = None, **kw: Any):
        assert credentials is not None, "the configured identity only, never default credentials"
        # Never a client of its own transport: without the adapter's session it would reach the real network.
        assert kw.get("_http") is not None and kw.get("_use_grpc") is False, "the adapter's bounded REST session only"
        return real(project=project, credentials=credentials, **kw)

    def session(credentials: Any):
        # The authorized session the adapter builds for the configured credentials: here, the simulated network.
        assert credentials is not None
        return simulated

    with (
        patch("google.cloud.logging.Client", side_effect=client) as ctor,
        patch("google.auth.transport.requests.AuthorizedSession", side_effect=session),
        patch("app.adapters.compute.kubernetes._load_gcp_credentials", return_value=AnonymousCredentials()),
    ):
        simulated.ctor = ctor  # type: ignore[attr-defined]
        yield simulated
