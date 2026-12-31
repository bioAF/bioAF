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
