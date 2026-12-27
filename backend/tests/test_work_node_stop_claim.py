"""The Stop claim: who may take it, and when its holder may still renew it or write under it.

Real database. A claim is taken only on a Work Node row that can still be stopped; it is renewed and
written under only while it is fresh, within its attempt's time, for the attempt it recorded and the VM it
bound.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest

from tests.support.work_node_clouds import launch_facts_mock

from tests.support.work_node_clouds import reserve
from sqlalchemy import select, text

from app.models.notebook_session import ComputeSession


async def _row(session, user, *, status="running", session_type="ssh", claimed=None, metadata=None):
    node = ComputeSession(
        user_id=user.id,
        organization_id=user.organization_id,
        session_type=session_type,
        resource_profile="custom",
        machine_type="n2-standard-4",
        cpu_cores=4,
        memory_gb=16,
        status=status,
        gce_instance_name="vm-1",
        gce_zone="z",
        provider_instance_id="i-1",
        launch_attempt_id="attempt-1",
        stop_claimed_at=claimed,
        provider_metadata=metadata or {},
    )
    session.add(reserve(node))
    await session.commit()
    return node


async def _fresh(node_id):
    from app.database import async_session_factory

    async with async_session_factory() as db:
        return (await db.execute(select(ComputeSession).where(ComputeSession.id == node_id))).scalar_one()


async def _claim(node):
    from app.database import async_session_factory
    from app.services.work_node_service import WorkNodeService

    async with async_session_factory() as db:
        row = (await db.execute(select(ComputeSession).where(ComputeSession.id == node.id))).scalar_one()
        return await WorkNodeService._claim_stop(db, row)


@pytest.mark.asyncio
async def test_a_stopped_work_node_is_never_claimed_again(session, comp_bio_user):
    node = await _row(session, comp_bio_user, status="stopped")
    assert not await _claim(node)
    row = await _fresh(node.id)
    assert (row.status, row.stop_claimed_at) == ("stopped", None)


@pytest.mark.asyncio
async def test_a_stop_of_a_stopped_work_node_changes_nothing(session, comp_bio_user):
    from app.database import async_session_factory
    from app.services.work_node_service import WorkNodeService

    node = await _row(session, comp_bio_user, status="stopped")
    async with async_session_factory() as db:
        result = await WorkNodeService.stop_work_node(
            db, node.id, comp_bio_user.id, org_id=comp_bio_user.organization_id
        )
    assert result.status == "stopped"
    assert (await _fresh(node.id)).stop_claimed_at is None


@pytest.mark.asyncio
async def test_only_a_work_node_row_is_ever_claimed(session, comp_bio_user):
    node = await _row(session, comp_bio_user, session_type="jupyter")
    assert not await _claim(node)
    assert (await _fresh(node.id)).status == "running"


def _stop_claim(node, held, **kw):
    from app.database import async_session_factory
    from app.services.work_node_stop import StopClaim

    return StopClaim(async_session_factory, node.id, node.organization_id, held=held, **kw)


@pytest.mark.asyncio
async def test_a_claim_is_not_renewed_past_its_attempts_time(session, comp_bio_user):
    from app.services.work_node_stop import ATTEMPT_BUDGET

    held = datetime.now(timezone.utc)
    node = await _row(session, comp_bio_user, status="stopping", claimed=held)
    claim = _stop_claim(node, held, started_at=held - ATTEMPT_BUDGET - timedelta(seconds=1))
    assert not await claim.renew()


@pytest.mark.asyncio
async def test_an_expired_claim_is_never_revived(session, comp_bio_user):
    from app.services.work_node_service import STOP_CLAIM_TTL

    held = datetime.now(timezone.utc) - STOP_CLAIM_TTL - timedelta(seconds=1)
    node = await _row(session, comp_bio_user, status="stopping", claimed=held)
    claim = _stop_claim(node, held, started_at=datetime.now(timezone.utc))
    assert not await claim.renew()


@pytest.mark.asyncio
async def test_nothing_is_written_under_a_claim_for_another_attempt_or_another_vm(session, comp_bio_user):
    from app.services.work_node_stop import ClaimLost

    held = datetime.now(timezone.utc)
    node = await _row(
        session, comp_bio_user, status="stopping", claimed=held, metadata={"stop": {"attempt": {"id": "theirs"}}}
    )
    other_attempt = _stop_claim(node, held, attempt_id="mine", vm="i-1")
    with pytest.raises(ClaimLost):
        await other_attempt.store({"attempt": {"id": "mine"}, "x": 1})
    assert not await other_attempt.renew()
    other_vm = _stop_claim(node, held, attempt_id="theirs", vm="i-2")
    with pytest.raises(ClaimLost):
        await other_vm.store({"attempt": {"id": "theirs"}, "x": 1})
    ours = _stop_claim(node, held, attempt_id="theirs", vm="i-1")
    await ours.store({"attempt": {"id": "theirs"}, "x": 1})
    assert (await _fresh(node.id)).provider_metadata["stop"]["x"] == 1


# -- Review round 2: the full claim guard on every write; takeover settles an expired attempt ----------


@pytest.mark.asyncio
async def test_an_expired_claim_can_neither_write_nor_record_its_outcome(session, comp_bio_user):
    from app.database import async_session_factory
    from app.services.work_node_service import WorkNodeService
    from app.services.work_node_stop import ClaimLost

    held = datetime.now(timezone.utc) - timedelta(minutes=20)
    node = await _row(session, comp_bio_user, status="stopping", claimed=held)
    claim = _stop_claim(node, held, started_at=held)
    assert not await claim.renew()
    with pytest.raises(ClaimLost):
        await claim.store({"x": 1})
    async with async_session_factory() as db:
        row = (await db.execute(select(ComputeSession).where(ComputeSession.id == node.id))).scalar_one()
        assert not await WorkNodeService._still_claimed(db, row, claim)
    assert "x" not in ((await _fresh(node.id)).provider_metadata.get("stop") or {})


@pytest.mark.asyncio
async def test_a_claim_past_its_attempts_time_can_neither_write_nor_record_its_outcome(session, comp_bio_user):
    from app.database import async_session_factory
    from app.services.work_node_service import WorkNodeService
    from app.services.work_node_stop import ATTEMPT_BUDGET, ClaimLost

    held = datetime.now(timezone.utc)
    node = await _row(session, comp_bio_user, status="stopping", claimed=held)
    claim = _stop_claim(node, held, started_at=held - ATTEMPT_BUDGET - timedelta(seconds=1))
    with pytest.raises(ClaimLost):
        await claim.store({"x": 1})
    async with async_session_factory() as db:
        row = (await db.execute(select(ComputeSession).where(ComputeSession.id == node.id))).scalar_one()
        assert not await WorkNodeService._still_claimed(db, row, claim)


@pytest.mark.asyncio
async def test_a_takeover_of_an_attempt_past_its_time_records_that_attempts_failure_first(session, comp_bio_user):
    from app.database import async_session_factory
    from app.models.audit_log import AuditLog
    from app.services.work_node_service import STOP_CLAIM_TTL, WorkNodeService
    from app.services.work_node_stop import ATTEMPT_BUDGET

    started = datetime.now(timezone.utc) - ATTEMPT_BUDGET - timedelta(minutes=2)
    node = await _row(
        session,
        comp_bio_user,
        status="stopping",
        claimed=datetime.now(timezone.utc) - STOP_CLAIM_TTL - timedelta(seconds=5),
        metadata={
            "stop": {"attempt": {"id": "old", "started_at": started.isoformat()}},
            "launch_journal": {"version": 2, "requests": [], "target": {"provider": "gce", "simulated": True}},
        },
    )
    with patch("app.services.work_node_service.get_work_node_adapter") as adapter:
        adapter.return_value.is_local = True  # nothing to save or delete: only the bookkeeping is under test
        async with async_session_factory() as db:
            await WorkNodeService.stop_work_node(db, node.id, comp_bio_user.id, org_id=comp_bio_user.organization_id)
    row = await _fresh(node.id)
    assert row.stop_attempts == 1
    async with async_session_factory() as db:
        actions = (
            await db.execute(
                select(AuditLog.action, AuditLog.details_json).where(
                    AuditLog.entity_type == "work_node", AuditLog.entity_id == node.id
                )
            )
        ).all()
    assert any(a == "stop_failed" and (d or {}).get("reason") == "attempt_expired" for a, d in actions)


@pytest.mark.asyncio
async def test_a_stop_displaced_mid_attempt_answers_409_with_the_committed_row(session, comp_bio_user):
    from app.database import async_session_factory
    from app.exceptions import ConflictError
    from app.services import work_node_stop
    from app.services.work_node_service import WorkNodeService

    node = await _row(session, comp_bio_user, status="running")

    async def displaced(*a, **kw):
        # Another worker takes the Stop over (a new claim generation) while this one runs.
        async with async_session_factory() as other:
            await other.execute(
                text("UPDATE compute_sessions SET stop_claimed_at = now() + interval '1 second' WHERE id = :id"),
                {"id": node.id},
            )
            await other.commit()
        raise work_node_stop.ClaimLost()

    with (
        patch("app.services.work_node_service.get_work_node_adapter"),
        patch.object(work_node_stop, "release", AsyncMock(side_effect=displaced)),
    ):
        async with async_session_factory() as db:
            with pytest.raises(ConflictError):
                await WorkNodeService.stop_work_node(
                    db, node.id, comp_bio_user.id, org_id=comp_bio_user.organization_id
                )


@pytest.mark.asyncio
async def test_background_stops_run_bounded_and_never_hold_up_the_report_round(session, comp_bio_user):
    import asyncio

    from app.services import work_node_service
    from app.services.work_node_service import WorkNodeService
    from app.tasks import jobs

    nodes = [await _row(session, comp_bio_user, status="stop_failed") for _ in range(3)]
    gate = asyncio.Event()
    two_started = asyncio.Event()
    started: list[int] = []

    async def slow_finish(db, node, **kw):
        started.append(node.id)
        if len(started) >= 2:
            two_started.set()
        await gate.wait()
        return False

    reported = AsyncMock()
    with (
        patch.object(work_node_service, "BACKGROUND_STOP_CONCURRENCY", 2),
        patch.object(WorkNodeService, "_finish_stop", side_effect=slow_finish),
        patch("app.services.work_node_reports.report_round", reported),
        patch("app.services.work_node_lifecycle.advance_launches", AsyncMock()),
    ):
        await asyncio.wait_for(jobs._work_node_heartbeat()(), 10)  # returns while the Stops still run
        reported.assert_awaited_once()
        await asyncio.wait_for(two_started.wait(), 10)  # a barrier, not a guess at scheduling time
        for _ in range(20):
            await asyncio.sleep(0)  # give a third (unbounded) start every chance to happen
        assert len(started) == 2  # bounded: the third waits for a later pass
        gate.set()
        await WorkNodeService.drain_background_stops()
    assert set(started) <= {n.id for n in nodes}


@pytest.mark.asyncio
async def test_an_expired_attempt_is_counted_once_and_a_background_stop_never_exceeds_the_bound(session, comp_bio_user):
    """Review round 3: starting from two failures, the expired attempt is the third; no fourth starts."""
    from app.database import async_session_factory
    from app.services import work_node_stop
    from app.services.work_node_service import STOP_CLAIM_TTL, WorkNodeService
    from app.services.work_node_stop import ATTEMPT_BUDGET

    started = datetime.now(timezone.utc) - ATTEMPT_BUDGET - timedelta(minutes=2)
    node = await _row(
        session,
        comp_bio_user,
        status="stopping",
        claimed=datetime.now(timezone.utc) - STOP_CLAIM_TTL - timedelta(seconds=5),
        metadata={"stop": {"attempt": {"id": "old", "started_at": started.isoformat()}}},
    )
    node.stop_attempts = 2
    await session.commit()
    release = AsyncMock()
    with (
        patch("app.services.work_node_service.get_work_node_adapter"),
        patch.object(work_node_stop, "release", release),
    ):
        await WorkNodeService._background_stop(node.id, node.organization_id, "stopping")
        async with async_session_factory() as db:
            row = (await db.execute(select(ComputeSession).where(ComputeSession.id == node.id))).scalar_one()
            await WorkNodeService._settle_expired_attempt(db, row, actor_user_id=comp_bio_user.id)  # repeated
    row = await _fresh(node.id)
    assert row.stop_attempts == 3
    assert row.status == "stop_failed"
    release.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_interrupted_manual_retry_with_time_left_is_resumed_even_after_three_failures(session, comp_bio_user):
    """Review round 4: the bound limits new background attempts, never the resumption of an unfinished one."""
    from app.services import work_node_stop
    from app.services.work_node_service import STOP_CLAIM_TTL, WorkNodeService

    started = datetime.now(timezone.utc) - timedelta(minutes=20)
    node = await _row(
        session,
        comp_bio_user,
        status="stopping",
        claimed=datetime.now(timezone.utc) - STOP_CLAIM_TTL - timedelta(seconds=5),
        metadata={"stop": {"attempt": {"id": "manual", "started_at": started.isoformat()}}},
    )
    node.stop_attempts = 3
    await session.commit()
    release = AsyncMock(return_value=work_node_stop.StopResult(work_node_stop.STOP_SAVE_FAILED))
    with (
        patch("app.services.work_node_service.get_work_node_adapter"),
        patch.object(work_node_stop, "release", release),
    ):
        await WorkNodeService._background_stop(node.id, node.organization_id, "stopping")
    release.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_displaced_worker_never_settles_an_expired_attempt(session, comp_bio_user):
    from app.database import async_session_factory
    from app.services.work_node_service import WorkNodeService
    from app.services.work_node_stop import ATTEMPT_BUDGET

    started = datetime.now(timezone.utc) - ATTEMPT_BUDGET - timedelta(minutes=2)
    node = await _row(
        session,
        comp_bio_user,
        status="stopping",
        claimed=datetime.now(timezone.utc),
        metadata={"stop": {"attempt": {"id": "old", "started_at": started.isoformat()}}},
    )
    async with async_session_factory() as db:
        row = (await db.execute(select(ComputeSession).where(ComputeSession.id == node.id))).scalar_one()
        stale = datetime.now(timezone.utc) - timedelta(minutes=1)  # the claim this worker held, since displaced
        await WorkNodeService._settle_expired_attempt(db, row, actor_user_id=comp_bio_user.id, held=stale)
    assert not (await _fresh(node.id)).stop_attempts


@pytest.mark.asyncio
async def test_checkpoints_are_paged_and_never_lost_to_a_later_operations_write(session, comp_bio_user):
    """Review round 4: a page of checks merges into the stored ones; the operation log is written alone."""
    held = datetime.now(timezone.utc)
    node = await _row(
        session, comp_bio_user, status="stopping", claimed=held, metadata={"stop": {"attempt": {"id": "a"}}}
    )
    claim = _stop_claim(node, held, started_at=held)
    await claim.store_part("checks", {"a.bin": {"ranges": [[0, 1, "x"]]}}, merge=True)
    await claim.store_part("operations", [{"id": "op-1", "kind": "dir"}])
    await claim.store_part("checks", {"b.bin": {"md5": "y"}}, merge=True)
    stop = (await _fresh(node.id)).provider_metadata["stop"]
    assert set(stop["checks"]) == {"a.bin", "b.bin"}
    assert stop["operations"] == [{"id": "op-1", "kind": "dir"}] and stop["attempt"] == {"id": "a"}


@pytest.mark.asyncio
async def test_an_expired_claim_cannot_write_a_part_either(session, comp_bio_user):
    from app.services.work_node_stop import ClaimLost

    held = datetime.now(timezone.utc) - timedelta(minutes=20)
    node = await _row(session, comp_bio_user, status="stopping", claimed=held)
    claim = _stop_claim(node, held, started_at=held)
    with pytest.raises(ClaimLost):
        await claim.store_part("checks", {"a": {}}, merge=True)


@pytest.mark.asyncio
async def test_an_attempt_that_outlasts_its_time_ends_cleanly_and_its_successor_counts_it(session, comp_bio_user):
    """Review round 5 (minute 50): no crash after the rollback; the expired attempt is counted exactly once later."""
    import asyncio

    from app.services import work_node_stop
    from app.services.work_node_service import STOP_CLAIM_TTL, WorkNodeService

    node = await _row(session, comp_bio_user, status="stop_failed")

    async def overrun(*a, **kw):
        await asyncio.sleep(1.2)  # past the (shortened) attempt time
        return work_node_stop.StopResult(work_node_stop.STOP_SAVE_FAILED)

    with (
        patch("app.services.work_node_service.get_work_node_adapter"),
        patch.object(work_node_stop, "ATTEMPT_BUDGET", timedelta(seconds=1)),
        patch.object(work_node_stop, "release", AsyncMock(side_effect=overrun)),
    ):
        await WorkNodeService._background_stop(node.id, node.organization_id, "stop_failed")  # never raises
        row = await _fresh(node.id)
        assert (row.status, row.stop_attempts) == ("stopping", 0)  # not recorded: the claim had expired
        from app.database import async_session_factory

        async with async_session_factory() as db:
            await db.execute(
                text("UPDATE compute_sessions SET stop_claimed_at = :t WHERE id = :id"),
                {"t": datetime.now(timezone.utc) - STOP_CLAIM_TTL - timedelta(seconds=5), "id": node.id},
            )
            await db.commit()
        await WorkNodeService._background_stop(node.id, node.organization_id, "stopping")
    # The successor counts the expired attempt exactly once (its own, overrunning too, is left for the next one).
    assert (await _fresh(node.id)).stop_attempts == 1


@pytest.mark.asyncio
async def test_range_pages_are_appended_with_their_attempt_and_reassembled(session, comp_bio_user):
    from app.services.work_node_stop import assembled_checks

    held = datetime.now(timezone.utc)
    node = await _row(
        session, comp_bio_user, status="stopping", claimed=held, metadata={"stop": {"attempt": {"id": "a1"}}}
    )
    claim = _stop_claim(node, held, started_at=held, attempt_id="a1")
    from app.services.work_node_stop import range_identity

    check = {"ident": "i", "size": 20, "uri": "s3://w/big.bin", "version": "v1", "ranges": []}
    await claim.store_part("checks", {"big.bin": check}, merge=True)
    await claim.append_ranges(
        "big.bin",
        [[0, 10, "0000000000000000000000000000000000000000000000000000000000000000"]],
        identity=range_identity(check),
    )
    await claim.append_ranges(
        "big.bin",
        [[10, 10, "1111111111111111111111111111111111111111111111111111111111111111"]],
        identity=range_identity(check),
    )
    await claim.append_ranges(
        "big.bin",
        [[20, 10, "ffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff"]],
        identity={**range_identity(check), "ident": "j"},
    )
    stop = (await _fresh(node.id)).provider_metadata["stop"]
    assert [p["attempt"] for p in stop["ranges"]["big.bin"]] == ["a1", "a1", "a1"]
    assert assembled_checks(stop)["big.bin"]["ranges"] == [
        [0, 10, "0000000000000000000000000000000000000000000000000000000000000000"],
        [10, 10, "1111111111111111111111111111111111111111111111111111111111111111"],
    ]


@pytest.mark.asyncio
async def test_a_resumed_stops_launch_settlement_never_outlasts_its_attempt(session, comp_bio_user):
    """Review round 7: settling an unbound launch during a resumed Stop is bounded by what remains of the
    attempt (less the time kept to record its outcome), not a fixed share of a fresh attempt."""
    import asyncio
    import time

    from app.database import async_session_factory
    from app.services.work_node_service import STOP_CLAIM_TTL, WorkNodeService
    from app.services.work_node_stop import ATTEMPT_BUDGET, FINAL_RECORD_RESERVE

    started = datetime.now(timezone.utc) - ATTEMPT_BUDGET + FINAL_RECORD_RESERVE + timedelta(seconds=2)
    node = await _row(
        session,
        comp_bio_user,
        status="stopping",
        claimed=datetime.now(timezone.utc) - STOP_CLAIM_TTL - timedelta(seconds=5),
        metadata={
            "stop": {"attempt": {"id": "old", "started_at": started.isoformat()}},
            "launch_journal": {"version": 2, "requests": [{"key": "r1", "state": "requested", "zone": "z"}]},
        },
    )
    await session.execute(
        text("UPDATE compute_sessions SET gce_instance_name = NULL, provider_instance_id = NULL WHERE id = :id"),
        {"id": node.id},
    )
    await session.commit()

    async def never(*a, **kw):
        await asyncio.sleep(60)

    with (
        patch("app.services.work_node_service.get_work_node_adapter") as adapter,
        patch("app.services.work_node_lifecycle.settle_unbound", side_effect=never),
    ):
        adapter.return_value.is_local = False
        began = time.monotonic()
        async with async_session_factory() as db:
            await WorkNodeService.stop_work_node(db, node.id, comp_bio_user.id, org_id=comp_bio_user.organization_id)
        assert time.monotonic() - began < 20
    row = await _fresh(node.id)
    assert row.status == "stop_failed"


def _proved(node):
    from app.platform.work_node_inventory import InstanceObservation, binding_of, release_proof

    return release_proof(
        binding_of(node), InstanceObservation(state="terminated", identity_matches=True), at="2026-12-23T00:00:00+00:00"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("saved", [True, False], ids=["committed_save", "removed_before_save"])
async def test_a_recorded_release_finishes_an_expired_exhausted_stop_after_a_restart(session, comp_bio_user, saved):
    """Round 8 item 8: with retries exhausted, an expired interrupted attempt and a valid recorded release,
    background recovery finishes the release (stopped, File work owed with the saved files or the recorded
    evidence gap, sync key cleared). It never counts another failure or asks the provider."""
    from app.services.work_node_service import MAX_BACKGROUND_STOP_ATTEMPTS, STOP_CLAIM_TTL, WorkNodeService
    from app.services.work_node_stop import ATTEMPT_BUDGET

    started = datetime.now(timezone.utc) - ATTEMPT_BUDGET - timedelta(minutes=2)
    node = await _row(
        session,
        comp_bio_user,
        status="stopping",
        claimed=datetime.now(timezone.utc) - STOP_CLAIM_TTL - timedelta(seconds=5),
    )
    stop = {"attempt": {"id": "old", "started_at": started.isoformat()}, "gone": _proved(node), "delete": "accepted"}
    if saved:
        stop["save"] = {
            "vm": node.provider_instance_id,
            "files": [
                {
                    "path": "r.csv",
                    "uri": "gs://w/sessions/x/outputs/r.csv",
                    "size": 3,
                    "version": "v1",
                    "md5": "a" * 32,
                    "method": "native_md5",
                    "ident": "1:2:3:4",
                }
            ],
        }
    else:
        stop["evidence_gap"] = "vm_removed_before_save"
    node.provider_metadata = {"stop": stop}
    node.stop_attempts = MAX_BACKGROUND_STOP_ATTEMPTS
    node.sync_private_key = "sync-private"
    await session.commit()
    with (
        patch("app.services.work_node_service.get_work_node_adapter") as adapter,
        patch.object(WorkNodeService, "bounded_file_work", AsyncMock()),
    ):
        adapter.return_value.is_local = False
        adapter.return_value.observe_instance = AsyncMock(side_effect=AssertionError("asked the provider"))
        await WorkNodeService._background_stop(node.id, node.organization_id, "stopping")
    row = await _fresh(node.id)
    assert (row.status, row.stop_attempts, row.sync_private_key) == ("stopped", MAX_BACKGROUND_STOP_ATTEMPTS, None)
    work = row.provider_metadata["file_work"]
    if saved:
        assert [f["path"] for f in work["files"]] == ["r.csv"] and work["evidence_gap"] is None
    else:
        assert work["files"] == [] and work["evidence_gap"] == "vm_removed_before_save"


@pytest.mark.asyncio
async def test_a_resumed_stops_partial_binding_settlement_never_outlasts_its_attempt(session, comp_bio_user):
    """Round 8 item 11: completing a name-only binding during a resumed Stop uses the same remaining-budget
    rule as every Stop-time settlement."""
    import asyncio
    import time

    from app.database import async_session_factory
    from app.services.work_node_service import STOP_CLAIM_TTL, WorkNodeService
    from app.services.work_node_stop import ATTEMPT_BUDGET, FINAL_RECORD_RESERVE

    started = datetime.now(timezone.utc) - ATTEMPT_BUDGET + FINAL_RECORD_RESERVE + timedelta(seconds=2)
    node = await _row(
        session,
        comp_bio_user,
        status="stopping",
        claimed=datetime.now(timezone.utc) - STOP_CLAIM_TTL - timedelta(seconds=5),
        metadata={
            "stop": {"attempt": {"id": "old", "started_at": started.isoformat()}},
            "launch_journal": {"version": 2, "requests": [{"key": "z", "state": "created", "zone": "z"}]},
        },
    )
    await session.execute(
        text("UPDATE compute_sessions SET provider_instance_id = NULL WHERE id = :id"), {"id": node.id}
    )
    await session.commit()

    async def slow(*a, **kw):
        await asyncio.sleep(4)
        return False

    with (
        patch("app.services.work_node_service.get_work_node_adapter") as adapter,
        patch("app.services.work_node_lifecycle.complete_partial_binding", side_effect=slow),
    ):
        adapter.return_value.is_local = False
        began = time.monotonic()
        async with async_session_factory() as db:
            await WorkNodeService.stop_work_node(db, node.id, comp_bio_user.id, org_id=comp_bio_user.organization_id)
        assert time.monotonic() - began < 3.5
    assert (await _fresh(node.id)).status == "stop_failed"


@pytest.mark.asyncio
async def test_a_stop_of_a_launch_with_an_unreadable_journal_ends_state_unknown(session, comp_bio_user):
    """Round 9 item 6: an unsupported journal version never strands a Stop in `stopping`: it ends
    stop_failed/state_unknown, the journal kept as it was."""
    from app.database import async_session_factory
    from app.services.work_node_service import WorkNodeService

    journal = {"version": 99, "requests": [{"key": "z", "state": "requested"}]}
    node = await _row(session, comp_bio_user, status="running", metadata={"launch_journal": journal})
    await session.execute(
        text("UPDATE compute_sessions SET gce_instance_name = NULL, provider_instance_id = NULL WHERE id = :id"),
        {"id": node.id},
    )
    await session.commit()
    with patch("app.services.work_node_service.get_work_node_adapter") as adapter:
        adapter.return_value.is_local = False
        async with async_session_factory() as db:
            await WorkNodeService.stop_work_node(db, node.id, comp_bio_user.id, org_id=comp_bio_user.organization_id)
    row = await _fresh(node.id)
    assert (row.status, row.stop_failure) == ("stop_failed", "state_unknown")
    assert row.provider_metadata["launch_journal"] == journal


@pytest.mark.asyncio
async def test_a_read_marker_lasts_as_long_as_the_read_it_covers(session, comp_bio_user):
    """Round 9 item 12: a Stop's settlement may take its whole budget; no other read of the launch starts while it is
    in flight. Its marker lasts exactly as long as the read itself, never a time it expires at."""
    import asyncio

    from sqlalchemy import select

    from app.database import async_session_factory
    from app.models.notebook_session import ComputeSession
    from app.platform.work_node_journal import read_journal
    from app.services import work_node_lifecycle

    node = await _row(
        session, comp_bio_user, status="starting", metadata={"launch_journal": {"version": 2, "requests": []}}
    )
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow(_read):
        started.set()
        await release.wait()
        return "settled", True

    async def fresh():
        async with async_session_factory() as db:
            return (await db.execute(select(ComputeSession).where(ComputeSession.id == node.id))).scalar_one()

    first_row = await fresh()
    first = asyncio.create_task(
        work_node_lifecycle._DurableRead.of_row(first_row, read_journal(first_row.provider_metadata)).run(slow)
    )
    await started.wait()
    second_row = await fresh()
    assert read_journal(second_row.provider_metadata).open_read  # the first read's marker, recorded before it read

    async def never(_read):
        raise AssertionError("a second read started while the first was in flight")

    second = await work_node_lifecycle._DurableRead.of_row(second_row, read_journal(second_row.provider_metadata)).run(
        never
    )
    assert second.superseded and second.value is None
    release.set()
    assert (await first).value == "settled"
    assert not read_journal((await fresh()).provider_metadata).open_read  # cleared when it finished


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["gce", "ec2"])
async def test_a_baseline_simulated_node_without_an_immutable_id_stops_in_local_mode(session, comp_bio_user, backend):
    """Round 9 item 13: simulated nodes from before this release recorded a name and no immutable ID or
    journal; Stop releases them as simulated, never attempting a cloud settlement first."""
    from app.adapters.work_nodes.ec2 import Ec2WorkNodeProvider
    from app.adapters.work_nodes.gce import GCEWorkNodeProvider
    from app.database import async_session_factory
    from app.services.work_node_service import WorkNodeService
    from app.settings_contract import ComputeMode
    from tests.support.mode_adapters import build_mode_adapter

    node = await _row(session, comp_bio_user, status="running")
    await session.execute(
        text(
            "UPDATE compute_sessions SET gce_instance_name = 'bioaf-worknode-local-ab12cd34', "
            "provider_instance_id = NULL, launch_attempt_id = NULL WHERE id = :id"
        ),
        {"id": node.id},
    )
    await session.commit()
    local = build_mode_adapter(GCEWorkNodeProvider if backend == "gce" else Ec2WorkNodeProvider, mode=ComputeMode.LOCAL)
    with patch("app.services.work_node_service.get_work_node_adapter", return_value=local):
        async with async_session_factory() as db:
            await WorkNodeService.stop_work_node(db, node.id, comp_bio_user.id, org_id=comp_bio_user.organization_id)
    row = await _fresh(node.id)
    assert (row.status, row.stop_failure) == ("stopped", None)
    assert row.provider_metadata["stop"]["gone"]["state"] == "simulated"


@pytest.mark.asyncio
@pytest.mark.parametrize("journal", ["not a document", {"version": 2, "requests": [], "discovery": {"rounds": "many"}}])
async def test_a_stop_of_a_bound_vm_with_an_unreadable_journal_keeps_it_and_its_credentials(
    session, comp_bio_user, journal
):
    """Round 10 item 3: never stranded in `stopping`: stop_failed/state_unknown, the sync key kept."""
    from app.database import async_session_factory
    from app.services.work_node_service import WorkNodeService

    node = await _row(session, comp_bio_user, status="running", metadata={"launch_journal": journal})
    node.sync_private_key = "sync-private"
    await session.commit()
    with patch("app.services.work_node_service.get_work_node_adapter") as adapter:
        adapter.return_value.is_local = False
        adapter.return_value.observe_instance = AsyncMock(side_effect=AssertionError("read the provider"))
        async with async_session_factory() as db:
            await WorkNodeService.stop_work_node(db, node.id, comp_bio_user.id, org_id=comp_bio_user.organization_id)
    row = await _fresh(node.id)
    assert (row.status, row.stop_failure) == ("stop_failed", "state_unknown")
    assert row.sync_private_key == "sync-private"


@pytest.mark.asyncio
async def test_a_vm_replaced_while_a_recorded_release_is_recovered_is_never_marked_stopped(session, comp_bio_user):
    """Round 10 item 2: recovery of an existing release proof is recorded only for the binding it began on;
    a replacement bound meanwhile is never marked stopped and keeps its sync credential."""
    from app.database import async_session_factory
    from app.services import work_node_stop
    from app.services.work_node_service import STOP_CLAIM_TTL, WorkNodeService

    node = await _row(
        session,
        comp_bio_user,
        status="stopping",
        claimed=datetime.now(timezone.utc) - STOP_CLAIM_TTL - timedelta(seconds=5),
    )
    node.provider_metadata = {"stop": {"gone": _proved(node)}}
    node.sync_private_key = "sync-private"
    await session.commit()

    async def rebind_now():
        async with async_session_factory() as db:
            await db.execute(
                text("UPDATE compute_sessions SET provider_instance_id = 'i-replacement' WHERE id = :id"),
                {"id": node.id},
            )
            await db.commit()

    real_begin = work_node_stop.begin_attempt

    async def begin_then_rebind(n, claim, *, resuming):
        attempt = await real_begin(n, claim, resuming=resuming)
        await rebind_now()  # the replacement is bound while this Stop recovers the old VM's release
        return attempt

    with (
        patch("app.services.work_node_service.get_work_node_adapter") as adapter,
        patch.object(work_node_stop, "begin_attempt", side_effect=begin_then_rebind),
        patch.object(WorkNodeService, "bounded_file_work", AsyncMock()),
    ):
        adapter.return_value.is_local = False
        await WorkNodeService._background_stop(node.id, node.organization_id, "stopping")
    row = await _fresh(node.id)
    assert row.status != "stopped" and row.sync_private_key == "sync-private"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "journal",
    [
        {"version": 99, "target": {"provider": "gce", "location": "p"}},
        {"version": 2, "requests": [], "target": {}},
        {"version": 2, "requests": [], "target": {"provider": "gce", "placements": 5}},
        {"version": 2, "requests": [], "target": {"provider": "gce", "deployment": "x"}},
        {"version": 2, "requests": [{"key": "a", "state": "created", "location": 7}]},
    ],
    ids=[
        "unsupported_version_with_target",
        "empty_target",
        "numeric_placements",
        "string_deployment",
        "numeric_request_location",
    ],
)
async def test_a_stop_with_any_malformed_launch_evidence_ends_recoverable_and_keeps_its_key(
    session, comp_bio_user, journal
):
    """Round 11 item 2: every unreadable shape reaches stop_failed/state_unknown with the sync key kept, never
    an exception that leaves the node `stopping`."""
    from app.database import async_session_factory
    from app.services.work_node_service import WorkNodeService

    node = await _row(session, comp_bio_user, status="running", metadata={"launch_journal": journal})
    node.sync_private_key = "sync-private"
    await session.commit()
    with patch("app.services.work_node_service.get_work_node_adapter") as adapter:
        adapter.return_value.is_local = False
        adapter.return_value.observe_instance = AsyncMock(side_effect=AssertionError("read the provider"))
        async with async_session_factory() as db:
            await WorkNodeService.stop_work_node(db, node.id, comp_bio_user.id, org_id=comp_bio_user.organization_id)
    row = await _fresh(node.id)
    assert (row.status, row.stop_failure) == ("stop_failed", "state_unknown")
    assert row.sync_private_key == "sync-private"


@pytest.mark.asyncio
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "journal",
    [
        {"version": 2, "requests": {}},
        {"version": 2, "requests": 0},
        {"version": 2, "requests": [], "target": {"provider": "gce", "image": {"id": ""}}},
        {"version": 2, "requests": [], "target": {"provider": "gce", "storage": {"working_bucket": 7}}},
        # Round 14 item 3: every writer records the request list (empty before the first send): a missing or
        # null list is missing evidence, never a launch that sent nothing.
        {"version": 2},
        {"version": 2, "requests": None},
        {"runner": {"process": "gone"}},
        {"runner": {"process": "gone"}, "requests": None},
    ],
    ids=[
        "requests_document",
        "requests_zero",
        "empty_image_id",
        "numeric_storage_bucket",
        "v2_requests_missing",
        "v2_requests_null",
        "v1_requests_missing",
        "v1_requests_null",
    ],
)
async def test_an_unbound_launch_with_unreadable_requests_is_never_stopped_as_launching_nothing(
    session, comp_bio_user, journal
):
    """Round 13 item 3: `requests: {}` (or any other wrong type) is unreadable evidence, never "no request was
    sent": the unbound launch's Stop ends recoverable, never `stopped`."""
    from app.database import async_session_factory
    from app.services.work_node_service import WorkNodeService

    node = await _row(session, comp_bio_user, status="starting", metadata={"launch_journal": journal})
    node.gce_instance_name = None
    node.gce_zone = None
    node.provider_instance_id = None
    node.sync_private_key = "sync-private"
    await session.commit()
    with patch("app.services.work_node_service.get_work_node_adapter") as adapter:
        adapter.return_value.is_local = False
        adapter.return_value.observe_instance = AsyncMock(side_effect=AssertionError("read the provider"))
        adapter.return_value.launch_facts = launch_facts_mock(side_effect=AssertionError("settled unreadable evidence"))
        async with async_session_factory() as db:
            await WorkNodeService.stop_work_node(db, node.id, comp_bio_user.id, org_id=comp_bio_user.organization_id)
    row = await _fresh(node.id)
    assert (row.status, row.stop_failure) == ("stop_failed", "state_unknown")
    assert row.sync_private_key == "sync-private"


@pytest.mark.asyncio
async def test_launch_evidence_made_unreadable_during_a_stops_save_ends_recoverable_with_its_key(
    session, comp_bio_user
):
    """Round 11 item 2: through stop_work_node: the journal becomes unreadable while the save runs. Nothing is
    deleted; the Stop ends stop_failed/state_unknown (never left `stopping`) and keeps the sync key."""
    from app.database import async_session_factory
    from app.services import work_node_stop
    from app.services.work_node_service import WorkNodeService
    from tests.support.work_node_clouds import adapter_double

    node = await _row(
        session, comp_bio_user, status="running", metadata={"launch_journal": {"version": 2, "requests": []}}
    )
    node.sync_private_key = "sync-private"
    node.host_public_key = "ssh-ed25519 AAAAhost"
    await session.commit()
    adapter = adapter_double()
    adapter.is_local = False

    async def corrupt_then_save(**kwargs):
        async with async_session_factory() as db:
            await db.execute(
                text(
                    "UPDATE compute_sessions SET provider_metadata = jsonb_set(provider_metadata, '{launch_journal,version}', '99') WHERE id = :id"
                ),
                {"id": node.id},
            )
            await db.commit()
        return work_node_stop.SaveResult(True)

    with (
        patch("app.services.work_node_service.get_work_node_adapter", return_value=adapter),
        patch.object(work_node_stop, "save_with_recovery", side_effect=corrupt_then_save),
    ):
        async with async_session_factory() as db:
            await WorkNodeService.stop_work_node(db, node.id, comp_bio_user.id, org_id=comp_bio_user.organization_id)
    row = await _fresh(node.id)
    assert (row.status, row.stop_failure) == ("stop_failed", "state_unknown")
    assert row.sync_private_key == "sync-private"
    assert not adapter.delete_instance.called
