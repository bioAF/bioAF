"""A Pipeline Run's scheduling evidence and its unschedulable failure behave the same on GKE and EKS.

The real Kubernetes reader (``get_task_scheduling``) feeds the existing monitor decision
(``PipelineMonitorService._fail_if_unschedulable``) on each cluster backend. Pods are the run's own,
selected by its run-id label in the pipelines namespace; another run's pods never count.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.adapters.compute.kubernetes import KubernetesComputeProvider
from app.services.pipeline_monitor_service import UNSCHEDULABLE_GRACE_SECONDS, PipelineMonitorService
from app.settings_contract import ComputeMode
from tests.test_pipeline_unschedulable import running_k8s_run  # noqa: F401  (fixture)

SCALE_UP = "0/2 nodes are available: 2 node(s) didn't match Pod's node affinity/selector. pod triggered scale-up"
NO_CAPACITY = "0/3 nodes are available: 3 Insufficient cpu. pod didn't trigger scale-up: max node group size reached"


def _pod(*, node=None, phase="Pending", unschedulable: str | None = None):
    pod = MagicMock()
    pod.spec.node_name = node
    pod.status.phase = phase
    conditions = []
    if unschedulable is not None:
        condition = MagicMock(type="PodScheduled", status="False", reason="Unschedulable", message=unschedulable)
        conditions.append(condition)
    pod.status.conditions = conditions
    return pod


class _Cluster:
    """Pods by run id; a list call returns only the selected run's pods in the asked namespace."""

    def __init__(self, pods_by_run: dict[int, list], fail: bool = False):
        self.pods_by_run = pods_by_run
        self.fail = fail
        self.asked: list[tuple[str, str]] = []

    def list_namespaced_pod(self, namespace, label_selector):
        self.asked.append((namespace, label_selector))
        if self.fail:
            raise RuntimeError("unreachable")
        key, _, value = label_selector.partition("=")
        assert key == "bioaf.io/run-id"
        return MagicMock(items=list(self.pods_by_run.get(int(value), [])) if namespace == "bioaf-pipelines" else [])


@pytest.fixture(params=["gke", "eks"])
def provider(request, mode_adapter_factory, monkeypatch):
    monkeypatch.setattr(
        "app.platform.cloud_provider.backend_for", lambda seam: request.param if seam == "cluster_auth" else "x"
    )
    p = mode_adapter_factory(KubernetesComputeProvider, mode=ComputeMode.KUBERNETES)
    p.cancel_job = AsyncMock()
    return p


def _use(provider, cluster: _Cluster):
    provider._get_k8s_core_client = lambda: cluster


async def _decide(session, run, provider) -> bool:
    return await PipelineMonitorService._fail_if_unschedulable(session, run, provider)


def _overdue(run):
    started = datetime.now(timezone.utc) - timedelta(seconds=UNSCHEDULABLE_GRACE_SECONDS + 60)
    run.provider_metadata = {"unschedulable_since": started.isoformat()}


@pytest.mark.asyncio
async def test_nodes_still_joining_are_not_unschedulable(session, running_k8s_run, provider):  # noqa: F811
    _use(provider, _Cluster({running_k8s_run.id: [_pod(), _pod()]}))
    scheduling = await provider.get_task_scheduling(running_k8s_run.id)
    assert (scheduling["tasks"], scheduling["unschedulable"], scheduling["scheduled"]) == (2, 0, 0)
    _overdue(running_k8s_run)
    assert await _decide(session, running_k8s_run, provider) is False
    assert running_k8s_run.status == "running"


@pytest.mark.asyncio
async def test_scale_from_zero_waits_through_the_grace_period(session, running_k8s_run, provider):  # noqa: F811
    _use(provider, _Cluster({running_k8s_run.id: [_pod(unschedulable=SCALE_UP)]}))
    assert await _decide(session, running_k8s_run, provider) is False
    assert running_k8s_run.status == "running"
    assert running_k8s_run.provider_metadata.get("unschedulable_since")


@pytest.mark.asyncio
async def test_continuous_unschedulability_fails_the_run_and_cancels_its_job(session, running_k8s_run, provider):  # noqa: F811
    _use(provider, _Cluster({running_k8s_run.id: [_pod(unschedulable=NO_CAPACITY)] * 3}))
    _overdue(running_k8s_run)
    assert await _decide(session, running_k8s_run, provider) is True
    assert running_k8s_run.status == "failed"
    assert running_k8s_run.failure_reason == "resource_exhausted"
    assert "Insufficient cpu" in (running_k8s_run.error_message or "")
    provider.cancel_job.assert_awaited_once_with(
        running_k8s_run.compute_job_ref, run_id=running_k8s_run.id, namespace=running_k8s_run.k8s_namespace
    )


@pytest.mark.asyncio
async def test_a_placed_task_recovers_the_run_and_resets_the_clock(session, running_k8s_run, provider):  # noqa: F811
    pods = [_pod(node="ip-10-0-1-5", phase="Running"), _pod(unschedulable=NO_CAPACITY)]
    _use(provider, _Cluster({running_k8s_run.id: pods}))
    _overdue(running_k8s_run)
    assert await _decide(session, running_k8s_run, provider) is False
    assert running_k8s_run.status == "running"
    assert "unschedulable_since" not in (running_k8s_run.provider_metadata or {})


@pytest.mark.asyncio
async def test_a_failed_observation_never_fails_the_run(session, running_k8s_run, provider):  # noqa: F811
    _use(provider, _Cluster({}, fail=True))
    assert await provider.get_task_scheduling(running_k8s_run.id) is None
    _overdue(running_k8s_run)
    assert await _decide(session, running_k8s_run, provider) is False
    assert running_k8s_run.status == "running"


@pytest.mark.asyncio
async def test_only_the_runs_own_pods_are_evidence(session, running_k8s_run, provider):  # noqa: F811
    other_run = running_k8s_run.id + 1000
    cluster = _Cluster({other_run: [_pod(unschedulable=NO_CAPACITY)] * 5})
    _use(provider, cluster)
    _overdue(running_k8s_run)
    assert await _decide(session, running_k8s_run, provider) is False
    assert running_k8s_run.status == "running"
    assert cluster.asked == [("bioaf-pipelines", f"bioaf.io/run-id={running_k8s_run.id}")]
