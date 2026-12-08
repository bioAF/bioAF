"""One host maintenance operation as a durable state machine (dec-sec step 00).

The maintenance coordinator (GCP Workflows / AWS Step Functions) calls the portal's ``tick`` for each open
operation; the portal loads the operation, calls ``advance`` and stores it again. ``advance`` moves the
operation as far as it can without waiting: it issues fixed agent commands (the host agent fetches them,
runs one ``./bioaf host-os step`` and acknowledges), acts on the cloud through the provider adapter (stop,
snapshot, protect, start, restore), and records every transition. It never changes packages before a
verified, protected recovery point exists for the stage, and after the host may have changed it never
reopens admission or refuses on its own: it stops in ``needs_attention`` with Resume or Restore offered.

Kinds: ``os_upgrade`` (one or more adjacent LTS stages), ``pending_maintenance`` (deferred runtime packages
and reboots on the current release), ``restore`` (put a recovery point back on the same VM).
"""

from __future__ import annotations

import datetime
import json
import re
import secrets
from dataclasses import asdict, dataclass, field
from typing import Any, Callable, Protocol

DRAIN_BUDGET = datetime.timedelta(minutes=10)
DRAIN_POLL = datetime.timedelta(seconds=10)
COMMAND_TIMEOUT = datetime.timedelta(minutes=20)
LONG_COMMAND_TIMEOUT = datetime.timedelta(hours=8)
BOOT_TIMEOUT = datetime.timedelta(minutes=20)
VM_TIMEOUT = datetime.timedelta(minutes=10)
SNAPSHOT_TIMEOUT = datetime.timedelta(hours=3)
RESTORE_TIMEOUT = datetime.timedelta(hours=1)
COMMAND_LIFETIME = datetime.timedelta(minutes=15)
LONG_COMMANDS = ("prereq", "upgrade", "apply-pending")
TERMINAL = ("completed", "refused", "needs_attention", "restored")
# Where Resume goes back to, by the reason an operation needs attention.
RESUMABLE = {
    "validation_failed": "validate",
    "finish_failed": "finish",
    "refuse_failed": "refusing",
    "restore_validation_failed": "restore_finish",
    "restore_disks_timeout": "restore_disks",
    # The VM was not stopped: its public address could not be kept. Resume once it is reserved.
    "restore_address_would_change": "restore_fencing",
    "restore_address_not_kept": "restore_fencing",
    # Back to the state whose command went unanswered; the same command is delivered again.
    "agent_unresponsive": None,
}
STOPPED = ("stopped", "terminated")
EX_OK, EX_REFUSED, EX_UNKNOWN, EX_REBOOT = 0, 3, 4, 10


class NotAllowed(Exception):
    """The requested action is not available in the operation's current state."""


@dataclass
class Disk:
    id: str
    device: str
    boot: bool


@dataclass
class Command:
    name: str
    operation_id: str
    sequence: int
    args: dict[str, str]
    issued_at: str
    expires_at: str
    # Random and never reused: the agent and the portal match results by it, across operations and restores.
    command_id: str = ""


@dataclass
class Ack:
    command_id: str
    exit_code: int
    output: str = ""
    phase: str | None = None


class Provider(Protocol):
    def instance_state(self) -> str: ...
    # Whether the VM's public address survives a stop: "kept" (it has none, or it is reserved), "keeping" (a
    # reservation of the current address was requested), or "would_change" (it cannot be kept).
    def public_address(self) -> str: ...
    def stop_instance(self) -> None: ...
    def start_instance(self) -> None: ...
    def disks(self) -> list[Disk]: ...
    def create_snapshot(self, disk: Disk, label: str) -> str: ...
    def snapshot_state(self, snapshot_id: str) -> str: ...
    def protect_snapshot(self, snapshot_id: str) -> None: ...
    def snapshot_protected(self, snapshot_id: str) -> bool: ...
    # Restore, one idempotent step at a time so an interrupted restore can be driven again.
    def create_restored_disk(self, entry: dict, point_id: str) -> str: ...
    def disk_ready(self, disk_id: str) -> bool: ...
    def attached_disk(self, device: str) -> str | None: ...
    def detach_disk(self, device: str) -> None: ...
    def attach_disk(self, disk_id: str, device: str, boot: bool) -> None: ...
    def delete_snapshot(self, snapshot_id: str) -> None: ...


class Bundles(Protocol):
    def upload_urls(self, operation_id: str, stage: str) -> tuple[str, str]: ...
    def verify(self, operation_id: str, stage: str) -> bool: ...


def _no_checkpoint(op: Operation) -> None:
    return None


@dataclass
class Context:
    provider: Provider
    bundles: Bundles
    now: Callable[[], datetime.datetime]
    # Saves the operation durably (the portal's conditional write). Called before every cloud action that
    # changes something, so the action is never taken without a record of the intent; raises if the save fails.
    checkpoint: Callable[[Operation], None] = _no_checkpoint


@dataclass
class Operation:
    id: str
    installation_id: str
    kind: str
    target: str
    requested_by: str
    created_at: str
    state: str
    stages: list[str] = field(default_factory=list)
    stage: str | None = None
    sequence: int = 0
    pending: Command | None = None
    ack: Ack | None = None
    agent_boot_id: str | None = None
    boot_baseline: str | None = None
    after_boot: str | None = None
    since: str | None = None
    wait_until: str | None = None
    drain_started_at: str | None = None
    vm_action_done: bool = False
    vm_start_requested: bool = False
    coordinator_attempt: int = 0
    # When a tick last saved this operation, and whether its coordinator execution reported giving up.
    last_tick_at: str | None = None
    coordinator_stopped: bool = False
    # The state an operation was in when it stopped for attention, where Resume may return.
    attention_from: str | None = None
    # The release an operation left the host on when it ended early after completing a stage (else None).
    reached: str | None = None
    lease_owner: str | None = None
    lease_until: str | None = None
    snapshots: list[dict] = field(default_factory=list)
    refuse_reason: str | None = None
    reason: str | None = None
    recovery_points: list[dict] = field(default_factory=list)
    restore_point: dict | None = None
    displaced_disks: list[str] = field(default_factory=list)
    restore_progress: list[dict] = field(default_factory=list)
    history: list[dict] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> Operation:
        data = dict(data)
        if data.get("pending"):
            data["pending"] = Command(**data["pending"])
        if data.get("ack"):
            data["ack"] = Ack(**data["ack"])
        return cls(**data)


def _iso(value: datetime.datetime) -> str:
    return value.isoformat()


def _at(value: str | None) -> datetime.datetime | None:
    return datetime.datetime.fromisoformat(value) if value else None


def new_operation(
    operation_id: str,
    installation_id: str,
    kind: str,
    target: str,
    *,
    requested_by: str,
    now: datetime.datetime,
    restore_point: dict | None = None,
) -> Operation:
    if kind not in ("os_upgrade", "pending_maintenance", "restore"):
        raise ValueError(kind)
    if not re.fullmatch(r"[0-9]{2}\.[0-9]{2}", target):
        raise ValueError(target)
    if kind == "restore" and not restore_point:
        raise ValueError("restore needs a recovery point")
    first = {"os_upgrade": "preflight", "pending_maintenance": "begin", "restore": "restore_fencing"}[kind]
    op = Operation(
        id=operation_id,
        installation_id=installation_id,
        kind=kind,
        target=target,
        requested_by=requested_by,
        created_at=_iso(now),
        state=first,
        restore_point=restore_point,
        stages=[target] if kind == "pending_maintenance" else [],
        stage=target if kind == "pending_maintenance" else None,
    )
    _enter(op, first, now)
    return op


def _enter(op: Operation, state: str, now: datetime.datetime, reason: str | None = None) -> None:
    op.state = state
    op.since = _iso(now)
    op.wait_until = None
    op.vm_action_done = False
    op.vm_start_requested = False
    entry: dict[str, Any] = {"state": state, "at": _iso(now)}
    if reason:
        op.reason = reason
        entry["reason"] = reason
    op.history.append(entry)


def _issue(
    op: Operation, name: str, args: dict[str, str], now: datetime.datetime, *, operation_id: str | None = None
) -> None:
    op.sequence += 1
    op.pending = Command(
        name=name,
        operation_id=operation_id or op.id,
        sequence=op.sequence,
        args=args,
        issued_at=_iso(now),
        expires_at=_iso(now + COMMAND_LIFETIME),
        command_id=secrets.token_hex(16),
    )
    if name == "reboot":
        op.boot_baseline = op.agent_boot_id


def _result(
    op: Operation, name: str, args: dict[str, str], ctx: Context, *, operation_id: str | None = None
) -> Ack | None:
    """The acknowledgement of this state's command, issuing it first if needed; None while waiting."""
    now = ctx.now()
    pending = op.pending
    if pending is None or pending.name != name or _at(pending.issued_at) < _at(op.since):
        _issue(op, name, args, now, operation_id=operation_id)
        return None
    if op.ack is not None and op.ack.command_id == pending.command_id:
        return op.ack
    timeout = LONG_COMMAND_TIMEOUT if name in LONG_COMMANDS else COMMAND_TIMEOUT
    if now - _at(pending.issued_at) > timeout:
        op.attention_from = op.state
        _enter(op, "needs_attention", now, "agent_unresponsive")
    return None


def redeliver(op: Operation, now: datetime.datetime) -> None:
    """Give the pending command a fresh deadline under the same identity. An agent that already ran it
    answers from its recorded result instead of running it again; one that never saw it runs it now."""
    if op.pending is not None:
        op.pending.issued_at = _iso(now)
        op.pending.expires_at = _iso(now + COMMAND_LIFETIME)


def _reboot_then(op: Operation, ctx: Context, then: str) -> None:
    _enter(op, "rebooting", ctx.now())
    op.after_boot = then


def _stages_from(output: str) -> list[str]:
    match = re.search(r"\{.*\}", output, re.S)
    if not match:
        return []
    try:
        data = json.loads(match.group(0))
    except ValueError:
        return []
    stages = data.get("stages") if isinstance(data, dict) else None
    return [s for s in stages if isinstance(s, str) and re.fullmatch(r"[0-9]{2}\.[0-9]{2}", s)] if stages else []


def _step(op: Operation, ctx: Context) -> bool:
    """Handle the current state once. Returns True if the state changed (advance again)."""
    now = ctx.now()
    state = op.state
    p = ctx.provider

    if op.wait_until and now < _at(op.wait_until):
        return False

    if state == "preflight":
        a = _result(op, "preflight", {"target": op.target}, ctx)
        if a is None:
            return op.state != state
        stages = _stages_from(a.output)
        if a.exit_code == EX_OK and stages:
            op.stages, op.stage = stages, stages[0]
            _enter(op, "begin", now)
        else:
            _enter(op, "refused", now, "preflight_blocked")
        return True

    if state == "begin":
        a = _result(op, "begin", {"kind": op.kind, "target": op.target}, ctx)
        if a is None:
            return op.state != state
        if a.exit_code == EX_OK:
            _enter(op, "close_admission", now)
        else:
            _enter(op, "refused", now, "begin_refused")
        return True

    if state == "close_admission":
        a = _result(op, "close-admission", {}, ctx)
        if a is None:
            return op.state != state
        if a.exit_code == EX_OK:
            _enter(op, "draining", now)
            op.drain_started_at = _iso(now)
        else:
            op.refuse_reason = "admission_failed"
            _enter(op, "refusing", now)
        return True

    if state == "draining":
        a = _result(op, "readiness", {}, ctx)
        if a is None:
            return op.state != state
        if a.exit_code == EX_OK:
            _enter(op, "quiesce", now)
            return True
        if now - _at(op.drain_started_at) >= DRAIN_BUDGET:
            op.refuse_reason = "work_still_running" if a.exit_code == EX_REFUSED else "readiness_unknown"
            _enter(op, "refusing", now)
            return True
        # Ask again after a short wait.
        op.pending = None
        op.since = _iso(now)
        op.wait_until = _iso(now + DRAIN_POLL)
        return False

    if state == "quiesce":
        a = _result(op, "quiesce", {}, ctx)
        if a is None:
            return op.state != state
        if a.exit_code == EX_OK:
            _enter(op, "bundle", now)
        else:
            op.refuse_reason = "quiesce_failed"
            _enter(op, "refusing", now)
        return True

    if state == "bundle":
        a = _result(op, "bundle", {}, ctx)
        if a is None:
            return op.state != state
        if a.exit_code == EX_OK:
            _enter(op, "upload_bundle", now)
        else:
            op.refuse_reason = "bundle_failed"
            _enter(op, "refusing", now)
        return True

    if state == "upload_bundle":
        bin_url, json_url = ctx.bundles.upload_urls(op.id, op.stage or "")
        a = _result(op, "upload-bundle", {"stage": op.stage or "", "bin_url": bin_url, "json_url": json_url}, ctx)
        if a is None:
            return op.state != state
        if a.exit_code == EX_OK:
            _enter(op, "verify_bundle", now)
        else:
            op.refuse_reason = "bundle_upload_failed"
            _enter(op, "refusing", now)
        return True

    if state == "verify_bundle":
        if ctx.bundles.verify(op.id, op.stage or ""):
            _enter(op, "stopping_vm", now)
        else:
            op.refuse_reason = "bundle_unverified"
            _enter(op, "refusing", now)
        return True

    if state in ("stopping_vm", "restore_fencing"):
        current = p.instance_state().lower()
        if not op.vm_action_done and current == "running":
            # A stop releases an ephemeral public address, and users reach bioAF by it (or by a DNS name for
            # it). Nothing has changed yet: before an upgrade the server is given back unchanged; a restore stops
            # for attention (Resume once the address is reserved) rather than lose the address.
            address = p.public_address()
            if address == "would_change" or (address != "kept" and now - _at(op.since) > VM_TIMEOUT):
                reason = "address_would_change" if address == "would_change" else "address_not_kept"
                if state == "stopping_vm":
                    op.refuse_reason = f"public_{reason}"
                    _enter(op, "refusing", now)
                else:
                    _enter(op, "needs_attention", now, f"restore_{reason}")
                return True
            if address != "kept":
                return False
        if current not in STOPPED:
            if not op.vm_action_done:
                op.vm_action_done = True
                ctx.checkpoint(op)
            if current == "running":
                p.stop_instance()  # idempotent; asked again if an earlier request was lost
            current = p.instance_state().lower()
        if current in STOPPED:
            if state == "stopping_vm":
                op.snapshots = []
                _enter(op, "snapshotting", now)
            else:
                _enter(op, "restore_disks", now)
            return True
        if now - _at(op.since) > VM_TIMEOUT:
            _enter(op, "needs_attention", now, "vm_did_not_stop")
            return True
        return False

    if state == "snapshotting":
        if not op.snapshots:
            label = f"{op.id}-{op.stage}"
            op.snapshots = [
                {"disk": d.id, "device": d.device, "boot": d.boot, "label": label, "snapshot": None} for d in p.disks()
            ]
            ctx.checkpoint(op)
        for s in op.snapshots:
            if s["snapshot"] is None:
                # The provider finds a snapshot already made for this label and device instead of a second one.
                s["snapshot"] = p.create_snapshot(Disk(s["disk"], s["device"], s["boot"]), s["label"])
                ctx.checkpoint(op)
        states = [p.snapshot_state(s["snapshot"]) for s in op.snapshots]
        if any(s == "failed" for s in states):
            return _snapshot_failed(op, ctx, "recovery_point_failed")
        if all(s == "ready" for s in states):
            for s in op.snapshots:
                if not p.snapshot_protected(s["snapshot"]):
                    p.protect_snapshot(s["snapshot"])
            if not all(p.snapshot_protected(s["snapshot"]) for s in op.snapshots):
                return _snapshot_failed(op, ctx, "recovery_point_unprotected")
            op.recovery_points.append(
                {
                    "id": f"rp-{op.id}-{op.stage}",
                    "operation_id": op.id,
                    "stage": op.stage,
                    "created_at": _iso(now),
                    "disks": op.snapshots,
                    "bundle": f"{op.id}-{op.stage}",
                }
            )
            op.refuse_reason = None
            _enter(op, "starting_vm", now)
            return True
        if now - _at(op.since) > SNAPSHOT_TIMEOUT:
            return _snapshot_failed(op, ctx, "recovery_point_timeout")
        return False

    if state in ("starting_vm", "restore_starting"):
        op.boot_baseline = op.agent_boot_id
        _enter(op, "awaiting_boot", now)
        if state == "restore_starting":
            op.after_boot = "restore_finish"
        elif op.refuse_reason:
            op.after_boot = "refusing"
        else:
            op.after_boot = "recovery_verified"
        op.vm_start_requested = True
        ctx.checkpoint(op)
        p.start_instance()
        return True

    if state == "rebooting":
        a = _result(op, "reboot", {}, ctx)
        if a is None:
            return op.state != state
        then = op.after_boot
        _enter(op, "awaiting_boot", now)
        op.after_boot = then
        return True

    if state == "awaiting_boot":
        if op.vm_start_requested and p.instance_state().lower() in STOPPED:
            p.start_instance()  # the earlier start request was lost; starting is idempotent
        if op.agent_boot_id and op.agent_boot_id != op.boot_baseline:
            _enter(op, op.after_boot or "needs_attention", now)
            op.after_boot = None
            return True
        if now - _at(op.since) > BOOT_TIMEOUT:
            _enter(op, "needs_attention", now, "host_did_not_return")
            return True
        return False

    if state == "recovery_verified":
        _enter(op, "prereq" if op.kind == "os_upgrade" else "apply_pending", now)
        return True

    if state == "prereq":
        a = _result(op, "prereq", {}, ctx)
        if a is None:
            return op.state != state
        if a.exit_code == EX_OK:
            _enter(op, "upgrade", now)
        elif a.exit_code == EX_REBOOT:
            _reboot_then(op, ctx, "upgrade")
        else:
            _enter(op, "needs_attention", now, "prereq_failed")
        return True

    if state in ("upgrade", "apply_pending"):
        name = "upgrade" if state == "upgrade" else "apply-pending"
        a = _result(op, name, {}, ctx)
        if a is None:
            return op.state != state
        if a.exit_code == EX_REBOOT:
            _reboot_then(op, ctx, "validate")
        elif a.exit_code == EX_OK:
            _enter(op, "validate", now)
        else:
            _enter(op, "needs_attention", now, f"{state}_failed".replace("apply_pending", "pending_maintenance"))
        return True

    if state == "validate":
        a = _result(op, "validate", {}, ctx)
        if a is None:
            return op.state != state
        if a.exit_code == EX_OK:
            _enter(op, "advance_stage" if op.kind == "os_upgrade" else "finish", now)
        else:
            _enter(op, "needs_attention", now, "validation_failed")
        return True

    if state == "advance_stage":
        remaining = op.stages[op.stages.index(op.stage) + 1 :] if op.stage in op.stages else []
        if not remaining:
            # The last stage completed: finishing is only right if that stage is the requested target.
            if op.stage == op.target:
                _enter(op, "finish", now)
            else:
                _enter(op, "needs_attention", now, "target_not_reached")
            return True
        a = _result(op, "advance", {}, ctx)
        if a is None:
            return op.state != state
        if a.exit_code == EX_OK:
            op.stage = remaining[0]
            _enter(op, "quiesce", now)
        else:
            _enter(op, "needs_attention", now, "advance_failed")
        return True

    if state == "finish":
        a = _result(op, "finish", {"target": op.target}, ctx)
        if a is None:
            return op.state != state
        _enter(op, "completed", now) if a.exit_code == EX_OK else _enter(op, "needs_attention", now, "finish_failed")
        return True

    if state == "refusing":
        a = _result(op, "refuse", {"reason": op.refuse_reason or "refused"}, ctx)
        if a is None:
            return op.state != state
        if a.exit_code == EX_OK:
            index = op.stages.index(op.stage) if op.stage in op.stages else 0
            if op.kind == "os_upgrade" and index > 0:
                # An earlier stage completed and was validated; the host stays on it.
                op.reached = op.stages[index - 1]
            _enter(op, "refused", now, op.refuse_reason)
        else:
            _enter(op, "needs_attention", now, "refuse_failed")
        return True

    if state == "restore_disks":
        return _restore_disks(op, ctx)

    if state == "restore_finish":
        original = (op.restore_point or {}).get("operation_id")
        a = _result(op, "restored", {}, ctx, operation_id=original)
        if a is None:
            return op.state != state
        if a.exit_code == EX_OK:
            _enter(op, "restored", now)
        else:
            _enter(op, "needs_attention", now, "restore_validation_failed")
        return True

    return False


def _restore_disks(op: Operation, ctx: Context) -> bool:
    """Swap each disk for one made from the recovery point, recording progress before each change.

    Every provider step is idempotent (a restored disk is found by its recorded name; detach and attach look
    at what is on the device now), so a tick that fails part-way is simply driven again from the saved record.
    Displaced disks are kept.
    """
    now, p = ctx.now(), ctx.provider
    point = op.restore_point or {}
    if not op.restore_progress:
        op.restore_progress = [
            {
                "device": d["device"],
                "boot": bool(d.get("boot")),
                "original": d["disk"],
                "snapshot": d["snapshot"],
                "name": f"bioaf-restored-{op.id}-{i}".lower(),
                "disk": None,
                "done": False,
            }
            for i, d in enumerate(point.get("disks", []))
        ]
        ctx.checkpoint(op)
    for entry in op.restore_progress:
        if entry["done"]:
            continue
        if entry["disk"] is None:
            entry["disk"] = p.create_restored_disk(entry, point.get("id", ""))
            ctx.checkpoint(op)
        for _ in range(3):
            if not p.disk_ready(entry["disk"]):
                break
            current = p.attached_disk(entry["device"])
            if current == entry["disk"]:
                entry["done"] = True
                ctx.checkpoint(op)
                break
            if current is None:
                p.attach_disk(entry["disk"], entry["device"], entry["boot"])
            else:
                p.detach_disk(entry["device"])
        if not entry["done"]:
            if now - _at(op.since) > RESTORE_TIMEOUT:
                _enter(op, "needs_attention", now, "restore_disks_timeout")
                return True
            return False
    op.displaced_disks = [e["original"] for e in op.restore_progress]
    _enter(op, "restore_starting", now)
    return True


def _snapshot_failed(op: Operation, ctx: Context, reason: str) -> bool:
    """A recovery point that is not complete and protected: start the VM again and refuse."""
    op.refuse_reason = reason
    _enter(op, "starting_vm", ctx.now())
    return True


def advance(op: Operation, ctx: Context) -> Operation:
    for _ in range(50):
        if op.state in TERMINAL:
            break
        if not _step(op, ctx):
            break
    return op


def resume(op: Operation, *, now: datetime.datetime) -> Operation:
    """Retry the safe step for an operation that needs attention (browser Resume)."""
    if op.state != "needs_attention" or op.reason not in RESUMABLE:
        raise NotAllowed(op.reason or op.state)
    target = RESUMABLE[op.reason]
    if target is None:
        if not op.attention_from:
            raise NotAllowed(op.reason)
        _enter(op, op.attention_from, now)
        redeliver(op, now)
    else:
        op.pending = None
        op.ack = None
        _enter(op, target, now)
    op.reason = None
    op.attention_from = None
    return op


def restart_after_stranding(op: Operation, now: datetime.datetime) -> Operation:
    """Continue an operation whose coordinator stopped, in the state it was in. Time-based limits start
    again from now (they measure waiting, and nothing waited while no coordinator ran), and the pending
    command is delivered again under its identity."""
    op.since = _iso(now)
    if op.drain_started_at:
        op.drain_started_at = _iso(now)
    op.wait_until = None
    redeliver(op, now)
    return op
