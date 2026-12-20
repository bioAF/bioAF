"""The recorded identity a notebook record carries once bound (tenth review, owner decision).

Records are acted on only through their recorded cluster instance and the UIDs recorded for their
objects. Records made before identity was recorded are bound once by the upgrade identity step
(``app.cli.bind_notebook_identity``). Tests that exercise ordinary lifecycle behavior seed records in
that bound shape; the fake cluster's objects carry the matching UIDs (``notebook_k8s_fakes`` defaults).
"""

from __future__ import annotations

INSTANCE = "instance-test"
POD_UID = "pod-uid-1"
SERVICE_UID = "svc-uid-1"


def bound(
    lifecycle: dict | None = None, *, pod_uid: str | None = POD_UID, service_uid: str | None = SERVICE_UID
) -> dict:
    """``lifecycle`` with the recorded identity added (explicit keys in it win)."""
    identity: dict = {"cluster_instance": INSTANCE}
    if pod_uid:
        identity["pod_uid"] = pod_uid
    if service_uid:
        identity["service_uid"] = service_uid
    return {**identity, **(lifecycle or {})}


def on_instance(provider, instance: str | None = INSTANCE) -> None:
    """The adapter's client targets ``instance``."""
    provider._gke.client_instance = lambda: instance


def recorded(workload, *, pod_uid: str | None = POD_UID, service_uid: str | None = SERVICE_UID):
    """``workload`` carrying the recorded UIDs of the fake cluster's default objects (an action's identity)."""
    return workload.model_copy(update={"pod_uid": pod_uid, "service_uid": service_uid})


def verified_session(provider, *, session_id: int = 42, user_id: int = 7, session_type: str = "jupyter", core=None):
    """The shared verified-workload fixture for a Stop or termination through the real notebook adapter: a cluster
    (``core``, by default a ``FakeCore`` holding the session's Pod and Service) whose client targets ``INSTANCE``,
    and the termination arguments carrying the workload recorded for them (its cluster instance and UIDs), which
    every Pod command and delete needs (``workload_authority``). Returns ``(core, kwargs)``."""
    import time
    from unittest.mock import MagicMock

    from app.adapters.notebooks.kubernetes import notebook_workload
    from tests.support.notebook_k8s_fakes import FakeCore, notebook_pod, notebook_service

    if core is None:
        core = FakeCore(
            pods=[notebook_pod(session_id, user_id, session_type)], services=[notebook_service(session_id)]
        )
        core.delete_is_immediate = True
    provider._api_client = MagicMock()
    provider._client_created_at = time.monotonic()
    provider._get_k8s_core_client = lambda: core
    on_instance(provider)
    workload = recorded(notebook_workload(session_id, user_id, session_type)).model_copy(
        update={"cluster_instance": INSTANCE}
    )
    return core, {"workload": workload, "user_id": user_id, "session_type": session_type, "ran": True}
