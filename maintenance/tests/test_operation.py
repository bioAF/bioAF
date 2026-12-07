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
        self.address_checks: list[int] = []

    def instance_state(self):
        return self.state

    # The VM's public address across a stop: "kept" (none, or reserved), "keeping" (a reservation was just
    # requested), or "would_change" (it cannot be kept). A list is answered in order, its last answer repeating.
    address = "kept"

    def public_address(self):
        answers = self.address if isinstance(self.address, list) else [self.address]
        self.address_checks.append(len(self.calls))  # how many provider calls had happened by then
        return answers.pop(0) if len(answers) > 1 else answers[0]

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

    # Restore primitives: each idempotent, so an interrupted restore can be driven again.
    attached = None
    created = None
    fail_attach_once = False

    def _disks(self):
        if self.attached is None:
            self.attached, self.created = {"sda": "disk-boot", "sdb": "disk-data"}, {}
        return self.attached

    def create_restored_disk(self, entry, point_id):
        self._disks()
        if entry["name"] not in self.created:
            self.calls.append(f"create {entry['name']}")
            self.created[entry["name"]] = f"restored-{entry['original']}"
        return self.created[entry["name"]]

    def disk_ready(self, disk_id):
        return True

    def attached_disk(self, device):
        return self._disks().get(device)

    def detach_disk(self, device):
        self.calls.append(f"detach {device}")
        self._disks().pop(device, None)

    def attach_disk(self, disk_id, device, boot):
        if self.fail_attach_once:
            self.fail_attach_once = False
            raise RuntimeError("attach interrupted")
        self.calls.append(f"attach {disk_id} {device}")
        self._disks()[device] = disk_id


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
    op.ack = Ack(command_id=op.pending.command_id, exit_code=exit_code, output=output, phase=phase)


def boot(op: Operation, boot_id: str):
    op.agent_boot_id = boot_id


def drive(op, ctx, script):
    """Advance and answer each issued command from ``script`` ({command: exit_code or callable})."""
    issued = []
    for _ in range(200):
        advance(op, ctx)
        if op.state in ("completed", "refused", "needs_attention", "restored"):
            return issued
        if op.pending is not None and (op.ack is None or op.ack.command_id != op.pending.command_id):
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
        if op.pending is not None and (op.ack is None or op.ack.command_id != op.pending.command_id):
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
    name = op.restore_progress[0]["name"]
    assert ctx.provider.calls == ["stop", f"create {name}", "detach sda", "attach restored-disk-boot sda", "start"]
    assert op.displaced_disks == ["disk-boot"]
    # the restored disks carry the original operation's journal; its own restore step proves the host and closes it
    assert issued == ["restored"]
    assert op.pending.args == {}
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


def test_every_command_has_an_identity_no_other_operation_reuses(ctx):
    first = new_operation("op-1", "inst-1", "os_upgrade", "26.04", requested_by="a", now=T0)
    second = new_operation("op-2", "inst-1", "os_upgrade", "26.04", requested_by="a", now=T0)
    advance(first, ctx)
    advance(second, ctx)
    assert first.pending.sequence == second.pending.sequence == 1
    assert len(first.pending.command_id) == 32
    assert first.pending.command_id != second.pending.command_id


def test_an_ack_for_another_command_is_not_this_commands_result(ctx):
    op = new_operation("op-1", "inst-1", "os_upgrade", "26.04", requested_by="a", now=T0)
    advance(op, ctx)
    op.ack = Ack(command_id="0" * 32, exit_code=0, output='{"stages": ["24.04", "26.04"]}')
    advance(op, ctx)
    assert op.state == "preflight"


# -- Stage transitions ----------------------------------------------------------------------------------------


def test_a_failed_stage_advance_needs_attention_and_never_reports_success(ctx):
    op = new_operation("op-1", "inst-1", "os_upgrade", "26.04", requested_by="a", now=T0)
    op.agent_boot_id = "boot-0"
    issued = drive(op, ctx, {"advance": 3})
    assert op.state == "needs_attention"
    assert op.reason == "advance_failed"
    assert op.stage == "24.04"
    assert "finish" not in issued


def test_finishing_needs_the_final_stage_to_be_the_target(ctx):
    def short_preflight(op):
        ack(op, 0, output='{"stages": ["24.04"]}')

    op = new_operation("op-1", "inst-1", "os_upgrade", "26.04", requested_by="a", now=T0)
    op.agent_boot_id = "boot-0"
    issued = drive(op, ctx, {"preflight": short_preflight})
    assert op.state == "needs_attention"
    assert op.reason == "target_not_reached"
    assert "finish" not in issued and "advance" not in issued


def test_the_finish_command_names_the_target_the_host_must_be_on(ctx):
    op = new_operation("op-1", "inst-1", "os_upgrade", "26.04", requested_by="a", now=T0)
    op.agent_boot_id = "boot-0"
    seen = {}

    def finish(o):
        seen.update(o.pending.args)
        ack(o, 0)

    drive(op, ctx, {"finish": finish})
    assert op.state == "completed"
    assert seen == {"target": "26.04"}


# -- Intent before every cloud action -------------------------------------------------------------------------


class Checkpoints:
    """The portal's durable save: records what was stored, or fails like a lost conditional write."""

    def __init__(self):
        self.saved: list[dict] = []
        self.fail = False

    def __call__(self, op):
        if self.fail:
            raise RuntimeError("the record could not be saved")
        self.saved.append(op.to_dict())


def _drive_until_raises(op, ctx):
    """Answer every command successfully until an advance raises (a failed save or a lost cloud request)."""
    for _ in range(200):
        try:
            advance(op, ctx)
        except RuntimeError:
            return
        if op.pending is not None and (op.ack is None or op.ack.command_id != op.pending.command_id):
            ack(op, 0, output='{"stages": ["24.04", "26.04"]}')
            continue
        if op.state == "awaiting_boot":
            boot(op, f"boot-{ctx.now().timestamp()}")
        ctx.now.tick(10)
    raise AssertionError(f"nothing raised; ended in {op.state}")


@pytest.mark.parametrize("vm_state,call", [("RUNNING", "stop"), ("STOPPED", "snapshot disk-boot")])
def test_no_cloud_action_happens_unless_its_intent_was_saved_first(ctx, vm_state, call):
    op = new_operation("op-1", "inst-1", "os_upgrade", "26.04", requested_by="a", now=T0)
    op.agent_boot_id = "boot-0"
    ctx.provider.state = vm_state
    checkpoints = Checkpoints()
    checkpoints.fail = True
    ctx.checkpoint = checkpoints
    _drive_until_raises(op, ctx)
    assert call not in ctx.provider.calls


def test_a_restore_records_its_intent_before_the_vm_or_disks_change(ctx):
    op = new_operation("op-2", "inst-1", "restore", "24.04", requested_by="a", now=T0, restore_point=RESTORE_POINT)
    checkpoints = Checkpoints()
    checkpoints.fail = True
    ctx.checkpoint = checkpoints
    with pytest.raises(RuntimeError):
        advance(op, ctx)
    assert ctx.provider.calls == []


RESTORE_POINT = {
    "id": "rp-1",
    "operation_id": "op-1",
    "stage": "24.04",
    "disks": [
        {"disk": "disk-boot", "device": "sda", "boot": True, "snapshot": "snap-1"},
        {"disk": "disk-data", "device": "sdb", "boot": False, "snapshot": "snap-2"},
    ],
}


def test_an_interrupted_restore_resumes_from_its_saved_progress_without_duplicating_disks(ctx):
    op = new_operation("op-2", "inst-1", "restore", "24.04", requested_by="a", now=T0, restore_point=RESTORE_POINT)
    op.agent_boot_id = "boot-0"
    checkpoints = Checkpoints()
    ctx.checkpoint = checkpoints
    ctx.provider.fail_attach_once = True
    with pytest.raises(RuntimeError):
        for _ in range(10):
            advance(op, ctx)
    # The coordinator's next tick starts from the last durable record, not the half-changed memory copy.
    op = Operation.from_dict(checkpoints.saved[-1])
    drive(op, ctx, {})
    assert op.state == "restored"
    creates = [c for c in ctx.provider.calls if c.startswith("create ")]
    assert len(creates) == 2
    assert ctx.provider.attached == {"sda": "restored-disk-boot", "sdb": "restored-disk-data"}
    assert sorted(op.displaced_disks) == ["disk-boot", "disk-data"]


def test_an_interrupted_vm_start_is_requested_again(ctx):
    op = new_operation("op-1", "inst-1", "os_upgrade", "26.04", requested_by="a", now=T0)
    op.agent_boot_id = "boot-0"
    checkpoints = Checkpoints()
    ctx.checkpoint = checkpoints
    real_start = ctx.provider.start_instance

    def lost_start():
        raise RuntimeError("start request lost")

    ctx.provider.start_instance = lost_start
    _drive_until_raises(op, ctx)
    op = Operation.from_dict(checkpoints.saved[-1])
    assert op.state == "awaiting_boot" and op.vm_start_requested
    assert ctx.provider.state == "STOPPED"
    ctx.provider.start_instance = real_start
    advance(op, ctx)
    assert ctx.provider.state == "RUNNING"


def test_a_second_hop_refused_before_it_changes_anything_records_the_release_reached(ctx):
    op = new_operation("op-1", "inst-1", "os_upgrade", "26.04", requested_by="a", now=T0)
    op.agent_boot_id = "boot-0"
    bundles = []

    def bundle(o):
        bundles.append(o.stage)
        ack(o, 0 if len(bundles) == 1 else 3)

    issued = drive(op, ctx, {"bundle": bundle})
    assert op.state == "refused" and op.reason == "bundle_failed"
    assert op.reached == "24.04"
    assert issued[-1] == "refuse"


def test_a_first_hop_refusal_reached_nothing(ctx):
    op = new_operation("op-1", "inst-1", "os_upgrade", "26.04", requested_by="a", now=T0)
    drive(op, ctx, {"bundle": 3})
    assert op.state == "refused" and op.reached is None


# -- The VM's public address survives the recovery point's stop ---------------------------------------------


def test_an_address_that_would_change_on_stop_refuses_before_the_vm_stops(ctx):
    # Live on blackbird: an older install's ephemeral IP was released by the stop and its DNS name broke.
    ctx.provider.address = "would_change"
    op = new_operation("op-1", "inst-1", "os_upgrade", "26.04", requested_by="a", now=T0)
    op.agent_boot_id = "boot-0"
    issued = drive(op, ctx, {})
    assert op.state == "refused"
    assert op.reason == "public_address_would_change"
    assert "stop" not in ctx.provider.calls
    assert issued[-1] == "refuse"


def test_the_vm_stops_only_once_its_address_is_kept(ctx):
    ctx.provider.address = ["keeping", "keeping", "kept"]
    op = new_operation("op-1", "inst-1", "os_upgrade", "26.04", requested_by="a", now=T0)
    op.agent_boot_id = "boot-0"
    drive(op, ctx, {})
    assert op.state == "completed"
    first_stop = ctx.provider.calls.index("stop")
    assert sum(1 for n in ctx.provider.address_checks if n <= first_stop) == 3


def test_an_address_that_is_never_kept_refuses_without_stopping(ctx):
    ctx.provider.address = "keeping"
    op = new_operation("op-1", "inst-1", "os_upgrade", "26.04", requested_by="a", now=T0)
    op.agent_boot_id = "boot-0"
    drive(op, ctx, {})
    assert op.state == "refused"
    assert op.reason == "public_address_not_kept"
    assert "stop" not in ctx.provider.calls


ONE_DISK_POINT = {
    "id": "rp-1",
    "operation_id": "op-1",
    "stage": "24.04",
    "disks": [{"disk": "disk-boot", "device": "sda", "boot": True, "snapshot": "snap-1"}],
}


def test_a_restore_whose_address_would_change_stops_for_attention_without_stopping_the_vm(ctx):
    # A restore stops the VM too; it must not repeat the live address loss.
    ctx.provider.address = "would_change"
    op = new_operation("op-2", "inst-1", "restore", "26.04", requested_by="a", now=T0, restore_point=ONE_DISK_POINT)
    op.agent_boot_id = "boot-0"
    drive(op, ctx, {})
    assert op.state == "needs_attention"
    assert op.reason == "restore_address_would_change"
    assert "stop" not in ctx.provider.calls
    assert not any(c.startswith(("create", "detach", "attach")) for c in ctx.provider.calls)


def test_a_restore_waits_for_its_address_to_be_kept_then_proceeds(ctx):
    ctx.provider.address = ["keeping", "kept"]
    op = new_operation("op-2", "inst-1", "restore", "26.04", requested_by="a", now=T0, restore_point=ONE_DISK_POINT)
    op.agent_boot_id = "boot-0"
    drive(op, ctx, {})
    assert op.state == "restored"
    assert len(ctx.provider.address_checks) == 2
    assert all(n <= ctx.provider.calls.index("stop") for n in ctx.provider.address_checks)


def test_a_restore_stopped_for_its_address_can_be_resumed_once_the_address_is_kept(ctx):
    ctx.provider.address = "would_change"
    op = new_operation("op-2", "inst-1", "restore", "26.04", requested_by="a", now=T0, restore_point=ONE_DISK_POINT)
    op.agent_boot_id = "boot-0"
    drive(op, ctx, {})
    assert op.state == "needs_attention"
    ctx.provider.address = "kept"  # the administrator reserved the address
    op_mod.resume(op, now=ctx.now())
    drive(op, ctx, {})
    assert op.state == "restored"
