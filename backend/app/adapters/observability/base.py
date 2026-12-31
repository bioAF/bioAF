"""LogSinkProvider: the BAL seam for direct centralized log delivery.

A bootstrap-time platform provider. It names the ``platform_config`` keys its backend needs, then builds a
``logging.Handler`` for this installation's destination with the credential BAL. Shared code decides everything
else: ``startup.cloud_logging`` reads the keys and reports a failure, ``logging_config`` sanitizes, admits and
closes the handler. A provider never falls back to another identity, project or cloud, and reports a failure as a
typed ``LogSinkUnavailable`` (category and exception class only).
"""

from __future__ import annotations

import logging
import threading
from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, ClassVar

from app.adapters.credentials.blocking import SingleFlightBlocking
from app.adapters.models import LogSinkFailure, LogSinkUnavailable


@dataclass(frozen=True)
class DeliveryResult:
    """What one delivery of one record achieved: the sink kept it, or why not (a category, never provider text)."""

    accepted: bool
    failure: str | None = None  # "rejected" (the sink answered but kept nothing), or a send failure category


class DirectLogHandler(logging.Handler):
    """A provider's direct handler. The direct sink's one sending thread calls ``deliver`` and reads its result;
    a handler never reports through attributes it sets on itself. ``emit`` delivers and discards the result, for
    any caller that uses the handler as a plain ``logging.Handler``."""

    @abstractmethod
    def deliver(self, record: logging.LogRecord) -> DeliveryResult:
        """Send one sanitized record synchronously. Never raises for a send failure: returns it."""

    def emit(self, record: logging.LogRecord) -> None:
        self.deliver(record)


# Budget for building a handler, credential acquisition included. A build still running at the deadline keeps
# running in its thread (a thread cannot be cancelled); whatever it returns afterwards is closed, never attached.
BUILD_SECONDS = 15.0


def configured(value: Any) -> str:
    """A platform_config value as a usable string ("" for absent, blank or the stored "null")."""
    text = value.strip() if isinstance(value, str) else ""
    return "" if text == "null" else text


_builds = SingleFlightBlocking("log-sink-build")


class _Late:
    """A build's result, closed when it arrives after its caller stopped waiting."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.abandoned = False

    def keep(self, handler: logging.Handler) -> logging.Handler:
        with self.lock:
            abandoned = self.abandoned
        if abandoned:
            try:
                handler.close()
            except Exception:
                pass
        return handler

    def abandon(self) -> None:
        with self.lock:
            self.abandoned = True


async def build_bounded(build: Callable[[], logging.Handler]) -> logging.Handler:
    """Run a blocking ``build`` off the event loop within ``BUILD_SECONDS``, as owned work.

    On timeout raises ``LogSinkUnavailable(TIMEOUT)``; a handler the abandoned build returns later is closed. The
    work keeps running (a thread cannot be cancelled) under the task owner, which shutdown waits for.
    """
    late = _Late()
    try:
        return await _builds.run(object(), lambda: late.keep(build()), timeout=BUILD_SECONDS)
    except TimeoutError:
        late.abandon()
        raise LogSinkUnavailable(LogSinkFailure.TIMEOUT) from None


class LogSinkProvider(ABC):
    """Builds the direct log handler for this installation's backend."""

    backend: ClassVar[str]
    # The platform_config keys this backend reads, and only those.
    config_keys: ClassVar[tuple[str, ...]]

    @abstractmethod
    async def build_handler(self, config: Mapping[str, Any], *, debug: bool = False) -> logging.Handler:
        """Return a handler that ships to this installation's sink, or raise ``LogSinkUnavailable``.

        ``config`` holds the values of ``config_keys``. The caller attaches the handler and adds sanitization.
        """
