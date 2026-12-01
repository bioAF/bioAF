"""Outbound HTTP request policy: bounded attempts, retry delays, and budgets.

One ``send`` runs a single logical request under a named ``RequestPolicy``. It
owns attempt counting, the delay before a retry (a valid ``Retry-After``
hint, else bounded exponential backoff with jitter), and the operation's
deadline. Callers own everything else: authentication, redirects and trust,
what a final failure means ([], None, a partial result, an error), and any
quota wait, which they plug in through ``before_dispatch`` so it runs before
every attempt.

Only idempotent methods are ever retried; a POST under any policy is sent
once. Logs carry the caller's label, attempt counts, status or exception
class, and waits, never URLs (they can carry credentials) or bodies.
"""

from __future__ import annotations

import asyncio
import gzip
import logging
import math
import random
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any, Protocol

import httpx

logger = logging.getLogger("bioaf.http")


class Clock(Protocol):
    def monotonic(self) -> float: ...

    def wall(self) -> datetime: ...

    async def sleep(self, seconds: float) -> None: ...


class SystemClock:
    def monotonic(self) -> float:
        return time.monotonic()

    def wall(self) -> datetime:
        return datetime.now(UTC)

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)


SYSTEM_CLOCK = SystemClock()


class BudgetExhausted(TimeoutError):
    """The operation's deadline passed before a request could be sent or completed."""


class BodyRejected(Exception):
    """A bounded read refused a successful response's body. Terminal: the same
    payload is not requested again. ``reason`` is a fixed, log-safe code."""

    reason = "body_rejected"


class BodyTooLarge(BodyRejected):
    """The body (declared or as read) exceeds the read's byte cap."""

    reason = "too_large"


class UnsupportedContentEncoding(BodyRejected):
    """The body is encoded (compressed); bounded reads accept identity bodies only."""

    reason = "encoding_unsupported"


# A retry hint longer than a day is treated as malformed rather than obeyed.
MAX_RETRY_HINT_SECONDS = 86_400.0


@dataclass(frozen=True)
class RequestPolicy:
    name: str
    max_attempts: int = 1
    retry_statuses: frozenset[int] = frozenset()
    retry_exceptions: tuple[type[Exception], ...] = ()
    # Bounds the computed backoff only. A provider's own retry hint is never
    # shortened; if it does not fit the remaining budget the operation ends.
    base_delay: float = 1.0
    max_delay: float = 8.0
    # The operation budget when the caller supplies no deadline: it bounds
    # waits, retries, and the request in flight. None adds no deadline.
    budget_seconds: float | None = 60.0
    retry_methods: frozenset[str] = field(default=frozenset({"GET", "HEAD"}))


_TRANSIENT_STATUSES = frozenset({429, 502, 503, 504})

# Literature Source reads: three attempts, connect and read failures included.
SOURCE_READ = RequestPolicy(
    name="source_read",
    max_attempts=3,
    retry_statuses=_TRANSIENT_STATUSES,
    retry_exceptions=(httpx.ConnectError, httpx.ConnectTimeout, httpx.ReadTimeout, httpx.RemoteProtocolError),
    budget_seconds=180.0,
)
# Hosted model listing: a 300 s read timeout is not worth repeating for a list
# that has a built-in fallback, so only connect failures and statuses retry.
MODEL_LIST_READ = RequestPolicy(
    name="model_list_read",
    max_attempts=3,
    retry_statuses=_TRANSIENT_STATUSES,
    retry_exceptions=(httpx.ConnectError, httpx.ConnectTimeout, httpx.RemoteProtocolError),
    budget_seconds=30.0,
)
# Public metadata reads (nf-core registry, pipeline schemas, GEO/ENA text):
# three attempts within a short budget; callers keep their own fallbacks.
METADATA_READ = RequestPolicy(
    name="metadata_read",
    max_attempts=3,
    retry_statuses=_TRANSIENT_STATUSES,
    retry_exceptions=(httpx.ConnectError, httpx.ConnectTimeout, httpx.ReadTimeout, httpx.RemoteProtocolError),
    budget_seconds=90.0,
)
# Slack notification posts. POST is opted in deliberately: delivery is
# at-least-once (owner decision 2026-11-09), so a send that may have reached
# Slack is retried and a channel can occasionally see a duplicate.
SLACK_DELIVERY = RequestPolicy(
    name="slack_delivery",
    max_attempts=3,
    retry_statuses=frozenset({429, 500, 502, 503, 504}),
    retry_exceptions=(
        httpx.ConnectError,
        httpx.ConnectTimeout,
        httpx.ReadTimeout,
        httpx.ReadError,
        httpx.WriteError,
        httpx.RemoteProtocolError,
    ),
    base_delay=2.0,
    max_delay=8.0,
    budget_seconds=60.0,
    retry_methods=frozenset({"POST"}),
)
# Paid inference and other non-repeatable requests: exactly one attempt, and
# no operation budget, so the clients' own long read timeouts still apply.
SINGLE_ATTEMPT = RequestPolicy(name="single_attempt", budget_seconds=None)


def parse_retry_after(value: str | None, *, now: datetime) -> float | None:
    """Seconds to wait from a ``Retry-After`` value (delay-seconds or an HTTP
    date), or None when it is missing or unusable. A past date means zero; a
    wait beyond MAX_RETRY_HINT_SECONDS (or one that overflows) is unusable."""
    if value is None:
        return None
    text = value.strip()
    if not text:
        return None
    if text.isdigit():
        seconds = float(text)
        return seconds if math.isfinite(seconds) and seconds <= MAX_RETRY_HINT_SECONDS else None
    try:
        number = float(text)
    except ValueError:
        number = None
    if number is not None:
        # Fractional, negative, or non-finite numbers are not delay-seconds.
        return None
    try:
        when = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    seconds = (when - now).total_seconds()
    if not math.isfinite(seconds) or seconds > MAX_RETRY_HINT_SECONDS:
        return None
    return max(0.0, seconds)


def _backoff(policy: RequestPolicy, failed_attempts: int, rng: Callable[[], float]) -> float:
    ceiling = min(policy.max_delay, policy.base_delay * 2 ** (failed_attempts - 1))
    return ceiling * (0.5 + 0.5 * rng())


async def fetch_text(url: str, *, label: str, timeout: float | httpx.Timeout = 30.0) -> str:
    """GET ``url`` under METADATA_READ, following redirects, and return its text,
    gunzipping a ``.gz`` URL's payload. Raises the final HTTP or transport
    error; whether that means "no data" is the caller's decision. Buffered:
    not for large downloads, and not a trusted-download boundary."""
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
        response = await read(client, url, policy=METADATA_READ, label=label)
        response.raise_for_status()
        if url.lower().endswith(".gz"):
            return gzip.decompress(response.content).decode("utf-8", errors="replace")
        return response.text


async def read(
    client: httpx.AsyncClient, url: str, *, policy: RequestPolicy, label: str, **kwargs: Any
) -> httpx.Response:
    """A GET under ``policy`` on the application's request clock."""
    from app.services import request_pacing

    return await send(client, "GET", url, policy=policy, label=label, clock=request_pacing.registry().clock, **kwargs)


async def send(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    policy: RequestPolicy,
    label: str,
    clock: Clock = SYSTEM_CLOCK,
    deadline: float | None = None,
    before_dispatch: Callable[[float | None], Awaitable[Any]] | None = None,
    on_throttle: Callable[[float], None] | None = None,
    retry_response: Callable[[httpx.Response], bool] | None = None,
    rng: Callable[[], float] = random.random,
    max_bytes: int | None = None,
    **request_kwargs: Any,
) -> httpx.Response:
    """Send one logical request under ``policy``.

    Returns the final response, retried or not; raises the final transport
    exception. ``deadline`` is a ``clock.monotonic()`` instant; a wait that
    would end past it is not started, and a request still in flight at it is
    abandoned with BudgetExhausted. ``before_dispatch(deadline)`` runs before
    every attempt (quota). ``on_throttle(seconds)`` reports each 429's wait so
    a shared quota can cool down. ``retry_response(response)`` lets a caller
    mark a protocol-level transient failure in an otherwise successful
    response (Slack's HTTP 200 ``ok: false``) as retryable.

    ``max_bytes`` makes each attempt a bounded read: it asks for an identity
    body, rejects any other Content-Encoding before reading, and admits a
    successful body only up to ``max_bytes`` (BodyTooLarge otherwise, no
    retry). It never follows redirects, whatever the client's setting, and
    refuses ``follow_redirects=True`` and any httpx auth flow (client or
    per-call ``auth``) before sending: credentials go in headers or params,
    so every attempt is exactly one request. The body read belongs to the attempt,
    so a read that fails mid-body is retried from byte zero and the deadline
    covers it. A non-success response, a 3xx included, comes back with its
    body unread and closed."""
    if max_bytes is not None:
        _check_bounded_request(client, label, request_kwargs)
    started = clock.monotonic()
    if deadline is None and policy.budget_seconds is not None:
        deadline = started + policy.budget_seconds
    retryable_method = method.upper() in policy.retry_methods
    max_attempts = policy.max_attempts if retryable_method else 1
    attempt = 0
    while True:
        attempt += 1
        if deadline is not None and clock.monotonic() >= deadline:
            raise BudgetExhausted(f"{label}: budget exhausted before attempt {attempt}")
        if before_dispatch is not None:
            await before_dispatch(deadline)
            # The quota wait may have used the rest of the budget.
            if deadline is not None and clock.monotonic() >= deadline:
                raise BudgetExhausted(f"{label}: budget exhausted waiting for quota")
        reason: str
        try:
            # The method helper (client.get, client.post) rather than client.request,
            # so callers' existing client doubles keep working.
            if max_bytes is None:
                method_helper = getattr(client, method.lower())
                dispatch = lambda: method_helper(url, **request_kwargs)  # noqa: E731
            else:
                dispatch = lambda: _bounded_dispatch(client, method, url, max_bytes, request_kwargs)  # noqa: E731
            response = await _within(dispatch, deadline, clock, label)
        except policy.retry_exceptions as exc:
            if attempt >= max_attempts:
                _log_final(label, policy, attempt, type(exc).__name__, started, clock)
                raise
            reason = type(exc).__name__
            delay = _backoff(policy, attempt, rng)
            if deadline is not None and clock.monotonic() + delay > deadline:
                _log_final(label, policy, attempt, reason, started, clock)
                raise
        else:
            status = response.status_code
            hint = None
            if status == 429:
                hint = parse_retry_after(response.headers.get("Retry-After"), now=clock.wall())
            if status not in policy.retry_statuses and not (retry_response is not None and retry_response(response)):
                return response
            delay = hint if hint is not None else _backoff(policy, attempt, rng)
            if status == 429 and on_throttle is not None:
                on_throttle(delay)
            reason = f"status={status}"
            if attempt >= max_attempts or (deadline is not None and clock.monotonic() + delay > deadline):
                _log_final(label, policy, attempt, reason, started, clock)
                return response
            await response.aclose()
        logger.info(
            "http retry: label=%s policy=%s attempt=%d/%d reason=%s wait=%.2fs",
            label,
            policy.name,
            attempt,
            max_attempts,
            reason,
            delay,
        )
        await clock.sleep(delay)


def _check_bounded_request(client: httpx.AsyncClient, label: str, request_kwargs: dict[str, Any]) -> None:
    """Refuse, before anything is sent, what would let httpx read a body or send
    a request outside the cap and the quota hook: following redirects (each
    hop's body is read in full), any auth flow (a challenge body can be read
    and further requests sent) and response event hooks (they run inside
    client.send and can read the body). Bounded reads carry credentials in
    headers or params instead."""
    if request_kwargs.get("follow_redirects"):
        raise ValueError(f"{label}: a bounded read cannot follow redirects")
    if request_kwargs.get("auth") is not None or getattr(client, "auth", None) is not None:
        raise ValueError(
            f"{label}: a bounded read cannot use an httpx auth flow; send credentials in headers or params"
        )
    hooks = getattr(client, "event_hooks", None) or {}
    if hooks.get("response"):
        raise ValueError(f"{label}: a bounded read cannot run on a client with response event hooks")


async def _bounded_dispatch(
    client: httpx.AsyncClient, method: str, url: str, max_bytes: int, request_kwargs: dict[str, Any]
) -> httpx.Response:
    """One attempt of a bounded read. Returns a fully read response (empty body
    for a non-success status); the streamed response is always closed."""
    kwargs = dict(request_kwargs)
    kwargs.pop("follow_redirects", None)  # refused as True in send(); never inherited from the client
    kwargs.pop("auth", None)  # refused in send()
    headers = httpx.Headers(kwargs.pop("headers", None))
    headers["Accept-Encoding"] = "identity"
    request = client.build_request(method, url, headers=headers, **kwargs)
    # Redirects are never followed: httpx reads every hop's body in full, outside
    # this cap. A 3xx comes back unread like any other non-success status.
    response = await client.send(request, stream=True, follow_redirects=False, auth=None)
    try:
        if not response.is_success:
            return httpx.Response(response.status_code, headers=response.headers, request=request)
        encoding = response.headers.get("Content-Encoding")
        if encoding is not None and encoding.strip().lower() not in ("", "identity"):
            raise UnsupportedContentEncoding(f"content-encoding {encoding!r} is not accepted")
        declared = response.headers.get("Content-Length")
        if declared is not None and declared.strip().isdigit() and int(declared) > max_bytes:
            raise BodyTooLarge(f"declared length exceeds {max_bytes} bytes")
        body = bytearray()
        # Raw bytes: no decoder runs, so the count is exactly what is retained.
        async for chunk in response.aiter_raw():
            if len(body) + len(chunk) > max_bytes:
                raise BodyTooLarge(f"body exceeds {max_bytes} bytes")
            body += chunk
        content_headers = {k: v for k, v in response.headers.items() if k.lower() not in _FRAMING_HEADERS}
        return httpx.Response(response.status_code, headers=content_headers, content=bytes(body), request=request)
    finally:
        await response.aclose()


# Describe the wire framing of the streamed original, not the admitted body.
_FRAMING_HEADERS = frozenset({"content-length", "transfer-encoding", "content-encoding"})


async def _within(
    dispatch: Callable[[], Awaitable[httpx.Response]], deadline: float | None, clock: Clock, label: str
) -> httpx.Response:
    """Start one dispatch only if the deadline has not been reached, and abandon it there."""
    if deadline is None:
        return await dispatch()
    remaining = deadline - clock.monotonic()
    if remaining <= 0:
        raise BudgetExhausted(f"{label}: budget exhausted before dispatch")
    try:
        async with asyncio.timeout(remaining) as scope:
            return await dispatch()
    except TimeoutError:
        if scope.expired():
            logger.warning("http request abandoned at its deadline: label=%s", label)
            raise BudgetExhausted(f"{label}: budget exhausted in flight") from None
        raise


def _log_final(label: str, policy: RequestPolicy, attempts: int, reason: str, started: float, clock: Clock) -> None:
    logger.warning(
        "http request ended unsuccessfully: label=%s policy=%s attempts=%d reason=%s elapsed=%.2fs",
        label,
        policy.name,
        attempts,
        reason,
        clock.monotonic() - started,
    )
