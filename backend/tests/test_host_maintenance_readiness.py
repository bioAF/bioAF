"""Host maintenance admission and readiness (dec-sec step 00).

Before the application host goes down for an OS upgrade or disruptive maintenance, bioAF closes
admission of new host-dependent work (durably, so a restart keeps it closed) while saves, completion and
recovery continue, then waits a bounded time for everything to settle. Readiness reports each kind of
work as clear, blocking (with items) or unknown; unknown is never treated as clear.
"""

import json
from datetime import datetime, timedelta, timezone

import pytest

from app.config import settings
from app.runtime import TaskOwner, bound, require_admission
from app.services import host_maintenance_admission as admission
from app.services import host_maintenance_readiness as readiness

pytestmark = pytest.mark.asyncio


async def _no_instances():
    return []


def _categories(result) -> dict:
    return {c.name: c.state for c in result.categories}


# -- Admission ---------------------------------------------------------------------------------


async def test_admission_is_open_by_default(session):
    assert await admission.current(session) is None
    await admission.refresh(session)
    assert admission.closed_operation() is None


async def test_closing_admission_is_durable_and_refuses_new_launches(session):
    await admission.close(session, "op-1")
    await session.commit()
    admission.forget()  # a restarted process has only the database
    await admission.refresh(session)
    assert admission.closed_operation() == "op-1"
    owner = TaskOwner("test")
    with bound(owner):
        with pytest.raises(admission.MaintenanceAdmissionClosed):
            require_admission("pipeline launch")


async def test_reopening_admission_needs_the_same_operation(session):
    await admission.close(session, "op-1")
    with pytest.raises(admission.OperationMismatch):
        await admission.reopen(session, "op-2")
    await admission.reopen(session, "op-1")
    await session.commit()
    await admission.refresh(session)
    assert admission.closed_operation() is None
    owner = TaskOwner("test")
    with bound(owner):
        require_admission("pipeline launch")


async def test_a_second_operation_cannot_close_admission_while_one_holds_it(session):
    await admission.close(session, "op-1")
    with pytest.raises(admission.OperationMismatch):
        await admission.close(session, "op-2")
    await admission.close(session, "op-1")  # idempotent for the holder


async def test_a_refused_launch_is_a_plain_503_that_says_maintenance():
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from app.error_handlers import register_error_handlers

    app = FastAPI()
    register_error_handlers(app)

    @app.post("/launch")
    async def launch():
        raise admission.MaintenanceAdmissionClosed("pipeline launch", "op-1")

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        response = await client.post("/launch")
    assert response.status_code == 503
    assert "maintenance" in response.json()["detail"].lower()
    assert "op-1" not in response.text


# -- Readiness ---------------------------------------------------------------------------------


async def test_an_idle_installation_is_clear_in_every_category(session):
    result = await readiness.assess(session, owner=TaskOwner("idle"), inventory=_no_instances)
    assert result.ready
    assert set(_categories(result).values()) == {"clear"}
    assert set(_categories(result)) == {
        "work_nodes",
        "notebooks",
        "pipeline_runs",
        "infrastructure_operations",
        "environment_builds",
        "storage_writers",
        "background_work",
        "restore_review",
    }


async def _session_row(session, admin_user, *, session_type: str, status: str):
    from app.models.notebook_session import ComputeSession

    row = ComputeSession(
        user_id=admin_user.id,
        organization_id=admin_user.organization_id,
        session_type=session_type,
        resource_profile="standard",
        cpu_cores=2,
        memory_gb=4,
        status=status,
    )
    session.add(row)
    await session.flush()
    return row


@pytest.mark.parametrize("status", ["pending", "starting", "running", "stopping", "stop_failed"])
async def test_any_active_work_node_blocks(session, admin_user, status):
    await _session_row(session, admin_user, session_type="ssh", status=status)
    result = await readiness.assess(session, owner=TaskOwner("t"), inventory=_no_instances)
    assert not result.ready
    category = next(c for c in result.categories if c.name == "work_nodes")
    assert category.state == "blocking"
    assert category.count == 1


async def test_a_stopped_work_node_does_not_block(session, admin_user):
    await _session_row(session, admin_user, session_type="ssh", status="stopped")
    result = await readiness.assess(session, owner=TaskOwner("t"), inventory=_no_instances)
    assert _categories(result)["work_nodes"] == "clear"


async def test_an_instance_the_provider_still_lists_blocks_even_without_a_record(session):
    from app.platform.work_node_inventory import ManagedInstance

    async def one_instance():
        return [ManagedInstance(name="bioaf-wn-1", session_id=None)]

    from app.platform.platform_config_service import PlatformConfigService

    await PlatformConfigService.set(session, "compute_deployed", "true")
    result = await readiness.assess(session, owner=TaskOwner("t"), inventory=one_instance)
    assert _categories(result)["work_nodes"] == "blocking"


async def test_an_unavailable_provider_inventory_is_unknown_and_not_ready(session):
    from app.platform.platform_config_service import PlatformConfigService
    from app.platform.work_node_inventory import InventoryUnavailable

    async def broken():
        raise InventoryUnavailable("denied")

    await PlatformConfigService.set(session, "compute_deployed", "true")
    result = await readiness.assess(session, owner=TaskOwner("t"), inventory=broken)
    assert _categories(result)["work_nodes"] == "unknown"
    assert not result.ready


async def test_without_deployed_compute_there_are_no_work_node_instances_to_wait_for(session):
    """Found on a live install that never deployed compute: the provider cannot answer, and nothing runs."""
    from app.platform.work_node_inventory import InventoryUnavailable

    async def never_called():
        raise InventoryUnavailable("not deployed")

    result = await readiness.assess(session, owner=TaskOwner("t"), inventory=never_called)
    assert _categories(result)["work_nodes"] == "clear"
    assert result.ready


@pytest.mark.parametrize("status", ["pending", "starting", "running", "idle"])
async def test_an_active_notebook_blocks(session, admin_user, status):
    await _session_row(session, admin_user, session_type="notebook", status=status)
    result = await readiness.assess(session, owner=TaskOwner("t"), inventory=_no_instances)
    assert _categories(result)["notebooks"] == "blocking"


@pytest.mark.parametrize(
    "status,blocks", [("pending", True), ("running", True), ("completed", False), ("failed", False)]
)
async def test_pipeline_runs_block_while_pending_or_running(session, admin_user, status, blocks):
    from app.models.experiment import Experiment
    from app.models.pipeline_run import PipelineRun

    exp = Experiment(name="e", organization_id=admin_user.organization_id, status="processing")
    session.add(exp)
    await session.flush()
    session.add(
        PipelineRun(
            organization_id=admin_user.organization_id,
            experiment_id=exp.id,
            pipeline_name="rnaseq",
            pipeline_version="3.14.0",
            status=status,
        )
    )
    await session.flush()
    result = await readiness.assess(session, owner=TaskOwner("t"), inventory=_no_instances)
    assert _categories(result)["pipeline_runs"] == ("blocking" if blocks else "clear")


async def test_in_process_background_work_blocks(session):
    owner = TaskOwner("t")
    owner.reserve("pdf-extraction")
    result = await readiness.assess(session, owner=owner, inventory=_no_instances)
    category = next(c for c in result.categories if c.name == "background_work")
    assert category.state == "blocking"
    assert "pdf-extraction" in " ".join(category.items)


async def test_readiness_items_name_kinds_and_counts_without_secrets(session, admin_user):
    await _session_row(session, admin_user, session_type="ssh", status="running")
    result = await readiness.assess(session, owner=TaskOwner("t"), inventory=_no_instances)
    payload = json.dumps(readiness.as_dict(result))
    assert "heartbeat_token" not in payload
    assert "sync_private_key" not in payload


# -- Snapshot for the host agent -------------------------------------------------------------------


async def test_the_snapshot_names_its_operation_and_time(tmp_path, monkeypatch, session):
    monkeypatch.setattr(settings, "update_status_dir", str(tmp_path))
    result = await readiness.assess(session, owner=TaskOwner("t"), inventory=_no_instances)
    readiness.write_snapshot("op-1", result)
    data = json.loads((tmp_path / readiness.SNAPSHOT_FILE).read_text())
    assert data["schema"] == 1
    assert data["operation_id"] == "op-1"
    assert data["ready"] is True
    computed = datetime.fromisoformat(data["computed_at"])
    assert datetime.now(timezone.utc) - computed < timedelta(seconds=30)
    assert oct((tmp_path / readiness.SNAPSHOT_FILE).stat().st_mode)[-3:] == "644"


# -- The watch job -----------------------------------------------------------------------------------


async def test_the_watch_job_mirrors_admission_and_publishes_readiness_only_while_closed(
    tmp_path, monkeypatch, db_engine, session
):
    from app.tasks import jobs

    monkeypatch.setattr(settings, "update_status_dir", str(tmp_path))
    monkeypatch.setattr(readiness, "default_inventory", _no_instances)
    [job] = [j for j in jobs.PERIODIC_JOBS if j.role == "host-maintenance-watch"]
    assert job.interval <= 10
    iteration = job.prepare()

    admission.forget()
    await iteration()
    assert admission.closed_operation() is None
    assert not (tmp_path / readiness.SNAPSHOT_FILE).exists()

    await admission.close(session, "op-7")
    await session.commit()
    admission.forget()
    await iteration()
    assert admission.closed_operation() == "op-7"
    data = json.loads((tmp_path / readiness.SNAPSHOT_FILE).read_text())
    assert data["operation_id"] == "op-7"

    await admission.reopen(session, "op-7")
    await session.commit()
    await iteration()
    assert admission.closed_operation() is None


async def test_the_watch_job_does_not_count_itself_as_background_work(session):
    owner = TaskOwner("t")
    with owner.activity("host-maintenance-watch"):
        result = await readiness.assess(session, owner=owner, inventory=_no_instances)
    assert result.ready


async def test_startup_restores_closed_admission_before_serving(session, db_engine):
    from app import startup

    assert "host_maintenance_admission" in [s.name for s in startup.NORMAL_STEPS]
    await admission.close(session, "op-9")
    await session.commit()
    admission.forget()
    step = next(s for s in startup.NORMAL_STEPS if s.name == "host_maintenance_admission")
    # The step opens its own session from app.database, which the test fixtures route to the test database.
    await step.run(None)
    assert admission.closed_operation() == "op-9"
    await admission.reopen(session, "op-9")
    await session.commit()
