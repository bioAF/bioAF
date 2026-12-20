"""A notebook launch that fails reports what it created and deletes nothing itself.

Pod creation precedes Service creation, so a Service failure leaves an accepted pod: the launch reports it
(``LaunchIncomplete``) and the application records it and releases it through the shared, claimed cleanup.
A pod-creation error deletes nothing. (See test_notebook_reconcile.py for the periodic pass.)
"""

import time
from unittest.mock import AsyncMock, MagicMock

import pytest
from kubernetes.client.exceptions import ApiException

from app.adapters.notebooks.kubernetes import KubernetesNotebookProvider
from app.settings_contract import ComputeMode
from tests.support.notebook_k8s_fakes import FakeCore, notebook_pod, notebook_service

POD, SVC = "bioaf-notebook-42", "bioaf-notebook-svc-42"


def _spec():
    return {
        "session_type": "jupyter",
        "session_id": 42,
        "user_id": 7,
        "resource_profile": "small",
        "cpu_cores": 2,
        "memory_gb": 4,
        "experiment_id": None,
        "organization_id": 1,
    }


@pytest.fixture
def adapter(mode_adapter_factory, monkeypatch):
    provider = mode_adapter_factory(KubernetesNotebookProvider, mode=ComputeMode.KUBERNETES)
    provider._namespace_ready = True
    provider._api_client = MagicMock()
    provider._client_created_at = time.monotonic()
    monkeypatch.setattr(provider, "ensure_notebook_namespace", AsyncMock())
    monkeypatch.setattr(provider, "_ensure_gcs_secret", lambda *a: False)
    return provider


class LaunchCore(FakeCore):
    """FakeCore that also accepts creates, storing what launch submits as real-looking objects."""

    def __init__(self, *, service_error=None, **kw):
        super().__init__(**kw)
        self.service_error = service_error
        self.delete_is_immediate = True

    def create_namespaced_pod(self, namespace, body, **_):
        self.calls.append(("create", "pod", body["metadata"]["name"]))
        # Keep exactly the labels launch submitted (organization included), as the API server would.
        labels = dict(body["metadata"]["labels"])
        self.pods[POD] = notebook_pod(
            42, int(labels["bioaf.io/user"]), labels["bioaf.io/type"], phase="Pending", labels=labels
        )
        return self.pods[POD]  # as the API server answers a create: the object, with its UID

    def create_namespaced_service(self, namespace, body, **_):
        self.calls.append(("create", "service", body["metadata"]["name"]))
        if self.service_error:
            raise self.service_error
        self.services[SVC] = notebook_service(42, labels=dict(body["metadata"]["labels"]))


@pytest.mark.asyncio
async def test_a_service_failure_after_the_pod_was_created_returns_the_evidence_and_deletes_nothing(
    adapter, monkeypatch
):
    """Review of 4aefd563 (finding 1): the adapter released the accepted Pod itself. The cleanup decision
    belongs to the application (the shared, claimed lifecycle operation): the launch reports what exists."""
    from app.adapters.models import LaunchIncomplete

    core = LaunchCore(service_error=ApiException(status=500, reason="boom"))
    monkeypatch.setattr(adapter, "_get_k8s_core_client", lambda: core)

    with pytest.raises(LaunchIncomplete) as raised:
        await adapter._k8s_launch_session(_spec())

    assert core.deletes() == []
    assert POD in core.pods
    evidence = raised.value.info
    assert (evidence.pod_name, evidence.pod_uid) == (POD, "pod-uid-1")
    assert isinstance(raised.value.__cause__, ApiException)


@pytest.mark.asyncio
async def test_a_pod_creation_error_deletes_nothing(adapter, monkeypatch):
    core = LaunchCore()

    def refuse(namespace, body, **_):
        raise ApiException(status=403, reason="Forbidden")

    core.create_namespaced_pod = refuse
    monkeypatch.setattr(adapter, "_get_k8s_core_client", lambda: core)

    from app.adapters.models import LaunchIncomplete

    # The access Secret was created first: the refusal is reported with what exists (its cause kept).
    with pytest.raises(LaunchIncomplete) as raised:
        await adapter._k8s_launch_session(_spec())
    assert isinstance(raised.value.__cause__, ApiException)
    assert core.deletes() == []


@pytest.mark.asyncio
async def test_new_resources_carry_consistent_ownership_labels(adapter, monkeypatch):
    bodies = {}

    class Capture(LaunchCore):
        def create_namespaced_pod(self, namespace, body, **kw):
            bodies["pod"] = body
            return super().create_namespaced_pod(namespace, body, **kw)

        def create_namespaced_service(self, namespace, body, **kw):
            bodies["service"] = body
            return super().create_namespaced_service(namespace, body, **kw)

    core = Capture()
    monkeypatch.setattr(adapter, "_get_k8s_core_client", lambda: core)
    await adapter._k8s_launch_session(_spec())

    expected = {
        "bioaf.io/managed": "true",
        "bioaf.io/organization": "1",
        "bioaf.io/session": "42",
        "bioaf.io/user": "7",
        "bioaf.io/type": "jupyter",
    }
    for kind in ("pod", "service"):
        labels = bodies[kind]["metadata"]["labels"]
        assert {k: labels.get(k) for k in expected} == expected, kind
    # The Service still selects its session's pod only.
    assert bodies["service"]["spec"]["selector"] == {"bioaf.io/session": "42"}
