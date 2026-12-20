"""A notebook launch reconciles lost create replies, and release covers the session's access Secret.

A create whose reply is lost (a timeout after the API server applied it) is read back: an object under
the session's name that carries its labels is the one just created, so launch continues; anything
else (absent, foreign, unreadable) fails the launch as before. The Jupyter access Secret is released
with the Pod and Service, verified by its labels and deleted under its UID, so a failed owner-reference
patch or a lost Secret reply cannot leave it behind.
"""

from __future__ import annotations

import time
from unittest.mock import AsyncMock, MagicMock

import pytest
from kubernetes.client import V1ObjectMeta, V1Pod, V1Service, V1ServiceSpec

from app.adapters.notebooks.kubernetes import KubernetesNotebookProvider, notebook_workload
from app.adapters.notebooks.lifecycle import release_workload
from app.settings_contract import ComputeMode
from tests.support.notebook_identity import recorded
from tests.support.notebook_k8s_fakes import FakeCore, notebook_pod, notebook_service

SECRET = "bioaf-notebook-access-42"
LABELS = {
    "bioaf.io/managed": "true",
    "bioaf.io/session": "42",
    "bioaf.io/user": "7",
    "bioaf.io/type": "jupyter",
    "bioaf.io/organization": "1",
}


class LaunchCore(FakeCore):
    """FakeCore that also accepts creates; ``lost`` names creates applied but answered with a timeout."""

    def __init__(self, *, lost=(), refused=(), **kw):
        super().__init__(**kw)
        self.lost = set(lost)
        self.refused = set(refused)

    def _created(self, kind):
        if kind in self.refused:
            raise TimeoutError(f"{kind} create timed out")
        if kind in self.lost:
            raise TimeoutError(f"{kind} create reply lost")

    def create_namespaced_secret(self, namespace, body, **_):
        if "secret" in self.refused:
            self.secret_calls.append(("create", body["metadata"]["name"]))
            raise TimeoutError("secret create timed out")
        created = super().create_namespaced_secret(namespace, body)
        self._created("secret")
        return created

    def create_namespaced_pod(self, namespace, body, **_):
        self.calls.append(("create", "pod", body["metadata"]["name"]))
        if "pod" in self.refused:
            raise TimeoutError("pod create timed out")
        pod = V1Pod(
            metadata=V1ObjectMeta(
                name=body["metadata"]["name"], namespace=namespace, uid="pod-uid-new", labels=body["metadata"]["labels"]
            )
        )
        self.pods[pod.metadata.name] = pod
        self._created("pod")
        return pod

    def create_namespaced_service(self, namespace, body, **_):
        self.calls.append(("create", "service", body["metadata"]["name"]))
        if "service" in self.refused:
            raise TimeoutError("service create timed out")
        svc = V1Service(
            metadata=V1ObjectMeta(
                name=body["metadata"]["name"], namespace=namespace, uid="svc-uid-new", labels=body["metadata"]["labels"]
            ),
            spec=V1ServiceSpec(selector=body["spec"]["selector"]),
        )
        self.services[svc.metadata.name] = svc
        self._created("service")
        return svc


@pytest.fixture
def adapter(mode_adapter_factory):
    provider = mode_adapter_factory(KubernetesNotebookProvider, mode=ComputeMode.KUBERNETES)
    provider._api_client = MagicMock()
    provider._client_created_at = time.monotonic()
    provider._namespace_ready = True
    provider._get_api_client_async = AsyncMock()
    return provider


SPEC = {"session_type": "jupyter", "session_id": 42, "user_id": 7, "organization_id": 1, "cpu_cores": 1, "memory_gb": 2}


async def _launch(adapter, core):
    adapter._get_k8s_core_client = lambda: core
    adapter._get_k8s_rbac_client = lambda: MagicMock()
    return await adapter._k8s_launch_session(dict(SPEC))


@pytest.mark.parametrize("kind", ["secret", "pod", "service"])
@pytest.mark.asyncio
async def test_a_lost_create_reply_for_the_sessions_own_object_is_adopted(adapter, kind):
    core = LaunchCore(lost={kind})
    result = await _launch(adapter, core)
    assert result["pod_name"] == "bioaf-notebook-42"
    assert "bioaf-notebook-42" in core.pods and "bioaf-notebook-svc-42" in core.services
    assert SECRET in core.secrets


@pytest.mark.parametrize("kind", ["pod", "service"])
@pytest.mark.asyncio
async def test_a_create_that_really_failed_still_fails_the_launch(adapter, kind):
    """A failed create after the access Secret was created (the Pod's, or the Service's after the Pod was accepted)
    reports what exists (``LaunchIncomplete``, its cause kept: the Secret's UID, and the Pod's when it was accepted)
    and deletes nothing (review of 4aefd563, finding 1; review of 14e54543, finding 2)."""
    from app.adapters.models import LaunchIncomplete

    core = LaunchCore(refused={kind})
    with pytest.raises(LaunchIncomplete) as raised:
        await _launch(adapter, core)
    assert isinstance(raised.value.__cause__, TimeoutError)
    assert raised.value.info.access_secret_uid
    if kind == "service":
        assert "bioaf-notebook-42" in core.pods
    assert "bioaf-notebook-svc-42" not in core.services or kind != "service"


@pytest.mark.asyncio
async def test_a_foreign_pod_under_the_name_is_never_adopted(adapter):
    from app.adapters.models import LaunchIncomplete

    core = LaunchCore(refused={"pod"}, pods=[notebook_pod(42, user_id=8)])
    with pytest.raises(LaunchIncomplete) as raised:
        await _launch(adapter, core)
    assert raised.value.info.pod_uid is None
    assert core.pods["bioaf-notebook-42"].metadata.labels["bioaf.io/user"] == "8"


def _secret_core(labels=None, **kw):
    core = FakeCore(pods=[notebook_pod(42, 7)], services=[notebook_service(42)], **kw)
    core.delete_is_immediate = True
    core.create_namespaced_secret("bioaf-notebooks", {"metadata": {"name": SECRET, "labels": labels or LABELS}})
    return core


def test_release_deletes_the_sessions_access_secret_under_its_uid():
    core = _secret_core()
    workload = recorded(notebook_workload(42, 7, "jupyter", organization_id=1)).model_copy(
        update={"access_secret_uid": f"secret-uid-{SECRET}"}  # the identity its launch recorded
    )
    release = release_workload(core, workload)
    assert release.complete
    assert release.secret.state == "absent"
    assert SECRET not in core.secrets
    assert ("delete", SECRET, f"secret-uid-{SECRET}") in core.secret_calls


def test_release_never_deletes_another_sessions_secret_but_still_completes():
    core = _secret_core(labels={**LABELS, "bioaf.io/user": "8"})
    release = release_workload(core, recorded(notebook_workload(42, 7, "jupyter", organization_id=1)))
    assert release.secret.state == "blocked"
    assert SECRET in core.secrets
    assert release.complete  # the session's own Pod and Service are gone; the foreign Secret is reported


def test_an_undeletable_secret_keeps_cleanup_pending():
    core = _secret_core(errors={("delete", "secret", SECRET): 500})
    workload = recorded(notebook_workload(42, 7, "jupyter", organization_id=1)).model_copy(
        update={"access_secret_uid": f"secret-uid-{SECRET}"}
    )
    release = release_workload(core, workload)
    assert release.secret.state == "failed"
    assert not release.complete
    assert release.as_cleanup(__import__("datetime").datetime(2026, 12, 17))["state"] == "pending"


def test_an_rstudio_session_has_no_access_secret_to_release():
    core = FakeCore(pods=[notebook_pod(42, 7, "rstudio")], services=[notebook_service(42)])
    core.delete_is_immediate = True
    release = release_workload(core, notebook_workload(42, 7, "rstudio"))
    assert release.secret.state == "absent"
    # Only its key Secret (any session type may carry one) is read; no access Secret is looked for.
    assert [c for c in core.secret_calls if "access" in c[1]] == []


@pytest.mark.asyncio
async def test_a_failed_launch_never_deletes_another_sessions_secret_by_name(adapter):
    """The Pod create failed; the Secret under the session's name is not this session's (a namesake)."""
    core = LaunchCore(refused={"pod"})
    core.create_namespaced_secret = lambda namespace, body, **_: None  # the create "succeeded" elsewhere
    core.secrets[SECRET] = _foreign_secret()
    with pytest.raises(TimeoutError):
        await _launch(adapter, core)
    assert SECRET in core.secrets
    assert not [c for c in core.secret_calls if c[0] == "delete"]


@pytest.mark.asyncio
async def test_a_failed_launch_leaves_its_secret_to_the_shared_cleanup(adapter):
    """Review of 4aefd563 (finding 1): the launch no longer deletes what it created; the periodic, claimed
    cleanup releases the Secret under the identity the launch reported (``LaunchIncomplete``)."""
    from app.adapters.models import LaunchIncomplete

    core = LaunchCore(refused={"pod"})
    with pytest.raises(LaunchIncomplete) as raised:
        await _launch(adapter, core)
    assert raised.value.info.access_secret_uid == core.secrets[SECRET].metadata.uid
    assert SECRET in core.secrets
    assert not [c for c in core.secret_calls if c[0] == "delete"]


def _foreign_secret():
    from kubernetes.client import V1Secret

    return V1Secret(
        metadata=V1ObjectMeta(
            name=SECRET, namespace="bioaf-notebooks", uid="theirs", labels={**LABELS, "bioaf.io/user": "8"}
        )
    )


@pytest.mark.asyncio
async def test_a_ticket_is_never_issued_through_another_cluster_instance(adapter):
    from app.exceptions import ConnectionUnavailableError

    core = LaunchCore(pods=[notebook_pod(42, 7)])
    adapter._get_k8s_core_client = lambda: core
    adapter._gke._cached_cluster_fingerprint = ("https://10.0.0.9", "Q0E=")
    workload = notebook_workload(42, 7, "jupyter", organization_id=1).model_copy(
        update={"cluster_instance": "recorded"}
    )
    with pytest.raises(ConnectionUnavailableError):
        await adapter.live_pod_uid(workload)


# -- tenth review ---------------------------------------------------------------------------------


@pytest.mark.parametrize("refresh", ["before the creates", "during the pod create"])
@pytest.mark.asyncio
async def test_a_concurrent_client_refresh_never_splits_the_pod_from_its_recorded_instance(adapter, refresh):
    """Tenth review: a Pod was created on cluster B while cluster A was recorded, and the reverse."""
    cluster_a, cluster_b = LaunchCore(), LaunchCore()
    current = {"core": cluster_a, "instance": "A"}

    def switch():
        current.update(core=cluster_b, instance="B")

    adapter._get_k8s_core_client = lambda: current["core"]
    adapter._get_k8s_rbac_client = lambda: MagicMock()
    adapter._gke.client_instance = lambda: current["instance"]

    async def namespace(*a, **kw):
        if refresh == "before the creates":
            switch()  # another request refreshed the shared client meanwhile

    adapter.ensure_notebook_namespace = namespace
    if refresh == "during the pod create":
        create = cluster_a.create_namespaced_pod

        def create_and_switch(namespace, body, **kw):
            switch()
            return create(namespace, body, **kw)

        cluster_a.create_namespaced_pod = create_and_switch
    result = await adapter._k8s_launch_session(dict(SPEC))
    on = {"A": cluster_a, "B": cluster_b}[result["cluster_instance"]]
    assert "bioaf-notebook-42" in on.pods  # the Pod is on the cluster recorded
    other = cluster_b if on is cluster_a else cluster_a
    assert "bioaf-notebook-42" not in other.pods
