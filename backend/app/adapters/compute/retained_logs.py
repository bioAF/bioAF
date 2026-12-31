"""The retained workload log read behind System Logs: one shared reader, one source per cluster backend.

After the head pod is gone, System Logs reads the head container's output from the cluster's log service (GKE:
Cloud Logging; EKS: CloudWatch Logs). Every decision about that read lives in ``read_retained``: the deadline,
the entry and UTF-8 byte limits, ordering, blank lines, and whether the answer is complete enough to show. A
source supplies only provider mechanics: it turns the recorded identity into a scoped query (or declines when the
installation does not configure one), pages through it lazily with its own continuation, converts each provider
entry to text, and reports a failure as ``RetainedLogUnavailable``. A source never decides completeness, never
retries with another identity and never returns a partial prefix; any failure or bound makes the whole read
unusable, so System Logs falls through to the saved copy.
"""

from __future__ import annotations

import time
from abc import ABC, abstractmethod
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import Any


class RetainedLogFailure(str, Enum):
    """Why a retained read produced no usable answer. Safe to log; carries no provider text."""

    UNAVAILABLE = "unavailable"  # the service, credentials or network could not be used
    DENIED = "denied"
    INCOMPLETE = "incomplete"  # continuation broke (a repeated token, a page that failed after others)
    AMBIGUOUS = "ambiguous"  # an entry does not prove it belongs to the recorded head container


class RetainedLogUnavailable(Exception):
    def __init__(self, category: RetainedLogFailure, exception_type: str | None = None) -> None:
        super().__init__(f"Retained workload log unavailable ({category.value}).")
        self.category = category
        self.exception_type = exception_type


@dataclass(frozen=True)
class RetainedLogScope:
    """One immutable query scope, used for every page of one read."""

    cluster: str
    location: str
    namespace: str
    job_name: str
    job_uid: str | None
    since: datetime
    container: str = "pipeline"


@dataclass(frozen=True)
class RetainedLogLimits:
    deadline_seconds: float
    max_entries: int
    max_bytes: int


class RetainedLogSource(ABC):
    """Provider mechanics for one cluster backend's retained container logs (blocking; run off the loop)."""

    async def prepare(self, config: Mapping[str, Any]) -> Any:
        """Acquire what ``entries`` needs before the blocking read (credentials, bounded and single-flight).

        Raises ``RetainedLogUnavailable`` when they cannot be acquired. None by default.
        """
        return None

    @abstractmethod
    def scope(
        self, config: Mapping[str, Any], job_name: str, namespace: str, job_uid: str | None, since: datetime
    ) -> RetainedLogScope | None:
        """The scoped query for this installation's cluster, or None when retention is not configured here."""

    @abstractmethod
    def entries(
        self, config: Mapping[str, Any], scope: RetainedLogScope, page_size: int, context: Any = None
    ) -> Iterator[str | None]:
        """Each matching entry's text, oldest first, across every page (None for an entry with no text payload
        the source cannot represent, which is skipped). Raises ``RetainedLogUnavailable`` on any failure."""


@dataclass(frozen=True)
class RetainedRead:
    """The outcome of a read: the whole text, or why there is none (``text`` None)."""

    text: str | None
    outcome: str  # "complete", "empty", "unconfigured", "timeout", "entries", "bytes" or a RetainedLogFailure value


def read_retained(
    source: RetainedLogSource,
    config: Mapping[str, Any],
    scope: RetainedLogScope | None,
    limits: RetainedLogLimits,
    *,
    page_size: int,
    context: Any = None,
) -> RetainedRead:
    """Read the whole retained log for ``scope`` within ``limits``, or nothing.

    One entry is one line, joined with its line ending restored; a blank entry is a blank line. Over any bound,
    on any failure or past the deadline the read is unusable (no partial prefix). Blocking: run off the loop.
    """
    if scope is None:
        return RetainedRead(None, "unconfigured")
    deadline = time.monotonic() + limits.deadline_seconds
    lines: list[str] = []
    total = 0
    try:
        for count, text in enumerate(source.entries(config, scope, page_size, context), start=1):
            if time.monotonic() >= deadline:
                return RetainedRead(None, "timeout")
            if count > limits.max_entries:
                return RetainedRead(None, "entries")
            if text is None:
                continue
            total += len(text.encode("utf-8")) + 1
            if total > limits.max_bytes:
                return RetainedRead(None, "bytes")
            lines.append(text)
    except RetainedLogUnavailable as exc:
        return RetainedRead(None, exc.category.value)
    if time.monotonic() >= deadline:
        return RetainedRead(None, "timeout")
    if not lines:
        return RetainedRead(None, "empty")
    return RetainedRead("".join(f"{line}\n" for line in lines), "complete")
