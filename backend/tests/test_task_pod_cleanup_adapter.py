"""The Kubernetes adapter removes a finished launch's leftover task pods, and only those.

Nextflow creates task pods itself; deleting the head Job does not remove them (blackbird run 12 left
four Pending task pods behind). The adapter deletes a pod only when it carries both the run ID and the
run's own launch ID, re-checks those labels on every pod it lists, never touches the head pod, and
deletes each pod under its UID, so a different pod that later takes the same name is never deleted.
It also reports whether the head pod can still create tasks, so the caller knows when it is done.
Identical on GKE and EKS: both go through this adapter.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from kubernetes.client.rest import ApiException

from app.adapters.compute.kubernetes import KubernetesComputeProvider
from app.settings_contract import ComputeMode

pytestmark = pytest.mark.asyncio

RUN = 12
LAUNCH = "2747b41b5d014d51a4cca4af2d99240c"
OTHER_LAUNCH = "0123456789abcdef0123456789abcdef"
JOB = "bioaf-pipeline-12-1797388011"
JOB_UID = "11111111-2222-3333-4444-555555555555"
NS = "bioaf-pipelines"


def _pod(name, *, labels, uid=None, phase="Pending", owner_uid=None, deleting=False):
    owners = [SimpleNamespace(kind="Job", uid=owner_uid)] if owner_uid else []
    return SimpleNamespace(
        metadata=SimpleNamespace(
            name=name,
            uid=uid or f"uid-{name}",
            labels=labels,
            owner_references=owners,
            deletion_timestamp="2026-12-16T00:00:00Z" if deleting else None,
        ),
        status=SimpleNamespace(phase=phase, container_statuses=[]),
        spec=SimpleNamespace(node_name=None),
    )


def _task(name, launch=LAUNCH, run=RUN, **kw):
    labels = {"bioaf.io/run-id": str(run), "nextflow.io/app": "nextflow"}
    if launch:
        labels["bioaf.io/launch-id"] = launch
    return _pod(name, labels=labels, **kw)


def _head(phase="Running", uid=JOB_UID, deleting=False):
    return _pod(
        f"{JOB}-abcde",
        labels={"job-name": JOB, "controller-uid": uid, "bioaf.io/run-id": str(RUN), "bioaf.io/launch-id": LAUNCH},
        phase=phase,
        owner_uid=uid,
        deleting=deleting,
    )


class FakeCore:
    """A namespace of pods. Honors label selectors unless told to ignore them."""

    def __init__(self, pods, *, honor_selector=True, fail_delete=(), fail_list=False):
        self.pods = {p.metadata.name: p for p in pods}
        self.honor_selector = honor_selector
        self.fail_delete = set(fail_delete)
        self.fail_list = fail_list
        self.deletes: list[tuple[str, str | None]] = []
        self.selectors: list[str] = []

    def list_namespaced_pod(self, namespace, label_selector=""):
        if self.fail_list:
            raise ApiException(status=500)
        self.selectors.append(label_selector)
        wanted = dict(kv.split("=", 1) for kv in label_selector.split(",") if kv)
        items = [
            p
            for p in self.pods.values()
            if not self.honor_selector or all((p.metadata.labels or {}).get(k) == v for k, v in wanted.items())
        ]
        return SimpleNamespace(items=items)

    def delete_namespaced_pod(self, name, namespace, body=None, **_kw):
        uid = body.preconditions.uid if body is not None and body.preconditions is not None else None
        self.deletes.append((name, uid))
        if name in self.fail_delete:
            raise ApiException(status=500)
        pod = self.pods.get(name)
        if pod is None:
            raise ApiException(status=404)
        if uid is not None and pod.metadata.uid != uid:
            raise ApiException(status=409)
        pod.metadata.deletion_timestamp = "now"


@pytest.fixture
def adapter(mode_adapter_factory, monkeypatch):
    provider = mode_adapter_factory(KubernetesComputeProvider, mode=ComputeMode.KUBERNETES)
    provider._namespace_ready = True

    async def fresh():
        return None

    monkeypatch.setattr(provider, "_ensure_cluster_config_fresh", fresh)
    return provider


async def _clean(adapter, core, monkeypatch, **kw):
    monkeypatch.setattr(adapter, "_get_k8s_core_client", lambda: core)
    kw.setdefault("launch_id", LAUNCH)
    kw.setdefault("job_id", JOB)
    kw.setdefault("job_uid", JOB_UID)
    return await adapter.clean_up_task_pods(RUN, NS, **kw)


async def test_only_this_launchs_task_pods_are_deleted_each_under_its_uid(adapter, monkeypatch):
    core = FakeCore([_task("nf-a"), _task("nf-b", phase="Failed"), _head(phase="Failed")])
    result = await _clean(adapter, core, monkeypatch)
    assert sorted(core.deletes) == [("nf-a", "uid-nf-a"), ("nf-b", "uid-nf-b")]
    assert result == {"found": 2, "deleted": 2, "failed": 0, "head_active": False}
    assert f"bioaf.io/run-id={RUN},bioaf.io/launch-id={LAUNCH}" in core.selectors


async def test_labels_are_rechecked_on_every_listed_pod(adapter, monkeypatch):
    """Even a listing that ignores the selector never leads to another launch's or run's pod."""
    core = FakeCore(
        [
            _task("nf-mine"),
            _task("nf-other-launch", launch=OTHER_LAUNCH),
            _task("nf-reused-run-id-no-launch", launch=None),
            _task("nf-other-run", run=13),
            _head(phase="Failed"),
        ],
        honor_selector=False,
    )
    result = await _clean(adapter, core, monkeypatch)
    assert core.deletes == [("nf-mine", "uid-nf-mine")]
    assert result["found"] == 1


async def test_the_head_pod_is_never_deleted_even_with_task_labels(adapter, monkeypatch):
    core = FakeCore([_head(phase="Running")])
    result = await _clean(adapter, core, monkeypatch)
    assert core.deletes == []
    assert result == {"found": 0, "deleted": 0, "failed": 0, "head_active": True}


async def test_without_a_launch_id_nothing_is_listed_or_deleted(adapter, monkeypatch):
    core = FakeCore([_task("nf-legacy", launch=None)])
    for launch in (None, "", "not-a-launch-id"):
        assert await _clean(adapter, core, monkeypatch, launch_id=launch) is None
    assert core.deletes == [] and core.selectors == []


async def test_a_pod_replaced_under_the_same_name_is_not_deleted(adapter, monkeypatch):
    """The UID precondition refuses the delete (409); the replacement is not this launch's pod."""
    core = FakeCore([_task("nf-a"), _head(phase="Failed")])
    original = core.list_namespaced_pod

    def list_then_replace(namespace, label_selector=""):
        listed = original(namespace, label_selector)
        if "launch-id" in label_selector:
            core.pods["nf-a"] = _task("nf-a", uid="uid-replacement")
        return listed

    core.list_namespaced_pod = list_then_replace
    result = await _clean(adapter, core, monkeypatch)
    assert core.deletes == [("nf-a", "uid-nf-a")]
    assert core.pods["nf-a"].metadata.deletion_timestamp is None
    assert result["deleted"] == 0 and result["failed"] == 0


async def test_a_pod_already_gone_or_already_terminating_is_not_an_error(adapter, monkeypatch):
    core = FakeCore([_task("nf-gone"), _task("nf-terminating", deleting=True), _head(phase="Failed")])
    original = core.list_namespaced_pod

    def list_then_vanish(namespace, label_selector=""):
        listed = original(namespace, label_selector)
        if "launch-id" in label_selector:
            core.pods.pop("nf-gone", None)
        return listed

    core.list_namespaced_pod = list_then_vanish
    result = await _clean(adapter, core, monkeypatch)
    # The terminating pod is not deleted again, but it still counts as found until it is gone.
    assert core.deletes == [("nf-gone", "uid-nf-gone")]
    assert result == {"found": 2, "deleted": 0, "failed": 0, "head_active": False}


async def test_a_failed_delete_is_reported_and_the_rest_still_proceed(adapter, monkeypatch):
    core = FakeCore([_task("nf-a"), _task("nf-b"), _head(phase="Failed")], fail_delete={"nf-a"})
    result = await _clean(adapter, core, monkeypatch)
    assert {name for name, _ in core.deletes} == {"nf-a", "nf-b"}
    assert result == {"found": 2, "deleted": 1, "failed": 1, "head_active": False}


async def test_a_cluster_that_cannot_be_listed_is_unknown_not_clean(adapter, monkeypatch):
    core = FakeCore([_task("nf-a")], fail_list=True)
    assert await _clean(adapter, core, monkeypatch) is None
    assert core.deletes == []


@pytest.mark.parametrize(
    "head, active",
    [
        (None, False),
        (_head(phase="Running"), True),
        (_head(phase="Pending"), True),
        (_head(phase="Running", deleting=True), True),  # still running its shutdown: may still create tasks
        (_head(phase="Succeeded"), False),
        (_head(phase="Failed"), False),
        (_head(phase="Running", uid="another-launchs-job"), False),
    ],
)
async def test_the_head_is_active_only_while_this_launchs_head_pod_can_still_run(adapter, monkeypatch, head, active):
    core = FakeCore([head] if head else [])
    result = await _clean(adapter, core, monkeypatch)
    assert result["head_active"] is active


async def test_an_unrecorded_job_uid_counts_any_running_pod_of_the_job_as_active(adapter, monkeypatch):
    """Unsure is active: it only delays the end of cleanup, never widens what is deleted."""
    core = FakeCore([_head(phase="Running", uid="whatever")])
    result = await _clean(adapter, core, monkeypatch, job_uid=None)
    assert result["head_active"] is True
