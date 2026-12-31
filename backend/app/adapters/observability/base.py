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
from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping
from typing import Any, ClassVar

from app.adapters.models import LogSinkFailure, LogSinkUnavailable

# Budget for building a handler, credential acquisition included. A build still running at the deadline keeps
# running in its thread (a thread cannot be cancelled); whatever it returns afterwards is closed, never attached.
BUILD_SECONDS = 15.0


def configured(value: Any) -> str:
    """A platform_config value as a usable string ("" for absent, blank or the stored "null")."""
    text = value.strip() if isinstance(value, str) else ""
    return "" if text == "null" else text


def _close_late(task: asyncio.Future[Any]) -> None:
    if task.cancelled() or task.exception() is not None:
        return
    handler = task.result()
    try:
        handler.close()
    except Exception:
        pass


async def build_bounded(build: Callable[[], logging.Handler]) -> logging.Handler:
    """Run a blocking ``build`` off the event loop within ``BUILD_SECONDS``.

    On timeout raises ``LogSinkUnavailable(TIMEOUT)``; a handler the abandoned build returns later is closed.
    """
    task = asyncio.ensure_future(asyncio.to_thread(build))
    done, _ = await asyncio.wait({task}, timeout=BUILD_SECONDS)
    if not done:
        task.add_done_callback(_close_late)
        raise LogSinkUnavailable(LogSinkFailure.TIMEOUT)
    return task.result()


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
