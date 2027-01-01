"""GKE retained logs through the installed google-cloud-logging SDK (review round 2, finding 1).

The client is the real SDK over a simulated HTTP transport (``tests/support/cloud_logging.py``): what
``list_entries`` returns, how it pages and how it parses entries are the SDK's own, so an adapter written against
an interface the SDK does not have fails here.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from app.adapters.compute.kubernetes import KubernetesComputeProvider
from tests.support.cloud_logging import CLUSTER, LOCATION, NAMESPACE, PROJECT, cloud_logging, log_entry

JOB = "bioaf-pipeline-9-1765700000"
UID = "0f8b2c1e-7d3a-4b5e-9c6f-123456789abc"
CFG = {
    "gcp_project_id": PROJECT,
    "gcp_service_account_key": '{"type": "service_account"}',
    "gke_cluster_name": CLUSTER,
    "gke_cluster_location": LOCATION,
}
SAVED = "a saved copy that must not be shown when the retained log answers\n"


def _provider() -> KubernetesComputeProvider:
    provider = KubernetesComputeProvider()
    provider._cluster_config = dict(CFG)
    return provider


async def _shown(pages, *, saved=None, job_uid=UID, launch_id=None, **transport):
    provider = _provider()
    with (
        cloud_logging(pages, **transport) as simulated,
        patch.object(provider, "_head_pod", AsyncMock(return_value=None)),
        patch.object(provider, "_read_saved_log", AsyncMock(return_value=saved)) as saved_read,
        patch("app.adapters.compute.kubernetes._on_eks", return_value=False),
        patch("app.platform.cloud_provider.backend_for", return_value="gke"),
    ):
        shown = await provider._k8s_get_job_logs(JOB, run_id=9, job_uid=job_uid, launch_id=launch_id)
    return shown, simulated, saved_read


def _e(text, **kw):
    kw.setdefault("job", JOB)
    kw.setdefault("uid", UID)
    return log_entry(text, **kw)


@pytest.mark.asyncio
async def test_the_retained_log_is_shown_with_no_live_pod_and_no_saved_copy():
    shown, simulated, _ = await _shown([[_e("hello"), _e("world")]])
    assert shown == "hello\nworld\n"
    body = simulated.bodies[0]
    assert body["resourceNames"] == [f"projects/{PROJECT}"]
    assert body["orderBy"] == "timestamp asc"
    for clause in (
        f'resource.labels.cluster_name="{CLUSTER}"',
        f'resource.labels.location="{LOCATION}"',
        f'resource.labels.namespace_name="{NAMESPACE}"',
        'resource.labels.container_name="pipeline"',
        f'labels."k8s-pod/job-name"="{JOB}"',
        f'labels."k8s-pod/batch_kubernetes_io/controller-uid"="{UID}"',
    ):
        assert clause in body["filter"]


@pytest.mark.asyncio
async def test_the_retained_log_beats_a_distinct_saved_copy():
    shown, _, saved_read = await _shown([[_e("retained line")]], saved=SAVED)
    assert shown == "retained line\n"
    assert saved_read.await_count == 0


@pytest.mark.asyncio
async def test_a_run_from_before_uids_reads_its_name_scoped_entries():
    """Owner decision (2026-12-14): a launch recorded without a Job UID or launch id keeps the name-scoped read."""
    shown, simulated, _ = await _shown([[_e("older run", uid="any-uid")]], job_uid=None)
    assert shown == "older run\n"
    assert "controller-uid" not in simulated.bodies[0]["filter"]


@pytest.mark.asyncio
async def test_the_older_uid_label_is_accepted_too():
    shown, _, _ = await _shown([[_e("old label", uid_label="k8s-pod/controller-uid")]])
    assert shown == "old label\n"


@pytest.mark.asyncio
async def test_empty_intermediate_pages_are_followed_to_the_end():
    pages = [[_e("first")], [], [], [_e("second"), _e("")], [], [_e("third")]]
    shown, simulated, _ = await _shown(pages)
    assert shown == "first\nsecond\n\nthird\n"
    assert simulated.fetched == len(pages)


@pytest.mark.asyncio
async def test_a_failure_after_a_prefix_falls_through_to_the_saved_copy_without_the_prefix():
    shown, simulated, saved_read = await _shown([[_e("prefix")], [_e("never")]], saved=SAVED, fail_at=1)
    assert shown == SAVED
    assert simulated.fetched == 2
    assert saved_read.await_count == 1


@pytest.mark.asyncio
async def test_a_failure_after_a_prefix_with_no_saved_copy_shows_no_partial_log():
    shown, _, _ = await _shown([[_e("prefix")], [_e("never")]], fail_at=1)
    assert "prefix" not in shown
    assert shown.startswith("No logs available")


@pytest.mark.asyncio
async def test_structured_and_blank_entries_keep_their_lines():
    shown, _, _ = await _shown([[_e("plain"), _e({"message": "structured"}), _e(None), _e("   ")]])
    assert shown == "plain\nstructured\n\n   \n"


@pytest.mark.asyncio
async def test_an_entry_of_another_launch_falls_through_to_the_saved_copy():
    shown, _, _ = await _shown([[_e("mine"), _e("someone else's", uid="another-uid")]], saved=SAVED)
    assert shown == SAVED


# --- Review round 2, open items (1, 2 and 4): every continuation is within the shared budget ----------------------


@pytest.mark.asyncio
async def test_a_read_cancelled_during_its_first_request_requests_no_further_page():
    import asyncio
    import threading

    gate = threading.Event()
    provider = _provider()
    pages = [[]] * 6 + [[_e("late marker")]]
    with (
        cloud_logging(pages, gate=gate) as simulated,
        patch.object(provider, "_head_pod", AsyncMock(return_value=None)),
        patch.object(provider, "_read_saved_log", AsyncMock(return_value=SAVED)),
        patch("app.adapters.compute.kubernetes._on_eks", return_value=False),
        patch("app.platform.cloud_provider.backend_for", return_value="gke"),
    ):
        task = asyncio.ensure_future(provider._k8s_get_job_logs(JOB, run_id=9, job_uid=UID))
        # Bounded (owner-approved, review round 6, finding 5): a request that never starts fails, never hangs.
        for _ in range(500):
            if simulated.fetched or task.done():
                break
            await asyncio.sleep(0.01)
        assert simulated.fetched == 1, "the retained read never started its first request"
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        gate.set()
        await asyncio.sleep(0.3)
    assert simulated.fetched == 1


@pytest.mark.asyncio
async def test_a_deadline_that_expires_during_the_first_request_requests_no_further_page(monkeypatch):
    import asyncio
    import threading

    from app.adapters.compute import kubernetes

    monkeypatch.setattr(kubernetes, "CLOUD_LOGGING_DEADLINE_SECONDS", 0.1)
    gate = threading.Event()
    pages = [[]] * 6 + [[_e("late marker")]]
    provider = _provider()
    with (
        cloud_logging(pages, gate=gate) as simulated,
        patch.object(provider, "_head_pod", AsyncMock(return_value=None)),
        patch.object(provider, "_read_saved_log", AsyncMock(return_value=SAVED)),
        patch("app.adapters.compute.kubernetes._on_eks", return_value=False),
        patch("app.platform.cloud_provider.backend_for", return_value="gke"),
    ):
        shown = await provider._k8s_get_job_logs(JOB, run_id=9, job_uid=UID)
        gate.set()
        await asyncio.sleep(0.3)
    assert shown == SAVED and "late marker" not in shown
    assert simulated.fetched == 1
    assert 0 < simulated.timeouts[0] <= 0.1  # the request itself is bounded by what remains of the budget


@pytest.mark.asyncio
async def test_an_entry_recorded_in_another_project_is_not_this_installations():
    shown, _, _ = await _shown([[_e("mine"), _e("theirs", project_id="another-project")]], saved=SAVED)
    assert shown == SAVED
