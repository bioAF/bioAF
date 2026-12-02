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
"""

from __future__ import annotations

import asyncio
import logging
import sys
import time
from collections.abc import Sequence
from pathlib import Path

from app import runtime

logger = logging.getLogger("bioaf.pdf_worker")

# Matches the URL download cap (lab_document_upload_service.MAX_URL_DOWNLOAD_BYTES).
MAX_PDF_INPUT_BYTES = 100 * 1024 * 1024

_BACKEND_ROOT = Path(__file__).resolve().parents[2]
_STDERR_TAIL_BYTES = 2000
_SLOT_POLL_SECONDS = 0.05

# Workers running per pool name. Module state (not on the pool) so the test lifecycle can reset it.
_running: dict[str, int] = {}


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


async def run_worker(args: Sequence[str], data: bytes, *, timeout_seconds: float, max_output_bytes: int) -> bytes:
    """Run ``python <args>`` with ``data`` on stdin; return its stdout.

    Raises ``PdfWorkerError`` on a deadline overrun, oversized output, non-zero exit or signal. Cancelling the
    caller kills the worker. In every case the worker has exited and been reaped when this returns or raises."""
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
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
        await self._claim_slot(self.queue_wait_seconds if queue_wait_seconds is None else queue_wait_seconds)
        try:
            return await run_worker(
                self.args, data, timeout_seconds=self.timeout_seconds, max_output_bytes=self.max_output_bytes
            )
        finally:
            _running[self.name] = self.running - 1
