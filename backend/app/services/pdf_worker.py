"""Native PDF work (PDFium) in short-lived worker processes with enforced limits.

Literature uploads, background extraction, open-access copies and Plot Archive thumbnails parse or render untrusted
PDFs with native code. None of it runs in the API process: each job is one ``python -m <worker>`` process that
reads the PDF on stdin and writes its result on stdout. A ``PdfWorkerPool`` bounds each kind of job:

- at most ``max_concurrent`` workers at once; further work waits up to ``queue_wait_seconds`` for a slot and is
  then refused (``PdfWorkerBusy``);
- input above ``max_input_bytes`` is refused before a worker starts;
- output above ``max_output_bytes``, a run past ``timeout_seconds``, a non-zero exit or death by signal is a
  ``PdfWorkerError``, and the worker is killed;
- a cancelled caller kills the worker. The worker is always reaped before the slot is released.

Memory: each worker starts through pdf_worker_boot with an address-space limit of ``worker_memory_limit(input)``,
so an oversized allocation fails inside the worker (a PdfWorkerError) rather than exhausting the container the API
shares. Every job also reserves that limit plus its input (the copy the API holds) from MAX_WORKER_MEMORY_BYTES
before its worker starts, waiting at most its pool's wait and then refused; callers already waiting may hold at
most MAX_WAITING_INPUT_BYTES of input between them. Together they bound PDF memory to half the backend container's
1536 MiB (docker/docker-compose.yml), leaving the rest to the API.
"""

from __future__ import annotations

import asyncio
import logging
import sys
import time
from collections.abc import Callable, Sequence
from pathlib import Path

from app import runtime

logger = logging.getLogger("bioaf.pdf_worker")

_MIB = 1024 * 1024
# Matches the URL download cap (lab_document_upload_service.MAX_URL_DOWNLOAD_BYTES).
MAX_PDF_INPUT_BYTES = 100 * _MIB
# Per worker: interpreter, PDFium and pdfminer need under 100 MiB of address space for typical papers on Linux;
# the input is held as bytes and again by PDFium, with room for decoding.
WORKER_MEMORY_BASE_BYTES = 192 * _MIB
WORKER_MEMORY_PER_INPUT_BYTE = 3
MAX_WORKER_MEMORY_BYTES = 768 * _MIB
MAX_WAITING_INPUT_BYTES = 256 * _MIB

_BACKEND_ROOT = Path(__file__).resolve().parents[2]
_STDERR_TAIL_BYTES = 2000
_SLOT_POLL_SECONDS = 0.05

# Workers running per pool name, bytes reserved from MAX_WORKER_MEMORY_BYTES, and input bytes of callers still
# waiting. Module state (not on the pool) so the test lifecycle can reset it.
_running: dict[str, int] = {}
_memory: dict[str, int] = {"reserved": 0, "waiting_input": 0}


def worker_memory_limit(input_bytes: int) -> int:
    """The address-space limit of a worker given ``input_bytes`` of PDF."""
    return WORKER_MEMORY_BASE_BYTES + WORKER_MEMORY_PER_INPUT_BYTE * input_bytes


def reserved_memory() -> int:
    return _memory["reserved"]


def waiting_input_bytes() -> int:
    return _memory["waiting_input"]


class PdfWorkerError(Exception):
    """The worker failed, exceeded a limit, or was refused its input; its result is unusable."""


class PdfWorkerBusy(Exception):
    """The pool stayed at capacity for the whole permitted wait."""


async def _feed(proc: asyncio.subprocess.Process, data: bytes) -> None:
    assert proc.stdin is not None
    try:
        proc.stdin.write(data)
        await proc.stdin.drain()
    except (BrokenPipeError, ConnectionResetError):
        pass  # the worker exited without reading everything; its exit status says why
    finally:
        proc.stdin.close()


async def _read_capped(proc: asyncio.subprocess.Process, cap: int) -> bytes | None:
    """All of stdout, or None after killing the worker once it writes more than ``cap`` bytes."""
    assert proc.stdout is not None
    out = bytearray()
    while chunk := await proc.stdout.read(65536):
        out += chunk
        if len(out) > cap:
            try:
                proc.kill()
            except ProcessLookupError:
                pass  # already exited; the caller still reaps it
            return None
    return bytes(out)


async def _read_tail(proc: asyncio.subprocess.Process) -> bytes:
    assert proc.stderr is not None
    tail = b""
    while chunk := await proc.stderr.read(65536):
        tail = (tail + chunk)[-_STDERR_TAIL_BYTES:]
    return tail


async def _reserve_memory(amount: int, wait_seconds: float) -> None:
    deadline = time.monotonic() + wait_seconds
    while _memory["reserved"] + amount > MAX_WORKER_MEMORY_BYTES:
        if time.monotonic() >= deadline:
            raise PdfWorkerBusy(f"PDF worker memory budget of {MAX_WORKER_MEMORY_BYTES} bytes is in use")
        await asyncio.sleep(_SLOT_POLL_SECONDS)
    _memory["reserved"] += amount


async def run_worker(
    args: Sequence[str],
    data: bytes,
    *,
    timeout_seconds: float,
    max_output_bytes: int,
    memory_wait_seconds: float = 0.0,
    on_admitted: Callable[[], None] | None = None,
) -> bytes:
    """Run ``python <args>`` with ``data`` on stdin, under its memory limit; return its stdout.

    Reserves the worker's memory first (``PdfWorkerBusy`` if the budget stays spent for ``memory_wait_seconds``).
    Raises ``PdfWorkerError`` on a deadline overrun, oversized output, non-zero exit or signal (including an
    allocation past the limit). Cancelling the caller kills the worker. In every case the worker has exited and
    been reaped, and its reservation released, when this returns or raises. ``on_admitted`` runs in the same step
    as the reservation, before any await, so a caller can move its input's waiting charge onto the reservation
    without an interval in which the input is counted nowhere."""
    limit = worker_memory_limit(len(data))
    reservation = limit + len(data)
    await _reserve_memory(reservation, memory_wait_seconds)
    try:
        if on_admitted is not None:
            on_admitted()
        return await _run_reserved(
            args, data, limit, timeout_seconds=timeout_seconds, max_output_bytes=max_output_bytes
        )
    finally:
        _memory["reserved"] -= reservation


async def _run_reserved(
    args: Sequence[str], data: bytes, limit: int, *, timeout_seconds: float, max_output_bytes: int
) -> bytes:
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "app.services.pdf_worker_boot",
        str(limit),
        *args,
        cwd=_BACKEND_ROOT,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        try:
            async with asyncio.timeout(timeout_seconds):
                # stdin and stderr move in owned children while stdout is read here, so neither pipe can block
                # the other. None of them raise for a misbehaving worker.
                children = [
                    runtime.spawn(_feed(proc, data), role="pdf-worker-stdin"),
                    runtime.spawn(_read_tail(proc), role="pdf-worker-stderr"),
                ]
                try:
                    out = await _read_capped(proc, max_output_bytes)
                    await proc.wait()
                    err = await children[1]
                finally:
                    for child in children:
                        if not child.done():
                            child.cancel()
                    await asyncio.gather(*children, return_exceptions=True)
        except TimeoutError:
            raise PdfWorkerError(f"worker exceeded its {timeout_seconds:g}s time limit and was killed") from None
    finally:
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass  # exited between the check and the kill; wait() below reaps it
        await runtime.shielded(proc.wait(), role="pdf-worker-reap")
    if out is None:
        raise PdfWorkerError(f"worker output exceeded {max_output_bytes} bytes and was killed")
    if proc.returncode != 0:
        detail = err.decode(errors="replace")[-500:]
        raise PdfWorkerError(f"worker exit {proc.returncode}: {detail}")
    return out


class PdfWorkerPool:
    """One kind of PDF job (its worker module and limits). ``args`` is the worker command after ``python``."""

    def __init__(
        self,
        *,
        name: str,
        args: Sequence[str],
        max_concurrent: int,
        queue_wait_seconds: float,
        timeout_seconds: float,
        max_output_bytes: int,
        max_input_bytes: int = MAX_PDF_INPUT_BYTES,
    ) -> None:
        self.name = name
        self.args = tuple(args)
        self.max_concurrent = max_concurrent
        self.queue_wait_seconds = queue_wait_seconds
        self.timeout_seconds = timeout_seconds
        self.max_output_bytes = max_output_bytes
        self.max_input_bytes = max_input_bytes

    @property
    def running(self) -> int:
        return _running.get(self.name, 0)

    async def _claim_slot(self, wait_seconds: float) -> None:
        deadline = time.monotonic() + wait_seconds
        while self.running >= self.max_concurrent:
            if time.monotonic() >= deadline:
                raise PdfWorkerBusy(f"{self.name}: {self.max_concurrent} PDF workers already running")
            await asyncio.sleep(_SLOT_POLL_SECONDS)
        _running[self.name] = self.running + 1

    async def run(self, data: bytes, *, queue_wait_seconds: float | None = None) -> bytes:
        """The worker's stdout for ``data``. Raises ``PdfWorkerBusy`` or ``PdfWorkerError`` (see module doc)."""
        if len(data) > self.max_input_bytes:
            raise PdfWorkerError(f"{self.name}: input of {len(data)} bytes exceeds {self.max_input_bytes}")
        if _memory["waiting_input"] + len(data) > MAX_WAITING_INPUT_BYTES:
            raise PdfWorkerBusy(f"{self.name}: {MAX_WAITING_INPUT_BYTES} bytes of PDF input already waiting")
        wait = self.queue_wait_seconds if queue_wait_seconds is None else queue_wait_seconds
        deadline = time.monotonic() + wait
        # The input counts as waiting until its memory reservation covers it (slot and memory waits alike).
        charged = len(data)
        _memory["waiting_input"] += charged

        def admitted() -> None:
            nonlocal charged
            _memory["waiting_input"] -= charged
            charged = 0

        try:
            await self._claim_slot(wait)
            try:
                return await run_worker(
                    self.args,
                    data,
                    timeout_seconds=self.timeout_seconds,
                    max_output_bytes=self.max_output_bytes,
                    memory_wait_seconds=max(0.0, deadline - time.monotonic()),
                    on_admitted=admitted,
                )
            finally:
                _running[self.name] = self.running - 1
        finally:
            admitted()
