"""Portal state under concurrency (dec-sec step 00).

Agent polls, acknowledgements, coordinator ticks and administrator requests run in separate, concurrent
invocations. Every record is written with a condition on what was read (GCS generation / S3 ETag), so a
concurrent change is never overwritten; admission of an operation is one create-only claim; agent results
are their own create-only objects rather than edits of the operation record.
"""

from __future__ import annotations

import pytest

from bioaf_maintenance.objectstore import Busy, MemoryBlobs, ObjectStore, PreconditionFailed


class Interleaved(MemoryBlobs):
    """Runs ``during`` once, right after the first read of ``name``: another writer acting in between."""

    def __init__(self, name, during):
        super().__init__()
        self.name, self.during = name, during

    def get(self, name):
        answer = super().get(name)
        if name == self.name and self.during is not None:
            during, self.during = self.during, None
            during()
        return answer


def op(op_id, state="preflight", **extra):
    return {"id": op_id, "state": state, "kind": "os_upgrade", **extra}


def test_two_simultaneous_admissions_admit_exactly_one():
    blobs = Interleaved("active.json", None)
    a, b = ObjectStore(blobs), ObjectStore(blobs)
    blobs.during = lambda: b.admit_operation(op("op-b"))
    with pytest.raises(Busy):
        a.admit_operation(op("op-a"))
    assert a.open_operation()["id"] == "op-b"
    assert a.get_operation("op-a") is None


def test_an_open_operation_blocks_admission_until_it_finishes():
    store = ObjectStore(MemoryBlobs())
    store.admit_operation(op("op-1"))
    with pytest.raises(Busy):
        store.admit_operation(op("op-2"))
    record, gen = store.load_operation("op-1")
    record["state"] = "completed"
    store.save_operation(record, gen)
    store.admit_operation(op("op-2"))
    assert store.open_operation()["id"] == "op-2"


def test_an_operation_that_needs_attention_stays_open_and_only_a_named_replacement_takes_over():
    store = ObjectStore(MemoryBlobs())
    store.admit_operation(op("op-1"))
    record, gen = store.load_operation("op-1")
    record["state"] = "needs_attention"
    store.save_operation(record, gen)
    assert store.open_operation()["id"] == "op-1"
    with pytest.raises(Busy):
        store.admit_operation(op("op-2", kind="restore"))
    store.admit_operation(op("op-2", kind="restore"), replacing="op-1")
    assert store.open_operation()["id"] == "op-2"
    store.reactivate("op-1", replacing="op-2")
    assert store.open_operation()["id"] == "op-1"


def test_a_stale_save_is_refused_rather_than_overwriting_a_newer_record():
    store = ObjectStore(MemoryBlobs())
    store.admit_operation(op("op-1"))
    first, gen = store.load_operation("op-1")
    second, gen2 = store.load_operation("op-1")
    second["state"] = "begin"
    store.save_operation(second, gen2)
    first["state"] = "refused"
    with pytest.raises(PreconditionFailed):
        store.save_operation(first, gen)
    assert store.get_operation("op-1")["state"] == "begin"


def test_installation_updates_retry_on_a_concurrent_change_and_keep_both():
    blobs = Interleaved("installation.json", None)
    store = ObjectStore(blobs)
    store.create_installation({"installation_id": "i", "admins": []})
    blobs.during = lambda: ObjectStore(blobs).update_installation(lambda r: r.update(agent_boot_id="b1"))
    blobs.name = "installation.json"
    store.update_installation(lambda r: r.update(agent_last_seen="t1"))
    record = store.get_installation()
    assert record["agent_boot_id"] == "b1" and record["agent_last_seen"] == "t1"


def test_creating_the_installation_twice_keeps_the_first():
    store = ObjectStore(MemoryBlobs())
    assert store.create_installation({"installation_id": "i", "admins": ["a@lab.org"]}) is True
    assert store.create_installation({"installation_id": "i", "admins": []}) is False
    assert store.get_installation()["admins"] == ["a@lab.org"]


def test_agent_results_are_create_only_and_never_touch_the_operation_record():
    store = ObjectStore(MemoryBlobs())
    store.admit_operation(op("op-1"))
    _, gen = store.load_operation("op-1")
    assert store.add_ack("c" * 32, {"exit_code": 0}) is True
    assert store.add_ack("c" * 32, {"exit_code": 3}) is False
    assert store.get_ack("c" * 32) == {"exit_code": 0}
    assert store.load_operation("op-1")[1] == gen


def test_recovery_points_are_create_only():
    store = ObjectStore(MemoryBlobs())
    point = {"id": "rp-1", "created_at": "2026-12-01T00:00:00+00:00", "disks": [{"snapshot": "s1"}]}
    assert store.add_recovery_point(point) is True
    assert store.add_recovery_point(dict(point, disks=[])) is False
    assert store.get_recovery_point("rp-1")["disks"] == [{"snapshot": "s1"}]
