"""The cluster transport probe ends within its bound even when an SDK call never returns (dec-sec step 04c).

``asyncio.wait_for`` stops waiting for a blocked SDK worker but cannot stop the worker, and ``asyncio.run`` and
interpreter exit then wait for it. The probe must report ``timeout`` and exit within the bound instead. These run
the command in a child process with the transport replaced by one whose SDK worker blocks forever.
"""

import json
import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]

# The transport (and the Installation path) block in a default-executor worker, like a stuck kubernetes SDK call.
_HARNESS = textwrap.dedent(
    """
    import asyncio, sys, threading
    import app.cli.cluster_transport_probe as probe

    async def stuck(*args, **kwargs):
        await asyncio.to_thread(threading.Event().wait)

    probe._rest = stuck
    probe._exec = stuck

    async def stuck_installation(*args, **kwargs):
        await asyncio.to_thread(threading.Event().wait)
        return []

    if "--installation" in sys.argv:
        probe.run_installation = stuck_installation
    sys.exit(probe.main(sys.argv[1:]))
    """
)


def _run(args: list[str], bound: float) -> tuple[subprocess.CompletedProcess, float]:
    env = {**os.environ, "PYTHONPATH": str(BACKEND)}
    started = time.monotonic()
    proc = subprocess.run(
        [sys.executable, "-c", _HARNESS, *args], cwd=BACKEND, env=env, capture_output=True, text=True, timeout=bound
    )
    return proc, time.monotonic() - started


def test_a_stuck_sdk_worker_is_a_timeout_and_the_process_still_exits(tmp_path):
    ca = tmp_path / "ca.pem"
    ca.write_text("-----BEGIN CERTIFICATE-----\nMA==\n-----END CERTIFICATE-----\n")
    proc, elapsed = _run(["rest", "--api-server", "https://127.0.0.1:9", "--ca-file", str(ca), "--timeout", "1"], 30)
    assert proc.returncode == 1, proc.stderr
    results = json.loads(proc.stdout)["results"]
    assert [r["outcome"] for r in results] == ["timeout"]
    assert results[0]["transport"] == "rest"
    assert elapsed < 15


def test_every_transport_is_bounded_on_its_own(tmp_path):
    ca = tmp_path / "ca.pem"
    ca.write_text("-----BEGIN CERTIFICATE-----\nMA==\n-----END CERTIFICATE-----\n")
    proc, elapsed = _run(
        ["all", "--api-server", "https://127.0.0.1:9", "--ca-file", str(ca), "--pod", "p", "--timeout", "1"], 60
    )
    results = json.loads(proc.stdout)["results"]
    assert [r["transport"] for r in results][:2] == ["rest", "exec"]
    assert results[0]["outcome"] == results[1]["outcome"] == "timeout"
    assert elapsed < 30


def test_a_stuck_installation_probe_is_a_timeout_and_the_process_still_exits():
    proc, elapsed = _run(["rest", "--installation", "--timeout", "1"], 30)
    assert proc.returncode == 1, proc.stderr
    results = json.loads(proc.stdout)["results"]
    assert [r["outcome"] for r in results] == ["timeout"]
    assert elapsed < 15
