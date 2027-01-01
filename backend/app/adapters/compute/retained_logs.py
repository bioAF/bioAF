"""The retained workload log read behind System Logs: one shared reader, one source per cluster backend.

After the head pod is gone, System Logs reads the head container's output from the cluster's log service (GKE:
Cloud Logging; EKS: CloudWatch Logs). Every decision about that read lives here, in ``read_retained``: the one
absolute deadline (credentials included) and the caller's stop signal, the entry and UTF-8 byte limits applied as
each entry and each page arrives, order, blank lines, whether an entry proves it is the recorded launch's head
container, and whether the answer is complete enough to show. A source supplies only provider mechanics: it turns
the recorded launch into a scoped query (or declines when the installation does not configure one), pages through
it lazily, converts each provider entry to its text and the identity evidence the provider recorded with it, marks
each page boundary, and reports a failure as ``RetainedLogUnavailable``. A source never decides attribution or
completeness, never retries with another identity and never returns a partial prefix; any failure, bound or
missing or conflicting evidence makes the whole read unusable, so System Logs falls through to the saved copy.
"""

from __future__ import annotations

import threading
import time
from abc import ABC, abstractmethod
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import Any
from app.adapters.compute.head_pod import HEAD_CONTAINER


class RetainedLogFailure(str, Enum):
    """Why a retained read produced no usable answer. Safe to log; carries no provider text."""

    UNAVAILABLE = "unavailable"  # the service, credentials or network could not be used
    DENIED = "denied"
    INCOMPLETE = "incomplete"  # continuation broke (a repeated token, entries out of order, a failed page)
    AMBIGUOUS = "ambiguous"  # an entry does not prove it belongs to the recorded head container


class RetainedLogUnavailable(Exception):
    def __init__(self, category: RetainedLogFailure, exception_type: str | None = None) -> None:
        super().__init__(f"Retained workload log unavailable ({category.value}).")
        self.category = category
        self.exception_type = exception_type


@dataclass(frozen=True)
class RecordedLaunch:
    """What bioAF recorded about one launch, carried unchanged from the run to the source.

    ``job_uid`` binds the run and its launch to the Kubernetes Job (both recorded with it at launch); ``pod_uid`` is
    the head pod's UID when the pod was still observed. A launch with a launch id but no Job UID is inconsistent and
    is never read from a retained source.
    """

    job_name: str
    namespace: str
    run_id: int | None = None
    job_uid: str | None = None
    launch_id: str | None = None
    pod_uid: str | None = None

    @property
    def consistent(self) -> bool:
        return not (self.launch_id and not self.job_uid)


@dataclass(frozen=True)
class RetainedLogScope:
    """One immutable query scope, used for every page of one read: the recorded launch and this installation."""

    cluster: str
    location: str
    namespace: str
    job_name: str
    job_uid: str | None
    since: datetime
    container: str = HEAD_CONTAINER
    installation: str | None = None
    run_id: int | None = None
    launch_id: str | None = None
    pod_uid: str | None = None
    # Where every page is requested (the CloudWatch log group, the Cloud Logging project), decided with the scope.
    destination: str = ""


# Evidence an entry may carry, and the scope field it must equal when the scope records one.
EVIDENCE = {
    "cluster": "cluster",
    "location": "location",
    "namespace": "namespace",
    "container": "container",
    "job": "job_name",
    "job_uid": "job_uid",
    "installation": "installation",
    "project": "destination",
    "pod": None,
    "pod_uid": "pod_uid",
}


@dataclass(frozen=True)
class RetainedEntry:
    """One provider entry: its text (None when it has a payload the source cannot represent, which is skipped) and
    the identity the provider recorded with it (``EVIDENCE`` keys; a value the provider did not record is None)."""

    text: str | None
    evidence: Mapping[str, str | None]


class RetainedReadEnded(Exception):
    """Raised by a source's transport when the read's budget is spent or its caller stopped it: no further request."""


class ReadBudget:
    """The shared budget of one read, given to a source so every request it makes (each continuation included) is
    checked against it: ``remaining()`` is the seconds left, or raises ``RetainedReadEnded`` once the deadline has
    passed or the read was stopped."""

    def __init__(self, deadline: float, stop: threading.Event | None) -> None:
        self.deadline = deadline
        self.stop = stop

    def remaining(self) -> float:
        if self.stop is not None and self.stop.is_set():
            raise RetainedReadEnded("stopped")
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise RetainedReadEnded("timeout")
        return left


class _PageEnd:
    """Marks the end of one provider page, so the reader checks its deadline even when pages are empty."""

    def __repr__(self) -> str:
        return "PAGE_END"


PAGE_END = _PageEnd()


@dataclass(frozen=True)
class RetainedLogLimits:
    deadline_seconds: float
    max_entries: int
    max_bytes: int


class RetainedLogSource(ABC):
    """Provider mechanics for one cluster backend's retained container logs (blocking; run off the loop)."""

    # The evidence keys every entry of this source must carry (a provider records some identities and not others).
    proves: frozenset[str] = frozenset()

    async def prepare(self, config: Mapping[str, Any]) -> Any:
        """Acquire what ``entries`` needs before the blocking read (credentials, bounded and single-flight).

        Raises ``RetainedLogUnavailable`` when they cannot be acquired. None by default.
        """
        return None

    @abstractmethod
    def scope(self, config: Mapping[str, Any], launch: RecordedLaunch, since: datetime) -> RetainedLogScope | None:
        """The scoped query for this installation's cluster, or None when retention is not configured here."""

    @abstractmethod
    def entries(
        self,
        config: Mapping[str, Any],
        scope: RetainedLogScope,
        page_size: int,
        context: Any = None,
        budget: ReadBudget | None = None,
    ) -> Iterator[RetainedEntry | _PageEnd]:
        """Each matching entry as the provider returns it, fetching a page only when the previous one has been
        consumed, through the provider SDK's supported interface. ``PAGE_END`` follows each page where that interface
        shows pages (CloudWatch Logs); where it does not (Cloud Logging's ``list_entries`` generator), the SDK follows
        continuation itself, so the source must check ``budget`` before every request it makes (and bound each by what
        remains). Raises ``RetainedLogUnavailable`` on any failure and ``RetainedReadEnded`` when the budget ends."""


@dataclass(frozen=True)
class RetainedBinding:
    """One retained read's binding, made once before credentials are acquired (review round 2, finding 2): the
    source, an immutable copy of the configuration it was given and the scope (with its destination) it derived.
    Acquisition and every page use exactly these; nothing re-reads the installation's configuration mid-read."""

    source: RetainedLogSource
    config: Mapping[str, Any]
    scope: RetainedLogScope


@dataclass(frozen=True)
class RetainedRead:
    """The outcome of a read: the whole text, or why there is none (``text`` None)."""

    text: str | None
    outcome: str  # "complete", "empty", "unconfigured", "timeout", "stopped", "entries", "bytes" or a failure value


def _proves(entry: RetainedEntry, scope: RetainedLogScope, required: frozenset[str], pods: dict[str, str]) -> bool:
    """Whether the entry carries every identity its source records, each equal to the recorded one."""
    for key in required:
        value = entry.evidence.get(key)
        if not isinstance(value, str) or not value:
            return False
        field = EVIDENCE[key]
        expected = getattr(scope, field) if field else None
        if expected is not None and value != expected:
            return False
    pod, uid = entry.evidence.get("pod"), entry.evidence.get("pod_uid")
    if isinstance(pod, str):
        # One head pod per read, as the live head decision (``_select_head_pod``): a second pod of the same Job is
        # ambiguous, never joined to the first (review round 2, finding 4). One pod, one UID: else replayed.
        if pods and pod not in pods:
            return False
        if pods.setdefault(pod, uid or "") != (uid or ""):
            return False
    return True


def read_retained(
    source: RetainedLogSource,
    config: Mapping[str, Any],
    scope: RetainedLogScope | None,
    limits: RetainedLogLimits,
    *,
    page_size: int,
    context: Any = None,
    deadline: float | None = None,
    stop: threading.Event | None = None,
) -> RetainedRead:
    """Read the whole retained log for ``scope`` within ``limits``, or nothing.

    ``deadline`` is absolute (``time.monotonic()``) and covers the caller's earlier steps such as credentials;
    without it the read gets ``limits.deadline_seconds`` from now. It and ``stop`` are checked before every entry
    and page boundary, so a read past either stops fetching at the next page. One entry is one line, joined with its
    line ending restored; a blank entry is a blank line. Over any bound, on any failure, on any entry that does not
    prove the recorded head, past the deadline or once stopped, the read is unusable (no partial prefix).
    Blocking: run off the loop.
    """
    if scope is None:
        return RetainedRead(None, "unconfigured")
    if deadline is None:
        deadline = time.monotonic() + limits.deadline_seconds
    required = frozenset(source.proves)
    pods: dict[str, str] = {}
    lines: list[str] = []
    total = count = 0
    budget = ReadBudget(deadline, stop)
    items = source.entries(config, scope, page_size, context, budget)
    try:
        for item in items:
            if stop is not None and stop.is_set():
                return RetainedRead(None, "stopped")
            if time.monotonic() >= deadline:
                return RetainedRead(None, "timeout")
            if item is PAGE_END:
                continue
            assert isinstance(item, RetainedEntry)
            count += 1
            if count > limits.max_entries:
                return RetainedRead(None, "entries")
            if not _proves(item, scope, required, pods):
                return RetainedRead(None, RetainedLogFailure.AMBIGUOUS.value)
            if item.text is None:
                continue
            total += len(item.text.encode("utf-8")) + 1
            if total > limits.max_bytes:
                return RetainedRead(None, "bytes")
            lines.append(item.text)
    except RetainedLogUnavailable as exc:
        return RetainedRead(None, exc.category.value)
    except RetainedReadEnded as exc:
        return RetainedRead(None, str(exc) or "timeout")
    finally:
        close = getattr(items, "close", None)
        if close is not None:
            close()  # no further page is fetched once the read has its answer
    if time.monotonic() >= deadline:
        return RetainedRead(None, "timeout")
    if not lines:
        return RetainedRead(None, "empty")
    return RetainedRead("".join(f"{line}\n" for line in lines), "complete")
