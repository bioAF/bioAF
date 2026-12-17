"""The Kubernetes adapter removes a finished launch's leftover task pods, and only those.

Nextflow creates task pods itself; deleting the head Job does not remove them (blackbird run 12 left four
Pending task pods behind). The adapter deletes a pod only when it carries both the run ID and the run's
own launch ID, re-checks those labels on every pod it lists, never touches the head pod, and deletes each
pod under its UID. It answers CLEAR only with proof that the launch's Job can create no more tasks, keeps
a terminated pod until its termination is recorded, bounds its work per call, and in simulated compute
never builds a cluster client. Identical on GKE and EKS: both go through this adapter.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from kubernetes.client.rest import ApiException

from app.adapters.compute.kubernetes import KubernetesComputeProvider
from app.adapters.task_cleanup import TaskCleanupOutcome, TaskCleanupResult
from app.settings_contract import ComputeMode

pytestmark = pytest.mark.asyncio

RUN = 12
LAUNCH = "2747b41b5d014d51a4cca4af2d99240c"
OTHER_LAUNCH = "0123456789abcdef0123456789abcdef"
JOB = "bioaf-pipeline-12-1797388011"
JOB_UID = "11111111-2222-3333-4444-555555555555"
NS = "bioaf-pipelines"


def _pod(
    name, *, labels, uid=None, phase="Pending", owner_uid=None, deleting=False, terminated=False, running_containers=()
):
    owners = [SimpleNamespace(kind="Job", uid=owner_uid)] if owner_uid else []
    ended = [terminated] if isinstance(terminated, str) else (["task"] if terminated else [])
    statuses = [
        SimpleNamespace(name=c, state=SimpleNamespace(terminated=SimpleNamespace(exit_code=137))) for c in ended
    ]
    statuses += [SimpleNamespace(name=c, state=SimpleNamespace(terminated=None)) for c in running_containers]
    return SimpleNamespace(
        metadata=SimpleNamespace(
            name=name,
            uid=uid or f"uid-{name}",
            labels=labels,
            owner_references=owners,
            deletion_timestamp="2026-12-16T00:00:00Z" if deleting else None,
        ),
        status=SimpleNamespace(phase=phase, container_statuses=statuses),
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


def _job(*, uid=JOB_UID, run=RUN, ended=None, deleting=False):
    conditions = [SimpleNamespace(type=ended, status="True")] if ended else []
    return SimpleNamespace(
        metadata=SimpleNamespace(
            uid=uid,
            labels={"bioaf.io/pipeline-run": str(run)},
            deletion_timestamp="now" if deleting else None,
        ),
        status=SimpleNamespace(conditions=conditions),
    )


class FakeBatch:
    def __init__(self, job=None, fail=False):
        self.job = job
        self.fail = fail

    def read_namespaced_job(self, name, namespace):
        if self.fail:
            raise ApiException(status=503)
        if self.job is None:
            raise ApiException(status=404)
        return self.job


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


async def _clean(adapter, core, monkeypatch, batch=None, **kw) -> TaskCleanupResult:
    monkeypatch.setattr(adapter, "_get_k8s_core_client", lambda: core)
    monkeypatch.setattr(adapter, "_get_k8s_batch_client", lambda: batch or FakeBatch())
    kw.setdefault("namespace", NS)
    kw.setdefault("launch_id", LAUNCH)
    kw.setdefault("job_id", JOB)
    kw.setdefault("job_uid", JOB_UID)
    return await adapter.clean_up_task_pods(RUN, **kw)


async def test_only_this_launchs_task_pods_are_deleted_each_under_its_uid(adapter, monkeypatch):
    core = FakeCore([_task("nf-a"), _task("nf-b"), _head(phase="Failed")])
    result = await _clean(adapter, core, monkeypatch, batch=FakeBatch(_job(ended="Failed")))
    assert sorted(core.deletes) == [("nf-a", "uid-nf-a"), ("nf-b", "uid-nf-b")]
    assert (result.outcome, result.found, result.deleted, result.failed) == (TaskCleanupOutcome.PENDING, 2, 2, 0)
    assert f"bioaf.io/run-id={RUN},bioaf.io/launch-id={LAUNCH}" in core.selectors
    # The next call finds them terminating, then gone: only then is it clear.
    for name in ("nf-a", "nf-b"):
        core.pods.pop(name)
    assert (await _clean(adapter, core, monkeypatch, batch=FakeBatch(_job(ended="Failed")))).outcome is (
        TaskCleanupOutcome.CLEAR
    )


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
    assert result.found == 1


async def test_the_head_pod_is_never_deleted_even_with_task_labels(adapter, monkeypatch):
    core = FakeCore([_head(phase="Running")])
    result = await _clean(adapter, core, monkeypatch)
    assert core.deletes == []
    assert result.outcome is TaskCleanupOutcome.PENDING and result.found == 0


async def test_simulated_compute_never_builds_a_cluster_client(mode_adapter_factory, monkeypatch):
    """A restored database or a run recorded on a cluster, now in local mode (finding 1)."""
    provider = mode_adapter_factory(KubernetesComputeProvider, mode=ComputeMode.LOCAL)

    def no_client():
        raise AssertionError("simulated compute built a cluster client")

    monkeypatch.setattr(provider, "_get_k8s_core_client", no_client)
    monkeypatch.setattr(provider, "_get_k8s_batch_client", no_client)
    assert provider.task_cleanup_supported() is False
    result = await provider.clean_up_task_pods(RUN, namespace=None, launch_id=LAUNCH, job_id=JOB, job_uid=JOB_UID)
    assert result.outcome is TaskCleanupOutcome.UNSUPPORTED
    assert await provider.get_task_terminations(RUN, launch_id=LAUNCH) is None
    assert await provider.get_task_scheduling(RUN, launch_id=LAUNCH) is None


async def test_without_a_valid_launch_id_nothing_is_listed_or_deleted(adapter, monkeypatch):
    core = FakeCore([_task("nf-legacy", launch=None)])
    for launch in ("", "not-a-launch-id"):
        result = await _clean(adapter, core, monkeypatch, launch_id=launch)
        assert result.outcome is TaskCleanupOutcome.UNKNOWN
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

    core.list_namespaced_pod = list_then_replace  # type: ignore[method-assign]
    result = await _clean(adapter, core, monkeypatch)
    assert core.deletes == [("nf-a", "uid-nf-a")]
    assert core.pods["nf-a"].metadata.deletion_timestamp is None
    assert result.deleted == 0 and result.failed == 0


async def test_a_pod_already_terminating_is_not_deleted_again_but_still_counts(adapter, monkeypatch):
    core = FakeCore([_task("nf-terminating", deleting=True)])
    result = await _clean(adapter, core, monkeypatch)
    assert core.deletes == []
    assert (result.outcome, result.found) == (TaskCleanupOutcome.PENDING, 1)


async def test_a_failed_delete_is_reported_and_the_rest_still_proceed(adapter, monkeypatch):
    core = FakeCore([_task("nf-a"), _task("nf-b")], fail_delete={"nf-a"})
    result = await _clean(adapter, core, monkeypatch)
    assert {name for name, _ in core.deletes} == {"nf-a", "nf-b"}
    assert (result.deleted, result.failed) == (1, 1)


async def test_a_cluster_that_cannot_be_asked_is_unknown_not_clear(adapter, monkeypatch):
    core = FakeCore([_task("nf-a")], fail_list=True)
    assert (await _clean(adapter, core, monkeypatch)).outcome is TaskCleanupOutcome.UNKNOWN
    core = FakeCore([])
    result = await _clean(adapter, core, monkeypatch, batch=FakeBatch(fail=True))
    assert result.outcome is TaskCleanupOutcome.UNKNOWN
    assert core.deletes == []


@pytest.mark.parametrize(
    "job, pods, running, outcome",
    [
        # The Job delete failed before its head pod existed (finding 3): not clear, and the Job is
        # reported running so the canceller stops it again.
        (_job(), [], True, TaskCleanupOutcome.PENDING),
        (_job(), [_head(phase="Pending")], True, TaskCleanupOutcome.PENDING),
        (_job(deleting=True), [_head(phase="Running", deleting=True)], False, TaskCleanupOutcome.PENDING),
        (_job(deleting=True), [], False, TaskCleanupOutcome.CLEAR),
        (_job(ended="Failed"), [_head(phase="Failed")], False, TaskCleanupOutcome.CLEAR),
        (_job(ended="Complete"), [_head(phase="Succeeded")], False, TaskCleanupOutcome.CLEAR),
        (None, [], False, TaskCleanupOutcome.CLEAR),
        (None, [_head(phase="Running", deleting=True)], False, TaskCleanupOutcome.PENDING),
        # Another launch's Job and head under the same name: this launch's are gone.
        (_job(uid="another-launch"), [_head(phase="Running", uid="another-launch")], False, TaskCleanupOutcome.CLEAR),
        (_job(run=99), [], False, TaskCleanupOutcome.CLEAR),
    ],
)
async def test_clear_needs_proof_that_the_job_can_create_no_more_tasks(
    adapter, monkeypatch, job, pods, running, outcome
):
    result = await _clean(adapter, FakeCore(pods), monkeypatch, batch=FakeBatch(job))
    assert (result.outcome, result.job_running) == (outcome, running)


async def test_an_unrecorded_job_uid_counts_any_running_pod_of_the_job_name(adapter, monkeypatch):
    """Unsure is running: it only delays the end of cleanup, never widens what is deleted."""
    core = FakeCore([_head(phase="Running", uid="whatever")])
    result = await _clean(adapter, core, monkeypatch, job_uid=None)
    assert result.outcome is TaskCleanupOutcome.PENDING


async def test_a_terminated_pod_is_kept_until_its_termination_is_recorded(adapter, monkeypatch):
    """Finding 5: the pod is the only source of how the task ended."""
    core = FakeCore([_task("nf-oom", phase="Failed", terminated=True), _task("nf-pending")])
    first = await _clean(adapter, core, monkeypatch)
    assert core.deletes == [("nf-pending", "uid-nf-pending")]
    assert (first.kept_for_evidence, first.outcome) == (1, TaskCleanupOutcome.PENDING)
    second = await _clean(adapter, core, monkeypatch, evidence_recorded=frozenset({"uid-nf-oom/task"}))
    assert ("nf-oom", "uid-nf-oom") in core.deletes
    assert second.kept_for_evidence == 0


async def test_evidence_for_a_pod_does_not_cover_its_replacement_under_the_same_name(adapter, monkeypatch):
    """Review of 1048be28, finding 3: a new pod (new UID) with the old pod's name and labels."""
    core = FakeCore([_task("nf-a", uid="uid-replacement", phase="Failed", terminated=True)])
    result = await _clean(adapter, core, monkeypatch, evidence_recorded=frozenset({"uid-nf-a/task"}))
    assert core.deletes == [] and result.kept_for_evidence == 1


async def test_a_container_that_ended_after_the_evidence_read_keeps_its_pod(adapter, monkeypatch):
    core = FakeCore([_task("nf-a", phase="Running", terminated="sidecar", running_containers=("task",))])
    # Only the main container's earlier termination was recorded; the sidecar ended since.
    pod = core.pods["nf-a"]
    pod.status.container_statuses.append(
        SimpleNamespace(name="task", state=SimpleNamespace(terminated=SimpleNamespace(exit_code=1)))
    )
    result = await _clean(adapter, core, monkeypatch, evidence_recorded=frozenset({"uid-nf-a/task"}))
    assert core.deletes == [] and result.kept_for_evidence == 1
    await _clean(adapter, core, monkeypatch, evidence_recorded=frozenset({"uid-nf-a/task", "uid-nf-a/sidecar"}))
    assert core.deletes == [("nf-a", "uid-nf-a")]


async def test_without_evidence_nothing_is_deleted_but_the_job_is_still_reported(adapter, monkeypatch):
    core = FakeCore([_task("nf-a")])
    result = await _clean(adapter, core, monkeypatch, batch=FakeBatch(_job()), delete_tasks=False)
    assert core.deletes == []
    assert (result.found, result.job_running) == (1, True)


async def test_the_job_is_reported_even_when_task_pods_cannot_be_listed(adapter, monkeypatch):
    core = FakeCore([], fail_list=True)
    core.list_namespaced_pod = _fail_task_lists(core)  # type: ignore[method-assign]
    result = await _clean(adapter, core, monkeypatch, batch=FakeBatch(_job()))
    assert (result.outcome, result.job_running) == (TaskCleanupOutcome.UNKNOWN, True)


def _fail_task_lists(core):
    def list_pods(namespace, label_selector=""):
        if "launch-id" in label_selector:
            raise ApiException(status=503)
        return SimpleNamespace(items=[])

    return list_pods


async def test_deletes_per_call_are_bounded_in_count_and_time(adapter, monkeypatch):
    core = FakeCore([_task(f"nf-{i}") for i in range(7)])
    result = await _clean(adapter, core, monkeypatch, max_deletes=3)
    assert len(core.deletes) == 3
    assert (result.found, result.deleted, result.outcome) == (7, 3, TaskCleanupOutcome.PENDING)

    # The time limit starts with the call: a spent budget starts no list and no delete.
    core = FakeCore([_task(f"nf-{i}") for i in range(4)])
    result = await _clean(adapter, core, monkeypatch, deadline_seconds=0.0)
    assert core.deletes == [] and result.outcome is TaskCleanupOutcome.UNKNOWN


async def test_a_slow_read_uses_up_the_time_for_deletes(adapter, monkeypatch):
    import time as real_time

    core = FakeCore([_task("nf-a")])

    class SlowBatch(FakeBatch):
        def read_namespaced_job(self, name, namespace):
            real_time.sleep(0.15)
            return super().read_namespaced_job(name, namespace)

    result = await _clean(adapter, core, monkeypatch, batch=SlowBatch(), deadline_seconds=0.1)
    assert core.deletes == [] and result.outcome is TaskCleanupOutcome.UNKNOWN


async def test_pods_that_keep_failing_do_not_starve_the_rest(adapter, monkeypatch):
    """Review of 1048be28, finding 4: 51 pods in a stable order, the first 50 always fail."""
    pods = [_task(f"nf-{i:02d}") for i in range(51)]
    core = FakeCore(pods, fail_delete={f"nf-{i:02d}" for i in range(50)})
    for attempt in range(2):
        await _clean(adapter, core, monkeypatch, start_at=attempt)
    assert ("nf-50", "uid-nf-50") in core.deletes


async def test_a_lost_delete_reply_is_retried_safely(adapter, monkeypatch):
    """The delete succeeded but its reply was lost: the next call sees it terminating or gone."""
    core = FakeCore([_task("nf-a")])
    real_delete = core.delete_namespaced_pod

    def delete_then_lose_the_reply(name, namespace, body=None, **kw):
        real_delete(name, namespace, body=body, **kw)
        raise TimeoutError("reply lost")

    core.delete_namespaced_pod = delete_then_lose_the_reply  # type: ignore[method-assign]
    first = await _clean(adapter, core, monkeypatch)
    assert first.failed == 1
    core.delete_namespaced_pod = real_delete  # type: ignore[method-assign]
    second = await _clean(adapter, core, monkeypatch)
    assert (second.found, second.deleted, second.outcome) == (1, 0, TaskCleanupOutcome.PENDING)
    core.pods.pop("nf-a")
    assert (await _clean(adapter, core, monkeypatch)).outcome is TaskCleanupOutcome.CLEAR


async def test_the_default_namespace_stays_inside_the_adapter(adapter, monkeypatch):
    core = FakeCore([])
    result = await _clean(adapter, core, monkeypatch, namespace=None)
    assert result.namespace == NS


async def test_a_failed_head_listing_still_reports_the_job_and_the_job_check_needs_no_lists(adapter, monkeypatch):
    """Review of c57317f8, finding 1: the Job's state never depends on a pod list."""

    class NoLists(FakeCore):
        def list_namespaced_pod(self, namespace, label_selector=""):
            raise ApiException(status=503)

    core = NoLists([])
    result = await _clean(adapter, core, monkeypatch, batch=FakeBatch(_job()))
    assert (result.outcome, result.job_running) == (TaskCleanupOutcome.UNKNOWN, True)
    # A running Job is known from the Job alone, even while every pod list fails.
    monkeypatch.setattr(adapter, "_get_k8s_batch_client", lambda: FakeBatch(_job()))
    assert await adapter.launch_job_running(RUN, namespace=None, job_id=JOB, job_uid=JOB_UID) is True
    # An ended or missing Job also needs the pod list (an orphaned head pod may still run): unknown without it.
    monkeypatch.setattr(adapter, "_get_k8s_batch_client", lambda: FakeBatch(None))
    assert await adapter.launch_job_running(RUN, namespace=None, job_id=JOB, job_uid=JOB_UID) is None
    monkeypatch.setattr(adapter, "_get_k8s_core_client", lambda: FakeCore([]))
    for job, expected in ((_job(ended="Failed"), False), (None, False), (_job(uid="other"), False)):
        monkeypatch.setattr(adapter, "_get_k8s_batch_client", lambda job=job: FakeBatch(job))
        assert await adapter.launch_job_running(RUN, namespace=None, job_id=JOB, job_uid=JOB_UID) is expected
    monkeypatch.setattr(adapter, "_get_k8s_batch_client", lambda: FakeBatch(fail=True))
    assert await adapter.launch_job_running(RUN, namespace=None, job_id=JOB, job_uid=JOB_UID) is None


# --- Live finding (AWS run 11, 2026-12-17): a cancelled Job orphaned its head pod ----------------------
#
# The Job delete passed propagation_policy as a parameter and the UID precondition in a body; with a body
# Kubernetes takes the propagation policy from it, and an empty one orphans a batch/v1 Job's pods. The
# orphaned head pod kept running and recreating task pods after every cleanup pass.


def _orphan_head(uid=JOB_UID, phase="Running"):
    return _pod(
        f"{JOB}-orphan",
        labels={"job-name": JOB, "controller-uid": uid, "batch.kubernetes.io/controller-uid": uid},
        phase=phase,
        uid=f"pod-of-{uid}",
    )


class RecordingBatch(FakeBatch):
    def __init__(self, job=None):
        super().__init__(job)
        self.job_deletes: list[dict] = []

    def delete_namespaced_job(self, name, namespace, **kw):
        self.job_deletes.append(kw)
        self.job = None


async def _cancel(adapter, core, batch, monkeypatch):
    monkeypatch.setattr(adapter, "_get_k8s_core_client", lambda: core)
    monkeypatch.setattr(adapter, "_get_k8s_batch_client", lambda: batch)
    return await adapter.cancel_job(JOB, run_id=RUN, namespace=NS, job_uid=JOB_UID)


async def test_the_job_delete_propagates_to_its_pods(adapter, monkeypatch):
    batch = RecordingBatch(_job())
    await _cancel(adapter, FakeCore([]), batch, monkeypatch)
    [delete] = batch.job_deletes
    assert delete["body"].propagation_policy == "Background"
    assert delete["body"].preconditions.uid == JOB_UID


@pytest.mark.parametrize("job", [None, _job()], ids=["job already gone", "job deleted now"])
async def test_a_cancel_removes_this_launchs_orphaned_head_pod_only(adapter, monkeypatch, job):
    other = _pod(f"{JOB}-other", labels={"job-name": JOB, "controller-uid": "another-launch"}, uid="pod-other")
    core = FakeCore([_orphan_head(), other])
    await _cancel(adapter, core, RecordingBatch(job), monkeypatch)
    assert core.deletes == [(f"{JOB}-orphan", f"pod-of-{JOB_UID}")]


async def test_an_orphaned_running_head_means_the_job_may_still_run(adapter, monkeypatch):
    core = FakeCore([_orphan_head()])
    monkeypatch.setattr(adapter, "_get_k8s_core_client", lambda: core)
    monkeypatch.setattr(adapter, "_get_k8s_batch_client", lambda: FakeBatch(None))
    assert await adapter.launch_job_running(RUN, namespace=None, job_id=JOB, job_uid=JOB_UID) is True
    core.pods[f"{JOB}-orphan"].status.phase = "Failed"
    assert await adapter.launch_job_running(RUN, namespace=None, job_id=JOB, job_uid=JOB_UID) is False
