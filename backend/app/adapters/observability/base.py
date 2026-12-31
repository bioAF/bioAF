"""LogSinkProvider: the BAL seam for direct centralized log delivery.

A bootstrap-time platform provider. It names the ``platform_config`` keys its backend needs, then builds a
``logging.Handler`` for this installation's destination with the credential BAL. Shared code decides everything
else: ``startup.cloud_logging`` reads the keys and reports a failure, ``logging_config`` sanitizes, admits and
closes the handler. A provider never falls back to another identity, project or cloud, and reports a failure as a
typed ``LogSinkUnavailable`` (category and exception class only).
"""

from __future__ import annotations

import asyncio
import logging
import threading
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable, Mapping
from typing import Any, ClassVar

from app.adapters.credentials.blocking import SingleFlightBlocking
from app.adapters.models import DeliveryResult, LogSinkFailure, LogSinkUnavailable


class DirectLogHandler(logging.Handler):
    """A provider's direct handler: the one delivery contract (review round 2, finding 9). The direct sink's one
    sending thread calls ``deliver`` and reads its ``DeliveryResult``; a handler never reports through attributes it
    sets on itself or through ``handleError``. Every LogSinkProvider returns one (a provider SDK's own handler is
    adapted inside the provider). ``emit`` delivers and discards the result, for a plain ``logging.Handler`` caller."""

    @abstractmethod
    def deliver(self, record: logging.LogRecord) -> DeliveryResult:
        """Send one sanitized record synchronously. Never raises for a send failure: returns it."""

    def emit(self, record: logging.LogRecord) -> None:
        self.deliver(record)

    def release_from_shutdown(self) -> None:
        """After the direct sink's cleanup took this handler off the logger: make logging's own exit hook
        (``logging.shutdown``: each live handler's lock, flush and close) a no-op for it and for any handler it owns,
        so a send still blocked in it cannot hold up process exit. Its ``close``, taken before this, still closes it.
        A provider that wraps an SDK handler overrides this to release that one too."""
        silence(self)


def silence(handler: logging.Handler) -> None:
    """Make ``handler``'s lock, flush and close no-ops (logging.shutdown reaches every handler ever created)."""
    handler.acquire = _noop  # type: ignore[method-assign]
    handler.release = _noop  # type: ignore[method-assign]
    handler.flush = _noop  # type: ignore[method-assign]
    handler.close = _noop  # type: ignore[method-assign]


def _noop() -> None:
    return None


# Budget for building a handler, credential acquisition included (one deadline for both). A build still running at
# the deadline, or when its caller is cancelled, keeps running in its thread (a thread cannot be cancelled); whatever
# it returns afterwards is closed exactly once, never attached.
BUILD_SECONDS = 15.0


def configured(value: Any) -> str:
    """A platform_config value as a usable string ("" for absent, blank or the stored "null")."""
    text = value.strip() if isinstance(value, str) else ""
    return "" if text == "null" else text


_builds = SingleFlightBlocking("log-sink-build")


class _Late:
    """One build's handler, handed to its caller or closed, exactly once.

    ``arrive`` (the build's thread) keeps the handler unless the caller is gone, in which case it closes it;
    ``abandon`` (a caller that timed out or was cancelled) closes a handler that arrived but was not claimed;
    ``claim`` (a caller that received it) makes it the caller's. Each transition happens under one lock.
    """

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.state = "waiting"  # -> "arrived" -> "claimed", or -> "abandoned"
        self.handler: logging.Handler | None = None

    def arrive(self, handler: logging.Handler) -> logging.Handler:
        with self.lock:
            gone = self.state == "abandoned"
            if not gone:
                self.state, self.handler = "arrived", handler
        if gone:
            _close_quietly(handler)
        return handler

    def claim(self) -> bool:
        with self.lock:
            if self.state != "arrived":
                return False
            self.state, self.handler = "claimed", None
            return True

    def abandon(self) -> None:
        with self.lock:
            if self.state in ("claimed", "abandoned"):
                return
            handler, self.handler, self.state = self.handler, None, "abandoned"
        if handler is not None:
            _close_quietly(handler)


def _close_quietly(handler: logging.Handler) -> None:
    try:
        handler.close()
    except Exception:
        pass


async def build_bounded(
    build: Callable[[Any], logging.Handler], *, prepare: Callable[[], Awaitable[Any]] | None = None
) -> logging.Handler:
    """Acquire with ``prepare`` (async, optional), then run the blocking ``build(prepared)`` off the event loop, as
    owned work, all within one ``BUILD_SECONDS`` deadline.

    Past the deadline raises ``LogSinkUnavailable(TIMEOUT)``; a cancelled caller is cancelled. Either way no handler
    is returned, and one the abandoned build produces later is closed exactly once. A build not yet started when the
    deadline passes during ``prepare`` never starts.
    """
    deadline = asyncio.get_running_loop().time() + BUILD_SECONDS
    late = _Late()
    try:
        prepared = None
        if prepare is not None:
            prepared = await asyncio.wait_for(prepare(), max(0.0, deadline - asyncio.get_running_loop().time()))
        remaining = max(0.0, deadline - asyncio.get_running_loop().time())
        handler = await _builds.run(object(), lambda: late.arrive(build(prepared)), timeout=remaining)
    except (TimeoutError, asyncio.TimeoutError):
        late.abandon()
        raise LogSinkUnavailable(LogSinkFailure.TIMEOUT) from None
    except BaseException:
        late.abandon()
        raise
    if not late.claim():
        raise LogSinkUnavailable(LogSinkFailure.TIMEOUT)
    return handler


class LogSinkProvider(ABC):
    """Builds the direct log handler for this installation's backend."""

    backend: ClassVar[str]
    # The platform_config keys this backend reads, and only those.
    config_keys: ClassVar[tuple[str, ...]]

    @abstractmethod
    async def build_handler(self, config: Mapping[str, Any], *, debug: bool = False) -> DirectLogHandler:
        """Return a ``DirectLogHandler`` that ships to this installation's sink, or raise ``LogSinkUnavailable``.

        ``config`` holds the values of ``config_keys``. The caller attaches the handler and adds sanitization.
        """
