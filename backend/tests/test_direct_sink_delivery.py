"""The direct sink's bounded delivery, the same assertions through both real provider handlers.

GCP: a real ``CloudLoggingHandler`` on the synchronous transport, its transport replaced by a recorder (no
network). AWS: the real ``CloudWatchLogsHandler`` with a real boto3 client sending to the loopback CloudWatch
Logs receiver (``tests.support.cloudwatch_logs``). Both are admitted by ``logging_config.attach_cloud_logging``:
the sanitizer, the bounded buffer and the one sending thread are shared. Request logging never waits on the
network; whatever is lost is counted and reported on stderr with a category, never with record or provider text.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from types import SimpleNamespace

import pytest

from app import logging_config
from app.logging_config import DirectSinkLimits, attach_cloud_logging, configure_logging, get_app_logger
from tests.support import cloudwatch_logs, log_sinks
from tests.support.log_sinks import RecordingTransport

SMTP = "delivery-smtp-canary-77x"
GROUP = "/bioaf/123456789012-us-west-1/application"


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    log_sinks.reset()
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
    before = list(bioaf.handlers)
    level = bioaf.level
    configure_logging(debug=False)
    yield
    for handler in list(bioaf.handlers):
        if handler not in before:
            bioaf.removeHandler(handler)
    bioaf.setLevel(level)
    logging_config._owned.pop("direct", None)


class _Gcp:
    name = "gcp"

    def __init__(self):
        self.gate = threading.Event()
        self.gate.set()
        original = RecordingTransport.send

        def send(transport, record, message, **kwargs):
            self.gate.wait(30)
            return original(transport, record, message, **kwargs)

        RecordingTransport.send = send  # restored by reset via the fixture below
        self._original = original

    def handler(self):
        return log_sinks.real_handler()

    def messages(self) -> list[str]:
        return [str(e["message"]) for e in RecordingTransport.sent]

    def stall(self):
        self.gate.clear()

    def release(self):
        self.gate.set()

    def fail(self, on: bool):
        RecordingTransport.fail_send = on

    def close(self):
        RecordingTransport.send = self._original


class _Aws:
    name = "aws"

    def __init__(self, monkeypatch):
        self._context = cloudwatch_logs.running(monkeypatch)
        self.receiver = self._context.__enter__()
        self.receiver.streams[GROUP] = set()
        self.gate = threading.Event()
        self.gate.set()
        self.receiver.on_call = lambda call: self.gate.wait(30)

    def handler(self):
        from app.adapters.credentials.aws import AwsCredentialsProvider
        from app.adapters.observability.aws import CloudWatchLogsHandler

        provider = AwsCredentialsProvider()
        client = provider.client("logs", "us-west-1", session=provider.session("us-west-1"))
        return CloudWatchLogsHandler(client, GROUP)

    def messages(self) -> list[str]:
        return [json.loads(m)["message"] for m in self.receiver.put_messages(GROUP)]

    def stall(self):
        self.gate.clear()

    def release(self):
        self.gate.set()

    def fail(self, on: bool):
        if on:
            self.receiver.script("PutLogEvents", error="ThrottlingException", times=100)
        else:
            self.receiver.scripted.clear()

    def close(self):
        self.release()
        self._context.__exit__(None, None, None)


@pytest.fixture(params=["gcp", "aws"])
def sink(request, monkeypatch):
    backend = _Gcp() if request.param == "gcp" else _Aws(monkeypatch)
    yield backend
    backend.release()
    backend.close()


def _attach_sink(handler, *, backend: str, limits: DirectSinkLimits | None = None):
    cleanup = attach_cloud_logging(handler, backend=backend, limits=limits)
    assert cleanup is not None
    return cleanup


def _log(message: str, level=logging.WARNING) -> None:
    get_app_logger("app.services.delivery").log(level, "%s", message)


def _wait_for(predicate, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError("condition not reached")


def _diagnostics(capsys) -> list[str]:
    return [json.loads(line)["message"] for line in capsys.readouterr().err.splitlines() if "direct log sink" in line]


def test_a_record_arrives_once_sanitized(sink):
    cleanup = _attach_sink(sink.handler(), backend=sink.name)
    _log(f"marker-once {SMTP}")
    log_sinks.drain()
    found = [m for m in sink.messages() if "marker-once" in m]
    assert found == ["marker-once ***"]
    cleanup()


def test_request_logging_never_waits_on_a_stalled_sink(sink):
    cleanup = _attach_sink(sink.handler(), backend=sink.name)
    sink.stall()
    started = time.monotonic()
    for index in range(200):
        _log(f"burst-{index}")
    elapsed = time.monotonic() - started
    assert elapsed < 1.0, elapsed
    sink.release()
    log_sinks.drain(15)
    assert sum("burst-" in m for m in sink.messages()) == 200
    cleanup()


def test_a_full_buffer_drops_whole_records_and_says_so(sink, capsys):
    configure_logging(debug=False)  # stdout to capsys's stream
    limits = DirectSinkLimits(max_queued_records=3, report_interval_seconds=0.0)
    cleanup = _attach_sink(sink.handler(), backend=sink.name, limits=limits)
    sink.stall()
    for index in range(20):
        _log(f"saturate-{index} {SMTP}")
    sink.release()
    log_sinks.drain(15)
    delivered = [m for m in sink.messages() if "saturate-" in m]
    assert 1 <= len(delivered) <= 4
    assert all(m.endswith(" ***") for m in delivered)
    out = capsys.readouterr()
    assert out.out.count("saturate-") == 20, "stdout keeps every record"
    assert any("queue_full=" in line for line in out.err.splitlines())
    assert SMTP not in out.err and "saturate-" not in out.err
    cleanup()


def test_the_queued_bytes_are_bounded(sink, capsys):
    limits = DirectSinkLimits(max_queued_bytes=4096, report_interval_seconds=0.0)
    cleanup = _attach_sink(sink.handler(), backend=sink.name, limits=limits)
    sink.stall()
    for index in range(40):
        _log(f"bytes-{index} " + "x" * 400)
    admission = logging_config._owned["direct"]
    assert admission.queued_bytes <= 4096
    sink.release()
    log_sinks.drain(15)
    assert admission.queued_bytes == 0
    assert any("queue_full=" in m for m in _diagnostics(capsys))
    cleanup()


def test_an_oversized_record_is_dropped_whole_and_kept_on_stdout(sink, capsys):
    configure_logging(debug=False)  # stdout to capsys's stream
    limits = DirectSinkLimits(max_record_bytes=1024, report_interval_seconds=0.0)
    cleanup = _attach_sink(sink.handler(), backend=sink.name, limits=limits)
    _log("oversize-" + "y" * 5000)
    _log("after-oversize")
    log_sinks.drain()
    assert not any("oversize-" in m for m in sink.messages())
    assert any("after-oversize" in m for m in sink.messages())
    out = capsys.readouterr()
    assert "oversize-" in out.out
    assert any("oversize=1" in line for line in out.err.splitlines())
    cleanup()


def test_a_failing_sink_is_reported_with_its_category_then_its_recovery_once(sink, capsys):
    limits = DirectSinkLimits(report_interval_seconds=0.0)
    cleanup = _attach_sink(sink.handler(), backend=sink.name, limits=limits)
    sink.fail(True)
    _log(f"while-failing {SMTP}")
    log_sinks.drain()
    sink.fail(False)
    _log("after-recovery-1")
    _log("after-recovery-2")
    log_sinks.drain()
    messages = _diagnostics(capsys)
    failures = [m for m in messages if "dropped records" in m]
    assert failures and "send_failed=1" in failures[0]
    assert (
        ("last_failure=throttled" in failures[0])
        if sink.name == "aws"
        else ("last_failure=unreachable" in failures[0])  # owner-approved change (round 2, finding 9): a category
    )
    assert messages.count("direct log sink recovered") == 1
    assert all(SMTP not in m and "while-failing" not in m for m in messages)
    cleanup()


def test_an_sdk_warning_from_the_sending_thread_is_not_sent_again(sink, capsys):
    configure_logging(debug=False)  # stdout to capsys's stream
    handler = sink.handler()
    # Owner-approved change (review round 1, finding 11): the sending thread calls a provider handler's declared
    # deliver() (AWS); a plain SDK handler (GCP) still goes through emit().
    entry = "deliver" if hasattr(handler, "deliver") else "emit"
    original = getattr(handler, entry)

    def emit_with_warning(record):
        logging.getLogger("botocore.retryhandler").warning("retry needed for %s", "the send")
        return original(record)

    setattr(handler, entry, emit_with_warning)
    cleanup = _attach_sink(handler, backend=sink.name)
    _log("reentry-marker")
    log_sinks.drain()
    time.sleep(0.2)
    log_sinks.drain()
    assert [m for m in sink.messages() if "reentry-marker" in m] == ["reentry-marker"]
    assert not any("sdk log:" in m for m in sink.messages())
    assert "sdk log: logger=botocore.retryhandler" in capsys.readouterr().out
    cleanup()


def test_a_late_cleanup_never_detaches_its_replacement(sink):
    cleanup_first = _attach_sink(sink.handler(), backend=sink.name)
    sink.stall()
    _log("in-flight")
    stopped = threading.Event()

    def stop_first():
        cleanup_first()
        stopped.set()

    threading.Thread(target=stop_first, daemon=True).start()
    _wait_for(lambda: "direct" not in logging_config._owned)
    cleanup_second = _attach_sink(sink.handler(), backend=sink.name)
    sink.release()
    assert stopped.wait(10)
    _log("to-the-replacement")
    log_sinks.drain()
    assert any("to-the-replacement" in m for m in sink.messages())
    assert logging_config.direct_sink_attached()
    cleanup_second()


def test_the_aws_handler_counts_events_cloudwatch_rejected(monkeypatch, capsys):
    backend = _Aws(monkeypatch)
    try:
        backend.receiver.script("PutLogEvents", body={"rejectedLogEventsInfo": {"tooOldLogEventEndIndex": 1}})
        cleanup = _attach_sink(backend.handler(), backend="aws", limits=DirectSinkLimits(report_interval_seconds=0.0))
        _log("rejected-marker")
        log_sinks.drain()
        assert any("rejected=1" in m for m in _diagnostics(capsys))
        cleanup()
    finally:
        backend.close()


def test_the_aws_handler_creates_its_stream_once_and_again_after_removal(monkeypatch):
    backend = _Aws(monkeypatch)
    try:
        cleanup = _attach_sink(backend.handler(), backend="aws")
        _log("first")
        _log("second")
        log_sinks.drain()
        assert backend.receiver.operations().count("CreateLogStream") == 1
        backend.receiver.streams[GROUP].clear()
        _log("third")
        log_sinks.drain()
        assert backend.receiver.operations().count("CreateLogStream") == 2
        assert [m for m in backend.messages() if m in ("first", "second", "third")] == ["first", "second", "third"]
        cleanup()
    finally:
        backend.close()
