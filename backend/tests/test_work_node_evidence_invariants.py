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

from app.adapters.work_nodes.gce import (
    _UNKNOWN,
    OperationEvidence,
    _InsertFact,
    _request_decision,
    _RequestFacts,
)

_VMS = {"none": None, "unknown": _UNKNOWN, "A": SimpleNamespace(id="A"), "B": SimpleNamespace(id="B")}
_INSERTS = {
    "no_insert": (),
    "succeeded_A": (_InsertFact("op", OperationEvidence("succeeded", target_id="A")),),
    "succeeded_B": (_InsertFact("op", OperationEvidence("succeeded", target_id="B")),),
    "failed_no_id": (_InsertFact("op", OperationEvidence("failed", frozenset({"QUOTA"}))),),
    "failed_A": (_InsertFact("op", OperationEvidence("failed", target_id="A")),),
    "pending_A": (_InsertFact("op", OperationEvidence("pending", target_id="A")),),
    "inconclusive": (_InsertFact("op", OperationEvidence("inconclusive")),),
}


def _spaces():
    return itertools.product(
        [(), ("A",), ("A", "B")],  # named
        list(_VMS),
        list(_INSERTS),
        [True, False],  # own
        [True, False],  # inserts readable
        [False, True],  # undated
        [frozenset(), frozenset({"A"}), frozenset({"A", "B"})],  # deleted
        [frozenset(), frozenset({"A"})],  # deleting
        [True, False],  # deletes readable
        [False, True],  # conflicting
    )


def test_the_gce_decision_keeps_every_invariant_over_its_whole_fact_space():
    checked = 0
    for named, vm, inserts, own, readable, undated, deleted, deleting, deletes_readable, conflicting in _spaces():
        facts = _RequestFacts(
            key="k",
            zone="z",
            named=named,
            conflicting=conflicting or len(named) > 1,
            own=own,
            vm=_VMS[vm],
            inserts=_INSERTS[inserts],
            inserts_readable=readable,
            undated=undated,
            deleted=deleted,
            deleting=deleting,
            deletes_readable=deletes_readable,
        )
        decision = _request_decision(facts, "bioaf-worknode-1")
        ids = set(named) | {f.evidence.target_id for f in facts.inserts if f.evidence.target_id}
        finished = all(f.evidence.state in ("succeeded", "failed") for f in facts.inserts)
        complete = readable and not undated and finished and facts.vm is not _UNKNOWN
        label = (named, vm, inserts, own, readable, undated, set(deleted), set(deleting), deletes_readable, conflicting)
        if decision[0] == "created":
            # I2: exactly one ID, the visible VM, a successful insert naming it, no deletion activity anywhere.
            vm_id = facts.vm.id
            assert complete and ids == {vm_id} and not facts.conflicting, label
            assert deletes_readable and not (deleted | deleting) & ids, label
            assert any(f.evidence.state == "succeeded" and f.evidence.target_id == vm_id for f in facts.inserts), label
        elif decision[0] == "removed":
            # I3/I4: no VM under the name, every named ID with its own proven delete, nothing still deleting.
            assert complete and facts.vm is None and ids and ids <= deleted, label
            assert deletes_readable and not deleting, label
        elif decision[0] == "none":
            # Nothing made: no ID anywhere, this request's own inserts all failed.
            assert complete and facts.vm is None and not ids and own and facts.inserts, label
            assert all(f.evidence.state == "failed" for f in facts.inserts) and not facts.conflicting, label
        else:
            assert decision == ("unknown",), label
        checked += 1
    assert checked == 3 * 4 * 7 * 2 * 2 * 2 * 3 * 2 * 2 * 2


# -- Sequences through the production callers ------------------------------------------------------------------

import contextlib  # noqa: E402
from datetime import datetime, timedelta, timezone  # noqa: E402
from unittest.mock import patch  # noqa: E402

from app import database  # noqa: E402
from app.platform.work_node_journal import read_journal  # noqa: E402
from app.services import work_node_lifecycle as lifecycle  # noqa: E402
from tests import test_work_node_lifecycle as nodes  # noqa: E402
from tests.test_work_node_recovery_regressions import initial_timeout, key_eligible, stop_node  # noqa: E402

seed_environment = nodes.seed_environment
seed_platform_config = nodes.seed_platform_config
seed_project = nodes.seed_project
seed_session_credentials = nodes.seed_session_credentials

_GCE_EVENTS = ("heartbeat", "operator_delete", "restore", "rename", "lose_history", "stop")
_EC2_EVENTS = ("heartbeat", "operator_terminate", "stop")


def _named(row) -> set[str]:
    journal = read_journal(row.provider_metadata)  # an unreadable journal fails the sequence outright
    ids = {i for r in journal.requests for i in r.named_ids}
    return ids | set((journal.removal or {}).get("ids") or ())


def _live_ids(cloud, fake) -> set[str]:
    if cloud == "aws":
        return {iid for iid, inst in fake.instances.items() if inst["State"]["Name"] != "terminated"}
    return {str(vm.id) for vm in fake.instances.values()}


async def _check(cloud, fake, adapter, user, node_id, seen: set[str], operator_deletes: int, step: str, released: dict):
    row = await nodes._fresh(node_id)
    named = _named(row)
    journal = read_journal(row.provider_metadata)
    # I1: the launch's evidence never shrinks.
    assert seen <= named, (step, seen, named)
    seen |= named
    live = _live_ids(cloud, fake) & named
    # I3: a recorded removal never coexists with a binding or published access.
    if journal.removal is not None:
        assert not row.provider_instance_id and not row.access_url, step
    # I2: access is published only for exactly one named VM, never over a removal.
    if row.access_url:
        assert len(named) == 1 and journal.removal is None, (step, named)
    # I2/I3: bioAF deletes only a bound VM, never after a removal.
    bioaf_deletes = len(nodes._vm_deletes(cloud, fake)) - operator_deletes
    if bioaf_deletes:
        assert row.provider_instance_id or row.status == "stopped", step
    # I4: credentials are released only when no named VM is live (judged at the step that releases the sync key: a
    # VM shown again after its proven delete and a finished release contradicts a proof that was valid then), and
    # the login key may change only while no named VM is live, at every step.
    if row.sync_private_key is None and released.get("step") is None:
        released["step"] = step
        assert not live, (step, live)
    if await key_eligible(adapter, user):
        assert not live, (step, live)


def _sequences(events, length=3):
    return [seq for seq in itertools.product(events, repeat=length)]


@pytest.mark.asyncio
@pytest.mark.parametrize("sequence", _sequences(_GCE_EVENTS), ids="-".join)
async def test_gce_launch_evidence_invariants_hold_after_every_step(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, sequence
):
    """A launch whose reply named VM 4242 before its wait timed out, then any three of: a heartbeat pass, an
    operator deleting the VM, the VM appearing again, a rename, the provider's operation history disappearing, a
    Stop. The invariants hold after every step."""
    fake = nodes.FakeGce()
    clock = [datetime.now(timezone.utc)]
    async with nodes._cloud(session, "gcp", fake) as adapter, contextlib.AsyncExitStack() as stack:
        stack.enter_context(patch.object(lifecycle, "start_readiness"))
        stack.enter_context(patch.object(lifecycle, "runner_may_still_run", return_value=False))
        with initial_timeout(fake, 4242):
            node_id = await nodes._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        nodes._boot("gcp", fake)
        ((zone, name),) = fake.instances
        original = fake.instances[(zone, name)]
        removed_by_operator = False
        seen: set[str] = set()
        released: dict = {}
        operator_deletes = 0
        await _check("gcp", fake, adapter, comp_bio_user, node_id, seen, operator_deletes, "launch", released)
        for step in sequence:
            if step == "heartbeat":
                clock[0] += timedelta(seconds=65)
                with patch.object(lifecycle, "_now", return_value=clock[0]):
                    await lifecycle.advance_launches(adapter, database.async_session_factory)
            elif step == "operator_delete" and fake.instances:
                ((z, n),) = fake.instances
                fake.caller = "operator@example.invalid"
                fake.delete(project=fake.project, zone=z, instance=n)
                operator_deletes += 1
                removed_by_operator = True
            elif step == "restore" and not fake.instances and removed_by_operator:
                # The provider shows the VM an operator removed again (contradicting the removal); a VM bioAF itself
                # confirmed deleted never returns.
                fake.instances[(zone, name)] = original
            elif step == "rename" and fake.instances:
                ((z, n),) = fake.instances
                vm = fake.instances.pop((z, n))
                vm.name = n + "-renamed"
                fake.instances[(z, vm.name)] = vm
            elif step == "lose_history":
                fake.operations.clear()
            elif step == "stop":
                await stop_node(session, comp_bio_user, node_id)
            await _check("gcp", fake, adapter, comp_bio_user, node_id, seen, operator_deletes, step, released)


@pytest.mark.asyncio
@pytest.mark.parametrize("sequence", _sequences(_EC2_EVENTS), ids="-".join)
async def test_ec2_launch_evidence_invariants_hold_after_every_step(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, sequence
):
    """A launch whose RunInstances reply was lost, then any three of: a heartbeat pass, an operator terminating the
    instance, a Stop. The invariants hold after every step."""
    from botocore.exceptions import ReadTimeoutError

    fake = nodes.FakeEc2(run_behaviors=[("lost", ReadTimeoutError(endpoint_url="https://ec2"))])
    clock = [datetime.now(timezone.utc)]
    async with nodes._cloud(session, "aws", fake) as adapter, contextlib.AsyncExitStack() as stack:
        stack.enter_context(patch.object(lifecycle, "start_readiness"))
        stack.enter_context(patch.object(lifecycle, "runner_may_still_run", return_value=False))
        node_id = await nodes._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        nodes._boot("aws", fake)
        seen: set[str] = set()
        released: dict = {}
        operator_deletes = 0
        await _check("aws", fake, adapter, comp_bio_user, node_id, seen, operator_deletes, "launch", released)
        for step in sequence:
            if step == "heartbeat":
                clock[0] += timedelta(seconds=65)
                with patch.object(lifecycle, "_now", return_value=clock[0]):
                    await lifecycle.advance_launches(adapter, database.async_session_factory)
            elif step == "operator_terminate":
                live = _live_ids("aws", fake)
                if live:
                    fake.terminate_instances(InstanceIds=sorted(live))
                    operator_deletes += 1
            elif step == "stop":
                await stop_node(session, comp_bio_user, node_id)
            await _check("aws", fake, adapter, comp_bio_user, node_id, seen, operator_deletes, step, released)
