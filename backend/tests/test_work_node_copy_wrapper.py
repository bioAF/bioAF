"""The node-side copy wrapper (step 11, stage 6 "Recovering a disconnected copy").

Every Stop copy runs under one shared wrapper: an exclusive operation record created before the copy
starts, the copy in its own process group, a watchdog detached from the SSH channel that enforces the
timeout itself, and a final record the backend can read after a lost reply. These run the real wrapper
in a local shell (the SSH hop is the only part not exercised).
"""

import asyncio
import json
import os
import sys
import time

import pytest

from app.services import work_node_copy


async def _run(command: str, *, stdin: bytes = b"", detach_wait: float = 0) -> tuple[int, bytes]:
    proc = await asyncio.create_subprocess_exec(
        "bash", "-c", command, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE
    )
    out, _ = await proc.communicate(stdin)
    return proc.returncode, out


def _wrapped(tmp_path, op: str, copy: str, timeout: float = 5, grace: float = 0.5) -> str:
    return work_node_copy.wrapped_command(
        copy, operation_id=op, timeout=timeout, grace=grace, record_dir=str(tmp_path / "ops"), python=sys.executable
    )


def _record(tmp_path, op):
    return json.loads((tmp_path / "ops" / f"{op}.json").read_text())


@pytest.mark.asyncio
async def test_a_finished_copy_reports_its_exit_and_records_it(tmp_path):
    status, out = await _run(_wrapped(tmp_path, "op1", "echo hi > /dev/null; exit 3"))
    assert status == 3
    assert out.startswith(b"started\n")
    record = _record(tmp_path, "op1")
    assert record["operation"] == "op1" and record["exit"] == 3 and not record.get("timeout")
    assert record["pid"] and record["boot"]
    assert (os.stat(tmp_path / "ops").st_mode & 0o777) == 0o700


@pytest.mark.asyncio
async def test_a_copy_past_its_timeout_is_killed_with_its_group_and_recorded_as_timed_out(tmp_path):
    marker = tmp_path / "child-alive"
    # The copy ignores TERM and starts a grandchild; the whole group must still end.
    copy = f"trap '' TERM; (sleep 30; touch {marker}) & sleep 30"
    started = time.monotonic()
    status, out = await _run(_wrapped(tmp_path, "op2", copy, timeout=1, grace=0.3))
    assert time.monotonic() - started < 10
    assert status == work_node_copy.EXIT_TIMEOUT
    assert _record(tmp_path, "op2")["timeout"] is True
    await asyncio.sleep(1)
    assert not marker.exists()


@pytest.mark.asyncio
async def test_a_second_start_of_one_operation_is_refused(tmp_path):
    await _run(_wrapped(tmp_path, "op3", "true"))
    status, _ = await _run(_wrapped(tmp_path, "op3", "touch should-not-run"))
    assert status == work_node_copy.EXIT_DUPLICATE
    assert not (tmp_path / "should-not-run").exists()


@pytest.mark.asyncio
async def test_the_watchdog_keeps_enforcing_the_timeout_after_the_channel_is_gone(tmp_path):
    """The client gives up (its process is killed) while the copy runs; the detached watchdog still ends
    the copy at its timeout and records it."""
    command = _wrapped(tmp_path, "op4", "trap '' TERM; sleep 30", timeout=1, grace=0.3)
    proc = await asyncio.create_subprocess_exec("bash", "-c", command, stdout=asyncio.subprocess.PIPE)
    await asyncio.wait_for(proc.stdout.readline(), 5)  # started
    proc.kill()
    await proc.wait()
    for _ in range(50):
        if (tmp_path / "ops" / "op4.json").exists() and "timeout" in _record(tmp_path, "op4"):
            break
        await asyncio.sleep(0.1)
    assert _record(tmp_path, "op4")["timeout"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "contents,expected",
    [
        ({"operation": "op5", "boot": "B", "exit": 0}, "exited"),
        ({"operation": "op5", "boot": "B", "timeout": True}, "timeout"),
        ({"operation": "op5", "boot": "B", "pid": 1}, "running"),
        ({"operation": "op5", "boot": "OTHER", "timeout": True}, "unknown"),  # a reboot: the record says nothing
        ({"operation": "forged", "boot": "B", "exit": 0}, "unknown"),
        (None, "unknown"),  # missing record
    ],
)
def test_reading_an_operation_record(contents, expected):
    raw = b"" if contents is None else json.dumps(contents).encode()
    assert work_node_copy.read_record(raw, operation_id="op5", boot="B").state == expected
