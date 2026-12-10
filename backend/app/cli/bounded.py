"""Bounded execution for diagnostic probes whose SDK calls cannot be cancelled.

``asyncio.wait_for`` stops waiting for a blocked SDK call made in a worker thread but cannot stop the thread, and
both ``asyncio.run`` (shutting down its default executor) and interpreter exit then wait for it. A probe that must
end within its bound runs its work here and, when work was left running, ends the process with ``hard_exit``.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import os
import sys
import threading
from typing import NoReturn

# Grace after an observation's own deadline for its cleanup, before the command gives up on it.
EXIT_GRACE = 2.0


class _TrackingExecutor(concurrent.futures.ThreadPoolExecutor):
    """A thread pool that remembers every call it was given, so unfinished work is known by its calls, not guessed
    from which pool threads are still alive (an idle thread may still be finishing a normal shutdown)."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.calls: list[concurrent.futures.Future] = []
        self._calls_lock = threading.Lock()

    def submit(self, fn, /, *args, **kwargs):
        future = super().submit(fn, *args, **kwargs)
        with self._calls_lock:
            self.calls.append(future)
        return future

    def unfinished(self) -> bool:
        """Whether a call is still running. Calls never started were cancelled at shutdown and are done."""
        with self._calls_lock:
            return any(not call.done() for call in self.calls)


def run_bounded(make, deadline: float, thread_prefix: str):
    """Run ``make()`` for at most ``deadline`` seconds: (result or None, whether work was left running).

    The work runs on its own daemon thread with its own event loop and a private executor, and this thread only
    waits for it. So the deadline holds even when setup blocks that event loop (a synchronous credential or client
    call) or an SDK call is stuck in a worker thread, neither of which can be cancelled. Work left running is
    abandoned; the caller ends the process without waiting for it.
    """
    outcome: list = []
    executor = _TrackingExecutor(max_workers=8, thread_name_prefix=thread_prefix)

    def run() -> None:
        loop = asyncio.new_event_loop()
        loop.set_default_executor(executor)
        try:
            outcome.append(loop.run_until_complete(asyncio.wait_for(make(), deadline)))
        except BaseException:
            pass
        finally:
            executor.shutdown(wait=False, cancel_futures=True)

    worker = threading.Thread(target=run, name=f"{thread_prefix}-main", daemon=True)
    worker.start()
    worker.join(deadline)
    if worker.is_alive():
        return None, True
    return (outcome[0] if outcome else None), executor.unfinished()


def hard_exit(status: int) -> NoReturn:
    """End the process now, without waiting for abandoned SDK threads."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except (OSError, ValueError):
            pass
    os._exit(status)
