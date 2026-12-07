"""The maintenance portal's provider-neutral handlers (dec-sec step 00).

The portal is hosted outside the application VM. Agents authenticate with their registered Ed25519 key,
a fresh timestamp and a one-time nonce, plus the provider's instance identity for registration;
administrators authenticate through the platform's sign-in (IAP or Cognito) and must be registered
recovery administrators for this Installation. A bioAF application token alone is never accepted.
Commands go to the agent signed with the portal's key, and acknowledgements only count for the command
that is pending.
"""

from __future__ import annotations

import base64
import datetime
import hashlib
import json

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from bioaf_maintenance import portal
from bioaf_maintenance.operation import Disk
from bioaf_maintenance.store import MemoryStore

T0 = datetime.datetime(2026, 12, 10, 9, 0, tzinfo=datetime.timezone.utc)


class Clock:
    def __init__(self):
        self.now = T0

    def __call__(self):
        return self.now


class Provider:
    def __init__(self):
        self.state = "RUNNING"
        self.calls = []
        self.on_stop = None

    def instance_state(self):
        return self.state

    def public_address(self):
        return "kept"

    def stop_instance(self):
        self.calls.append("stop")
        if self.on_stop:
            self.on_stop()
        self.state = "STOPPED"

    def start_instance(self):
        self.calls.append("start")
        self.state = "RUNNING"

    def disks(self):
        return [Disk("d1", "sda", True)]

    def create_snapshot(self, disk, label):
        return "s1"

    def snapshot_state(self, sid):
        return "ready"

    def protect_snapshot(self, sid):
        pass

    def snapshot_protected(self, sid):
        return True

    def create_restored_disk(self, entry, point_id):
        self.calls.append("create")
        return "restored"

    def disk_ready(self, disk_id):
        return True

    def attached_disk(self, device):
        return "restored" if "attach" in self.calls else "d1"

    def detach_disk(self, device):
        self.calls.append("detach")

    def attach_disk(self, disk_id, device, boot):
        self.calls.append("attach")


class Bundles:
    def upload_urls(self, op, stage):
        return ("https://storage.googleapis.com/b/x.bin", "https://storage.googleapis.com/b/x.json")

    def verify(self, op, stage):
        return True


def _pem(public_key) -> str:
    return public_key.public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()


@pytest.fixture
def setup():
    agent_key = Ed25519PrivateKey.generate()
    portal_key = Ed25519PrivateKey.generate()
    clock = Clock()
    store = MemoryStore(now=clock)
    identities = {"good-identity": "instance-123"}
    started_executions = []
    app = portal.Portal(
        start_coordinator=lambda operation_id, attempt: started_executions.append((operation_id, attempt)),
        recovery_public_key=lambda: "RECOVERY-PEM",
        store=store,
        installation_id="inst-1",
        instance_id="instance-123",
        signing_key=portal_key,
        provider=Provider(),
        bundles=Bundles(),
        verify_instance_identity=lambda token: identities.get(token),
        now=clock,
    )
    store.create_installation(
        {"installation_id": "inst-1", "admins": ["admin@lab.org"], "agent_public_key": None, "enrollment": "enrolling"}
    )
    app.started_executions = started_executions
    return app, agent_key, portal_key, store, clock


def signed(agent_key, path, body, clock, *, nonce="n1", installation="inst-1", identity="good-identity", skew=0):
    raw = json.dumps(body, sort_keys=True, separators=(",", ":")).encode()
    ts = (clock() + datetime.timedelta(seconds=skew)).replace(microsecond=0).isoformat()
    canonical = "\n".join(["POST", path, hashlib.sha256(raw).hexdigest(), ts, nonce, installation]).encode()
    headers = {
        "x-bioaf-installation": installation,
        "x-bioaf-timestamp": ts,
        "x-bioaf-nonce": nonce,
        "x-bioaf-signature": base64.b64encode(agent_key.sign(canonical)).decode(),
        "x-bioaf-instance-identity": identity,
    }
    return headers, raw


def register(app, agent_key, clock):
    body = {"public_key": _pem(agent_key.public_key())}
    headers, raw = signed(agent_key, "/agent/register", body, clock, nonce="reg")
    return app.agent_register(headers, raw)


_nonces = iter(range(10**6))


def poll(app, agent_key, clock, boot_id="b1"):
    headers, raw = signed(
        agent_key, "/agent/poll", {"phase": None, "boot_id": boot_id}, clock, nonce=f"p{next(_nonces)}"
    )
    return app.agent_poll(headers, raw)


def send_ack(app, agent_key, clock, command, exit_code=0, output=""):
    body = {
        "operation_id": command["operation_id"],
        "command_id": command["command_id"],
        "sequence": command["sequence"],
        "name": command["name"],
        "exit_code": exit_code,
        "output": output,
    }
    headers, raw = signed(agent_key, "/agent/ack", body, clock, nonce=f"a{next(_nonces)}")
    return app.agent_ack(headers, raw)


def set_state(store, operation_id, state, reason=None):
    record, generation = store.load_operation(operation_id)
    record["state"], record["reason"] = state, reason
    store.save_operation(record, generation)


# -- Agent authentication --------------------------------------------------------------------------


def test_registration_needs_the_installations_instance_identity(setup):
    app, agent_key, _, store, clock = setup
    body = {"public_key": _pem(agent_key.public_key())}
    headers, raw = signed(agent_key, "/agent/register", body, clock, identity="other-vm")
    with pytest.raises(portal.Unauthorized):
        app.agent_register(headers, raw)
    assert register(app, agent_key, clock) == {"registered": True}
    assert store.get_installation()["enrollment"] == "enrolled"


def test_a_second_agent_key_cannot_replace_the_registered_one(setup):
    app, agent_key, _, _, clock = setup
    register(app, agent_key, clock)
    other = Ed25519PrivateKey.generate()
    body = {"public_key": _pem(other.public_key())}
    headers, raw = signed(other, "/agent/register", body, clock, nonce="reg2")
    with pytest.raises(portal.Unauthorized):
        app.agent_register(headers, raw)


@pytest.mark.parametrize(
    "tamper",
    ["signature", "body", "old", "future", "nonce_reuse", "installation", "unregistered_key"],
)
def test_forged_stale_or_replayed_agent_requests_are_refused(setup, tamper):
    app, agent_key, _, _, clock = setup
    register(app, agent_key, clock)
    body = {"phase": None, "boot_id": "b1"}
    key = Ed25519PrivateKey.generate() if tamper == "unregistered_key" else agent_key
    headers, raw = signed(key, "/agent/poll", body, clock, skew={"old": -600, "future": 600}.get(tamper, 0))
    if tamper == "signature":
        headers["x-bioaf-signature"] = base64.b64encode(b"x" * 64).decode()
    if tamper == "body":
        raw = raw.replace(b"b1", b"b2")
    if tamper == "installation":
        headers["x-bioaf-installation"] = "inst-2"
    if tamper == "nonce_reuse":
        app.agent_poll(headers, raw)
    with pytest.raises(portal.Unauthorized):
        app.agent_poll(headers, raw)


# -- Operations through the agent channel --------------------------------------------------------


def test_an_admin_start_issues_a_signed_command_the_agent_can_verify(setup):
    app, agent_key, portal_key, store, clock = setup
    register(app, agent_key, clock)
    started = app.start("admin@lab.org", kind="os_upgrade", target="26.04")
    assert started["state"] == "preflight"
    app.tick(started["id"], attempt=1)
    answer = poll(app, agent_key, clock)
    command = answer["command"]
    assert command["name"] == "preflight"
    assert command["installation_id"] == "inst-1"
    assert len(command["command_id"]) == 32
    canonical = json.dumps(command, sort_keys=True, separators=(",", ":")).encode()
    portal_key.public_key().verify(base64.b64decode(answer["signature"]), canonical)


def test_starting_records_the_operation_and_leaves_every_action_to_the_coordinator(setup):
    app, agent_key, _, store, clock = setup
    register(app, agent_key, clock)
    started = app.start("admin@lab.org", kind="os_upgrade", target="26.04")
    record = store.get_operation(started["id"])
    assert record["pending"] is None and record["coordinator_attempt"] == 1
    assert app.context.provider.calls == []
    assert app.started_executions == [(started["id"], 1)]


def test_an_ack_counts_only_for_the_pending_command(setup):
    app, agent_key, _, store, clock = setup
    register(app, agent_key, clock)
    started = app.start("admin@lab.org", kind="os_upgrade", target="26.04")
    app.tick(started["id"], attempt=1)
    command = poll(app, agent_key, clock)["command"]
    assert send_ack(app, agent_key, clock, dict(command, command_id="0" * 32)) == {"accepted": False}
    assert send_ack(app, agent_key, clock, dict(command, operation_id="op-other")) == {"accepted": False}
    out = '{"stages": ["24.04", "26.04"]}'
    assert send_ack(app, agent_key, clock, command, output=out) == {"accepted": True}
    assert poll(app, agent_key, clock) == {}
    app.tick(started["id"], attempt=1)
    assert store.get_operation(started["id"])["state"] == "begin"


def test_a_later_operations_first_command_is_not_answered_by_an_earlier_result(setup):
    app, agent_key, _, store, clock = setup
    register(app, agent_key, clock)
    first = app.start("admin@lab.org", kind="os_upgrade", target="26.04")
    app.tick(first["id"], attempt=1)
    old = poll(app, agent_key, clock)["command"]
    send_ack(app, agent_key, clock, old, exit_code=3)
    app.tick(first["id"], attempt=1)
    set_state(store, first["id"], "refused")
    second = app.start("admin@lab.org", kind="os_upgrade", target="26.04")
    app.tick(second["id"], attempt=1)
    new = poll(app, agent_key, clock)["command"]
    assert new["sequence"] == old["sequence"] and new["command_id"] != old["command_id"]
    assert send_ack(app, agent_key, clock, old, exit_code=3) == {"accepted": False}
    app.tick(second["id"], attempt=1)
    assert store.get_operation(second["id"])["state"] == "preflight"


def test_agent_polls_and_acks_never_rewrite_the_operation_record(setup):
    app, agent_key, _, store, clock = setup
    register(app, agent_key, clock)
    started = app.start("admin@lab.org", kind="os_upgrade", target="26.04")
    app.tick(started["id"], attempt=1)
    _, generation = store.load_operation(started["id"])
    command = poll(app, agent_key, clock, boot_id="6f1c2d3e-0007-0000-0000-000000000007")["command"]
    send_ack(app, agent_key, clock, command, output='{"stages": ["24.04", "26.04"]}')
    assert store.load_operation(started["id"])[1] == generation
    assert store.get_installation()["agent_boot_id"] == "6f1c2d3e-0007-0000-0000-000000000007"
    app.tick(started["id"], attempt=1)
    assert store.get_operation(started["id"])["agent_boot_id"] == "6f1c2d3e-0007-0000-0000-000000000007"


def test_two_simultaneous_starts_admit_one_operation(setup):
    app, agent_key, _, store, clock = setup
    register(app, agent_key, clock)
    blobs = store.blobs
    real_get = blobs.get
    raced = {}

    def get(name):
        answer = real_get(name)
        if name == "active.json" and not raced:
            raced["running"] = True
            raced["second"] = app.start("admin@lab.org", kind="pending_maintenance", target="22.04")
        return answer

    blobs.get = get
    with pytest.raises(portal.Conflict):
        app.start("admin@lab.org", kind="os_upgrade", target="26.04")
    assert store.open_operation()["id"] == raced["second"]["id"]
    assert [e[0] for e in app.started_executions] == [raced["second"]["id"]]


def test_a_tick_that_is_already_running_is_not_run_twice(setup):
    app, agent_key, _, store, clock = setup
    register(app, agent_key, clock)
    started = app.start("admin@lab.org", kind="os_upgrade", target="26.04")
    record, generation = store.load_operation(started["id"])
    record["state"], record["stages"], record["stage"] = "stopping_vm", ["24.04", "26.04"], "24.04"
    store.save_operation(record, generation)
    nested = []
    app.context.provider.on_stop = lambda: nested.append(app.tick(started["id"], attempt=1))
    app.tick(started["id"], attempt=1)
    assert nested == [{"state": "stopping_vm", "done": False, "busy": True}]
    assert app.context.provider.calls.count("stop") == 1


def test_a_tick_from_a_superseded_coordinator_execution_stops_without_acting(setup):
    app, agent_key, _, store, clock = setup
    register(app, agent_key, clock)
    started = app.start("admin@lab.org", kind="os_upgrade", target="26.04")
    _, generation = store.load_operation(started["id"])
    assert app.tick(started["id"], attempt=0) == {"state": "preflight", "done": True, "superseded": True}
    assert store.load_operation(started["id"])[1] == generation


# -- Administrators ------------------------------------------------------------------------------


def test_only_registered_recovery_administrators_may_act(setup):
    app, agent_key, _, _, clock = setup
    register(app, agent_key, clock)
    with pytest.raises(portal.Forbidden):
        app.start("intruder@else.org", kind="os_upgrade", target="26.04")
    with pytest.raises(portal.Forbidden):
        app.status(None)


def test_upgrades_are_unavailable_until_the_agent_is_enrolled(setup):
    app, *_ = setup
    with pytest.raises(portal.Conflict):
        app.start("admin@lab.org", kind="os_upgrade", target="26.04")


def test_one_operation_at_a_time(setup):
    app, agent_key, _, _, clock = setup
    register(app, agent_key, clock)
    app.start("admin@lab.org", kind="os_upgrade", target="26.04")
    with pytest.raises(portal.Conflict):
        app.start("admin@lab.org", kind="pending_maintenance", target="22.04")


def test_restore_needs_an_explicit_confirmation_of_the_rollback(setup):
    app, agent_key, _, store, clock = setup
    register(app, agent_key, clock)
    store.add_recovery_point(
        {
            "id": "rp-op-1-24.04",
            "operation_id": "op-1",
            "stage": "24.04",
            "created_at": T0.isoformat(),
            "disks": [{"disk": "d1", "device": "sda", "boot": True, "snapshot": "s1"}],
        }
    )
    with pytest.raises(portal.Conflict):
        app.restore("admin@lab.org", point_id="rp-op-1-24.04", confirm=False)
    started = app.restore("admin@lab.org", point_id="rp-op-1-24.04", confirm=True)
    assert started["kind"] == "restore"
    assert app.context.provider.calls == []  # the VM changes only from the coordinator, after the record exists
    with pytest.raises(portal.NotFound):
        app.restore("admin@lab.org", point_id="rp-missing", confirm=True)


def test_status_shows_operation_phase_and_dated_recovery_points_without_snapshot_ids(setup):
    app, agent_key, _, store, clock = setup
    register(app, agent_key, clock)
    store.add_recovery_point(
        {
            "id": "rp-op-1-24.04",
            "operation_id": "op-1",
            "stage": "24.04",
            "created_at": T0.isoformat(),
            "disks": [{"disk": "d1", "device": "sda", "boot": True, "snapshot": "s1"}],
        }
    )
    status = app.status("admin@lab.org")
    assert status["enrollment"] == "enrolled"
    assert status["recovery_points"] == [{"id": "rp-op-1-24.04", "stage": "24.04", "created_at": T0.isoformat()}]
    assert "s1" not in json.dumps(status)


def test_a_restore_over_an_operation_that_needs_attention_ends_it_and_takes_over(setup):
    app, agent_key, _, store, clock = setup
    register(app, agent_key, clock)
    stuck = stuck_operation(app, store)
    restore = app.restore("admin@lab.org", point_id="rp-1", confirm=True)
    assert store.get_operation(stuck)["state"] == "restored_over"
    assert store.open_operation()["id"] == restore["id"]


def stuck_operation(app, store, reason="upgrade_failed"):
    stuck = app.start("admin@lab.org", kind="os_upgrade", target="26.04")["id"]
    set_state(store, stuck, "needs_attention", reason)
    store.add_recovery_point(
        {
            "id": "rp-1",
            "operation_id": stuck,
            "stage": "24.04",
            "created_at": T0.isoformat(),
            "disks": [{"disk": "d1", "device": "sda", "boot": True, "snapshot": "s1"}],
        }
    )
    return stuck


def broken(operation_id, attempt):
    raise RuntimeError("coordinator unavailable")


def test_a_restore_whose_coordinator_cannot_start_leaves_the_stuck_operation_as_it_was(setup):
    app, agent_key, _, store, clock = setup
    register(app, agent_key, clock)
    stuck = stuck_operation(app, store)
    app.start_coordinator = broken
    with pytest.raises(portal.Conflict):
        app.restore("admin@lab.org", point_id="rp-1", confirm=True)
    assert store.open_operation()["id"] == stuck
    assert store.get_operation(stuck)["state"] == "needs_attention"
    assert store.get_operation(stuck)["reason"] == "upgrade_failed"
    assert app.context.provider.calls == []


def test_resume_starts_a_new_coordinator_attempt(setup):
    app, agent_key, _, store, clock = setup
    register(app, agent_key, clock)
    stuck = stuck_operation(app, store, reason="validation_failed")
    resumed = app.resume("admin@lab.org", stuck)
    assert resumed["state"] == "validate" and resumed["coordinator_attempt"] == 2
    assert app.started_executions[-1] == (stuck, 2)
    assert app.tick(stuck, attempt=1)["done"] is True  # the earlier execution, if still alive, stops


def test_a_resume_whose_coordinator_cannot_start_stays_resumable(setup):
    app, agent_key, _, store, clock = setup
    register(app, agent_key, clock)
    stuck = stuck_operation(app, store, reason="validation_failed")
    app.start_coordinator = broken
    with pytest.raises(portal.Conflict):
        app.resume("admin@lab.org", stuck)
    record = store.get_operation(stuck)
    assert record["state"] == "needs_attention" and record["reason"] == "validation_failed"
    app.start_coordinator = lambda operation_id, attempt: app.started_executions.append((operation_id, attempt))
    assert app.resume("admin@lab.org", stuck)["state"] == "validate"


def test_starting_an_operation_starts_its_coordinator_execution(setup):
    app, agent_key, _, _, clock = setup
    register(app, agent_key, clock)
    started = app.start("admin@lab.org", kind="os_upgrade", target="26.04")
    assert app.started_executions == [(started["id"], 1)]


def test_a_coordinator_that_cannot_start_leaves_no_open_operation(setup):
    app, agent_key, _, store, clock = setup
    register(app, agent_key, clock)

    app.start_coordinator = broken
    with pytest.raises(portal.Conflict):
        app.start("admin@lab.org", kind="os_upgrade", target="26.04")
    assert store.open_operation() is None


def test_the_portal_publishes_its_command_key_and_the_recovery_key(setup):
    app, _, portal_key, _, _ = setup
    keys = app.public_keys()
    assert keys["portal_public_key"].startswith("-----BEGIN PUBLIC KEY-----")
    assert keys["recovery_public_key"] == "RECOVERY-PEM"
    from cryptography.hazmat.primitives import serialization as s

    assert (
        keys["portal_public_key"]
        == portal_key.public_key().public_bytes(s.Encoding.PEM, s.PublicFormat.SubjectPublicKeyInfo).decode()
    )


def test_cleanup_deletes_only_eligible_recovery_points_and_their_snapshots(setup):
    app, agent_key, _, store, clock = setup
    deleted = []
    app.context.provider.delete_snapshot = deleted.append
    old = (clock() - datetime.timedelta(days=90)).isoformat()
    mid = (clock() - datetime.timedelta(days=45)).isoformat()
    new = (clock() - datetime.timedelta(days=1)).isoformat()
    for pid, at, snap in (("rp-old", old, "s-old"), ("rp-mid", mid, "s-mid"), ("rp-new", new, "s-new")):
        store.add_recovery_point(
            {
                "id": pid,
                "operation_id": "op-x",
                "created_at": at,
                "locked_until": at,
                "disks": [{"disk": "d", "device": "sda", "boot": True, "snapshot": snap}],
            }
        )
    result = app.cleanup()
    assert result == {"deleted": ["rp-old"]}
    assert deleted == ["s-old"]
    assert [p["id"] for p in store.list_recovery_points()] == ["rp-mid", "rp-new"]


def test_cleanup_keeps_a_point_whose_snapshot_could_not_be_deleted(setup):
    app, _, _, store, clock = setup

    def refuse(snapshot_id):
        raise RuntimeError("locked")

    app.context.provider.delete_snapshot = refuse
    old = (clock() - datetime.timedelta(days=90)).isoformat()
    store.add_recovery_point(
        {
            "id": "rp-old",
            "operation_id": "op-x",
            "created_at": old,
            "locked_until": old,
            "disks": [{"disk": "d", "device": "sda", "boot": True, "snapshot": "s-old"}],
        }
    )
    store.add_recovery_point(
        {
            "id": "rp-new",
            "operation_id": "op-y",
            "created_at": clock().isoformat(),
            "locked_until": clock().isoformat(),
            "disks": [],
        }
    )
    assert app.cleanup() == {"deleted": []}
    assert store.get_recovery_point("rp-old") is not None


def test_a_tick_that_fails_part_way_releases_its_lease_and_keeps_only_what_was_saved(setup):
    app, agent_key, _, store, clock = setup
    register(app, agent_key, clock)
    started = app.start("admin@lab.org", kind="os_upgrade", target="26.04")
    record, generation = store.load_operation(started["id"])
    record["state"], record["stages"], record["stage"] = "stopping_vm", ["24.04", "26.04"], "24.04"
    store.save_operation(record, generation)

    def unavailable():
        raise RuntimeError("compute unavailable")

    app.context.provider.on_stop = unavailable
    with pytest.raises(RuntimeError):
        app.tick(started["id"], attempt=1)
    saved = store.get_operation(started["id"])
    assert saved["lease_until"] is None and saved["state"] == "stopping_vm" and saved["vm_action_done"] is True
    app.context.provider.on_stop = None
    assert app.tick(started["id"], attempt=1).get("busy") is None


def started_then_timed_out(app):
    """The cloud accepted the start and the coordinator began acting, but the call still reported failure."""

    def start(operation_id, attempt):
        app.started_executions.append((operation_id, attempt))
        app.tick(operation_id, attempt=attempt)
        raise TimeoutError("the start request timed out")

    return start


def test_a_start_that_timed_out_after_the_coordinator_began_is_not_reported_as_unchanged(setup):
    app, agent_key, _, store, clock = setup
    register(app, agent_key, clock)
    app.start_coordinator = started_then_timed_out(app)
    started = app.start("admin@lab.org", kind="os_upgrade", target="26.04")
    record = store.get_operation(started["id"])
    assert record["state"] != "refused" and record["pending"] is not None
    assert store.open_operation()["id"] == started["id"]


def test_a_restore_whose_start_timed_out_after_the_vm_changed_keeps_ownership(setup):
    app, agent_key, _, store, clock = setup
    register(app, agent_key, clock)
    stuck = stuck_operation(app, store)
    app.start_coordinator = started_then_timed_out(app)
    restore = app.restore("admin@lab.org", point_id="rp-1", confirm=True)
    assert "stop" in app.context.provider.calls
    assert store.get_operation(restore["id"])["state"] != "refused"
    assert store.get_operation(stuck)["state"] == "restored_over"
    assert store.open_operation()["id"] == restore["id"]


def test_a_coordinator_that_starts_after_its_start_was_given_up_does_nothing(setup):
    app, agent_key, _, store, clock = setup
    register(app, agent_key, clock)
    app.start_coordinator = broken
    with pytest.raises(portal.Conflict):
        app.start("admin@lab.org", kind="os_upgrade", target="26.04")
    refused = next(r for r in (store.get_operation(n.split("/")[1][:-5]) for n in store.blobs.list("operations/")))
    assert refused["state"] == "refused"
    assert app.tick(refused["id"], attempt=1)["done"] is True
    assert store.get_operation(refused["id"])["pending"] is None
    assert app.context.provider.calls == []


def test_a_resume_whose_start_timed_out_after_the_coordinator_began_is_kept(setup):
    app, agent_key, _, store, clock = setup
    register(app, agent_key, clock)
    stuck = stuck_operation(app, store, reason="validation_failed")
    app.start_coordinator = started_then_timed_out(app)
    resumed = app.resume("admin@lab.org", stuck)
    assert resumed["state"] == "validate"
    assert store.get_operation(stuck)["state"] == "validate"


# -- Retention and Restore never act on the same recovery point ------------------------------------------------


def old_points(store, clock):
    old = (clock() - datetime.timedelta(days=90)).isoformat()
    mid = (clock() - datetime.timedelta(days=45)).isoformat()
    for pid, at in (("rp-old", old), ("rp-mid", mid)):
        store.add_recovery_point(
            {
                "id": pid,
                "operation_id": "op-x",
                "stage": "24.04",
                "created_at": at,
                "locked_until": at,
                "disks": [{"disk": "d1", "device": "sda", "boot": True, "snapshot": f"s-{pid}"}],
            }
        )


def test_cleanup_does_not_run_while_a_restore_owns_the_installation(setup):
    app, agent_key, _, store, clock = setup
    register(app, agent_key, clock)
    old_points(store, clock)
    deleted = []
    app.context.provider.delete_snapshot = deleted.append
    app.restore("admin@lab.org", point_id="rp-old", confirm=True)
    assert app.cleanup()["deleted"] == []
    assert deleted == [] and store.get_recovery_point("rp-old") is not None


def test_a_restore_requested_while_cleanup_runs_is_refused(setup):
    app, agent_key, _, store, clock = setup
    register(app, agent_key, clock)
    old_points(store, clock)
    refused = []

    def delete(snapshot_id):
        try:
            app.restore("admin@lab.org", point_id="rp-old", confirm=True)
        except (portal.Conflict, portal.NotFound) as exc:
            refused.append(str(exc))

    app.context.provider.delete_snapshot = delete
    assert app.cleanup()["deleted"] == ["rp-old"]
    assert refused and store.open_operation() is None


def test_a_restore_whose_point_was_deleted_before_it_was_admitted_changes_nothing(setup):
    app, agent_key, _, store, clock = setup
    register(app, agent_key, clock)
    old_points(store, clock)
    app.context.provider.delete_snapshot = lambda snapshot_id: None
    real = store.get_recovery_point
    calls = []

    def get_point(point_id):
        point = real(point_id)
        if not calls:
            calls.append(point_id)
            app.cleanup()  # runs between Restore reading the point and claiming the Installation
        return point

    store.get_recovery_point = get_point
    with pytest.raises(portal.Conflict):
        app.restore("admin@lab.org", point_id="rp-old", confirm=True)
    assert store.open_operation() is None
    assert app.started_executions == []


def test_an_abandoned_cleanup_claim_expires(setup):
    app, agent_key, _, store, clock = setup
    register(app, agent_key, clock)
    store.admit_operation(
        {"id": "retention-dead", "kind": "retention", "state": "retaining", "expires_at": "2020-01-01T00:00:00+00:00"}
    )
    assert store.open_operation() is None
    app.start("admin@lab.org", kind="os_upgrade", target="26.04")


# -- A coordinator that stops never strands an operation ---------------------------------------------------------


def running_operation(app, store, state="stopping_vm"):
    started = app.start("admin@lab.org", kind="os_upgrade", target="26.04")["id"]
    record, generation = store.load_operation(started)
    record["state"], record["stages"], record["stage"] = state, ["24.04", "26.04"], "24.04"
    record["last_tick_at"] = app.now().isoformat()
    store.save_operation(record, generation)
    return started


def test_a_coordinator_that_gave_up_leaves_an_operation_the_administrator_can_resume(setup):
    app, agent_key, _, store, clock = setup
    register(app, agent_key, clock)
    op_id = running_operation(app, store)
    assert app.coordinator_failed(op_id, attempt=1) == {"state": "stopping_vm", "done": True}
    status = app.status("admin@lab.org")["operation"]
    assert status["state"] == "stopping_vm" and status["coordinator_stopped"] is True
    assert app.tick(op_id, attempt=1)["done"] is True  # the stopped execution does nothing more
    resumed = app.resume("admin@lab.org", op_id)
    assert resumed["state"] == "stopping_vm" and resumed["coordinator_attempt"] == 2
    assert app.started_executions[-1] == (op_id, 2)
    assert app.tick(op_id, attempt=2)["state"] != "stopping_vm"


def test_a_failure_report_from_a_superseded_execution_is_ignored(setup):
    app, agent_key, _, store, clock = setup
    register(app, agent_key, clock)
    op_id = running_operation(app, store)
    app.coordinator_failed(op_id, attempt=0)
    assert store.get_operation(op_id).get("coordinator_stopped") is not True


def test_an_operation_whose_coordinator_vanished_silently_can_be_restored_over(setup):
    app, agent_key, _, store, clock = setup
    register(app, agent_key, clock)
    op_id = running_operation(app, store)
    store.add_recovery_point(
        {
            "id": "rp-1",
            "operation_id": op_id,
            "stage": "24.04",
            "created_at": T0.isoformat(),
            "disks": [{"disk": "d1", "device": "sda", "boot": True, "snapshot": "s1"}],
        }
    )
    with pytest.raises(portal.Conflict):
        app.restore("admin@lab.org", point_id="rp-1", confirm=True)
    clock.now = T0 + portal.STRANDED_AFTER + datetime.timedelta(seconds=1)
    restore = app.restore("admin@lab.org", point_id="rp-1", confirm=True)
    assert store.open_operation()["id"] == restore["id"]
    assert store.get_operation(op_id)["state"] == "restored_over"


def test_a_running_operation_cannot_be_resumed_out_from_under_its_coordinator(setup):
    app, agent_key, _, store, clock = setup
    register(app, agent_key, clock)
    op_id = running_operation(app, store)
    with pytest.raises(portal.Conflict):
        app.resume("admin@lab.org", op_id)


def test_a_running_cleanup_is_invisible_to_the_agent_and_never_treated_as_stranded(setup):
    app, agent_key, _, store, clock = setup
    register(app, agent_key, clock)
    old_points(store, clock)
    clock.now = T0
    store.admit_operation(
        {
            "id": "retention-live",
            "kind": "retention",
            "state": "retaining",
            "created_at": (T0 - datetime.timedelta(minutes=12)).isoformat(),
            "expires_at": (T0 + datetime.timedelta(minutes=3)).isoformat(),
        }
    )
    assert poll(app, agent_key, clock) == {}
    assert app.status("admin@lab.org")["operation"] is None
    with pytest.raises(portal.Conflict):
        app.restore("admin@lab.org", point_id="rp-old", confirm=True)
    with pytest.raises((portal.Conflict, portal.NotFound)):
        app.resume("admin@lab.org", "retention-live")


# -- Round 4: fenced retention, resumable commands -------------------------------------------------------------


def test_a_retention_worker_that_lost_its_claim_deletes_nothing_more(setup):
    app, agent_key, _, store, clock = setup
    register(app, agent_key, clock)
    old_points(store, clock)
    store.add_recovery_point(
        {
            "id": "rp-older",
            "operation_id": "op-x",
            "stage": "24.04",
            "created_at": (clock() - datetime.timedelta(days=120)).isoformat(),
            "locked_until": (clock() - datetime.timedelta(days=120)).isoformat(),
            "disks": [{"disk": "d1", "device": "sda", "boot": True, "snapshot": "s-rp-older"}],
        }
    )
    deleted = []

    def delete(snapshot_id):
        deleted.append(snapshot_id)
        if len(deleted) == 1:
            # The worker stalls past its claim; a Restore takes the Installation and selects the next point.
            clock.now = clock.now + portal.RETENTION_CLAIM + datetime.timedelta(seconds=1)
            app.restore("admin@lab.org", point_id="rp-old", confirm=True)

    app.context.provider.delete_snapshot = delete
    app.cleanup()
    assert deleted == ["s-rp-older"]
    assert store.get_recovery_point("rp-old") is not None


def test_a_retention_worker_stops_at_its_work_limit_even_while_it_still_holds_the_claim(setup):
    app, agent_key, _, store, clock = setup
    old_points(store, clock)
    store.add_recovery_point(
        {
            "id": "rp-older",
            "operation_id": "op-x",
            "stage": "24.04",
            "created_at": (clock() - datetime.timedelta(days=120)).isoformat(),
            "locked_until": (clock() - datetime.timedelta(days=120)).isoformat(),
            "disks": [{"disk": "d1", "device": "sda", "boot": True, "snapshot": "s-rp-older"}],
        }
    )
    deleted = []

    def delete(snapshot_id):
        deleted.append(snapshot_id)
        clock.now = clock.now + portal.RETENTION_WORK_LIMIT

    app.context.provider.delete_snapshot = delete
    app.cleanup()
    assert deleted == ["s-rp-older"]
    assert portal.RETENTION_WORK_LIMIT * 2 <= portal.RETENTION_CLAIM


def test_resuming_after_a_long_strand_redelivers_the_same_command_with_a_fresh_deadline(setup):
    app, agent_key, _, store, clock = setup
    register(app, agent_key, clock)
    started = app.start("admin@lab.org", kind="os_upgrade", target="26.04")
    app.tick(started["id"], attempt=1)
    first = poll(app, agent_key, clock)["command"]
    clock.now = T0 + datetime.timedelta(minutes=31)
    assert app.status("admin@lab.org")["operation"]["coordinator_stopped"] is True
    app.resume("admin@lab.org", started["id"])
    assert app.tick(started["id"], attempt=2)["state"] == "preflight"
    again = poll(app, agent_key, clock)["command"]
    assert again["command_id"] == first["command_id"]  # the agent answers a repeat without running it twice
    assert datetime.datetime.fromisoformat(again["expires_at"]) > clock()
    send_ack(app, agent_key, clock, again, output='{"stages": ["24.04", "26.04"]}')
    assert app.tick(started["id"], attempt=2)["state"] != "needs_attention"


def test_an_unresponsive_agent_can_be_resumed_once_it_is_back(setup):
    app, agent_key, _, store, clock = setup
    register(app, agent_key, clock)
    started = app.start("admin@lab.org", kind="os_upgrade", target="26.04")
    app.tick(started["id"], attempt=1)
    command = poll(app, agent_key, clock)["command"]
    for minutes in range(5, 30, 5):
        clock.now = T0 + datetime.timedelta(minutes=minutes)
        app.tick(started["id"], attempt=1)
    assert store.get_operation(started["id"])["reason"] == "agent_unresponsive"
    resumed = app.resume("admin@lab.org", started["id"])
    assert resumed["state"] == "preflight"
    app.tick(started["id"], attempt=2)
    assert poll(app, agent_key, clock)["command"]["command_id"] == command["command_id"]


# -- Round 5: a partly deleted recovery point is never offered -------------------------------------------------


def two_disk_old_points(store, clock):
    for pid, days in (("rp-old", 90), ("rp-mid", 45)):
        at = (clock() - datetime.timedelta(days=days)).isoformat()
        store.add_recovery_point(
            {
                "id": pid,
                "operation_id": "op-x",
                "stage": "24.04",
                "created_at": at,
                "locked_until": at,
                "disks": [
                    {"disk": "boot", "device": "sda", "boot": True, "snapshot": f"{pid}-boot"},
                    {"disk": "data", "device": "sdb", "boot": False, "snapshot": f"{pid}-data"},
                ],
            }
        )


def test_a_point_whose_deletion_stopped_part_way_is_never_offered_and_is_finished_later(setup):
    app, agent_key, _, store, clock = setup
    register(app, agent_key, clock)
    two_disk_old_points(store, clock)
    gone = set()
    fail = {"rp-old-data"}

    def delete(snapshot_id):
        if snapshot_id in fail:
            raise RuntimeError("temporarily unavailable")
        gone.add(snapshot_id)

    app.context.provider.delete_snapshot = delete
    assert app.cleanup()["deleted"] == []
    assert gone == {"rp-old-boot"}
    assert [p["id"] for p in app.status("admin@lab.org")["recovery_points"]] == ["rp-mid"]
    with pytest.raises((portal.Conflict, portal.NotFound)):
        app.restore("admin@lab.org", point_id="rp-old", confirm=True)
    assert store.get_recovery_point("rp-old")["deleted_snapshots"] == ["rp-old-boot"]
    fail.clear()
    attempts = []
    app.context.provider.delete_snapshot = lambda sid: (attempts.append(sid), gone.add(sid))
    assert app.cleanup()["deleted"] == ["rp-old"]
    assert attempts == ["rp-old-data"]  # the boot snapshot is not asked for again
    assert store.get_recovery_point("rp-old") is None
