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

    def instance_state(self):
        return self.state

    def stop_instance(self):
        self.state = "STOPPED"

    def start_instance(self):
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

    def restore(self, point):
        return ["displaced"]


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
    store = MemoryStore()
    clock = Clock()
    identities = {"good-identity": "instance-123"}
    started_executions = []
    app = portal.Portal(
        start_coordinator=started_executions.append,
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
    store.put_installation(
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
    headers, raw = signed(agent_key, "/agent/poll", {"phase": None, "boot_id": "b1"}, clock, nonce="p1")
    answer = app.agent_poll(headers, raw)
    command = answer["command"]
    assert command["name"] == "preflight"
    assert command["installation_id"] == "inst-1"
    canonical = json.dumps(command, sort_keys=True, separators=(",", ":")).encode()
    portal_key.public_key().verify(base64.b64decode(answer["signature"]), canonical)


def test_an_ack_counts_only_for_the_pending_command(setup):
    app, agent_key, _, store, clock = setup
    register(app, agent_key, clock)
    started = app.start("admin@lab.org", kind="os_upgrade", target="26.04")
    headers, raw = signed(agent_key, "/agent/poll", {"phase": None, "boot_id": "b1"}, clock, nonce="p1")
    command = app.agent_poll(headers, raw)["command"]
    wrong = {
        "operation_id": started["id"],
        "sequence": command["sequence"] + 5,
        "name": "preflight",
        "exit_code": 0,
        "output": "",
    }
    headers, raw = signed(agent_key, "/agent/ack", wrong, clock, nonce="a1")
    app.agent_ack(headers, raw)
    assert store.get_operation(started["id"])["ack"] is None
    right = dict(wrong, sequence=command["sequence"], output='{"stages": ["24.04", "26.04"]}')
    headers, raw = signed(agent_key, "/agent/ack", right, clock, nonce="a2")
    app.agent_ack(headers, raw)
    assert store.get_operation(started["id"])["ack"]["sequence"] == command["sequence"]
    app.tick(started["id"])
    assert store.get_operation(started["id"])["state"] == "begin"


def test_polls_record_the_boot_id_the_coordinator_waits_for(setup):
    app, agent_key, _, store, clock = setup
    register(app, agent_key, clock)
    started = app.start("admin@lab.org", kind="os_upgrade", target="26.04")
    headers, raw = signed(
        agent_key,
        "/agent/poll",
        {"phase": "rebooting", "boot_id": "6f1c2d3e-0007-0000-0000-000000000007"},
        clock,
        nonce="p9",
    )
    app.agent_poll(headers, raw)
    assert store.get_operation(started["id"])["agent_boot_id"] == "6f1c2d3e-0007-0000-0000-000000000007"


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
    store.put_recovery_point(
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
    with pytest.raises(portal.NotFound):
        app.restore("admin@lab.org", point_id="rp-missing", confirm=True)


def test_status_shows_operation_phase_and_dated_recovery_points_without_snapshot_ids(setup):
    app, agent_key, _, store, clock = setup
    register(app, agent_key, clock)
    store.put_recovery_point(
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
    stuck = app.start("admin@lab.org", kind="os_upgrade", target="26.04")
    record = store.get_operation(stuck["id"])
    record["state"], record["reason"] = "needs_attention", "upgrade_failed"
    store.put_operation(record)
    store.put_recovery_point(
        {
            "id": "rp-1",
            "operation_id": stuck["id"],
            "stage": "24.04",
            "created_at": T0.isoformat(),
            "disks": [{"disk": "d1", "device": "sda", "boot": True, "snapshot": "s1"}],
        }
    )
    restore = app.restore("admin@lab.org", point_id="rp-1", confirm=True)
    assert store.get_operation(stuck["id"])["state"] == "restored_over"
    assert store.open_operation()["id"] == restore["id"]


def test_starting_an_operation_starts_its_coordinator_execution(setup):
    app, agent_key, _, _, clock = setup
    register(app, agent_key, clock)
    started = app.start("admin@lab.org", kind="os_upgrade", target="26.04")
    assert app.started_executions == [started["id"]]


def test_a_coordinator_that_cannot_start_leaves_no_open_operation(setup):
    app, agent_key, _, store, clock = setup
    register(app, agent_key, clock)

    def broken(operation_id):
        raise RuntimeError("workflows unavailable")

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
        store.put_recovery_point(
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
    store.put_recovery_point(
        {
            "id": "rp-old",
            "operation_id": "op-x",
            "created_at": old,
            "locked_until": old,
            "disks": [{"disk": "d", "device": "sda", "boot": True, "snapshot": "s-old"}],
        }
    )
    store.put_recovery_point(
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
