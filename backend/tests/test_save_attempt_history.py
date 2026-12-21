"""Save-attempt history survives every cleanup writer (review of ``754543a1``, finding 1).

The count of real save failures belongs to the outstanding save obligation, not to whichever lifecycle operation
writes the cleanup record next. The one cleanup write (``session_status._transition_statement``, used by every
writer through ``transition_in`` / ``record_cleanup``) keeps ``save_attempts`` while the same save is owed, takes a
value the writer decides (``record_outcome``), and drops it once the save is confirmed or no longer owed.
"""

from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.adapters.models import ServiceState, TerminationResult
from app.models.notebook_session import ComputeSession
from app.services import notebook_execution_service as nes
from app.services.notebook_execution_service import NotebookExecutionService
from tests.test_headless_lifecycle import _adapter, _launch

pytestmark = pytest.mark.asyncio

PRIOR = nes.MAX_SAVE_ATTEMPTS - 1


async def _run_with_failures(session, admin_user, monkeypatch, db_engine, *, status="running", adapter=None):
    """A headless run whose save has already failed ``PRIOR`` times (save owed, attempts recorded)."""
    adapter = adapter or _adapter(status=ServiceState.RUNNING)
    cs = await _launch(session, admin_user, monkeypatch, adapter)
    await session.commit()
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory() as db:
        row = await db.get(ComputeSession, cs.id)
        lifecycle = {
            **nes._lifecycle(row),
            "cleanup": {"state": "pending", "save_outputs": True, "save_attempts": PRIOR},
        }
        await db.execute(
            update(ComputeSession)
            .where(ComputeSession.id == cs.id)
            .values(status=status, provider_metadata={**(row.provider_metadata or {}), "lifecycle": lifecycle})
        )
        await db.commit()
    await session.refresh(cs)
    return cs, factory


async def _cleanup_of(factory, sid) -> dict:
    async with factory() as db:
        return nes._lifecycle(await db.get(ComputeSession, sid))["cleanup"]


def _failing():
    return _adapter(status=ServiceState.RUNNING, terminate=TerminationResult(save_outcome="save_failed"))


async def test_an_idle_termination_after_four_failures_blocks_at_the_fifth(session, admin_user, monkeypatch, db_engine):
    adapter = _failing()
    cs, factory = await _run_with_failures(session, admin_user, monkeypatch, db_engine, adapter=adapter)
    with (
        patch.object(nes, "get_notebook_adapter", return_value=adapter),
        patch.object(NotebookExecutionService, "_working_bucket", AsyncMock(return_value="bioaf-working")),
    ):
        await NotebookExecutionService.stop_idle(session, cs)
    await session.commit()
    cleanup = await _cleanup_of(factory, cs.id)
    assert cleanup["save_attempts"] == nes.MAX_SAVE_ATTEMPTS, cleanup
    assert cleanup["state"] == "blocked" and cleanup["save_outputs"] is True, cleanup


async def test_a_failure_transition_after_four_failures_blocks_at_the_fifth(
    session, admin_user, monkeypatch, db_engine
):
    adapter = _failing()
    cs, factory = await _run_with_failures(session, admin_user, monkeypatch, db_engine, adapter=adapter)
    with (
        patch.object(nes, "get_notebook_adapter", return_value=adapter),
        patch.object(NotebookExecutionService, "_working_bucket", AsyncMock(return_value="bioaf-working")),
    ):
        await NotebookExecutionService._fail(session, cs, "the run deadline passed", ran=True)
    await session.commit()
    cleanup = await _cleanup_of(factory, cs.id)
    assert cleanup["save_attempts"] == nes.MAX_SAVE_ATTEMPTS, cleanup
    assert cleanup["state"] == "blocked", cleanup


@pytest.mark.parametrize(
    "writer",
    ["adoption deferral", "block past the run deadline", "unverifiable identity block"],
)
async def test_a_deferral_or_block_keeps_the_recorded_attempts(session, admin_user, monkeypatch, db_engine, writer):
    cs, factory = await _run_with_failures(session, admin_user, monkeypatch, db_engine, status="failed")
    if writer == "adoption deferral":
        await nes._cleanup(session, cs, "pending", save_outputs=True)
    else:
        await nes._block(session, cs, "its state could not be verified before the run deadline", owes_save=True)
    await session.commit()
    cleanup = await _cleanup_of(factory, cs.id)
    assert cleanup["save_attempts"] == PRIOR, cleanup
    assert cleanup["save_outputs"] is True, cleanup


@pytest.mark.parametrize(
    "write,expected",
    [
        ({"cleanup": {"state": "pending"}}, PRIOR),  # another operation, same owed save: kept
        ({"cleanup": {"state": "blocked", "detail": "operator"}}, PRIOR),
        ({"cleanup": {"state": "pending", "save_attempts": PRIOR + 1}}, PRIOR + 1),  # the outcome owner decides
        ({"cleanup": {"state": "complete", "save_outputs": False}}, None),  # no save owed any more: dropped
    ],
)
async def test_the_one_cleanup_write_keeps_attempts_only_for_the_owed_save(
    session, admin_user, monkeypatch, db_engine, write, expected
):
    from app.adapters.session_status import transition_in

    cs, factory = await _run_with_failures(session, admin_user, monkeypatch, db_engine, status="failed")
    await transition_in(
        session,
        organization_id=cs.organization_id,
        session_id=cs.id,
        expected_statuses=None,
        expected_job_ref=cs.compute_job_ref,
        lifecycle=write,
    )
    await session.commit()
    assert (await _cleanup_of(factory, cs.id)).get("save_attempts") == expected


async def test_a_confirmed_save_drops_the_attempts(session, admin_user, monkeypatch, db_engine):
    from app.adapters.session_status import transition_in

    cs, factory = await _run_with_failures(session, admin_user, monkeypatch, db_engine, status="failed")
    await transition_in(
        session,
        organization_id=cs.organization_id,
        session_id=cs.id,
        expected_statuses=None,
        expected_job_ref=cs.compute_job_ref,
        lifecycle={"cleanup": {"state": "pending"}},
        confirm_save=True,
    )
    await session.commit()
    cleanup = await _cleanup_of(factory, cs.id)
    assert "save_attempts" not in cleanup and cleanup["save_outputs"] is False, cleanup


# -- live finding at deploy (15b615f1): a headless run has no Service ----------------------------------------------


@pytest.mark.parametrize("backend", ["gke", "eks"])
async def test_a_headless_release_never_reads_a_service(backend):
    """A headless workload names no Service. The real API server answers a read of an empty name with the namespace's
    Service list (no labels), which failed the ownership check and left every finished run ``blocked``; its release
    reads no Service and reports it absent."""
    from unittest.mock import MagicMock

    from app.adapters.notebooks.kubernetes import notebook_workload
    from app.adapters.notebooks.lifecycle import release_steps
    from tests.support.notebook_identity import INSTANCE, recorded

    # The run's identity as the headless service builds it (``notebook_execution_service._workload``): no Service.
    workload = recorded(notebook_workload(49, 2, "headless", organization_id=1), service_uid=None).model_copy(
        update={"cluster_instance": INSTANCE, "service_name": ""}
    )
    assert not workload.service_name
    core = MagicMock()
    core.read_namespaced_service.return_value = MagicMock(metadata=MagicMock(labels=None, uid=None))
    service = next(s for s in release_steps(core, workload) if s.kind == "service")
    final, _uid = service.inspect()
    assert final is not None and final.state == "absent", final
    core.read_namespaced_service.assert_not_called()


def test_containment_never_reads_a_service_for_a_workload_that_names_none():
    from unittest.mock import MagicMock

    from app.adapters.models import NotebookWorkload
    from app.adapters.notebooks.lifecycle import contain_service

    core = MagicMock()
    w = NotebookWorkload(
        session_id=49,
        user_id=2,
        session_type="headless",
        namespace="bioaf-notebooks",
        pod_name="bioaf-notebook-49",
        service_name="",
        cluster_instance="i",
        pod_uid="p",
    )
    assert contain_service(core, w, True, 5.0) == (False, False, "no Service")
    core.read_namespaced_service.assert_not_called()
