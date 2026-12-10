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


def run_bounded(make, deadline: float, thread_prefix: str):
    """Run ``make()`` for at most ``deadline`` seconds: (result or None, whether work was left running).

    The work runs on its own daemon thread with its own event loop and a private executor, and this thread only
    waits for it. So the deadline holds even when setup blocks that event loop (a synchronous credential or client
    call) or an SDK call is stuck in a worker thread, neither of which can be cancelled. Work left running is
    abandoned; the caller ends the process without waiting for it.
    """
    outcome: list = []

    def run() -> None:
        loop = asyncio.new_event_loop()
        executor = concurrent.futures.ThreadPoolExecutor(max_workers=8, thread_name_prefix=thread_prefix)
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
    if worker.is_alive() or not outcome:
        return None, True
    stuck = any(t.is_alive() and t.name.startswith(thread_prefix) for t in threading.enumerate() if t is not worker)
    return outcome[0], stuck


def hard_exit(status: int) -> NoReturn:
    """End the process now, without waiting for abandoned SDK threads."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except (OSError, ValueError):
            pass
    os._exit(status)
