"""Retained reads bind their destination once and fall through on every failure (review round 2, findings 2 and 4).

Both implementations: EKS through real boto3 against the loopback CloudWatch receiver, GKE through the installed
Google SDK over a simulated transport. The source, configuration and scope are bound before credentials are
acquired and carried unchanged through every page; a configuration change during acquisition never redirects the
read. An ineligible launch acquires nothing. A client that cannot be built falls through to the saved copy, and a
read that names two head pods of one Job is ambiguous, as the live head decision is.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from app.adapters.compute.kubernetes import KubernetesComputeProvider
from app.adapters.compute.retained_logs_eks import EksRetainedLogs
from app.adapters.compute.retained_logs_gke import GkeRetainedLogs
from tests.support import cloud_logging as gcl
from tests.test_eks_retained_logs import CFG, GROUP, JOB, SAVED, UID, _event, _filter_calls
from tests.test_eks_retained_logs import eks as eks  # noqa: F401  (the shared loopback fixture)

pytestmark = pytest.mark.asyncio

OTHER = {"aws_account_id": "999999999999", "aws_region": "us-east-2", "gke_cluster_name": "someone-else"}


async def _logs(cfg, *, saved=SAVED, job_uid=UID, launch_id=None, provider=None):
    provider = provider or KubernetesComputeProvider()
    provider._cluster_config = dict(cfg)
    with (
        patch.object(provider, "_head_pod", AsyncMock(return_value=None)),
        patch.object(provider, "_read_saved_log", AsyncMock(return_value=saved)) as saved_read,
    ):
        shown = await provider._k8s_get_job_logs(JOB, run_id=7, job_uid=job_uid, launch_id=launch_id)
    return shown, saved_read


# --- Finding 2: one binding, before credentials ----------------------------------------------------------------


async def test_eks_a_configuration_change_during_acquisition_never_redirects_the_read(eks):
    eks.filter_pages = [
        {"events": [_event("first", 1)], "nextToken": "t1"},
        {"events": [], "nextToken": "t2"},
        {"events": [_event("second", 2)]},
    ]
    provider = KubernetesComputeProvider()
    original = EksRetainedLogs.prepare

    async def prepare(self, config):
        provider._cluster_config = dict(OTHER)  # another account's configuration lands mid-acquisition
        return await original(self, config)

    with patch.object(EksRetainedLogs, "prepare", prepare):
        shown, _ = await _logs(CFG, provider=provider)
    assert shown == "first\nsecond\n"
    calls = _filter_calls(eks)
    assert len(calls) == 3
    assert {c["logGroupName"] for c in calls} == {GROUP}


async def test_eks_an_ineligible_launch_acquires_no_credentials(eks):
    prepare = AsyncMock()
    with patch.object(EksRetainedLogs, "prepare", prepare):
        shown, _ = await _logs(CFG, job_uid=None)
    assert shown == SAVED
    assert prepare.await_count == 0
    assert _filter_calls(eks) == []


async def test_gke_a_configuration_change_during_acquisition_never_redirects_the_read(monkeypatch):
    cfg = {
        "gcp_project_id": gcl.PROJECT,
        "gcp_service_account_key": '{"type": "service_account"}',
        "gke_cluster_name": gcl.CLUSTER,
        "gke_cluster_location": gcl.LOCATION,
    }
    monkeypatch.setattr("app.platform.cloud_provider.backend_for", lambda seam: "gke")
    monkeypatch.setattr("app.adapters.compute.kubernetes._on_eks", lambda: False)
    provider = KubernetesComputeProvider()

    async def prepare(self, config):
        provider._cluster_config = {**cfg, "gcp_project_id": "another-project", "gke_cluster_name": "other"}
        return None

    pages = [[gcl.log_entry("first", job=JOB, uid=UID)], [], [gcl.log_entry("second", job=JOB, uid=UID)]]
    with gcl.cloud_logging(pages) as simulated, patch.object(GkeRetainedLogs, "prepare", prepare):
        shown, _ = await _logs(cfg, provider=provider)
    assert shown == "first\nsecond\n"
    assert simulated.fetched == 3
    assert [c.kwargs["project"] for c in simulated.ctor.call_args_list] == [gcl.PROJECT]
    for body in simulated.bodies:
        assert body["resourceNames"] == [f"projects/{gcl.PROJECT}"]
        assert f'cluster_name="{gcl.CLUSTER}"' in body["filter"]


async def test_gke_an_ineligible_launch_acquires_nothing(monkeypatch):
    monkeypatch.setattr("app.platform.cloud_provider.backend_for", lambda seam: "gke")
    monkeypatch.setattr("app.adapters.compute.kubernetes._on_eks", lambda: False)
    prepare = AsyncMock()
    cfg = {"gcp_project_id": gcl.PROJECT, "gke_cluster_name": gcl.CLUSTER}  # no location: not eligible
    with gcl.cloud_logging([[gcl.log_entry("x", job=JOB, uid=UID)]]) as simulated:
        with patch.object(GkeRetainedLogs, "prepare", prepare):
            shown, _ = await _logs(cfg)
    assert shown == SAVED
    assert prepare.await_count == 0
    assert simulated.fetched == 0


# --- Finding 4: client construction falls through; two heads are ambiguous -------------------------------------


async def test_eks_a_client_that_cannot_be_built_falls_through_to_the_saved_copy(eks):
    from botocore.exceptions import NoRegionError

    eks.filter_pages = [{"events": [_event("never", 1)]}]
    with patch("app.adapters.credentials.aws.AwsCredentialsProvider.client", side_effect=NoRegionError()):
        shown, saved_read = await _logs(CFG)
    assert shown == SAVED
    assert saved_read.await_count == 1


async def test_eks_cancellation_during_the_read_is_not_swallowed(eks, monkeypatch):
    eks.filter_pages = [{"events": [_event("never", 1)]}]
    started = asyncio.Event()
    original = EksRetainedLogs.prepare

    async def prepare(self, config):
        started.set()
        await asyncio.sleep(5)
        return await original(self, config)

    with patch.object(EksRetainedLogs, "prepare", prepare):
        task = asyncio.ensure_future(_logs(CFG))
        # Bounded (owner-approved, review round 6, finding 5): a read that never starts fails, never hangs.
        await asyncio.wait_for(started.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


@pytest.mark.parametrize("across_pages", [False, True])
async def test_eks_two_head_pods_of_one_job_are_ambiguous(eks, across_pages):
    other = {"pod": f"{JOB}-q9r8s", "pod_uid": "pod-uid-2"}
    if across_pages:
        eks.filter_pages = [
            {"events": [_event("head a", 1)], "nextToken": "t1"},
            {"events": [_event("head b", 2, **other)]},
        ]
    else:
        eks.filter_pages = [{"events": [_event("head a", 1), _event("head b", 2, **other)]}]
    shown, saved_read = await _logs(CFG)
    assert shown == SAVED
    assert saved_read.await_count == 1


async def test_eks_repeated_lines_from_one_head_survive(eks):
    eks.filter_pages = [
        {"events": [_event("same", 1), _event("same", 2)], "nextToken": "t1"},
        {"events": [_event("same", 3)]},
    ]
    shown, _ = await _logs(CFG)
    assert shown == "same\nsame\nsame\n"


@pytest.mark.parametrize("across_pages", [False, True])
async def test_gke_two_head_pods_of_one_job_are_ambiguous(monkeypatch, across_pages):
    monkeypatch.setattr("app.platform.cloud_provider.backend_for", lambda seam: "gke")
    monkeypatch.setattr("app.adapters.compute.kubernetes._on_eks", lambda: False)
    cfg = {
        "gcp_project_id": gcl.PROJECT,
        "gcp_service_account_key": '{"type": "service_account"}',
        "gke_cluster_name": gcl.CLUSTER,
        "gke_cluster_location": gcl.LOCATION,
    }
    a = gcl.log_entry("head a", job=JOB, uid=UID)
    b = gcl.log_entry("head b", job=JOB, uid=UID, pod=f"{JOB}-q9r8s")
    pages = [[a], [b]] if across_pages else [[a, b]]
    with gcl.cloud_logging(pages):
        shown, _ = await _logs(cfg)
    assert shown == SAVED


# --- Review round 6, finding 4: retained access does not depend on the Kubernetes client ------------------------


def _client(provider, cfg, state):
    """The diagnostic's cluster client: unavailable, bound to the configured cluster (its Job is gone), or on
    another cluster than the settings name."""
    from types import SimpleNamespace

    from tests.support.bound_cluster import bind

    if state == "unavailable":
        return AsyncMock(side_effect=RuntimeError("client unavailable"))
    other = {**cfg, "gke_cluster_endpoint": "https://another.invalid"} if state == "other-cluster" else cfg
    return AsyncMock(return_value=bind(provider, SimpleNamespace(), other))


async def _logs_with_client(cfg, state):
    from tests.support.bound_cluster import with_identity

    provider = KubernetesComputeProvider()
    cfg = with_identity(cfg)
    provider._cluster_config = dict(cfg)
    with patch.object(provider, "_acquire", _client(provider, cfg, state)):
        return await _logs(cfg, provider=provider)


@pytest.mark.parametrize("state", ["unavailable", "bound", "other-cluster"])
async def test_eks_the_retained_read_survives_a_kube_client_outage(eks, state):
    eks.filter_pages = [{"events": [_event("mine", 1)]}]
    shown, _ = await _logs_with_client(CFG, state)
    if state == "other-cluster":
        # A client on another cluster is conflicting evidence: no provider request, only the saved copy.
        assert shown == SAVED and _filter_calls(eks) == []
    else:
        assert shown == "mine\n"
        assert [c["logGroupName"] for c in _filter_calls(eks)] == [GROUP]


@pytest.mark.parametrize("state", ["unavailable", "bound", "other-cluster"])
async def test_gke_the_retained_read_survives_a_kube_client_outage(monkeypatch, state):
    cfg = {
        "gcp_project_id": gcl.PROJECT,
        "gke_cluster_name": gcl.CLUSTER,
        "gke_cluster_location": gcl.LOCATION,
    }
    monkeypatch.setattr("app.platform.cloud_provider.backend_for", lambda seam: "gke")
    monkeypatch.setattr("app.adapters.compute.kubernetes._on_eks", lambda: False)
    with (
        gcl.cloud_logging([[gcl.log_entry("mine", job=JOB, uid=UID)]]) as simulated,
        patch.object(GkeRetainedLogs, "prepare", AsyncMock(return_value=None)),
    ):
        shown, _ = await _logs_with_client(cfg, state)
    if state == "other-cluster":
        assert shown == SAVED and simulated.fetched == 0
    else:
        assert shown == "mine\n"
        assert [body["resourceNames"] for body in simulated.bodies] == [[f"projects/{gcl.PROJECT}"]]
