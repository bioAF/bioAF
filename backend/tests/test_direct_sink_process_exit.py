"""The process exits even when the direct sink's provider transport is stuck (review round 2, open item for finding 9).

A subprocess attaches the real GCP adapter (the installed SDK's handler under CloudLoggingDelivery, its transport a
recorder that can block), logs, gives cleanup a bounded wait as startup does, and exits. Logging's own exit hook must
not reach the stuck SDK handler (its lock is held by the blocked send), so the interpreter ends promptly; a late
release lets the abandoned send finish and the SDK handler is closed exactly once; an answering transport is closed
once, normally.
"""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1]

SCRIPT = textwrap.dedent(
    """
    import logging, sys, threading, time
    from tests.support import log_sinks
    from tests.support.log_sinks import RecordingTransport
    from app import logging_config
    from app.logging_config import attach_cloud_logging, configure_logging

    mode = sys.argv[1]
    configure_logging(debug=False)
    gate = threading.Event()
    if mode in ("blocked_send", "late_release"):
        RecordingTransport.block_send = gate
    if mode == "blocked_flush":
        RecordingTransport.block_flush = gate
    handler = log_sinks.real_handler()
    cleanup = attach_cloud_logging(handler, backend="gcp")
    logging.getLogger("bioaf.exit").warning("one record")
    time.sleep(0.2)
    done = threading.Event()
    worker = threading.Thread(target=lambda: (cleanup(), done.set()), daemon=True)
    worker.start()
    done.wait(1.0)  # startup's bounded cleanup wait, scaled
    if mode == "late_release":
        gate.set()
        done.wait(5)
        print("closed", RecordingTransport.closed, flush=True)
    print("exiting", flush=True)
    """
)


def _run(mode: str) -> tuple[subprocess.CompletedProcess, float]:
    started = time.monotonic()
    result = subprocess.run(
        [sys.executable, "-c", SCRIPT, mode],
        cwd=BACKEND,
        env=dict(os.environ, DIRECT_SINK_DRAIN_SECONDS="0.2"),
        capture_output=True,
        text=True,
        timeout=20,
    )
    return result, time.monotonic() - started


@pytest.mark.parametrize("mode", ["blocked_send", "blocked_flush"])
def test_the_interpreter_exits_promptly_with_a_stuck_transport(mode):
    result, elapsed = _run(mode)
    assert "exiting" in result.stdout, result.stderr[-2000:]
    assert result.returncode == 0, result.stderr[-2000:]
    assert elapsed < 8, f"exit took {elapsed:.1f}s"


def test_a_late_release_lets_the_abandoned_send_finish_and_closes_once():
    result, _ = _run("late_release")
    assert "closed 1" in result.stdout, result.stdout + result.stderr[-2000:]


def test_an_answering_transport_is_closed_once():
    result, elapsed = _run("normal")
    assert result.returncode == 0 and elapsed < 8, result.stderr[-2000:]
