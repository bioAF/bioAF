"""The maintenance coordinator's operation state machine (dec-sec step 00).

``advance(operation, context)`` moves one maintenance operation as far as it can without waiting: it
issues fixed agent commands, acts on the cloud (stop, snapshot, protect, start, restore) through the
provider, and records each outcome. It is pure apart from the context, so these tests drive it with a
fake provider, a fake agent (acks and boot IDs) and a controllable clock.
"""

from __future__ import annotations

import datetime

import pytest

from bioaf_maintenance import operation as op_mod
from bioaf_maintenance.operation import Ack, Disk, Operation, advance, new_operation

T0 = datetime.datetime(2026, 12, 10, 9, 0, tzinfo=datetime.timezone.utc)


class Clock:
    def __init__(self):
        self.now = T0

    def __call__(self):
        return self.now

    def tick(self, seconds):
        self.now += datetime.timedelta(seconds=seconds)


class FakeProvider:
    def __init__(self):
        self.state = "RUNNING"
        self.calls: list[str] = []
        self.snapshots: dict[str, str] = {}
        self.protected: set[str] = set()
        self.fail_snapshot = False
        self.fail_protect = False

    def instance_state(self):
        return self.state

    def stop_instance(self):
        self.calls.append("stop")
        self.state = "STOPPED"

    def start_instance(self):
        self.calls.append("start")
        self.state = "RUNNING"

    def disks(self):
        return [Disk(id="disk-boot", device="sda", boot=True), Disk(id="disk-data", device="sdb", boot=False)]

    def create_snapshot(self, disk, label):
        sid = f"snap-{disk.id}-{len(self.snapshots)}"
        self.snapshots[sid] = "failed" if self.fail_snapshot else "ready"
        self.calls.append(f"snapshot {disk.id}")
        return sid

    def snapshot_state(self, snapshot_id):
        return self.snapshots[snapshot_id]

    def protect_snapshot(self, snapshot_id):
        self.calls.append(f"protect {snapshot_id}")
        if not self.fail_protect:
            self.protected.add(snapshot_id)

    def snapshot_protected(self, snapshot_id):
        return snapshot_id in self.protected

    def restore(self, point):
        self.calls.append(f"restore {point['id']}")
        return [f"displaced-{d['disk']}" for d in point["disks"]]


class FakeBundles:
    def __init__(self):
        self.ok = True

    def upload_urls(self, operation_id, stage):
        return (
            f"https://storage.googleapis.com/b/{operation_id}-{stage}.bin",
            f"https://storage.googleapis.com/b/{operation_id}-{stage}.json",
        )

    def verify(self, operation_id, stage):
        return self.ok


@pytest.fixture
def ctx():
    return op_mod.Context(provider=FakeProvider(), bundles=FakeBundles(), now=Clock())


def ack(op: Operation, exit_code: int = 0, output: str = "", phase: str | None = None):
    """The agent ran the pending command."""
    assert op.pending is not None, "no command was issued"
    op.ack = Ack(sequence=op.pending.sequence, exit_code=exit_code, output=output, phase=phase)


def boot(op: Operation, boot_id: str):
    op.agent_boot_id = boot_id


def drive(op, ctx, script):
    """Advance and answer each issued command from ``script`` ({command: exit_code or callable})."""
    issued = []
    for _ in range(200):
        advance(op, ctx)
        if op.state in ("completed", "refused", "needs_attention", "restored"):
            return issued
        if op.pending is not None and (op.ack is None or op.ack.sequence != op.pending.sequence):
            name = op.pending.name
            issued.append(name)
            answer = script.get(name, 0)
            if callable(answer):
                answer(op)
            else:
                ack(op, answer, output='{"stages": ["24.04", "26.04"]}' if name == "preflight" else "")
            if name == "reboot":
                boot(op, f"boot-{len(issued)}")
            continue
        if op.state in ("awaiting_boot",):
            boot(op, f"boot-start-{len(issued)}")
            continue
        ctx.now.tick(10)
    raise AssertionError(f"stuck in {op.state}")


def test_a_22_04_upgrade_runs_both_stages_with_fresh_recovery_before_each(ctx):
    op = new_operation("op-1", "inst-1", "os_upgrade", "26.04", requested_by="admin@example.org", now=T0)
    op.agent_boot_id = "boot-0"
    issued = drive(op, ctx, {})
    assert op.state == "completed"
    assert issued.count("quiesce") == 2
    assert issued.count("bundle") == 2
    assert issued.count("upgrade") == 2
    assert issued.count("validate") == 2
    assert issued[:4] == ["preflight", "begin", "close-admission", "readiness"]
    assert issued[-1] == "finish"
    assert len(op.recovery_points) == 2
    assert all(len(p["disks"]) == 2 for p in op.recovery_points)
    assert ctx.provider.calls.count("stop") == 2 and ctx.provider.calls.count("start") == 2
    # every snapshot protected before any package changed
    first_upgrade = issued.index("prereq")
    assert first_upgrade > issued.index("bundle")


def test_preflight_blockers_refuse_without_touching_the_host_or_cloud(ctx):
    op = new_operation("op-1", "inst-1", "os_upgrade", "26.04", requested_by="a", now=T0)
    drive(op, ctx, {"preflight": 3})
    assert op.state == "refused"
    assert op.reason == "preflight_blocked"
    assert ctx.provider.calls == []


def test_drain_waits_within_its_budget_then_refuses_and_reopens(ctx):
    op = new_operation("op-1", "inst-1", "os_upgrade", "26.04", requested_by="a", now=T0)
    issued = drive(op, ctx, {"readiness": 3})
    assert op.state == "refused"
    assert op.reason == "work_still_running"
    assert issued.count("readiness") > 1
    assert issued[-1] == "refuse"
    assert ctx.provider.calls == []


def test_drain_succeeds_once_work_settles(ctx):
    answers = iter([3, 3, 0])

    def readiness(op):
        ack(op, next(answers))

    op = new_operation("op-1", "inst-1", "os_upgrade", "26.04", requested_by="a", now=T0)
    op.agent_boot_id = "boot-0"
    issued = drive(op, ctx, {"readiness": readiness})
    assert op.state == "completed"
    assert issued.count("readiness") == 3


def test_an_unverified_bundle_restarts_bioaf_and_refuses_before_the_vm_stops(ctx):
    ctx.bundles.ok = False
    op = new_operation("op-1", "inst-1", "os_upgrade", "26.04", requested_by="a", now=T0)
    issued = drive(op, ctx, {})
    assert op.state == "refused"
    assert op.reason == "bundle_unverified"
    assert "stop" not in ctx.provider.calls
    assert issued[-1] == "refuse"


def test_a_failed_or_unprotected_snapshot_starts_the_vm_and_refuses_before_any_package_change(ctx):
    ctx.provider.fail_protect = True
    op = new_operation("op-1", "inst-1", "os_upgrade", "26.04", requested_by="a", now=T0)
    op.agent_boot_id = "boot-0"
    issued = drive(op, ctx, {})
    assert op.state == "refused"
    assert op.reason == "recovery_point_unprotected"
    assert ctx.provider.state == "RUNNING"
    assert "prereq" not in issued and "upgrade" not in issued
    assert op.recovery_points == []


def test_a_host_that_does_not_come_back_needs_attention(ctx):
    op = new_operation("op-1", "inst-1", "os_upgrade", "26.04", requested_by="a", now=T0)
    op.agent_boot_id = "boot-0"
    for _ in range(400):
        advance(op, ctx)
        if op.state == "needs_attention":
            break
        if op.pending is not None and (op.ack is None or op.ack.sequence != op.pending.sequence):
            ack(op, 0, output='{"stages": ["24.04", "26.04"]}')
            continue
        ctx.now.tick(60)  # never reports a new boot
    assert op.state == "needs_attention"
    assert op.reason == "host_did_not_return"


def test_an_upgrade_failure_after_changes_needs_attention_and_keeps_admission_closed(ctx):
    op = new_operation("op-1", "inst-1", "os_upgrade", "26.04", requested_by="a", now=T0)
    op.agent_boot_id = "boot-0"
    issued = drive(op, ctx, {"upgrade": 3})
    assert op.state == "needs_attention"
    assert op.reason == "upgrade_failed"
    assert "finish" not in issued and "refuse" not in issued


def test_an_unresponsive_agent_needs_attention(ctx):
    op = new_operation("op-1", "inst-1", "os_upgrade", "26.04", requested_by="a", now=T0)
    advance(op, ctx)
    assert op.pending.name == "preflight"
    ctx.now.tick(op_mod.COMMAND_TIMEOUT.total_seconds() + 1)
    advance(op, ctx)
    assert op.state == "needs_attention"
    assert op.reason == "agent_unresponsive"


def test_resume_after_attention_retries_validation_only(ctx):
    op = new_operation("op-1", "inst-1", "os_upgrade", "26.04", requested_by="a", now=T0)
    op.agent_boot_id = "boot-0"
    drive(op, ctx, {"validate": 3})
    assert op.state == "needs_attention"
    op_mod.resume(op, now=ctx.now())
    issued = drive(op, ctx, {})
    assert op.state == "completed"
    assert issued[0] == "validate"


def test_resume_is_refused_where_nothing_can_be_retried(ctx):
    op = new_operation("op-1", "inst-1", "os_upgrade", "26.04", requested_by="a", now=T0)
    drive(op, ctx, {"preflight": 3})
    with pytest.raises(op_mod.NotAllowed):
        op_mod.resume(op, now=ctx.now())


def test_restore_puts_the_recovery_point_back_on_the_same_vm_and_returns_bioaf(ctx):
    point = {
        "id": "rp-1",
        "operation_id": "op-1",
        "stage": "24.04",
        "disks": [{"disk": "disk-boot", "device": "sda", "boot": True, "snapshot": "snap-1"}],
    }
    op = new_operation("op-2", "inst-1", "restore", "26.04", requested_by="a", now=T0, restore_point=point)
    op.agent_boot_id = "boot-0"
    issued = drive(op, ctx, {})
    assert op.state == "restored"
    assert ctx.provider.calls[:3] == ["stop", "restore rp-1", "start"]
    assert op.displaced_disks == ["displaced-disk-boot"]
    # the restored disks carry the original operation's journal, which a refuse closes cleanly
    assert issued == ["refuse"]
    assert op.pending.args == {"reason": "restored"}
    assert op.pending.operation_id == "op-1"


def test_pending_maintenance_takes_one_recovery_point_then_applies_and_finishes(ctx):
    op = new_operation("op-1", "inst-1", "pending_maintenance", "24.04", requested_by="a", now=T0)
    op.agent_boot_id = "boot-0"
    issued = drive(op, ctx, {"apply-pending": 10})
    assert op.state == "completed"
    assert "upgrade" not in issued
    assert issued.count("bundle") == 1
    assert "apply-pending" in issued and "validate" in issued


def test_commands_are_sequenced_and_carry_the_operation(ctx):
    op = new_operation("op-1", "inst-1", "os_upgrade", "26.04", requested_by="a", now=T0)
    advance(op, ctx)
    first = op.pending
    ack(op, 0, output='{"stages": ["24.04", "26.04"]}')
    advance(op, ctx)
    assert op.pending.sequence == first.sequence + 1
    assert op.pending.operation_id == "op-1"


def test_the_history_records_each_transition_with_time(ctx):
    op = new_operation("op-1", "inst-1", "os_upgrade", "26.04", requested_by="a", now=T0)
    drive(op, ctx, {"preflight": 3})
    states = [h["state"] for h in op.history]
    assert states[0] == "preflight" and states[-1] == "refused"
    assert all("at" in h for h in op.history)


def test_operations_round_trip_through_storage_form(ctx):
    op = new_operation("op-1", "inst-1", "os_upgrade", "26.04", requested_by="a", now=T0)
    advance(op, ctx)
    again = Operation.from_dict(op.to_dict())
    assert again.to_dict() == op.to_dict()
