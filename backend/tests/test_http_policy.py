"""The shared outbound request policy: bounded attempts, retry delays, budgets.

Driven through a real httpx client with a MockTransport and a deterministic
clock; no wall-clock sleeps decide any outcome.
"""

from __future__ import annotations

import asyncio
import math
from datetime import timedelta
from email.utils import format_datetime

import httpx
import pytest

from app.services import http_policy
from app.services.http_policy import MODEL_LIST_READ, SINGLE_ATTEMPT, SOURCE_READ, parse_retry_after, send
from tests.support.request_clock import AutoClock, ManualClock


class Upstream:
    """A scripted upstream: each request consumes the next step."""

    def __init__(self, clock, steps):
        self.clock = clock
        self.steps = list(steps)
        self.dispatched: list[float] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.dispatched.append(self.clock.monotonic())
        step = self.steps.pop(0) if len(self.steps) > 1 else self.steps[0]
        if isinstance(step, BaseException):
            raise step
        return step

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self.handler))


def _ok():
    return httpx.Response(200, json={"ok": True})


# --- Retry-After --------------------------------------------------------------


def test_retry_after_seconds_and_dates():
    clock = ManualClock()
    now = clock.wall()
    assert parse_retry_after("7", now=now) == 7.0
    assert parse_retry_after(" 0 ", now=now) == 0.0
    assert parse_retry_after(format_datetime(now + timedelta(seconds=30), usegmt=True), now=now) == 30.0
    # An HTTP date already past means "now", not a negative wait.
    assert parse_retry_after(format_datetime(now - timedelta(seconds=30), usegmt=True), now=now) == 0.0


@pytest.mark.parametrize("value", [None, "", "-3", "soon", "1e400", "nan", "inf", "3.5.1", "Mon, 99 Foo 2026"])
def test_unusable_retry_after_values_are_ignored(value):
    assert parse_retry_after(value, now=ManualClock().wall()) is None


# --- Retries --------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_transient_status_is_retried_then_recovers():
    clock = AutoClock()
    upstream = Upstream(clock, [httpx.Response(503), httpx.Response(502), _ok()])
    async with upstream.client() as client:
        resp = await send(client, "GET", "https://x.test/a", policy=SOURCE_READ, clock=clock, label="t")
    assert resp.status_code == 200
    assert len(upstream.dispatched) == 3
    # Bounded exponential backoff with jitter: each wait is within [base/2, base] of its step.
    gaps = [b - a for a, b in zip(upstream.dispatched, upstream.dispatched[1:])]
    assert SOURCE_READ.base_delay / 2 <= gaps[0] <= SOURCE_READ.base_delay
    assert SOURCE_READ.base_delay <= gaps[1] <= 2 * SOURCE_READ.base_delay


@pytest.mark.asyncio
async def test_retries_are_bounded_and_the_last_response_is_returned():
    clock = AutoClock()
    upstream = Upstream(clock, [httpx.Response(503)])
    async with upstream.client() as client:
        resp = await send(client, "GET", "https://x.test/a", policy=SOURCE_READ, clock=clock, label="t")
    assert resp.status_code == 503
    assert len(upstream.dispatched) == SOURCE_READ.max_attempts == 3


@pytest.mark.asyncio
async def test_a_transient_exception_is_retried_and_the_last_one_raised():
    clock = AutoClock()
    upstream = Upstream(clock, [httpx.ConnectError("refused")])
    async with upstream.client() as client:
        with pytest.raises(httpx.ConnectError):
            await send(client, "GET", "https://x.test/a", policy=SOURCE_READ, clock=clock, label="t")
    assert len(upstream.dispatched) == 3


@pytest.mark.parametrize("status", [400, 401, 403, 404, 500])
@pytest.mark.asyncio
async def test_non_transient_statuses_are_not_retried(status):
    clock = AutoClock()
    upstream = Upstream(clock, [httpx.Response(status)])
    async with upstream.client() as client:
        resp = await send(client, "GET", "https://x.test/a", policy=SOURCE_READ, clock=clock, label="t")
    assert resp.status_code == status
    assert len(upstream.dispatched) == 1


@pytest.mark.asyncio
async def test_a_post_never_acquires_retries_from_a_read_policy():
    clock = AutoClock()
    upstream = Upstream(clock, [httpx.Response(503)])
    async with upstream.client() as client:
        resp = await send(client, "POST", "https://x.test/a", policy=SOURCE_READ, clock=clock, label="t", json={})
    assert resp.status_code == 503
    assert len(upstream.dispatched) == 1


@pytest.mark.parametrize("method", ["GET", "POST"])
@pytest.mark.asyncio
async def test_the_single_attempt_policy_sends_once(method):
    clock = AutoClock()
    upstream = Upstream(clock, [httpx.ConnectError("refused")])
    async with upstream.client() as client:
        with pytest.raises(httpx.ConnectError):
            await send(client, method, "https://x.test/a", policy=SINGLE_ATTEMPT, clock=clock, label="t")
    assert len(upstream.dispatched) == 1


@pytest.mark.asyncio
async def test_model_list_reads_do_not_retry_a_read_timeout():
    clock = AutoClock()
    upstream = Upstream(clock, [httpx.ReadTimeout("slow")])
    async with upstream.client() as client:
        with pytest.raises(httpx.ReadTimeout):
            await send(client, "GET", "https://x.test/a", policy=MODEL_LIST_READ, clock=clock, label="t")
    assert len(upstream.dispatched) == 1


# --- Retry hints and budgets ------------------------------------------------------


@pytest.mark.asyncio
async def test_a_429_retry_hint_is_honored_exactly():
    clock = AutoClock()
    upstream = Upstream(clock, [httpx.Response(429, headers={"Retry-After": "20"}), _ok()])
    throttled: list[float] = []
    async with upstream.client() as client:
        resp = await send(
            client, "GET", "https://x.test/a", policy=SOURCE_READ, clock=clock, label="t", on_throttle=throttled.append
        )
    assert resp.status_code == 200
    assert upstream.dispatched[1] - upstream.dispatched[0] == 20.0
    assert throttled == [20.0]


@pytest.mark.asyncio
async def test_an_http_date_retry_hint_is_honored():
    clock = AutoClock()
    when = format_datetime(clock.wall() + timedelta(seconds=12), usegmt=True)
    upstream = Upstream(clock, [httpx.Response(429, headers={"Retry-After": when}), _ok()])
    async with upstream.client() as client:
        await send(client, "GET", "https://x.test/a", policy=SOURCE_READ, clock=clock, label="t")
    assert upstream.dispatched[1] - upstream.dispatched[0] == 12.0


@pytest.mark.parametrize("hint", ["-1", "garbage", "nan"])
@pytest.mark.asyncio
async def test_a_malformed_retry_hint_falls_back_to_backoff(hint):
    clock = AutoClock()
    upstream = Upstream(clock, [httpx.Response(429, headers={"Retry-After": hint}), _ok()])
    throttled: list[float] = []
    async with upstream.client() as client:
        resp = await send(
            client, "GET", "https://x.test/a", policy=SOURCE_READ, clock=clock, label="t", on_throttle=throttled.append
        )
    assert resp.status_code == 200
    gap = upstream.dispatched[1] - upstream.dispatched[0]
    assert SOURCE_READ.base_delay / 2 <= gap <= SOURCE_READ.base_delay
    assert throttled == [pytest.approx(gap)]


@pytest.mark.asyncio
async def test_a_hint_beyond_the_remaining_budget_ends_the_operation_without_another_request():
    clock = AutoClock()
    upstream = Upstream(clock, [httpx.Response(429, headers={"Retry-After": "90"}), _ok()])
    async with upstream.client() as client:
        resp = await send(
            client, "GET", "https://x.test/a", policy=SOURCE_READ, clock=clock, label="t", deadline=clock.now + 60
        )
    # Never capped downward into an early retry: the 429 is the outcome.
    assert resp.status_code == 429
    assert len(upstream.dispatched) == 1
    assert clock.slept == []


@pytest.mark.asyncio
async def test_backoff_beyond_the_budget_ends_the_operation():
    clock = AutoClock()
    upstream = Upstream(clock, [httpx.Response(503), _ok()])
    async with upstream.client() as client:
        resp = await send(
            client, "GET", "https://x.test/a", policy=SOURCE_READ, clock=clock, label="t", deadline=clock.now + 0.1
        )
    assert resp.status_code == 503
    assert len(upstream.dispatched) == 1


@pytest.mark.asyncio
async def test_an_expired_budget_sends_nothing():
    clock = AutoClock()
    upstream = Upstream(clock, [_ok()])
    async with upstream.client() as client:
        with pytest.raises(http_policy.BudgetExhausted):
            await send(
                client, "GET", "https://x.test/a", policy=SOURCE_READ, clock=clock, label="t", deadline=clock.now - 1
            )
    assert upstream.dispatched == []


@pytest.mark.asyncio
async def test_quota_is_acquired_before_every_attempt():
    clock = AutoClock()
    upstream = Upstream(clock, [httpx.Response(503), httpx.Response(503), _ok()])
    acquired: list[float] = []

    async def before_dispatch(deadline):
        acquired.append(clock.monotonic())

    async with upstream.client() as client:
        await send(
            client,
            "GET",
            "https://x.test/a",
            policy=SOURCE_READ,
            clock=clock,
            label="t",
            before_dispatch=before_dispatch,
        )
    assert acquired == upstream.dispatched


@pytest.mark.asyncio
async def test_cancellation_during_backoff_sends_no_later_request():
    clock = ManualClock()
    upstream = Upstream(clock, [httpx.Response(503), _ok()])
    async with upstream.client() as client:
        task = asyncio.create_task(send(client, "GET", "https://x.test/a", policy=SOURCE_READ, clock=clock, label="t"))
        await clock.settle()
        assert clock.sleeping == 1
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await clock.advance(60)
    assert len(upstream.dispatched) == 1


@pytest.mark.asyncio
async def test_retry_diagnostics_are_safe(caplog):
    caplog.set_level("DEBUG", logger="bioaf")
    clock = AutoClock()
    upstream = Upstream(clock, [httpx.Response(429, headers={"Retry-After": "2"}), httpx.ConnectError("SYNTH-RAW")])
    async with upstream.client() as client:
        with pytest.raises(httpx.ConnectError):
            await send(
                client,
                "GET",
                "https://x.test/a?api_key=SYNTH-KEY",
                policy=SOURCE_READ,
                clock=clock,
                label="pubmed.esearch",
            )
    assert "SYNTH" not in caplog.text and "x.test" not in caplog.text
    assert "pubmed.esearch" in caplog.text
    assert "status=429" in caplog.text and "ConnectError" in caplog.text
    assert "attempts=3" in caplog.text


def test_named_policies_are_bounded():
    for policy in (SOURCE_READ, MODEL_LIST_READ, SINGLE_ATTEMPT):
        assert 1 <= policy.max_attempts <= 3
        assert math.isfinite(policy.max_delay)
    assert SINGLE_ATTEMPT.max_attempts == 1


# --- Review of 5dde62e4: deadlines bound the request in flight -------------------------


def _slow_client(seconds: float) -> httpx.AsyncClient:
    async def slow(request):
        await asyncio.sleep(seconds)
        return httpx.Response(200, json={"ok": True})

    return httpx.AsyncClient(transport=httpx.MockTransport(slow), timeout=5.0)


@pytest.mark.asyncio
async def test_a_request_in_flight_is_cut_off_at_the_operation_deadline():
    import time

    policy = http_policy.RequestPolicy(name="short", budget_seconds=0.01)
    started = time.monotonic()
    async with _slow_client(0.5) as client:
        with pytest.raises(http_policy.BudgetExhausted):
            await send(client, "GET", "https://x.test/a", policy=policy, label="t")
    assert time.monotonic() - started < 0.3


@pytest.mark.asyncio
async def test_single_attempt_requests_have_no_operation_budget():
    """Paid inference keeps its own long client timeouts; the policy adds no deadline."""
    assert SINGLE_ATTEMPT.budget_seconds is None
    async with _slow_client(0.05) as client:
        resp = await send(client, "POST", "https://x.test/a", policy=SINGLE_ATTEMPT, label="t", json={})
    assert resp.status_code == 200


@pytest.mark.asyncio
async def test_an_explicit_deadline_still_bounds_a_single_attempt():
    import time

    async with _slow_client(0.5) as client:
        with pytest.raises(http_policy.BudgetExhausted):
            await send(
                client,
                "POST",
                "https://x.test/a",
                policy=SINGLE_ATTEMPT,
                label="t",
                deadline=time.monotonic() + 0.01,
                json={},
            )


@pytest.mark.parametrize("value", ["9" * 400, "86401", "999999999"])
def test_unbounded_or_absurd_numeric_hints_are_ignored(value):
    assert parse_retry_after(value, now=ManualClock().wall()) is None


def test_a_far_future_date_hint_is_ignored():
    clock = ManualClock()
    far = format_datetime(clock.wall() + timedelta(days=30), usegmt=True)
    assert parse_retry_after(far, now=clock.wall()) is None


@pytest.mark.asyncio
async def test_nothing_is_sent_when_the_quota_wait_ends_at_the_deadline():
    clock = ManualClock()
    upstream = Upstream(clock, [_ok()])

    async def wait_until_deadline(deadline):
        await clock.sleep(deadline - clock.monotonic())

    async with upstream.client() as client:
        task = asyncio.create_task(
            send(
                client,
                "GET",
                "https://x.test/a",
                policy=SOURCE_READ,
                clock=clock,
                label="t",
                deadline=clock.now + 1.0,
                before_dispatch=wait_until_deadline,
            )
        )
        await clock.settle()
        await clock.advance(1.0)
        with pytest.raises(http_policy.BudgetExhausted):
            await task
    assert upstream.dispatched == []


@pytest.mark.asyncio
async def test_a_source_hint_of_an_hour_holds_other_callers_for_the_full_hour():
    from app.services import request_pacing

    clock = ManualClock()
    registry = request_pacing.reset(clock)
    upstream = Upstream(clock, [httpx.Response(429, headers={"Retry-After": "3600"}), _ok()])
    pacer = registry.pacer("bucket")

    async def acquire(deadline):
        await pacer.acquire(0.0, deadline)

    async with upstream.client() as client:
        first = await send(
            client,
            "GET",
            "https://x.test/a",
            policy=SOURCE_READ,
            clock=clock,
            label="t",
            before_dispatch=acquire,
            on_throttle=pacer.cool_down,
        )
        assert first.status_code == 429  # 3600 s exceeds this operation's budget
        task = asyncio.create_task(
            send(
                client,
                "GET",
                "https://x.test/a",
                policy=SOURCE_READ,
                clock=clock,
                label="t",
                deadline=clock.now + 7200,
                before_dispatch=acquire,
                on_throttle=pacer.cool_down,
            )
        )
        await clock.settle()
        await clock.advance(3599.0)
        assert len(upstream.dispatched) == 1
        await clock.advance(1.0)
        assert (await task).status_code == 200
    assert upstream.dispatched[1] - upstream.dispatched[0] == pytest.approx(3600.0)


# --- Bounded body reads -------------------------------------------------------------
#
# ``send(..., max_bytes=N)`` reads a successful body as a stream and admits at most N
# bytes of it, inside the same attempt, retry and deadline rules as any other request.
# Bodies here arrive in chunks so admission and cleanup are observable mid-stream.


class ChunkedBody(httpx.AsyncByteStream):
    """A response body delivered chunk by chunk; records what was read and closure."""

    def __init__(self, chunks, *, fail_after=None, delay=0.0):
        self.chunks = list(chunks)
        self.fail_after = fail_after
        self.delay = delay
        self.yielded = 0
        self.closed = False

    async def __aiter__(self):
        for i, chunk in enumerate(self.chunks):
            if self.fail_after is not None and i == self.fail_after:
                raise httpx.ReadTimeout("stalled mid-body")
            if self.delay:
                await asyncio.sleep(self.delay)
            self.yielded += 1
            yield chunk

    async def aclose(self):
        self.closed = True


def _streamed(body: ChunkedBody, status=200, headers=None):
    return httpx.Response(status, headers=headers or {}, stream=body)


class StreamUpstream(Upstream):
    """Like Upstream, but also records each request's headers."""

    def __init__(self, clock, steps):
        super().__init__(clock, steps)
        self.requests: list[httpx.Request] = []

    def handler(self, request):
        self.requests.append(request)
        return super().handler(request)


async def _bounded(upstream, max_bytes, **kwargs):
    async with upstream.client() as client:
        return await send(
            client,
            "GET",
            "https://x.test/a",
            policy=SOURCE_READ,
            clock=upstream.clock,
            label="t",
            max_bytes=max_bytes,
            **kwargs,
        )


@pytest.mark.asyncio
async def test_a_bounded_read_admits_a_body_of_exactly_the_cap():
    body = ChunkedBody([b"<a>", b"12345", b"</a>"])
    upstream = StreamUpstream(AutoClock(), [_streamed(body)])
    resp = await _bounded(upstream, max_bytes=12)
    assert resp.status_code == 200
    assert resp.content == b"<a>12345</a>"
    assert body.closed


@pytest.mark.asyncio
async def test_a_body_one_byte_over_the_cap_is_rejected_without_retry():
    body = ChunkedBody([b"<a>", b"12345", b"</a>", b"never read"])
    upstream = StreamUpstream(AutoClock(), [_streamed(body)])
    with pytest.raises(http_policy.BodyTooLarge):
        await _bounded(upstream, max_bytes=11)
    assert len(upstream.dispatched) == 1
    assert body.yielded == 3  # stopped at the chunk that crossed the cap
    assert body.closed


@pytest.mark.asyncio
async def test_a_declared_length_over_the_cap_is_rejected_before_reading():
    body = ChunkedBody([b"x" * 10])
    upstream = StreamUpstream(AutoClock(), [_streamed(body, headers={"Content-Length": "1000"})])
    with pytest.raises(http_policy.BodyTooLarge):
        await _bounded(upstream, max_bytes=100)
    assert body.yielded == 0
    assert body.closed


@pytest.mark.parametrize("declared", ["5", "not-a-number", None])
@pytest.mark.asyncio
async def test_the_cap_is_enforced_whatever_length_is_declared(declared):
    body = ChunkedBody([b"x" * 60, b"x" * 60])
    headers = {"Content-Length": declared} if declared is not None else {}
    upstream = StreamUpstream(AutoClock(), [_streamed(body, headers=headers)])
    with pytest.raises(http_policy.BodyTooLarge):
        await _bounded(upstream, max_bytes=100)
    assert body.closed


@pytest.mark.asyncio
async def test_a_bounded_read_asks_for_an_uncompressed_body():
    upstream = StreamUpstream(AutoClock(), [_streamed(ChunkedBody([b"ok"]))])
    await _bounded(upstream, max_bytes=10)
    assert upstream.requests[0].headers["Accept-Encoding"] == "identity"


@pytest.mark.parametrize("encoding", ["gzip", "deflate", "br", "gzip, identity"])
@pytest.mark.asyncio
async def test_a_compressed_body_is_rejected_before_any_of_it_is_read(encoding):
    import gzip

    bomb = gzip.compress(b"\0" * 5_000_000)  # a few KB on the wire, 5 MB decoded
    body = ChunkedBody([bomb])
    upstream = StreamUpstream(AutoClock(), [_streamed(body, headers={"Content-Encoding": encoding})])
    with pytest.raises(http_policy.UnsupportedContentEncoding):
        await _bounded(upstream, max_bytes=10_000_000)
    assert body.yielded == 0
    assert body.closed
    assert len(upstream.dispatched) == 1


@pytest.mark.parametrize("encoding", ["identity", "IDENTITY ", None])
@pytest.mark.asyncio
async def test_an_identity_body_is_accepted(encoding):
    headers = {"Content-Encoding": encoding} if encoding else {}
    upstream = StreamUpstream(AutoClock(), [_streamed(ChunkedBody([b"<a/>"]), headers=headers)])
    resp = await _bounded(upstream, max_bytes=10)
    assert resp.content == b"<a/>"


@pytest.mark.asyncio
async def test_a_body_cut_off_mid_read_is_refetched_from_the_start():
    first = ChunkedBody([b"<a>", b"partial", b"</a>"], fail_after=2)
    second = ChunkedBody([b"<a>", b"whole", b"</a>"])
    upstream = StreamUpstream(AutoClock(), [_streamed(first), _streamed(second)])
    resp = await _bounded(upstream, max_bytes=100)
    assert resp.content == b"<a>whole</a>"
    assert len(upstream.dispatched) == 2
    assert first.closed and second.closed


@pytest.mark.asyncio
async def test_a_body_that_keeps_failing_mid_read_raises_after_the_last_attempt():
    bodies = [ChunkedBody([b"<a>", b"x"], fail_after=1) for _ in range(SOURCE_READ.max_attempts)]
    upstream = StreamUpstream(AutoClock(), [_streamed(b) for b in bodies])
    with pytest.raises(httpx.ReadTimeout):
        await _bounded(upstream, max_bytes=100)
    assert len(upstream.dispatched) == SOURCE_READ.max_attempts
    assert all(b.closed for b in bodies)


@pytest.mark.asyncio
async def test_every_bounded_attempt_acquires_quota_first():
    clock = AutoClock()
    first = ChunkedBody([b"<a>", b"x"], fail_after=1)
    upstream = StreamUpstream(clock, [_streamed(first), _streamed(ChunkedBody([b"ok"]))])
    acquired: list[float] = []

    async def before_dispatch(deadline):
        acquired.append(clock.monotonic())

    await _bounded(upstream, max_bytes=10, before_dispatch=before_dispatch)
    assert len(acquired) == 2


@pytest.mark.asyncio
async def test_a_retryable_status_body_is_closed_unread_before_the_next_attempt():
    unavailable = ChunkedBody([b"x" * 1000] * 50)
    upstream = StreamUpstream(AutoClock(), [_streamed(unavailable, status=503), _streamed(ChunkedBody([b"ok"]))])
    resp = await _bounded(upstream, max_bytes=10)
    assert resp.content == b"ok"
    assert unavailable.yielded == 0
    assert unavailable.closed


@pytest.mark.asyncio
async def test_a_final_error_status_is_returned_without_reading_its_body():
    missing = ChunkedBody([b"x" * 1000] * 50)
    upstream = StreamUpstream(AutoClock(), [_streamed(missing, status=404)])
    resp = await _bounded(upstream, max_bytes=10)
    assert resp.status_code == 404
    assert missing.yielded == 0
    assert missing.closed
    with pytest.raises(httpx.HTTPStatusError):
        resp.raise_for_status()


@pytest.mark.asyncio
async def test_the_operation_deadline_covers_the_body_read():
    import time

    body = ChunkedBody([b"x"] * 50, delay=0.02)
    policy = http_policy.RequestPolicy(name="short", budget_seconds=0.1)
    started = time.monotonic()
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: _streamed(body))) as client:
        with pytest.raises(http_policy.BudgetExhausted):
            await send(client, "GET", "https://x.test/a", policy=policy, label="t", max_bytes=1000)
    assert time.monotonic() - started < 0.6
    assert body.yielded < 50
    assert body.closed


@pytest.mark.asyncio
async def test_cancelling_a_bounded_read_closes_the_body():
    body = ChunkedBody([b"x"] * 1000, delay=0.01)
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: _streamed(body))) as client:
        task = asyncio.create_task(
            send(client, "GET", "https://x.test/a", policy=SOURCE_READ, label="t", max_bytes=10_000)
        )
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert body.closed
    assert body.yielded < 1000


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
@pytest.mark.asyncio
async def test_a_bounded_read_never_follows_a_redirect_or_reads_its_body(status):
    """A redirecting client would read each hop's body before the cap sees it."""
    hop = ChunkedBody([b"x" * 50_000, b"x" * 50_000])
    target = ChunkedBody([b"x" * 100_000])
    requested: list[str] = []

    def handler(request):
        requested.append(request.url.path)
        if request.url.path == "/a":
            return _streamed(hop, status=status, headers={"Location": "https://x.test/b"})
        return _streamed(target)

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport, follow_redirects=True) as client:
        resp = await send(
            client, "GET", "https://x.test/a", policy=SOURCE_READ, clock=AutoClock(), label="t", max_bytes=4
        )
    assert resp.status_code == status
    assert requested == ["/a"]
    assert hop.yielded == 0 and hop.closed
    assert target.yielded == 0
    with pytest.raises(httpx.HTTPStatusError):
        resp.raise_for_status()


@pytest.mark.asyncio
async def test_a_bounded_read_refuses_a_per_call_redirect_request_before_sending():
    requested: list[str] = []

    def handler(request):
        requested.append(request.url.path)
        return _streamed(ChunkedBody([b"x" * 100_000]), status=302, headers={"Location": "https://x.test/b"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(ValueError, match="redirect"):
            await send(
                client,
                "GET",
                "https://x.test/a",
                policy=SOURCE_READ,
                clock=AutoClock(),
                label="t",
                max_bytes=4,
                follow_redirects=True,
            )
    assert requested == []


@pytest.mark.parametrize(
    "auth", [httpx.DigestAuth("user", "pass"), httpx.BasicAuth("user", "pass")], ids=["digest", "basic"]
)
@pytest.mark.asyncio
async def test_a_bounded_read_refuses_a_client_with_an_auth_flow_before_sending(auth):
    """An auth flow can read a challenge body and send further requests outside the cap and quota."""
    challenge = ChunkedBody([b"x" * 100_000])
    requested: list[str] = []

    def handler(request):
        requested.append(request.url.path)
        return _streamed(challenge, status=401, headers={"WWW-Authenticate": 'Digest realm="r", nonce="n"'})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), auth=auth) as client:
        with pytest.raises(ValueError, match="auth"):
            await send(client, "GET", "https://x.test/a", policy=SOURCE_READ, clock=AutoClock(), label="t", max_bytes=4)
    assert requested == []
    assert challenge.yielded == 0


@pytest.mark.asyncio
async def test_a_bounded_read_refuses_a_per_call_auth_flow_before_sending():
    requested: list[str] = []

    def handler(request):
        requested.append(request.url.path)
        return _streamed(ChunkedBody([b"ok"]))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(ValueError, match="auth"):
            await send(
                client,
                "GET",
                "https://x.test/a",
                policy=SOURCE_READ,
                clock=AutoClock(),
                label="t",
                max_bytes=4,
                auth=httpx.DigestAuth("user", "pass"),
            )
    assert requested == []


@pytest.mark.asyncio
async def test_a_bounded_read_sends_exactly_one_paced_request_per_attempt_with_header_credentials():
    clock = AutoClock()
    upstream = StreamUpstream(clock, [_streamed(ChunkedBody([b"ok"]))])
    acquired: list[float] = []

    async def before_dispatch(deadline):
        acquired.append(clock.monotonic())

    resp = await _bounded(upstream, max_bytes=10, before_dispatch=before_dispatch, headers={"api-key": "k"})
    assert resp.content == b"ok"
    assert len(upstream.requests) == len(acquired) == 1
    assert upstream.requests[0].headers["api-key"] == "k"


@pytest.mark.asyncio
async def test_a_bounded_read_refuses_a_client_with_response_hooks_before_sending():
    """A response hook runs inside client.send and could read the body past the cap."""
    body = ChunkedBody([b"x" * 100_000])
    requested: list[str] = []

    def handler(request):
        requested.append(request.url.path)
        return _streamed(body)

    async def read_everything(response):
        await response.aread()

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), event_hooks={"response": [read_everything]}
    ) as client:
        with pytest.raises(ValueError, match="hook"):
            await send(client, "GET", "https://x.test/a", policy=SOURCE_READ, clock=AutoClock(), label="t", max_bytes=4)
    assert requested == []
    assert body.yielded == 0
