"""An offline Google Cloud Logging handler for tests: real serialization, recorded transport.

``real_handler`` builds a genuine ``CloudLoggingHandler`` (as locked) with an explicit ``Resource``
and anonymous credentials, so the SDK's own filter and payload shaping run, while the transport only
records what it would have sent. Callers must still forbid sockets and resource detection.
"""

from __future__ import annotations

from google.auth.credentials import AnonymousCredentials
from google.cloud.logging_v2.client import Client
from google.cloud.logging_v2.handlers import CloudLoggingHandler
from google.cloud.logging_v2.handlers.transports.base import Transport
from google.cloud.logging_v2.resource import Resource


class RecordingTransport(Transport):
    sent: list[dict] = []
    fail_send = False
    fail_close = False
    closed = 0
    # A threading.Event a send (or flush) waits on: a transport that is not answering until it is set.
    block_send = None
    block_flush = None

    def __init__(self, client, name, resource=None, **kwargs):
        self.client, self.name, self.resource = client, name, resource

    def send(self, record, message, **kwargs):
        if RecordingTransport.block_send is not None:
            RecordingTransport.block_send.wait()
        if RecordingTransport.fail_send:
            raise ConnectionError("transport down")
        RecordingTransport.sent.append({"message": message, **kwargs})

    def flush(self):
        if RecordingTransport.block_flush is not None:
            RecordingTransport.block_flush.wait()
        if RecordingTransport.fail_close:
            raise ConnectionError("flush failed")

    def close(self):
        RecordingTransport.closed += 1
        if RecordingTransport.fail_close:
            raise ConnectionError("close failed")


def reset() -> None:
    RecordingTransport.sent = []
    RecordingTransport.fail_send = RecordingTransport.fail_close = False
    RecordingTransport.closed = 0


def real_sdk_handler() -> CloudLoggingHandler:
    client = Client(project="offline-project", credentials=AnonymousCredentials(), _use_grpc=False)
    return CloudLoggingHandler(client, resource=Resource(type="global", labels={}), transport=RecordingTransport)


def real_handler():
    """What the GCP LogSinkProvider returns: the SDK handler under the one delivery contract (review round 2,
    finding 9; owner-approved change: it was the bare SDK handler)."""
    from app.adapters.observability.gcp import CloudLoggingDelivery

    return CloudLoggingDelivery(real_sdk_handler())


def drain(timeout: float = 5.0) -> None:
    """Wait until the direct sink's sending thread has handled every admitted record (tests only)."""
    import threading

    from app import logging_config

    admission = logging_config._owned.get("direct")
    if admission is None:
        return
    done = threading.Event()

    def wait() -> None:
        admission.queue.join()
        done.set()

    threading.Thread(target=wait, daemon=True).start()
    if not done.wait(timeout):
        raise AssertionError("the direct sink did not drain")


def direct_handlers() -> list:
    """The provider handlers behind the application's attached direct sink."""
    import logging

    return [getattr(h, "inner", h) for h in logging.getLogger("bioaf").handlers if hasattr(h, "inner")]
