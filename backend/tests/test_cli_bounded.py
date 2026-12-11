"""The diagnostic probes' bounded runner (app/cli/bounded.py) reports work as left running only when an executor
call is genuinely unfinished. A false report makes the probe end its process with os._exit, which inside a test
runner ends the run early with a success status."""

import asyncio
import threading

from app.cli.bounded import run_bounded


async def _finished_executor_work():
    await asyncio.to_thread(sum, range(1000))
    await asyncio.gather(*(asyncio.to_thread(len, "x") for _ in range(8)))
    return "done"


def test_finished_executor_work_is_never_reported_as_left_running():
    reports = [run_bounded(_finished_executor_work, 10, "bounded-test") for _ in range(200)]
    assert {result for result, _ in reports} == {"done"}
    assert [stuck for _, stuck in reports].count(True) == 0


def test_an_executor_call_still_blocked_after_the_work_returns_is_left_running():
    release = threading.Event()

    async def gives_up_on_a_blocked_call():
        try:
            await asyncio.wait_for(asyncio.to_thread(release.wait), 0.1)
        except TimeoutError:
            return "timed out"

    try:
        assert run_bounded(gives_up_on_a_blocked_call, 10, "bounded-test") == ("timed out", True)
    finally:
        release.set()


def test_work_past_the_deadline_has_no_result_and_is_left_running():
    release = threading.Event()

    async def blocked():
        await asyncio.to_thread(release.wait)

    try:
        assert run_bounded(blocked, 0.3, "bounded-test") == (None, True)
    finally:
        release.set()
