"""The direct sink accounts for everything it retains, exits after a full-queue stop, and reads a declared result.

Review round 1, finding 11. A recording handler stands in for the provider's (``deliver`` is the declared contract;
a plain ``logging.Handler`` goes through ``handle``). Thread counts, close calls and stderr diagnostics are read
directly; nothing here reaches a network.
"""

from __future__ import annotations

import logging
import threading
import time
from types import SimpleNamespace

import pytest

from app import logging_config
from app.adapters.observability.base import DeliveryResult, DirectLogHandler
from app.logging_config import DirectSinkLimits, attach_cloud_logging

SMTP = "accounting-smtp-canary-55q"


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    monkeypatch.setattr(
        logging_config,
        "settings",
        SimpleNamespace(
            smtp_password=SMTP,
            jwt_secret_key="",
            slack_client_secret="",
            slack_signing_secret="",
            encryption_keys="",
            database_url="",
        ),
    )
    bioaf = logging.getLogger("bioaf")
    before, level = list(bioaf.handlers), bioaf.level
    bioaf.setLevel(logging.INFO)
    yield
    for handler in list(bioaf.handlers):
        if handler not in before:
            bioaf.removeHandler(handler)
    bioaf.setLevel(level)
    logging_config._owned.pop("direct", None)


class Recording(DirectLogHandler):
    def __init__(self, result: DeliveryResult | None = None):
        super().__init__()
        self.records: list[logging.LogRecord] = []
        self.gate = threading.Event()
        self.gate.set()
        self.closes = 0
        self.result = result or DeliveryResult(accepted=True)

    def deliver(self, record):
        self.gate.wait(30)
        self.records.append(record)
        return self.result

    def close(self):
        self.closes += 1
        super().close()


def _drain(handler: Recording, count: int, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while len(handler.records) < count and time.monotonic() < deadline:
        time.sleep(0.01)


def _listener_threads() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name == logging_config.DIRECT_SINK_THREAD]


def test_a_large_label_counts_against_the_record_limit():
    """The review's probe: an 8,000-byte label passed a 512-byte cap and was charged 97 bytes."""
    handler = Recording()
    cleanup = attach_cloud_logging(handler, backend="gcp", limits=DirectSinkLimits(max_record_bytes=512))
    assert cleanup is not None  # a handler was admitted
    logger = logging.getLogger("bioaf.accounting")
    logger.info("small", extra={"labels": {"big": "x" * 8000}})
    logger.info("kept")
    _drain(handler, 2, timeout=1.0)
    cleanup()
    assert [r.getMessage() for r in handler.records] == ["Direct log delivery enabled (backend=gcp)", "kept"]


def test_retained_http_metadata_counts_against_the_queue_budget():
    handler = Recording()
    handler.gate.clear()
    limits = DirectSinkLimits(max_record_bytes=64 * 1024, max_queued_bytes=24 * 1024)
    cleanup = attach_cloud_logging(handler, backend="gcp", limits=limits)
    assert cleanup is not None  # a handler was admitted
    logger = logging.getLogger("bioaf.accounting")
    for i in range(6):
        logger.info("request %d", i, extra={"http_request": {"requestUrl": "/" + "p" * 10_000}})
    admission = logging_config._owned["direct"]
    assert admission.queued_bytes <= limits.max_queued_bytes
    assert admission.queued_bytes >= 10_000  # what is queued is charged for its metadata too
    handler.gate.set()
    cleanup()
    assert len(handler.records) < 7


def test_a_snapshot_keeps_its_own_copy_of_the_retained_metadata():
    handler = Recording()
    handler.gate.clear()
    cleanup = attach_cloud_logging(handler, backend="gcp")
    assert cleanup is not None  # a handler was admitted
    labels = {"route": "/runs"}
    logging.getLogger("bioaf.accounting").info("copied", extra={"labels": labels})
    labels["route"] = "/changed-after-logging"
    handler.gate.set()
    _drain(handler, 2)
    cleanup()
    assert handler.records[-1].labels == {"route": "/runs"}


def test_a_stop_while_the_queue_is_full_still_ends_the_listener_and_closes_the_handler():
    """The review's probe: one slot, the first send held, the queue full, cleanup started, the sender released
    after 1.25 s. The queue drained but the listener and cleanup threads stayed alive and the handler open."""
    handler = Recording()
    baseline = len(_listener_threads())
    cleanup = attach_cloud_logging(handler, backend="gcp", limits=DirectSinkLimits(max_queued_records=1))
    assert cleanup is not None  # a handler was admitted
    _drain(handler, 1)
    handler.gate.clear()
    logger = logging.getLogger("bioaf.accounting")
    for i in range(4):
        logger.info("held %d", i)
    time.sleep(0.1)
    closer = threading.Thread(target=cleanup, name="test-cleanup")
    closer.start()
    time.sleep(1.25)
    handler.gate.set()
    closer.join(5)
    assert not closer.is_alive(), "cleanup never returned"
    deadline = time.monotonic() + 5
    while len(_listener_threads()) > baseline and time.monotonic() < deadline:
        time.sleep(0.01)
    assert len(_listener_threads()) == baseline, "the sending thread is still alive"
    assert handler.closes == 1


def test_records_left_at_the_drain_deadline_are_dropped_and_counted(capsys, monkeypatch):
    monkeypatch.setattr(logging_config, "DIRECT_SINK_DRAIN_SECONDS", 0.2)
    handler = Recording()
    cleanup = attach_cloud_logging(handler, backend="gcp", limits=DirectSinkLimits(max_queued_records=50))
    assert cleanup is not None  # a handler was admitted
    _drain(handler, 1)
    handler.gate.clear()
    logger = logging.getLogger("bioaf.accounting")
    for i in range(20):
        logger.info("late %d", i)
    closer = threading.Thread(target=cleanup)
    closer.start()
    time.sleep(0.4)
    handler.gate.set()
    closer.join(5)
    assert not closer.is_alive()
    assert len(handler.records) < 21
    assert "unsent_at_stop=" in capsys.readouterr().err


def test_a_rejected_result_is_counted_from_the_declared_contract(capsys):
    handler = Recording(DeliveryResult(accepted=False, failure="rejected"))
    cleanup = attach_cloud_logging(handler, backend="aws", limits=DirectSinkLimits(report_interval_seconds=0))
    assert cleanup is not None  # a handler was admitted
    logging.getLogger("bioaf.accounting").info("refused by the sink")
    _drain(handler, 2)
    cleanup()
    assert "rejected=" in capsys.readouterr().err


def test_no_provider_handler_carries_dynamic_result_attributes():
    import inspect

    from app.adapters.observability import aws

    source = inspect.getsource(logging_config) + inspect.getsource(aws)
    assert "rejected_last" not in source
    assert "inner.last_failure" not in source and 'getattr(handler, "last_failure"' not in source
    assert issubclass(aws.CloudWatchLogsHandler, DirectLogHandler)
