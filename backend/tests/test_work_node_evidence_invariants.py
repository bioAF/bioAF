"""Launch evidence invariants (I1 to I7 in the launch evidence contract), checked over whole spaces of facts and
event sequences rather than single scenarios.

The first part enumerates every combination of the facts GCE settlement collects for one request and checks the
one decision against the invariants it must keep. The second runs bounded sequences of observations, operator
actions, history loss, restarts, Stops and key checks through the production callers on both clouds, checking
the invariants after every step.
"""

import itertools
from types import SimpleNamespace

import pytest

from app.platform.work_node_evidence import (
    DELETION_DELETED,
    DELETION_DELETING,
    DELETION_NONE,
    DELETION_UNKNOWN,
    REQUEST_MADE,
    REQUEST_PENDING,
    REQUEST_REFUSED,
    REQUEST_UNKNOWN,
    InstanceFact,
    LaunchFacts,
    Removal,
    identities,
    launch_verdict,
)
from app.platform.work_node_journal import LaunchRequest


def _journal(named, conflicting, removal):
    request = LaunchRequest(
        key="k",
        state="requested",
        zone="z",
        instance_id=named[0] if named else None,
        reported_ids=tuple(named) if len(named) > 1 else (),
        reason="conflicting_evidence" if conflicting else None,
    )
    return SimpleNamespace(requests=(request,), removal=removal)


_INSTANCE_SHAPES = {
    "none": (),
    "A_live_tied": (InstanceFact("A", "k", tied=True, visible=True, deletion=DELETION_NONE),),
    "A_live_untied": (InstanceFact("A", "k", tied=False, visible=True, deletion=DELETION_NONE),),
    "A_live_deleting": (InstanceFact("A", "k", tied=True, visible=True, deletion=DELETION_DELETING),),
    "A_live_unknown_deletion": (InstanceFact("A", "k", tied=True, visible=True, deletion=DELETION_UNKNOWN),),
    "A_deleted": (InstanceFact("A", "k", tied=True, visible=False, deletion=DELETION_DELETED),),
    "A_absent_undeleted": (InstanceFact("A", "k", tied=True, visible=False, deletion=DELETION_NONE),),
    "B_live_tied": (InstanceFact("B", "k", tied=True, visible=True, deletion=DELETION_NONE),),
    "A_deleted_B_live": (
        InstanceFact("A", "k", tied=True, visible=False, deletion=DELETION_DELETED),
        InstanceFact("B", "k", tied=True, visible=True, deletion=DELETION_NONE),
    ),
    "A_B_deleted": (
        InstanceFact("A", "k", tied=True, visible=False, deletion=DELETION_DELETED),
        InstanceFact("B", "k", tied=True, visible=False, deletion=DELETION_DELETED),
    ),
}
_REMOVALS = {
    "no_removal": None,
    "removal_A": Removal(ids=("A",), instance_name="vm", zone="z", proven_at="2026-12-25T00:00:00+00:00"),
}


def test_the_one_verdict_keeps_every_invariant_over_its_whole_fact_space():
    """``launch_verdict``, the only owner of launch decisions, over every combination of recorded identities,
    contradictions, recorded removal, release proof, provider facts and request states."""
    checked = 0
    for named, conflicting, removal, proof, shape, state, complete in itertools.product(
        [(), ("A",), ("A", "B")],
        [False, True],
        list(_REMOVALS),
        [None, ("A",), ("A", "B")],
        list(_INSTANCE_SHAPES),
        [REQUEST_MADE, REQUEST_REFUSED, REQUEST_PENDING, REQUEST_UNKNOWN],
        [True, False],
    ):
        journal = _journal(named, conflicting, _REMOVALS[removal])
        facts = LaunchFacts(instances=_INSTANCE_SHAPES[shape], requests={"k": state}, complete=complete)
        verdict = launch_verdict(journal, facts, proof_ids=proof)
        known = identities(journal) | facts.ids()
        label = (named, conflicting, removal, proof, shape, state, complete)
        visible = [i for i in facts.instances if i.visible]
        if verdict.state == "released":
            assert proof is not None and known and known <= set(proof), label  # I4
        elif verdict.state == "authorized":
            vm = verdict.vm
            assert vm is not None and known == {vm.id} and vm.tied and vm.visible, label  # I2
            assert vm.deletion == DELETION_NONE and visible == [vm] and complete, label
            assert journal.removal is None and not conflicting and state not in (REQUEST_PENDING, REQUEST_UNKNOWN), (
                label
            )
        elif verdict.state == "removed":
            deleted = {i.id for i in facts.instances if i.deletion == DELETION_DELETED and not i.visible}
            assert complete and known and known <= deleted and not visible, label  # I3
        elif verdict.state == "nothing_made":
            assert complete and not known and state == REQUEST_REFUSED and journal.removal is None, label
            assert not conflicting, label
        else:
            assert verdict.state == "unresolved", label
        checked += 1
    assert checked == 3 * 2 * 2 * 3 * len(_INSTANCE_SHAPES) * 4 * 2


# -- Sequences through the production callers ------------------------------------------------------------------

import asyncio  # noqa: E402
import contextlib  # noqa: E402
from datetime import datetime, timedelta, timezone  # noqa: E402
from unittest.mock import patch  # noqa: E402

from app import database  # noqa: E402
from app.platform.work_node_journal import read_journal  # noqa: E402
from app.services import work_node_lifecycle as lifecycle  # noqa: E402
from app.services import work_node_records as records  # noqa: E402
from tests import test_work_node_lifecycle as nodes  # noqa: E402
from tests.test_work_node_recovery_regressions import (  # noqa: E402
    initial_timeout,
    key_eligible,
    lost_cloud,
    stop_node,
    swap_candidate,
)

seed_environment = nodes.seed_environment
seed_platform_config = nodes.seed_platform_config
seed_project = nodes.seed_project
seed_session_credentials = nodes.seed_session_credentials

_GCE_EVENTS = (
    "heartbeat",
    "interrupt_write",
    "interrupt_read",
    "operator_delete",
    "restore",
    "rename",
    "lose_history",
    "stop",
)
_EC2_EVENTS = ("heartbeat", "interrupt_write", "interrupt_read", "operator_terminate", "stop")


class _Ledger:
    """The independent model: every immutable ID the simulated cloud returned to the adapter while a persisting
    lifecycle worker (heartbeat, Stop) was reading, whatever the application then did with it."""

    def __init__(self):
        self.ids: set[str] = set()
        self.recording = False
        # ``interrupt_read``: the next provider call after one that returned an ID is cancelled; by then the adapter
        # has processed that answer, so every ID returned before it must already be persisted (``snapshot``).
        self.interrupt = False
        self.returned_this_pass = False
        self.snapshot: set[str] | None = None
        self.deleted: set[str] = set()
        self.cancel_at: int | None = None  # cancel the n-th provider call of a pass (fault injection)
        self.calls = 0
        self.cancelled = False

    def saw(self, iid) -> None:
        if self.recording and iid and str(iid) != "0":
            self.ids.add(str(iid))
            self.returned_this_pass = True

    def saw_deleted(self, iid) -> None:
        """The cloud reported this VM deleted or being deleted to a persisting worker (deletion evidence, I1)."""
        if self.recording and iid and str(iid) != "0":
            self.deleted.add(str(iid))

    def call(self) -> None:
        if self.cancel_at is not None:
            self.calls += 1
            if self.calls == self.cancel_at:
                self.cancel_at = None
                self.cancelled = True
                raise asyncio.CancelledError  # fault injection at exactly this provider call
        if self.interrupt and self.returned_this_pass and self.snapshot is None:
            self.snapshot = set(self.ids)
            raise asyncio.CancelledError


def _watch_gce(fake, ledger: _Ledger) -> list:
    real_get, real_list = fake.get, fake.list

    def get(*a, **kw):
        ledger.call()
        result = real_get(*a, **kw)
        if kw.get("instance") or kw.get("operation"):
            ledger.saw(getattr(result, "id", None) or getattr(result, "target_id", None))
        return result

    def listed(*a, **kw):
        ledger.call()
        for row in real_list(*a, **kw):
            if getattr(row, "operation_type", "") == "insert":
                ledger.saw(getattr(row, "target_id", None))
            if getattr(row, "operation_type", "") == "delete":
                ledger.saw_deleted(getattr(row, "target_id", None))
            yield row

    return [patch.object(fake, "get", side_effect=get), patch.object(fake, "list", side_effect=listed)]


def _watch_ec2(fake, ledger: _Ledger) -> list:
    real_pager = fake.get_paginator

    def pager(*a, **kw):
        base = real_pager(*a, **kw)

        def pages(**request):
            ledger.call()
            for page in base.paginate(**request):
                for res in page.get("Reservations", []):
                    for inst in res.get("Instances", []):
                        _saw_ec2(ledger, inst)
                yield page
                ledger.call()  # the read of the next page

        return SimpleNamespace(paginate=pages)

    real_describe = fake.describe_instances

    def describe(*a, **kw):
        ledger.call()
        response = real_describe(*a, **kw)
        for res in response.get("Reservations", []):
            for inst in res.get("Instances", []):
                _saw_ec2(ledger, inst)
        return response

    return [
        patch.object(fake, "get_paginator", side_effect=pager),
        patch.object(fake, "describe_instances", side_effect=describe),
    ]


def _saw_ec2(ledger: "_Ledger", inst: dict) -> None:
    ledger.saw(inst.get("InstanceId"))
    if (inst.get("State") or {}).get("Name") in ("terminated", "shutting-down"):
        ledger.saw_deleted(inst.get("InstanceId"))


def _named(row) -> set[str]:
    return set(identities(read_journal(row.provider_metadata)))  # an unreadable journal fails the sequence outright


def _live_ids(cloud, fake) -> set[str]:
    if cloud == "aws":
        return {iid for iid, inst in fake.instances.items() if inst["State"]["Name"] != "terminated"}
    return {str(vm.id) for vm in fake.instances.values()}


def _watch_contact(contacted: list, ledger: "_Ledger"):
    """Every time contact authorizes the VM's address (the SSH report, save and pre-delete checks), the launch's evidence
    as committed at that moment: no read open on it, and no VM the cloud reported but the contacted one still live."""
    from app.services import work_node_contact

    real = work_node_contact.contact

    async def contact(adapter, binding, *a, **kw):
        result = await real(adapter, binding, *a, **kw)
        if result.address:
            row = await nodes._fresh(int(binding["session_id"]))
            journal = read_journal(row.provider_metadata)
            vm = str(binding.get("provider_instance_id"))
            contacted.append((vm, bool(journal.open_read), vm in ledger.deleted))
        return result

    return patch.object(work_node_contact, "contact", side_effect=contact)


async def _check(ctx, step: str, *, interrupted: bool) -> None:
    for vm, opened, deleted in ctx.get("contacted", ()):
        assert not opened, (step, vm)  # never contacted while a read on the launch is open
        assert not deleted, (step, vm)  # never contacted over deletion evidence the cloud had already reported
    ctx.get("contacted", []).clear()
    row = await nodes._fresh(ctx["node_id"])
    named = _named(row)
    journal = read_journal(row.provider_metadata)
    # I1, against the independent ledger: every ID the cloud reported to a persisting worker is in the launch's
    # evidence once a step completes (an interrupted step's evidence must be there by the next completed one).
    # Against the database alone (no worker memory counts): unless the read left its open marker behind, which itself
    # keeps the launch unresolved, every ID the cloud reported is persisted.
    if not interrupted and not journal.open_read:
        assert ctx["ledger"].ids <= named, (step, ctx["ledger"].ids - named)
    if journal.open_read:
        assert not row.access_url or ctx.get("published") is not None, step  # nothing new is authorized over it
    elif ctx["ledger"].snapshot is not None:
        # Interrupted at the provider call after one that returned an ID: that ID was persisted before the call.
        assert ctx["ledger"].snapshot <= named, (step, ctx["ledger"].snapshot - named)
    assert ctx["seen"] <= named, (step, ctx["seen"], named)  # monotonic
    ctx["seen"] |= named
    # Safety is judged against the independent ledger (every ID the cloud returned to a persisting worker), never
    # against what the application managed to persist: losing evidence must not also remove a VM from this check.
    cloud_live = _live_ids(ctx["cloud"], ctx["fake"])
    live = cloud_live & ctx["ledger"].ids
    if journal.removal is not None:
        assert not row.provider_instance_id and not row.access_url, step  # I3
    if row.access_url and ctx.get("published") is None:
        # I2 at the moment access is published: exactly one identity, live, no removal, and no other VM the cloud
        # ever reported for this launch still live (an operator deleting the VM later does not retract what was
        # valid then).
        ctx["published"] = step
        bound = str(row.provider_instance_id or "")
        assert len(named) == 1 and journal.removal is None and named <= cloud_live, step
        assert live <= {bound}, (step, live, bound)
        assert bound not in ctx["ledger"].deleted, (step, bound)  # never published over reported deletion evidence
        assert not journal.open_read, step  # never published while a read on the launch is open
    bioaf_deletes = len(nodes._vm_deletes(ctx["cloud"], ctx["fake"])) - ctx["operator_deletes"]
    if not interrupted and not journal.open_read and not bioaf_deletes:
        # Deletion evidence against the ledger: every deletion the cloud reported to a persisting worker is in the
        # launch's evidence once a step completes (a removal record counts), unless a read is still open.
        kept = set(journal.deletions) | set(journal.removal.ids if journal.removal is not None else ())
        assert ctx["ledger"].deleted <= kept, (step, ctx["ledger"].deleted - kept)
    if bioaf_deletes:
        assert row.provider_instance_id or row.status == "stopped", step
    if row.sync_private_key is None and ctx["released"] is None:
        ctx["released"] = step
        assert not live, (step, live)  # I4 at the moment of release
        assert not journal.open_read, step  # never released while a read on the launch is open
    ctx["ledger"].recording = False
    try:
        if await key_eligible(ctx["adapter"], ctx["user"]):
            assert not live, (step, live)  # I4 at every step
    finally:
        ctx["ledger"].recording = True


_EVIDENCE_WRITE = "_evidence_change"  # guarded (with ``expected``) or the independent fallback (without)


async def _heartbeat(
    ctx,
    *,
    interrupt: bool,
    interrupt_read: bool = False,
    fail_write: bool = False,
    fail_both: bool = False,
    concurrent: bool = False,
    fault: str | None = None,
    action: str = "advance",
) -> bool:
    """One heartbeat pass with real readiness; ``interrupt`` cancels it right after its first journal write commits
    (a persistence boundary); ``fail_write`` fails one guarded evidence write; ``fail_both`` fails every evidence
    write, guarded and independent, for the whole pass (the database unavailable mid-read); ``concurrent`` has
    another worker persist the same evidence just before this worker's first guarded evidence write (a concurrent
    update its guard must notice). Returns whether it was interrupted or lost evidence."""
    ctx["clock"][0] += timedelta(seconds=65)
    fail_both = fail_both or fault == "both_fail"
    concurrent = concurrent or fault == "concurrent"
    real = records.update_journal
    hit = []

    real_marker = records.set_open_read

    async def marker(*a, **kw):
        # Faults at the read marker's own writes: opening (failing before it is written, or cancelled right after it
        # committed) and clearing (every attempt failing, or every guarded attempt finding its guard gone).
        opening = kw.get("token") is not None
        if fault == "open_raise" and opening and not hit:
            hit.append(True)
            raise RuntimeError("marker write unavailable")
        if fault == "open_cancel" and opening and not hit:
            hit.append(True)
            await real_marker(*a, **kw)
            raise asyncio.CancelledError
        if fault == "close_raise" and not opening:
            hit.append(True)
            raise RuntimeError("marker write unavailable")
        if fault == "close_miss" and not opening and kw.get("expected") is not None:
            hit.append(True)
            return None
        return await real_marker(*a, **kw)

    async def write_then_cancel(*a, **kw):
        name = kw["change"].__qualname__
        if fault == "write_cancel" and not hit and _EVIDENCE_WRITE in name and kw.get("expected") is not None:
            hit.append(True)
            raise asyncio.CancelledError  # the read's own evidence write cancelled before it commits
        if fail_write and not hit and _EVIDENCE_WRITE in name and kw.get("expected") is not None:
            hit.append(True)
            raise RuntimeError("one evidence write unavailable")
        if fail_both and _EVIDENCE_WRITE in name:
            hit.append(True)
            raise RuntimeError("evidence writes unavailable")
        if concurrent and not hit and kw.get("expected") is not None and _EVIDENCE_WRITE in name:
            hit.append(True)
            await real(*a, **{**kw, "expected": None})  # another worker, first
        result = await real(*a, **kw)
        if interrupt and not hit:
            hit.append(True)
            raise asyncio.CancelledError
        return result

    ledger = ctx["ledger"]
    ledger.interrupt, ledger.returned_this_pass, ledger.snapshot = interrupt_read, False, None
    ledger.calls, ledger.cancelled = 0, False
    ledger.cancel_at = int(fault.rsplit("_", 1)[1]) if fault and fault.startswith("call_cancel_") else None
    with (
        patch.object(lifecycle, "_now", return_value=ctx["clock"][0]),
        patch.object(records, "update_journal", side_effect=write_then_cancel),
        patch.object(records, "set_open_read", side_effect=marker),
    ):
        try:
            if action == "stop":
                # The same faults inside a Stop: its observations, deletion and confirmation reads.
                await stop_node(ctx["session"], ctx["user"], ctx["node_id"])
            else:
                await lifecycle.advance_launches(ctx["adapter"], database.async_session_factory)
        except asyncio.CancelledError:
            pass
        finally:
            ledger.interrupt = False
        for task in await nodes._readiness_tasks():
            with contextlib.suppress(Exception, asyncio.CancelledError):
                await asyncio.wait_for(task, 10)
    ledger.cancel_at = None
    return bool(hit) or ledger.snapshot is not None or ledger.cancelled


async def _expire_stop_claim(ctx) -> None:
    from sqlalchemy import text

    from app.services.work_node_service import STOP_CLAIM_TTL

    async with database.async_session_factory() as db:
        await db.execute(
            text(
                "UPDATE compute_sessions SET stop_claimed_at = stop_claimed_at - make_interval(secs => :secs) "
                "WHERE id = :id AND stop_claimed_at IS NOT NULL"
            ),
            {"secs": int(STOP_CLAIM_TTL.total_seconds()) + 60, "id": ctx["node_id"]},
        )
        await db.commit()


async def _run(ctx, sequence, actions) -> None:
    await _check(ctx, "launch", interrupted=False)
    for step in sequence:
        interrupted = False
        if step in ("heartbeat", "interrupt_write", "interrupt_read", "write_fails", "both_fail", "concurrent"):
            interrupted = await _heartbeat(
                ctx,
                interrupt=step == "interrupt_write",
                interrupt_read=step == "interrupt_read",
                fail_write=step == "write_fails",
                fail_both=step == "both_fail",
                concurrent=step == "concurrent",
            )
        elif step.startswith("fault:"):
            interrupted = await _heartbeat(ctx, interrupt=False, fault=step.split(":", 1)[1])
        elif step.startswith("stopfault:"):
            interrupted = await _heartbeat(ctx, interrupt=False, fault=step.split(":", 1)[1], action="stop")
            await _expire_stop_claim(ctx)  # a Stop cut short is a dead worker: its claim lapses before the next one
        elif step == "stop":
            await stop_node(ctx["session"], ctx["user"], ctx["node_id"])
        else:
            actions(step)
        await _check(ctx, step, interrupted=interrupted)


@pytest.mark.asyncio
@pytest.mark.parametrize("sequence", list(itertools.product(_GCE_EVENTS, repeat=3)), ids="-".join)
async def test_gce_launch_evidence_invariants_hold_after_every_step(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, sequence
):
    """A launch whose reply named VM 4242 before its wait timed out, then any three of: a heartbeat pass with real
    readiness, a heartbeat interrupted right after a journal write, an operator deleting the VM, that VM shown
    again, a rename, the provider's operation history disappearing, a Stop."""
    fake = nodes.FakeGce()
    ledger = _Ledger()
    async with nodes._cloud(session, "gcp", fake) as adapter, contextlib.AsyncExitStack() as stack:
        stack.enter_context(patch.object(lifecycle, "runner_may_still_run", return_value=False))
        with initial_timeout(fake, 4242), patch.object(lifecycle, "start_readiness"):
            node_id = await nodes._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        ledger.ids.add("4242")  # the reply named it to the launcher
        for p in _watch_gce(fake, ledger):
            stack.enter_context(p)
        ledger.recording = True
        nodes._boot("gcp", fake)
        ((zone, name),) = fake.instances
        original = fake.instances[(zone, name)]
        ctx = {
            "cloud": "gcp",
            "fake": fake,
            "adapter": adapter,
            "user": comp_bio_user,
            "session": session,
            "node_id": node_id,
            "ledger": ledger,
            "seen": set(),
            "released": None,
            "operator_deletes": 0,
            "clock": [datetime.now(timezone.utc)],
            "removed_by_operator": False,
        }

        def actions(step):
            if step == "operator_delete" and fake.instances:
                ((z, n),) = fake.instances
                fake.caller = "operator@example.invalid"
                fake.delete(project=fake.project, zone=z, instance=n)
                ctx["operator_deletes"] += 1
                ctx["removed_by_operator"] = True
            elif step == "restore" and not fake.instances and ctx["removed_by_operator"]:
                fake.instances[(zone, name)] = original  # shown again after an operator's removal
            elif step == "rename" and fake.instances:
                ((z, n),) = fake.instances
                vm = fake.instances.pop((z, n))
                vm.name = n + "-renamed"
                fake.instances[(z, vm.name)] = vm
            elif step == "lose_history":
                fake.operations.clear()

        await _run(ctx, sequence, actions)


@pytest.mark.asyncio
@pytest.mark.parametrize("sequence", list(itertools.product(_EC2_EVENTS, repeat=3)), ids="-".join)
async def test_ec2_launch_evidence_invariants_hold_after_every_step(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, sequence
):
    """A launch whose RunInstances reply was lost, then any three of: a heartbeat pass with real readiness, one
    interrupted right after a journal write, an operator terminating the instance, a Stop."""
    from botocore.exceptions import ReadTimeoutError

    fake = nodes.FakeEc2(run_behaviors=[("lost", ReadTimeoutError(endpoint_url="https://ec2"))])
    ledger = _Ledger()
    async with nodes._cloud(session, "aws", fake) as adapter, contextlib.AsyncExitStack() as stack:
        stack.enter_context(patch.object(lifecycle, "runner_may_still_run", return_value=False))
        with patch.object(lifecycle, "start_readiness"):
            node_id = await nodes._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        for p in _watch_ec2(fake, ledger):
            stack.enter_context(p)
        ledger.recording = True
        nodes._boot("aws", fake)
        ctx = {
            "cloud": "aws",
            "fake": fake,
            "adapter": adapter,
            "user": comp_bio_user,
            "session": session,
            "node_id": node_id,
            "ledger": ledger,
            "seen": set(),
            "released": None,
            "operator_deletes": 0,
            "clock": [datetime.now(timezone.utc)],
        }

        def actions(step):
            if step == "operator_terminate":
                live = _live_ids("aws", fake)
                if live:
                    fake.terminate_instances(InstanceIds=sorted(live))
                    ctx["operator_deletes"] += 1

        await _run(ctx, sequence, actions)


_HANDOFF_EVENTS = ("heartbeat", "write_fails", "both_fail", "concurrent", "second", "swap", "hide", "stop")


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize("sequence", list(itertools.product(_HANDOFF_EVENTS, repeat=3)), ids="-".join)
async def test_handoffs_across_attempts_keep_the_invariants(
    session,
    comp_bio_user,
    seed_environment,
    seed_project,
    seed_session_credentials,
    seed_platform_config,
    cloud,
    sequence,
):
    """A launch whose reply was lost entirely, then any three of: a heartbeat pass, one whose evidence write fails
    once, one whose every evidence write fails, one racing another worker's write of the same evidence, a second
    VM made for the same request alongside the first, the cloud swapping in a different VM for the same
    request, every VM disappearing from later reads while still live, a Stop. Evidence a failed or interrupted
    attempt saw is never lost to the next one, and nothing is authorized or released while any VM the cloud reported
    is live."""
    await _handoff(session, comp_bio_user, seed_environment, seed_project, cloud, sequence)


async def _handoff(session, comp_bio_user, seed_environment, seed_project, cloud, sequence) -> None:
    """A launch whose reply was lost entirely, then ``sequence`` (handoff events, faults included), checked after
    every step."""
    from app.services import runner_identity
    from app.services import work_node_service as service

    fake = lost_cloud(cloud)
    ledger = _Ledger()
    # The process identity every marker records: a restart (``restart`` below) starts the container again.
    me = {"container_id": "first", "container_start": "start-1", "pid": 674}
    async with nodes._cloud(session, cloud, fake) as adapter, contextlib.AsyncExitStack() as stack:
        stack.enter_context(patch.object(lifecycle, "runner_may_still_run", return_value=False))
        stack.enter_context(patch.object(runner_identity, "current_runner", side_effect=lambda: dict(me)))
        stack.enter_context(patch.object(runner_identity, "pid_alive", return_value=True))
        with patch.object(lifecycle, "start_readiness"):
            node_id = await nodes._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        for p in _watch_ec2(fake, ledger) if cloud == "aws" else _watch_gce(fake, ledger):
            stack.enter_context(p)
        contacted: list[tuple[str, bool, bool]] = []
        stack.enter_context(_watch_contact(contacted, ledger))
        ledger.recording = True
        nodes._boot(cloud, fake)
        ((key, vm),) = fake.instances.items()
        ctx = {
            "cloud": cloud,
            "fake": fake,
            "adapter": adapter,
            "user": comp_bio_user,
            "session": session,
            "node_id": node_id,
            "ledger": ledger,
            "seen": set(),
            "released": None,
            "operator_deletes": 0,
            "clock": [datetime.now(timezone.utc)],
            "swapped": False,
            "contacted": contacted,
        }

        def actions(step):
            if step == "swap" and not ctx["swapped"]:
                ctx["swapped"] = True
                if cloud == "gcp" and not fake.operations:
                    vm.id = 9999  # its history already gone: the cloud reports the new identity nowhere else
                else:
                    swap_candidate(fake, cloud, key, vm)
            elif step == "second" and not ctx.get("second"):
                # Another VM made for the same request, alongside the first: one read reports both.
                import copy

                ctx["second"] = True
                if cloud == "aws":
                    other = "i-00000000000000777"
                    fake.instances[other] = {**copy.deepcopy(vm), "InstanceId": other}
                else:
                    twin = copy.deepcopy(vm)
                    twin.id = 7777
                    twin.name = key[1] + "-second"
                    fake.instances[(key[0], twin.name)] = twin
                    if fake.operations:
                        fake.operations.append({**fake.operations[0], "op_name": "second-insert", "target_id": 7777})
            elif step == "hide_first":
                # Only the first VM disappears from discovery (still live, still readable by its own ID); a second
                # one, if any, stays visible.
                if cloud == "aws":
                    fake.hidden.add(str(key))
                else:
                    fake.operations[:] = [op for op in fake.operations if op.get("target_id") != vm.id]
                    for (z, n), inst in list(fake.instances.items()):
                        if inst is vm:
                            fake.instances.pop((z, n))
                            vm.name = n + "-hidden"
                            fake.instances[(z, vm.name)] = vm
            elif step == "restart":
                # The backend restarts: a new process in a restarted container, with no memory of the reads the old
                # one ran or owed (only the database remains).
                me["container_start"] = f"start-{int(me['container_start'].rsplit('-', 1)[1]) + 1}"
                stack.enter_context(patch.object(service, "_PROCESS_TOKEN", f"process-{me['container_start']}"))
                stack.enter_context(patch.object(lifecycle, "_HELD_READS", set()))
                stack.enter_context(patch.object(lifecycle, "_HELD_READS", set()))
            elif step == "hide":
                # Every VM the cloud shows stays live but disappears from later reads (EC2: not listed; GCE: renamed
                # with its operation history gone), so only what was persisted can still name it.
                if cloud == "aws":
                    fake.hidden.update(_live_ids("aws", fake))
                else:
                    for (z, n), inst in list(fake.instances.items()):
                        fake.instances.pop((z, n))
                        inst.name = n + "-hidden"
                        fake.instances[(z, inst.name)] = inst
                    fake.operations.clear()

        await _run(ctx, sequence, actions)


_FAULTS = (
    "open_raise",
    "open_cancel",
    "close_raise",
    "close_miss",
    "write_cancel",
    "both_fail",
    "concurrent",
    "call_cancel_1",
    "call_cancel_2",
    "call_cancel_3",
)


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize("fault", _FAULTS)
@pytest.mark.parametrize(
    "shape",
    [
        ("second", "{fault}", "hide", "heartbeat", "stop"),
        ("{fault}", "heartbeat", "stop"),
        ("heartbeat", "{fault}", "stop"),
        ("heartbeat", "{stopfault}", "stop"),
        ("second", "heartbeat", "{stopfault}", "hide", "stop"),
        ("second", "{fault}", "restart", "hide", "heartbeat", "stop"),
        ("heartbeat", "{stopfault}", "restart", "stop"),
        ("second", "{fault}", "restart", "hide_first", "heartbeat", "stop"),
        ("second", "{fault}", "restart", "hide_first", "{fault}", "heartbeat", "stop"),
    ],
    ids=[
        "second_then_hidden",
        "first_pass",
        "bound_pass",
        "stop_pass",
        "second_stop_pass",
        "restart",
        "stop_restart",
        "restart_first_hidden",
        "faulted_takeover",
    ],
)
async def test_a_fault_at_every_boundary_keeps_the_invariants(
    session,
    comp_bio_user,
    seed_environment,
    seed_project,
    seed_session_credentials,
    seed_platform_config,
    cloud,
    fault,
    shape,
):
    """Fault injection at every persistence and provider boundary of a pass: the read marker's opening (failed, or
    cancelled once committed) and clearing (failed, or its guard gone), the read's own evidence write cancelled,
    every evidence write failing, another worker's write racing it, and a cancellation at each of the first three
    provider calls. Checked against the ledger (identities and deletion evidence) after every step."""
    step = fault if fault in ("both_fail", "concurrent") else f"fault:{fault}"
    stop_step = f"stopfault:{fault}"
    sequence = tuple(step if s == "{fault}" else stop_step if s == "{stopfault}" else s for s in shape)
    await _handoff(session, comp_bio_user, seed_environment, seed_project, cloud, sequence)
