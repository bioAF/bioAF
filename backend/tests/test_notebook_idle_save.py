"""Both idle stops save and register a session's work exactly as Stop does.

``SessionMonitorService`` (running sessions past ``last_activity_at``, falling back to ``started_at``)
and ``NotebookService.check_idle_sessions`` (sessions marked ``idle``) used to terminate without the
working bucket, so ``/outputs`` and scripts were never saved and nothing was registered. Both now go
through ``terminate_and_save_outputs``. Idle policy, timing and which sessions are selected are
unchanged; the current selection is characterized below.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio
from sqlalchemy import select

from app.adapters.models import ServiceState, StoredObject, TerminationResult
from app.models.notebook_session import NotebookSession
from tests.support.notebook_contract import NotebookContract


class _Adapter(NotebookContract):
    """Records the terminate call; reports one saved output."""

    manages_workloads = False

    def __init__(self):
        self.calls: list[dict] = []

    async def terminate_session(self, session_id, **kwargs):
        self.calls.append(kwargs)
        uri = f"gs://bioaf-working/sessions/{kwargs.get('_sid', session_id)}/outputs/plot.png"
        return TerminationResult(
            status=ServiceState.STOPPED,
            output_files=[StoredObject(filename="plot.png", storage_uri=uri, size_bytes=10)],
            output_prefix="gs://bioaf-working/sessions/x/outputs/",
            saved=True,  # a confirmed save: only then are outputs registered
        )


async def _seed(session, admin_user, **fields) -> NotebookSession:
    ns = NotebookSession(
        user_id=admin_user.id,
        organization_id=admin_user.organization_id,
        session_type=fields.pop("session_type", "jupyter"),
        resource_profile="small",
        cpu_cores=2,
        memory_gb=4,
        slurm_job_id="0",
        compute_job_ref="bioaf-notebook-x",
        k8s_pod_name="bioaf-notebook-x",
        k8s_namespace="bioaf-notebooks",
        provider_metadata={"namespace": "bioaf-notebooks", "pod_name": "bioaf-notebook-x"},
        gcs_home_prefix=f"gs://bioaf-working/notebooks/{admin_user.id}/",
        started_at=datetime.now(timezone.utc) - timedelta(hours=6),
        **fields,
    )
    session.add(ns)
    await session.flush()
    ns.slurm_job_id = str(ns.id)
    await session.commit()
    return ns


@pytest_asyncio.fixture
async def working_bucket(session):
    from app.platform.platform_config_service import PlatformConfigService

    await PlatformConfigService.set(session, "working_bucket_name", "bioaf-working")
    await session.commit()


async def _registered(session, ns) -> list[str]:
    from app.models.notebook_session_file import NotebookSessionFile

    rows = await session.execute(select(NotebookSessionFile).where(NotebookSessionFile.session_id == ns.id))
    return [r.access_type for r in rows.scalars().all()]


@pytest.mark.asyncio
async def test_the_monitor_idle_stop_saves_and_registers_outputs(session, admin_user, working_bucket, monkeypatch):
    from app.adapters import registry
    from app.services.session_monitor import SessionMonitorService

    ns = await _seed(
        session, admin_user, status="running", last_activity_at=datetime.now(timezone.utc) - timedelta(hours=5)
    )
    adapter = _Adapter()
    monkeypatch.setattr(registry, "get_notebook_adapter", lambda: adapter)
    monkeypatch.setattr("app.services.notebook_service.get_notebook_adapter", lambda: adapter)

    await SessionMonitorService.poll_notebook_sessions(session, idle_timeout_hours=4)

    [call] = adapter.calls
    assert call["working_bucket"] == "bioaf-working"
    await session.refresh(ns)
    assert ns.status == "stopped"
    assert "output" in await _registered(session, ns)


@pytest.mark.asyncio
async def test_the_marked_idle_stop_saves_and_registers_outputs(session, admin_user, working_bucket, monkeypatch):
    from app.services import notebook_service as svc

    ns = await _seed(session, admin_user, status="idle", idle_since=datetime.now(timezone.utc) - timedelta(hours=5))
    adapter = _Adapter()
    monkeypatch.setattr(svc, "get_notebook_adapter", lambda: adapter)

    await svc.NotebookService.check_idle_sessions(session, idle_timeout_hours=4)

    [call] = adapter.calls
    assert call["working_bucket"] == "bioaf-working"
    await session.refresh(ns)
    assert ns.status == "stopped"
    assert "output" in await _registered(session, ns)


@pytest.mark.asyncio
async def test_an_active_session_is_not_idle_stopped(session, admin_user, working_bucket, monkeypatch):
    from app.adapters import registry
    from app.services.session_monitor import SessionMonitorService

    await _seed(
        session, admin_user, status="running", last_activity_at=datetime.now(timezone.utc) - timedelta(minutes=5)
    )
    adapter = _Adapter()
    monkeypatch.setattr(registry, "get_notebook_adapter", lambda: adapter)
    monkeypatch.setattr("app.services.notebook_service.get_notebook_adapter", lambda: adapter)

    await SessionMonitorService.poll_notebook_sessions(session, idle_timeout_hours=4)
    assert adapter.calls == []


@pytest.mark.parametrize(
    "session_type,stopped", [("ssh", False), ("headless", True)], ids=["work node excluded", "headless selected"]
)
@pytest.mark.asyncio
async def test_current_monitor_selection_is_characterized(
    session, admin_user, working_bucket, monkeypatch, session_type, stopped
):
    """Characterization, not endorsement: the monitor excludes Work Nodes but selects a long headless
    run with no recorded activity (falls back to ``started_at``). Recorded in status.md for the owner;
    which sessions are stopped is unchanged in step 10."""
    from app.adapters import registry
    from app.services.session_monitor import SessionMonitorService

    await _seed(session, admin_user, status="running", session_type=session_type)
    adapter = _Adapter()
    monkeypatch.setattr(registry, "get_notebook_adapter", lambda: adapter)
    monkeypatch.setattr("app.services.notebook_service.get_notebook_adapter", lambda: adapter)
    # A headless run is stopped through its own owner (third review), with the same adapter.
    monkeypatch.setattr("app.services.notebook_execution_service.get_notebook_adapter", lambda: adapter)

    await SessionMonitorService.poll_notebook_sessions(session, idle_timeout_hours=4)
    assert bool(adapter.calls) is stopped
