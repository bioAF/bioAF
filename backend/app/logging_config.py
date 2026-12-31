"""Application logging: one hierarchy, one sanitizer, single-line JSON on stdout.

Every application module logs under ``bioaf`` (``get_app_logger(__name__)`` maps ``app.x`` to
``bioaf.x``). ``configure_logging`` installs the one application-owned stdout handler, which writes
each record as one JSON object on one line. Root, Uvicorn, SQLAlchemy, Alembic and Google SDK loggers
are left alone, and ``bioaf`` keeps propagating so capture and embedding hosts still see records.

The AWS SDK stack (botocore, boto3, s3transfer, urllib3) is the exception: its records can carry provider
exception text (a failed credential refresh is logged with its traceback), signed URLs or request detail, and with
no handler of their own Python's last-resort handler printed them whole to stderr. Their WARNING and higher records
are forwarded to ``bioaf.sdk`` with controlled fields only (SDK logger, level, code location, exception type).
"""

import os

import functools
import json
import logging
import logging.handlers
import math
import queue
import sys
import threading
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from datetime import datetime, timezone
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from app.adapters.observability.base import DirectLogHandler

from app.config import settings

APP_LOGGER = "bioaf"
_GCE_METADATA_URL = "http://169.254.169.254/computeMetadata/v1/project/project-id"
_METADATA_HEADERS = {"Metadata-Flavor": "Google"}

# Replacement token for redacted secrets.
_REDACTION = "***"
# Don't redact values shorter than this: a trivially short "secret" would risk
# mangling unrelated text, and offers little protection anyway.
_MIN_SECRET_LEN = 4
# Structured record attributes the sanitizer supports. Other ``extra`` values are not covered.
_STRUCTURED_ATTRIBUTES = ("json_fields", "labels", "http_request")
_MAX_DEPTH = 32
_SANITIZED = "_bioaf_sanitized"


@functools.lru_cache(maxsize=8)
def _database_password_forms(url: str) -> tuple[str, ...]:
    """The decoded password in ``url`` and its spelling inside the URL (raw or percent-encoded).

    Parses in memory only: never connects, and never logs the URL when it does not parse.
    """
    from urllib.parse import quote, urlsplit

    from sqlalchemy.engine import make_url

    forms: list[str] = []
    try:
        password = make_url(url).password
    except Exception:
        password = None
    if password:
        forms += [str(password), quote(str(password), safe="")]
    try:
        spelled = urlsplit(url).password
    except Exception:
        spelled = None
    if spelled:
        forms.append(spelled)
    return tuple(forms)


def _known_secrets() -> list[str]:
    """The live values that must never reach an application sink, longest first.

    Read from the settings singleton at emission, so values loaded later (SMTP from the database, a
    Secret Manager database password) and rotations are covered. Only these settings: SMTP password,
    JWT signing key, the Slack client and signing secret slots, each at-rest encryption key, and the
    database URL's password. Organization credentials stored in the database (bot tokens, webhook URLs,
    per-organization Slack secrets not mirrored into settings) are not here: their callers must keep
    them out of log calls. No database or network reads happen on this path.
    """
    from app.config import parse_encryption_keys

    candidates: list[Any] = [
        getattr(settings, "smtp_password", ""),
        getattr(settings, "jwt_secret_key", ""),
        getattr(settings, "slack_client_secret", ""),
        getattr(settings, "slack_signing_secret", ""),
    ]
    raw_keys = getattr(settings, "encryption_keys", "")
    if isinstance(raw_keys, str):
        candidates += parse_encryption_keys(raw_keys)
    url = getattr(settings, "database_url", "")
    if isinstance(url, str) and url:
        candidates += _database_password_forms(url)
    eligible = {value for value in candidates if isinstance(value, str) and len(value) >= _MIN_SECRET_LEN}
    return sorted(eligible, key=len, reverse=True)


def _scrub(text: str, secrets: list[str]) -> str:
    for secret in secrets:
        text = text.replace(secret, _REDACTION)
    return text


def _clean(value: Any, secrets: list[str], depth: int = 0, path: frozenset[int] = frozenset()) -> Any:
    """A sanitized JSON-like copy: str, int, float, bool, None, and dicts/lists/tuples of them.

    Anything else becomes a type placeholder (never its ``repr``). Cycles and excessive nesting are
    cut off with fixed markers. The input is never mutated.
    """
    if isinstance(value, str):
        return _scrub(value, secrets)
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if not isinstance(value, (dict, list, tuple)):
        return f"<unsupported {type(value).__name__}>"
    if id(value) in path:
        return "<cycle>"
    if depth >= _MAX_DEPTH:
        return "<too deep>"
    path = path | {id(value)}
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for key, item in value.items():
            if isinstance(key, str) or key is None or isinstance(key, (bool, int, float)):
                name = _scrub(str(key), secrets)
            else:
                name = f"<unsupported {type(key).__name__}>"
            cleaned[name] = _clean(item, secrets, depth + 1, path)
        return cleaned
    return [_clean(item, secrets, depth + 1, path) for item in value]


def _withhold(record: logging.LogRecord, reason: Exception) -> None:
    """Replace the record's content with a fixed diagnostic; keep its level, logger and origin."""
    record.msg = f"log record withheld: it could not be sanitized (error_type={type(reason).__name__})"
    record.args = None
    record.exc_info = None
    record.exc_text = None
    record.stack_info = None
    for attribute in _STRUCTURED_ATTRIBUTES:
        record.__dict__.pop(attribute, None)


def _sanitize(record: logging.LogRecord) -> None:
    secrets = _known_secrets()
    if isinstance(record.msg, dict):
        record.msg = _clean(record.msg, secrets)
        record.args = None
    else:
        # Render once and keep that rendering: arguments are not formatted again by any sink, so what
        # was checked is exactly what every sink (and every propagated handler) emits.
        record.msg = _scrub(record.getMessage(), secrets)
        record.args = None
    if record.exc_info and not record.exc_text:
        record.exc_text = logging.Formatter().formatException(record.exc_info)
    if isinstance(record.exc_text, str) and record.exc_text:
        scrubbed = _scrub(record.exc_text, secrets)
        if scrubbed != record.exc_text:
            record.exc_text = scrubbed
            # The cached text is now authoritative; a formatter that re-renders must not see the original.
            record.exc_info = None
    if isinstance(record.stack_info, str) and record.stack_info:
        record.stack_info = _scrub(record.stack_info, secrets)
    for attribute in _STRUCTURED_ATTRIBUTES:
        if attribute in record.__dict__:
            cleaned = _clean(record.__dict__[attribute], secrets)
            if isinstance(cleaned, dict):
                record.__dict__[attribute] = cleaned
            else:
                record.__dict__.pop(attribute)


class RedactSecretsFilter(logging.Filter):
    """Sanitize an application record in place, once, before any sink formats it.

    Covers the message (a mapping message stays a mapping), fresh and cached exception text
    (chained exceptions included), stack information, and the supported structured attributes
    (``json_fields``, ``labels``, ``http_request``). Because the record itself is rewritten, sinks
    after this one, and capture or root handlers it propagates to, see the sanitized record.

    Never raises and never passes an unsafe record through: if sanitizing (or formatting the
    message) fails, the record's content is replaced by a fixed diagnostic naming the error class.
    It never logs from inside the filter.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if record.__dict__.get(_SANITIZED):
            return True
        try:
            _sanitize(record)
        except Exception as exc:
            try:
                _withhold(record, exc)
            except Exception:
                pass
        record.__dict__[_SANITIZED] = True
        return True


def is_running_on_gce() -> bool:
    """Return True if the process is running on a GCE instance."""
    try:
        req = urllib.request.Request(_GCE_METADATA_URL, headers=_METADATA_HEADERS)
        with urllib.request.urlopen(req, timeout=1) as resp:
            return resp.status == 200
    except Exception:
        return False


def get_gce_project_id() -> str:
    """Fetch the GCP project ID from the GCE metadata server."""
    req = urllib.request.Request(_GCE_METADATA_URL, headers=_METADATA_HEADERS)
    with urllib.request.urlopen(req, timeout=2) as resp:
        return resp.read().decode().strip()


def get_app_logger(name: str) -> logging.Logger:
    """The standard logger for module ``name`` inside the application hierarchy.

    ``app.services.x`` becomes ``bioaf.services.x``; names already under ``bioaf`` are kept. Installs
    no handlers: the shared configuration applies through propagation.
    """
    if name == APP_LOGGER or name.startswith(APP_LOGGER + "."):
        return logging.getLogger(name)
    if name == "app":
        return logging.getLogger(APP_LOGGER)
    if name.startswith("app."):
        name = name[len("app.") :]
    return logging.getLogger(f"{APP_LOGGER}.{name}")


# Handlers this module installed, by role ("stdout", "direct"). Only these are ever replaced or closed.
_owned: dict[str, logging.Handler] = {}


# The application record's one definition (review round 2, finding 10), read by the host collectors' policy too
# (installer/host_log_policy.py): key order, required keys, the fields key and how deep fields may nest.
_RECORD_SCHEMA = json.loads((Path(__file__).resolve().parent / "log_record_schema.json").read_text())
RECORD_KEYS: tuple[str, ...] = tuple(_RECORD_SCHEMA["keys"])
RECORD_FIELDS: str = _RECORD_SCHEMA["fields"]
RECORD_FIELDS_DEPTH: int = int(_RECORD_SCHEMA["fields_depth"])


def _within_depth(value: Any, depth: int) -> Any:
    """``value`` nested at most ``depth`` levels; a container at the limit becomes its JSON text, so a diagnostic
    deeper than the schema allows is kept (as text) instead of making the host withhold the whole record."""
    if isinstance(value, dict):
        if depth <= 0:
            return _dumps(value)
        return {key: _within_depth(item, depth - 1) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        if depth <= 0:
            return _dumps(list(value))
        return [_within_depth(item, depth - 1) for item in value]
    return value


class JsonFormatter(logging.Formatter):
    """One JSON object per record, on one physical line.

    ``time``, ``severity``, ``logger`` and ``message`` belong to the formatter; supported structured
    data (a mapping message, ``json_fields``) is nested under ``fields`` so it cannot overwrite them.
    ``json.dumps`` escapes CR, LF, other control characters and every non-ASCII character
    (including U+2028/U+2029), so a traceback or untrusted text stays inside its one record.
    """

    def format(self, record: logging.LogRecord) -> str:
        try:
            return _dumps(self._entry(record))
        except Exception as exc:
            return _dumps(
                {
                    "time": _timestamp(getattr(record, "created", None)),
                    "severity": _severity(record),
                    "logger": _safe_name(record),
                    "message": f"log record withheld: it could not be formatted (error_type={type(exc).__name__})",
                }
            )

    def _entry(self, record: logging.LogRecord) -> dict[str, Any]:
        fields: dict[str, Any] = {}
        if isinstance(record.msg, dict):
            fields.update(record.msg)
            message = ""
        else:
            message = record.getMessage()
        json_fields = getattr(record, "json_fields", None)
        if isinstance(json_fields, dict):
            fields.update(json_fields)
        entry: dict[str, Any] = {
            "time": _timestamp(record.created),
            "severity": _severity(record),
            "logger": record.name,
            "message": message,
        }
        if record.exc_info and not record.exc_text:
            record.exc_text = self.formatException(record.exc_info)
        if record.exc_text:
            entry["exception"] = record.exc_text
        if record.stack_info:
            entry["stack"] = self.formatStack(record.stack_info)
        if fields:
            # One level is the fields object itself; its contents get the rest of the schema's depth.
            bounded = {key: _within_depth(value, RECORD_FIELDS_DEPTH - 1) for key, value in fields.items()}
            entry[RECORD_FIELDS] = json.loads(_dumps(bounded))
        return {key: entry[key] for key in RECORD_KEYS if key in entry}


def _dumps(entry: dict[str, Any]) -> str:
    # allow_nan=False: NaN/Infinity are not standard JSON; such a record falls back to the diagnostic.
    return json.dumps(entry, ensure_ascii=True, allow_nan=False, default=lambda o: f"<unsupported {type(o).__name__}>")


def _timestamp(created: float | None) -> str:
    moment = (
        datetime.fromtimestamp(created, timezone.utc)
        if isinstance(created, (int, float))
        else datetime.now(timezone.utc)
    )
    return moment.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _severity(record: logging.LogRecord) -> str:
    name = getattr(record, "levelname", None)
    return name if isinstance(name, str) else "DEFAULT"


def _safe_name(record: logging.LogRecord) -> str:
    name = getattr(record, "name", None)
    return name if isinstance(name, str) else APP_LOGGER


SDK_LOGGERS = ("botocore", "boto3", "s3transfer", "urllib3")
SDK_LOGGER = f"{APP_LOGGER}.sdk"


class _SdkRecordForwarder(logging.Handler):
    """Re-log an AWS SDK record under ``bioaf.sdk`` without its message arguments, exception text or traceback."""

    def __init__(self) -> None:
        super().__init__(level=logging.WARNING)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            exc_type = record.exc_info[0] if record.exc_info else None
            logging.getLogger(SDK_LOGGER).log(
                record.levelno,
                "sdk log: logger=%s level=%s location=%s:%s exception_type=%s",
                _safe_name(record),
                record.levelname,
                os.path.basename(str(record.pathname)),
                record.lineno,
                exc_type.__name__ if exc_type is not None else "none",
            )
        except Exception:
            # Diagnostics must never fail the SDK call that logged.
            pass


def _route_sdk_loggers() -> None:
    for name in SDK_LOGGERS:
        sdk_logger = logging.getLogger(name)
        _owned.pop(f"sdk:{name}", None)
        # Any earlier forwarder goes, however it was recorded, so repeated configuration forwards once.
        for previous in [h for h in sdk_logger.handlers if isinstance(h, _SdkRecordForwarder)]:
            sdk_logger.removeHandler(previous)
            previous.close()
        forwarder = _SdkRecordForwarder()
        _owned[f"sdk:{name}"] = forwarder
        sdk_logger.addHandler(forwarder)
        # The forwarder is the only path out: no propagation to root or the last-resort handler.
        sdk_logger.propagate = False


def configure_logging(*, debug: bool) -> None:
    """Install (or replace) the application-owned stdout handler and set the application level.

    Safe to call repeatedly: the previously owned stdout handler is removed and closed, and only it.
    Handlers others attached to ``bioaf`` (capture, tests, an embedding host, a direct sink) are kept.
    The handler writes to the current ``sys.stdout``.
    """
    bioaf_logger = logging.getLogger(APP_LOGGER)
    bioaf_logger.setLevel(logging.DEBUG if debug else logging.INFO)

    stdout_handler = logging.StreamHandler(sys.stdout)
    stdout_handler.setFormatter(JsonFormatter())
    stdout_handler.addFilter(RedactSecretsFilter())
    previous = _owned.pop("stdout", None)
    if previous is not None:
        bioaf_logger.removeHandler(previous)
        previous.close()
    _owned["stdout"] = stdout_handler
    bioaf_logger.addHandler(stdout_handler)
    _route_sdk_loggers()


@dataclass(frozen=True)
class DirectSinkLimits:
    """The direct sink's fixed bounds (plan step 12). Records past a bound are dropped whole and counted.

    Sized for the backend's 1.5 GiB memory limit: at most ``max_queued_bytes`` of serialized records wait for the
    one sending thread, however long the sink stalls. A record larger than ``max_record_bytes`` (serialized) is
    never queued; stdout keeps it.
    """

    max_record_bytes: int = 256 * 1024
    max_queued_bytes: int = 8 * 1024 * 1024
    max_queued_records: int = 10_000
    # At most one loss or failure diagnostic per interval on stderr; a recovery is reported once.
    report_interval_seconds: float = 60.0


DIRECT_SINK_LIMITS = DirectSinkLimits()
_QUEUED_ATTRIBUTES = ("json_fields", "labels", "http_request")
# The record fields a snapshot keeps besides its message, exception and stack text (all charged to the buffer).
_SNAPSHOT_TEXT = ("name", "levelname", "pathname", "filename", "module", "funcName", "threadName", "processName")
# The sending thread's name, and how long a stop lets it keep sending before what is left is dropped and counted.
DIRECT_SINK_THREAD = "bioaf-direct-log-sink"
DIRECT_SINK_DRAIN_SECONDS = 1.5


class _SinkHealth:
    """Counts what the direct sink lost and reports it on stderr, rate-limited, never through ``bioaf``."""

    def __init__(self, limits: DirectSinkLimits) -> None:
        self.limits = limits
        self.lock = threading.Lock()
        self.dropped = {"oversize": 0, "queue_full": 0, "send_failed": 0, "rejected": 0, "unsent_at_stop": 0}
        self.last_failure: str | None = None
        self.failing = False
        self.reported_at = 0.0
        self.pending = False

    def drop(self, reason: str, count: int = 1, failure: str | None = None) -> None:
        with self.lock:
            self.dropped[reason] += count
            if failure:
                self.last_failure = failure
                self.failing = True
            self.pending = True

    def sent(self) -> None:
        recovered = False
        with self.lock:
            if self.failing:
                self.failing = False
                recovered = True
        if recovered:
            _sink_diagnostic("INFO", "direct log sink recovered")

    def report(self, force: bool = False) -> None:
        now = time.monotonic()
        with self.lock:
            if not self.pending or (not force and now - self.reported_at < self.limits.report_interval_seconds):
                return
            counts = " ".join(f"{k}={v}" for k, v in self.dropped.items() if v)
            failure = self.last_failure or "none"
            self.pending = False
            self.reported_at = now
        _sink_diagnostic(
            "ERROR", f"direct log sink dropped records ({counts}; last_failure={failure}); stdout has them"
        )


def _sink_diagnostic(severity: str, message: str) -> None:
    """One fixed JSON line on stderr: counts and categories only, never a record or provider text."""
    try:
        sys.stderr.write(
            _dumps(
                {"time": _timestamp(None), "severity": severity, "logger": f"{APP_LOGGER}.logging", "message": message}
            )
            + "\n"
        )
    except Exception:
        pass


class _DirectSinkQueue(logging.handlers.QueueHandler):
    """Admission into the direct sink's bounded buffer: never waits, never raises into the logging caller.

    Runs after the sanitizer (its first filter). Each admitted record is a sanitized snapshot: the rendered
    message (or mapping), exception text, stack text and the supported structured attributes, with no argument
    objects, traceback frames or request objects. Records the sending thread itself logs (an SDK warning about a
    send) are not admitted again; they stay on stdout.
    """

    def __init__(self, inner: logging.Handler, limits: DirectSinkLimits, health: _SinkHealth) -> None:
        self.bounded: queue.Queue = queue.Queue(maxsize=limits.max_queued_records)
        super().__init__(self.bounded)
        self.inner = inner
        self.limits = limits
        self.health = health
        self.closed = False
        self.queued_bytes = 0
        self.bytes_lock = threading.Lock()
        self.listener_thread: threading.Thread | None = None

    def prepare(self, record: logging.LogRecord) -> logging.LogRecord:
        snapshot = logging.makeLogRecord(
            {
                key: record.__dict__[key]
                for key in (
                    "name",
                    "levelno",
                    "levelname",
                    "pathname",
                    "filename",
                    "module",
                    "lineno",
                    "funcName",
                    "created",
                    "msecs",
                    "relativeCreated",
                    "thread",
                    "threadName",
                    "process",
                    "processName",
                    _SANITIZED,
                    *_QUEUED_ATTRIBUTES,
                )
                if key in record.__dict__
            }
        )
        snapshot.msg = _json_copy(record.msg) if isinstance(record.msg, dict) else record.getMessage()
        snapshot.args = None
        # The retained metadata is the snapshot's own JSON-safe copy: nothing the caller changes later, and nothing
        # the buffer holds that its byte count does not include.
        for key in _QUEUED_ATTRIBUTES:
            if key in snapshot.__dict__:
                snapshot.__dict__[key] = _json_copy(snapshot.__dict__[key])
        if record.exc_info and not record.exc_text:
            record.exc_text = logging.Formatter().formatException(record.exc_info)
        snapshot.exc_text = record.exc_text if isinstance(record.exc_text, str) else None
        snapshot.exc_info = None
        snapshot.stack_info = record.stack_info if isinstance(record.stack_info, str) else None
        return snapshot

    def emit(self, record: logging.LogRecord) -> None:
        if self.closed or threading.current_thread() is self.listener_thread:
            return
        try:
            snapshot = self.prepare(record)
            size = _retained_size(snapshot)
        except Exception:
            self.health.drop("oversize")
            return
        if size > self.limits.max_record_bytes:
            self.health.drop("oversize")
            return
        with self.bytes_lock:
            if self.queued_bytes + size > self.limits.max_queued_bytes:
                self.health.drop("queue_full")
                return
            self.queued_bytes += size
        snapshot.__dict__["_bioaf_queued_bytes"] = size
        try:
            self.queue.put_nowait(snapshot)
        except queue.Full:
            with self.bytes_lock:
                self.queued_bytes -= size
            self.health.drop("queue_full")


def _json_copy(value: Any) -> Any:
    """A JSON-safe deep copy (what is unsupported becomes its fixed placeholder, as in the formatter)."""
    return json.loads(_dumps({"v": value}))["v"]


def _retained_size(snapshot: logging.LogRecord) -> int:
    """Bytes of everything the snapshot retains: message, exception and stack text, the kept record fields and the
    retained metadata (labels, HTTP request, structured fields), as JSON. The provider's own serialization may
    include less; the buffer is charged for all of it."""
    retained: dict[str, Any] = {key: snapshot.__dict__.get(key) for key in _SNAPSHOT_TEXT}
    retained.update(msg=snapshot.msg, exc_text=snapshot.exc_text, stack_info=snapshot.stack_info)
    retained.update({key: snapshot.__dict__[key] for key in _QUEUED_ATTRIBUTES if key in snapshot.__dict__})
    return len(_dumps(retained).encode("utf-8"))


class _DirectSinkListener(logging.handlers.QueueListener):
    """The one sending thread: delivers each snapshot through the provider's handler and accounts for it.

    It never waits on the queue without a timeout, so a stop is seen even when the queue was full and the stop
    marker could not be queued: once the sender is free and the queue is empty (or ``DIRECT_SINK_DRAIN_SECONDS``
    after the stop, dropping and counting what is left), the thread ends and the stop returns.
    """

    def __init__(self, admission: _DirectSinkQueue) -> None:
        super().__init__(admission.queue, admission.inner, respect_handler_level=True)
        self.admission = admission
        self.stopping = threading.Event()
        self.drain_until = 0.0

    def start(self) -> None:
        self._thread = threading.Thread(target=self._monitor, name=DIRECT_SINK_THREAD, daemon=True)
        self._thread.start()
        self.admission.listener_thread = self._thread

    def _monitor(self) -> None:
        q = self.admission.bounded  # the bounded queue.Queue this listener was built over (timed waits)
        while True:
            try:
                record = q.get(timeout=0.05)
            except queue.Empty:
                if self.stopping.is_set():
                    return
                continue
            try:
                if record is self._sentinel:
                    return
                if self.stopping.is_set() and time.monotonic() >= self.drain_until:
                    self._discard(record)
                else:
                    self.handle(record)
            finally:
                q.task_done()

    def _discard(self, record: logging.LogRecord) -> None:
        admission = self.admission
        with admission.bytes_lock:
            admission.queued_bytes -= record.__dict__.pop("_bioaf_queued_bytes", 0)
        admission.health.drop("unsent_at_stop")

    def handle(self, record: logging.LogRecord) -> None:
        admission = self.admission
        size = record.__dict__.pop("_bioaf_queued_bytes", 0)
        try:
            inner = admission.inner
            if record.levelno >= inner.level:
                result = self._deliver(inner, record)
                if result.accepted:
                    admission.health.sent()
                elif result.failure == "rejected":
                    admission.health.drop("rejected", failure="rejected")
                else:
                    admission.health.drop("send_failed", failure=result.failure or "handler_error")
        except Exception as exc:
            admission.health.drop("send_failed", failure=_failure_category(exc))
        finally:
            with admission.bytes_lock:
                admission.queued_bytes -= size
            admission.health.report()

    def _deliver(self, inner, record: logging.LogRecord):
        # The one delivery contract (review round 2, finding 9): every provider handler is a DirectLogHandler.
        return inner.deliver(record)

    def stop(self) -> None:
        self.drain_until = time.monotonic() + DIRECT_SINK_DRAIN_SECONDS
        self.stopping.set()
        try:
            self.admission.bounded.put_nowait(self._sentinel)
        except queue.Full:
            pass  # seen by the timed wait instead
        thread = self._thread
        if thread is not None:
            thread.join()
        self._thread = None


def _failure_category(exc: BaseException) -> str:
    category = getattr(exc, "category", None)
    value = getattr(category, "value", category)
    return value if isinstance(value, str) and value.isidentifier() else type(exc).__name__


def _silence(handler: logging.Handler) -> None:
    """After cleanup, logging.shutdown's flush and close of this handler (and its lock) are no-ops."""
    handler.acquire = _noop_cleanup  # type: ignore[method-assign]
    handler.release = _noop_cleanup  # type: ignore[method-assign]
    handler.flush = _noop_cleanup  # type: ignore[method-assign]
    handler.close = _noop_cleanup  # type: ignore[method-assign]


def direct_sink_attached() -> bool:
    """True while an application-owned direct handler is attached (a second attach would be a no-op)."""
    current = _owned.get("direct")
    return current is not None and current in logging.getLogger(APP_LOGGER).handlers


def attach_cloud_logging(
    handler: "DirectLogHandler", *, backend: str, limits: DirectSinkLimits | None = None
) -> Callable[[], None] | None:
    """Admit a direct log handler built by the installation's LogSinkProvider; return its cleanup.

    Used only when ``BIOAF_LOG_DELIVERY=direct``. ``startup.cloud_logging`` builds ``handler`` (the provider's
    synchronous SDK handler) through the BAL, so this module holds no cloud SDK and names no project or account.
    The handler is never called on a logging caller's thread: records pass the sanitizer, then a bounded buffer
    (``DirectSinkLimits``), and one sending thread hands them to it. Stdout keeps every record. At most one direct
    sink is application-owned: while one is attached, a second handler is closed unattached and a cleanup that
    does nothing is returned. The returned cleanup stops admission, lets the sending thread drain within the
    caller's budget, closes the handler, removes only what this call installed, once, and never raises.

    The sanitizer runs before the buffer, ahead of every provider filter that derives fields (labels, HTTP request)
    from the record. Delivery stays best effort: records that are not shipped are counted and reported on stderr
    (rate-limited, counts and categories only), not replayed.
    """
    bioaf_logger = logging.getLogger(APP_LOGGER)
    if direct_sink_attached():
        try:
            handler.close()
        except Exception:
            pass
        return _noop_cleanup

    limits = limits or DIRECT_SINK_LIMITS
    health = _SinkHealth(limits)

    admission = _DirectSinkQueue(handler, limits, health)
    admission.setLevel(handler.level)
    admission.addFilter(RedactSecretsFilter())
    _guard_emit(admission)
    listener = _DirectSinkListener(admission)

    listener.start()
    _owned["direct"] = admission
    bioaf_logger.addHandler(admission)
    bioaf_logger.info("Direct log delivery enabled (backend=%s)", backend)

    def cleanup() -> None:
        if _owned.get("direct") is admission:
            del _owned["direct"]
        if admission not in bioaf_logger.handlers:
            return
        bioaf_logger.removeHandler(admission)
        admission.closed = True
        close = handler.close
        # Logging's own exit hook (logging.shutdown) takes every live handler's lock, then flushes and closes it
        # again. If this drain is abandoned at the shutdown deadline it may still hold the provider handler's lock
        # or block again, holding up process exit. Both handlers are off the logger, so this cleanup is their only
        # flush/close: later callers get no-ops, lock included.
        _silence(admission)
        handler.release_from_shutdown()  # the provider's handler and any SDK handler it owns
        try:
            listener.stop()
        except Exception:
            pass
        health.report(force=True)
        try:
            close()
        except Exception:
            pass

    return cleanup


def _noop_cleanup() -> None:
    return None


def _guard_emit(handler: logging.Handler) -> None:
    """Keep a sink's synchronous emit failure away from the logging caller.

    Writes one fixed JSON line to stderr (the error class only, never the record or the error text)
    and does not log through ``bioaf``, so it cannot recurse.
    """
    emit = handler.emit

    def guarded(record: logging.LogRecord) -> None:
        try:
            emit(record)
        except Exception as exc:
            try:
                sys.stderr.write(
                    _dumps(
                        {
                            "time": _timestamp(None),
                            "severity": "ERROR",
                            "logger": f"{APP_LOGGER}.logging",
                            "message": f"direct log sink emit failed (error_type={type(exc).__name__})",
                        }
                    )
                    + "\n"
                )
            except Exception:
                pass

    handler.emit = guarded  # type: ignore[method-assign]
