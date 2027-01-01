"""System Logs after the head pod is gone on EKS: the collector's CloudWatch Logs events, or the existing fallback.

The real compute adapter's ``_k8s_get_job_logs`` runs with the head pod gone and the saved RAW copy controlled per
test; CloudWatch Logs is the loopback receiver (real boto3 requests, scripted pages). Every Google client is a
trap. A complete, proven answer is returned whole; anything else (no match, denied, ambiguous, truncated, over a
limit, a broken continuation, a timeout) falls through to the saved copy without a partial prefix.
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest

from app.adapters.compute import kubernetes
from app.adapters.compute.kubernetes import KubernetesComputeProvider
from tests.support import cloudwatch_logs

pytestmark = pytest.mark.asyncio

JOB = "bioaf-pipeline-7-1765700000"
UID = "0f8b2c1e-7d3a-4b5e-9c6f-123456789abc"
POD = f"{JOB}-x7k2p"
NS = "bioaf-pipelines"
CLUSTER = "bioaf-acme-1"
GROUP = "/bioaf/123456789012-us-west-1/workload"
CFG = {
    "aws_account_id": "123456789012",
    "aws_region": "us-west-1",
    "gke_cluster_name": CLUSTER,
    "gcp_project_id": "stale",
}
SAVED = "saved copy final line\n"


def _event(line: str, ts: int, **overrides) -> dict:
    record = {
        "log": line,
        "stream": "stdout",
        "cluster": CLUSTER,
        "installation": "123456789012-us-west-1",
        "namespace": NS,
        "pod": POD,
        "pod_uid": "pod-uid-1",
        "container": "pipeline",
        "job": JOB,
        "job_uid": UID,
    }
    record.update(overrides)
    return {"timestamp": ts, "message": json.dumps(record), "logStreamName": f"{CLUSTER}.{NS}.{record['pod']}"}


@pytest.fixture
def eks(monkeypatch):
    def trap(*args, **kwargs):
        raise AssertionError("a Google client was constructed on EKS")

    monkeypatch.setattr("google.cloud.logging.Client", trap)
    monkeypatch.setattr(kubernetes, "_on_eks", lambda: True)
    monkeypatch.setattr(
        "app.platform.cloud_provider.backend_for", lambda seam: {"cluster_auth": "eks"}.get(seam, "aws")
    )
    with cloudwatch_logs.running(monkeypatch) as receiver:
        yield receiver


async def _logs(receiver, *, saved: str | None = SAVED, job_uid: str | None = UID, cfg: dict | None = None) -> str:
    provider = KubernetesComputeProvider()
    provider._cluster_config = dict(cfg or CFG)
    with (
        patch.object(provider, "_head_pod", AsyncMock(return_value=None)),
        patch.object(provider, "_read_saved_log", AsyncMock(return_value=saved)),
    ):
        return await provider._k8s_get_job_logs(JOB, run_id=7, job_uid=job_uid)


def _filter_calls(receiver) -> list[dict]:
    return [c.body for c in receiver.calls if c.operation == "FilterLogEvents"]


async def test_the_retained_service_answers_before_the_saved_copy(eks):
    eks.filter_pages = [{"events": [_event("first", 1), _event("retained final line", 2)]}]
    assert await _logs(eks) == "first\nretained final line\n"
    [request] = _filter_calls(eks)
    assert request["logGroupName"] == GROUP
    assert request["logStreamNamePrefix"] == f"{CLUSTER}.{NS}.{JOB}-"
    assert request["filterPattern"] == '{ $.job_uid = "' + UID + '" }'
    since = datetime.fromtimestamp(request["startTime"] / 1000, timezone.utc)
    assert abs((datetime.now(timezone.utc) - since) - timedelta(days=30)) < timedelta(minutes=5)


async def test_with_the_saved_copy_removed_the_retained_service_still_answers(eks):
    eks.filter_pages = [{"events": [_event("only retained", 1)]}]
    assert await _logs(eks, saved=None) == "only retained\n"


async def test_no_match_falls_back_to_the_saved_copy(eks):
    eks.filter_pages = [{"events": []}]
    assert await _logs(eks) == SAVED


async def test_a_run_without_a_recorded_job_uid_never_reads_cloudwatch(eks):
    assert await _logs(eks, job_uid=None) == SAVED
    assert _filter_calls(eks) == []


async def test_continuation_is_followed_through_short_and_empty_pages(eks):
    eks.filter_pages = [
        {"events": [_event("a", 1)], "nextToken": "t1"},
        {"events": [], "nextToken": "t2"},
        {"events": [_event("", 2), _event("a", 3)], "nextToken": "t3"},
        {"events": [_event("  c  ", 4)]},
    ]
    assert await _logs(eks) == "a\n\na\n  c  \n"
    assert [c.get("nextToken") for c in _filter_calls(eks)] == [None, "t1", "t2", "t3"]


async def test_a_repeated_token_falls_through_without_a_partial_prefix(eks):
    eks.filter_pages = [
        {"events": [_event("partial", 1)], "nextToken": "t1"},
        {"events": [_event("more", 2)], "nextToken": "t1"},
    ]
    assert await _logs(eks) == SAVED


@pytest.mark.parametrize(
    "forged",
    [
        {"job_uid": "another-launch"},
        {"job": "bioaf-pipeline-8-1"},
        {"cluster": "another-cluster"},
        {"namespace": "elsewhere"},
        {"container": "task"},
        {"pod": "unrelated-pod"},
    ],
)
async def test_an_event_that_does_not_prove_the_recorded_head_makes_the_whole_read_unusable(eks, forged):
    eks.filter_pages = [{"events": [_event("mine", 1), _event("forged secret", 2, **forged)]}]
    shown = await _logs(eks)
    assert shown == SAVED and "forged" not in shown


async def test_a_denied_query_falls_through(eks):
    eks.script("FilterLogEvents", error="AccessDeniedException")
    assert await _logs(eks) == SAVED


async def test_over_the_entry_or_byte_limit_falls_through(eks, monkeypatch):
    monkeypatch.setattr(kubernetes, "CLOUD_LOGGING_MAX_ENTRIES", 2)
    eks.filter_pages = [{"events": [_event("1", 1), _event("2", 2), _event("3", 3)]}]
    assert await _logs(eks) == SAVED
    monkeypatch.setattr(kubernetes, "CLOUD_LOGGING_MAX_ENTRIES", 200_000)
    monkeypatch.setattr(kubernetes, "CLOUD_LOGGING_MAX_BYTES", 8)
    eks.filter_pages = [{"events": [_event("ééééé", 1)]}]
    assert await _logs(eks) == SAVED


async def test_a_slow_page_after_partial_results_falls_through_within_the_deadline(eks, monkeypatch):
    monkeypatch.setattr(kubernetes, "CLOUD_LOGGING_DEADLINE_SECONDS", 0.5)
    eks.filter_pages = [{"events": [_event("early", 1)], "nextToken": "t1"}, {"events": [_event("late", 2)]}]
    eks.script("FilterLogEvents", delay=0.0, times=1)  # first page answers at once
    real = eks.handle

    def slow_second(operation, body, headers):
        if operation == "FilterLogEvents" and body.get("nextToken"):
            time.sleep(2.0)
        return real(operation, body, headers)

    eks.handle = slow_second
    started = time.monotonic()
    assert await _logs(eks) == SAVED
    assert time.monotonic() - started < 1.5


async def test_reads_are_bounded_while_abandoned_workers_settle(eks, monkeypatch):
    import threading

    monkeypatch.setattr(kubernetes, "_RETAINED_READS", threading.BoundedSemaphore(1))
    kubernetes._RETAINED_READS.acquire()
    try:
        eks.filter_pages = [{"events": [_event("never read", 1)]}]
        assert await _logs(eks) == SAVED
        assert _filter_calls(eks) == []
    finally:
        kubernetes._RETAINED_READS.release()


# --- Review round 1, finding 7: every recorded identity is checked, one field at a time ----------------------

DISTINCT = "the distinct saved copy for this launch\n"


async def _logs_with_head(receiver, pod_uid: str, *, saved: str = DISTINCT) -> str:
    """The head pod still exists (its UID observed) but its own log cannot be read, so the retained read runs."""
    from types import SimpleNamespace

    from tests.support.bound_cluster import bind, with_identity

    provider = KubernetesComputeProvider()
    provider._cluster_config = with_identity(CFG)
    pod = SimpleNamespace(metadata=SimpleNamespace(uid=pod_uid, name=POD), status=None)
    # Owner-approved change (review round 6, finding 5): the live lookup has a cluster client bound to the
    # configured cluster (without one no head pod is observed, and the read is not constrained by its UID).
    handle = bind(provider, SimpleNamespace(), provider._cluster_config)
    with (
        patch.object(provider, "_acquire", AsyncMock(return_value=handle)),
        patch.object(provider, "_head_pod", AsyncMock(return_value=(object(), pod, UID))),
        patch.object(provider, "_read_head_log", AsyncMock(return_value=None)),
        patch.object(provider, "_read_saved_log", AsyncMock(return_value=saved)),
    ):
        return await provider._k8s_get_job_logs(JOB, run_id=7, job_uid=UID, launch_id="a" * 32)


@pytest.mark.parametrize(
    "changed",
    [
        {"installation": "999999999999-us-west-1"},
        {"installation": None},
        {"pod_uid": None},
        {"pod_uid": ""},
        {"job_uid": None},
        {"cluster": None},
        {"log": None},
    ],
)
async def test_one_conflicting_or_missing_identity_field_makes_the_read_unusable(eks, changed):
    eks.filter_pages = [{"events": [_event("mine", 1), _event("changed secret", 2, **changed)]}]
    shown = await _logs(eks, saved=DISTINCT)
    assert shown == DISTINCT and "secret" not in shown


async def test_one_pod_may_not_carry_two_pod_uids(eks):
    eks.filter_pages = [{"events": [_event("mine", 1), _event("replayed secret", 2, pod_uid="pod-uid-2")]}]
    assert await _logs(eks, saved=DISTINCT) == DISTINCT


async def test_an_observed_head_pods_uid_must_match_every_event(eks):
    eks.filter_pages = [{"events": [_event("mine", 1)]}]
    assert await _logs_with_head(eks, "pod-uid-1") == "mine\n"
    eks.filter_pages = [{"events": [_event("another pod's secret", 1)]}]
    assert await _logs_with_head(eks, "pod-uid-observed") == DISTINCT


async def test_events_out_of_time_order_are_never_reordered_or_shown(eks):
    eks.filter_pages = [{"events": [_event("second", 2), _event("first", 1)]}]
    assert await _logs(eks, saved=DISTINCT) == DISTINCT


# --- Review round 1, finding 8: limits and the deadline bound the work actually done ---------------------------


def _pages(n: int, line: str = "x") -> list[dict]:
    return [
        {"events": [_event(f"{line}{i}", i + 1)], **({"nextToken": f"t{i}"} if i < n - 1 else {})} for i in range(n)
    ]


async def test_an_entry_over_the_byte_limit_stops_the_read_on_its_first_page(eks, monkeypatch):
    monkeypatch.setattr(kubernetes, "CLOUD_LOGGING_MAX_BYTES", 4)
    eks.filter_pages = _pages(12, "longer-than-four-bytes-")
    assert await _logs(eks) == SAVED
    assert len(_filter_calls(eks)) == 1


async def test_an_entry_over_the_entry_limit_stops_the_read_where_it_is_reached(eks, monkeypatch):
    monkeypatch.setattr(kubernetes, "CLOUD_LOGGING_MAX_ENTRIES", 2)
    eks.filter_pages = _pages(12)
    assert await _logs(eks) == SAVED
    assert len(_filter_calls(eks)) == 3


def _slow(eks, seconds: float) -> None:
    real = eks.handle

    def slow(operation, body, headers):
        if operation == "FilterLogEvents":
            time.sleep(seconds)
        return real(operation, body, headers)

    eks.handle = slow


async def _settled(predicate, timeout: float = 2.0) -> bool:
    import asyncio

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.01)
    return predicate()


def _slots_free() -> bool:
    return kubernetes._RETAINED_READS._value == kubernetes.RETAINED_READ_WORKERS


async def test_the_deadline_stops_paging_and_the_slot_comes_back(eks, monkeypatch):
    monkeypatch.setattr(kubernetes, "CLOUD_LOGGING_DEADLINE_SECONDS", 0.12)
    eks.filter_pages = _pages(12)
    _slow(eks, 0.05)
    assert await _logs(eks) == SAVED
    assert await _settled(_slots_free)
    calls = len(_filter_calls(eks))
    assert calls <= 4
    time.sleep(0.2)
    assert len(_filter_calls(eks)) == calls  # nothing keeps reading after the slot came back


async def test_the_deadline_is_checked_between_empty_pages(eks, monkeypatch):
    monkeypatch.setattr(kubernetes, "CLOUD_LOGGING_DEADLINE_SECONDS", 0.12)
    eks.filter_pages = [{"events": [], "nextToken": f"t{i}"} for i in range(40)] + [{"events": [_event("late", 1)]}]
    _slow(eks, 0.02)
    assert await _logs(eks) == SAVED
    assert await _settled(_slots_free)
    assert len(_filter_calls(eks)) < 15


async def test_credential_time_counts_against_the_one_deadline(eks, monkeypatch):
    import asyncio

    from app.adapters.compute.retained_logs_eks import EksRetainedLogs

    monkeypatch.setattr(kubernetes, "CLOUD_LOGGING_DEADLINE_SECONDS", 0.3)
    real_prepare = EksRetainedLogs.prepare

    async def slow_prepare(self, config):
        await asyncio.sleep(0.2)
        return await real_prepare(self, config)

    monkeypatch.setattr(EksRetainedLogs, "prepare", slow_prepare)
    eks.filter_pages = _pages(12)
    _slow(eks, 0.04)
    started = time.monotonic()
    assert await _logs(eks) == SAVED
    assert time.monotonic() - started < 0.45
    assert await _settled(_slots_free)
    assert len(_filter_calls(eks)) <= 4


async def test_a_cancelled_read_stops_paging_and_frees_its_slot(eks, monkeypatch):
    import asyncio

    eks.filter_pages = _pages(40)
    _slow(eks, 0.03)
    task = asyncio.ensure_future(_logs(eks))
    await asyncio.sleep(0.15)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await _settled(_slots_free)
    calls = len(_filter_calls(eks))
    time.sleep(0.2)
    assert len(_filter_calls(eks)) == calls < 40


async def test_a_provider_error_after_a_partial_answer_falls_through_and_frees_the_slot(eks):
    eks.filter_pages = [{"events": [_event("partial", 1)], "nextToken": "t1"}]
    real = eks.handle

    def fail_second(operation, body, headers):
        if operation == "FilterLogEvents" and body.get("nextToken"):
            return 500, {"__type": "ServiceUnavailableException", "message": "down"}
        return real(operation, body, headers)

    eks.handle = fail_second
    assert await _logs(eks) == SAVED
    assert await _settled(_slots_free)


async def test_the_head_pod_lookup_uses_the_one_job_identity_check(monkeypatch):
    """Review round 1, finding 7: _head_pod kept its own copy of _verified_uid's rule."""
    from types import SimpleNamespace

    provider = KubernetesComputeProvider()
    job = SimpleNamespace(metadata=SimpleNamespace(labels={kubernetes.PIPELINE_RUN_LABEL: "7"}, uid=UID))
    batch = SimpleNamespace(read_namespaced_job=lambda **_kw: job)
    core = SimpleNamespace(list_namespaced_pod=lambda **_kw: SimpleNamespace(items=[]))
    monkeypatch.setattr(provider, "_ensure_cluster_config_fresh", AsyncMock())
    monkeypatch.setattr(provider, "_get_k8s_core_client", lambda: core)
    monkeypatch.setattr(provider, "_get_k8s_batch_client", lambda: batch)
    calls = []

    def refuse(job, job_id, run_id, job_uid):
        calls.append((job_id, run_id, job_uid))
        raise kubernetes._JobIdentityMismatch(job_id)

    monkeypatch.setattr(KubernetesComputeProvider, "_verified_uid", staticmethod(refuse))
    with pytest.raises(kubernetes._JobIdentityMismatch):
        await provider._head_pod(JOB, NS, 7, UID)
    assert calls == [(JOB, 7, UID)]
