"""Blocking credential work with a bounded wait and owned, single-flight execution (plan step 05).

A thread cannot be cancelled, and not every source in the SDK's standard credential chain honors the metadata
timeouts (a ``credential_process`` command, for example). So a deadline only bounds how long the caller waits:
the work itself runs as a non-cancellable task of the bound ``TaskOwner`` (shutdown waits for it, then reports it
if it still has not settled), or, with no owner bound, as a task this runner keeps referenced. While a call for a
key is still running, later callers wait on that same work instead of starting another, so repeated timeouts
cannot pile up threads. A failure nobody is waiting for any more is observed by type only.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Hashable
from typing import Any

from app import runtime


class SingleFlightBlocking:
    """Run blocking calls off the event loop, one at a time per key, owned until they settle."""

    def __init__(self, role: str) -> None:
        self.role = role
        self._running: dict[Hashable, asyncio.Task[Any]] = {}

    def in_flight(self) -> int:
        return sum(1 for task in self._running.values() if not task.done())

    def _start(self, key: Hashable, fn: Callable[[], Any]) -> asyncio.Task[Any]:
        owner = runtime.current_owner()
        task: asyncio.Task[Any] | None = None
        if owner is not None:
            try:
                task = owner.spawn(asyncio.to_thread(fn), role=self.role, cancellable=False)
            except runtime.OwnerClosed:
                # Shutting down: still run the caller's work, tracked here rather than refused mid-request.
                task = None
        if task is None:
            task = asyncio.get_running_loop().create_task(asyncio.to_thread(fn), name=f"bioaf:{self.role}")

        def settled(done: asyncio.Task[Any]) -> None:
            if self._running.get(key) is done:
                del self._running[key]
            if not done.cancelled():
                done.exception()  # observed; the owner records only its type

        task.add_done_callback(settled)
        self._running[key] = task
        return task

    async def run(self, key: Hashable, fn: Callable[[], Any], *, timeout: float) -> Any:
        """``fn()``'s result, or ``TimeoutError`` once ``timeout`` passes (the work continues, owned).

        Cancelling the caller does not cancel the work either.
        """
        task = self._running.get(key)
        if task is None or task.done():
            task = self._start(key, fn)
        done, _ = await asyncio.wait({task}, timeout=timeout)
        if not done:
            raise TimeoutError
        return task.result()
