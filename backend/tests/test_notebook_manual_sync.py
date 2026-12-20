"""Manual sync saves through the same guarded home save as Stop, and its acknowledgement stays as it is.

Reproduction 2: a timeout from ``sync_session_storage`` still returned ``ok`` / "Sync triggered", and
the exec named no container (the API server refuses that for a two-container Pod). Now the save runs
in ``gcs-sync`` after the shared identity, cluster and live-ownership checks, its exit status is
checked, and a failure is recorded on the session for operators. The route keeps its best-effort
acknowledgement and the local no-op; nothing treats the acknowledgement as proof of a save.
"""

from __future__ import annotations

import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.adapters.notebooks.kubernetes import EXIT_MARKER, KubernetesNotebookProvider, notebook_workload
from app.settings_contract import ComputeMode
from tests.support.notebook_identity import bound
from tests.support.notebook_identity import recorded
from tests.support.notebook_k8s_fakes import FakeCore, notebook_pod, notebook_service
from tests.test_notebook_terminate_safety import _storage
from tests.support.notebook_contract import NotebookContract


@pytest.fixture
def adapter(mode_adapter_factory):
    provider = mode_adapter_factory(KubernetesNotebookProvider, mode=ComputeMode.KUBERNETES)
    provider._api_client = MagicMock()
    provider._client_created_at = time.monotonic()
    return provider


async def _sync(adapter, core, *, exit_code=0, raises=None, workload=None):
    from tests.support.notebook_identity import INSTANCE, on_instance

    adapter._get_k8s_core_client = lambda: core
    on_instance(adapter)
    calls = []

    def stream(fn, **kw):
        calls.append(kw)
        if raises:
            raise raises
        return f"ok\n{EXIT_MARKER}{exit_code}\n"

    with (
        patch("app.adapters.registry.get_storage_adapter", return_value=_storage()),
        patch("kubernetes.stream.stream", side_effect=stream),
    ):
        await adapter.sync_session_storage(
            session_id=42,
            pod_name="bioaf-notebook-42",
            namespace="bioaf-notebooks",
            gcs_prefix="s3://bioaf-working/notebooks/7/",
            # The session's recorded identity: its cluster instance and Pod UID (``exec_target``).
            workload=workload
            or recorded(notebook_workload(42, 7, "jupyter")).model_copy(update={"cluster_instance": INSTANCE}),
        )
    return calls


@pytest.mark.asyncio
async def test_the_save_runs_in_the_sync_sidecar_with_the_guarded_home_save(adapter):
    core = FakeCore(pods=[notebook_pod(42, 7)], services=[notebook_service(42)])
    [call] = await _sync(adapter, core)
    assert call["container"] == "gcs-sync"
    command = " ".join(call["command"])
    assert "s3://bioaf-working/notebooks/7/" in command
    assert "s3://bioaf-working/sessions/42/home-unverified/" in command  # the restore guard
    assert EXIT_MARKER in command


@pytest.mark.asyncio
async def test_a_nonzero_exit_is_a_failed_sync(adapter):
    core = FakeCore(pods=[notebook_pod(42, 7)], services=[notebook_service(42)])
    with pytest.raises(RuntimeError, match="did not succeed"):
        await _sync(adapter, core, exit_code=1)


@pytest.mark.asyncio
async def test_nothing_runs_in_a_pod_that_is_not_the_sessions(adapter):
    core = FakeCore(pods=[notebook_pod(42, user_id=8)], services=[notebook_service(42)])
    with pytest.raises(RuntimeError, match="not this session"):
        calls = await _sync(adapter, core)
        assert calls == []


# -- the route -----------------------------------------------------------------------------------


async def _running(session, user, **metadata):
    from app.models.notebook_session import NotebookSession

    ns = NotebookSession(
        user_id=user.id,
        organization_id=user.organization_id,
        session_type="jupyter",
        resource_profile="small",
        cpu_cores=2,
        memory_gb=4,
        status="running",
        slurm_job_id="0",
        k8s_pod_name="bioaf-notebook-x",
        k8s_namespace="bioaf-notebooks",
        compute_job_ref="bioaf-notebook-x",
        provider_metadata={
            "namespace": "bioaf-notebooks",
            "pod_name": "bioaf-notebook-x",
            **metadata,
            "lifecycle": bound(metadata.get("lifecycle")),
        },
        gcs_home_prefix=f"gs://bioaf-working/notebooks/{user.id}/",
    )
    session.add(ns)
    await session.flush()
    await session.commit()
    return ns


class _RouteAdapter(NotebookContract):
    manages_workloads = True

    def __init__(self, error=None):
        self.error = error
        self.calls: list[dict] = []

    def resolve_workload(self, ns):
        return notebook_workload(ns.id, ns.user_id, ns.session_type, pod_name=ns.compute_job_ref), None

    async def workload_cluster(self):
        return None

    async def sync_session_storage(self, **kwargs):
        self.calls.append(kwargs)
        if self.error:
            raise self.error


@pytest.mark.parametrize("error", [None, TimeoutError("exec timed out")], ids=["saved", "timed out"])
@pytest.mark.asyncio
async def test_the_route_keeps_its_acknowledgement_and_records_the_outcome(
    client, session, comp_bio_user, comp_bio_token, monkeypatch, error
):
    from app.api import notebook_sessions

    ns = await _running(session, comp_bio_user)
    adapter = _RouteAdapter(error)
    monkeypatch.setattr(notebook_sessions, "get_notebook_adapter", lambda: adapter)

    response = await client.post(
        f"/api/v1/notebooks/sessions/{ns.id}/sync", headers={"Authorization": f"Bearer {comp_bio_token}"}
    )

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "message": "Sync triggered"}
    [call] = adapter.calls
    assert call["workload"].pod_name == "bioaf-notebook-x"
    await session.refresh(ns)
    record = ns.provider_metadata["lifecycle"]["manual_sync"]
    assert record["state"] == ("failed" if error else "saved")
    if error:
        assert record["detail"] == "TimeoutError"


@pytest.mark.asyncio
async def test_the_route_does_not_exec_into_a_session_on_a_changed_cluster(
    client, session, comp_bio_user, comp_bio_token, monkeypatch
):
    from app.api import notebook_sessions

    ns = await _running(session, comp_bio_user, lifecycle={"cluster": "p/r/a", "reserved_at": "2026-12-17T00:00:00Z"})
    adapter = _RouteAdapter()
    adapter.workload_cluster = AsyncMock(return_value="p/r/b")
    monkeypatch.setattr(notebook_sessions, "get_notebook_adapter", lambda: adapter)

    response = await client.post(
        f"/api/v1/notebooks/sessions/{ns.id}/sync", headers={"Authorization": f"Bearer {comp_bio_token}"}
    )

    assert response.status_code == 200
    assert adapter.calls == []
    await session.refresh(ns)
    assert ns.provider_metadata["lifecycle"]["manual_sync"]["state"] == "not_attempted"


@pytest.mark.asyncio
async def test_a_manual_sync_never_runs_while_another_save_holds_the_claim(
    client, session, comp_bio_user, comp_bio_token, monkeypatch
):
    """Second review: Stop holds the save claim; a manual sync at the same time does nothing."""
    from datetime import datetime, timezone

    from app.api import notebook_sessions

    held = {"token": "stop-in-progress", "at": datetime.now(timezone.utc).isoformat()}
    ns = await _running(session, comp_bio_user, lifecycle={"save_claim": held})
    adapter = _RouteAdapter()
    monkeypatch.setattr(notebook_sessions, "get_notebook_adapter", lambda: adapter)
    response = await client.post(
        f"/api/v1/notebooks/sessions/{ns.id}/sync", headers={"Authorization": f"Bearer {comp_bio_token}"}
    )
    assert response.status_code == 200
    assert adapter.calls == []
    await session.refresh(ns)
    record = ns.provider_metadata["lifecycle"]
    assert record["manual_sync"]["state"] == "not_attempted"
    assert record["save_claim"]["token"] == "stop-in-progress"  # the Stop's claim is untouched


@pytest.mark.asyncio
async def test_a_manual_sync_releases_its_claim_and_records_no_owed_save(
    client, session, comp_bio_user, comp_bio_token, monkeypatch
):
    from app.api import notebook_sessions

    ns = await _running(session, comp_bio_user)
    adapter = _RouteAdapter()
    monkeypatch.setattr(notebook_sessions, "get_notebook_adapter", lambda: adapter)
    await client.post(f"/api/v1/notebooks/sessions/{ns.id}/sync", headers={"Authorization": f"Bearer {comp_bio_token}"})
    await session.refresh(ns)
    lifecycle = ns.provider_metadata["lifecycle"]
    assert lifecycle.get("save_claim") is None
    assert not (lifecycle.get("cleanup") or {}).get("save_outputs")
