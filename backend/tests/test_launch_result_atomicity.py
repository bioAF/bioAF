"""One atomic launch-result decision with one authoritative outcome (review of ``0c0c3ca3``, findings 2 and 3).

``notebook_lifecycle.apply_launch_result`` locks the session row before compatibility is evaluated and holds it
through identity recording, provenance and the caller's transition, so a competing worker can never change the
record between the decision and its consequences. Every caller, interactive and headless, complete and partial,
receives the stored session afterwards, a conflict included, so the returned state, the audit record, the input
provenance and the validation driver all agree with what is persisted.
"""

from unittest.mock import patch

import pytest
from sqlalchemy import select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.adapters.models import LaunchIncomplete, ServiceState, SessionInfo
from app.models.audit_log import AuditLog
from app.models.notebook_session import ComputeSession
from app.services import notebook_execution_service as nes
from app.services import notebook_lifecycle
from app.adapters import session_status
from tests import test_headless_lifecycle
from tests.test_headless_lifecycle import _input_file, _inputs_of, _launch

k8s = test_headless_lifecycle.k8s  # the shared adapter fixture

pytestmark = pytest.mark.asyncio

OTHER = "bioaf-notebook-other"


async def _compete(factory, sid) -> bool:
    """Another worker repoints the record at another workload; True if its write committed (it waits at most 300 ms
    for the row)."""
    async with factory() as db:
        await db.execute(text("SET LOCAL lock_timeout = '300ms'"))
        try:
            await db.execute(update(ComputeSession).where(ComputeSession.id == sid).values(compute_job_ref=OTHER))
            await db.commit()
            return True
        except DBAPIError:
            await db.rollback()
            return False


def _adopted_during_create(factory, *, status="pending", job_ref=None):
    """A launch that, while its create is in flight, sees the run's Pod adopted (its cluster and UID recorded, so the
    reply reports nothing new: the ``unchanged`` decision) and the run moved to ``status``."""

    async def during(sid):
        async with factory() as db:
            row = await db.get(ComputeSession, sid)
            lifecycle = {**nes._lifecycle(row), "cluster_instance": "instance-a", "pod_uid": "pod-uid-1"}
            values = {"status": status, "provider_metadata": {**(row.provider_metadata or {}), "lifecycle": lifecycle}}
            if job_ref:
                values["compute_job_ref"] = job_ref
            await db.execute(update(ComputeSession).where(ComputeSession.id == sid).values(**values))
            await db.commit()

    return during


def _headless_launch(k8s, factory, reply, *, during):
    async def launch(spec):
        sid = spec["session_id"]
        await during(sid)
        info = SessionInfo(
            session_id=str(sid),
            status=ServiceState.RUNNING,
            pod_name=f"bioaf-notebook-{sid}",
            namespace="bioaf-notebooks",
            pod_uid="pod-uid-1",
            cluster_instance="instance-a",
        )
        if reply == "partial":
            raise LaunchIncomplete(info, "the launch did not finish") from RuntimeError("the launch did not finish")
        return info

    k8s.launch_session = launch


def _on_instance_a(k8s):
    async def refresh():
        return None

    k8s._get_api_client_async = refresh
    k8s._gke.client_instance = lambda: "instance-a"


async def _stored(factory, sid):
    async with factory() as db:
        return await db.get(ComputeSession, sid)


def _at(boundary, factory, competed: dict, monkeypatch):
    """A competing worker at ``boundary`` of the launch-result decision; ``competed["ok"]`` records whether its write
    committed."""

    async def compete_once(sid):
        if "ok" not in competed:
            competed["ok"] = await _compete(factory, sid)

    real_record = session_status.record_identity
    real_link = notebook_lifecycle.link_inputs

    async def record(db, **kw):
        if boundary == "before compatibility":
            await compete_once(kw["session_id"])
        decided = await real_record(db, **kw)
        if boundary == "after compatibility":
            await compete_once(kw["session_id"])
        return decided

    async def link(db, ns):
        linked = await real_link(db, ns)
        if boundary == "after provenance":
            await compete_once(ns.id)
        return linked

    monkeypatch.setattr(session_status, "record_identity", record)
    monkeypatch.setattr(notebook_lifecycle, "link_inputs", link)


def _assert_consistent(stored, linked, fid, competed):
    """Provenance agrees with the record it was decided on: inputs are linked only to a record still describing this
    launch, and a competing workload change either landed first (nothing linked) or waited for the decision."""
    if competed.get("ok"):
        assert stored.compute_job_ref == OTHER
        assert linked == [], (stored.compute_job_ref, linked)
    else:
        assert stored.compute_job_ref in (None, f"bioaf-notebook-{stored.id}"), stored.compute_job_ref
        assert linked == [fid], linked


# -- finding 2: the decision is atomic -------------------------------------------------------------------------------


@pytest.mark.parametrize("boundary", ["before compatibility", "after compatibility", "after provenance"])
@pytest.mark.parametrize("reply", ["complete", "partial"])
async def test_a_competing_workload_change_never_gets_a_headless_runs_inputs_linked(
    session,
    admin_user,
    monkeypatch,
    k8s,
    db_engine,
    reply,
    boundary,
):
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    fid = await _input_file(session, admin_user)
    _on_instance_a(k8s)
    _headless_launch(k8s, factory, reply, during=_adopted_during_create(factory))
    competed: dict = {}
    _at(boundary, factory, competed, monkeypatch)
    cs = await _launch(session, admin_user, monkeypatch, k8s, input_file_ids=[fid])
    await session.commit()
    _assert_consistent(await _stored(factory, cs.id), await _inputs_of(db_engine, cs.id), fid, competed)
    if boundary != "before compatibility":
        assert competed["ok"] is False  # the row was held from the decision to the commit


async def _interactive_reserved(session, admin_user, fid):
    from tests.test_notebook_lifecycle_state import _seed

    lifecycle = {
        "reserved_at": "x",
        "cluster_instance": "instance-test",
        "pod_uid": "adopted-pod",
        "input_file_ids": [fid],
    }
    return await _seed(session, admin_user, status="pending", metadata={"lifecycle": lifecycle}, unbound=True)


async def _interactive_reply(db, row, reply):
    from types import SimpleNamespace

    from app.services.notebook_service import _complete_reserved_launch, _fail_reserved_launch, launch_identity

    if reply == "complete":
        result = SimpleNamespace(status="starting", access_url=None, pod_uid="adopted-pod", cluster_instance=None)
        await _complete_reserved_launch(db, row, result)
    else:
        info = SessionInfo(session_id=str(row.id), status="starting", pod_uid="adopted-pod")
        await _fail_reserved_launch(db, row, "unknown", "x", identity=launch_identity(LaunchIncomplete(info).info))


@pytest.mark.parametrize("boundary", ["before compatibility", "after compatibility", "after provenance"])
@pytest.mark.parametrize("reply", ["complete", "partial"])
async def test_a_competing_workload_change_never_gets_an_interactive_sessions_inputs_linked(
    session, admin_user, db_engine, monkeypatch, reply, boundary
):
    from app.models.file import File

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    f = File(organization_id=admin_user.organization_id, storage_uri="gs://w/in.h5ad", filename="in.h5ad")
    f.file_type = "h5ad"
    session.add(f)
    await session.commit()
    ns = await _interactive_reserved(session, admin_user, f.id)
    competed: dict = {}
    _at(boundary, factory, competed, monkeypatch)
    async with factory() as db:
        row = await db.get(type(ns), ns.id)
        await _interactive_reply(db, row, reply)
        await db.commit()
    stored = await _stored(factory, ns.id)
    linked = await _inputs_of(db_engine, ns.id)
    if competed.get("ok"):
        assert stored.compute_job_ref == OTHER and linked == [], (stored.compute_job_ref, linked)
    else:
        assert stored.compute_job_ref == ns.compute_job_ref and linked == [f.id], (stored.compute_job_ref, linked)
    if boundary != "before compatibility":
        assert competed["ok"] is False


# -- finding 3: one authoritative outcome for every caller -----------------------------------------------------------


async def _audited_status(factory, sid):
    async with factory() as db:
        rows = (
            (
                await db.execute(
                    select(AuditLog).where(AuditLog.entity_type == "notebook_session", AuditLog.entity_id == sid)
                )
            )
            .scalars()
            .all()
        )
    return [(r.details_json or {}).get("status") for r in rows if r.action == "execute_template"]


@pytest.mark.parametrize("stored_status", ["stopped", "failed", "completed"])
@pytest.mark.parametrize("reply", ["complete", "partial"])
async def test_a_conflicting_headless_result_returns_and_audits_the_stored_run(
    session,
    admin_user,
    monkeypatch,
    k8s,
    db_engine,
    reply,
    stored_status,
):
    """A launch result naming another workload than the one recorded meanwhile moves and links nothing; the caller
    gets the stored run, and the audit record says what is stored."""
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    fid = await _input_file(session, admin_user)
    _on_instance_a(k8s)
    _headless_launch(k8s, factory, reply, during=_adopted_during_create(factory, status=stored_status, job_ref=OTHER))
    cs = await _launch(session, admin_user, monkeypatch, k8s, input_file_ids=[fid])
    await session.commit()
    stored = await _stored(factory, cs.id)
    assert (cs.status, cs.compute_job_ref) == (stored.status, stored.compute_job_ref) == (stored_status, OTHER)
    assert nes._lifecycle(stored).get("launch_conflict"), nes._lifecycle(stored)
    assert await _audited_status(factory, cs.id) == [stored_status]
    assert await _inputs_of(db_engine, cs.id) == []


@pytest.mark.parametrize("stored_status", ["stopped", "failed"])
@pytest.mark.parametrize("reply", ["complete", "partial"])
async def test_a_conflicting_interactive_result_leaves_the_stored_session_in_memory(
    session, admin_user, db_engine, reply, stored_status
):
    from tests.test_notebook_lifecycle_state import _seed

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    lifecycle = {"reserved_at": "x", "cluster_instance": "instance-test", "pod_uid": "adopted-pod"}
    ns = await _seed(session, admin_user, status=stored_status, metadata={"lifecycle": lifecycle}, unbound=True)
    from types import SimpleNamespace

    from sqlalchemy.orm.attributes import set_committed_value

    from app.services.notebook_service import _complete_reserved_launch, _fail_reserved_launch, launch_identity

    async with factory() as db:
        row = await db.get(type(ns), ns.id)
        set_committed_value(row, "status", "pending")  # the caller's copy, read before another worker settled it
        if reply == "complete":
            result = SimpleNamespace(status="starting", access_url=None, pod_uid="other-pod", cluster_instance=None)
            await _complete_reserved_launch(db, row, result)
        else:
            info = SessionInfo(session_id=str(ns.id), status="starting", pod_uid="other-pod")
            await _fail_reserved_launch(db, row, "unknown", "x", identity=launch_identity(LaunchIncomplete(info).info))
        returned = row.status
        await db.commit()
    stored = await _stored(factory, ns.id)
    assert returned == stored.status == stored_status


@pytest.mark.parametrize("reply", ["complete", "partial"])
async def test_the_validation_driver_falls_back_at_once_on_a_conflicting_result_for_a_failed_run(
    session,
    admin_user,
    monkeypatch,
    k8s,
    db_engine,
    reply,
):
    """The driver decides from the stored run: a run another worker failed while its launch was in flight degrades
    the study to Level 2 at once, as a launch failure."""
    from app.services.validation_driver_service import ValidationDriverService

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    _on_instance_a(k8s)
    _headless_launch(k8s, factory, reply, during=_adopted_during_create(factory, status="failed", job_ref=OTHER))
    degraded: list = []

    async def degrade(db, study, evidence, reason):
        degraded.append(reason)
        return True

    from tests.test_notebook_execution import _patch_common, _template

    _patch_common(monkeypatch)
    tmpl = await _template(session, admin_user.organization_id)
    study = await _study(session, admin_user, tmpl.id)
    with (
        patch.object(nes, "get_notebook_adapter", return_value=k8s),
        patch.object(ValidationDriverService, "_degrade_to_level2", side_effect=degrade),
    ):
        await ValidationDriverService._handle_reproducing(session, study)
    assert degraded == ["the differential reproduction notebook failed to launch"]


async def _study(session, admin_user, template_id):
    from app.models.validation_study import ValidationStudy

    study = ValidationStudy(
        organization_id=admin_user.organization_id,
        requested_by_user_id=admin_user.id,
        state="reproducing",
        evidence_json={"level3": {"template_id": template_id, "parameters": {}}},
    )
    session.add(study)
    await session.commit()
    return study
